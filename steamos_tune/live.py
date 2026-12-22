"""
steamos-tune live: 100% read-only live telemetry, runtime proof, and bottleneck HUD.

`steamos-tune live [host] [--sample N]` streams a self-contained Python collector over
SSH (`python3 - --sample N`) that:

- reads live Gamescope state from `xprop -root` (focused AppID, panel Hz, Steam QAM
  FPS limit, HDR),
- detects the active Proton / native game by scanning `/proc` in Python (never
  `pgrep -f`, so the collector can never match itself),
- proves what is actually loaded at runtime (`/dev/ntsync` fds, MAKO / lsfg / MangoHud
  / FSR4 / OptiScaler proxy DLLs from `/proc/<pid>/maps`, MAKO runtime-state JSON,
  `OptiScaler.log` reverse tail),
- samples APU clocks, GPU busy %, power, temperature, per-thread game CPU % and
  background CPU hogs over `N` seconds,
- probes Decky Loader RPC and Steam CEF health on 127.0.0.1 (auth tokens are never
  returned),

and classifies the session as IDLE / CAP-LIMITED / CPU-BOUND / GPU-BOUND / BALANCED.
Nothing on the remote host is ever written, signalled, or restarted.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any

from . import __version__
from .updater import _ssh_base_cmd

LIVE_VERDICTS = ("IDLE", "CAP-LIMITED", "CPU-BOUND", "GPU-BOUND", "BALANCED")
SAMPLE_MIN_SEC = 0
SAMPLE_MAX_SEC = 30
DEFAULT_SAMPLE_SEC = 2

# Verdict thresholds
GPU_BOUND_BUSY_PCT = 88.0
GPU_POWER_BOUND_BUSY_PCT = 95.0
GPU_CLOCK_SATURATION = 0.85
CPU_BOUND_THREAD_PCT = 85.0
CPU_BOUND_GPU_MAX_PCT = 85.0
CAP_HEADROOM_PCT = 80.0

# ---------------------------------------------------------------------------
# Pure helpers shared verbatim by the remote collector and the local unit tests.
# This source is exec'd into this module AND prepended to REMOTE_LIVE_PY, so the
# code that runs on the Deck is byte-identical to the code the tests exercise.
# Keep it Python 3.9-compatible and free of annotations.
# ---------------------------------------------------------------------------
_LIVE_HELPERS_SRC = r'''
import os
import re

GAME_HELPER_EXES = frozenset({
    "wineserver", "wineserver.exe", "explorer.exe", "services.exe", "plugplay.exe",
    "svchost.exe", "rpcss.exe", "tabtip.exe", "conhost.exe", "winedevice.exe",
    "start.exe", "steam.exe", "steamwebhelper", "steamwebhelper.exe", "crashhandler",
    "crashhandler.exe", "crashhandler64.exe", "redlauncher.exe", "xalia.exe",
    "wineboot.exe", "winemenubuilder.exe", "rundll32.exe", "cmd.exe", "reg.exe",
    "regedit.exe", "mscorsvw.exe", "ngen.exe", "iexplore.exe", "msiexec.exe",
    "dllhost.exe", "winedbg.exe", "unitycrashhandler32.exe", "unitycrashhandler64.exe",
    "steamerrorreporter.exe", "steamerrorreporter64.exe", "crashreportclient.exe",
    "socialclubhelper.exe", "rockstarservice.exe", "launcher.exe", "launcherpatcher.exe",
    "epicwebhelper.exe", "eosoverlayrenderer-win64-shipping.exe",
    "qtwebengineprocess.exe", "cefsharp.browsersubprocess.exe", "easyanticheat.exe",
    "easyanticheat_eos.exe", "start_protected_game.exe",
})

NATIVE_WRAPPER_COMMS = frozenset({
    "reaper", "steam-launch-wrapper", "steam", "steamwebhelper", "bwrap", "srt-bwrap",
    "python", "python3", "sh", "bash", "dash", "zsh", "env", "proton", "wine", "wine64",
    "wine-preloader", "wine64-preloader", "wineserver", "gamescope", "gamescope-wl",
    "gamescopereaper", "mangoapp", "mangohud", "gamemoderun", "gamemoded", "mako-run",
    "mako-fg-host", "mako-cli", "lsfg", "timeout", "sleep", "cat", "tee", "xdg-dbus-proxy",
    "gameoverlayui", "zenity", "umu-run", "umu-launcher", "heroic", "legendary", "gogdl",
    "nile", "comet", "flatpak", "flatpak-spawn", "flatpak-session-helper", "bwrap-wrapper",
    "capsule-capture-libs", "timidity",
})

NATIVE_WRAPPER_PREFIXES = (
    "pressure-vessel", "steam-runtime", "srt-", "pv-", "python3.", "wine", "fossilize",
)

KNOWN_HOGS = ("mangoapp", "kcompactd0", "kswapd0", "steamwebhelper", "PluginLoader")

PROXY_DLLS = frozenset({
    "dxgi.dll", "winmm.dll", "wininet.dll", "version.dll", "winhttp.dll", "dbghelp.dll", "d3d12.dll",
})

LOG_MARKERS = (
    ("hlx_fsr4", "HLX-FSR-4"),
    ("int8_lite", "INT8 Lite"),
    ("ffx_evaluate", "FFXFeatureDx12::EvaluateInternal"),
    ("model_e", "model-e"),
)

_XPROP_KEYS = {
    "GAMESCOPE_FOCUSED_APP": "focused_app",
    "GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK": "refresh_hz",
    "GAMESCOPE_FPS_LIMIT": "fps_limit",
    "GAMESCOPE_DISPLAY_SUPPORTS_HDR": "hdr_supported",
    "GAMESCOPE_DISPLAY_HDR_ENABLED": "hdr_enabled",
}


def parse_xprop_root(text):
    """Parse `xprop -root` output into live Gamescope state (None when an atom is absent)."""
    out = {v: None for v in _XPROP_KEYS.values()}
    atoms = {}
    for line in (text or "").splitlines():
        m = re.match(r"^\s*(GAMESCOPE_[A-Z0-9_]+)\([^)]*\)\s*=\s*(.*?)\s*$", line)
        if not m:
            continue
        name, raw = m.group(1), m.group(2)
        if len(atoms) < 64:
            atoms[name] = raw[:120]
        key = _XPROP_KEYS.get(name)
        if not key:
            continue
        num = re.match(r"^-?\d+", raw.split(",")[0].strip())
        if num:
            val = int(num.group(0))
            out[key] = bool(val) if key.startswith("hdr_") else val
    out["atoms"] = atoms
    return out


def parse_env_assignments(text):
    """Parse `KEY=value` / `export KEY="value"` lines (e.g. /run/user/<uid>/gamescope-environment)."""
    env = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        k, sep, v = s.partition("=")
        if not sep or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        env[k] = v
    return env


def parse_environ_bytes(raw):
    """Parse NUL-separated `/proc/<pid>/environ` bytes."""
    env = {}
    for chunk in (raw or b"").split(b"\0"):
        if b"=" in chunk:
            k, _, v = chunk.partition(b"=")
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return env


def exe_basename(path):
    return re.split(r"[\\/]", str(path or ""))[-1]


def classify_game_process(argv, env):
    """
    Return "proton" for a Wine/Proton game process (argv[0] is a non-helper `.exe`),
    "native" for a native Linux game (non-wrapper binary carrying a non-zero
    SteamAppId / SteamGameId), else None.
    """
    if not argv or not argv[0]:
        return None
    base = exe_basename(argv[0]).lower()
    if base.endswith(".exe"):
        return None if base in GAME_HELPER_EXES else "proton"
    if base in GAME_HELPER_EXES or base in NATIVE_WRAPPER_COMMS or base.startswith(NATIVE_WRAPPER_PREFIXES):
        return None
    env = env or {}
    for key in ("SteamAppId", "SteamGameId"):
        val = str(env.get(key) or "").strip()
        if val and val != "0":
            return "native"
    return None


def windows_to_unix_path(win_path, wineprefix=None):
    """Translate a Wine argv[0] (`Z:\\home\\...` or `C:\\...`) into a host path."""
    if not win_path:
        return None
    p = str(win_path)
    if p.startswith("/"):
        return p
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if not m:
        return None
    drive, rest = m.group(1).lower(), m.group(2).replace("\\", "/")
    if drive == "z":
        return "/" + rest
    if drive == "c" and wineprefix:
        return str(wineprefix).rstrip("/") + "/drive_c/" + rest
    return None


def parse_proc_stat_cpu(text):
    """Return (total_ticks, idle_ticks) from the aggregate `cpu` line of /proc/stat."""
    for line in (text or "").splitlines():
        if line.startswith("cpu "):
            vals = [int(x) for x in line.split()[1:] if x.isdigit()]
            if len(vals) < 4:
                return None
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return sum(vals[:8]), idle
    return None


def parse_pid_stat(text):
    """Return (comm, utime+stime ticks, rss_pages) from /proc/<pid>[/task/<tid>]/stat."""
    if not text:
        return None
    lp, rp = text.find("("), text.rfind(")")
    if lp < 0 or rp < lp:
        return None
    comm = text[lp + 1:rp]
    fields = text[rp + 2:].split()
    try:
        ticks = int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None
    try:
        rss = int(fields[21])
    except (IndexError, ValueError):
        rss = 0
    return comm, ticks, rss


def cpu_pct(delta_ticks, delta_sec, clk_tck=100):
    """CPU % of one core consumed over a sample window."""
    if not delta_sec or delta_sec <= 0 or not clk_tck:
        return None
    return round(max(0.0, 100.0 * float(delta_ticks) / float(clk_tck) / float(delta_sec)), 1)


def parse_pp_dpm_sclk(text):
    """Return (current_mhz, max_mhz) from amdgpu `pp_dpm_sclk` (`*` marks the active level)."""
    levels = []
    cur = None
    for line in (text or "").splitlines():
        m = re.match(r"^\s*\d+:\s*(\d+)\s*mhz\s*(\*)?", line, re.I)
        if m:
            mhz = int(m.group(1))
            levels.append(mhz)
            if m.group(2):
                cur = mhz
    return cur, (max(levels) if levels else None)


def scan_maps_for_layers(maps_text, game_dir=None):
    """Prove which frame-gen / overlay / upscaler libraries are mapped into the game process."""
    paths = set()
    for line in (maps_text or "").splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[5].startswith("/"):
            paths.add(parts[5].replace(" (deleted)", "").strip())
    low = [p.lower() for p in paths]
    gd = (game_dir or "").rstrip("/").lower()
    proxies = sorted({
        os.path.basename(p)
        for p in low
        if gd and os.path.dirname(p) == gd and os.path.basename(p) in PROXY_DLLS
    })
    return {
        "mako": any("libmako" in os.path.basename(p) for p in low),
        "lsfg": any("liblsfg" in os.path.basename(p) for p in low),
        "mangohud": any("mangohud" in os.path.basename(p) for p in low),
        "fsr4_dll": any(p.endswith("/amd_fidelityfx_upscaler_dx12.dll") for p in low),
        "optiscaler": any("optiscaler" in os.path.basename(p) for p in low),
        "proxy_dlls": proxies,
    }


def read_tail(path, max_bytes=262144):
    """Read up to `max_bytes` from the end of a file, dropping a partial first line."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(0, size - int(max_bytes))
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return None
    text = raw.decode("utf-8", "replace")
    if start > 0:
        nl = text.find("\n")
        text = text[nl + 1:] if nl >= 0 else ""
    return text


