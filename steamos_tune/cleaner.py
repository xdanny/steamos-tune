"""
Safe, dry-run-first user-space storage & bloat cleaner (`steamos-tune clean`).

Categories (`--only trash,protons,flatpak,caches,orphans`):
  - `trash`   : Empties `~/.local/share/Trash/{files,info}` while keeping directory structure.
  - `protons` : Finds unreferenced older custom Protons in Steam `compatibilitytools.d` and
                Heroic `tools/proton`, strictly protecting every Proton referenced in Steam
                `config.vdf` / `localconfig.vdf` / `shortcuts.vdf`, Heroic `GamesConfig/*.json`
                / `config.json`, running `/proc` processes, `GE-Proton-latest`, and the newest
                installed `GE-Proton*` in each store.
  - `flatpak` : Inspects unused `--user` Flatpak runtimes (and runs `flatpak uninstall --user --unused -y`
                only when `--apply` is passed; zero `sudo`).
  - `caches`  : Cleans `steamapps/temp/*`, `steamapps/downloading/*` (skipped when `steam` is
                running so active downloads are never interrupted), and orphaned
                `steamapps/shadercache/<appid>` folders matching neither installed
                `appmanifest_<appid>.acf`, offline `libraryfolders.vdf` apps, nor non-Steam
                `shortcuts.vdf` AppIDs. Never touches `compatdata/` save-game prefixes.
  - `orphans` : Cleans orphaned OptiScaler files sitting directly in `~/Games/Heroic/` root
                (`OptiScaler.ini`, `.decky-optiscaler.json`, `d3d12.dll`, `dxgi.dll`, `winmm.dll`,
                etc. -- never subdirectories) and leftover `*.tmp` staging files.

Safety invariants:
  - DRY-RUN BY DEFAULT: Zero bytes are deleted unless `--apply` (`apply=True`) is explicitly set.
  - Symlink-safe: Uses `os.lstat` / `os.path.islink` (`followlinks=False`) when sizing and deleting,
    never traverses Wine `dosdevices`, and refuses any item whose resolved target escapes `$HOME`
    or the active Steam library root.
  - Self-contained: Avoids runtime relative imports so this module executes both locally in tests
    and directly over SSH (`python3 - --remote-json ...`) with zero external dependencies.
"""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
from typing import Any

VALID_CLEAN_CATEGORIES = (
    "trash",
    "protons",
    "flatpak",
    "caches",
    "orphans",
)

HEROIC_ROOT_ORPHAN_FILES = frozenset({
    "optiscaler.ini",
    "optiscaler.log",
    ".decky-optiscaler.json",
    "decky_optiscaler_previous_launch_options.txt",
    "d3d12.dll",
    "dxgi.dll",
    "winmm.dll",
})


def parse_clean_only(only: str | None) -> set[str]:
    """Parse and validate `--only trash,protons,flatpak,caches,orphans`."""
    if not only or not only.strip():
        return set(VALID_CLEAN_CATEGORIES)
    items = {tok.strip().lower() for tok in only.split(",") if tok.strip()}
    unknown = sorted(items - set(VALID_CLEAN_CATEGORIES))
    if unknown:
        raise ValueError(
            f"Unknown `--only` category(s): {', '.join(unknown)}. "
            f"Valid categories: {', '.join(VALID_CLEAN_CATEGORIES)}"
        )
    if not items:
        raise ValueError(f"`--only` must name at least one of: {', '.join(VALID_CLEAN_CATEGORIES)}")
    return items


def format_bytes(num_bytes: int) -> str:
    """Format a byte count as human-readable B / KB / MB / GB."""
    val = float(max(0, int(num_bytes)))
    if val < 1024.0:
        return f"{int(val)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TB":
            if unit == "GB" or unit == "TB":
                return f"{val:.2f} {unit}"
            return f"{val:.1f} {unit}"
    return f"{int(num_bytes)} B"


def _shorten_home(path: str | os.PathLike[str], home: Path) -> str:
    s = str(path)
    hp = str(home)
    if s == hp:
        return "~"
    if s.startswith(hp + os.sep) or s.startswith(hp + "/"):
        rel = s[len(hp) + 1 :].replace("\\", "/")
        return f"~/{rel}"
    return s.replace("\\", "/")


# ---------------------------------------------------------------------------
# Process, Symlink Containment, and Non-Following Size Helpers
# ---------------------------------------------------------------------------

