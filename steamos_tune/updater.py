"""
Incremental SSH updater (`steamos-tune update`) and shared remote bash builders.

Shares backup-first, anti-cheat-safe, zero-unnecessary-sudo helpers with
`steamos_tune.provisioner` (`steamos-tune setup`).

Design principles:
  - Back up every modified file under `~/.local/share/steamos-tune/backups/<stamp>/`
    with a machine-readable `manifest.json` for `--list-backups` / `--rollback`.
  - Run user-space updates (GE-Proton, MAKO Renderer + Flatpak layer + shaders,
    HelixSR OptiScaler.ini drift repair, user Flatpaks) without sudo.
  - Only stage and execute `~/.local/share/steamos-tune/update_root.sh` via
    interactive `ssh -t` when root-owned changes are actually needed.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

from .hardware import HardwareProfile

# Online anti-cheat markers where OptiScaler / DLL edits must never be applied
ANTICHEAT_PATH_MARKERS = (
    "easyanticheat",
    "battleye",
    "gameguard",
    "vanguard",
    "apex legends",
    "fortnite",
    "destiny 2",
    "helldivers 2",
    "valorant",
    "pubg",
    "dead by daylight",
    "rainbow six",
    "the finals",
    "marvel rivals",
    "delta force",
    "elden ring nightreign",
)


def is_anticheat_game_path(path: str) -> bool:
    """Return True if a game path matches known online anti-cheat directories/titles."""
    low = (path or "").replace("\\", "/").lower()
    return any(tok in low for tok in ANTICHEAT_PATH_MARKERS)


def _norm_ver(v: str | None) -> tuple[int, ...]:
    """Normalize semver/version strings so 3.1.2 > 3.1.2-pre1, 5.8 == 5.8.0, and 10-26 > 10-9."""
    if not v:
        return ()
    parts = re.split(r"[-+._](?:pre|rc|alpha|beta|dev)(?=\d|\b|[-._])", v.strip(), maxsplit=1, flags=re.I)
    nums = [int(x) for x in re.findall(r"\d+", parts[0])[:4]]
    if not nums:
        return ()
    while len(nums) < 4:
        nums.append(0)
    if len(parts) > 1:
        pre_nums = re.findall(r"\d+", parts[1])
        pre_n = int(pre_nums[0]) if pre_nums else 0
        return (*nums, 0, pre_n)
    return (*nums, 1, 0)


def _extract_ge_token(text: str) -> str | None:
    m = re.search(r"(GE-Proton\d+-\d+)", text or "")
    return m.group(1) if m else None


def _bash_path_expr(path: str) -> str:
    """
    Build a bash-safe path expression that expands leading `~/` to `"$HOME/"`
    while single-quoting the literal remainder so spaces and metacharacters never break.
    """
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME/"' + shlex.quote(path[2:])
    return shlex.quote(path)


def repair_optiscaler_ini_bytes(raw: bytes) -> bytes:
    """
    Repair an OptiScaler.ini payload in-memory for HLX FSR 4 Lite:
      - Preserves original CRLF or LF line endings cleanly (never mixes `\\r`).
      - Sets `Dx12Upscaler=ffx` and `Dx11Upscaler=ffx_12` (supports both DX12 & DX11 games).
      - Sets `UpscalerIndex=0` strictly inside the `[FSR]` section.
    """
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8", errors="surrogateescape")
    had_trailing_nl = text.endswith("\n")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if had_trailing_nl and lines and lines[-1] == "":
        lines.pop()

    sec = ""
    saw_dx12 = False
    saw_dx11 = False
    saw_fsr_idx = False
    out: list[str] = []

    for ln in lines:
        m_sec = re.match(r"^\s*\[([^\]]+)\]\s*$", ln)
        if m_sec:
            sec = m_sec.group(1).strip().lower()
            out.append(ln)
            continue
        if re.match(r"^\s*Dx12Upscaler\s*=", ln, re.I):
            out.append("Dx12Upscaler=ffx")
            saw_dx12 = True
            continue
        if re.match(r"^\s*Dx11Upscaler\s*=", ln, re.I):
            out.append("Dx11Upscaler=ffx_12")
            saw_dx11 = True
            continue
        if sec == "fsr" and re.match(r"^\s*UpscalerIndex\s*=", ln, re.I):
            out.append("UpscalerIndex=0")
            saw_fsr_idx = True
            continue
        out.append(ln)

    if not saw_dx12 or not saw_dx11:
        missing = []
        if not saw_dx12:
            missing.append("Dx12Upscaler=ffx")
        if not saw_dx11:
            missing.append("Dx11Upscaler=ffx_12")
        up_hdr = next((i for i, l in enumerate(out) if re.match(r"^\s*\[upscalers\]\s*$", l, re.I)), None)
        if up_hdr is not None:
            out[up_hdr + 1 : up_hdr + 1] = missing
        else:
            prefix = ["[Upscalers]", *missing]
            if out and out[0].strip():
                prefix.append("")
            out = prefix + out

    if not saw_fsr_idx:
        fsr_hdr = next((i for i, l in enumerate(out) if re.match(r"^\s*\[fsr\]\s*$", l, re.I)), None)
        if fsr_hdr is not None:
            out.insert(fsr_hdr + 1, "UpscalerIndex=0")
        else:
            if out and out[-1].strip():
                out.append("")
            out.extend(["[FSR]", "UpscalerIndex=0"])

    rendered = eol.join(out)
    if had_trailing_nl or not raw:
        rendered += eol
    return rendered.encode("utf-8", errors="surrogateescape")


def _github_latest_release(repo: str, token: str | None = None, timeout: float = 10.0) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"User-Agent": "steamos-tune"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ssh_base_cmd(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    interactive_tty: bool = False,
    batch_mode: bool = False,
) -> list[str]:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise RuntimeError("OpenSSH `ssh` executable not found in PATH.")
    cmd = [ssh_bin]
    if interactive_tty:
        cmd.append("-t")
    cmd += ["-o", f"ConnectTimeout={timeout}"]
    if (batch_mode or key) and not interactive_tty:
        cmd += ["-o", "BatchMode=yes"]
    if key:
        cmd += ["-i", key, "-o", "IdentitiesOnly=yes"]
    if known_hosts:
        kh = f'"{known_hosts}"' if " " in known_hosts else known_hosts
        cmd += ["-o", f"UserKnownHostsFile={kh}"]
    if port:
        cmd += ["-p", str(port)]
    return cmd


# ---------------------------------------------------------------------------
# Shared remote bash building blocks (used by both `update` and `setup`)
# ---------------------------------------------------------------------------

def _bash_ge_proton_block(ge_tag: str) -> list[str]:
    ge_base_url = f"https://github.com/GloriousEggroll/proton-ge-custom/releases/download/{ge_tag}"
    return [
        f'echo "--- Installing GE-Proton ({ge_tag}) ---"',
        f'GE_BASE_URL={shlex.quote(ge_base_url)}',
        f'GE_ASSET={shlex.quote(ge_tag + "-x86_64")}',
        'if ! curl -fsSL --retry 3 -o "$STAGE/downloads/$GE_ASSET.tar.gz" "$GE_BASE_URL/$GE_ASSET.tar.gz"; then',
        f'  GE_ASSET={shlex.quote(ge_tag)}',
        '  curl -fL --retry 3 -o "$STAGE/downloads/$GE_ASSET.tar.gz" "$GE_BASE_URL/$GE_ASSET.tar.gz"',
        'fi',
        'curl -fL --retry 3 -o "$STAGE/downloads/$GE_ASSET.sha512sum" "$GE_BASE_URL/$GE_ASSET.sha512sum"',
        '(cd "$STAGE/downloads" && sha512sum -c "$GE_ASSET.sha512sum")',
        'rm -rf "$STAGE/ge_extract" && mkdir -p "$STAGE/ge_extract"',
        'tar -xzf "$STAGE/downloads/$GE_ASSET.tar.gz" -C "$STAGE/ge_extract"',
        'GE_EXTRACTED_DIR=""',
        'for cand in "$STAGE/ge_extract"/*/; do',
        '  if [ -d "${cand%/}" ]; then',
        '    GE_EXTRACTED_DIR="${cand%/}"',
        '    break',
        '  fi',
        'done',
        'if [ -z "$GE_EXTRACTED_DIR" ]; then',
        '  echo "Error: GE-Proton archive did not extract a root directory." >&2',
        '  exit 1',
        'fi',
        'GE_DIR_NAME="$(basename "$GE_EXTRACTED_DIR")"',
        'STEAM_COMPAT="$HOME/.local/share/Steam/compatibilitytools.d"',
        'if [ ! -d "$HOME/.local/share/Steam" ] && [ -d "$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam" ]; then',
        '  STEAM_COMPAT="$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam/compatibilitytools.d"',
        'fi',
        'mkdir -p "$STEAM_COMPAT"',
        'rm -rf "$STEAM_COMPAT/$GE_DIR_NAME"',
        'mv "$GE_EXTRACTED_DIR" "$STEAM_COMPAT/$GE_DIR_NAME"',
        'rm -rf "$STAGE/ge_extract" "$STAGE/downloads/$GE_ASSET.tar.gz" "$STAGE/downloads/$GE_ASSET.sha512sum"',
        'HPROTON="$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"',
        'if [ -d "$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic" ]; then',
        '  mkdir -p "$HPROTON"',
        '  rm -rf "$HPROTON/GE-Proton-latest"',
        '  cp -aL "$STEAM_COMPAT/$GE_DIR_NAME" "$HPROTON/GE-Proton-latest"',
        '  echo "Copied GE-Proton ($GE_DIR_NAME) into Heroic sandbox: $(cat "$HPROTON/GE-Proton-latest/version")"',
        'fi',
    ]


def _bash_sync_heroic_proton_block(steam_dir_name: str) -> list[str]:
    return [
        f'echo "--- Syncing {steam_dir_name} into Heroic Flatpak sandbox ---"',
        'STEAM_COMPAT="$HOME/.local/share/Steam/compatibilitytools.d"',
        'if [ ! -d "$HOME/.local/share/Steam" ] && [ -d "$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam" ]; then',
        '  STEAM_COMPAT="$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam/compatibilitytools.d"',
        'fi',
        'HPROTON="$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"',
        f'SRC_GE="$STEAM_COMPAT/"{shlex.quote(steam_dir_name)}',
        'if [ -d "$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic" ] && [ -d "$SRC_GE" ]; then',
        '  mkdir -p "$HPROTON"',
        '  rm -rf "$HPROTON/GE-Proton-latest"',
        '  cp -aL "$SRC_GE" "$HPROTON/GE-Proton-latest"',
        '  echo "Copied GE-Proton into Heroic sandbox: $(cat "$HPROTON/GE-Proton-latest/version")"',
        'fi',
    ]


_VDF_TOK_RE = re.compile(r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|([{}])')


def extract_vdf_default_compat_tool(txt: str) -> str | None:
    """Brace-balanced lookup of `CompatToolMapping -> "0" -> "name"` regardless of entry order."""
    tokens: list[tuple[str, str, int, int]] = []
    for m in _VDF_TOK_RE.finditer(txt):
        if m.group(1) is not None:
            tokens.append(("STR", m.group(1), m.start(), m.end()))
        elif m.group(2) is not None:
            tokens.append((m.group(2), m.group(2), m.start(), m.end()))

    depth = 0
    i = 0
    n = len(tokens)
    while i < n:
        kind, val, _s, _e = tokens[i]
        if kind == "{":
            depth += 1
        elif kind == "}":
            depth = max(0, depth - 1)
        elif kind == "STR" and val == "CompatToolMapping" and i + 1 < n and tokens[i + 1][0] == "{":
            map_depth = depth + 1
            j = i + 2
            cur_d = map_depth
            while j < n and cur_d >= map_depth:
                tk, tv, _ts, _te = tokens[j]
                if tk == "{":
                    cur_d += 1
                elif tk == "}":
                    cur_d -= 1
                elif cur_d == map_depth and tk == "STR" and j + 1 < n and tokens[j + 1][0] == "{":
                    if tv == "0":
                        zero_depth = map_depth + 1
                        k = j + 2
                        zd = zero_depth
                        while k < n and zd >= zero_depth:
                            zk, zv, _zs, _ze = tokens[k]
                            if zk == "{":
                                zd += 1
                            elif zk == "}":
                                zd -= 1
                            elif zd == zero_depth and zk == "STR" and k + 1 < n and tokens[k + 1][0] == "STR":
                                if zv == "name":
                                    return tokens[k + 1][1]
                                k += 1
                            k += 1
                        return None
                j += 1
        i += 1
    return None


def set_vdf_default_compat_tool(txt: str, tool_name: str) -> str:
    """
    Update or insert `CompatToolMapping -> "0" -> "name"` in Steam `config.vdf`
    using a brace-balanced token scan so app-specific mappings before `"0"` never
    cause duplicate `"0"` blocks.
    """
    eol = "\r\n" if "\r\n" in txt else "\n"
    esc_tool = tool_name.replace("\\", "\\\\").replace('"', '\\"')
    tokens: list[tuple[str, str, int, int]] = []
    for m in _VDF_TOK_RE.finditer(txt):
        if m.group(1) is not None:
            tokens.append(("STR", m.group(1), m.start(), m.end()))
        elif m.group(2) is not None:
            tokens.append((m.group(2), m.group(2), m.start(), m.end()))

    depth = 0
    i = 0
    n = len(tokens)
    while i < n:
        kind, val, _s, _e = tokens[i]
        if kind == "{":
            depth += 1
        elif kind == "}":
            depth = max(0, depth - 1)
        elif kind == "STR" and val == "CompatToolMapping" and i + 1 < n and tokens[i + 1][0] == "{":
            map_open_end = tokens[i + 1][3]
            map_depth = depth + 1
            j = i + 2
            cur_d = map_depth
            while j < n and cur_d >= map_depth:
                tk, tv, _ts, _te = tokens[j]
                if tk == "{":
                    cur_d += 1
                elif tk == "}":
                    cur_d -= 1
                elif cur_d == map_depth and tk == "STR" and j + 1 < n and tokens[j + 1][0] == "{":
                    if tv == "0":
                        zero_open_end = tokens[j + 1][3]
                        zero_depth = map_depth + 1
                        k = j + 2
                        zd = zero_depth
                        while k < n and zd >= zero_depth:
                            zk, zv, _zs, _ze = tokens[k]
                            if zk == "{":
                                zd += 1
                            elif zk == "}":
                                zd -= 1
                            elif zd == zero_depth and zk == "STR" and k + 1 < n and tokens[k + 1][0] == "STR":
                                if zv == "name":
                                    vs, ve = tokens[k + 1][2], tokens[k + 1][3]
                                    return txt[:vs] + f'"{esc_tool}"' + txt[ve:]
                                k += 1
                            k += 1
                        ins = f'{eol}\t\t\t\t\t\t"name"\t\t"{esc_tool}"'
                        return txt[:zero_open_end] + ins + txt[zero_open_end:]
                j += 1
            ins_zero = (
                f'{eol}\t\t\t\t\t"0"'
                f"{eol}\t\t\t\t\t{{"
                f'{eol}\t\t\t\t\t\t"name"\t\t"{esc_tool}"'
                f'{eol}\t\t\t\t\t\t"config"\t\t""'
                f'{eol}\t\t\t\t\t\t"priority"\t\t"75"'
                f"{eol}\t\t\t\t\t}}"
            )
            return txt[:map_open_end] + ins_zero + txt[map_open_end:]
        i += 1

    # No CompatToolMapping block yet: insert inside "Steam" { ... }
    for idx, (kind, val, _s, _e) in enumerate(tokens):
        if kind == "STR" and val == "Steam" and idx + 1 < n and tokens[idx + 1][0] == "{":
            steam_open_end = tokens[idx + 1][3]
            ins_map = (
                f'{eol}\t\t\t\t"CompatToolMapping"'
                f"{eol}\t\t\t\t{{"
                f'{eol}\t\t\t\t\t"0"'
                f"{eol}\t\t\t\t\t{{"
                f'{eol}\t\t\t\t\t\t"name"\t\t"{esc_tool}"'
                f'{eol}\t\t\t\t\t\t"config"\t\t""'
                f'{eol}\t\t\t\t\t\t"priority"\t\t"75"'
                f"{eol}\t\t\t\t\t}}"
                f"{eol}\t\t\t\t}}"
            )
            return txt[:steam_open_end] + ins_map + txt[steam_open_end:]
    return txt


def _bash_set_default_proton_block(target_tool: str, command_name: str = "setup") -> list[str]:
    tool_bash_arg = '"$GE_DIR_NAME"' if target_tool == "__INSTALLED_GE_DIR__" else shlex.quote(target_tool)
    return [
        'echo "--- Configuring Steam default global Proton (config.vdf) ---"',
        'if pgrep -x steam >/dev/null 2>&1; then',
        "  echo 'Error: Steam is running (pgrep -x steam). Stop Steam cleanly (steam -shutdown in Desktop Mode) before using --set-default-proton.' >&2",
        '  exit 1',
        'fi',
        f'python3 - "$BAK" "$STAMP" {shlex.quote(command_name)} {tool_bash_arg} <<\'PY\'',
        'import datetime, json, os, re, shutil, sys',
        'bak_dir, stamp, cmd_name, tool_name = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]',
        'home = os.path.expanduser("~")',
        'candidates = [',
        '    os.path.join(home, ".local/share/Steam/config/config.vdf"),',
        '    os.path.join(home, ".var/app/com.valvesoftware.Steam/.local/share/Steam/config/config.vdf"),',
        ']',
        'cfg_link = next((p for p in candidates if os.path.isfile(p)), None)',
        'if not cfg_link:',
        '    print("Steam config.vdf not found; skipping default Proton mapping.")',
        '    sys.exit(0)',
        'cfg = os.path.realpath(cfg_link)',
        'with open(cfg, "rb") as f:',
        '    raw = f.read()',
        'txt = raw.decode("utf-8", errors="surrogateescape")',
        'bak_name = "config.vdf.bak"',
        'shutil.copy2(cfg, os.path.join(bak_dir, bak_name))',
        'mf_path = os.path.join(bak_dir, "manifest.json")',
        'mf = json.load(open(mf_path, "r", encoding="utf-8")) if os.path.isfile(mf_path) else {',
        '    "backup_id": stamp, "created_at": datetime.datetime.now().isoformat(timespec="seconds"), "command": cmd_name, "files": []',
        '}',
        'mf["files"].append({"original_path": cfg, "logical_path": os.path.abspath(cfg_link), "kind": "steam_vdf", "backup_name": bak_name, "mode": os.stat(cfg).st_mode & 0o777})',
        'with open(mf_path, "w", encoding="utf-8") as f:',
        '    json.dump(mf, f, indent=2)',
        'tok_re = re.compile(r\'//[^\\r\\n]*|"((?:\\\\.|[^"\\\\])*)"|([{}])\')',
        'def update_vdf(t, tool):',
        '    eol = "\\r\\n" if "\\r\\n" in t else "\\n"',
        '    esc = tool.replace("\\\\", "\\\\\\\\").replace(\'"\', \'\\\\"\')',
        '    toks = [("STR", m.group(1), m.start(), m.end()) if m.group(1) is not None else (m.group(2), m.group(2), m.start(), m.end()) for m in tok_re.finditer(t) if m.group(1) is not None or m.group(2) is not None]',
        '    d = 0; i = 0; n = len(toks)',
        '    while i < n:',
        '        k, v, _s, _e = toks[i]',
        '        if k == "{": d += 1',
        '        elif k == "}": d = max(0, d - 1)',
        '        elif k == "STR" and v == "CompatToolMapping" and i + 1 < n and toks[i + 1][0] == "{":',
        '            mo = toks[i + 1][3]; md = d + 1; j = i + 2; cd = md',
        '            while j < n and cd >= md:',
        '                tk, tv, _ts, _te = toks[j]',
        '                if tk == "{": cd += 1',
        '                elif tk == "}": cd -= 1',
        '                elif cd == md and tk == "STR" and j + 1 < n and toks[j + 1][0] == "{" and tv == "0":',
        '                    zo = toks[j + 1][3]; zd0 = md + 1; kk = j + 2; zd = zd0',
        '                    while kk < n and zd >= zd0:',
        '                        zk, zv, _zs, _ze = toks[kk]',
        '                        if zk == "{": zd += 1',
        '                        elif zk == "}": zd -= 1',
        '                        elif zd == zd0 and zk == "STR" and kk + 1 < n and toks[kk + 1][0] == "STR":',
        '                            if zv == "name":',
        '                                vs, ve = toks[kk + 1][2], toks[kk + 1][3]',
        '                                return t[:vs] + f\'"{esc}"\' + t[ve:]',
        '                            kk += 1',
        '                        kk += 1',
        '                    return t[:zo] + f\'{eol}\\t\\t\\t\\t\\t\\t"name"\\t\\t"{esc}"\' + t[zo:]',
        '                j += 1',
        '            ins = f\'{eol}\\t\\t\\t\\t\\t"0"{eol}\\t\\t\\t\\t\\t{{{eol}\\t\\t\\t\\t\\t\\t"name"\\t\\t"{esc}"{eol}\\t\\t\\t\\t\\t\\t"config"\\t\\t""{eol}\\t\\t\\t\\t\\t\\t"priority"\\t\\t"75"{eol}\\t\\t\\t\\t\\t}}\'',
        '            return t[:mo] + ins + t[mo:]',
        '        i += 1',
        '    for idx, (k, v, _s, _e) in enumerate(toks):',
        '        if k == "STR" and v == "Steam" and idx + 1 < n and toks[idx + 1][0] == "{":',
        '            so = toks[idx + 1][3]',
        '            ins = f\'{eol}\\t\\t\\t\\t"CompatToolMapping"{eol}\\t\\t\\t\\t{{{eol}\\t\\t\\t\\t\\t"0"{eol}\\t\\t\\t\\t\\t{{{eol}\\t\\t\\t\\t\\t\\t"name"\\t\\t"{esc}"{eol}\\t\\t\\t\\t\\t\\t"config"\\t\\t""{eol}\\t\\t\\t\\t\\t\\t"priority"\\t\\t"75"{eol}\\t\\t\\t\\t\\t}}{eol}\\t\\t\\t\\t}}\'',
        '            return t[:so] + ins + t[so:]',
        '    return t',
        'new_txt = update_vdf(txt, tool_name)',
        'tmp = cfg + ".steamos_tune.tmp"',
        'with open(tmp, "wb") as f:',
        '    f.write(new_txt.encode("utf-8", errors="surrogateescape"))',
        'shutil.copymode(cfg, tmp)',
        'os.replace(tmp, cfg)',
        'print(f"Configured Steam default Proton -> {tool_name}")',
        'PY',
    ]


def _bash_mako_regenerate_wrapper_block(prefer_staged: bool = False, command_name: str = "update") -> list[str]:
    """
    Regenerate `~/.local/bin/mako-run` via MAKO's `ConfigurationService` (if present),
    writing atomically with mode 0755, `bash -n` validation, and backup into `$BAK/manifest.json`.
    """
    order_flag = "staged_first" if prefer_staged else "installed_first"
    return [
        "echo '--- Regenerating ~/.local/bin/mako-run launch wrapper ---'",
        f'python3 - "$BAK" "$STAMP" {shlex.quote(command_name)} {shlex.quote(order_flag)} <<\'PY\'',
        'import datetime, importlib, json, logging, os, shutil, subprocess, sys, types',
        'bak_dir, stamp, cmd_name, order_flag = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]',
        'home = os.path.expanduser("~")',
        'staged_dir = os.path.join(home, ".local/share/steamos-tune/stage/Mako")',
        'installed_dir = os.path.join(home, "homebrew/plugins/Mako")',
        'cands = [staged_dir, installed_dir] if order_flag == "staged_first" else [installed_dir, staged_dir]',
        'plug_dir = None',
        'pkg_name = None',
        'for cand in cands:',
        '    for pkg in ("mako_plugin", "mako"):',
        '        if os.path.isfile(os.path.join(cand, "py_modules", pkg, "configuration.py")):',
        '            plug_dir, pkg_name = cand, pkg',
        '            break',
        '    if plug_dir:',
        '        break',
        'if not plug_dir or not pkg_name:',
        '    print("MAKO ConfigurationService not found; skipping mako-run regeneration.")',
        '    sys.exit(0)',
        'm = types.ModuleType("decky")',
        'm.DECKY_USER_HOME = home',
        'm.DECKY_PLUGIN_DIR = plug_dir',
        'm.logger = logging.getLogger("steamos_tune_mako_wrapper")',
        'sys.modules["decky"] = m',
        'for p in (os.path.join(plug_dir, "py_modules"), plug_dir):',
        '    if p not in sys.path:',
        '        sys.path.insert(0, p)',
        'cfg_mod = importlib.import_module(f"{pkg_name}.configuration")',
        'svc_cls = getattr(cfg_mod, "ConfigurationService", None)',
        'if svc_cls is None:',
        '    print("ConfigurationService class not present; skipping mako-run regeneration.")',
        '    sys.exit(0)',
        'svc = svc_cls()',
        'logical_target = os.path.abspath(str(getattr(svc, "mako_script_path", os.path.join(home, ".local/bin/mako-run"))))',
        'real_target = os.path.realpath(logical_target) if os.path.exists(logical_target) else logical_target',
        'os.makedirs(os.path.dirname(real_target), exist_ok=True)',
        'bak_name = "mako-run.bak"',
        'bak_file = os.path.join(bak_dir, bak_name)',
        'def record_manifest(orig_mode):',
        '    mf_path = os.path.join(bak_dir, "manifest.json")',
        '    mf = json.load(open(mf_path, "r", encoding="utf-8")) if os.path.isfile(mf_path) else {',
        '        "backup_id": stamp, "created_at": datetime.datetime.now().isoformat(timespec="seconds"), "command": cmd_name, "files": []',
        '    }',
        '    mf["files"].append({"original_path": real_target, "logical_path": logical_target, "kind": "mako_wrapper", "backup_name": bak_name, "mode": orig_mode})',
        '    with open(mf_path, "w", encoding="utf-8") as fh:',
        '        json.dump(mf, fh, indent=2)',
        'script_text = None',
        'if hasattr(svc, "_generate_script_content_for_profile") and hasattr(svc, "_get_profile_data"):',
        '    script_text = svc._generate_script_content_for_profile(svc._get_profile_data())',
        'elif hasattr(svc, "_generate_script_content") and hasattr(svc, "get_config"):',
        '    cfg_res = svc.get_config()',
        '    cfg_data = cfg_res.get("config") if isinstance(cfg_res, dict) else None',
        '    if isinstance(cfg_data, dict):',
        '        script_text = svc._generate_script_content(cfg_data)',
        'if not isinstance(script_text, str) or not script_text.strip():',
        '    if hasattr(svc, "update_mako_script_from_profile_data") and hasattr(svc, "_get_profile_data"):',
        '        had_orig = os.path.isfile(real_target)',
        '        orig_mode = (os.stat(real_target).st_mode & 0o777) if had_orig else 0o755',
        '        if had_orig:',
        '            shutil.copy2(real_target, bak_file)',
        '        try:',
        '            res = svc.update_mako_script_from_profile_data(svc._get_profile_data())',
        '            if isinstance(res, dict) and not res.get("success", True):',
        '                raise RuntimeError(f"ConfigurationService failed to update mako-run: {res}")',
        '            if not os.path.isfile(real_target):',
        '                raise RuntimeError("ConfigurationService did not create mako-run")',
        '            os.chmod(real_target, 0o755)',
        '            if shutil.which("bash"):',
        '                chk = subprocess.run(["bash", "-n", real_target], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)',
        '                if chk.returncode != 0:',
        '                    raise RuntimeError(f"Generated mako-run failed bash -n validation: {chk.stderr.strip()}")',
        '        except Exception:',
        '            if had_orig and os.path.isfile(bak_file):',
        '                rb_tmp = real_target + ".steamos_tune.rb.tmp"',
        '                shutil.copy2(bak_file, rb_tmp)',
        '                os.chmod(rb_tmp, orig_mode)',
        '                os.replace(rb_tmp, real_target)',
        '                os.unlink(bak_file)',
        '            elif not had_orig and os.path.isfile(real_target):',
        '                os.unlink(real_target)',
        '            raise',
        '        if had_orig:',
        '            record_manifest(orig_mode)',
        '        print(f"Regenerated {logical_target} via ConfigurationService (chmod 0755, bash -n OK)")',
        '        sys.exit(0)',
        '    print("ConfigurationService wrapper generator unavailable; skipping mako-run regeneration.")',
        '    sys.exit(0)',
        'script_norm = script_text.replace("\\r\\n", "\\n")',
        'if not script_norm.endswith("\\n"):',
        '    script_norm += "\\n"',
        'tmp_p = real_target + ".steamos_tune.tmp"',
        'with open(tmp_p, "w", encoding="utf-8", newline="\\n") as fh:',
        '    fh.write(script_norm)',
        'os.chmod(tmp_p, 0o755)',
        'if shutil.which("bash"):',
        '    chk = subprocess.run(["bash", "-n", tmp_p], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)',
        '    if chk.returncode != 0:',
        '        os.unlink(tmp_p)',
        '        raise RuntimeError(f"Generated mako-run failed bash -n validation: {chk.stderr.strip()}")',
        'if os.path.isfile(real_target):',
        '    orig_mode = os.stat(real_target).st_mode & 0o777',
        '    shutil.copy2(real_target, bak_file)',
        '    record_manifest(orig_mode)',
        'os.replace(tmp_p, real_target)',
        'print(f"Regenerated {logical_target} (chmod 0755, bash -n OK)")',
        'PY',
    ]


def _mako_run_needs_regen(mako: dict[str, Any]) -> bool:
    """Return True when MAKO is installed and `~/.local/bin/mako-run` is missing (`None`/`present=False`) or drifted."""
    mako_installed = bool(
        mako.get("installed")
        or mako.get("decky_installed")
        or mako.get("renderer_installed")
        or mako.get("plugin_version")
        or mako.get("renderer_version")
    )
    if not mako_installed:
        return False
    mr = mako.get("mako_run")
    if not isinstance(mr, dict) or not mr.get("present"):
        return True
    older_sec = float(mr.get("older_by_sec") or 0.0)
    exp_fmt = mr.get("expected_wrapper_format")
    cur_fmt = mr.get("wrapper_format")
    return bool(older_sec > 60.0 or (exp_fmt and cur_fmt != exp_fmt))


_mako_run_needs_regeneration = _mako_run_needs_regen


def format_live_verify_reminder(host: str) -> str:
    """Return the mandatory post-apply live in-game verification reminder block."""
    return (
        "Next step (verify live in-game):\n"
        f"  Launch each tuned game and run: steamos-tune live {host}\n"
        "  Confirm real FPS/headroom, MAKO FG active, /dev/ntsync, FSR 4 DLL loaded,\n"
        "  zero `mangoapp` CPU hog, and no hidden FPS cap -- never assume config edits worked without testing live!"
    )


def _bash_mako_stage_block(mako_ver: str) -> list[str]:
    mako_ver = re.sub(r"^(?:plugin-|render-)?v*", "", mako_ver)
    mako_url = f"https://github.com/eugeniosegala/MAKO/releases/download/plugin-v{mako_ver}/MAKO-Decky-v{mako_ver}.zip"
    return [
        f'echo "--- Staging MAKO v{mako_ver} ---"',
        f'curl -fL --retry 3 -o "$STAGE/downloads/MAKO-Decky-v{mako_ver}.zip" {shlex.quote(mako_url)}',
        'rm -rf "$STAGE/Mako" "$STAGE/mako_tmp" && mkdir -p "$STAGE/mako_tmp"',
        f'unzip -q "$STAGE/downloads/MAKO-Decky-v{mako_ver}.zip" -d "$STAGE/mako_tmp/"',
        'if [ -f "$STAGE/mako_tmp/plugin.json" ]; then',
        '  mv "$STAGE/mako_tmp" "$STAGE/Mako"',
        'else',
        '  for cand in "$STAGE/mako_tmp"/*/; do',
        '    if [ -f "${cand}plugin.json" ]; then mv "${cand%/}" "$STAGE/Mako"; break; fi',
        '  done',
        '  rm -rf "$STAGE/mako_tmp"',
        'fi',
    ]


def _bash_mako_user_block(mako_ver: str, command_name: str = "update") -> list[str]:
    mako_ver = re.sub(r"^(?:plugin-|render-)?v*", "", mako_ver)
    return [
        f'echo "--- Installing MAKO Renderer v{mako_ver} + Flatpak layer ---"',
        '[ -d "$HOME/.config/mako-render" ] && cp -a "$HOME/.config/mako-render" "$BAK/mako-render-config" || true',
        *_bash_mako_stage_block(mako_ver),
        'python3 - <<\'PY\'',
        'import sys, types, logging, json, os',
        'logging.basicConfig(level=logging.INFO)',
        'home = os.path.expanduser("~")',
        'stage = os.path.join(home, ".local/share/steamos-tune/stage/Mako")',
        'm = types.ModuleType("decky")',
        'm.DECKY_USER_HOME = home',
        'm.DECKY_PLUGIN_DIR = stage',
        'm.logger = logging.getLogger("steamos_tune_mako")',
        'sys.modules["decky"] = m',
        'sys.path.insert(0, stage)',
        'sys.path.insert(0, os.path.join(stage, "py_modules"))',
        'from mako_plugin.installation import InstallationService',
        'from mako_plugin.flatpak_service import FlatpakService',
        'res = InstallationService().install()',
        'print("MAKO_INSTALL:", json.dumps(res))',
        'if not res.get("success"): sys.exit(1)',
        'ref = FlatpakService().refresh_installed_extensions()',
        'print("MAKO_FLATPAK:", json.dumps(ref))',
        'PY',
        '"$HOME/.local/share/mako-render/bin/mako-cli" prepare-mako-fg || true',
        '"$HOME/.local/share/mako-render/bin/mako-cli" validate',
        *_bash_mako_regenerate_wrapper_block(prefer_staged=True, command_name=command_name),
    ]


def _bash_mako_refresh_flatpak_block() -> list[str]:
    return [
        'python3 - <<\'PY\'',
        'import sys, types, logging, json, os',
        'home = os.path.expanduser("~")',
        'plug = os.path.join(home, "homebrew/plugins/Mako")',
        'm = types.ModuleType("decky")',
        'm.DECKY_USER_HOME = home; m.DECKY_PLUGIN_DIR = plug; m.logger = logging.getLogger("mako")',
        'sys.modules["decky"] = m',
        'sys.path.insert(0, plug); sys.path.insert(0, os.path.join(plug, "py_modules"))',
        'from mako_plugin.flatpak_service import FlatpakService',
        'print(json.dumps(FlatpakService().refresh_installed_extensions()))',
        'PY',
    ]


def _bash_mako_root_block(mako_ver: str) -> list[str]:
    return [
        f'echo "--- Deploying MAKO Decky plugin v{mako_ver} ---"',
        'sudo mkdir -p "$HOME/homebrew/plugins"',
        '[ -d "$HOME/homebrew/plugins/Mako" ] && sudo cp -a "$HOME/homebrew/plugins/Mako" "$BAK/Mako-prev" || true',
        'sudo rm -rf "$HOME/homebrew/plugins/Mako"',
        'sudo cp -a "$STAGE/Mako" "$HOME/homebrew/plugins/Mako"',
        'sudo chown -R "$U:$U" "$HOME/homebrew/plugins/Mako"',
        'sudo chown root:root "$HOME/homebrew/plugins/Mako" "$HOME/homebrew/plugins/Mako/plugin.json"',
    ]


def _bash_helix_user_block(hm_ver: str) -> list[str]:
    hm_ver = hm_ver.lstrip("v")
    hm_url = f"https://github.com/PeroTuncay/DeckyHelixSRManager/releases/download/v{hm_ver}/HelixSR-Manager.zip"
    return [
        f'echo "--- Staging HelixSR Manager v{hm_ver} ---"',
        f'curl -fL --retry 3 -o "$STAGE/downloads/HelixSR-Manager-v{hm_ver}.zip" {shlex.quote(hm_url)}',
        'rm -rf "$STAGE/HelixSR-Manager" "$STAGE/helix_tmp" && mkdir -p "$STAGE/helix_tmp"',
        f'unzip -q "$STAGE/downloads/HelixSR-Manager-v{hm_ver}.zip" -d "$STAGE/helix_tmp/"',
        'if [ -f "$STAGE/helix_tmp/plugin.json" ]; then',
        '  mv "$STAGE/helix_tmp" "$STAGE/HelixSR-Manager"',
        'else',
        '  for cand in "$STAGE/helix_tmp"/*/; do',
        '    if [ -f "${cand}plugin.json" ]; then mv "${cand%/}" "$STAGE/HelixSR-Manager"; break; fi',
        '  done',
        '  rm -rf "$STAGE/helix_tmp"',
        'fi',
    ]


def _bash_helix_root_block(hm_ver: str) -> list[str]:
    return [
        f'echo "--- Deploying HelixSR Manager plugin v{hm_ver} ---"',
        'sudo mkdir -p "$HOME/homebrew/plugins"',
        '[ -d "$HOME/homebrew/plugins/HelixSR-Manager" ] && sudo cp -a "$HOME/homebrew/plugins/HelixSR-Manager" "$BAK/HelixSR-Manager-prev" || true',
        'sudo rm -rf "$HOME/homebrew/plugins/HelixSR-Manager"',
        'sudo cp -a "$STAGE/HelixSR-Manager" "$HOME/homebrew/plugins/HelixSR-Manager"',
        'sudo chown -R "$U:$U" "$HOME/homebrew/plugins/HelixSR-Manager"',
        'sudo chown root:root "$HOME/homebrew/plugins/HelixSR-Manager" "$HOME/homebrew/plugins/HelixSR-Manager/plugin.json"',
    ]


def _bash_optiscaler_repair_block(fix_paths: list[str], command_name: str = "update") -> list[str]:
    safe_paths = [p for p in fix_paths if not is_anticheat_game_path(p)]
    if not safe_paths:
        return []
    path_words = " ".join(_bash_path_expr(p) for p in safe_paths)
    return [
        f"for INI in {path_words}; do",
        '  if [ -f "$INI" ]; then',
        f'    python3 - "$INI" "$BAK" "$STAMP" {shlex.quote(command_name)} <<\'PY\'',
        'import datetime, json, os, re, shutil, sys',
        'logical_ini = os.path.abspath(sys.argv[1])',
        'ini_path, bak_dir, stamp, cmd_name = os.path.realpath(logical_ini), sys.argv[2], sys.argv[3], sys.argv[4]',
        'gdir = os.path.dirname(os.path.abspath(ini_path))',
        'for ac_dir in ("EasyAntiCheat", "BattlEye", "GameGuard"):',
        '    if os.path.isdir(os.path.join(gdir, ac_dir)) or os.path.isdir(os.path.join(os.path.dirname(gdir), ac_dir)):',
        '        print(f"[anti-cheat-skip] Skipping {ini_path} ({ac_dir} detected)")',
        '        sys.exit(0)',
        'safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.abspath(ini_path)).strip("_") + ".bak"',
        'shutil.copy2(ini_path, os.path.join(bak_dir, safe_name))',
        'mf_path = os.path.join(bak_dir, "manifest.json")',
        'mf = json.load(open(mf_path, "r", encoding="utf-8")) if os.path.isfile(mf_path) else {',
        '    "backup_id": stamp, "created_at": datetime.datetime.now().isoformat(timespec="seconds"), "command": cmd_name, "files": []',
        '}',
        'mf["files"].append({"original_path": os.path.abspath(ini_path), "logical_path": logical_ini, "kind": "optiscaler", "backup_name": safe_name, "mode": os.stat(ini_path).st_mode & 0o777})',
        'with open(mf_path, "w", encoding="utf-8") as f:',
        '    json.dump(mf, f, indent=2)',
        'with open(ini_path, "rb") as f:',
        '    raw = f.read()',
        'eol = "\\r\\n" if b"\\r\\n" in raw else "\\n"',
        'text = raw.decode("utf-8", errors="surrogateescape")',
        'had_nl = text.endswith("\\n")',
        'lines = [ln.rstrip("\\r") for ln in text.split("\\n")]',
        'if had_nl and lines and lines[-1] == "":',
        '    lines.pop()',
        'sec = ""',
        'saw_dx12 = saw_dx11 = saw_idx = False',
        'out = []',
        'for ln in lines:',
        '    m = re.match(r"^\\s*\\[([^\\]]+)\\]\\s*$", ln)',
        '    if m:',
        '        sec = m.group(1).strip().lower()',
        '        out.append(ln)',
        '    elif re.match(r"^\\s*Dx12Upscaler\\s*=", ln, re.I):',
        '        out.append("Dx12Upscaler=ffx"); saw_dx12 = True',
        '    elif re.match(r"^\\s*Dx11Upscaler\\s*=", ln, re.I):',
        '        out.append("Dx11Upscaler=ffx_12"); saw_dx11 = True',
        '    elif sec == "fsr" and re.match(r"^\\s*UpscalerIndex\\s*=", ln, re.I):',
        '        out.append("UpscalerIndex=0"); saw_idx = True',
        '    else:',
        '        out.append(ln)',
        'if not saw_dx12 or not saw_dx11:',
        '    miss = ([] if saw_dx12 else ["Dx12Upscaler=ffx"]) + ([] if saw_dx11 else ["Dx11Upscaler=ffx_12"])',
        '    uh = next((i for i, l in enumerate(out) if re.match(r"^\\s*\\[upscalers\\]\\s*$", l, re.I)), None)',
        '    if uh is not None:',
        '        out[uh + 1:uh + 1] = miss',
        '    else:',
        '        out = ["[Upscalers]", *miss, *([""] if out and out[0].strip() else []), *out]',
        'if not saw_idx:',
        '    fh = next((i for i, l in enumerate(out) if re.match(r"^\\s*\\[fsr\\]\\s*$", l, re.I)), None)',
        '    if fh is not None:',
        '        out.insert(fh + 1, "UpscalerIndex=0")',
        '    else:',
        '        if out and out[-1].strip(): out.append("")',
        '        out.extend(["[FSR]", "UpscalerIndex=0"])',
        'res = eol.join(out) + (eol if (had_nl or not raw) else "")',
        'tmp_path = ini_path + ".steamos_tune.tmp"',
        'with open(tmp_path, "wb") as f:',
        '    f.write(res.encode("utf-8", errors="surrogateescape"))',
        'shutil.copymode(ini_path, tmp_path)',
        'os.replace(tmp_path, ini_path)',
        'print(f"Repaired HLX FSR 4 Lite in {ini_path}")',
        'PY',
        '  fi',
        'done',
    ]


def _bash_sysctl_root_block(configure_sysctl: bool = True, enable_lavd: bool = False) -> list[str]:
    out: list[str] = []
    if configure_sysctl:
        out += [
            'echo "--- Configuring /etc/sysctl.d/99-gaming.conf ---"',
            "sudo tee /etc/sysctl.d/99-gaming.conf >/dev/null <<'EOF'",
            "# Gaming VM tuning applied by steamos-tune",
            "vm.swappiness=10",
            "vm.compaction_proactiveness=0",
            "vm.page_lock_unfairness=1",
            "EOF",
            "sudo sysctl --system | grep -E 'swappiness|compaction_proactiveness|page_lock_unfairness' || true",
        ]
    if enable_lavd:
        out += [
            'if command -v steamosctl >/dev/null 2>&1; then',
            '  echo "--- Enabling SteamOS scx_lavd CPU scheduler ---"',
            '  sudo steamosctl set-cpu-scheduler lavd || steamosctl set-cpu-scheduler lavd || true',
            'fi',
        ]
    return out


def _bash_decky_restart_root_block() -> list[str]:
    return [
        'echo "--- Restarting Decky Loader (plugin_loader.service) ---"',
        'sudo systemctl restart plugin_loader.service',
        'sleep 2',
        'systemctl is-active plugin_loader.service',
    ]


# ---------------------------------------------------------------------------
# Incremental Updater (`steamos-tune update`)
# ---------------------------------------------------------------------------

def build_update_plan(
    data: dict[str, Any],
    hw: HardwareProfile,
    upstream: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Compute a concrete, minimal list of user-space and root updates."""
    plan: dict[str, Any] = {
        "user_steps": [],
        "root_steps": [],
        "mako_target": None,
        "mako_update_decky": False,
        "mako_update_renderer": False,
        "helix_mgr_target": None,
        "ge_proton_target": None,
        "optiscaler_fix_paths": [],
        "restore_sysctl": False,
        "restart_decky": False,
        "update_system_flatpaks": False,
        "update_user_flatpaks": False,
        "prepare_mako_shaders": False,
        "refresh_mako_flatpak": False,
        "regenerate_mako_run": False,
    }

    # 1. MAKO (Decky plugin + native Renderer + Flatpak extension + shaders + mako-run wrapper)
    mako = data.get("mako", {})
    up_mako = upstream.get("mako") or {}
    if mako.get("installed"):
        cur_p = (mako.get("plugin_version") or "").lstrip("v")
        cur_r = (mako.get("renderer_version") or "").lstrip("v")
        latest_m = re.sub(r"^(?:plugin-|render-)?v*", "", up_mako.get("version") or "") or None
        need_decky = bool(latest_m and (not cur_p or _norm_ver(latest_m) > _norm_ver(cur_p)))
        # Never downgrade a newer locally-installed Decky plugin; sync Renderer up to the highest version.
        renderer_target = latest_m
        if cur_p and (not renderer_target or _norm_ver(cur_p) > _norm_ver(renderer_target)):
            renderer_target = cur_p
        need_renderer = bool(
            renderer_target
            and (
                not cur_r
                or _norm_ver(renderer_target) > _norm_ver(cur_r)
                or (need_decky and _norm_ver(cur_r) != _norm_ver(renderer_target))
            )
        )
        if need_decky or need_renderer:
            target_m = latest_m if need_decky else renderer_target
            plan["mako_target"] = target_m
            plan["mako_update_decky"] = need_decky
            plan["mako_update_renderer"] = need_renderer
            if need_renderer:
                plan["regenerate_mako_run"] = True
                plan["user_steps"].append(
                    f"Install MAKO Renderer v{target_m} + refresh Flatpak VulkanLayer + pre-compile shaders + regenerate `~/.local/bin/mako-run`"
                )
            elif need_decky:
                plan["user_steps"].append(f"Download & stage MAKO Decky plugin v{target_m}")
                if mako.get("shaders_state") != "ready":
                    plan["prepare_mako_shaders"] = True
                    plan["user_steps"].append("Pre-compile MAKO FG GPU shaders (`mako-cli prepare-mako-fg`)")
                heroic_rt = data.get("flatpak", {}).get("heroic_runtime_branch")
                if heroic_rt and heroic_rt not in (mako.get("flatpak_branches") or []):
                    plan["refresh_mako_flatpak"] = True
                    plan["user_steps"].append(f"Install/refresh MAKO Flatpak VulkanLayer for runtime `{heroic_rt}`")
                if _mako_run_needs_regen(mako):
                    plan["regenerate_mako_run"] = True
                    plan["user_steps"].append("Regenerate `~/.local/bin/mako-run` launch wrapper via MAKO `ConfigurationService`")
            if need_decky:
                plan["root_steps"].append(f"Update MAKO Decky plugin ({cur_p or 'missing'} -> {target_m})")
                plan["restart_decky"] = True
        else:
            if mako.get("shaders_state") != "ready":
                plan["prepare_mako_shaders"] = True
                plan["user_steps"].append("Pre-compile MAKO FG GPU shaders (`mako-cli prepare-mako-fg`)")
            heroic_rt = data.get("flatpak", {}).get("heroic_runtime_branch")
            if heroic_rt and heroic_rt not in (mako.get("flatpak_branches") or []):
                plan["refresh_mako_flatpak"] = True
                plan["user_steps"].append(f"Install/refresh MAKO Flatpak VulkanLayer for runtime `{heroic_rt}`")
            if _mako_run_needs_regen(mako):
                plan["regenerate_mako_run"] = True
                plan["user_steps"].append("Regenerate `~/.local/bin/mako-run` launch wrapper via MAKO `ConfigurationService`")

    # 2. HelixSR Manager Decky plugin
    cur_hm = data.get("games", {}).get("helixsr_manager_version")
    up_hm = upstream.get("helixsr_manager") or {}
    if cur_hm and up_hm.get("version") and _norm_ver(up_hm["version"]) > _norm_ver(cur_hm):
        plan["helix_mgr_target"] = up_hm["version"]
        plan["root_steps"].append(f"Update HelixSR Manager plugin ({cur_hm} -> {up_hm['version']})")
        plan["restart_decky"] = True

    # 3. GE-Proton (Steam + Heroic Flatpak copy)
    up_ge = upstream.get("ge_proton") or {}
    if up_ge.get("tag"):
        proton = data.get("proton", {})
        ge_tokens = []
        for item in proton.get("steam_custom_tools", []) + proton.get("heroic_protons", []):
            tok = _extract_ge_token(item.get("version", "")) or _extract_ge_token(item.get("dir", ""))
            if tok:
                ge_tokens.append(tok)
        best_ge = max(ge_tokens, key=_norm_ver) if ge_tokens else None
        if not best_ge or _norm_ver(up_ge["tag"]) > _norm_ver(best_ge):
            plan["ge_proton_target"] = up_ge["tag"]
            plan["user_steps"].append(f"Download & verify {up_ge['tag']} (Steam compatibilitytools.d + Heroic sandbox copy)")

    # 4. HelixSR OptiScaler.ini drift repair (anti-cheat safe; DX12 ffx + DX11 ffx_12 + [FSR] UpscalerIndex=0)
    if cur_hm:
        for o in data.get("games", {}).get("optiscaler", []):
            p = o.get("path") or ""
            if is_anticheat_game_path(p):
                continue
            dx12_bad = (o.get("dx12") or "").lower() != "ffx"
            dx11_val = (o.get("dx11") or "").lower()
            dx11_bad = dx11_val not in ("", "auto", "ffx_12", "ffx")
            idx_bad = (o.get("fsr_index") or "") != "0"
            if dx12_bad or dx11_bad or idx_bad:
                plan["optiscaler_fix_paths"].append(p)
        if plan["optiscaler_fix_paths"]:
            plan["user_steps"].append(
                f"Re-apply HLX FSR 4 Lite (`Dx12Upscaler=ffx`, `Dx11Upscaler=ffx_12`, `UpscalerIndex=0`) to {len(plan['optiscaler_fix_paths'])} OptiScaler.ini file(s)"
            )

    # 5. Kernel VM sysctl (wiped by SteamOS A/B updates)
    sysctl = data.get("tuning", {}).get("sysctl", {})
    if (
        (sysctl.get("vm.swappiness") and int(sysctl["vm.swappiness"]) > 20)
        or (sysctl.get("vm.compaction_proactiveness") and int(sysctl["vm.compaction_proactiveness"]) > 0)
    ):
        plan["restore_sysctl"] = True
        plan["root_steps"].append("Restore /etc/sysctl.d/99-gaming.conf (swappiness=10, compaction_proactiveness=0, page_lock_unfairness=1)")

    # 6. Decky Loader dead service recovery
    decky = data.get("decky", {})
    if decky.get("plugins") and not decky.get("service_active"):
        plan["restart_decky"] = True
        plan["root_steps"].append("Restart inactive `plugin_loader.service`")

    # 7. Flatpaks: system Flatpaks ONLY piggyback when a root pass is already required
    fp = data.get("flatpak", {})
    has_flatpaks = bool(fp.get("heroic_version") or fp.get("mesa_gl_versions") or mako.get("flatpak_branches"))
    if has_flatpaks or plan["user_steps"]:
        plan["update_user_flatpaks"] = True
        plan["user_steps"].append("Update user Flatpaks & prune unused user runtimes")
    if plan["root_steps"]:
        plan["update_system_flatpaks"] = True
        plan["root_steps"].append("Update system Flatpaks & prune unused system runtimes")

    return plan