def scan_upscaler_log(text):
    """Detect HLX FSR 4 / INT8 Lite / FFX evaluate markers and the last render resolution in a log tail."""
    t = text or ""
    low = t.lower()
    res = {key: (marker.lower() in low) for key, marker in LOG_MARKERS}
    render_res = None
    for line in reversed(t.splitlines()):
        if "render resolution" in line.lower():
            m = re.search(r"(\d{3,5})\s*[xX]\s*(\d{3,5})", line)
            render_res = (m.group(1) + "x" + m.group(2)) if m else line.strip()[-80:]
            break
    res["render_resolution"] = render_res
    return res


def aggregate_cpu_hogs(rows, min_pct=3.0, limit=6):
    """Aggregate (comm, cpu_pct) rows by process name and keep those >= min_pct."""
    agg = {}
    for comm, pct in rows or []:
        if pct is None:
            continue
        cur = agg.setdefault(comm, [0.0, 0])
        cur[0] += float(pct)
        cur[1] += 1
    hogs = [
        {"comm": comm, "cpu_pct": round(v[0], 1), "procs": v[1], "known": comm in KNOWN_HOGS}
        for comm, v in agg.items()
        if v[0] >= min_pct
    ]
    hogs.sort(key=lambda h: (-h["cpu_pct"], h["comm"]))
    return hogs[:limit]


def normalized_wineprefix(env, home_dir):
    """Normalize `WINEPREFIX` (defaulting an unset prefix to `<home>/.wine`) for exact server matching."""
    raw = (env or {}).get("WINEPREFIX")
    if raw and str(raw).strip():
        return os.path.normpath(str(raw).strip())
    return os.path.normpath(os.path.join(str(home_dir), ".wine"))


