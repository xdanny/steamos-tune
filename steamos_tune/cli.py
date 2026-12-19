#!/usr/bin/env python3
"""
steamos-tune: Turnkey SSH bootstrapper, optimizer, updater, and diagnostic auditor
for Steam Deck, SteamOS / Bazzite handhelds, and Linux gaming rigs.

Zero external dependencies (Python 3.9+ stdlib + OpenSSH `ssh` client).
Subcommands:
  - `steamos-tune audit [host]` (or shorthand `steamos-tune [host]`): 100% read-only audit
  - `steamos-tune setup [host]`: turnkey idempotent stack bootstrapper
  - `steamos-tune optimize [host]`: backup-first MAKO profile & per-game config optimizer
  - `steamos-tune update [host]`: incremental stack updater
"""

from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import asdict
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

from . import __version__
from .hardware import HardwareProfile, resolve_hardware_profile
from .optimizer import parse_optimize_only, run_optimize
from .provisioner import parse_setup_only, run_setup
from .updater import _extract_ge_token, _norm_ver, apply_updates

SUBCOMMANDS = ("audit", "setup", "optimize", "update")

UPSTREAM_REPOS: dict[str, tuple[str, str]] = {
    "mako": ("eugeniosegala/MAKO", "MAKO"),
    "decky": ("SteamDeckHomebrew/decky-loader", "Decky Loader"),
    "ge_proton": ("GloriousEggroll/proton-ge-custom", "GE-Proton"),
    "helixsr_manager": ("PeroTuncay/DeckyHelixSRManager", "HelixSR Manager"),
    "heroic": ("Heroic-Games-Launcher/HeroicGamesLauncher", "Heroic"),
}

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Self-contained read-only remote collector executed via `python3 -` over SSH.
REMOTE_COLLECTOR_PY = r'''
import concurrent.futures
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
USER = os.environ.get("USER") or HOME.name

_CEA_VIC_TIMINGS = {
    1: (640, 480, 60),
    2: (720, 480, 60),
    3: (720, 480, 60),
    4: (1280, 720, 60),
    16: (1920, 1080, 60),
    17: (720, 576, 50),
    18: (720, 576, 50),
    19: (1280, 720, 50),
    31: (1920, 1080, 50),
    32: (1920, 1080, 24),
    33: (1920, 1080, 25),
    34: (1920, 1080, 30),
    41: (1280, 720, 100),
    47: (1280, 720, 120),
    63: (1920, 1080, 120),
    64: (1920, 1080, 100),
    93: (3840, 2160, 24),
    94: (3840, 2160, 25),
    95: (3840, 2160, 30),
    96: (3840, 2160, 50),
    97: (3840, 2160, 60),
    117: (3840, 2160, 100),
    118: (3840, 2160, 120),
    119: (3840, 2160, 100),
    120: (3840, 2160, 120),
}

def run(cmd, timeout=15):
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            shell=False,
        )
        return p.returncode, p.stdout.strip("\r\n"), p.stderr.strip()
    except Exception as exc:
        return -1, "", str(exc)

def read_text(path, max_bytes=262144):
    try:
        p = Path(path)
        if not p.is_file():
            return None
        with p.open("rb") as f:
            raw = f.read(max_bytes)
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return raw.decode("utf-16", errors="ignore")
        if b"\x00" in raw[:32]:
            return raw.decode("utf-16-le", errors="ignore")
        return raw.decode("utf-8", errors="ignore")
    except Exception:
        return None

def read_json(path):
    txt = read_text(path)
    if not txt:
        return None
    try:
        return json.loads(txt)
    except Exception:
        return None

def read_uptime_pretty():
    txt = read_text("/proc/uptime")
    if not txt:
        return ""
    try:
        secs = int(float(txt.split()[0]))
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        parts = []
        if days:
            parts.append(f"{days} day{'s' if days != 1 else ''}")
        if hours:
            parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
        if mins or not parts:
            parts.append(f"{mins} minute{'s' if mins != 1 else ''}")
        return "up " + ", ".join(parts)
    except Exception:
        return ""

def _parse_dtd_18(dtd):
    if len(dtd) < 18:
        return None
    pclk_10khz = struct.unpack("<H", dtd[0:2])[0]
    if pclk_10khz == 0:
        return None
    h_active = dtd[2] | ((dtd[4] & 0xF0) << 4)
    h_blank = dtd[3] | ((dtd[4] & 0x0F) << 8)
    v_active = dtd[5] | ((dtd[7] & 0xF0) << 4)
    v_blank = dtd[6] | ((dtd[7] & 0x0F) << 8)
    if h_active <= 0 or v_active <= 0 or h_blank <= 0 or v_blank <= 0:
        return None
    hz = round((pclk_10khz * 10000.0) / ((h_active + h_blank) * (v_active + v_blank)))
    return (h_active, v_active, hz) if 24 <= hz <= 480 else None

def parse_edid_refresh(edid_path):
    """Parse max native-resolution refresh rate across base DTDs + CEA-861 + DisplayID."""
    try:
        raw = Path(edid_path).read_bytes()
        if len(raw) < 72 or raw[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
            return None
        modes = []
        base_limit = min(len(raw), 128)
        for off in (54, 72, 90, 108):
            if off + 18 <= base_limit:
                m = _parse_dtd_18(raw[off:off + 18])
                if m:
                    modes.append(m)
        native_dims = {(modes[0][0], modes[0][1]), (modes[0][1], modes[0][0])} if modes else set()
        for blk_start in range(128, len(raw) - 127, 128):
            ext = raw[blk_start:blk_start + 128]
            tag = ext[0]
            if tag == 0x02:
                dtd_off = ext[2]
                if 4 <= dtd_off <= 127:
                    pos = 4
                    while pos < dtd_off:
                        hdr = ext[pos]
                        btag = (hdr >> 5) & 0x07
                        blen = hdr & 0x1F
                        if pos + 1 + blen > dtd_off:
                            break
                        if btag == 2:
                            for svd in ext[pos + 1:pos + 1 + blen]:
                                vic = svd if (128 <= svd <= 219) else (svd & 0x7F)
                                if vic in _CEA_VIC_TIMINGS:
                                    modes.append(_CEA_VIC_TIMINGS[vic])
                        pos += 1 + blen
                    off = dtd_off
                    while off + 18 <= 127:
                        m = _parse_dtd_18(ext[off:off + 18])
                        if m:
                            modes.append(m)
                        off += 18
            elif tag == 0x70:
                end = min(5 + ext[2], 126)
                pos = 5
                while pos + 3 <= end:
                    btag, blen = ext[pos], ext[pos + 2]
                    if pos + 3 + blen > end:
                        break
                    if btag in (0x03, 0x22):
                        unit_hz = 1000.0 if btag == 0x22 else 10000.0
                        off = pos + 3
                        while off + 20 <= pos + 3 + blen:
                            d = ext[off:off + 20]
                            pclk_raw = d[0] | (d[1] << 8) | (d[2] << 16)
                            ha = (d[4] | (d[5] << 8)) + 1
                            hb = (d[6] | (d[7] << 8)) + 1
                            va = (d[12] | (d[13] << 8)) + 1
                            vb = (d[14] | (d[15] << 8)) + 1
                            hz = round(((pclk_raw + 1) * unit_hz) / ((ha + hb) * (va + vb)))
                            if 24 <= hz <= 480:
                                modes.append((ha, va, hz))
                            off += 20
                    pos += 3 + blen
        if not modes:
            return None
        if not native_dims:
            native_dims = {(modes[0][0], modes[0][1]), (modes[0][1], modes[0][0])}
        native_hz = [hz for (w, h, hz) in modes if (w, h) in native_dims]
        return max(native_hz) if native_hz else max(hz for (_, _, hz) in modes)
    except Exception:
        return None

def detect_drm_hardware():
    """Select the primary render GPU card without leaking state across cards."""
    candidates = []
    internal_panel_fallback = None
    try:
        entries = sorted(os.listdir("/sys/class/drm"))
    except OSError:
        entries = []

    for name in entries:
        if not re.fullmatch(r"card\d+", name):
            continue
        card = Path("/sys/class/drm") / name
        dev = card / "device"
        vendor = (read_text(dev / "vendor") or "").strip().lower()
        device = (read_text(dev / "device") or "").strip().lower()
        if not vendor:
            continue
        busy_path = dev / "gpu_busy_percent"
        busy_ok = os.access(busy_path, os.R_OK)

        conns = []
        try:
            for sub in sorted(card.iterdir()):
                if not sub.name.startswith(name + "-"):
                    continue
                status = (read_text(sub / "status") or "").strip()
                if status != "connected":
                    continue
                low_name = sub.name.lower()
                is_internal = any(tok in low_name for tok in ("edp", "dsi", "lvds"))
                modes = (read_text(sub / "modes") or "").splitlines()
                pw = ph = None
                if modes:
                    m = re.match(r"^(\d+)x(\d+)", modes[0].strip())
                    if m:
                        pw, ph = int(m.group(1)), int(m.group(2))
                hz = parse_edid_refresh(sub / "edid")
                conns.append((0 if is_internal else 1, pw, ph, hz))
        except OSError:
            pass
        conns.sort(key=lambda x: x[0])
        pw, ph, hz = (conns[0][1], conns[0][2], conns[0][3]) if conns else (None, None, None)
        if conns and conns[0][0] == 0 and internal_panel_fallback is None and (pw or ph or hz):
            internal_panel_fallback = (pw, ph, hz)

        score = 0
        if vendor == "0x10de":
            score += 70
        elif vendor == "0x1002":
            score += 35 if busy_ok else 25
        elif vendor == "0x8086":
            score += 20
        if conns:
            score += 15
            if conns[0][0] == 0:
                score += 10
        candidates.append((score, {
            "drm_card": name,
            "gpu_pci_vendor": vendor,
            "gpu_pci_device": device or None,
            "gpu_busy_readable": busy_ok,
            "panel_width": pw,
            "panel_height": ph,
            "panel_refresh_hz": hz,
        }))

    if not candidates:
        return {
            "drm_card": None,
            "gpu_pci_vendor": None,
            "gpu_pci_device": None,
            "gpu_busy_readable": False,
            "panel_width": None,
            "panel_height": None,
            "panel_refresh_hz": None,
        }
    candidates.sort(key=lambda x: x[0], reverse=True)
    best = dict(candidates[0][1])
    if best["panel_width"] is None and best["panel_height"] is None and internal_panel_fallback is not None:
        best["panel_width"], best["panel_height"], best["panel_refresh_hz"] = internal_panel_fallback
    return best

def safe_listdir(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []

def safe_iterdir(path):
    try:
        return sorted(Path(path).iterdir())
    except OSError:
        return []

def parse_mako_conf(conf_path):
    profiles = []
    txt = read_text(conf_path)
    if not txt:
        return profiles
    try:
        import tomllib
        doc = tomllib.loads(txt)
        for p in doc.get("profile", []):
            if not isinstance(p, dict):
                continue
            profiles.append({
                "name": p.get("name"),
                "active_in": p.get("active_in"),
                "model": p.get("frame_generation_model"),
                "mode": p.get("mako_fg_mode"),
                "flow_scale": p.get("flow_scale"),
                "adaptive": p.get("adaptive"),
                "target_fps": p.get("target_fps"),
                "anti_lag": p.get("anti_lag"),
                "motion_boost": p.get("fg_motion_boost"),
                "gpu_headroom": p.get("gpu_headroom_percent"),
            })
        return profiles
    except Exception:
        pass

    blocks = re.split(r"(?m)(?=^\[\[profile\]\]\s*$)", txt)[1:]
    for blk in blocks:
        def grab(k):
            m = re.search(rf'(?m)^{re.escape(k)}\s*=\s*(.+)$', blk)
            if not m:
                return None
            val = m.group(1).split("#", 1)[0].strip().strip('"')
            if val == "true":
                return True
            if val == "false":
                return False
            return val
        profiles.append({
            "name": grab("name"),
            "active_in": grab("active_in"),
            "model": grab("frame_generation_model"),
            "mode": grab("mako_fg_mode"),
            "flow_scale": grab("flow_scale"),
            "adaptive": grab("adaptive"),
            "target_fps": grab("target_fps"),
            "anti_lag": grab("anti_lag"),
            "motion_boost": grab("fg_motion_boost"),
            "gpu_headroom": grab("gpu_headroom_percent"),
        })
    return profiles

os_rel = {}
for line in (read_text("/etc/os-release") or "").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        os_rel[k.strip()] = v.strip().strip('"')

is_steamos_os = (os_rel.get("ID") or "").lower() == "steamos" or "steamos" in (os_rel.get("PRETTY_NAME") or "").lower()
drm = detect_drm_hardware()
media_mounts = sorted(set(glob.glob(f"/run/media/{USER}/*") + glob.glob("/run/media/*/*")))

steam_roots = [p for p in [HOME / ".local/share/Steam", HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam"] if p.is_dir()]
steam_root = steam_roots[0] if steam_roots else (HOME / ".local/share/Steam")

steam_libs = [steam_root]
lf_txt = read_text(steam_root / "steamapps/libraryfolders.vdf") or ""
for m in re.finditer(r'"path"\s+"([^"]+)"', lf_txt):
    lp = Path(m.group(1))
    if lp.is_dir() and lp not in steam_libs:
        steam_libs.append(lp)
for mm in media_mounts:
    mp = Path(mm)
    if (mp / "steamapps").is_dir() and mp not in steam_libs:
        steam_libs.append(mp)

valid_scan_roots = []
seen_roots = set()
for root in [lib / "steamapps/common" for lib in steam_libs] + [HOME / "Games/Heroic"]:
    s = str(root)
    if root.is_dir() and s not in seen_roots:
        seen_roots.add(s)
        valid_scan_roots.append(s)

mako_cli = HOME / ".local/share/mako-render/bin/mako-cli"
decky_bin = HOME / "homebrew/services/PluginLoader"

probes = {}
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    probes["ps"] = pool.submit(run, ["ps", "-eo", "comm,args"], 5)
    if is_steamos_os and shutil.which("steamos-select-branch"):
        probes["branch"] = pool.submit(run, ["steamos-select-branch", "-c"], 5)
    if not drm["gpu_pci_vendor"] and shutil.which("vulkaninfo"):
        probes["vulkan"] = pool.submit(run, ["vulkaninfo", "--summary"], 8)
    if shutil.which("steamosctl"):
        probes["sched"] = pool.submit(run, ["steamosctl", "get-cpu-scheduler"], 5)
        probes["boost"] = pool.submit(run, ["steamosctl", "get-cpu-boost-state"], 5)
    if shutil.which("systemctl") and (HOME / "homebrew").exists():
        probes["decky"] = pool.submit(run, ["systemctl", "is-active", "plugin_loader.service"], 5)
    if mako_cli.is_file():
        probes["mako_val"] = pool.submit(run, [str(mako_cli), "validate"], 8)
    if shutil.which("flatpak"):
        probes["flatpak"] = pool.submit(run, ["flatpak", "list", "--all", "--columns=application,branch,version,runtime"], 10)
    if valid_scan_roots and shutil.which("find"):
        probes["opti_find"] = pool.submit(
            run,
            [
                "find", "-P", *valid_scan_roots,
                "-maxdepth", "5",
                "(", "-name", "Prefixes", "-o", "-iname", "*backup*", ")", "-prune",
                "-o", "-name", "OptiScaler.ini", "-print",
            ],
            12,
        )

    disks = []
    for mount in ["/", "/home"] + media_mounts:
        try:
            if not os.path.ismount(mount):
                continue
            st = os.statvfs(mount)
            total = st.f_blocks * st.f_frsize
            avail = st.f_bavail * st.f_frsize
            used = total - (st.f_bfree * st.f_frsize)
            pct = round((used / total) * 100, 1) if total else 0.0
            disks.append({
                "mount": mount,
                "total_gb": round(total / (1024**3), 1),
                "avail_gb": round(avail / (1024**3), 1),
                "used_pct": pct,
            })
        except OSError:
            continue

    meminfo = {}
    for line in (read_text("/proc/meminfo") or "").splitlines():
        mm = re.match(r"^(\w+):\s+(\d+)", line)
        if mm:
            meminfo[mm.group(1)] = int(mm.group(2))

    swap_lines = (read_text("/proc/swaps") or "").splitlines()[1:]
    zram_algo = (read_text("/sys/block/zram0/comp_algorithm") or "").strip()
    zram_size_b = int((read_text("/sys/block/zram0/disksize") or "0").strip() or 0)

    sysctls = {}
    for key in (
        "vm.swappiness",
        "vm.vfs_cache_pressure",
        "vm.compaction_proactiveness",
        "vm.page_lock_unfairness",
        "vm.max_map_count",
        "kernel.split_lock_mitigate",
    ):
        sval = read_text("/proc/sys/" + key.replace(".", "/"))
        if sval is not None:
            sysctls[key] = sval.strip()

    plugins = []
    for entry in safe_iterdir(HOME / "homebrew/plugins"):
        if not entry.is_dir():
            continue
        pkg = read_json(entry / "package.json") or {}
        plg = read_json(entry / "plugin.json") or {}
        plugins.append({
            "dir": entry.name,
            "name": plg.get("name") or pkg.get("name") or entry.name,
            "version": pkg.get("version"),
        })

    mako_active = read_json(HOME / ".local/share/mako-render/active-renderer.json")
    mako_fp_state = read_json(HOME / ".local/share/mako-render/flatpak-runtimes.json")
    mako_shaders = read_json(HOME / ".cache/mako-render/mako-fg/prepared.json")
    mako_profiles = parse_mako_conf(HOME / ".config/mako-render/conf.toml")

    ge_steam = []
    for d in safe_iterdir(steam_root / "compatibilitytools.d"):
        if d.is_dir():
            ver = (read_text(d / "version") or "").strip()
            ge_steam.append({"dir": d.name, "version": ver})

    heroic_protons = []
    for d in safe_iterdir(HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"):
        if d.is_dir():
            ver = (read_text(d / "version") or "").strip()
            heroic_protons.append({"dir": d.name, "version": ver})

    steam_global_compat = None
    cfg_vdf = read_text(steam_root / "config/config.vdf", max_bytes=1048576) or ""
    if cfg_vdf:
        _toks = [
            ("STR", _m.group(1)) if _m.group(1) is not None else (_m.group(2), _m.group(2))
            for _m in re.finditer(r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|([{}])', cfg_vdf)
            if _m.group(1) is not None or _m.group(2) is not None
        ]
        _d = 0
        _i = 0
        _n = len(_toks)
        while _i < _n and steam_global_compat is None:
            _k, _v = _toks[_i]
            if _k == "{":
                _d += 1
            elif _k == "}":
                _d = max(0, _d - 1)
            elif _k == "STR" and _v == "CompatToolMapping" and _i + 1 < _n and _toks[_i + 1][0] == "{":
                _md = _d + 1
                _j = _i + 2
                _cd = _md
                while _j < _n and _cd >= _md:
                    _tk, _tv = _toks[_j]
                    if _tk == "{":
                        _cd += 1
                    elif _tk == "}":
                        _cd -= 1
                    elif _cd == _md and _tk == "STR" and _j + 1 < _n and _toks[_j + 1][0] == "{" and _tv == "0":
                        _zd0 = _md + 1
                        _kk = _j + 2
                        _zd = _zd0
                        while _kk < _n and _zd >= _zd0:
                            _zk, _zv = _toks[_kk]
                            if _zk == "{":
                                _zd += 1
                            elif _zk == "}":
                                _zd -= 1
                            elif _zd == _zd0 and _zk == "STR" and _kk + 1 < _n and _toks[_kk + 1][0] == "STR":
                                if _zv == "name":
                                    steam_global_compat = _toks[_kk + 1][1]
                                    break
                                _kk += 1
                            _kk += 1
                        break
                    _j += 1
            _i += 1

    steam_games = {}
    for lib in steam_libs:
        for acf in glob.glob(str(lib / "steamapps/appmanifest_*.acf")):
            txt = read_text(acf) or ""
            aid = re.search(r'"appid"\s+"(\d+)"', txt)
            nm = re.search(r'"name"\s+"([^"]+)"', txt)
            idir = re.search(r'"installdir"\s+"([^"]+)"', txt)
            if aid and nm:
                name = nm.group(1)
                if any(skip in name for skip in ("Steam Linux Runtime", "Proton ", "Proton Experimental", "Steamworks Common", "Lossless Scaling")):
                    continue
                steam_games[aid.group(1)] = {
                    "appid": aid.group(1),
                    "name": name,
                    "installdir": idir.group(1) if idir else "",
                    "launch_options": "",
                }

    for vdf in glob.glob(str(steam_root / "userdata/*/config/localconfig.vdf")):
        txt = read_text(vdf, max_bytes=2097152) or ""
        stack = []
        pending = None
        for line in txt.splitlines():
            s = line.strip()
            if s == "{":
                stack.append(pending)
                pending = None
            elif s == "}":
                if stack:
                    stack.pop()
                pending = None
            else:
                m2 = re.match(r'^"([^"]+)"\s+"((?:\\.|[^"\\])*)"$', s)
                if m2:
                    k, v = m2.group(1), m2.group(2)
                    if k == "LaunchOptions" and stack and stack[-1] in steam_games:
                        steam_games[stack[-1]]["launch_options"] = v
                else:
                    m1 = re.match(r'^"([^"]+)"$', s)
                    if m1:
                        pending = m1.group(1)

    heroic_games = []
    for cfg_path in sorted(glob.glob(str(HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/GamesConfig/*.json"))):
        if os.path.basename(cfg_path) == "default.json":
            continue
        j = read_json(cfg_path) or {}
        for k, v in j.items():
            if isinstance(v, dict) and "wineVersion" in v:
                heroic_games.append({
                    "id": k,
                    "exe": os.path.basename(v.get("targetExe") or v.get("winePrefix") or k),
                    "proton": (v.get("wineVersion") or {}).get("name"),
                    "wrappers": [w.get("exe") for w in (v.get("wrapperOptions") or []) if isinstance(w, dict)],
                    "verbose_logs": bool(v.get("verboseLogs")),
                    "gamemode": bool(v.get("useGameMode")),
                    "launcher_args": v.get("launcherArgs") or "",
                })

    game_checks = []
    def find_compat_file(appid, rel_path):
        for lib in steam_libs:
            p = lib / "steamapps/compatdata" / appid / "pfx" / rel_path
            if p.is_file():
                return p
        return None

    rdr_p = find_compat_file("1174180", "drive_c/users/steamuser/Documents/Rockstar Games/Red Dead Redemption 2/Settings/system.xml")
    if rdr_p:
        rdr_xml = read_text(rdr_p) or ""
        def xml_val(tag):
            m = re.search(rf'<{tag}\s+value="([^"]+)"', rdr_xml)
            return m.group(1) if m else None
        game_checks.append({
            "game": "Red Dead Redemption 2",
            "async_compute": xml_val("asyncComputeEnabled"),
            "transfer_queues": xml_val("transferQueuesEnabled"),
            "triple_buffered": xml_val("tripleBuffered"),
            "vsync": xml_val("vSync"),
        })

    cp_p = HOME / "Games/Heroic/Prefixes/default/Cyberpunk 2077/drive_c/users/steamuser/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json"
    if not cp_p.is_file():
        cp_p = find_compat_file("1091500", "drive_c/users/steamuser/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json")
    if cp_p:
        cp_json = read_json(cp_p)
        if cp_json:
            cp_opts = {}
            for g in cp_json.get("data", []):
                for o in g.get("options", []):
                    if o.get("name") in ("ResolutionScaling", "FSR4", "VSync", "FrameGeneration", "FSR4_FrameGeneration"):
                        cp_opts[o["name"]] = o.get("value")
            game_checks.append({"game": "Cyberpunk 2077", **cp_opts})

    w3_p = find_compat_file("292030", "drive_c/users/steamuser/Documents/The Witcher 3/dx12user.settings")
    if w3_p:
        w3_txt = read_text(w3_p) or ""
        def ini_val(k):
            m = re.search(rf"(?m)^{k}=([^\r\n]+)", w3_txt)
            return m.group(1).strip() if m else None
        game_checks.append({
            "game": "The Witcher 3",
            "enable_rt": ini_val("EnableRT"),
            "hairworks": ini_val("HairWorksLevel"),
            "ssao": ini_val("SSAOEnabled"),
            "vsync": ini_val("VSync"),
            "tex_budget": ini_val("TextureMemoryBudget"),
        })

    sek_p = find_compat_file("814380", "drive_c/users/steamuser/AppData/Roaming/Sekiro/GraphicsConfig.xml")
    if sek_p:
        sek_txt = read_text(sek_p) or ""
        def tag_val(t):
            m = re.search(rf"<{t}>([^<]+)</{t}>", sek_txt)
            return m.group(1).strip() if m else None
        game_checks.append({
            "game": "Sekiro",
            "ssao": tag_val("SSAO"),
            "shadows": tag_val("ShadowQuality"),
            "volumetrics": tag_val("VolumetricEffectQuality"),
            "motion_blur": tag_val("MotionBlur"),
        })

    for lib in steam_libs:
        gow_p = lib / "steamapps/common/GodOfWar/settings.ini"
        if gow_p.is_file():
            gow_txt = read_text(gow_p) or ""
            def gval(k):
                m = re.search(rf"(?m)^{k}=([^\s;]+)", gow_txt)
                return m.group(1).strip() if m else None
            game_checks.append({
                "game": "God of War",
                "vsync": gval("Vsync"),
                "dlss": gval("DLSSQuality"),
                "latency_stats": gval("LatencyStats"),
            })
            break

def probe_res(name):
    fut = probes.get(name)
    return fut.result() if fut else (-1, "", "")

_, ps_out, _ = probe_res("ps")
_, branch_out, _ = probe_res("branch")
_, vk_out, _ = probe_res("vulkan")
_, cpu_sched, _ = probe_res("sched")
_, cpu_boost, _ = probe_res("boost")
_, decky_active, _ = probe_res("decky")
_, fp_all, _ = probe_res("flatpak")
_, opti_out, _ = probe_res("opti_find")

vk_lines = [
    l.strip()
    for l in vk_out.splitlines()
    if any(tok in l for tok in ("deviceName", "driverInfo", "apiVersion"))
][:12]

if "gamescope" in ps_out and "gamepadui" in ps_out:
    session_mode = "game_mode"
elif any(wm in ps_out for wm in ("plasmashell", "gnome-shell", "sway", "Hyprland", "xfce4-session")):
    session_mode = "desktop_mode"
else:
    session_mode = "headless/unknown"

data = {}
data["system"] = {
    "hostname": (read_text("/etc/hostname") or "").strip(),
    "user": USER,
    "product": (read_text("/sys/class/dmi/id/product_name") or "").strip(),
    "product_family": (read_text("/sys/class/dmi/id/product_family") or "").strip(),
    "product_version": (read_text("/sys/class/dmi/id/product_version") or "").strip(),
    "sys_vendor": (read_text("/sys/class/dmi/id/sys_vendor") or "").strip(),
    "chassis_type": (read_text("/sys/class/dmi/id/chassis_type") or "").strip(),
    "bios": (read_text("/sys/class/dmi/id/bios_version") or "").strip(),
    "has_battery": bool(glob.glob("/sys/class/power_supply/BAT*")),
    "os_id": os_rel.get("ID"),
    "os_name": os_rel.get("PRETTY_NAME"),
    "os_variant": os_rel.get("VARIANT_ID") or os_rel.get("VARIANT"),
    "os_image": os_rel.get("IMAGE_ID"),
    "steamos_version": os_rel.get("VERSION_ID"),
    "steamos_build": os_rel.get("BUILD_ID"),
    "steamos_branch": branch_out.strip() or os_rel.get("STEAMOS_BRANCH"),
    "kernel": os.uname().release,
    "uptime": read_uptime_pretty(),
    "session_mode": session_mode,
    "vulkan_summary": vk_lines,
    **drm,
}

data["storage_memory"] = {
    "disks": disks,
    "ram_total_gb": round(meminfo.get("MemTotal", 0) / (1024**2), 1),
    "ram_avail_gb": round(meminfo.get("MemAvailable", 0) / (1024**2), 1),
    "zram_gb": round(zram_size_b / (1024**3), 1),
    "zram_algo": zram_algo,
    "swaps": [l.strip() for l in swap_lines if l.strip()],
}

cpu_sched = re.sub(r"^CPU Scheduler:\s*", "", cpu_sched).strip()
cpu_boost = re.sub(r"^CPU Boost State:\s*", "", cpu_boost).strip()
ntsync_exists = os.path.exists("/dev/ntsync")
ntsync_rw = os.access("/dev/ntsync", os.R_OK | os.W_OK) if ntsync_exists else False

data["tuning"] = {
    "sched_ext_state": (read_text("/sys/kernel/sched_ext/state") or "").strip(),
    "sched_ext_ops": (read_text("/sys/kernel/sched_ext/root/ops") or "").strip(),
    "steamos_scheduler": cpu_sched,
    "steamos_cpu_boost": cpu_boost,
    "cpu_boost_sysfs": (read_text("/sys/devices/system/cpu/cpufreq/boost") or "").strip(),
    "scaling_driver": (read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver") or "").strip(),
    "scaling_governor": (read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor") or "").strip(),
    "epp": (read_text("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference") or "").strip(),
    "gpu_busy_readable": drm["gpu_busy_readable"],
    "ntsync_present": ntsync_exists,
    "ntsync_accessible": ntsync_rw,
    "sysctl": sysctls,
    "sysctl_d_files": safe_listdir("/etc/sysctl.d"),
    "thp_enabled": (read_text("/sys/kernel/mm/transparent_hugepage/enabled") or "").strip(),
}

decky_ver = None
m_ver = re.search(r"Decky Loader (v[0-9]+\.[0-9]+\.[0-9]+[^\s]*)", ps_out)
if m_ver:
    decky_ver = m_ver.group(1)

data["decky"] = {
    "service_active": decky_active.strip() == "active",
    "binary_present": decky_bin.is_file(),
    "version": decky_ver,
    "plugins": plugins,
}

mako_fp_branches = []
mesa_versions = []
heroic_version = None
heroic_runtime = None
for line in fp_all.splitlines():
    parts = [x.strip() for x in line.split("\t")]
    if not parts or not parts[0]:
        continue
    app = parts[0]
    br = parts[1] if len(parts) > 1 else ""
    ver = parts[2] if len(parts) > 2 else ""
    rt = parts[3] if len(parts) > 3 else ""
    if app == "org.freedesktop.Platform.VulkanLayer.makorender" and br:
        if br not in mako_fp_branches:
            mako_fp_branches.append(br)
    elif app == "com.heroicgameslauncher.hgl":
        if ver:
            heroic_version = ver
        if rt:
            heroic_runtime = rt.split("/")[-1]
    elif app == "org.freedesktop.Platform.GL.default" and re.fullmatch(r"\d+\.\d+", br) and ver:
        entry = f"{br}:{ver}"
        if entry not in mesa_versions:
            mesa_versions.append(entry)

if heroic_version and not heroic_runtime and shutil.which("flatpak"):
    _, rt_out, _ = run(["flatpak", "info", "--show-runtime", "com.heroicgameslauncher.hgl"], timeout=5)
    if rt_out:
        heroic_runtime = rt_out.strip().split("/")[-1]

mako_validate = None
if "mako_val" in probes:
    rc, out, err = probe_res("mako_val")
    mako_validate = {"ok": rc == 0, "output": (out or err).strip()[:200]}

mako_plugin_ver = next((p["version"] for p in plugins if p["dir"].lower() == "mako"), None)
data["mako"] = {
    "installed": bool(mako_active or mako_plugin_ver),
    "plugin_version": mako_plugin_ver,
    "renderer_version": (mako_active or {}).get("version"),
    "renderer_owner": (mako_active or {}).get("owner"),
    "flatpak_branches": sorted(mako_fp_branches),
    "flatpak_runtimes": sorted(list(((mako_fp_state or {}).get("runtimes") or {}).keys())),
    "shaders_state": (mako_shaders or {}).get("state"),
    "vrr_lease_running": "mako-vrr-lease" in ps_out,
    "validate": mako_validate,
    "profiles": mako_profiles,
}

data["proton"] = {
    "steam_global_compat": steam_global_compat,
    "steam_custom_tools": ge_steam,
    "heroic_protons": heroic_protons,
}

data["flatpak"] = {
    "heroic_version": heroic_version,
    "heroic_runtime_branch": heroic_runtime,
    "mesa_gl_versions": sorted(mesa_versions),
}

optiscalers = []
seen_inis = set()
for ini_path in sorted(l.strip() for l in opti_out.splitlines() if l.strip()):
    if ini_path in seen_inis or ini_path == str(HOME / "Games/Heroic/OptiScaler.ini"):
        continue
    seen_inis.add(ini_path)
    txt = read_text(ini_path) or ""
    def ini_get(key, section_txt=txt):
        m = re.search(rf"(?im)^\s*{re.escape(key)}\s*=\s*([^\r\n]+)", section_txt)
        if not m:
            return None
        return re.split(r"[;#]", m.group(1), maxsplit=1)[0].strip()
    fsr_sec = re.search(r"(?im)^\[FSR\]\s*$(.*?)(?=^\[|\Z)", txt, re.S)
    rel = ini_path.replace(str(HOME) + "/", "~/")
    optiscalers.append({
        "path": rel,
        "dx12": ini_get("Dx12Upscaler"),
        "dx11": ini_get("Dx11Upscaler"),
        "fsr_index": ini_get("UpscalerIndex", fsr_sec.group(1)) if fsr_sec else None,
    })

data["games"] = {
    "steam": list(steam_games.values()),
    "heroic": heroic_games,
    "optiscaler": optiscalers,
    "helixsr_manager_version": next((p["version"] for p in plugins if "helix" in p["dir"].lower()), None),
}

data["game_checks"] = game_checks

if "--bench-mako" in sys.argv and mako_cli.is_file():
    bw = drm["panel_width"] or 1280
    bh = drm["panel_height"] or 800
    if (bw, bh) in ((720, 1280), (800, 1280), (900, 1600), (1080, 1920), (1200, 1920), (1440, 2560), (1600, 2560)):
        bw, bh = bh, bw
    bench = []
    for mode, flow in [("quality", "1.0"), ("balanced", "0.8"), ("balanced", "0.7")]:
        rc, out, err = run([
            str(mako_cli), "benchmark", "--profile",
            "-w", str(bw), "-h", str(bh), "-m", "2",
            "-f", flow, "--mako-fg-mode", mode,
            "--profile-warmup", "12", "--profile-samples", "30",
        ], timeout=45)
        spans = [float(x) / 1000.0 for x in re.findall(r"gpu_span=([0-9.]+)", out + "\n" + err)]
        if spans:
            bench.append({
                "width": bw,
                "height": bh,
                "mode": mode,
                "flow_scale": float(flow),
                "avg_gpu_ms": round(sum(spans) / len(spans), 2),
                "samples": len(spans),
            })
    data["mako_benchmark"] = bench

print(json.dumps(data))
'''


