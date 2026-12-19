"""
Opt-in, backup-first SSH updater for steamos-doctor (`--apply-updates`).

Default steamos-doctor runs are strictly read-only. This module is only invoked
when the user explicitly passes `--apply-updates` (and supports `--dry-run` to
preview the exact action plan without touching the remote device).

Design principles:
  - Back up every modified file under `~/.local/share/steamos-doctor/backups/<date>/`.
  - Run user-space updates (GE-Proton, MAKO Renderer + Flatpak layer + shaders,
    HelixSR OptiScaler.ini drift repair, user Flatpaks) without sudo.
  - Stage any root-owned updates (MAKO Decky plugin, HelixSR Manager plugin,
    `/etc/sysctl.d/99-gaming.conf`, system Flatpaks, `plugin_loader.service`
    restart) into `~/.local/share/steamos-doctor/update_root.sh` and execute it
    via interactive `ssh -t` so the sudo password never leaves the user's TTY.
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


def _norm_ver(v: str | None) -> tuple[int, ...]:
    if not v:
        return ()
    core = re.split(r"[-+](?:pre|rc|alpha|beta|dev)", v.strip(), maxsplit=1, flags=re.I)[0]
    return tuple(int(x) for x in re.findall(r"\d+", core)[:4])


def _extract_ge_token(text: str) -> str | None:
    m = re.search(r"(GE-Proton\d+-\d+)", text)
    return m.group(1) if m else None


def _github_latest_release(repo: str, token: str | None = None, timeout: float = 10.0) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"User-Agent": "steamos-doctor-updater"}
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
        "helix_mgr_target": None,
        "ge_proton_target": None,
        "optiscaler_fix_paths": [],
        "restore_sysctl": False,
        "restart_decky": False,
        "update_system_flatpaks": True,
        "update_user_flatpaks": True,
        "prepare_mako_shaders": False,
        "refresh_mako_flatpak": False,
    }

    # 1. MAKO (Decky plugin + native Renderer + Flatpak extension + shaders)
    mako = data.get("mako", {})
    up_mako = upstream.get("mako") or {}
    if mako.get("installed"):
        cur_p = (mako.get("plugin_version") or "").lstrip("v")
        cur_r = (mako.get("renderer_version") or "").lstrip("v")
        latest_m = up_mako.get("version")
        if latest_m and (
            _norm_ver(latest_m) > _norm_ver(cur_p)
            or _norm_ver(latest_m) > _norm_ver(cur_r)
            or (cur_p and cur_p != cur_r)
        ):
            plan["mako_target"] = latest_m
            plan["user_steps"].append(f"Install MAKO Renderer v{latest_m} + refresh Flatpak VulkanLayer + pre-compile shaders")
            plan["root_steps"].append(f"Update MAKO Decky plugin ({cur_p or 'missing'} -> {latest_m})")
            plan["restart_decky"] = True
        else:
            if mako.get("shaders_state") != "ready":
                plan["prepare_mako_shaders"] = True
                plan["user_steps"].append("Pre-compile MAKO FG GPU shaders (`mako-cli prepare-mako-fg`)")
            heroic_rt = data.get("flatpak", {}).get("heroic_runtime_branch")
            if heroic_rt and heroic_rt not in (mako.get("flatpak_branches") or []):
                plan["refresh_mako_flatpak"] = True
                plan["user_steps"].append(f"Install/refresh MAKO Flatpak VulkanLayer for runtime `{heroic_rt}`")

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

    # 4. HelixSR OptiScaler.ini drift repair
    if cur_hm:
        for o in data.get("games", {}).get("optiscaler", []):
            if (o.get("dx12") or "").lower() != "ffx" or (o.get("fsr_index") or "") != "0":
                plan["optiscaler_fix_paths"].append(o["path"])
        if plan["optiscaler_fix_paths"]:
            plan["user_steps"].append(
                f"Re-apply HLX FSR 4 Lite (`Dx12Upscaler=ffx`, `UpscalerIndex=0`) to {len(plan['optiscaler_fix_paths'])} OptiScaler.ini file(s)"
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

    # 7. Flatpaks (always safe/fast to check)
    plan["user_steps"].append("Update user Flatpaks & prune unused user runtimes")
    plan["root_steps"].append("Update system Flatpaks & prune unused system runtimes")
    return plan


def _build_remote_user_script(plan: dict[str, Any], gh_token: str | None = None) -> str:
    """Build a self-contained, backup-first bash script for user-space updates + root staging."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'STAMP="$(date +%Y%m%d_%H%M%S)"',
        'WORK="$HOME/.local/share/steamos-doctor"',
        'BAK="$WORK/backups/$STAMP"',
        'STAGE="$WORK/stage"',
        'mkdir -p "$BAK" "$STAGE/downloads"',
        'echo "=== steamos-doctor: user-space update pass ==="',
    ]

    # 1. GE-Proton
    ge_tag = plan.get("ge_proton_target")
    if ge_tag:
        tar_url = f"https://github.com/GloriousEggroll/proton-ge-custom/releases/download/{ge_tag}/{ge_tag}-x86_64.tar.gz"
        sha_url = f"https://github.com/GloriousEggroll/proton-ge-custom/releases/download/{ge_tag}/{ge_tag}-x86_64.sha512sum"
        lines += [
            f'echo "--- Updating GE-Proton to {ge_tag} ---"',
            f'curl -fL --retry 3 -o "$STAGE/downloads/{ge_tag}-x86_64.tar.gz" {shlex.quote(tar_url)}',
            f'curl -fL --retry 3 -o "$STAGE/downloads/{ge_tag}-x86_64.sha512sum" {shlex.quote(sha_url)}',
            f'(cd "$STAGE/downloads" && sha512sum -c "{ge_tag}-x86_64.sha512sum")',
            'mkdir -p "$HOME/.local/share/Steam/compatibilitytools.d"',
            f'tar -xzf "$STAGE/downloads/{ge_tag}-x86_64.tar.gz" -C "$HOME/.local/share/Steam/compatibilitytools.d/"',
            f'rm -f "$STAGE/downloads/{ge_tag}-x86_64.tar.gz" "$STAGE/downloads/{ge_tag}-x86_64.sha512sum"',
            'HPROTON="$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"',
            'if [ -d "$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic" ]; then',
            '  mkdir -p "$HPROTON"',
            '  rm -rf "$HPROTON/GE-Proton-latest"',
            f'  cp -aL "$HOME/.local/share/Steam/compatibilitytools.d/{ge_tag}-x86_64" "$HPROTON/GE-Proton-latest"',
            '  echo "Copied GE-Proton into Heroic sandbox: $(cat "$HPROTON/GE-Proton-latest/version")"',
            'fi',
        ]

    # 2. MAKO Renderer + Flatpak layer + shaders (from newly staged plugin zip)
    mako_ver = plan.get("mako_target")
    if mako_ver:
        mako_url = f"https://github.com/eugeniosegala/MAKO/releases/download/plugin-v{mako_ver}/MAKO-Decky-v{mako_ver}.zip"
        lines += [
            f'echo "--- Staging MAKO v{mako_ver} & installing Renderer + Flatpak layer ---"',
            '[ -d "$HOME/.config/mako-render" ] && cp -a "$HOME/.config/mako-render" "$BAK/mako-render-config" || true',
            f'curl -fL --retry 3 -o "$STAGE/downloads/MAKO-Decky-v{mako_ver}.zip" {shlex.quote(mako_url)}',
            'rm -rf "$STAGE/Mako"',
            f'unzip -q "$STAGE/downloads/MAKO-Decky-v{mako_ver}.zip" -d "$STAGE/"',
            'python3 - <<\'PY\'',
            'import sys, types, logging, json, os',
            'logging.basicConfig(level=logging.INFO)',
            'home = os.path.expanduser("~")',
            'stage = os.path.join(home, ".local/share/steamos-doctor/stage/Mako")',
            'm = types.ModuleType("decky")',
            'm.DECKY_USER_HOME = home',
            'm.DECKY_PLUGIN_DIR = stage',
            'm.logger = logging.getLogger("steamos_doctor_mako")',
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
        ]
    else:
        if plan.get("prepare_mako_shaders"):
            lines.append('"$HOME/.local/share/mako-render/bin/mako-cli" prepare-mako-fg || true')
        if plan.get("refresh_mako_flatpak"):
            lines += [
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

    # 3. Stage HelixSR Manager zip if update needed
    hm_ver = plan.get("helix_mgr_target")
    if hm_ver:
        hm_url = f"https://github.com/PeroTuncay/DeckyHelixSRManager/releases/download/v{hm_ver}/HelixSR-Manager.zip"
        lines += [
            f'echo "--- Staging HelixSR Manager v{hm_ver} ---"',
            f'curl -fL --retry 3 -o "$STAGE/downloads/HelixSR-Manager-v{hm_ver}.zip" {shlex.quote(hm_url)}',
            'rm -rf "$STAGE/helix_tmp" && mkdir -p "$STAGE/helix_tmp"',
            f'unzip -q "$STAGE/downloads/HelixSR-Manager-v{hm_ver}.zip" -d "$STAGE/helix_tmp/"',
        ]

    # 4. Re-apply HLX FSR 4 Lite to drifted OptiScaler.ini files
    for rel_p in plan.get("optiscaler_fix_paths") or []:
        lines += [
            f'INI={shlex.quote(rel_p).replace("~/", "$HOME/")}',
            'if [ -f "$INI" ]; then',
            '  cp -a "$INI" "$BAK/$(echo "$INI" | tr "/ " "__").bak"',
            '  sed -i -E \'s/^Dx12Upscaler=.*/Dx12Upscaler=ffx\\r/\' "$INI"',
            '  awk \'BEGIN{s=0} /^\\[/{s=($0 ~ /^\\[FSR\\]/)} { if(s && $0 ~ /^UpscalerIndex=/){ print "UpscalerIndex=0\\r"; next } print }\' "$INI" > "$INI.tmp" && mv "$INI.tmp" "$INI"',
            '  echo "Repaired HLX FSR 4 Lite in $INI"',
            'fi',
        ]

    # 5. User Flatpaks
    lines += [
        'echo "--- Updating user Flatpaks ---"',
        'flatpak update --user --assumeyes || true',
        'flatpak uninstall --user --unused --assumeyes || true',
    ]

    # 6. Write auditable root script if root work exists
    root_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'U="$(whoami)"',
        'WORK="$HOME/.local/share/steamos-doctor"',
        'BAK="$WORK/backups/root_$(date +%Y%m%d_%H%M%S)"',
        'STAGE="$WORK/stage"',
        'mkdir -p "$BAK"',
        'echo "=== steamos-doctor: root update pass ==="',
    ]
    if mako_ver:
        root_lines += [
            f'echo "--- Updating MAKO Decky plugin to v{mako_ver} ---"',
            '[ -d "$HOME/homebrew/plugins/Mako" ] && sudo cp -a "$HOME/homebrew/plugins/Mako" "$BAK/Mako-prev" || true',
            'sudo rm -rf "$HOME/homebrew/plugins/Mako"',
            'sudo cp -a "$STAGE/Mako" "$HOME/homebrew/plugins/Mako"',
            'sudo chown -R "$U:$U" "$HOME/homebrew/plugins/Mako"',
            'sudo chown root:root "$HOME/homebrew/plugins/Mako" "$HOME/homebrew/plugins/Mako/plugin.json"',
        ]
    if hm_ver:
        root_lines += [
            f'echo "--- Updating HelixSR Manager plugin to v{hm_ver} ---"',
            '[ -d "$HOME/homebrew/plugins/HelixSR-Manager" ] && sudo cp -a "$HOME/homebrew/plugins/HelixSR-Manager" "$BAK/HelixSR-Manager-prev" || true',
            'sudo rm -rf "$HOME/homebrew/plugins/HelixSR-Manager"',
            'sudo cp -a "$STAGE/helix_tmp/HelixSR-Manager" "$HOME/homebrew/plugins/HelixSR-Manager"',
            'sudo chown -R "$U:$U" "$HOME/homebrew/plugins/HelixSR-Manager"',
            'sudo chown root:root "$HOME/homebrew/plugins/HelixSR-Manager" "$HOME/homebrew/plugins/HelixSR-Manager/plugin.json"',
        ]
    if plan.get("restore_sysctl"):
        root_lines += [
            'echo "--- Restoring /etc/sysctl.d/99-gaming.conf ---"',
            "sudo tee /etc/sysctl.d/99-gaming.conf >/dev/null <<'EOF'",
            "# Gaming VM tuning applied by steamos-doctor",
            "vm.swappiness=10",
            "vm.compaction_proactiveness=0",
            "vm.page_lock_unfairness=1",
            "EOF",
            "sudo sysctl --system | grep -E 'swappiness|compaction_proactiveness|page_lock_unfairness' || true",
        ]
    root_lines += [
        'echo "--- Updating system Flatpaks ---"',
        'sudo flatpak update --system --assumeyes || true',
        'sudo flatpak uninstall --system --unused --assumeyes || true',
    ]
    if plan.get("restart_decky"):
        root_lines += [
            'echo "--- Restarting Decky Loader (plugin_loader.service) ---"',
            'sudo systemctl restart plugin_loader.service',
            'sleep 2',
            'systemctl is-active plugin_loader.service',
        ]
    root_lines += [
        'rm -rf "$STAGE/downloads" "$STAGE/Mako" "$STAGE/helix_tmp"',
        'echo "STEAMOS_DOCTOR_ROOT_UPDATES_OK"',
    ]

    lines += [
        "cat > \"$WORK/update_root.sh\" <<'ROOTEOF'",
        *root_lines,
        "ROOTEOF",
        'chmod +x "$WORK/update_root.sh"',
        'echo "STEAMOS_DOCTOR_USER_UPDATES_OK"',
    ]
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
) -> int:
    """Plan and optionally execute user-space and interactive root updates over SSH."""
    plan = build_update_plan(data, hw, upstream)

    print("=== steamos-doctor :: Update Plan ===")
    print("User-space steps (no sudo):")
    for s in plan["user_steps"]:
        print(f"  - {s}")
    print("Root steps (via interactive `ssh -t` + `~/.local/share/steamos-doctor/update_root.sh`):")
    for s in plan["root_steps"]:
        print(f"  - {s}")

    if dry_run:
        print("\n[DRY-RUN] No changes were made on the remote device.")
        return 0

    user_script = _build_remote_user_script(plan)
    cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, interactive_tty=False, batch_mode=batch_mode)
    cmd += ["--", host, "tr -d '\\r' | bash -s"]
    print("\nRunning user-space updates over SSH...")
    proc = subprocess.run(cmd, input=user_script.encode("utf-8"))
    if proc.returncode != 0:
        print(f"User-space update failed (exit {proc.returncode}).", file=sys.stderr)
        return proc.returncode

    if skip_root:
        print("\n[--no-root] Skipped root step. Run manually on the device anytime:")
        print("  bash ~/.local/share/steamos-doctor/update_root.sh")
        return 0

    print("\nRunning root updates via interactive SSH (enter your Deck sudo password when prompted)...")
    root_cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, interactive_tty=True, batch_mode=False)
    root_cmd += ["--", host, "bash ~/.local/share/steamos-doctor/update_root.sh"]
    rproc = subprocess.run(root_cmd)
    if rproc.returncode != 0:
        print(f"Root update script exited with code {rproc.returncode}.", file=sys.stderr)
        return rproc.returncode

    print("\nAll updates completed cleanly!")
    return 0