def _candidate_matches_focused_app(env, focused_app):
    """Return True if process env matches Gamescope `focused_app` (raw AppID or 64-bit shortcut GameID)."""
    if focused_app in (None, 0, 769):
        return False
    try:
        focus_int = int(focused_app)
    except (TypeError, ValueError):
        return False
    if focus_int <= 0 or focus_int == 769:
        return False
    focus_s = str(focus_int)
    env = env or {}
    for key in ("SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID", "SteamOverlayGameId", "UMU_STEAM_GAME_ID"):
        raw = str(env.get(key) or "").strip()
        if not raw or raw == "0":
            continue
        if raw == focus_s:
            return True
        if raw.isdigit():
            val = int(raw)
            if (val >> 32) == focus_int or (val & 0xFFFFFFFF) == focus_int:
                return True
    return False


# Page thresholds (assuming 4 KiB pages) for distinguishing a tiny native launcher helper
# daemon from an actual game process when Gamescope focus matches a non-Steam shortcut.
_TINY_NATIVE_RSS_PAGES = 16384      # ~64 MiB
_PROTON_OVERRIDE_MIN_PAGES = 16384  # ~64 MiB
_NON_STEAM_SHORTCUT_BIT = 0x80000000


def _is_non_steam_shortcut_appid(focused_app):
    """Return True when `focused_app` is a 32-bit non-Steam shortcut AppID (bit 31 set)."""
    try:
        val = int(focused_app)
    except (TypeError, ValueError):
        return False
    return val >= _NON_STEAM_SHORTCUT_BIT


def _has_steam_appid(env):
    env = env or {}
    for key in ("SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID", "SteamOverlayGameId", "UMU_STEAM_GAME_ID"):
        raw = str(env.get(key) or "").strip()
        if raw and raw != "0":
            return True
    return False


def select_game_candidate(candidates, focused_app=None):
    """
    Choose the active game from `(rss, pid, kind, env)` candidates.

    Prefers candidates matching Gamescope's `focused_app` (when set and not Steam UI `769`),
    falling back to largest RSS (tie-broken by PID). When `focused_app` is a non-Steam
    shortcut (bit 31 set) and only matched tiny native launcher helper(s) while the actual
    Proton `.exe` runs inside a Flatpak sandbox that strips Steam IDs, unattributed Proton
    `.exe` candidates with substantially larger RSS are included too. Real Steam store
    AppIDs (`< 0x80000000`) always honor their focused candidate directly.
    """
    if not candidates:
        return None
    focused = [c for c in candidates if _candidate_matches_focused_app(c[3], focused_app)]
    if focused:
        focused_max_rss = max(c[0] for c in focused)
        if (
            _is_non_steam_shortcut_appid(focused_app)
            and all(c[2] == "native" and c[0] < _TINY_NATIVE_RSS_PAGES for c in focused)
        ):
            unattributed_proton = [
                c for c in candidates
                if c[2] == "proton"
                and not _has_steam_appid(c[3])
                and c[0] >= max(_PROTON_OVERRIDE_MIN_PAGES, focused_max_rss * 4)
            ]
            pool = focused + unattributed_proton
        else:
            pool = focused
    else:
        pool = list(candidates)
    pool.sort(key=lambda c: (-c[0], c[1]))
    return pool[0]


def parse_nspids(status_text):
    """Return list of PIDs (host + nested namespace PIDs) from `/proc/<pid>/status` `NSpid:` line."""
    for line in (status_text or "").splitlines():
        if line.startswith("NSpid:"):
            return [int(x) for x in line.split(":", 1)[1].split() if x.isdigit()]
    return []


def parse_pid_start_ticks(stat_text):
    """Return field 22 (`starttime` in clock ticks since boot) from `/proc/<pid>/stat`."""
    if not stat_text:
        return None
    rp = stat_text.rfind(")")
    if rp < 0:
        return None
    fields = stat_text[rp + 2:].split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def clean_steamosctl_value(line):
    """Strip leading label from `steamosctl get-*` output (e.g. `CPU Scheduler: lavd` -> `lavd`)."""
    if not line:
        return None
    s = str(line).strip()
    if ":" in s:
        _, rhs = s.split(":", 1)
        rhs = rhs.strip()
        if rhs:
            return rhs
    return s or None


def _declared_pid(obj):
    if not isinstance(obj, dict) or obj.get("pid") in (None, ""):
        return None
    return str(obj.get("pid")).strip()


def _declared_start_ticks(obj):
    if not isinstance(obj, dict) or obj.get("process_start_ticks") in (None, ""):
        return None
    try:
        return int(obj.get("process_start_ticks"))
    except (TypeError, ValueError):
        return None


def select_mako_runtime_state(entries, game_pid, game_pids=None, game_start_ticks=None):
    """
    Pick the MAKO runtime-state JSON belonging to `game_pid` (or its PID-namespace aliases in
    Flatpak/containers) from (path, mtime, json_obj) entries.

    Order: explicit JSON `pid` + `process_start_ticks` match -> explicit JSON `pid` in pid_set
    (not contradicting `game_start_ticks`) -> filename containing a complete digit-bounded PID
    token (rejected when the JSON declares a different pid) -> newest file with no conflicting pid.
    Returns (path, matched_by) or (None, None).
    """
    pid_set = {str(game_pid)}
    for p in (game_pids or ()):
        if p is not None:
            pid_set.add(str(p))
    ordered = sorted(entries or [], key=lambda e: -(e[1] or 0.0))

    if game_start_ticks is not None:
        for path, _mtime, obj in ordered:
            if _declared_pid(obj) in pid_set and _declared_start_ticks(obj) == game_start_ticks:
                return path, "pid"

    for path, _mtime, obj in ordered:
        if _declared_pid(obj) in pid_set:
            st = _declared_start_ticks(obj)
            if game_start_ticks is None or st is None or st == game_start_ticks:
                return path, "pid"

    token_res = [re.compile(r"(?<!\d)" + re.escape(p) + r"(?!\d)") for p in sorted(pid_set)]
    for path, _mtime, obj in ordered:
        stem = os.path.splitext(os.path.basename(path))[0]
        if any(rx.search(stem) for rx in token_res) and _declared_pid(obj) is None:
            return path, "filename"

    for path, _mtime, obj in ordered:
        if _declared_pid(obj) is None:
            return path, "newest"
    return None, None
'''

exec(compile(_LIVE_HELPERS_SRC, "<steamos_tune.live helpers>", "exec", dont_inherit=True), globals())

_LIVE_COLLECTOR_SRC = r'''
import concurrent.futures
import glob
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

T_START = time.monotonic()
HOME = Path.home()
HOME_S = str(HOME)
UID = os.getuid()
MY_PID = os.getpid()
try:
    CLK_TCK = os.sysconf("SC_CLK_TCK")
except (ValueError, OSError, AttributeError):
    CLK_TCK = 100