def _is_proc_running(exact_name: str) -> bool:
    if os.name == "nt":
        return False
    proc_root = Path("/proc")
    if proc_root.is_dir():
        my_uid = os.getuid() if hasattr(os, "getuid") else None
        try:
            for entry in os.listdir(proc_root):
                if not entry.isdigit():
                    continue
                pdir = proc_root / entry
                try:
                    if my_uid is not None and os.stat(pdir).st_uid != my_uid:
                        continue
                    comm = (pdir / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                    if comm == exact_name:
                        return True
                except OSError:
                    continue
            return False
        except OSError:
            pass
    try:
        p = subprocess.run(["pgrep", "-x", exact_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3)
        return p.returncode == 0
    except Exception:
        return False


def _read_proc_argv_lists() -> list[list[str]]:
    """Read null-separated `/proc/<pid>/cmdline` argv token lists for the current user."""
    if os.name == "nt" or not Path("/proc").is_dir():
        return []
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    out: list[list[str]] = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pdir = Path("/proc") / entry
            try:
                if my_uid is not None and os.stat(pdir).st_uid != my_uid:
                    continue
                raw = (pdir / "cmdline").read_bytes()
                if not raw:
                    continue
                argv = [tok.decode("utf-8", errors="ignore") for tok in raw.split(b"\x00") if tok]
                if argv:
                    out.append(argv)
            except OSError:
                continue
    except OSError:
        pass
    return out


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _check_target_containment(
    target: Path,
    expected_parent: Path,
    allowed_roots: list[Path],
) -> tuple[bool, str | None]:
    """
    Verify that `target`'s parent resolves inside `expected_parent` and that
    `target.resolve(strict=False)` does not escape `allowed_roots`.
    """
    try:
        parent_real = target.parent.resolve(strict=False)
        exp_parent_real = expected_parent.resolve(strict=False)
    except OSError as exc:
        return False, f"unable to resolve parent path ({exc})"

    if not any(_is_relative_to(exp_parent_real, r) for r in allowed_roots):
        return False, "parent directory resolves outside allowed root"
    if not _is_relative_to(parent_real, exp_parent_real):
        return False, "parent path escapes expected directory"

    try:
        resolved_target = target.resolve(strict=False)
    except OSError as exc:
        return False, f"unable to resolve target ({exc})"

    if not any(_is_relative_to(resolved_target, r) for r in allowed_roots):
        return False, f"resolved target `{resolved_target}` escapes allowed root"

    return True, None


def _safe_size_bytes(target: Path) -> int:
    """Compute disk usage using `os.lstat` without ever following symlinks."""
    try:
        st = os.lstat(target)
    except OSError:
        return 0
    if os.path.islink(target) or not os.path.isdir(target):
        return int(st.st_size)
    total = 0
    for dirpath, dirnames, filenames in os.walk(target, topdown=True, followlinks=False):
        keep_dirs: list[str] = []
        for d in dirnames:
            dp = os.path.join(dirpath, d)
            try:
                dst = os.lstat(dp)
                if os.path.islink(dp):
                    total += int(dst.st_size)
                else:
                    keep_dirs.append(d)
            except OSError:
                continue
        dirnames[:] = keep_dirs
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                total += int(os.lstat(fp).st_size)
            except OSError:
                continue
    return total


def _safe_delete_target(
    target: Path,
    expected_parent: Path,
    allowed_roots: list[Path],
) -> None:
    """Delete a verified file, symlink, or directory without ever following symlinks."""
    ok, reason = _check_target_containment(target, expected_parent, allowed_roots)
    if not ok:
        raise RuntimeError(f"Refusing to delete `{target}`: {reason}")
    if os.path.islink(target) or os.path.isfile(target):
        os.unlink(target)
    elif os.path.isdir(target):
        shutil.rmtree(target)


# ---------------------------------------------------------------------------
# VDF, Shortcuts, Steam Libraries & Proton Reference Parsers
# ---------------------------------------------------------------------------

def _deep_merge_vdf(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for k, v in src.items():
        if k in dst and isinstance(dst[k], dict) and isinstance(v, dict):
            _deep_merge_vdf(dst[k], v)
        else:
            dst[k] = v


def _parse_text_vdf(vdf_text: str) -> dict[str, Any]:
    """Lightweight brace-balanced Valve KeyValues (text VDF) parser with deep section merging."""
    if not vdf_text:
        return {}
    toks = [
        ("STR", re.sub(r'\\(["\\])', r"\1", m.group(1))) if m.group(1) is not None else (m.group(2), m.group(2))
        for m in re.finditer(r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|([{}])', vdf_text)
        if m.group(1) is not None or m.group(2) is not None
    ]
    n = len(toks)

    def parse_submap(pos: int) -> tuple[dict[str, Any], int]:
        res: dict[str, Any] = {}
        while pos < n:
            tk, tv = toks[pos]
            if tk == "}":
                return res, pos + 1
            if tk == "STR" and pos + 1 < n:
                nk, nv = toks[pos + 1]
                if nk == "STR":
                    res[tv] = nv
                    pos += 2
                    continue
                if nk == "{":
                    sub, pos = parse_submap(pos + 2)
                    if tv in res and isinstance(res[tv], dict) and isinstance(sub, dict):
                        _deep_merge_vdf(res[tv], sub)
                    else:
                        res[tv] = sub
                    continue
            pos += 1
        return res, pos

    tree, _ = parse_submap(0)
    return tree


def parse_binary_shortcuts_entries(raw: bytes) -> list[dict[str, Any]]:
    """Parse entries (`appid`, `rungameid`, `exe`, `launch_options`) from binary `shortcuts.vdf`."""
    if not raw:
        return []
    n = len(raw)

    def rcstr(pos: int) -> tuple[str, int]:
        end = raw.find(b"\x00", pos)
        if end == -1:
            return raw[pos:].decode("utf-8", errors="replace"), n
        return raw[pos:end].decode("utf-8", errors="replace"), end + 1

    def rmap(pos: int) -> tuple[dict[str, Any], int]:
        obj: dict[str, Any] = {}
        while pos < n:
            tag = raw[pos]
            pos += 1
            if tag == 0x08:
                break
            key, pos = rcstr(pos)
            if tag == 0x00:
                sub, pos = rmap(pos)
                obj[key] = sub
            elif tag == 0x01:
                val_s, pos = rcstr(pos)
                obj[key] = val_s
            elif tag == 0x02:
                if pos + 4 > n:
                    return obj, n
                obj[key] = struct.unpack_from("<I", raw, pos)[0]
                pos += 4
            elif tag == 0x03:
                if pos + 4 > n:
                    return obj, n
                pos += 4
            elif tag == 0x07:
                if pos + 8 > n:
                    return obj, n
                obj[key] = struct.unpack_from("<Q", raw, pos)[0]
                pos += 8
            else:
                return obj, n
        return obj, pos

    root, _ = rmap(0)
    smap = next((v for k, v in root.items() if k.lower() == "shortcuts" and isinstance(v, dict)), None)
    if smap is None:
        return []

    entries: list[dict[str, Any]] = []
    for entry in smap.values():
        if not isinstance(entry, dict):
            continue
        ci = {str(ek).lower(): ev for ek, ev in entry.items()}
        raw_aid = ci.get("appid")
        aid_u32 = 0
        if isinstance(raw_aid, int):
            aid_u32 = int(raw_aid) & 0xFFFFFFFF
        elif isinstance(raw_aid, str) and raw_aid.strip().lstrip("-").isdigit():
            aid_u32 = int(raw_aid.strip()) & 0xFFFFFFFF
        entries.append({
            "appid_u32": aid_u32,
            "rungameid": ((aid_u32 << 32) | 0x02000000) if aid_u32 else 0,
            "exe": str(ci.get("exe") or "").strip(),
            "launch_options": str(ci.get("launchoptions") or "").strip(),
        })
    return entries


def parse_binary_shortcuts_appids(raw: bytes) -> set[str]:
    """Extract unsigned 32-bit non-Steam shortcut AppIDs (and rungameids) from binary `shortcuts.vdf`."""
    appids: set[str] = set()
    for ent in parse_binary_shortcuts_entries(raw):
        aid_u32 = int(ent.get("appid_u32") or 0)
        if aid_u32:
            appids.add(str(aid_u32))
            appids.add(str(ent["rungameid"]))
    return appids


def _canonical_entry_path(p: Path) -> Path:
    """
    Canonicalize parent directory symlinks (e.g. `~/.steam/root` -> `~/.local/share/Steam`)
    while preserving the final path component verbatim so symlink entries remain distinct
    from their backing target directories.
    """
    abs_p = Path(os.path.abspath(str(p)))
    try:
        real_parent = Path(os.path.realpath(str(abs_p.parent)))
    except OSError:
        real_parent = abs_p.parent
    return real_parent / abs_p.name


def _resolve_symlink_chain_targets(entry: Path, max_hops: int = 16) -> tuple[set[Path], set[Path]]:
    """
    Follow a symlink chain step-by-step (plus final `os.path.realpath`), returning
    `(canonical_hop_paths, resolved_paths)` for every intermediate and final target.
    """
    hop_canonical: set[Path] = set()
    resolved_set: set[Path] = set()
    if not os.path.islink(entry):
        return hop_canonical, resolved_set
    try:
        resolved_set.add(Path(os.path.realpath(str(entry))))
        resolved_set.add(entry.resolve(strict=False))
    except OSError:
        pass
    cur = _canonical_entry_path(entry)
    for _ in range(max_hops):
        if not os.path.islink(cur):
            try:
                resolved_set.add(cur.resolve(strict=False))
            except OSError:
                pass
            break
        try:
            raw_link = os.readlink(cur)
        except OSError:
            break
        if raw_link.startswith("\\\\?\\"):
            raw_link = raw_link[4:]
        nxt = (
            Path(raw_link)
            if os.path.isabs(raw_link)
            else Path(os.path.normpath(os.path.join(str(cur.parent), raw_link)))
        )
        nxt_canon = _canonical_entry_path(nxt)
        if nxt_canon in hop_canonical:
            break
        hop_canonical.add(nxt_canon)
        try:
            resolved_set.add(nxt_canon.resolve(strict=False))
        except OSError:
            pass
        cur = nxt_canon
    return hop_canonical, resolved_set


def _discover_steam_roots_and_libraries(
    home: Path,
    scan_system_mounts: bool = True,
) -> tuple[list[Path], list[Path], set[str]]:
    """
    Return `(steam_roots, steam_libraries, offline_library_appids)`:
      - `steam_roots`: existing native / Flatpak Steam roots (deduplicated by `.resolve()`).
      - `steam_libraries`: mounted Steam library folders containing `steamapps/`.
      - `offline_library_appids`: AppIDs recorded in `libraryfolders.vdf` under currently
        unmounted libraries (e.g. ejected microSD card) so their internal `shadercache/`
        is never wiped while the card is unplugged!
    """
    candidates = [
        home / ".local/share/Steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    steam_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for c in candidates:
        if c.is_dir():
            cr = c.resolve(strict=False)
            if cr not in seen_roots:
                seen_roots.add(cr)
                steam_roots.append(c)
    if not steam_roots:
        steam_roots = [home / ".local/share/Steam"]

    libs: list[Path] = []
    seen_libs: set[Path] = set()
    offline_appids: set[str] = set()

    def add_lib(lp: Path) -> None:
        if (lp / "steamapps").is_dir():
            lr = lp.resolve(strict=False)
            if lr not in seen_libs:
                seen_libs.add(lr)
                libs.append(lp)

    for sr in steam_roots:
        if sr.is_dir():
            sr_real = sr.resolve(strict=False)
            if sr_real not in seen_libs:
                seen_libs.add(sr_real)
                libs.append(sr)
        lf_path = sr / "steamapps/libraryfolders.vdf"
        if lf_path.is_file():
            try:
                tree = _parse_text_vdf(lf_path.read_text(encoding="utf-8", errors="ignore"))
                lf_map = next(
                    (v for k, v in tree.items() if k.lower() == "libraryfolders" and isinstance(v, dict)),
                    {},
                )
                for entry in lf_map.values():
                    if not isinstance(entry, dict):
                        continue
                    ci = {k.lower(): v for k, v in entry.items()}
                    raw_p = ci.get("path")
                    if not isinstance(raw_p, str) or not raw_p.strip():
                        continue
                    lp = Path(raw_p.replace("\\\\", "\\"))
                    sapps_dir = lp / "steamapps"
                    has_sapps = sapps_dir.is_dir()
                    has_any_acf = has_sapps and bool(glob.glob(str(sapps_dir / "appmanifest_*.acf")))
                    if has_sapps:
                        add_lib(lp)
                    # Unmounted external drives often leave an empty mountpoint dir (`lp.is_dir()` True,
                    # `(lp / "steamapps").is_dir()` False, or an empty stub `steamapps/` with zero `.acf`s):
                    # retain all `libraryfolders.vdf` AppIDs so internal `shadercache/` is never wiped!
                    if not has_sapps or (lp.resolve(strict=False) != sr.resolve(strict=False) and not has_any_acf):
                        apps_d = ci.get("apps")
                        if isinstance(apps_d, dict):
                            for aid in apps_d.keys():
                                if str(aid).isdigit():
                                    offline_appids.add(str(aid))
            except OSError:
                pass

    if scan_system_mounts and os.name != "nt":
        for mm in sorted(glob.glob("/run/media/*/*")):
            mp = Path(mm)
            if (mp / "steamapps").is_dir():
                add_lib(mp)

    return steam_roots, libs, offline_appids


def _extract_ge_version_tuple(name: str) -> tuple[int, ...] | None:
    """Parse `GE-Proton11-19` / `GE-Proton10-9-x86_64` into numeric `(11, 19)` for true version sorting."""
    m = re.search(r"ge-proton(\d+)(?:[-._](\d+))?(?:[-._](\d+))?", name, re.I)
    if not m:
        return None
    nums = [int(g) for g in m.groups() if g is not None]
    return tuple(nums) if nums else None


def _normalize_proton_token(name: str) -> set[str]:
    low = name.strip().lower()
    if not low:
        return set()
    out = {low}
    for prefix in ("proton - ", "wine - "):
        if low.startswith(prefix):
            stripped = low[len(prefix) :].strip()
            if stripped:
                out.add(stripped)
    if low.endswith("-x86_64"):
        out.add(low[:-7])
    return out


def _read_compat_tool_identifiers(pdir: Path, home_real: Path | None = None) -> set[str]:
    """Extract folder name + internal tool IDs / `display_name` from `compatibilitytool.vdf`."""
    ids = set(_normalize_proton_token(pdir.name))
    if not os.path.islink(pdir):
        try:
            ids |= _normalize_proton_token(pdir.resolve(strict=False).name)
        except OSError:
            pass
    vdf_p = pdir / "compatibilitytool.vdf"
    if vdf_p.is_file() and not os.path.islink(vdf_p):
        if home_real is not None and not _is_relative_to(vdf_p.resolve(strict=False), home_real):
            return ids
        try:
            tree = _parse_text_vdf(vdf_p.read_text(encoding="utf-8", errors="ignore"))
            root = next((v for k, v in tree.items() if k.lower() == "compatibilitytools" and isinstance(v, dict)), {})
            ct = next((v for k, v in root.items() if k.lower() == "compat_tools" and isinstance(v, dict)), {})
            for tool_id, meta in ct.items():
                ids |= _normalize_proton_token(str(tool_id))
                if isinstance(meta, dict):
                    dn = meta.get("display_name")
                    if isinstance(dn, str):
                        ids |= _normalize_proton_token(dn)
        except OSError:
            pass
    return ids


_PROTON_STORE_SEGMENT_RE = re.compile(
    r"^(.*?/(?:compatibilitytools\.d|tools/proton)/([^/]+))(?:/|$)"
    r"|^((?:compatibilitytools\.d|tools/proton)/([^/]+))(?:/|$)"
)
_PROTON_STANDALONE_TOKEN_RE = re.compile(
    r"\b(GE-Proton[A-Za-z0-9._-]+|Proton-[A-Za-z0-9._-]+|[A-Za-z0-9._-]+-Proton[A-Za-z0-9._-]*)\b",
    re.I,
)


def _expand_home_in_path_str(raw_part: str, home: Path) -> str:
    s = raw_part.strip()
    home_str = str(home)
    if s.startswith("~/") or s.startswith("~\\"):
        return home_str + "/" + s[2:]
    if s.startswith("$HOME/") or s.startswith("$HOME\\"):
        return home_str + "/" + s[6:]
    if s.startswith("${HOME}/") or s.startswith("${HOME}\\"):
        return home_str + "/" + s[8:]
    return s


def _extract_proton_runners_from_unquoted_arg(
    raw_arg: str,
    home: Path,
) -> list[tuple[str, Path | None]]:
    """
    Extract `(dir_name, runner_dir_path_or_None)` pairs from a single unquoted argument
    (preserving spaces inside `dir_name`, e.g. `.../compatibilitytools.d/Proton pinned/proton`).
    Also splits `KEY=VAL1:VAL2` environment assignments such as `STEAM_COMPAT_TOOL_PATHS=...`.
    """
    candidates: list[str] = []
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", raw_arg):
        val = raw_arg.split("=", 1)[1].strip().strip('"').strip("'")
        if ":" in val and not re.match(r"^[A-Za-z]:[/\\]", val):
            for sub in re.split(r":(?!//)", val):
                if sub.strip():
                    candidates.append(sub.strip())
        elif val:
            candidates.append(val)
    elif ":" in raw_arg and not re.match(r"^[A-Za-z]:[/\\]", raw_arg):
        for sub in re.split(r":(?!//)", raw_arg):
            if sub.strip():
                candidates.append(sub.strip())
    else:
        candidates.append(raw_arg)

    found: list[tuple[str, Path | None]] = []
    for cand in candidates:
        exp = _expand_home_in_path_str(cand, home)
        norm = exp.replace("\\", "/")
        m = _PROTON_STORE_SEGMENT_RE.match(norm)
        if not m:
            # Also search anywhere inside `norm` if prefixed by flags like `--proton=/path/...`
            idx = min(
                (i for i in (norm.find("compatibilitytools.d/"), norm.find("tools/proton/")) if i >= 0),
                default=-1,
            )
            if idx < 0:
                continue
            prefix_start = norm.rfind("=", 0, idx)
            sub_norm = norm[prefix_start + 1 :] if prefix_start >= 0 else norm
            m = _PROTON_STORE_SEGMENT_RE.match(sub_norm)
            if not m:
                continue
        if m.group(1) is not None:
            runner_str, dir_name = m.group(1), m.group(2)
            is_abs = runner_str.startswith("/") or bool(re.match(r"^[A-Za-z]:/", runner_str))
            found.append((dir_name, Path(runner_str) if is_abs else None))
        elif m.group(3) is not None:
            found.append((m.group(4), None))
    return found


def _extract_proton_refs_from_shell_text(
    text: str,
    home: Path,
    ref_names: set[str],
    ref_paths: set[Path],
) -> None:
    """
    Parse shell command text (`LaunchOptions`, `shortcuts.vdf` `Exe` / `LaunchOptions`)
    using `shlex.split` + quoted-segment fallback so Proton folder names containing spaces
    (e.g. `".../compatibilitytools.d/Proton pinned/proton" run %command%`) are preserved intact.
    """
    if not text or not text.strip():
        return

    unquoted_tokens: list[str] = []
    # Always inspect quoted segments verbatim first (handles Windows backslashes & unbalanced trailing text)
    for qm in re.finditer(r'"([^"]+)"|\'([^\']+)\'', text):
        qval = qm.group(1) if qm.group(1) is not None else qm.group(2)
        if qval:
            unquoted_tokens.append(qval)
    try:
        unquoted_tokens.extend(shlex.split(text, posix=True))
    except ValueError:
        for um in re.finditer(r"(?:compatibilitytools\.d|tools[/\\]proton)[/\\]([^/\\\"'\s:;]+)", text):
            ref_names.update(_normalize_proton_token(um.group(1)))

    for tok in unquoted_tokens:
        for dir_name, runner_dir in _extract_proton_runners_from_unquoted_arg(tok, home):
            ref_names.update(_normalize_proton_token(dir_name))
            if runner_dir is not None:
                ref_paths.add(runner_dir)
                try:
                    ref_paths.add(Path(os.path.realpath(str(runner_dir))))
                except OSError:
                    pass

    for sm in _PROTON_STANDALONE_TOKEN_RE.finditer(text):
        ref_names.update(_normalize_proton_token(sm.group(1)))


def _collect_running_proton_refs(
    home: Path,
    argv_lists: list[list[str]],
) -> tuple[set[str], set[Path], set[Path]]:
    """
    Extract `(active_names, active_canonical_keys, active_real_paths)` from `/proc/*/cmdline`
    null-separated argv lists, canonicalizing parent symlinks (e.g. `~/.steam/root` -> `~/.local/share/Steam`).
    """
    active_names: set[str] = set()
    active_keys: set[Path] = set()
    active_reals: set[Path] = set()

    def _record_runner(dir_name: str, runner_dir: Path | None) -> None:
        active_names.update(_normalize_proton_token(dir_name))
        if runner_dir is not None:
            active_keys.add(_canonical_entry_path(runner_dir))
            try:
                active_reals.add(Path(os.path.realpath(str(runner_dir))))
                active_reals.add(runner_dir.resolve(strict=False))
            except OSError:
                pass

    for argv in argv_lists:
        for arg in argv:
            if not arg:
                continue
            direct_hits = _extract_proton_runners_from_unquoted_arg(arg, home)
            for dir_name, runner_dir in direct_hits:
                _record_runner(dir_name, runner_dir)
            if not direct_hits and ('"' in arg or "'" in arg or " " in arg) and (
                "compatibilitytools.d" in arg or "tools/proton" in arg or "tools\\proton" in arg
            ):
                tmp_names: set[str] = set()
                tmp_paths: set[Path] = set()
                _extract_proton_refs_from_shell_text(arg, home, tmp_names, tmp_paths)
                active_names.update(tmp_names)
                for tp in tmp_paths:
                    active_keys.add(_canonical_entry_path(tp))
                    try:
                        active_reals.add(Path(os.path.realpath(str(tp))))
                    except OSError:
                        pass

    return active_names, active_keys, active_reals


def _collect_referenced_protons(home: Path, steam_roots: list[Path]) -> tuple[set[str], set[Path]]:
    """
    Collect all Proton tool names and resolved paths referenced across:
      1. Steam `config/config.vdf` (`CompatToolMapping`)
      2. Steam `userdata/*/config/localconfig.vdf` (`CompatToolMapping` & `LaunchOptions`)
      3. Steam `userdata/*/config/shortcuts.vdf` (`Exe` & `LaunchOptions`)
      4. Heroic `GamesConfig/*.json` and `config.json` (`wineVersion`, `defaultWine`)
    """
    ref_names: set[str] = set()
    ref_paths: set[Path] = set()

    def walk_vdf_for_compat(node: Any) -> None:
        if not isinstance(node, dict):
            return
        for k, v in node.items():
            kl = str(k).lower()
            if kl == "compattoolmapping" and isinstance(v, dict):
                for app_entry in v.values():
                    if isinstance(app_entry, dict):
                        for ek, ev in app_entry.items():
                            if str(ek).lower() == "name" and isinstance(ev, str) and ev.strip():
                                ref_names.update(_normalize_proton_token(ev))
            elif kl == "launchoptions" and isinstance(v, str) and v.strip():
                _extract_proton_refs_from_shell_text(v, home, ref_names, ref_paths)
            elif isinstance(v, dict):
                walk_vdf_for_compat(v)

    for sr in steam_roots:
        cfg_vdf = sr / "config/config.vdf"
        if cfg_vdf.is_file():
            try:
                walk_vdf_for_compat(_parse_text_vdf(cfg_vdf.read_text(encoding="utf-8", errors="ignore")))
            except OSError:
                pass
        for lc_str in sorted(glob.glob(str(sr / "userdata/*/config/localconfig.vdf"))):
            lcp = Path(lc_str)
            if lcp.is_file():
                try:
                    walk_vdf_for_compat(_parse_text_vdf(lcp.read_text(encoding="utf-8", errors="ignore")))
                except OSError:
                    pass
        for sc_str in sorted(glob.glob(str(sr / "userdata/*/config/shortcuts.vdf"))):
            scp = Path(sc_str)
            if scp.is_file():
                try:
                    raw_sc = scp.read_bytes()
                    sc_entries = parse_binary_shortcuts_entries(raw_sc)
                    for scent in sc_entries:
                        for fld in ("exe", "launch_options"):
                            fval = scent.get(fld)
                            if isinstance(fval, str) and fval:
                                _extract_proton_refs_from_shell_text(fval, home, ref_names, ref_paths)
                    if not sc_entries:
                        for chunk in raw_sc.split(b"\x00"):
                            if b"compatibilitytools.d" in chunk or b"tools/proton" in chunk or b"Proton" in chunk:
                                _extract_proton_refs_from_shell_text(
                                    chunk.decode("utf-8", errors="ignore"), home, ref_names, ref_paths
                                )
                except OSError:
                    pass

    def walk_heroic_json(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("wineVersion", "defaultWine") and isinstance(v, dict):
                    wname = v.get("name")
                    if isinstance(wname, str) and wname.strip():
                        ref_names.update(_normalize_proton_token(wname))
                    for path_key in ("bin", "wineserver", "lib"):
                        p_str = v.get(path_key)
                        if isinstance(p_str, str) and p_str.strip():
                            bp = Path(p_str.strip())
                            p_root = bp.parent if bp.name.lower() in ("proton", "wine", "wineserver") else bp
                            ref_paths.add(p_root)
                            ref_names.update(_normalize_proton_token(p_root.name))
                            try:
                                res_root = bp.resolve(strict=False)
                                if res_root.name.lower() in ("proton", "wine", "wineserver"):
                                    res_root = res_root.parent
                                ref_paths.add(res_root)
                                ref_names.update(_normalize_proton_token(res_root.name))
                            except OSError:
                                pass
                else:
                    walk_heroic_json(v)
        elif isinstance(node, list):
            for item in node:
                walk_heroic_json(item)

    for hroot in (
        home / ".var/app/com.heroicgameslauncher.hgl/config/heroic",
        home / ".config/heroic",
    ):
        if not hroot.is_dir():
            continue
        json_files = [hroot / "config.json", *(Path(p) for p in sorted(glob.glob(str(hroot / "GamesConfig/*.json"))))]
        for jp in json_files:
            if not jp.is_file():
                continue
            try:
                doc = json.loads(jp.read_text(encoding="utf-8", errors="ignore"))
                walk_heroic_json(doc)
            except (OSError, ValueError):
                continue

    return ref_names, ref_paths


# ---------------------------------------------------------------------------
# Flatpak User Unused Runtime Inspector / Cleaner
# ---------------------------------------------------------------------------

def parse_flatpak_size_to_bytes(size_str: str) -> int:
    """Parse Flatpak human size strings (including `\xa0` non-breaking spaces, e.g. `462.1\xa0MB`)."""
    cleaned = (size_str or "").replace("\xa0", " ").strip()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)$", cleaned)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2).lower()
    mult = {
        "b": 1,
        "bytes": 1,
        "kb": 1000,
        "kib": 1024,
        "mb": 1000**2,
        "mib": 1024**2,
        "gb": 1000**3,
        "gib": 1024**3,
        "tb": 1000**4,
        "tib": 1024**4,
    }.get(unit, 1)
    return int(num * mult)


def parse_flatpak_unused_prompt_output(stdout_text: str) -> list[str]:
    """
    Parse numbered rows from `LC_ALL=C flatpak uninstall --user --unused` (answered `n`),
    ignoring `pinned and won't be removed` header lines.
    Returns normalized `id/arch/branch` refs.
    """
    refs: list[str] = []
    seen: set[str] = set()
    for ln in (stdout_text or "").splitlines():
        m = re.match(r"^\s*\d+\.\s*(?:\[[^\]]*\]\s*)?([A-Za-z0-9_.-]+)\s+([A-Za-z0-9_]+)\s+(\S+)", ln)
        if not m:
            continue
        ref = f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs


def _inspect_and_clean_flatpak_user(apply: bool) -> tuple[list[dict[str, Any]], int, list[str]]:
    """
    Inspect unused `--user` Flatpak runtimes without modifying the system when `apply=False`,
    and uninstall them with `flatpak uninstall --user --unused -y --noninteractive` when `apply=True`.
    """
    if os.name == "nt":
        return [], 0, []
    flatpak_bin = shutil.which("flatpak")
    if not flatpak_bin:
        return [], 0, []

    env = dict(os.environ, LC_ALL="C")
    try:
        probe = subprocess.run(
            [flatpak_bin, "uninstall", "--user", "--unused"],
            input="n\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=25,
        )
    except Exception as exc:
        return [], 0, [f"Flatpak unused check failed: {exc}"]

    combined = f"{probe.stdout}\n{probe.stderr}"
    unused_refs = parse_flatpak_unused_prompt_output(combined)
    if not unused_refs:
        return [], 0, []

    # Map each ref -> installed byte size via `flatpak list --user --columns=ref,size`
    ref_sizes: dict[str, int] = {}
    try:
        lproc = subprocess.run(
            [flatpak_bin, "list", "--user", "--columns=ref,size"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=20,
        )
        for ln in (lproc.stdout or "").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2:
                raw_ref = parts[0].strip()
                norm_ref = re.sub(r"^(?:runtime|app)/", "", raw_ref)
                sz = parse_flatpak_size_to_bytes(parts[1])
                ref_sizes[norm_ref] = sz
                ref_sizes[raw_ref] = sz
    except Exception:
        pass

    errors: list[str] = []
    reclaimed_total = 0
    applied_ok = False
    if apply:
        try:
            uproc = subprocess.run(
                [flatpak_bin, "uninstall", "--user", "--unused", "-y", "--noninteractive"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                timeout=120,
            )
            if uproc.returncode == 0:
                applied_ok = True
            else:
                err = (uproc.stderr or uproc.stdout or "").strip()
                errors.append(f"`flatpak uninstall --user --unused -y` exited {uproc.returncode}: {err}")
        except Exception as exc:
            errors.append(f"`flatpak uninstall --user --unused -y` failed: {exc}")

    items: list[dict[str, Any]] = []
    for ref in unused_refs:
        b = ref_sizes.get(ref, 0)
        if applied_ok:
            reclaimed_total += b
        items.append({
            "path": f"flatpak --user:{ref}",
            "bytes": b,
            "detail": f"unused user Flatpak runtime `{ref}`",
            "reclaimed": applied_ok,
        })
    return items, reclaimed_total, errors


# ---------------------------------------------------------------------------
# Main Local / Remote Clean Execution Engine
# ---------------------------------------------------------------------------

def execute_local_clean(
    only: str | None = None,
    apply: bool = False,
    home_dir: str | os.PathLike[str] | None = None,
    steam_running: bool | None = None,
    run_flatpak: bool = True,
    running_argv: list[list[str]] | None = None,
) -> dict[str, Any]:
    """
    Inspect (default dry-run, `apply=False`) or clean (`apply=True`) user-space
    storage bloat across `trash`, `protons`, `flatpak`, `caches`, and `orphans`.
    """
    selected = parse_clean_only(only)
    is_default_home = home_dir is None or (
        Path(home_dir).resolve(strict=False) == Path.home().resolve(strict=False)
    )
    home = Path(home_dir) if home_dir else Path.home()
    home_real = home.resolve(strict=False)

    steam_roots, steam_libs, offline_appids = _discover_steam_roots_and_libraries(
        home,
        scan_system_mounts=is_default_home,
    )
    allowed_roots: list[Path] = [home_real]
    for lib in steam_libs:
        lr = lib.resolve(strict=False)
        if lr not in allowed_roots:
            allowed_roots.append(lr)

    st_active = _is_proc_running("steam") if steam_running is None else bool(steam_running)

    categories: dict[str, dict[str, Any]] = {
        cat: {
            "selected": cat in selected,
            "item_count": 0,
            "reclaimable_bytes": 0,
            "reclaimed_bytes": 0,
            "items": [],
        }
        for cat in VALID_CLEAN_CATEGORIES
    }
    protected: list[dict[str, Any]] = []
    skipped: list[str] = []
    skipped_details: list[dict[str, Any]] = []
    errors: list[str] = []

    def record_skip(cat: str, raw_path: Path, size_b: int, reason: str) -> None:
        short_p = _shorten_home(raw_path, home)
        sz_note = f" ({format_bytes(size_b)})" if size_b > 0 else ""
        skipped.append(f"[{cat}] {short_p}{sz_note}: {reason}")
        skipped_details.append({
            "category": cat,
            "path": str(raw_path),
            "bytes": size_b,
            "reason": reason,
        })

    def queue_or_apply_fs_item(
        cat: str,
        target: Path,
        expected_parent: Path,
        allowed_for_cat: list[Path],
        detail: str,
    ) -> None:
        ok, reason = _check_target_containment(target, expected_parent, allowed_for_cat)
        size_b = _safe_size_bytes(target) if ok else 0
        if not ok:
            record_skip(cat, target, size_b, reason or "resolved path escapes allowed root")
            return
        reclaimed = False
        if apply:
            try:
                _safe_delete_target(target, expected_parent, allowed_for_cat)
                reclaimed = True
            except Exception as exc:
                errors.append(f"[{cat}] Failed to delete `{target}`: {exc}")
        cat_d = categories[cat]
        cat_d["items"].append({
            "path": str(target),
            "display_path": _shorten_home(target, home),
            "bytes": size_b,
            "detail": detail,
            "reclaimed": reclaimed,
        })
        cat_d["item_count"] += 1
        cat_d["reclaimable_bytes"] += size_b
        if reclaimed:
            cat_d["reclaimed_bytes"] += size_b

    # 1. `trash` (`~/.local/share/Trash/{files,info}`)
    if "trash" in selected:
        trash_root = home / ".local/share/Trash"
        for sub_name in ("files", "info"):
            sub_dir = trash_root / sub_name
            if not os.path.isdir(sub_dir) or os.path.islink(sub_dir):
                if os.path.islink(sub_dir):
                    ok_dir, rsn = _check_target_containment(sub_dir, trash_root, [home_real])
                    if not ok_dir:
                        record_skip("trash", sub_dir, 0, rsn or "Trash subdirectory symlink escapes home")
                continue
            for child in sorted(sub_dir.iterdir(), key=lambda p: p.name):
                queue_or_apply_fs_item(
                    "trash",
                    child,
                    expected_parent=sub_dir,
                    allowed_for_cat=[home_real],
                    detail=f"Trash/{sub_name} entry `{child.name}`",
                )

    # 2. `protons` (unreferenced custom Protons across Steam & Heroic)
    if "protons" in selected:
        ref_names, ref_paths = _collect_referenced_protons(home, steam_roots)
        argv_lists = _read_proc_argv_lists() if running_argv is None else running_argv
        active_proc_names, active_proc_keys, active_proc_reals = _collect_running_proton_refs(home, argv_lists)
        ref_paths_resolved = {p.resolve(strict=False) for p in ref_paths}
        ref_paths_canonical = {_canonical_entry_path(p) for p in ref_paths}

        store_dirs: list[tuple[str, Path]] = []
        seen_stores: set[Path] = set()
        for sr in steam_roots:
            store_dirs.append(("Steam", sr / "compatibilitytools.d"))
        store_dirs.extend([
            ("Heroic", home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"),
            ("Heroic", home / ".config/heroic/tools/proton"),
        ])

        valid_stores: list[tuple[str, Path, list[Path], tuple[int, ...] | None]] = []
        protected_backing_real: dict[Path, list[tuple[Path, str]]] = {}
        protected_backing_hops: dict[Path, list[tuple[Path, str]]] = {}

        def _record_protected_symlink_targets(alias_entry: Path) -> None:
            alias_key = _canonical_entry_path(alias_entry)
            alias_disp = _shorten_home(alias_entry, home)
            hops, reals = _resolve_symlink_chain_targets(alias_entry)
            for hp in hops:
                lst_h = protected_backing_hops.setdefault(hp, [])
                if all(sk != alias_key for sk, _ in lst_h):
                    lst_h.append((alias_key, alias_disp))
            for rp in reals:
                lst_r = protected_backing_real.setdefault(rp, [])
                if all(sk != alias_key for sk, _ in lst_r):
                    lst_r.append((alias_key, alias_disp))

        for store_label, sdir in store_dirs:
            if not os.path.isdir(sdir):
                continue
            if os.path.islink(sdir):
                ok_s, rsn_s = _check_target_containment(sdir, sdir.parent, [home_real])
                if not ok_s:
                    record_skip("protons", sdir, 0, rsn_s or "Proton tools symlink escapes home")
                    continue
            sdir_real = sdir.resolve(strict=False)
            if sdir_real in seen_stores:
                continue
            seen_stores.add(sdir_real)

            proton_entries: list[Path] = []
            best_ge_ver: tuple[int, ...] | None = None

            for entry in sorted(sdir.iterdir(), key=lambda p: p.name):
                if not (os.path.isdir(entry) or os.path.islink(entry)):
                    continue
                # Even if a custom symlink alias in compatibilitytools.d lacks "proton" in its own name
                # (e.g. `cp2077-pin -> GE-Proton10-1`), protect its target when the alias is referenced!
                if "proton" not in entry.name.lower():
                    if os.path.islink(entry):
                        alias_ids = _normalize_proton_token(entry.name)
                        entry_key = _canonical_entry_path(entry)
                        if (
                            (alias_ids & ref_names)
                            or (entry in ref_paths)
                            or (entry_key in ref_paths_canonical)
                            or ("latest" in entry.name.lower())
                            or (alias_ids & active_proc_names)
                            or (entry_key in active_proc_keys)
                        ):
                            _record_protected_symlink_targets(entry)
                    continue
                ok_e, rsn_e = _check_target_containment(entry, sdir, [home_real])
                if not ok_e:
                    record_skip("protons", entry, 0, rsn_e or "resolved path escapes allowed root")
                    continue
                proton_entries.append(entry)
                ge_v = _extract_ge_version_tuple(entry.name)
                if ge_v is not None and (best_ge_ver is None or ge_v > best_ge_ver):
                    best_ge_ver = ge_v

            valid_stores.append((store_label, sdir, proton_entries, best_ge_ver))

        # Pass 1: Determine direct protection reasons for every Proton candidate across all stores
        # and transitively mark the backing target(s) of EVERY protected symlink alias!
        direct_reasons_map: dict[Path, list[str]] = {}
        for store_label, _sdir, proton_entries, best_ge_ver in valid_stores:
            for entry in proton_entries:
                entry_key = _canonical_entry_path(entry)
                entry_real = entry.resolve(strict=False)
                reasons: list[str] = []
                if "latest" in entry.name.lower():
                    reasons.append("latest Proton alias")
                ge_v = _extract_ge_version_tuple(entry.name)
                if ge_v is not None and best_ge_ver is not None and ge_v == best_ge_ver:
                    reasons.append(f"newest installed GE-Proton in {store_label}")
                own_ids = _read_compat_tool_identifiers(entry, home_real=home_real)
                if (
                    (own_ids & ref_names)
                    or (entry in ref_paths)
                    or (entry_key in ref_paths_canonical)
                    or (not os.path.islink(entry) and entry_real in ref_paths_resolved)
                ):
                    reasons.append("referenced by Steam/Heroic config")
                if (
                    (own_ids & active_proc_names)
                    or (entry_key in active_proc_keys)
                    or (not os.path.islink(entry) and entry_real in active_proc_reals)
                ):
                    reasons.append("active in running process")

                direct_reasons_map[entry_key] = reasons
                if reasons and os.path.islink(entry):
                    _record_protected_symlink_targets(entry)

        # Pass 2: Finalize protection (direct reasons + backing targets of any protected symlink alias)
        for store_label, sdir, proton_entries, _best_ge_ver in valid_stores:
            for entry in proton_entries:
                entry_key = _canonical_entry_path(entry)
                entry_real = entry.resolve(strict=False)
                reasons = list(direct_reasons_map.get(entry_key) or [])
                alias_candidates: list[tuple[Path, str]] = list(protected_backing_hops.get(entry_key) or [])
                if not os.path.islink(entry):
                    alias_candidates.extend(protected_backing_real.get(entry_real) or [])
                alias_disp = next((disp for (src_key, disp) in alias_candidates if src_key != entry_key), None)
                if alias_disp:
                    reasons.append(f"backing target of protected alias `{alias_disp}`")

                if reasons:
                    protected.append({
                        "category": "protons",
                        "name": entry.name,
                        "path": str(entry),
                        "display_path": _shorten_home(entry, home),
                        "reason": "; ".join(reasons),
                    })
                else:
                    queue_or_apply_fs_item(
                        "protons",
                        entry,
                        expected_parent=sdir,
                        allowed_for_cat=[home_real],
                        detail=f"unreferenced {store_label} custom Proton `{entry.name}`",
                    )

    # 3. `flatpak` (unused user-scope Flatpak runtimes)
    if "flatpak" in selected and run_flatpak:
        fp_items, fp_reclaimed, fp_errs = _inspect_and_clean_flatpak_user(apply=apply)
        errors.extend(fp_errs)
        if fp_items:
            cat_fp = categories["flatpak"]
            for it in fp_items:
                it["display_path"] = it["path"]
                cat_fp["items"].append(it)
                cat_fp["item_count"] += 1
                cat_fp["reclaimable_bytes"] += int(it["bytes"])
            cat_fp["reclaimed_bytes"] += fp_reclaimed

    # 4. `caches` (`steamapps/temp/*`, `steamapps/downloading/*` when Steam stopped, orphaned `shadercache/<appid>`)
    if "caches" in selected:
        active_appids: set[str] = set(offline_appids)
        for lib in steam_libs:
            for acf_str in sorted(glob.glob(str(lib / "steamapps/appmanifest_*.acf"))):
                acf_p = Path(acf_str)
                m_id = re.match(r"^appmanifest_(\d+)\.acf$", acf_p.name, re.I)
                if m_id and acf_p.is_file():
                    active_appids.add(m_id.group(1))
            dl_dir = lib / "steamapps/downloading"
            if os.path.isdir(dl_dir) and not os.path.islink(dl_dir):
                for dl_entry in dl_dir.iterdir():
                    if dl_entry.name.isdigit():
                        active_appids.add(dl_entry.name)
                    else:
                        m_st = re.match(r"^state_(\d+)_", dl_entry.name, re.I)
                        if m_st:
                            active_appids.add(m_st.group(1))

        for sr in steam_roots:
            for sc_str in sorted(glob.glob(str(sr / "userdata/*/config/shortcuts.vdf"))):
                scp = Path(sc_str)
                if scp.is_file():
                    try:
                        active_appids |= parse_binary_shortcuts_appids(scp.read_bytes())
                    except OSError:
                        pass

        for lib in steam_libs:
            sapps = lib / "steamapps"
            if not os.path.isdir(sapps):
                continue
            lib_real = lib.resolve(strict=False)
            lib_allowed = [home_real] if lib_real == home_real else [home_real, lib_real]

            # 4a. `steamapps/downloading/*` & `steamapps/temp/*` -- NEVER touch while Steam is running!
            for staging_name in ("downloading", "temp"):
                st_dir = sapps / staging_name
                if not os.path.isdir(st_dir) or os.path.islink(st_dir):
                    if os.path.islink(st_dir):
                        ok_sd, rsn_sd = _check_target_containment(st_dir, sapps, lib_allowed)
                        if not ok_sd:
                            record_skip("caches", st_dir, 0, rsn_sd or "staging symlink escapes Steam library")
                    continue
                children = sorted(st_dir.iterdir(), key=lambda p: p.name)
                if not children:
                    continue
                if st_active:
                    pending_sz = sum(_safe_size_bytes(c) for c in children)
                    record_skip(
                        "caches",
                        st_dir,
                        pending_sz,
                        f"Steam is running (close Steam before cleaning active `steamapps/{staging_name}` staging)",
                    )
                    continue
                for child in children:
                    queue_or_apply_fs_item(
                        "caches",
                        child,
                        expected_parent=st_dir,
                        allowed_for_cat=lib_allowed,
                        detail=f"stale Steam `{staging_name}/{child.name}`",
                    )

            # 4b. Orphaned `steamapps/shadercache/<appid>` (NEVER touches `compatdata/`!)
            sc_dir = sapps / "shadercache"
            if os.path.isdir(sc_dir) and not os.path.islink(sc_dir):
                for entry in sorted(sc_dir.iterdir(), key=lambda p: p.name):
                    if not entry.name.isdigit():
                        continue
                    if not (os.path.isdir(entry) or os.path.islink(entry)):
                        continue
                    if entry.name in active_appids:
                        continue
                    queue_or_apply_fs_item(
                        "caches",
                        entry,
                        expected_parent=sc_dir,
                        allowed_for_cat=lib_allowed,
                        detail=f"orphaned Steam shadercache for uninstalled AppID `{entry.name}`",
                    )

    # 5. `orphans` (orphaned OptiScaler files directly in `~/Games/Heroic/` root + leftover `*.tmp` files)
    if "orphans" in selected:
        heroic_games = home / "Games/Heroic"
        if os.path.isdir(heroic_games) and not os.path.islink(heroic_games):
            for child in sorted(heroic_games.iterdir(), key=lambda p: p.name):
                # Strictly root files only -- NEVER delete game subdirectories!
                if os.path.isdir(child) and not os.path.islink(child):
                    continue
                low_name = child.name.lower()
                is_opti_orphan = low_name in HEROIC_ROOT_ORPHAN_FILES
                is_tmp = low_name.endswith(".tmp")
                if not (is_opti_orphan or is_tmp):
                    continue
                label = (
                    f"orphaned OptiScaler root file `{child.name}`"
                    if is_opti_orphan
                    else f"leftover temporary file `{child.name}`"
                )
                queue_or_apply_fs_item(
                    "orphans",
                    child,
                    expected_parent=heroic_games,
                    allowed_for_cat=[home_real],
                    detail=label,
                )

        tune_state = home / ".local/share/steamos-tune"
        if os.path.isdir(tune_state) and not os.path.islink(tune_state):
            for child in sorted(tune_state.iterdir(), key=lambda p: p.name):
                if os.path.isdir(child) and not os.path.islink(child):
                    continue
                if child.name.lower().endswith(".tmp"):
                    queue_or_apply_fs_item(
                        "orphans",
                        child,
                        expected_parent=tune_state,
                        allowed_for_cat=[home_real],
                        detail=f"leftover steamos-tune staging file `{child.name}`",
                    )

    total_reclaimable = sum(int(categories[c]["reclaimable_bytes"]) for c in VALID_CLEAN_CATEGORIES)
    total_reclaimed = sum(int(categories[c]["reclaimed_bytes"]) for c in VALID_CLEAN_CATEGORIES)
    total_items = sum(int(categories[c]["item_count"]) for c in VALID_CLEAN_CATEGORIES)

    return {
        "dry_run": not apply,
        "applied": bool(apply),
        "selected": [c for c in VALID_CLEAN_CATEGORIES if c in selected],
        "total_items": total_items,
        "total_reclaimable_bytes": total_reclaimable,
        "total_reclaimed_bytes": total_reclaimed,
        "categories": categories,
        "protected": protected,
        "skipped": skipped,
        "skipped_details": skipped_details,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Terminal Report Formatting & SSH Orchestration
# ---------------------------------------------------------------------------

def format_clean_report(
    host: str,
    res: dict[str, Any],
    no_color: bool = False,
) -> str:
    """Render a concise per-category storage reclamation table for `steamos-tune clean`."""
    use_color = (
        not no_color
        and "NO_COLOR" not in os.environ
        and hasattr(sys.stdout, "isatty")
        and sys.stdout.isatty()
    )

    def c(code: str, txt: str) -> str:
        return f"\x1b[{code}m{txt}\x1b[0m" if use_color else txt

    dry_run = bool(res.get("dry_run", True))
    mode_tag = "Plan [DRY-RUN]" if dry_run else "Report [APPLIED]"
    lines = [c("1;36", f"=== steamos-tune :: Storage Clean {mode_tag} ({host}) ===")]
    lines.append(f"  {'Category':<10}  {'Items':>5}  {'Reclaimable':>12}  Summary")
    lines.append(f"  {'-' * 10}  {'-' * 5}  {'-' * 12}  {'-' * 44}")

    cats = res.get("categories") or {}
    for cat in VALID_CLEAN_CATEGORIES:
        cd = cats.get(cat) or {}
        if not cd.get("selected", True):
            continue
        cnt = int(cd.get("item_count") or 0)
        sz = int(cd.get("reclaimable_bytes") or 0)
        items = cd.get("items") or []
        if items:
            previews = [os.path.basename(str(it.get("display_path") or it.get("path"))) for it in items[:3]]
            more = f" (+{len(items) - 3} more)" if len(items) > 3 else ""
            summary = ", ".join(previews) + more
        else:
            summary = "clean (0 B)"
        sz_str = format_bytes(sz)
        row_txt = f"  {cat:<10}  {cnt:>5}  {sz_str:>12}  {summary}"
        lines.append(c("33", row_txt) if (cnt > 0 and dry_run) else (c("32", row_txt) if cnt > 0 else row_txt))

    total_items = int(res.get("total_items") or 0)
    total_reclaimable = int(res.get("total_reclaimable_bytes") or 0)
    total_reclaimed = int(res.get("total_reclaimed_bytes") or 0)

    lines.append("")
    if dry_run:
        if total_items > 0:
            lines.append(
                c("1", f"Total reclaimable: {format_bytes(total_reclaimable)} across {total_items} item(s)")
            )
        else:
            lines.append(c("32", "Nothing to clean (0 B reclaimable across all checked categories)."))
    else:
        lines.append(
            c("1;32", f"Total reclaimed: {format_bytes(total_reclaimed)} across {total_items} item(s)")
        )

    prot = res.get("protected") or []
    if prot:
        lines.append("")
        lines.append("Protected (kept safe):")
        for p in prot:
            lines.append(f"  - [{p['category']}] {p['name']} ({p['reason']})")

    skips = res.get("skipped") or []
    if skips:
        lines.append("")
        lines.append("Skipped:")
        for sk in skips:
            lines.append(f"  - [SKIP] {sk}")

    errs = res.get("errors") or []
    if errs:
        lines.append("")
        lines.append(c("1;31", "Errors:"))
        for e in errs:
            lines.append(f"  - [ERROR] {e}")

    if dry_run:
        lines.append("")
        if total_items > 0:
            sel_list = [k for k in VALID_CLEAN_CATEGORIES if k in set(res.get("selected") or VALID_CLEAN_CATEGORIES)]
            only_arg = f" --only {','.join(sel_list)}" if set(sel_list) != set(VALID_CLEAN_CATEGORIES) else ""
            lines.append("[DRY-RUN] No files were deleted. Pass `--apply` to reclaim this space:")
            lines.append(f"  steamos-tune clean {host}{only_arg} --apply")
        else:
            lines.append("[DRY-RUN] No files were modified.")

    return "\n".join(lines)


def _build_ssh_cmd(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    batch_mode: bool,
) -> list[str]:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise RuntimeError("OpenSSH `ssh` executable not found in PATH.")
    cmd = [ssh_bin, "-o", f"ConnectTimeout={timeout}"]
    if batch_mode or key:
        cmd += ["-o", "BatchMode=yes"]
    if key:
        cmd += ["-i", key, "-o", "IdentitiesOnly=yes"]
    if known_hosts:
        kh = f'"{known_hosts}"' if " " in known_hosts else known_hosts
        cmd += ["-o", f"UserKnownHostsFile={kh}"]
    if port:
        cmd += ["-p", str(port)]
    return cmd


def _invoke_remote_cleaner(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    batch_mode: bool,
    payload: dict[str, Any],
) -> dict[str, Any]:
    cmd = _build_ssh_cmd(host, key, known_hosts, port, timeout, batch_mode)
    remote_cmd = f"python3 - --remote-json {shlex.quote(json.dumps(payload))}"
    cmd += ["--", host, remote_cmd]
    src_bytes = Path(__file__).read_bytes()
    proc = subprocess.run(
        cmd,
        input=src_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=max(timeout + 120, 150),
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Remote clean failed (exit {proc.returncode}): {err}")
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    for ln in reversed(out.splitlines()):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            res = json.loads(ln)
            if "error" in res:
                raise RuntimeError(res["error"])
            return res
    raise RuntimeError(f"Unexpected remote cleaner output: {out[:300]}")


def run_clean(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    only: str | None = None,
    apply: bool = False,
    batch_mode: bool = False,
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    """Execute dry-run (default) or `--apply` storage clean over SSH."""
    parse_clean_only(only)
    res = _invoke_remote_cleaner(
        host=host,
        key=key,
        known_hosts=known_hosts,
        port=port,
        timeout=timeout,
        batch_mode=batch_mode,
        payload={"action": "clean", "only": only, "apply": bool(apply)},
    )
    if as_json:
        print(json.dumps({"host": host, "command": "clean", **res}, indent=2))
    else:
        print(format_clean_report(host=host, res=res, no_color=no_color))
    return 2 if res.get("errors") else 0


def _remote_entrypoint() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--remote-json":
        try:
            payload = json.loads(sys.argv[2])
            if payload.get("action") == "clean":
                out = execute_local_clean(
                    only=payload.get("only"),
                    apply=bool(payload.get("apply", False)),
                )
                print(json.dumps(out))
                return 0
            print(json.dumps({"error": f"Unknown remote action: {payload.get('action')}"}))
            return 2
        except Exception as exc:
            print(json.dumps({"error": str(exc)}))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_remote_entrypoint())