def _build_remote_user_script(plan: dict[str, Any], gh_token: str | None = None) -> str:
    """Build a self-contained, backup-first bash script for user-space updates + optional root staging."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'STAMP="$(date +%Y%m%d_%H%M%S)"',
        'WORK="$HOME/.local/share/steamos-tune"',
        'BAK="$WORK/backups/$STAMP"',
        'STAGE="$WORK/stage"',
        'mkdir -p "$BAK" "$STAGE/downloads"',
        'echo "=== steamos-tune: user-space update pass ==="',
    ]

    ge_tag = plan.get("ge_proton_target")
    if ge_tag:
        lines += _bash_ge_proton_block(ge_tag)

    mako_ver = plan.get("mako_target")
    mako_do_renderer = plan.get("mako_update_renderer", bool(mako_ver))
    mako_do_decky = plan.get("mako_update_decky", bool(mako_ver))
    if mako_ver and mako_do_renderer:
        lines += _bash_mako_user_block(mako_ver, command_name="update")
    else:
        if mako_ver and mako_do_decky:
            lines += _bash_mako_stage_block(mako_ver)
        if plan.get("prepare_mako_shaders"):
            lines.append('"$HOME/.local/share/mako-render/bin/mako-cli" prepare-mako-fg || true')
        if plan.get("refresh_mako_flatpak"):
            lines += _bash_mako_refresh_flatpak_block()
        if plan.get("regenerate_mako_run"):
            lines += _bash_mako_regenerate_wrapper_block(
                prefer_staged=bool(mako_ver and mako_do_decky),
                command_name="update",
            )

    hm_ver = plan.get("helix_mgr_target")
    if hm_ver:
        lines += _bash_helix_user_block(hm_ver)

    fix_paths = plan.get("optiscaler_fix_paths") or []
    if fix_paths:
        lines += _bash_optiscaler_repair_block(fix_paths, command_name="update")

    if plan.get("update_user_flatpaks"):
        lines += [
            'if command -v flatpak >/dev/null 2>&1; then',
            '  echo "--- Updating user Flatpaks ---"',
            '  flatpak update --user --assumeyes || true',
            '  flatpak uninstall --user --unused --assumeyes || true',
            'fi',
        ]

    if plan.get("root_steps"):
        root_lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            'U="$(whoami)"',
            'WORK="$HOME/.local/share/steamos-tune"',
            'BAK="$WORK/backups/root_$(date +%Y%m%d_%H%M%S)"',
            'STAGE="$WORK/stage"',
            'mkdir -p "$BAK"',
            'echo "=== steamos-tune: root update pass ==="',
        ]
        if mako_ver and mako_do_decky:
            root_lines += _bash_mako_root_block(mako_ver)
        if hm_ver:
            root_lines += _bash_helix_root_block(hm_ver)
        if plan.get("restore_sysctl"):
            root_lines += _bash_sysctl_root_block(configure_sysctl=True, enable_lavd=False)
        if plan.get("update_system_flatpaks"):
            root_lines += [
                'if command -v flatpak >/dev/null 2>&1; then',
                '  echo "--- Updating system Flatpaks ---"',
                '  sudo flatpak update --system --assumeyes || true',
                '  sudo flatpak uninstall --system --unused --assumeyes || true',
                'fi',
            ]
        if plan.get("restart_decky"):
            root_lines += _bash_decky_restart_root_block()
        root_lines += [
            'rm -rf "$STAGE/downloads" "$STAGE/Mako" "$STAGE/HelixSR-Manager" "$STAGE/helix_tmp" "$STAGE/mako_tmp"',
            'echo "STEAMOS_TUNE_ROOT_UPDATES_OK"',
        ]

        lines += [
            "cat > \"$WORK/update_root.sh\" <<'ROOTEOF'",
            *root_lines,
            "ROOTEOF",
            'chmod +x "$WORK/update_root.sh"',
        ]
    else:
        lines += [
            'rm -f "$WORK/update_root.sh"',
            'rm -rf "$STAGE/downloads" "$STAGE/Mako" "$STAGE/HelixSR-Manager" "$STAGE/helix_tmp" "$STAGE/mako_tmp"',
        ]

    lines.append('echo "STEAMOS_TUNE_USER_UPDATES_OK"')
    return "\n".join(lines) + "\n"


def apply_updates(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    data: dict[str, Any],
    hw: HardwareProfile,
    upstream: dict[str, dict[str, str]],
    dry_run: bool = False,
    skip_root: bool = False,
    batch_mode: bool = False,
    as_json: bool = False,
) -> int:
    """Plan and optionally execute user-space and interactive root updates over SSH."""
    plan = build_update_plan(data, hw, upstream)

    if as_json and dry_run:
        print(json.dumps({"host": host, "command": "update", "dry_run": True, "plan": plan}, indent=2))
        return 0

    print("=== steamos-tune :: Update Plan ===")
    print("User-space steps (no sudo):")
    if plan["user_steps"]:
        for s in plan["user_steps"]:
            print(f"  - {s}")
    else:
        print("  - (none)")

    if plan["root_steps"]:
        print("Root steps (via interactive `ssh -t` + `~/.local/share/steamos-tune/update_root.sh`):")
        for s in plan["root_steps"]:
            print(f"  - {s}")
    else:
        print("Root steps: none (no sudo required)")

    if dry_run:
        print("\n[DRY-RUN] No changes were made on the remote device.")
        return 0

    if not plan["user_steps"] and not plan["root_steps"]:
        print("\nEverything is already up to date. No remote changes needed.")
        return 0

    user_script = _build_remote_user_script(plan)
    cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, interactive_tty=False, batch_mode=batch_mode)
    cmd += ["--", host, "tr -d '\\r' | bash -s"]
    print("\nRunning user-space updates over SSH...")
    proc = subprocess.run(cmd, input=user_script.encode("utf-8"))
    if proc.returncode != 0:
        print(f"User-space update failed (exit {proc.returncode}).", file=sys.stderr)
        return proc.returncode

    if not plan["root_steps"]:
        print("\nAll user-space updates completed cleanly (no sudo/root changes required)!")
        print("\n" + format_live_verify_reminder(host))
        return 0

    if skip_root:
        print("\n[--no-root] Skipped root step. Run manually on the device anytime:")
        print("  bash ~/.local/share/steamos-tune/update_root.sh")
        print("\n" + format_live_verify_reminder(host))
        return 0

    print("\nRunning root updates via interactive SSH (enter your Deck sudo password when prompted)...")
    root_cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, interactive_tty=True, batch_mode=False)
    root_cmd += ["--", host, "bash ~/.local/share/steamos-tune/update_root.sh"]
    rproc = subprocess.run(root_cmd)
    if rproc.returncode != 0:
        print(f"Root update script exited with code {rproc.returncode}.", file=sys.stderr)
        return rproc.returncode

    print("\nAll updates completed cleanly!")
    print("\n" + format_live_verify_reminder(host))
    return 0