ERRORS = []


def arg_sample():
    sample = 2
    for i, a in enumerate(sys.argv):
        if a == "--sample" and i + 1 < len(sys.argv):
            try:
                sample = int(sys.argv[i + 1])
            except ValueError:
                pass
    return max(0, min(30, sample))


SAMPLE = arg_sample()


def read_bytes(path, max_bytes=1048576):
    try:
        with open(path, "rb") as fh:
            return fh.read(max_bytes)
    except OSError:
        return None


def read_text(path, max_bytes=262144):
    raw = read_bytes(path, max_bytes)
    return raw.decode("utf-8", "replace") if raw is not None else None


def read_int(path):
    t = read_text(path, 64)
    try:
        return int(t.strip()) if t else None
    except ValueError:
        return None


def safe_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def tilde(p):
    s = str(p or "")
    return "~/" + s[len(HOME_S) + 1:] if s.startswith(HOME_S + "/") else s


def run(cmd, env=None, timeout=2.0):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as exc:
        return -1, "", str(exc)[:160]


def proc_env(pid):
    return parse_environ_bytes(read_bytes("/proc/%d/environ" % pid, 262144) or b"")


def scan_processes():
    procs = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        st = parse_pid_stat(read_text("/proc/%d/stat" % pid, 4096))
        if not st:
            continue
        raw = read_bytes("/proc/%d/cmdline" % pid, 8192) or b""
        argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        procs[pid] = {"comm": st[0], "ticks": st[1], "rss": st[2], "argv": argv}
    return procs


def proc_ticks(pid):
    st = parse_pid_stat(read_text("/proc/%d/stat" % pid, 4096))
    return st[1] if st else None


def task_ticks(pid):
    out = {}
    for tdir in glob.glob("/proc/%d/task/[0-9]*" % pid):
        st = parse_pid_stat(read_text(tdir + "/stat", 4096))
        if st:
            out[os.path.basename(tdir)] = (st[0], st[1])
    return out


def fd_targets(pid):
    try:
        names = os.listdir("/proc/%d/fd" % pid)
    except OSError:
        return None
    links = []
    for n in names:
        try:
            links.append(os.readlink("/proc/%d/fd/%s" % (pid, n)))
        except OSError:
            pass
    return links


def has_ntsync(links):
    return any(l == "/dev/ntsync" or "ntsync" in l for l in links)


def find_amdgpu():
    fallback = None
    for card in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        if "-" in os.path.basename(card):
            continue
        dev = card + "/device"
        if not os.path.exists(dev + "/gpu_busy_percent"):
            continue
        hw = None
        for h in sorted(glob.glob(dev + "/hwmon/hwmon*")):
            if (read_text(h + "/name", 64) or "").strip() == "amdgpu":
                hw = h
                break
        cand = {"card": os.path.basename(card), "dev": dev, "hwmon": hw}
        if (read_text(dev + "/vendor", 64) or "").strip().lower() == "0x1002" and hw:
            return cand
        fallback = fallback or cand
    return fallback


def gpu_clk_now(gpu):
    if not gpu:
        return None
    if gpu.get("hwmon"):
        hz = read_int(gpu["hwmon"] + "/freq1_input")
        if hz:
            return round(hz / 1000000.0)
    cur, _ = parse_pp_dpm_sclk(read_text(gpu["dev"] + "/pp_dpm_sclk", 4096))
    return cur


def gpu_power_now(gpu):
    if not gpu or not gpu.get("hwmon"):
        return None
    uw = read_int(gpu["hwmon"] + "/power1_average")
    if uw is None:
        uw = read_int(gpu["hwmon"] + "/power1_input")
    return round(uw / 1000000.0, 2) if uw is not None else None


def cpu_avg_mhz():
    vals = [read_int(p) for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
    vals = [v for v in vals if v]
    if vals:
        return round(sum(vals) / len(vals) / 1000.0)
    mhz = []
    for line in (read_text("/proc/cpuinfo", 524288) or "").splitlines():
        if line.lower().startswith("cpu mhz"):
            try:
                mhz.append(float(line.split(":", 1)[1]))
            except (IndexError, ValueError):
                pass
    return round(sum(mhz) / len(mhz)) if mhz else None


def read_battery():
    bats = sorted(glob.glob("/sys/class/power_supply/BAT*"))
    if not bats:
        return None
    b = bats[0]
    p_uw = read_int(b + "/power_now")
    if p_uw is None:
        c_ua, v_uv = read_int(b + "/current_now"), read_int(b + "/voltage_now")
        if c_ua is not None and v_uv is not None:
            p_uw = abs(c_ua) * v_uv / 1000000.0
    return {
        "capacity_pct": read_int(b + "/capacity"),
        "status": (read_text(b + "/status", 64) or "").strip() or None,
        "power_w": round(abs(p_uw) / 1000000.0, 2) if p_uw is not None else None,
    }


def http_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_decky():
    # Only proves the RPC answers: the auth token body is read, discarded, and never returned.
    try:
        with http_opener().open("http://127.0.0.1:1337/auth/token", timeout=1.5) as resp:
            body = resp.read(4096)
            ok = resp.status == 200 and bool(body.strip())
            body = None
        return {"rpc_ok": ok}
    except Exception as exc:
        return {"rpc_ok": False, "error": str(getattr(exc, "reason", exc))[:120]}


def probe_cef():
    try:
        with http_opener().open("http://127.0.0.1:8080/json/list", timeout=1.5) as resp:
            pages = json.loads(resp.read(4194304).decode("utf-8", "replace"))
        if not isinstance(pages, list):
            pages = []
        return {
            "ok": True,
            "pages": len(pages),
            "shared_js_context": any(isinstance(p, dict) and p.get("title") == "SharedJSContext" for p in pages),
        }
    except Exception as exc:
        return {"ok": False, "pages": 0, "shared_js_context": False, "error": str(getattr(exc, "reason", exc))[:120]}


def probe_xprop(env):
    if not env.get("DISPLAY") or not shutil.which("xprop"):
        return {"available": False, "error": "xprop or DISPLAY unavailable"}
    rc, out, err = run(["xprop", "-root"], env=env, timeout=2.0)
    if rc != 0:
        return {"available": False, "error": (err or "xprop exit %d" % rc)[:160]}
    res = parse_xprop_root(out)
    res["available"] = True
    return res


def probe_steamosctl(env):
    if not shutil.which("steamosctl"):
        return None
    res = {}
    for key, sub in (("cpu_scheduler", "get-cpu-scheduler"), ("cpu_boost", "get-cpu-boost-state"), ("tdp_limit", "get-tdp-limit")):
        rc, out, _ = run(["steamosctl", sub], env=env, timeout=2.0)
        res[key] = clean_steamosctl_value(out.splitlines()[0]) if rc == 0 and out else None
    return res


# 1. Process table, session mode, and display environment discovery
procs = scan_processes()
t_snap0 = time.monotonic()
cpu0 = parse_proc_stat_cpu(read_text("/proc/stat", 65536))
comms = {p["comm"] for p in procs.values()}

steam_pid = None
for pid, p in procs.items():
    if p["comm"] == "steam" and p["argv"] and exe_basename(p["argv"][0]) == "steam":
        steam_pid = pid
        break
steam_argv = " ".join(procs[steam_pid]["argv"]) if steam_pid else ""
gamescope_up = bool({"gamescope-wl", "gamescope"} & comms)
if gamescope_up and ("-gamepadui" in steam_argv or "-steamdeck" in steam_argv or not steam_pid):
    session_mode = "game_mode"
elif {"plasmashell", "kwin_wayland", "kwin_x11", "gnome-shell", "Hyprland", "sway"} & comms:
    session_mode = "desktop_mode"
elif gamescope_up:
    session_mode = "game_mode"
else:
    session_mode = "unknown"

disp_env = dict(os.environ)
display_source = None
gs_env = parse_env_assignments(read_text("/run/user/%d/gamescope-environment" % UID, 65536) or "")
steam_env = proc_env(steam_pid) if steam_pid else {}
for key in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "GAMESCOPE_WAYLAND_DISPLAY"):
    val = steam_env.get(key) or gs_env.get(key)
    if val:
        disp_env[key] = val