def _proton_major(name: str) -> int | None:
    m = re.search(r"(?:GE-Proton|Proton[ _-])(\d+)", name or "", re.I)
    return int(m.group(1)) if m else None


def _fetch_one_repo(key: str, repo: str, label: str, timeout: float) -> tuple[str, dict[str, str]]:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"User-Agent": f"steamos-tune/{__version__}"}
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        tag = payload.get("tag_name", "")
        clean = re.sub(r"^(plugin-|render-|v)", "", tag)
        return key, {
            "label": label,
            "repo": repo,
            "tag": tag,
            "version": clean,
            "published": (payload.get("published_at") or "")[:10],
        }
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return key, {"label": label, "repo": repo, "error": str(exc)}


def fetch_upstream_versions(timeout: float = 8.0) -> dict[str, dict[str, str]]:
    """Fetch latest upstream release tags concurrently from GitHub API."""
    results: dict[str, dict[str, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(UPSTREAM_REPOS)) as ex:
        futs = [
            ex.submit(_fetch_one_repo, key, repo, label, timeout)
            for key, (repo, label) in UPSTREAM_REPOS.items()
        ]
        for fut in concurrent.futures.as_completed(futs):
            k, val = fut.result()
            results[k] = val
    return results


def run_remote_collector(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    bench_mako: bool,
    batch_mode: bool,
) -> dict[str, Any]:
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

    remote_cmd = "python3 - --bench-mako" if bench_mako else "python3 -"
    cmd += ["--", host, remote_cmd]

    outer_timeout = max(timeout + 180, 200) if bench_mako else max(timeout + 45, 60)
    proc = subprocess.run(
        cmd,
        input=REMOTE_COLLECTOR_PY.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=outer_timeout,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"SSH diagnostic failed (exit {proc.returncode}): {err}")

    out = proc.stdout.decode("utf-8", errors="replace").strip()
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    raise RuntimeError(f"Unexpected remote output (no JSON object found): {out[:300]}")


def evaluate_findings(
    data: dict[str, Any],
    hw: HardwareProfile,
    upstream: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Analyze collected telemetry using the resolved HardwareProfile."""
    findings: list[dict[str, str]] = []

    def add(severity: str, area: str, message: str, fix: str = "") -> None:
        findings.append({"severity": severity, "area": area, "message": message, "fix": fix})

    for d in data.get("storage_memory", {}).get("disks", []):
        mount = d.get("mount")
        used_pct = d.get("used_pct", 0)
        avail_gb = d.get("avail_gb", 999)
        if mount == "/" and used_pct >= 92:
            add("WARN", "Storage", f"Root filesystem `/` is {used_pct}% full ({avail_gb} GB free).")
        if mount == "/home" and avail_gb < 20:
            add("WARN", "Storage", f"`/home` has only {avail_gb} GB free (risks shader/update slowdowns).")

    tuning = data.get("tuning", {})
    sysctl = tuning.get("sysctl", {})
    wipe_note = " (SteamOS A/B updates wipe /etc/sysctl.d custom tuning)" if hw.is_steamos else ""
    if sysctl.get("vm.swappiness") and int(sysctl["vm.swappiness"]) > 20:
        add(
            "WARN",
            "Kernel VM",
            f"vm.swappiness={sysctl['vm.swappiness']}{wipe_note}.",
            "Configure /etc/sysctl.d/99-gaming.conf with vm.swappiness=10, vm.compaction_proactiveness=0, vm.page_lock_unfairness=1 and run `sudo sysctl --system`.",
        )
    if sysctl.get("vm.compaction_proactiveness") and int(sysctl["vm.compaction_proactiveness"]) > 0:
        add(
            "WARN",
            "Kernel VM",
            f"vm.compaction_proactiveness={sysctl['vm.compaction_proactiveness']} can trigger mid-game kcompactd0 hitches.",
            "Set vm.compaction_proactiveness=0 in /etc/sysctl.d/99-gaming.conf.",
        )
    if tuning.get("sched_ext_state") == "enabled" and "lavd" in tuning.get("sched_ext_ops", ""):
        add("OK", "Scheduler", f"LAVD scheduler active ({tuning['sched_ext_ops']}).")
    elif hw.is_steamos:
        add("INFO", "Scheduler", f"sched_ext={tuning.get('sched_ext_state') or 'off'}; consider enabling LAVD via `steamosctl set-cpu-scheduler lavd`.")

    proton = data.get("proton", {})
    ntsync_ready = bool(tuning.get("ntsync_present") and tuning.get("ntsync_accessible"))
    if ntsync_ready:
        add("OK", "NTSYNC", "Kernel /dev/ntsync is present and accessible.")
        g_compat = proton.get("steam_global_compat") or ""
        g_major = _proton_major(g_compat)
        if not (g_major and g_major >= 11):
            tdp_hint = (
                f" (on {hw.shared_apu_tdp_w} W shared-TDP handhelds, NTSYNC shifts CPU watts straight to GPU clocks)"
                if hw.ntsync_tdp_headroom_note and hw.shared_apu_tdp_w
                else ""
            )
            add(
                "WARN",
                "Proton",
                f"Steam global Proton is `{g_compat or 'default'}` - GE-Proton11+ leverages /dev/ntsync{tdp_hint}.",
                "Install latest GE-Proton11+ in compatibilitytools.d and set it as default.",
            )

    heroic_latest_major: int | None = None
    for hp in proton.get("heroic_protons", []):
        if (hp.get("dir") or "").lower() == "ge-proton-latest":
            tok = _extract_ge_token(hp.get("version", ""))
            if tok:
                heroic_latest_major = _proton_major(tok)
            break

    for hg in data.get("games", {}).get("heroic", []):
        exe_name = hg.get("exe") or hg.get("id") or "unknown"
        p_name = hg.get("proton") or ""
        if ntsync_ready:
            h_major = _proton_major(p_name)
            is_ge_latest = "ge-proton-latest" in p_name.lower()
            stale_ge_latest = is_ge_latest and (heroic_latest_major is not None and heroic_latest_major < 11)
            if stale_ge_latest or (not is_ge_latest and ("experimental" in p_name.lower() or (h_major is not None and h_major < 11))):
                add(
                    "INFO",
                    "Heroic",
                    f"Heroic game `{exe_name}` uses `{p_name}` instead of GE-Proton11+ (NTSYNC).",
                    "Switch to latest GE-Proton11+ in Heroic Game Settings.",
                )
        if hg.get("verbose_logs"):
            add("WARN", "Heroic", f"Verbose logging is enabled for `{exe_name}` (causes disk I/O overhead).")
        launcher_args = hg.get("launcher_args") or ""
        if any(flag in launcher_args for flag in ("-benchmark", "--launcher-skip")):
            add("WARN", "Heroic", f"`{exe_name}` still has leftover benchmark flags in launcherArgs (`{launcher_args}`).")

    decky = data.get("decky", {})
    plugin_list = decky.get("plugins", [])
    if plugin_list and not decky.get("service_active"):
        add("ACTION", "Decky", f"{len(plugin_list)} Decky plugin(s) installed, but `plugin_loader.service` is not active.", "Run `sudo systemctl restart plugin_loader.service`.")
    plugin_names = [(p.get("dir") or "").lower() for p in plugin_list]
    if any("mako" in n for n in plugin_names) and any("lsfg" in n for n in plugin_names):
        add("ACTION", "Decky", "Both MAKO and LSFG-VK plugins are installed - do not stack Vulkan FG wrappers.", "Remove Decky LSFG-VK.")
    if any("helix" in n for n in plugin_names) and any("optiscaler" in n for n in plugin_names):
        add("WARN", "Decky", "Both HelixSR Manager and Decky OptiScaler are installed (redundant).", "Keep HelixSR Manager and remove Decky OptiScaler.")

    mako = data.get("mako", {})
    if mako.get("installed"):
        pv_raw, rv_raw = mako.get("plugin_version"), mako.get("renderer_version")
        pv = pv_raw.lstrip("v") if pv_raw else None
        rv = rv_raw.lstrip("v") if rv_raw else None
        if pv and not rv:
            add("ACTION", "MAKO", f"MAKO Decky v{pv} is installed, but native MAKO Renderer is missing.", "Open MAKO Decky -> Install MAKO Renderer.")
        elif pv and rv and _norm_ver(pv) != _norm_ver(rv):
            add("ACTION", "MAKO", f"Version mismatch: MAKO Decky={pv} vs Renderer={rv}.", "Open MAKO Decky -> Install MAKO Renderer & refresh Flatpak extension.")
        else:
            add("OK", "MAKO", f"MAKO Decky & Renderer synced at v{rv or pv} (shaders={mako.get('shaders_state') or 'unknown'}).")

        if mako.get("validate") and not mako["validate"].get("ok"):
            add("ACTION", "MAKO", f"`mako-cli validate` failed: {mako['validate'].get('output')}")
        if mako.get("shaders_state") != "ready":
            add("WARN", "MAKO", f"MAKO FG shaders state is `{mako.get('shaders_state') or 'missing'}`.", "Run `~/.local/share/mako-render/bin/mako-cli prepare-mako-fg`.")

        heroic_rt = data.get("flatpak", {}).get("heroic_runtime_branch")
        if heroic_rt and heroic_rt not in (mako.get("flatpak_branches") or []):
            add("WARN", "MAKO", f"Heroic runs on Flatpak runtime `{heroic_rt}`, but MAKO Flatpak VulkanLayer `{heroic_rt}` is not installed.", "Open MAKO Decky -> Flatpak Setup -> Install/Update.")
        if heroic_rt and not mako.get("vrr_lease_running") and decky.get("service_active"):
            add("INFO", "MAKO", "`mako-vrr-lease` helper is not running (Flatpak Game Mode VRR discovery may be inactive).")

        if hw.flag_quality_flow1_heavy:
            heavy_profiles = [
                p.get("name") or "<unnamed>"
                for p in mako.get("profiles", [])
                if p.get("mode") == "quality" and str(p.get("flow_scale")) in ("1.0", "1")
            ]
            if heavy_profiles:
                add(
                    "WARN",
                    "MAKO",
                    f"Heavy `quality @ 1.0` FG profile(s) on {hw.display_name}: {', '.join(heavy_profiles)}.",
                    f"Switch to `{hw.recommended_mako_mode}` + `flow_scale = {hw.recommended_flow_scale}` to free GPU headroom.",
                )
        no_antilag = [
            p.get("name") or "<unnamed>"
            for p in mako.get("profiles", [])
            if p.get("anti_lag") is False or str(p.get("anti_lag")).lower() == "false"
        ]
        if no_antilag:
            add("INFO", "MAKO", f"Anti-Lag is disabled on {len(no_antilag)} MAKO profile(s).", "Enable `anti_lag = true` to cap DXVK/VKD3D frame queue to 1.")

    optis = data.get("games", {}).get("optiscaler", [])
    has_helixsr = bool(data.get("games", {}).get("helixsr_manager_version"))
    if optis and has_helixsr:
        bad_dx12 = [o["path"] for o in optis if (o.get("dx12") or "").lower() != "ffx"]
        bad_dx11 = [
            o["path"]
            for o in optis
            if (o.get("dx11") or "").lower() not in ("", "auto", "ffx_12", "ffx")
        ]
        bad_idx = [o["path"] for o in optis if (o.get("fsr_index") or "") != "0"]
        if bad_dx12:
            add("WARN", "HelixSR", f"OptiScaler `Dx12Upscaler` is not `ffx` (HLX FSR 4 Lite) in: {', '.join(bad_dx12)}.", "Set Dx12Upscaler=ffx and [FSR] UpscalerIndex=0 in OptiScaler.ini.")
        if bad_dx11:
            add("WARN", "HelixSR", f"OptiScaler `Dx11Upscaler` drifted from `ffx_12` in: {', '.join(bad_dx11)}.", "Set Dx11Upscaler=ffx_12 and [FSR] UpscalerIndex=0 in OptiScaler.ini.")
        if bad_idx:
            add("WARN", "HelixSR", f"OptiScaler `[FSR] UpscalerIndex` is not `0` in: {', '.join(bad_idx)}.", "Set UpscalerIndex=0 under [FSR] in OptiScaler.ini.")
        if not bad_dx12 and not bad_dx11 and not bad_idx:
            add("OK", "HelixSR", f"All {len(optis)} OptiScaler.ini game configs verified on HLX FSR 4 Lite (`Dx12Upscaler=ffx`, `UpscalerIndex=0`).")
    elif optis:
        add("INFO", "OptiScaler", f"Detected {len(optis)} OptiScaler.ini config(s) without HelixSR Manager.")

    for g in data.get("games", {}).get("steam", []):
        g_name = g.get("name") or g.get("appid") or "Unknown Game"
        lo = g.get("launch_options") or ""
        if "lsfg" in lo.lower() and "mako-run" in lo:
            add("ACTION", "Launch Options", f"`{g_name}` mixes LSFG and mako-run in launch options.", "Remove legacy LSFG wrapper/flags.")
        elif "~/lsfg" in lo:
            add("WARN", "Launch Options", f"`{g_name}` still references legacy `~/lsfg`.", "Switch to `~/.local/bin/mako-run %command%` or clear it.")
        if any(flag in lo for flag in ("-benchmark", "--launcher-skip")):
            add("WARN", "Launch Options", f"`{g_name}` has leftover benchmark flag(s) in Steam LaunchOptions.")

    for gc in data.get("game_checks", []):
        gname = gc.get("game")
        if gname == "Red Dead Redemption 2" and hw.gpu_vendor == "amd" and gc.get("async_compute") == "false":
            add("WARN", "Game Config", "RDR2 has `asyncComputeEnabled=false` on AMD RDNA (leaves 4-8% DX12 performance unused).", "Set asyncComputeEnabled=true and transferQueuesEnabled=true in system.xml.")
        if gname == "The Witcher 3" and hw.flag_ray_tracing and gc.get("enable_rt") == "true":
            add("WARN", "Game Config", f"The Witcher 3 has Ray Tracing enabled on {hw.display_name}.")
        if gname == "Sekiro" and hw.flag_high_presets_in_heavy_games and gc.get("ssao") == "HIGH" and gc.get("shadows") == "HIGH":
            add("WARN", "Game Config", f"Sekiro has SSAO & Shadows on HIGH (drops below 60 FPS on {hw.display_name}).", "Drop SSAO/Shadows/Volumetrics to MEDIUM/LOW in GraphicsConfig.xml.")
        if gname == "Cyberpunk 2077" and mako.get("installed") and gc.get("FrameGeneration") not in (None, "Off", False):
            add("WARN", "Game Config", "Cyberpunk 2077 has in-game FrameGeneration enabled alongside MAKO FG.", "Disable in-game Frame Generation when using MAKO.")
        if gname == "God of War" and gc.get("latency_stats") == "On" and hw.gpu_vendor == "amd":
            add("INFO", "Game Config", "God of War has NVIDIA `LatencyStats=On` on an AMD GPU.", "Set `LatencyStats=Off` in settings.ini.")

    if upstream:
        def cmp_up(key: str, installed: str | None) -> None:
            info = upstream.get(key)
            if not info or not installed:
                return
            if "error" in info:
                add("INFO", "Updates", f"Could not check {info['label']} upstream release ({info['error']}).")
                return
            if _norm_ver(info["version"]) > _norm_ver(installed):
                add(
                    "ACTION",
                    "Updates",
                    f"{info['label']} update available: installed `{installed}` -> latest `{info['version']}` ({info['published']}).",
                    f"https://github.com/{info['repo']}/releases/latest",
                )
            else:
                add("OK", "Updates", f"{info['label']} is up to date (`{installed}`).")

        mako_vers = [v for v in (mako.get("renderer_version"), mako.get("plugin_version")) if v]
        mako_installed = min(mako_vers, key=_norm_ver) if mako_vers else None
        cmp_up("mako", mako_installed)
        cmp_up("decky", decky.get("version"))
        cmp_up("helixsr_manager", data.get("games", {}).get("helixsr_manager_version"))
        cmp_up("heroic", data.get("flatpak", {}).get("heroic_version"))

        ge_tokens = []
        for item in proton.get("steam_custom_tools", []) + proton.get("heroic_protons", []):
            tok = _extract_ge_token(item.get("version", "")) or _extract_ge_token(item.get("dir", ""))
            if tok:
                ge_tokens.append(tok)
        if ge_tokens:
            best_ge = max(ge_tokens, key=_norm_ver)
            cmp_up("ge_proton", best_ge)

    return findings


def _na(val: Any) -> str:
    if val is None or val == "":
        return "n/a"
    return str(val)


def _fmt_ms(val: Any) -> str:
    if val is None or val == "":
        return "n/a"
    try:
        return f"{float(val):.2f}"
    except (TypeError, ValueError):
        return str(val)


def _md_esc(val: Any) -> str:
    return _na(val).replace("|", "\\|").replace("`", "'")


def render_markdown(
    host: str,
    data: dict[str, Any],
    hw: HardwareProfile,
    findings: list[dict[str, str]],
) -> str:
    sys_i = data.get("system", {})
    sm = data.get("storage_memory", {})
    tu = data.get("tuning", {})
    mk = data.get("mako", {})
    dk = data.get("decky", {})
    pr = data.get("proton", {})
    fp = data.get("flatpak", {})
    ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    title = "SteamOS Diagnostic Report" if hw.is_steamos else "Linux Gaming Diagnostic Report"
    os_str = _na(sys_i.get("steamos_version") if hw.is_steamos else (sys_i.get("os_name") or sys_i.get("steamos_version")))
    mesa_str = ", ".join(fp.get("mesa_gl_versions") or []) or "n/a"
    sched_str = _na(tu.get("sched_ext_ops") or tu.get("steamos_scheduler"))
    boost_str = _na(tu.get("steamos_cpu_boost") or tu.get("cpu_boost_sysfs"))
    os_meta = (
        f" (build `{_na(sys_i.get('steamos_build'))}`, branch `{_na(sys_i.get('steamos_branch'))}`)"
        if (hw.is_steamos or sys_i.get("steamos_build") or sys_i.get("steamos_branch"))
        else ""
    )

    lines = [
        f"# {title} (`{_md_esc(host)}`)",
        f"_Generated by `steamos-tune v{__version__}` on {ts}_",
        "",
        "## System Overview",
        f"- **Hardware:** `{_md_esc(hw.display_name)}` (`{hw.resolution_str}`, BIOS `{_md_esc(sys_i.get('bios'))}`, DRM `{_md_esc(sys_i.get('drm_card'))}`) | **Session:** `{_md_esc(sys_i.get('session_mode'))}`",
        f"- **OS:** `{_md_esc(os_str)}`{os_meta} | **Kernel:** `{_md_esc(sys_i.get('kernel'))}`",
        f"- **RAM / zram:** `{_na(sm.get('ram_total_gb'))} GB` total (`{_na(sm.get('ram_avail_gb'))} GB` avail) | zram `{_na(sm.get('zram_gb'))} GB`",
        f"- **Scheduler / Boost / NTSYNC:** `{_md_esc(sched_str)}` | CPU Boost `{_md_esc(boost_str)}` | `/dev/ntsync` `{'OK' if tu.get('ntsync_accessible') else 'missing'}`",
        f"- **VM Sysctl:** `swappiness={_na(tu.get('sysctl', {}).get('vm.swappiness'))}`, `compaction_proactiveness={_na(tu.get('sysctl', {}).get('vm.compaction_proactiveness'))}`, `page_lock_unfairness={_na(tu.get('sysctl', {}).get('vm.page_lock_unfairness'))}`",
        f"- **Decky / MAKO / Flatpak Mesa:** Decky `{_md_esc(dk.get('version'))}` | MAKO `{_md_esc(mk.get('plugin_version'))}/{_md_esc(mk.get('renderer_version'))}` | Heroic `{_md_esc(fp.get('heroic_version'))}` | Mesa `{_md_esc(mesa_str)}`",
        f"- **Proton Global:** `{_md_esc(pr.get('steam_global_compat'))}`",
        "",
        "## Storage",
        "| Mount | Used % | Free | Total |",
        "| --- | ---: | ---: | ---: |",
    ]
    disks = sm.get("disks") or []
    if disks:
        for d in disks:
            lines.append(
                f"| `{_md_esc(d.get('mount'))}` | {_na(d.get('used_pct'))}% | {_na(d.get('avail_gb'))} GB | {_na(d.get('total_gb'))} GB |"
            )
    else:
        lines.append("| `n/a` | n/a | n/a | n/a |")

    if data.get("mako_benchmark"):
        b0 = data["mako_benchmark"][0]
        lines += [
            "",
            f"## MAKO FG GPU Micro-Benchmark (`{b0['width']}x{b0['height']}`, 2x)",
            "| Mode | Flow Scale | Avg GPU Span |",
            "| --- | ---: | ---: |",
        ]
        for b in data["mako_benchmark"]:
            lines.append(f"| `{_md_esc(b.get('mode'))}` | `{_md_esc(b.get('flow_scale'))}` | **{_fmt_ms(b.get('avg_gpu_ms'))} ms** |")

    lines += ["", "## Findings & Recommendations"]
    order = {"ACTION": 0, "WARN": 1, "INFO": 2, "OK": 3}
    for f in sorted(findings, key=lambda x: order.get(x["severity"], 9)):
        badge = f"[{f['severity']}]"
        fix = f" - _Fix: {f['fix']}_" if f.get("fix") else ""
        lines.append(f"- **{badge} {f['area']}:** {f['message']}{fix}")

    if mk.get("profiles"):
        lines += [
            "",
            "## MAKO Profiles",
            "| Profile | Mode | Flow | Adaptive/Target | Anti-Lag | Motion Boost |",
            "| --- | --- | ---: | --- | --- | --- |",
        ]
        for p in mk["profiles"]:
            lines.append(
                f"| `{_md_esc(p.get('name'))}` | `{_md_esc(p.get('mode'))}` | `{_md_esc(p.get('flow_scale'))}` | `{_md_esc(p.get('adaptive'))}` / `{_md_esc(p.get('target_fps'))}` | `{_md_esc(p.get('anti_lag'))}` | `{_md_esc(p.get('motion_boost'))}` |"
            )

    return "\n".join(lines)


def render_terminal(
    host: str,
    data: dict[str, Any],
    hw: HardwareProfile,
    findings: list[dict[str, str]],
    no_color: bool = False,
) -> str:
    env_no_color = bool(os.environ.get("NO_COLOR"))
    use_color = (
        (not no_color)
        and (not env_no_color)
        and sys.stdout.isatty()
        and (os.name != "nt" or bool(os.environ.get("WT_SESSION") or os.environ.get("TERM")))
    )

    def c(code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if use_color else text

    colors = {"OK": "32", "INFO": "36", "WARN": "33", "ACTION": "31"}
    sys_i = data.get("system", {})
    sm = data.get("storage_memory", {})
    tu = data.get("tuning", {})
    mk = data.get("mako", {})
    dk = data.get("decky", {})
    pr = data.get("proton", {})
    fp = data.get("flatpak", {})

    os_label = "SteamOS  " if hw.is_steamos else "OS       "
    os_val = _na(sys_i.get("steamos_version") if hw.is_steamos else (sys_i.get("os_name") or sys_i.get("steamos_version")))
    os_meta = (
        f" ({_na(sys_i.get('steamos_build'))}, {_na(sys_i.get('steamos_branch'))})"
        if (hw.is_steamos or sys_i.get("steamos_build") or sys_i.get("steamos_branch"))
        else ""
    )
    mesa_str = ", ".join(fp.get("mesa_gl_versions") or []) or "n/a"
    sched_str = _na(tu.get("sched_ext_ops") or tu.get("steamos_scheduler"))
    boost_str = _na(tu.get("steamos_cpu_boost") or tu.get("cpu_boost_sysfs"))
    disks_str = " | ".join(
        f"{_na(d.get('mount'))} {_na(d.get('avail_gb'))} GB free ({_na(d.get('used_pct'))}%)"
        for d in (sm.get("disks") or [])
    ) or "n/a"

    out = [
        c("1;36", f"=== steamos-tune v{__version__} :: {_na(host)} ==="),
        f"Hardware : {hw.display_name} ({hw.resolution_str}, BIOS {_na(sys_i.get('bios'))}, {_na(sys_i.get('drm_card'))}) | Session: {_na(sys_i.get('session_mode'))}",
        f"{os_label}: {os_val}{os_meta} | Kernel {_na(sys_i.get('kernel'))}",
        f"Memory   : {_na(sm.get('ram_total_gb'))} GB RAM ({_na(sm.get('ram_avail_gb'))} GB avail) | zram {_na(sm.get('zram_gb'))} GB",
        f"Disks    : {disks_str}",
        f"Tuning   : sched={sched_str} | boost={boost_str} | ntsync={'OK' if tu.get('ntsync_accessible') else 'NO'}",
        f"Sysctl   : swappiness={_na(tu.get('sysctl', {}).get('vm.swappiness'))} compaction={_na(tu.get('sysctl', {}).get('vm.compaction_proactiveness'))} unfairness={_na(tu.get('sysctl', {}).get('vm.page_lock_unfairness'))}",
        f"Stack    : Decky {_na(dk.get('version'))} | MAKO {_na(mk.get('plugin_version'))}/{_na(mk.get('renderer_version'))} (shaders={_na(mk.get('shaders_state'))}) | Heroic {_na(fp.get('heroic_version'))} | Mesa {mesa_str}",
        f"Proton   : Steam global={_na(pr.get('steam_global_compat'))} | Custom={len(pr.get('steam_custom_tools') or [])} Steam, {len(pr.get('heroic_protons') or [])} Heroic",
    ]

    if data.get("mako_benchmark"):
        b0 = data["mako_benchmark"][0]
        out.append("")
        out.append(c("1", f"MAKO FG GPU Benchmark ({b0['width']}x{b0['height']}, 2x):"))
        for b in data["mako_benchmark"]:
            out.append(f"  - {_na(b.get('mode')):<10} @ flow {_na(b.get('flow_scale'))}: {_fmt_ms(b.get('avg_gpu_ms'))} ms/frame")

    out.append("")
    out.append(c("1", "Audit Findings:"))
    order = {"ACTION": 0, "WARN": 1, "INFO": 2, "OK": 3}
    for f in sorted(findings, key=lambda x: order.get(x["severity"], 9)):
        tag = c(colors.get(f["severity"], "0"), f"[{f['severity']:<6}]")
        out.append(f"  {tag} {f['area']}: {f['message']}")
        if f.get("fix"):
            out.append(f"           -> {f['fix']}")

    n_act = sum(1 for f in findings if f["severity"] == "ACTION")
    n_warn = sum(1 for f in findings if f["severity"] == "WARN")
    n_ok = sum(1 for f in findings if f["severity"] == "OK")
    out.append("")
    summary_color = "31" if n_act else ("33" if n_warn else "32")
    out.append(c(f"1;{summary_color}", f"Summary: {n_ok} OK | {n_warn} WARN | {n_act} ACTION"))
    return "\n".join(out)


def _add_ssh_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "host",
        nargs="?",
        default=os.environ.get("DECK_HOST", "deck@steamdeck.local"),
        help="SSH target (e.g. deck@steamdeck.local or deck@192.168.0.228). Default: $DECK_HOST or deck@steamdeck.local",
    )
    p.add_argument("-i", "--key", default=os.environ.get("DECK_KEY"), help="Path to SSH private key (or $DECK_KEY)")
    p.add_argument("--known-hosts", default=os.environ.get("DECK_KNOWN_HOSTS"), help="Custom SSH known_hosts file")
    p.add_argument("-p", "--port", type=int, default=None, help="SSH port (default: 22)")
    p.add_argument("--timeout", type=int, default=10, help="SSH connect timeout in seconds (default: 10)")
    p.add_argument("--batch", action="store_true", help="Force SSH BatchMode=yes (fail instead of prompting for passwords)")


_SSH_OPT_HINTS: dict[str, str] = {
    "userknownhostsfile": "Use `--known-hosts <path>` instead.",
    "globalknownhostsfile": "Use `--known-hosts <path>` instead.",
    "identityfile": "Use `-i <key>` / `--key <key>` instead.",
    "port": "Use `-p <port>` / `--port <port>` instead.",
    "connecttimeout": "Use `--timeout <seconds>` instead.",
    "batchmode": "Use `--batch` instead.",
}

_SSH_KNOWN_OPTS = set(_SSH_OPT_HINTS) | {
    "stricthostkeychecking",
    "identitiesonly",
    "user",
    "hostname",
    "proxyjump",
    "proxycommand",
    "controlmaster",
    "controlpath",
    "controlpersist",
    "loglevel",
    "passwordauthentication",
    "pubkeyauthentication",
    "preferredauthentications",
    "checkhostip",
    "serveraliveinterval",
    "serveralivecountmax",
    "compression",
    "forwardagent",
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)

    # Shorthand ergonomics: `steamos-tune [host] [audit-flags]` -> `steamos-tune audit ...`
    if not raw:
        raw = ["audit"]
    elif raw[0] not in (*SUBCOMMANDS, "-h", "--help", "-V", "--version"):
        raw = ["audit", *raw]

    top = argparse.ArgumentParser(
        prog="steamos-tune",
        description="Turnkey SSH bootstrapper, optimizer, updater, and auditor for Steam Deck, SteamOS/Bazzite handhelds, and Linux gaming rigs.",
    )
    top.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = top.add_subparsers(dest="command", required=True)

    # 1. `audit`
    p_audit = sub.add_parser(
        "audit",
        help="Fast read-only diagnostic audit (default shorthand: `steamos-tune <host>`)",
    )
    _add_ssh_args(p_audit)
    p_audit.add_argument("--check-updates", action="store_true", help="Compare installed MAKO/Decky/GE-Proton/HelixSR Manager/Heroic against latest GitHub releases")
    p_audit.add_argument("--apply-updates", action="store_true", help="Alias for `steamos-tune update`")
    p_audit.add_argument("--dry-run", action="store_true", help="With --apply-updates, print the update plan without making any changes")
    p_audit.add_argument("--no-root", action="store_true", help="With --apply-updates, stage root steps without prompting for sudo")
    p_audit.add_argument("--bench-mako", action="store_true", help="Run a short MAKO FG GPU micro-benchmark at the device's native resolution")
    fmt = p_audit.add_mutually_exclusive_group()
    fmt.add_argument("--json", dest="as_json", action="store_true", help="Output full telemetry + hardware profile + findings as JSON")
    fmt.add_argument("--markdown", action="store_true", help="Output report as Markdown")
    p_audit.add_argument("-o", "--out", help="Write report to a file in addition to stdout (ANSI colors stripped)")
    p_audit.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors (also honors NO_COLOR)")

    # 2. `setup`
    p_setup = sub.add_parser(
        "setup",
        help="Turnkey idempotent stack bootstrapper (Decky, MAKO 3-layer, HelixSR, GE-Proton, sysctl, scx_lavd)",
    )
    _add_ssh_args(p_setup)
    p_setup.add_argument("--dry-run", action="store_true", help="Preview turnkey setup plan without touching the remote device")
    p_setup.add_argument("--no-root", action="store_true", help="Run user-space setup and stage ~/.local/share/steamos-tune/setup_root.sh without prompting for sudo")
    p_setup.add_argument("--only", help="Comma-separated subset of components: decky,mako,helixsr,proton,sysctl")
    p_setup.add_argument("--remove-conflicts", action="store_true", help="Backup and remove conflicting Decky LSFG-VK / redundant Decky OptiScaler plugins")
    p_setup.add_argument("--set-default-proton", action="store_true", help="Configure installed GE-Proton as Steam's global default in config.vdf (requires Steam stopped)")
    p_setup.add_argument("--json", dest="as_json", action="store_true", help="Emit dry-run setup plan as JSON")

    # 3. `optimize`
    p_opt = sub.add_parser(
        "optimize",
        help="Backup-first hardware-aware MAKO profile & per-game graphics optimizer (with --rollback)",
    )
    _add_ssh_args(p_opt)
    p_opt.add_argument("--dry-run", action="store_true", help="Preview planned file optimizations without writing any changes")
    p_opt.add_argument("--only", help="Comma-separated subset of targets: mako-profiles,games,launch-options")
    p_opt.add_argument("--list-backups", action="store_true", help="List available backup snapshots under ~/.local/share/steamos-tune/backups/")
    p_opt.add_argument("--rollback", metavar="BACKUP_ID", help="Restore files from a backup snapshot ID (or `latest`)")
    p_opt.add_argument("--json", dest="as_json", action="store_true", help="Output optimization or backup report as JSON")

    # 4. `update`
    p_upd = sub.add_parser(
        "update",
        help="Incremental stack updater (GE-Proton, MAKO 3-layer + shaders, HelixSR Manager, OptiScaler.ini drift, sysctl, Flatpaks)",
    )
    _add_ssh_args(p_upd)
    p_upd.add_argument("--dry-run", action="store_true", help="Print the incremental update plan without making any changes")
    p_upd.add_argument("--no-root", action="store_true", help="Run user-space updates and stage ~/.local/share/steamos-tune/update_root.sh without prompting for sudo")
    p_upd.add_argument("--json", dest="as_json", action="store_true", help="Emit dry-run update plan as JSON")

    args = top.parse_args(raw)

    # Eagerly validate `--only` and `-o` / `--out` before opening any SSH connections
    out_val = getattr(args, "out", None)
    if out_val and "=" in out_val:
        opt_key, _opt_rest = out_val.split("=", 1)
        norm_key = opt_key.strip().lower()
        if norm_key in _SSH_KNOWN_OPTS:
            hint = _SSH_OPT_HINTS.get(
                norm_key,
                "Configure custom OpenSSH options in `~/.ssh/config` (or use `--known-hosts`, `-i`, `-p`, `--timeout`, `--batch`).",
            )
            top.error(
                f"`-o` / `--out` sets the report output file path, not an SSH `-o {opt_key.strip()}=...` option. {hint}"
            )

    try:
        if args.command == "setup" and args.only:
            parse_setup_only(args.only)
        elif args.command == "optimize" and args.only:
            parse_optimize_only(args.only)
    except ValueError as exc:
        top.error(str(exc))

    return args


def _collect_with_optional_upstream(args: argparse.Namespace, want_upstream: bool, bench_mako: bool = False) -> tuple[dict[str, Any], dict[str, dict[str, str]] | None]:
    upstream: dict[str, dict[str, str]] | None = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        up_fut = pool.submit(fetch_upstream_versions) if want_upstream else None
        data = run_remote_collector(
            host=args.host,
            key=args.key,
            known_hosts=args.known_hosts,
            port=args.port,
            timeout=args.timeout,
            bench_mako=bench_mako,
            batch_mode=args.batch,
        )
        if up_fut is not None:
            upstream = up_fut.result()
    return data, upstream


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = parse_args(argv)
    cmd = args.command

    # Fast single-SSH path for `optimize --list-backups` and `optimize --rollback`
    if cmd == "optimize" and (args.list_backups or args.rollback):
        try:
            return run_optimize(
                host=args.host,
                key=args.key,
                known_hosts=args.known_hosts,
                port=args.port,
                timeout=args.timeout,
                hw=None,
                only=args.only,
                dry_run=args.dry_run,
                list_backups=args.list_backups,
                rollback_id=args.rollback,
                batch_mode=args.batch,
                as_json=args.as_json,
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    want_upstream = cmd in ("setup", "update") or (cmd == "audit" and bool(args.check_updates or args.apply_updates))
    bench_mako = bool(getattr(args, "bench_mako", False))

    try:
        data, upstream = _collect_with_optional_upstream(args, want_upstream=want_upstream, bench_mako=bench_mako)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    hw = resolve_hardware_profile(data.get("system", {}))

    if cmd == "setup":
        try:
            return run_setup(
                host=args.host,
                key=args.key,
                known_hosts=args.known_hosts,
                port=args.port,
                timeout=args.timeout,
                data=data,
                hw=hw,
                upstream=upstream or {},
                only=args.only,
                remove_conflicts=args.remove_conflicts,
                set_default_proton=args.set_default_proton,
                dry_run=args.dry_run,
                skip_root=args.no_root,
                batch_mode=args.batch,
                as_json=args.as_json,
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    if cmd == "optimize":
        try:
            return run_optimize(
                host=args.host,
                key=args.key,
                known_hosts=args.known_hosts,
                port=args.port,
                timeout=args.timeout,
                hw=hw,
                only=args.only,
                dry_run=args.dry_run,
                list_backups=False,
                rollback_id=None,
                batch_mode=args.batch,
                as_json=args.as_json,
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    if cmd == "update" or (cmd == "audit" and args.apply_updates):
        rc = apply_updates(
            host=args.host,
            key=args.key,
            known_hosts=args.known_hosts,
            port=args.port,
            timeout=args.timeout,
            data=data,
            hw=hw,
            upstream=upstream or {},
            dry_run=args.dry_run,
            skip_root=args.no_root,
            batch_mode=args.batch,
            as_json=bool(getattr(args, "as_json", False)) if cmd == "update" else False,
        )
        if rc != 0 or args.dry_run or cmd == "update":
            return rc
        try:
            data = run_remote_collector(
                host=args.host,
                key=args.key,
                known_hosts=args.known_hosts,
                port=args.port,
                timeout=args.timeout,
                bench_mako=bench_mako,
                batch_mode=args.batch,
            )
            hw = resolve_hardware_profile(data.get("system", {}))
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    findings = evaluate_findings(data, hw=hw, upstream=upstream)

    if args.as_json:
        output = json.dumps(
            {
                "host": args.host,
                "version": __version__,
                "hardware_profile": asdict(hw),
                "telemetry": data,
                "upstream": upstream,
                "findings": findings,
            },
            indent=2,
        )
    elif args.markdown:
        output = render_markdown(args.host, data, hw, findings)
    else:
        output = render_terminal(args.host, data, hw, findings, no_color=args.no_color)

    print(output)
    if args.out:
        clean = ANSI_RE.sub("", output)
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write(clean + "\n")

    return 1 if any(f["severity"] == "ACTION" for f in findings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