if steam_env.get("DISPLAY"):
    display_source = "steam environ"
elif gs_env.get("DISPLAY"):
    display_source = "gamescope-environment"
disp_env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % UID)
disp_env.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/%d/bus" % UID)

# 2. Kick off slow probes in parallel while scanning active game candidates
pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
fut_xprop = pool.submit(probe_xprop, disp_env)
fut_ctl = pool.submit(probe_steamosctl, disp_env)
fut_decky = pool.submit(probe_decky)
fut_cef = pool.submit(probe_cef)

# Active game detection (pure /proc scan; the collector itself is `python3`, a wrapper)
candidates = []
for pid, p in procs.items():
    if pid == MY_PID or not p["argv"]:
        continue
    base = exe_basename(p["argv"][0]).lower()
    if base.endswith(".exe"):
        kind = classify_game_process(p["argv"], None)
        env = proc_env(pid) if kind else {}
    elif base in NATIVE_WRAPPER_COMMS or base in GAME_HELPER_EXES or base.startswith(NATIVE_WRAPPER_PREFIXES):
        continue
    else:
        env = proc_env(pid)
        kind = classify_game_process(p["argv"], env)
    if kind:
        candidates.append((p["rss"], pid, kind, env))

gamescope_pre = None
if len(candidates) > 1:
    try:
        gamescope_pre = fut_xprop.result(timeout=2.5)
    except Exception as exc:
        ERRORS.append(str(exc)[:160])
        gamescope_pre = {"available": False}
selected_candidate = select_game_candidate(
    candidates,
    focused_app=(gamescope_pre or {}).get("focused_app"),
)
game_pid = selected_candidate[1] if selected_candidate else None

# 3. Sample APU telemetry + per-thread CPU over the requested window

gpu = find_amdgpu()
t_tasks0 = time.monotonic()
tasks0 = task_ticks(game_pid) if game_pid else {}
busy_s, clk_s, pwr_s = [], [], []
end = t_tasks0 + SAMPLE
while True:
    if gpu:
        b = read_int(gpu["dev"] + "/gpu_busy_percent")
        if b is not None:
            busy_s.append(b)
        c = gpu_clk_now(gpu)
        if c:
            clk_s.append(c)
        w = gpu_power_now(gpu)
        if w is not None:
            pwr_s.append(w)
    now = time.monotonic()
    if SAMPLE <= 0 or now >= end:
        break
    time.sleep(min(0.1, end - now))
t_snap1 = time.monotonic()
dt = t_snap1 - t_snap0 if SAMPLE > 0 else 0.0
dt_tasks = t_snap1 - t_tasks0 if SAMPLE > 0 else 0.0
cpu1 = parse_proc_stat_cpu(read_text("/proc/stat", 65536))
tasks1 = task_ticks(game_pid) if game_pid else {}

# 4. APU telemetry
apu = {
    "gpu_card": gpu["card"] if gpu else None,
    "gpu_busy_pct": round(sum(busy_s) / len(busy_s), 1) if busy_s else None,
    "gpu_busy_peak_pct": max(busy_s) if busy_s else None,
    "gpu_clk_mhz": round(sum(clk_s) / len(clk_s)) if clk_s else None,
    "gpu_clk_max_mhz": parse_pp_dpm_sclk(read_text(gpu["dev"] + "/pp_dpm_sclk", 4096))[1] if gpu else None,
    "apu_power_w": round(sum(pwr_s) / len(pwr_s), 2) if pwr_s else None,
    "apu_temp_c": None,
    "cpu_avg_mhz": cpu_avg_mhz(),
    "cpu_util_pct": None,
    "samples": len(busy_s),
}
if gpu and gpu.get("hwmon"):
    mc = read_int(gpu["hwmon"] + "/temp1_input")
    apu["apu_temp_c"] = round(mc / 1000.0, 1) if mc is not None else None
if cpu0 and cpu1 and cpu1[0] > cpu0[0]:
    d_total, d_idle = cpu1[0] - cpu0[0], cpu1[1] - cpu0[1]
    apu["cpu_util_pct"] = round(max(0.0, 100.0 * (1.0 - float(d_idle) / float(d_total))), 1)

# 5. Background CPU hogs (aggregated by process name, excluding the game and this collector)
cpu_hogs = []
if dt > 0:
    rows = []
    for pid, p in procs.items():
        if pid in (game_pid, MY_PID):
            continue
        t1 = proc_ticks(pid)
        if t1 is None or t1 < p["ticks"]:
            continue
        rows.append((p["comm"], cpu_pct(t1 - p["ticks"], dt, CLK_TCK)))
    cpu_hogs = aggregate_cpu_hogs(rows, min_pct=3.0, limit=6)

# 6. Active game runtime proof
game = None
if game_pid:
    try:
        rss_pages, _, kind, genv = selected_candidate
        gp = procs[game_pid]
        argv0 = gp["argv"][0]
        exe_path = windows_to_unix_path(argv0, genv.get("WINEPREFIX")) if kind == "proton" else argv0
        if exe_path and not exe_path.startswith("/"):
            exe_path = None
        exe_dir = os.path.dirname(exe_path) if exe_path else None
        if not exe_dir or not os.path.isdir(exe_dir):
            try:
                exe_dir = os.readlink("/proc/%d/cwd" % game_pid)
            except OSError:
                exe_dir = genv.get("STEAM_COMPAT_INSTALL_PATH") or None

        threads = []
        if dt_tasks > 0:
            for tid, (tcomm, t1) in tasks1.items():
                prev = tasks0.get(tid)
                if prev is not None and t1 >= prev[1]:
                    threads.append({"name": tcomm, "cpu_pct": cpu_pct(t1 - prev[1], dt_tasks, CLK_TCK)})
            threads.sort(key=lambda t: -(t["cpu_pct"] or 0.0))

        ntsync_active, ntsync_source = None, None
        if kind == "proton":
            game_prefix = normalized_wineprefix(genv, HOME_S)
            ws_pids = [
                pid for pid, p in procs.items()
                if p["comm"] == "wineserver"
                and normalized_wineprefix(proc_env(pid), HOME_S) == game_prefix
            ]
            for owner, pid in [("wineserver", w) for w in ws_pids] + [("game", game_pid)]:
                links = fd_targets(pid)
                if links is None:
                    continue
                if has_ntsync(links):
                    ntsync_active, ntsync_source = True, owner
                    break
                ntsync_active = False

        layers = scan_maps_for_layers(read_text("/proc/%d/maps" % game_pid, 16777216) or "", exe_dir)

        mako_rt = None
        rs_files = glob.glob(str(HOME / ".config/mako-render/runtime-state/*.json"))
        rs_entries = []
        rs_stamped = [(f, safe_mtime(f)) for f in rs_files]
        for f, mtime in sorted([e for e in rs_stamped if e[1] is not None], key=lambda e: -e[1])[:64]:
            try:
                obj = json.loads(read_text(f, 262144) or "{}")
            except ValueError:
                obj = None
            rs_entries.append((f, mtime, obj if isinstance(obj, dict) else None))
        game_nspids = parse_nspids(read_text("/proc/%d/status" % game_pid, 8192))
        game_start_ticks = parse_pid_start_ticks(read_text("/proc/%d/stat" % game_pid, 4096))
        chosen, matched_by = select_mako_runtime_state(
            rs_entries,
            game_pid,
            game_pids=game_nspids,
            game_start_ticks=game_start_ticks,
        )
        if chosen:
            j = next((e[2] for e in rs_entries if e[0] == chosen), None) or {}
            chosen_mtime = next((e[1] for e in rs_entries if e[0] == chosen), None)
            applied = j.get("applied") if isinstance(j.get("applied"), dict) else {}
            mako_rt = {
                "file": tilde(chosen),
                "matched_by": matched_by,
                "age_sec": round(time.time() - chosen_mtime, 1) if chosen_mtime is not None else None,
                "profile": applied.get("name"),
                "frame_generation_active": j.get("frame_generation_active"),
                "model": applied.get("frame_generation_model"),
                "effective_flow_scale": applied.get("effective_flow_scale"),
                "error": j.get("error") or None,
            }

        up_log = None
        if exe_dir:
            for log_name in ("OptiScaler.log", "optiscaler.log", "helixsr.log", "HelixSR.log"):
                lp = os.path.join(exe_dir, log_name)
                if os.path.isfile(lp):
                    tail = read_tail(lp, 262144) or ""
                    up_log = scan_upscaler_log(tail)
                    up_log["file"] = tilde(lp)
                    lp_mtime = safe_mtime(lp)
                    up_log["age_sec"] = round(time.time() - lp_mtime, 1) if lp_mtime is not None else None
                    break

        game = {
            "pid": game_pid,
            "kind": kind,
            "exe": exe_basename(argv0),
            "exe_dir": tilde(exe_dir) if exe_dir else None,
            "steam_appid": genv.get("SteamAppId") or genv.get("SteamGameId") or genv.get("STEAM_COMPAT_APP_ID") or None,
            "rss_mb": round(rss_pages * os.sysconf("SC_PAGE_SIZE") / 1048576.0),
            "candidates": len(candidates),
            "cpu_pct": round(sum(t["cpu_pct"] or 0.0 for t in threads), 1) if threads else None,
            "busiest_thread_pct": threads[0]["cpu_pct"] if threads else None,
            "busiest_thread": threads[0]["name"] if threads else None,
            "top_threads": threads[:4],
            "ntsync_active": ntsync_active,
            "ntsync_source": ntsync_source,
            "layers": layers,
            "mako_runtime": mako_rt,
            "upscaler_log": up_log,
        }
    except Exception as exc:
        ERRORS.append("game: %s" % str(exc)[:160])

# 7. Collect parallel probes
def fut_result(fut, default):
    try:
        return fut.result(timeout=6)
    except Exception as exc:
        ERRORS.append(str(exc)[:160])
        return default

gamescope = gamescope_pre if gamescope_pre is not None else fut_result(fut_xprop, {"available": False})
steamosctl = fut_result(fut_ctl, None)
decky = fut_result(fut_decky, {"rpc_ok": False})
steam_cef = fut_result(fut_cef, {"ok": False, "pages": 0, "shared_js_context": False})
pool.shutdown(wait=False)

data = {
    "collector": {
        "sample_sec": SAMPLE,
        "window_sec": round(dt, 2),
        "elapsed_ms": int((time.monotonic() - T_START) * 1000),
        "errors": ERRORS,
    },
    "session": {
        "mode": session_mode,
        "steam_running": bool(steam_pid),
        "display": disp_env.get("DISPLAY") if display_source else None,
        "display_source": display_source,
    },
    "gamescope": gamescope,
    "game": game,
    "apu": apu,
    "cpu_hogs": cpu_hogs,
    "steamosctl": steamosctl,
    "decky": decky,
    "steam_cef": steam_cef,
    "battery": read_battery(),
}
print(json.dumps(data))
'''

# Self-contained read-only collector streamed over SSH as `python3 - --sample N`.
REMOTE_LIVE_PY = _LIVE_HELPERS_SRC + _LIVE_COLLECTOR_SRC

_SECRET_KEY_FRAGMENTS = ("token", "authorization", "cookie", "password", "secret", "websocketdebuggerurl")

_HOG_HINTS = {
    "mangoapp": "Steam Performance Overlay",
    "kcompactd0": "memory compaction (vm.compaction_proactiveness)",
    "kswapd0": "memory pressure / swapping",
    "steamwebhelper": "Steam UI / CEF",
    "PluginLoader": "Decky Loader",
}


def parse_sample_seconds(value: str) -> int:
    """argparse type for `--sample`: integer seconds in 0..30 (0 = instant snapshot)."""
    try:
        sec = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"--sample must be an integer number of seconds, got {value!r}")
    if not SAMPLE_MIN_SEC <= sec <= SAMPLE_MAX_SEC:
        raise argparse.ArgumentTypeError(
            f"--sample must be between {SAMPLE_MIN_SEC} and {SAMPLE_MAX_SEC} seconds (0 = instant snapshot), got {sec}"
        )
    return sec


def redact_live_payload(obj: Any) -> Any:
    """Recursively drop any secret-looking keys (auth tokens, cookies, CEF websocket URLs)."""
    if isinstance(obj, dict):
        return {
            k: redact_live_payload(v)
            for k, v in obj.items()
            if not any(frag in str(k).lower() for frag in _SECRET_KEY_FRAGMENTS)
        }
    if isinstance(obj, list):
        return [redact_live_payload(v) for v in obj]
    return obj


def _num(val: Any) -> float | None:
    try:
        return float(val) if val is not None and val != "" else None
    except (TypeError, ValueError):
        return None


def _fmt(val: Any, unit: str = "", digits: int = 0) -> str:
    n = _num(val)
    if n is None:
        return "n/a"
    return f"{n:.{digits}f}{unit}"


def classify_live_verdict(data: dict[str, Any] | None) -> dict[str, str]:
    """
    Classify the live session bottleneck:

    - IDLE: no active game process.
    - CAP-LIMITED: Gamescope FPS limit is below panel Hz (or any cap with GPU and CPU
      headroom), unless the GPU or a game thread is genuinely saturated.
    - CPU-BOUND: a game thread is pegged (>= 85%) while the GPU has headroom (< 85%).
    - GPU-BOUND: GPU busy >= 88% at near-max clocks (or >= 95% busy while power/TDP-limited).
    - BALANCED: none of the above.

    GPU busy % alone is misleading under a frame cap (amdgpu downclocks and busy % rises),
    so saturation also requires the shader clock to be near its max DPM level.
    """
    data = data or {}
    game = data.get("game")
    gs = data.get("gamescope") or {}
    apu = data.get("apu") or {}
    busy = _num(apu.get("gpu_busy_pct"))
    clk = _num(apu.get("gpu_clk_mhz"))
    clk_max = _num(apu.get("gpu_clk_max_mhz"))
    cap = _num(gs.get("fps_limit"))
    hz = _num(gs.get("refresh_hz"))

    if not game:
        hogs = [h.get("comm") for h in (data.get("cpu_hogs") or []) if h.get("comm")]
        reason = "No active game process detected"
        if hogs:
            reason += f"; background CPU hogs: {', '.join(hogs)}"
        return {"verdict": "IDLE", "reason": reason + "."}

    thread = _num(game.get("busiest_thread_pct"))
    clk_ratio = (clk / clk_max) if (clk and clk_max) else None
    gpu_pegged = busy is not None and busy >= GPU_BOUND_BUSY_PCT and (
        clk_ratio is None or clk_ratio >= GPU_CLOCK_SATURATION or busy >= GPU_POWER_BOUND_BUSY_PCT
    )
    cpu_pegged = thread is not None and thread >= CPU_BOUND_THREAD_PCT and (busy is None or busy < CPU_BOUND_GPU_MAX_PCT)
    cap_set = cap is not None and cap > 0
    cap_below_panel = cap_set and (hz is None or cap < hz)
    headroom = (busy is None or busy < CAP_HEADROOM_PCT) and (thread is None or thread < CAP_HEADROOM_PCT)

    clk_str = f"{_fmt(clk)}/{_fmt(clk_max)} MHz" if clk_max else f"{_fmt(clk)} MHz"
    gpu_str = f"GPU {_fmt(busy, '%')} busy @ {clk_str}"
    thr_str = f"busiest game thread {_fmt(thread, '%', 1)}"

    if (cap_below_panel and not gpu_pegged and not cpu_pegged) or (cap_set and headroom):
        panel = f" < {_fmt(hz)} Hz panel" if (cap_below_panel and hz) else ""
        return {"verdict": "CAP-LIMITED", "reason": f"Gamescope FPS limit {_fmt(cap)}{panel}; {gpu_str}, {thr_str}."}
    if cpu_pegged:
        return {"verdict": "CPU-BOUND", "reason": f"Game thread pegged: {thr_str} ({game.get('busiest_thread') or 'unknown'}) while {gpu_str}."}
    if gpu_pegged:
        power_note = " (power/TDP-limited clocks)" if (clk_ratio is not None and clk_ratio < GPU_CLOCK_SATURATION) else ""
        return {"verdict": "GPU-BOUND", "reason": f"{gpu_str}{power_note}; {thr_str}."}
    return {"verdict": "BALANCED", "reason": f"{gpu_str}, {thr_str} - no single saturated resource."}


def _yes_no(val: Any) -> str:
    if val is True:
        return "yes"
    if val is False:
        return "no"
    return "n/a"


def render_live_terminal(host: str, data: dict[str, Any], verdict: dict[str, str], no_color: bool = False) -> str:
    """Render a compact HUD-style live report (no `None` values, n/a for missing telemetry)."""
    use_color = (
        (not no_color)
        and not os.environ.get("NO_COLOR")
        and sys.stdout.isatty()
        and (os.name != "nt" or bool(os.environ.get("WT_SESSION") or os.environ.get("TERM")))
    )

    def c(code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if use_color else text

    v_colors = {"IDLE": "36", "BALANCED": "32", "CAP-LIMITED": "33", "CPU-BOUND": "31", "GPU-BOUND": "31"}
    col = data.get("collector") or {}
    ses = data.get("session") or {}
    gs = data.get("gamescope") or {}
    game = data.get("game")
    apu = data.get("apu") or {}
    ctl = data.get("steamosctl") or {}
    bat = data.get("battery") or {}
    decky = data.get("decky") or {}
    cef = data.get("steam_cef") or {}

    sample = col.get("sample_sec")
    window = f"sample {sample}s" if sample else "instant snapshot"
    out = [c("1;36", f"=== steamos-tune live :: {host} ({window}) ===")]
    vname = verdict.get("verdict", "BALANCED")
    out.append(f"Verdict  : {c('1;' + v_colors.get(vname, '0'), vname)} - {verdict.get('reason', '')}")

    mode = {"game_mode": "Game Mode", "desktop_mode": "Desktop Mode"}.get(ses.get("mode"), "Unknown session")
    if gs.get("available"):
        cap = _num(gs.get("fps_limit"))
        cap_str = f"FPS limit {int(cap)}" if cap else "FPS limit off"
        hdr = "HDR on" if gs.get("hdr_enabled") else ("HDR off (supported)" if gs.get("hdr_supported") else "HDR n/a")
        focus = gs.get("focused_app")
        focus_str = f" | focused AppID {focus}" if focus not in (None, 0, 769) else ""
        out.append(f"Session  : {mode} | Gamescope {_fmt(gs.get('refresh_hz'), ' Hz')} | {cap_str} | {hdr}{focus_str}")
    else:
        out.append(f"Session  : {mode} | Gamescope atoms unavailable ({gs.get('error') or 'no DISPLAY'})")

    if game:
        kind = "Proton" if game.get("kind") == "proton" else "native"
        appid = f", AppID {game['steam_appid']}" if game.get("steam_appid") else ""
        out.append(f"Game     : {game.get('exe') or 'unknown'} ({kind}{appid}, pid {game.get('pid')}, {_fmt(game.get('rss_mb'), ' MB')} RSS)")
        tops = ", ".join(f"{t.get('name')} {_fmt(t.get('cpu_pct'), '%', 1)}" for t in (game.get("top_threads") or [])[:3]) or "n/a"
        out.append(f"Threads  : busiest {_fmt(game.get('busiest_thread_pct'), '%', 1)} | process {_fmt(game.get('cpu_pct'), '%', 1)} | top: {tops}")
        layers = game.get("layers") or {}
        loaded = [name for key, name in (("mako", "MAKO"), ("lsfg", "lsfg-vk"), ("mangohud", "MangoHud"), ("fsr4_dll", "FSR4 DLL"), ("optiscaler", "OptiScaler")) if layers.get(key)]
        loaded += [f"proxy {d}" for d in layers.get("proxy_dlls") or []]
        nts = _yes_no(game.get("ntsync_active"))
        nts_src = f" ({game['ntsync_source']} fd)" if game.get("ntsync_source") else ""
        out.append(f"Runtime  : NTSYNC {nts}{nts_src} | layers: {', '.join(loaded) or 'none detected'}")
        mrt = game.get("mako_runtime")
        if mrt:
            if mrt.get("error"):
                state = f"error: {mrt['error']}"
            elif mrt.get("frame_generation_active"):
                state = "active"
            else:
                state = "inactive"
            flow_val = _num(mrt.get("effective_flow_scale"))
            flow_str = f"{flow_val:.2f}".rstrip("0").rstrip(".") if flow_val is not None else "n/a"
            out.append(
                f"MAKO FG  : {state} (profile {mrt.get('profile') or 'n/a'}, model {mrt.get('model') or 'n/a'}, "
                f"flow {flow_str}, "
                f"{mrt.get('matched_by')} state {_fmt(mrt.get('age_sec'), 's')} old)"
            )
        ulog = game.get("upscaler_log")
        if ulog:
            uage = _num(ulog.get("age_sec"))
            uage_str = f" (log {int(uage)}s old)" if uage is not None else ""
            out.append(
                f"Upscaler : {os.path.basename(str(ulog.get('file') or 'log'))}{uage_str}: HLX-FSR-4 {_yes_no(ulog.get('hlx_fsr4'))}, "
                f"INT8 Lite {_yes_no(ulog.get('int8_lite'))}, FFX evaluate {_yes_no(ulog.get('ffx_evaluate'))}, "
                f"model-e {_yes_no(ulog.get('model_e'))}, render {ulog.get('render_resolution') or 'n/a'}"
            )
    else:
        out.append("Game     : none running (idle)")

    out.append(
        f"APU      : CPU {_fmt(apu.get('cpu_avg_mhz'), ' MHz')} (util {_fmt(apu.get('cpu_util_pct'), '%', 1)}) | "
        f"GPU {_fmt(apu.get('gpu_clk_mhz'), ' MHz')} (max {_fmt(apu.get('gpu_clk_max_mhz'), ' MHz')}), "
        f"{_fmt(apu.get('gpu_busy_pct'), '%', 1)} busy | {_fmt(apu.get('apu_power_w'), ' W', 1)} | {_fmt(apu.get('apu_temp_c'), ' C', 1)}"
    )
    plat = [
        f"scheduler {ctl.get('cpu_scheduler') or 'n/a'}",
        f"boost {ctl.get('cpu_boost') or 'n/a'}",
        f"TDP {ctl.get('tdp_limit') or 'n/a'}",
    ]
    if bat:
        plat.append(f"Battery {_fmt(bat.get('capacity_pct'), '%')} ({bat.get('status') or 'n/a'}, {_fmt(bat.get('power_w'), ' W', 1)})")
    out.append(f"Platform : {' | '.join(plat)}")

    cef_str = (
        f"Steam CEF OK ({cef.get('pages', 0)} pages{', SharedJSContext' if cef.get('shared_js_context') else ''})"
        if cef.get("ok")
        else "Steam CEF unreachable"
    )
    out.append(f"Services : Decky RPC {'OK' if decky.get('rpc_ok') else 'unreachable'} | {cef_str}")

    hogs = data.get("cpu_hogs") or []
    if hogs:
        parts = []
        for h in hogs:
            procs = f" x{h['procs']}" if (h.get("procs") or 0) > 1 else ""
            hint = f" [{_HOG_HINTS[h['comm']]}]" if h.get("comm") in _HOG_HINTS else ""
            parts.append(f"{h.get('comm')} {_fmt(h.get('cpu_pct'), '%', 1)}{procs}{hint}")
        out.append(f"Hogs     : {', '.join(parts)}")
    elif sample:
        out.append("Hogs     : none >= 3.0% CPU")

    errs = col.get("errors") or []
    if errs:
        out.append(c("33", f"Notes    : collector warnings: {'; '.join(str(e) for e in errs[:3])}"))
    out.append(c("2", f"Collected in {_fmt(col.get('elapsed_ms'), ' ms')} (read-only)"))
    return "\n".join(out)


def build_live_ssh_cmd(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    batch_mode: bool,
    sample: int,
) -> list[str]:
    cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, batch_mode=batch_mode)
    cmd += ["--", host, f"python3 - --sample {int(sample)}"]
    return cmd


def run_live_collector(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    batch_mode: bool,
    sample: int,
) -> dict[str, Any]:
    cmd = build_live_ssh_cmd(host, key, known_hosts, port, timeout, batch_mode, sample)
    proc = subprocess.run(
        cmd,
        input=REMOTE_LIVE_PY.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=max(timeout + int(sample) + 30, 45),
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"SSH live probe failed (exit {proc.returncode}): {err}")
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    raise RuntimeError(f"Unexpected remote output (no JSON object found): {out[:300]}")


def run_live(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    batch_mode: bool,
    sample: int,
    as_json: bool,
    no_color: bool,
) -> int:
    try:
        data = run_live_collector(host, key, known_hosts, port, timeout, batch_mode, sample)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    data = redact_live_payload(data)
    verdict = classify_live_verdict(data)
    if as_json:
        print(json.dumps({"host": host, "version": __version__, "verdict": verdict, "live": data}, indent=2))
    else:
        print(render_live_terminal(host, data, verdict, no_color=no_color))
    return 0
