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
  - `steamos-tune live [host]`: read-only live telemetry, runtime proof & bottleneck HUD
  - `steamos-tune clean [host]`: dry-run-first user-space storage & bloat cleaner
"""

from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import asdict
import datetime as _dt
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
import urllib.error
import urllib.request
from typing import Any

from . import __version__
from .cleaner import VALID_CLEAN_CATEGORIES, parse_clean_only, run_clean
from .hardware import HardwareProfile, resolve_hardware_profile
from .live import DEFAULT_SAMPLE_SEC, parse_sample_seconds, run_live
from .optimizer import (
    DEFAULT_OPTIMIZE_PRESET,
    VALID_OPTIMIZE_COMPONENTS,
    VALID_OPTIMIZE_PRESETS,
    parse_game_filter,
    parse_optimize_only,
    parse_optimize_preset,
    run_optimize,
)
from .provisioner import parse_setup_only, run_setup
from .updater import _extract_ge_token, _norm_ver, apply_updates

SUBCOMMANDS = ("audit", "setup", "optimize", "update", "live", "clean")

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
import shlex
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

def classify_kernel_journal_probe(rc, out, err, present=True):
    if not present:
        return False, "journalctl not found"
    out_s = (out or "").strip()
    err_s = (err or "").strip()
    err_lines = [ln.strip() for ln in err_s.splitlines() if ln.strip()]
    non_hint = [ln for ln in err_lines if not ln.lower().startswith(("hint:", "users in group"))]
    err_summary = (non_hint[0] if non_hint else (err_lines[0] if err_lines else ""))[:160]
    unavail_err_re = re.compile(
        r"no journal files were (?:found|opened)|insufficient permissions|permission denied|access denied|no persistent journal|not available|no such boot|failed to|timed? ?out",
        re.I,
    )
    if rc != 0:
        reason = err_summary or (out_s.splitlines()[0].strip()[:160] if out_s else f"journalctl exited with status {rc}")
        return False, reason
    if err_s and unavail_err_re.search(err_s):
        return False, err_summary or "kernel journal unavailable"
    content_lines = [
        ln.strip()
        for ln in out_s.splitlines()
        if ln.strip() and not (ln.strip().startswith("-- ") and ln.strip().endswith(" --"))
    ]
    if not content_lines:
        reason = err_summary or (out_s.splitlines()[-1].strip()[:160] if out_s else "empty kernel journal output")
        return False, reason
    return True, None

def filter_kernel_fault_lines(log_text):
    if not log_text:
        return []
    benign_re = re.compile(
        r"command line:|in-kernel mce decoding enabled|supports \d+ mce banks|using \d+ mce banks|correctable errors collector initialized",
        re.I,
    )
    mce_err_re = re.compile(
        r"hardware error|machine check(?:\s+events|\s+exception|\s*:)|\bmce\b.*(?:error|exception|events logged|bank\s+\d|fatal|uncorrected|poison|timeout)",
        re.I,
    )
    amdgpu_err_re = re.compile(
        r"page fault|ring\s+\S+\s+timeout|ring\s+.*reset|device\s+wedged|gpu\s+reset|asic\s+reset|\bhang\b",
        re.I,
    )
    matched = []
    for raw_ln in log_text.splitlines():
        ln = raw_ln.strip()
        if not ln or benign_re.search(ln):
            continue
        low = ln.lower()
        is_hit = False
        if mce_err_re.search(ln):
            is_hit = True
        elif "amdgpu" in low and "lockup_timeout" not in low and "hangcheck" not in low and amdgpu_err_re.search(ln):
            is_hit = True
        if is_hit and (not matched or matched[-1] != ln):
            matched.append(ln)
    return matched

def parse_coredumpctl_output(txt):
    if not txt or "no coredumps found" in txt.lower():
        return {"count": 0, "recent_exes": []}
    s = txt.lstrip()
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                exes = []
                for item in reversed(arr):
                    if isinstance(item, dict) and item.get("exe"):
                        bn = os.path.basename(str(item["exe"]).replace("\\", "/"))
                        if bn and bn not in exes:
                            exes.append(bn)
                            if len(exes) == 3:
                                break
                exes.reverse()
                return {"count": len(arr), "recent_exes": exes}
        except Exception:
            pass
    rows = []
    for ln in txt.splitlines():
        st = ln.strip()
        if not st or st.startswith("TIME") or "no coredumps" in st.lower():
            continue
        cols = st.split()
        if len(cols) >= 6:
            rows.append(os.path.basename(cols[-1].replace("\\", "/")))
    uniq = []
    for bn in reversed(rows):
        if bn and bn not in uniq:
            uniq.append(bn)
            if len(uniq) == 3:
                break
    uniq.reverse()
    return {"count": len(rows), "recent_exes": uniq}

def read_battery_sysfs(power_root="/sys/class/power_supply"):
    bat_dirs = sorted(glob.glob(str(Path(power_root) / "BAT*")))
    if not bat_dirs:
        return None
    bdir = Path(bat_dirs[0])
    def rint(name):
        t = read_text(bdir / name)
        if t is None:
            return None
        try:
            return int(t.strip())
        except ValueError:
            return None
    status = (read_text(bdir / "status") or "").strip() or None
    cap = rint("capacity")
    cycles = rint("cycle_count")
    full = rint("energy_full")
    design = rint("energy_full_design")
    if not full or not design:
        full = rint("charge_full")
        design = rint("charge_full_design")
    health_pct = round(100.0 * full / design, 1) if (full and design and full > 0 and design > 0) else None
    p_uw = rint("power_now")
    if p_uw is not None and p_uw >= 0:
        power_w = round(p_uw / 1000000.0, 2)
    else:
        c_ua = rint("current_now")
        v_uv = rint("voltage_now")
        power_w = round((abs(c_ua) * v_uv) / 1000000000000.0, 2) if (c_ua is not None and v_uv is not None) else None
    return {
        "present": True,
        "name": bdir.name,
        "status": status,
        "capacity_pct": cap,
        "health_pct": health_pct,
        "cycle_count": cycles,
        "power_w": power_w,
    }

def parse_binary_shortcuts_vdf(raw):
    if not raw:
        return []
    n = len(raw)
    def rcstr(pos):
        end = raw.find(b"\x00", pos)
        if end == -1:
            return raw[pos:].decode("utf-8", errors="replace"), n
        return raw[pos:end].decode("utf-8", errors="replace"), end + 1
    def rmap(pos):
        obj = {}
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
    out = []
    for idx_k, entry in smap.items():
        if not isinstance(entry, dict):
            continue
        ci = {str(ek).lower(): ev for ek, ev in entry.items()}
        raw_aid = ci.get("appid")
        aid_u32 = (int(raw_aid) & 0xFFFFFFFF) if isinstance(raw_aid, int) else 0
        rungameid = ((aid_u32 << 32) | 0x02000000) if aid_u32 else 0
        out.append({
            "index": str(idx_k),
            "appid": aid_u32,
            "rungameid": rungameid,
            "name": str(ci.get("appname") or "").strip(),
            "exe": str(ci.get("exe") or "").strip(),
            "launch_options": str(ci.get("launchoptions") or "").strip(),
        })
    return out

def parse_gamescope_vdf_caps(vdf_text):
    if not vdf_text:
        return []
    toks = [
        ("STR", m.group(1)) if m.group(1) is not None else (m.group(2), m.group(2))
        for m in re.finditer(r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|([{}])', vdf_text)
        if m.group(1) is not None or m.group(2) is not None
    ]
    n = len(toks)
    def parse_submap(pos):
        res = {}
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
                    res[tv] = sub
                    continue
            pos += 1
        return res, pos

    caps = []
    seen = set()
    i = 0
    while i < n:
        tk, tv = toks[i]
        if tk == "STR" and tv.lower() == "gamescope" and i + 1 < n and toks[i + 1][0] == "{":
            gs, next_i = parse_submap(i + 2)
            ci_gs = {k.lower(): v for k, v in gs.items()}
            tmap = ci_gs.get("apptargetframerate")
            dmap = ci_gs.get("disableframelimit") if isinstance(ci_gs.get("disableframelimit"), dict) else {}
            rmap_gs = ci_gs.get("refreshrate") if isinstance(ci_gs.get("refreshrate"), dict) else {}
            if isinstance(tmap, dict):
                for pid, fps_s in tmap.items():
                    dis = str(dmap.get(pid, "0")).strip().lower() in ("1", "true")
                    try:
                        fps_i = int(str(fps_s).strip())
                    except ValueError:
                        continue
                    rhz = None
                    if pid in rmap_gs:
                        try:
                            rhz = int(str(rmap_gs[pid]).strip())
                        except ValueError:
                            pass
                    if not dis and fps_i > 0 and (pid, fps_i) not in seen:
                        seen.add((pid, fps_i))
                        caps.append({"profile_id": pid, "target_fps": fps_i, "refresh_hz": rhz})
            for pid, sub in gs.items():
                if not isinstance(sub, dict) or pid.lower() in ("apptargetframerate", "disableframelimit", "refreshrate"):
                    continue
                ci_sub = {sk.lower(): sv for sk, sv in sub.items()}
                if "apptargetframerate" in ci_sub:
                    dis = str(ci_sub.get("disableframelimit", "0")).strip().lower() in ("1", "true")
                    try:
                        fps_i = int(str(ci_sub["apptargetframerate"]).strip())
                    except ValueError:
                        continue
                    rhz = None
                    if "refreshrate" in ci_sub:
                        try:
                            rhz = int(str(ci_sub["refreshrate"]).strip())
                        except ValueError:
                            pass
                    if not dis and fps_i > 0 and (pid, fps_i) not in seen:
                        seen.add((pid, fps_i))
                        caps.append({"profile_id": pid, "target_fps": fps_i, "refresh_hz": rhz})
            i = next_i
            continue
        i += 1
    return caps

def parse_mangohud_fps_limits(text):
    if not text:
        return []
    matches = list(re.finditer(r"(?im)^\s*fps_limit\s*=\s*([^\r\n#;]+)", text))
    if not matches:
        return []
    first_slot = matches[-1].group(1).split(",", 1)[0].strip().strip('"').strip("'")
    if re.fullmatch(r"\d+", first_slot):
        val = int(first_slot)
        return [val] if val > 0 else []
    return []

def extract_mangohud_configfiles_from_lo(lo):
    if not lo or "MANGOHUD_CONFIGFILE=" not in lo:
        return []
    try:
        toks = shlex.split(lo, posix=True)
    except ValueError:
        toks = lo.split()
    paths = []
    for tok in toks:
        if tok.startswith("MANGOHUD_CONFIGFILE="):
            p = tok.split("=", 1)[1].strip().strip('"').strip("'")
            if p:
                paths.append(p)
        elif tok.startswith("--env=MANGOHUD_CONFIGFILE="):
            p = tok.split("MANGOHUD_CONFIGFILE=", 1)[1].strip().strip('"').strip("'")
            if p:
                paths.append(p)
    return paths

def scan_mangohud_configs(home_dir, cfg_refs, xdg_config_home=None):
    home_p = Path(home_dir)
    home_s = str(home_p)
    cfg_base = Path(xdg_config_home) if xdg_config_home else (home_p / ".config")
    mh_dir = cfg_base / "MangoHud"
    global_conf_abs = os.path.abspath(str(mh_dir / "MangoHud.conf"))

    def expand_cfg_path(raw_p):
        s = str(raw_p).strip().strip('"').strip("'")
        if s == "~":
            s = home_s
        elif s.startswith("~/") or s.startswith("~\\"):
            s = os.path.join(home_s, s[2:])
        s = s.replace("$HOME", home_s).replace("${HOME}", home_s)
        s = os.path.expanduser(s)
        return os.path.abspath(s)

    refs_by_path = {}
    ref_candidates = []
    for item in (cfg_refs or []):
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            raw_p, app_label = item[0], item[1]
        else:
            raw_p, app_label = item, "LaunchOptions"
        if not raw_p:
            continue
        abs_p = expand_cfg_path(raw_p)
        real_p = os.path.realpath(abs_p)
        if abs_p not in ref_candidates:
            ref_candidates.append(abs_p)
        for key_p in (abs_p, real_p):
            bucket = refs_by_path.setdefault(key_p, [])
            if app_label and app_label not in bucket:
                bucket.append(str(app_label))

    candidates = []
    seen_files = set()
    raw_cands = [global_conf_abs] + list(sorted(glob.glob(str(mh_dir / "*.conf")))) + ref_candidates
    for cand in raw_cands:
        abs_c = os.path.abspath(cand)
        if not os.path.isfile(abs_c):
            continue
        real_c = os.path.realpath(abs_c)
        if real_c in seen_files:
            continue
        seen_files.add(real_c)
        candidates.append((abs_c, real_c))

    results = []
    for abs_c, real_c in candidates:
        try:
            with open(abs_c, "rb") as fh:
                txt = fh.read(262144).decode("utf-8", errors="replace")
        except OSError:
            continue
        lims = parse_mangohud_fps_limits(txt)
        if not lims:
            continue
        is_global = (abs_c == global_conf_abs) or (
            os.path.isfile(global_conf_abs) and real_c == os.path.realpath(global_conf_abs)
        )
        refs = []
        for key_p in (abs_c, real_c):
            for lbl in refs_by_path.get(key_p, []):
                if lbl not in refs:
                    refs.append(lbl)
        scope = "active" if (is_global or bool(refs)) else "saved"
        disp = abs_c
        norm_abs = abs_c.replace("\\", "/")
        norm_home = home_s.replace("\\", "/").rstrip("/")
        if norm_abs.startswith(norm_home + "/"):
            disp = "~/" + norm_abs[len(norm_home) + 1 :]
        results.append({
            "path": disp,
            "limits": lims,
            "scope": scope,
            "is_global": is_global,
            "referenced_by": refs,
        })
    return results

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
with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
    probes["ps"] = pool.submit(run, ["ps", "-eo", "pcpu,comm,args"], 5)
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
    if shutil.which("journalctl"):
        probes["journal_b0"] = pool.submit(run, ["journalctl", "-k", "-b", "0", "--no-pager"], 5)
        probes["journal_b1"] = pool.submit(run, ["journalctl", "-k", "-b", "-1", "--no-pager"], 5)
    if shutil.which("coredumpctl"):
        probes["coredump"] = pool.submit(run, ["coredumpctl", "--json=short", "list", "--no-pager", "--since", "-7d"], 5)
    if valid_scan_roots and shutil.which("find"):
        probes["opti_find"] = pool.submit(
            run,
            [
                "find", "-P", *valid_scan_roots,
                "-maxdepth", "5",
                "(", "-name", "Prefixes", "-o", "-name", "HelixSR-Scaler-backup", "-o", "-iname", "*backup*", ")", "-prune",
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

    gamescope_caps = []
    mangohud_cfg_refs = []
    for vdf in sorted(glob.glob(str(steam_root / "userdata/*/config/localconfig.vdf"))):
        txt = read_text(vdf, max_bytes=2097152) or ""
        for cap_item in parse_gamescope_vdf_caps(txt):
            if cap_item not in gamescope_caps:
                gamescope_caps.append(cap_item)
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
                    if k == "LaunchOptions":
                        unesc_lo = v.replace('\\"', '"').replace("\\\\", "\\")
                        app_id = None
                        for idx_s, sk in enumerate(stack):
                            if sk and sk.lower() == "apps" and idx_s + 1 < len(stack) and stack[idx_s + 1]:
                                app_id = stack[idx_s + 1]
                        if not app_id and stack and stack[-1]:
                            app_id = stack[-1]
                        if app_id and app_id in steam_games:
                            steam_games[app_id]["launch_options"] = unesc_lo
                            app_lbl = f"{steam_games[app_id]['name']} ({app_id})"
                        elif app_id:
                            app_lbl = f"AppID {app_id}"
                        else:
                            app_lbl = "Steam LaunchOptions"
                        for mcp in extract_mangohud_configfiles_from_lo(unesc_lo):
                            if (mcp, app_lbl) not in mangohud_cfg_refs:
                                mangohud_cfg_refs.append((mcp, app_lbl))
                else:
                    m1 = re.match(r'^"([^"]+)"$', s)
                    if m1:
                        pending = m1.group(1)

    shortcuts_list = []
    seen_shortcuts = set()
    for sc_path in sorted(glob.glob(str(steam_root / "userdata/*/config/shortcuts.vdf"))):
        try:
            sc_raw = Path(sc_path).read_bytes()
        except OSError:
            continue
        for sc in parse_binary_shortcuts_vdf(sc_raw):
            sc_key = (sc.get("appid"), sc.get("name"), sc.get("launch_options"))
            if sc_key in seen_shortcuts:
                continue
            seen_shortcuts.add(sc_key)
            shortcuts_list.append(sc)
            sc_lbl = f"{sc.get('name') or sc.get('appid') or 'Shortcut'} (shortcut)"
            for mcp in extract_mangohud_configfiles_from_lo(sc.get("launch_options") or ""):
                if (mcp, sc_lbl) not in mangohud_cfg_refs:
                    mangohud_cfg_refs.append((mcp, sc_lbl))

    battery_info = read_battery_sysfs()
    devcoredump_paths = sorted(glob.glob("/sys/class/drm/card*/device/devcoredump/data"))

    # mako-run wrapper freshness vs installed MAKO plugin configuration.py
    mako_run_path = HOME / ".local/bin/mako-run"
    mako_run_info = None
    if mako_run_path.is_file():
        try:
            mr_mtime = os.path.getmtime(mako_run_path)
            mr_txt = read_text(mako_run_path, max_bytes=16384) or ""
            m_fmt = re.search(r"mako-wrapper-format:\s*([^\s\r\n]+)", mr_txt)
            mr_fmt = m_fmt.group(1).strip() if m_fmt else None
            cfg_cands = [
                HOME / "homebrew/plugins/Mako/py_modules/mako/configuration.py",
                HOME / "homebrew/plugins/Mako/py_modules/mako_plugin/configuration.py",
                *[Path(p) for p in sorted(glob.glob(str(HOME / "homebrew/plugins/Mako/py_modules/*/configuration.py")))],
            ]
            cfg_py = next((p for p in cfg_cands if p.is_file()), None)
            cfg_mtime = os.path.getmtime(cfg_py) if cfg_py else None
            exp_fmt = None
            if cfg_py:
                cfg_txt = read_text(cfg_py, max_bytes=65536) or ""
                m_ef = re.search(r"mako-wrapper-format:\s*([^\s\"'\r\n]+)", cfg_txt)
                if m_ef:
                    exp_fmt = m_ef.group(1).strip()
            older_by = round(cfg_mtime - mr_mtime, 1) if cfg_mtime is not None else 0.0
            mako_run_info = {
                "present": True,
                "path": "~/.local/bin/mako-run",
                "mtime": round(mr_mtime, 1),
                "plugin_config_path": str(cfg_py).replace(str(HOME) + "/", "~/") if cfg_py else None,
                "plugin_config_mtime": round(cfg_mtime, 1) if cfg_mtime is not None else None,
                "older_by_sec": older_by,
                "wrapper_format": mr_fmt,
                "expected_wrapper_format": exp_fmt,
            }
        except OSError:
            pass

    optiscaler_orphans = []
    heroic_root = HOME / "Games/Heroic"
    for orphan_name in ("OptiScaler.ini", ".decky-optiscaler.json", "d3d12.dll", "dxgi.dll", "winmm.dll"):
        op = heroic_root / orphan_name
        if op.is_file():
            optiscaler_orphans.append(f"~/Games/Heroic/{orphan_name}")

    heroic_games = []
    for cfg_path in sorted(glob.glob(str(HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/GamesConfig/*.json"))):
        if os.path.basename(cfg_path) == "default.json":
            continue
        j = read_json(cfg_path) or {}
        for k, v in j.items():
            if isinstance(v, dict) and "wineVersion" in v:
                h_exe = os.path.basename(v.get("targetExe") or v.get("winePrefix") or k)
                heroic_games.append({
                    "id": k,
                    "exe": h_exe,
                    "proton": (v.get("wineVersion") or {}).get("name"),
                    "wrappers": [w.get("exe") for w in (v.get("wrapperOptions") or []) if isinstance(w, dict)],
                    "verbose_logs": bool(v.get("verboseLogs")),
                    "gamemode": bool(v.get("useGameMode")),
                    "launcher_args": v.get("launcherArgs") or "",
                })
                for env_opt in (v.get("enviromentOptions") or v.get("environmentOptions") or []):
                    if isinstance(env_opt, dict) and env_opt.get("key") == "MANGOHUD_CONFIGFILE" and env_opt.get("value"):
                        ref_pair = (str(env_opt["value"]), f"{h_exe} (Heroic)")
                        if ref_pair not in mangohud_cfg_refs:
                            mangohud_cfg_refs.append(ref_pair)

    mangohud_fps_limits = scan_mangohud_configs(HOME, mangohud_cfg_refs, os.environ.get("XDG_CONFIG_HOME"))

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
jb0_rc, jb0_out, jb0_err = probe_res("journal_b0")
jb1_rc, jb1_out, jb1_err = probe_res("journal_b1")
cd_rc, cd_out, cd_err = probe_res("coredump")
if "coredump" in probes and cd_rc != 0 and ("unrecognized option" in cd_err.lower() or "unknown option" in cd_err.lower()):
    _, cd_out, _ = run(["coredumpctl", "list", "--no-pager", "--since", "-7d"], timeout=5)

mangoapp_cpu_pct = 0.0
for pln in ps_out.splitlines():
    ps_parts = pln.strip().split(None, 2)
    if len(ps_parts) >= 2 and ps_parts[1] == "mangoapp":
        try:
            mangoapp_cpu_pct = round(mangoapp_cpu_pct + float(ps_parts[0]), 1)
        except ValueError:
            pass

jb0_avail, jb0_err_reason = classify_kernel_journal_probe(jb0_rc, jb0_out, jb0_err, present=("journal_b0" in probes))
jb1_avail, jb1_err_reason = classify_kernel_journal_probe(jb1_rc, jb1_out, jb1_err, present=("journal_b1" in probes))
cur_boot_faults = filter_kernel_fault_lines(jb0_out)
prev_boot_faults = filter_kernel_fault_lines(jb1_out)
coredumps_7d = parse_coredumpctl_output(cd_out)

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
    "has_battery": bool(battery_info),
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
mako_installed = bool(mako_active or mako_plugin_ver)
if mako_installed and mako_run_info is None:
    mako_run_info = {"present": False, "path": "~/.local/bin/mako-run"}
data["mako"] = {
    "installed": mako_installed,
    "plugin_version": mako_plugin_ver,
    "renderer_version": (mako_active or {}).get("version"),
    "renderer_owner": (mako_active or {}).get("owner"),
    "flatpak_branches": sorted(mako_fp_branches),
    "flatpak_runtimes": sorted(list(((mako_fp_state or {}).get("runtimes") or {}).keys())),
    "shaders_state": (mako_shaders or {}).get("state"),
    "vrr_lease_running": "mako-vrr-lease" in ps_out,
    "validate": mako_validate,
    "mako_run": mako_run_info,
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
    if (
        ini_path in seen_inis
        or ini_path == str(HOME / "Games/Heroic/OptiScaler.ini")
        or "helixsr-scaler-backup" in ini_path.lower()
    ):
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
        "log_to_file": ini_get("LogToFile"),
        "log_level": ini_get("LogLevel"),
        "watermark": ini_get("Fsr4EnableWatermark"),
    })

data["battery"] = battery_info
data["kernel_faults"] = {
    "current_boot_available": jb0_avail,
    "current_boot_error": jb0_err_reason,
    "current_boot_count": len(cur_boot_faults),
    "current_boot_samples": cur_boot_faults[:5],
    "previous_boot_available": jb1_avail,
    "previous_boot_error": jb1_err_reason,
    "previous_boot_count": len(prev_boot_faults),
    "previous_boot_samples": prev_boot_faults[:5],
    "devcoredump_present": bool(devcoredump_paths),
    "devcoredump_paths": devcoredump_paths,
}
data["coredumps_7d"] = coredumps_7d
data["overlays"] = {
    "gamescope_caps": gamescope_caps,
    "mangohud_fps_limits": mangohud_fps_limits,
    "mangoapp_cpu_pct": mangoapp_cpu_pct,
}

data["games"] = {
    "steam": list(steam_games.values()),
    "shortcuts": shortcuts_list,
    "heroic": heroic_games,
    "optiscaler": optiscalers,
    "optiscaler_orphans": optiscaler_orphans,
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


_KNOWN_LAUNCH_WRAPPERS = {"lsfg", "mako-run", "mangohud", "gamescope", "gamemoderun"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ENV_SHORT_ARG_OPTS = {"a", "u", "C", "S"}
_ENV_REQ_LONG_OPTS = {"--unset", "--chdir", "--split-string", "--argv0"}
_ENV_OPT_SIG_LONG_OPTS = {"--default-signal", "--ignore-signal", "--block-signal"}


def classify_kernel_journal_probe(
    rc: int,
    out: str,
    err: str,
    present: bool = True,
) -> tuple[bool, str | None]:
    """
    Determine whether a `journalctl -k -b <boot>` probe actually read kernel journal entries.
    Returns `(available, error_reason)`.
    """
    if not present:
        return False, "journalctl not found"
    out_s = (out or "").strip()
    err_s = (err or "").strip()
    err_lines = [ln.strip() for ln in err_s.splitlines() if ln.strip()]
    non_hint = [ln for ln in err_lines if not ln.lower().startswith(("hint:", "users in group"))]
    err_summary = (non_hint[0] if non_hint else (err_lines[0] if err_lines else ""))[:160]
    unavail_err_re = re.compile(
        r"no journal files were (?:found|opened)|insufficient permissions|permission denied|access denied|no persistent journal|not available|no such boot|failed to|timed? ?out",
        re.I,
    )
    if rc != 0:
        reason = err_summary or (out_s.splitlines()[0].strip()[:160] if out_s else f"journalctl exited with status {rc}")
        return False, reason
    if err_s and unavail_err_re.search(err_s):
        return False, err_summary or "kernel journal unavailable"
    content_lines = [
        ln.strip()
        for ln in out_s.splitlines()
        if ln.strip() and not (ln.strip().startswith("-- ") and ln.strip().endswith(" --"))
    ]
    if not content_lines:
        reason = err_summary or (out_s.splitlines()[-1].strip()[:160] if out_s else "empty kernel journal output")
        return False, reason
    return True, None


def filter_kernel_fault_lines(log_text: str) -> list[str]:
    """
    Extract real kernel AMDGPU faults/hangs/resets and MCE hardware errors from
    `journalctl -k` output while excluding kernel cmdline (`amdgpu.lockup_timeout=...`)
    and benign boot initialization lines (`MCE: In-kernel MCE decoding enabled`).
    """
    if not log_text:
        return []
    benign_re = re.compile(
        r"command line:|in-kernel mce decoding enabled|supports \d+ mce banks|using \d+ mce banks|correctable errors collector initialized",
        re.I,
    )
    mce_err_re = re.compile(
        r"hardware error|machine check(?:\s+events|\s+exception|\s*:)|\bmce\b.*(?:error|exception|events logged|bank\s+\d|fatal|uncorrected|poison|timeout)",
        re.I,
    )
    amdgpu_err_re = re.compile(
        r"page fault|ring\s+\S+\s+timeout|ring\s+.*reset|device\s+wedged|gpu\s+reset|asic\s+reset|\bhang\b",
        re.I,
    )
    matched: list[str] = []
    for raw_ln in log_text.splitlines():
        ln = raw_ln.strip()
        if not ln or benign_re.search(ln):
            continue
        low = ln.lower()
        is_hit = False
        if mce_err_re.search(ln):
            is_hit = True
        elif "amdgpu" in low and "lockup_timeout" not in low and "hangcheck" not in low and amdgpu_err_re.search(ln):
            is_hit = True
        if is_hit and (not matched or matched[-1] != ln):
            matched.append(ln)
    return matched


def parse_coredumpctl_output(txt: str) -> dict[str, Any]:
    """Parse `coredumpctl --json=short list` (or table output) into count + last 3 distinct exe basenames."""
    if not txt or "no coredumps found" in txt.lower():
        return {"count": 0, "recent_exes": []}
    s = txt.lstrip()
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                exes: list[str] = []
                for item in reversed(arr):
                    if isinstance(item, dict) and item.get("exe"):
                        bn = os.path.basename(str(item["exe"]).replace("\\", "/"))
                        if bn and bn not in exes:
                            exes.append(bn)
                            if len(exes) == 3:
                                break
                exes.reverse()
                return {"count": len(arr), "recent_exes": exes}
        except Exception:
            pass
    rows: list[str] = []
    for ln in txt.splitlines():
        st = ln.strip()
        if not st or st.startswith("TIME") or "no coredumps" in st.lower():
            continue
        cols = st.split()
        if len(cols) >= 6:
            rows.append(os.path.basename(cols[-1].replace("\\", "/")))
    uniq: list[str] = []
    for bn in reversed(rows):
        if bn and bn not in uniq:
            uniq.append(bn)
            if len(uniq) == 3:
                break
    uniq.reverse()
    return {"count": len(rows), "recent_exes": uniq}


def parse_binary_shortcuts_vdf(raw: bytes) -> list[dict[str, Any]]:
    """Zero-dependency binary VDF parser for Steam `userdata/*/config/shortcuts.vdf`."""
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
    out: list[dict[str, Any]] = []
    for idx_k, entry in smap.items():
        if not isinstance(entry, dict):
            continue
        ci = {str(ek).lower(): ev for ek, ev in entry.items()}
        raw_aid = ci.get("appid")
        aid_u32 = (int(raw_aid) & 0xFFFFFFFF) if isinstance(raw_aid, int) else 0
        rungameid = ((aid_u32 << 32) | 0x02000000) if aid_u32 else 0
        out.append({
            "index": str(idx_k),
            "appid": aid_u32,
            "rungameid": rungameid,
            "name": str(ci.get("appname") or "").strip(),
            "exe": str(ci.get("exe") or "").strip(),
            "launch_options": str(ci.get("launchoptions") or "").strip(),
        })
    return out


def parse_gamescope_vdf_caps(vdf_text: str) -> list[dict[str, Any]]:
    """Extract active per-app Steam QAM Gamescope frame caps from `localconfig.vdf`."""
    if not vdf_text:
        return []
    toks = [
        ("STR", m.group(1)) if m.group(1) is not None else (m.group(2), m.group(2))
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
                    res[tv] = sub
                    continue
            pos += 1
        return res, pos

    caps: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    i = 0
    while i < n:
        tk, tv = toks[i]
        if tk == "STR" and tv.lower() == "gamescope" and i + 1 < n and toks[i + 1][0] == "{":
            gs, next_i = parse_submap(i + 2)
            ci_gs = {k.lower(): v for k, v in gs.items()}
            tmap = ci_gs.get("apptargetframerate")
            dmap = ci_gs.get("disableframelimit") if isinstance(ci_gs.get("disableframelimit"), dict) else {}
            rmap_gs = ci_gs.get("refreshrate") if isinstance(ci_gs.get("refreshrate"), dict) else {}
            if isinstance(tmap, dict):
                for pid, fps_s in tmap.items():
                    dis = str(dmap.get(pid, "0")).strip().lower() in ("1", "true")
                    try:
                        fps_i = int(str(fps_s).strip())
                    except ValueError:
                        continue
                    rhz = None
                    if pid in rmap_gs:
                        try:
                            rhz = int(str(rmap_gs[pid]).strip())
                        except ValueError:
                            pass
                    if not dis and fps_i > 0 and (pid, fps_i) not in seen:
                        seen.add((pid, fps_i))
                        caps.append({"profile_id": pid, "target_fps": fps_i, "refresh_hz": rhz})
            for pid, sub in gs.items():
                if not isinstance(sub, dict) or pid.lower() in ("apptargetframerate", "disableframelimit", "refreshrate"):
                    continue
                ci_sub = {sk.lower(): sv for sk, sv in sub.items()}
                if "apptargetframerate" in ci_sub:
                    dis = str(ci_sub.get("disableframelimit", "0")).strip().lower() in ("1", "true")
                    try:
                        fps_i = int(str(ci_sub["apptargetframerate"]).strip())
                    except ValueError:
                        continue
                    rhz = None
                    if "refreshrate" in ci_sub:
                        try:
                            rhz = int(str(ci_sub["refreshrate"]).strip())
                        except ValueError:
                            pass
                    if not dis and fps_i > 0 and (pid, fps_i) not in seen:
                        seen.add((pid, fps_i))
                        caps.append({"profile_id": pid, "target_fps": fps_i, "refresh_hz": rhz})
            i = next_i
            continue
        i += 1
    return caps


def parse_mangohud_fps_limits(text: str) -> list[int]:
    """Extract the active launch `fps_limit` value (first slot of last assignment) from a MangoHud config."""
    if not text:
        return []
    matches = list(re.finditer(r"(?im)^\s*fps_limit\s*=\s*([^\r\n#;]+)", text))
    if not matches:
        return []
    first_slot = matches[-1].group(1).split(",", 1)[0].strip().strip('"').strip("'")
    if re.fullmatch(r"\d+", first_slot):
        val = int(first_slot)
        return [val] if val > 0 else []
    return []


def extract_mangohud_configfiles_from_lo(lo: str) -> list[str]:
    """Extract `MANGOHUD_CONFIGFILE=<path>` (and Flatpak `--env=MANGOHUD_CONFIGFILE=<path>`) values from LaunchOptions."""
    if not lo or "MANGOHUD_CONFIGFILE=" not in lo:
        return []
    try:
        toks = shlex.split(lo, posix=True)
    except ValueError:
        toks = lo.split()
    paths: list[str] = []
    for tok in toks:
        if tok.startswith("MANGOHUD_CONFIGFILE="):
            p = tok.split("=", 1)[1].strip().strip('"').strip("'")
            if p:
                paths.append(p)
        elif tok.startswith("--env=MANGOHUD_CONFIGFILE="):
            p = tok.split("MANGOHUD_CONFIGFILE=", 1)[1].strip().strip('"').strip("'")
            if p:
                paths.append(p)
    return paths


def scan_mangohud_configs(
    home_dir: str | Path,
    cfg_refs: list[tuple[str, str] | str] | None,
    xdg_config_home: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Discover MangoHud config files containing an active positive launch `fps_limit`,
    tagging each entry with `scope` (`"active"` if global `MangoHud.conf` or referenced
    via `MANGOHUD_CONFIGFILE=`, else `"saved"` for unreferenced `*.conf` presets).
    """
    home_p = Path(home_dir)
    home_s = str(home_p)
    cfg_base = Path(xdg_config_home) if xdg_config_home else (home_p / ".config")
    mh_dir = cfg_base / "MangoHud"
    global_conf_abs = os.path.abspath(str(mh_dir / "MangoHud.conf"))

    def expand_cfg_path(raw_p: str) -> str:
        s = str(raw_p).strip().strip('"').strip("'")
        if s == "~":
            s = home_s
        elif s.startswith("~/") or s.startswith("~\\"):
            s = os.path.join(home_s, s[2:])
        s = s.replace("$HOME", home_s).replace("${HOME}", home_s)
        s = os.path.expanduser(s)
        return os.path.abspath(s)

    refs_by_path: dict[str, list[str]] = {}
    ref_candidates: list[str] = []
    for item in (cfg_refs or []):
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            raw_p, app_label = item[0], item[1]
        else:
            raw_p, app_label = str(item), "LaunchOptions"
        if not raw_p:
            continue
        abs_p = expand_cfg_path(str(raw_p))
        real_p = os.path.realpath(abs_p)
        if abs_p not in ref_candidates:
            ref_candidates.append(abs_p)
        for key_p in (abs_p, real_p):
            bucket = refs_by_path.setdefault(key_p, [])
            if app_label and str(app_label) not in bucket:
                bucket.append(str(app_label))

    candidates: list[tuple[str, str]] = []
    seen_files: set[str] = set()
    raw_cands = [global_conf_abs] + list(sorted(glob.glob(str(mh_dir / "*.conf")))) + ref_candidates
    for cand in raw_cands:
        abs_c = os.path.abspath(cand)
        if not os.path.isfile(abs_c):
            continue
        real_c = os.path.realpath(abs_c)
        if real_c in seen_files:
            continue
        seen_files.add(real_c)
        candidates.append((abs_c, real_c))

    results: list[dict[str, Any]] = []
    for abs_c, real_c in candidates:
        try:
            with open(abs_c, "rb") as fh:
                txt = fh.read(262144).decode("utf-8", errors="replace")
        except OSError:
            continue
        lims = parse_mangohud_fps_limits(txt)
        if not lims:
            continue
        is_global = (abs_c == global_conf_abs) or (
            os.path.isfile(global_conf_abs) and real_c == os.path.realpath(global_conf_abs)
        )
        refs: list[str] = []
        for key_p in (abs_c, real_c):
            for lbl in refs_by_path.get(key_p, []):
                if lbl not in refs:
                    refs.append(lbl)
        scope = "active" if (is_global or bool(refs)) else "saved"
        disp = abs_c
        norm_abs = abs_c.replace("\\", "/")
        norm_home = home_s.replace("\\", "/").rstrip("/")
        if norm_abs.startswith(norm_home + "/"):
            disp = "~/" + norm_abs[len(norm_home) + 1 :]
        results.append({
            "path": disp,
            "limits": lims,
            "scope": scope,
            "is_global": is_global,
            "referenced_by": refs,
        })
    return results


def is_optiscaler_verbose_logging(log_to_file: Any, log_level: Any) -> bool:
    """
    Return True when `OptiScaler.ini` has file logging enabled (`LogToFile=true`) at a
    verbose level (`0`=Trace, `1`=Debug, `2`=Info, `auto`, or empty). Levels `3` (Warning)
    and `4` (Error) are quiet and return False.
    """
    if str(log_to_file or "").strip().lower() != "true":
        return False
    raw_ll = str(log_level if log_level is not None else "").strip().lower()
    if raw_ll in ("", "auto", "trace", "debug", "info"):
        return True
    try:
        return int(raw_ll) <= 2
    except ValueError:
        return False


def _split_raw_shell_tokens(text: str) -> list[str] | None:
    """
    Split a POSIX shell string into raw whitespace-delimited words while preserving
    original quoting and backslash escapes verbatim. Returns `None` on unmatched
    quotes or a trailing dangling escape outside single quotes.
    """
    tokens: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        quote: str | None = None
        while i < n:
            ch = text[i]
            if quote == "'":
                if ch == "'":
                    quote = None
                i += 1
            elif quote == '"':
                if ch == "\\":
                    if i + 1 >= n:
                        return None
                    i += 2
                elif ch == '"':
                    quote = None
                    i += 1
                else:
                    i += 1
            else:
                if ch.isspace():
                    break
                if ch in ("'", '"'):
                    quote = ch
                    i += 1
                elif ch == "\\":
                    if i + 1 >= n:
                        return None
                    i += 2
                else:
                    i += 1
        if quote is not None:
            return None
        tokens.append(text[start:i])
    return tokens


def _unquote_tok(raw_tok: str) -> str:
    try:
        parts = shlex.split(raw_tok, posix=True)
        return parts[0] if parts else raw_tok
    except ValueError:
        return raw_tok.strip('"').strip("'")


def detect_env_after_wrapper(launch_options: str) -> tuple[str, list[str]] | None:
    """
    Detect `VAR=val` environment assignments placed AFTER a wrapper executable
    (`~/lsfg`, `mako-run`, `mangohud`, `gamescope`, `gamemoderun`) and before
    `%command%` without an intervening `env`, which causes exit-127 launch failures.
    """
    if not launch_options or "=" not in launch_options:
        return None
    raw_toks = _split_raw_shell_tokens(launch_options.strip())
    if not raw_toks:
        raw_toks = launch_options.split()

    seen_wrapper: str | None = None
    in_env_cmd = False
    env_opts_open = False
    env_expect_arg: str | None = None
    bad_vars: list[str] = []

    for rtok in raw_toks:
        tok = _unquote_tok(rtok)
        if tok == "%command%":
            break
        if in_env_cmd and env_expect_arg == "req":
            env_expect_arg = None
            continue
        if in_env_cmd and env_expect_arg == "sig":
            env_expect_arg = None
            if re.fullmatch(r"[A-Z0-9_,]+", tok):
                continue

        base = os.path.basename(tok.replace("\\", "/")).lower()
        if base == "env":
            in_env_cmd = True
            env_opts_open = True
            env_expect_arg = None
            continue

        if in_env_cmd and env_opts_open and tok.startswith("-"):
            if tok == "--":
                env_opts_open = False
                continue
            if tok == "-":
                continue
            if tok.startswith("--"):
                if "=" in tok:
                    continue
                if tok in _ENV_REQ_LONG_OPTS:
                    env_expect_arg = "req"
                elif tok in _ENV_OPT_SIG_LONG_OPTS:
                    env_expect_arg = "sig"
                continue
            for idx, ch in enumerate(tok[1:]):
                if ch in _ENV_SHORT_ARG_OPTS:
                    if idx == len(tok) - 2:
                        env_expect_arg = "req"
                    break
            continue

        if in_env_cmd and _ENV_ASSIGN_RE.match(tok):
            env_opts_open = False
            continue
        if not in_env_cmd and _ENV_ASSIGN_RE.match(rtok):
            if seen_wrapper is not None:
                bad_vars.append(rtok.split("=", 1)[0] + "=...")
            continue

        # Any non-assignment command token ends the `env [OPTION]... [NAME=VALUE]...` prefix
        in_env_cmd = False
        env_opts_open = False
        env_expect_arg = None
        if base in _KNOWN_LAUNCH_WRAPPERS and seen_wrapper is None:
            seen_wrapper = tok

    return (seen_wrapper, bad_vars) if (seen_wrapper and bad_vars) else None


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
        clean = re.sub(r"^(?:plugin-|render-)?v?", "", tag)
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

    # Battery health check
    bat = data.get("battery")
    if isinstance(bat, dict) and bat.get("present") and bat.get("health_pct") is not None:
        if float(bat["health_pct"]) < 80.0:
            add(
                "WARN",
                "Battery",
                f"Battery health is degraded at {bat['health_pct']}% of design capacity.",
                "Recalibrate or consider battery service if portable runtime drops sharply.",
            )

    # Kernel AMDGPU faults, MCE / undervolt crash audit & coredumps
    if "kernel_faults" in data:
        kf = data.get("kernel_faults") or {}
        cur_cnt = int(kf.get("current_boot_count") or 0)
        prev_cnt = int(kf.get("previous_boot_count") or 0)
        has_devcd = bool(kf.get("devcoredump_present"))
        cur_avail = bool(kf.get("current_boot_available", True))
        prev_avail = bool(kf.get("previous_boot_available", True))
        cur_err = str(kf.get("current_boot_error") or "").strip()

        if cur_cnt > 0:
            sample = (kf.get("current_boot_samples") or [""])[0]
            detail = f" (`{sample[:140]}`)" if sample else ""
            add(
                "ACTION",
                "GPU/Kernel Stability",
                f"Current boot has {cur_cnt} kernel AMDGPU/MCE fault(s){' + active DRM devcoredump' if has_devcd else ''}{detail} - indicates an unstable CPU/GPU undervolt or Vulkan layer/driver hang.",
                "Revert aggressive BIOS/Decky undervolt offsets and inspect `journalctl -k -b 0`.",
            )
        elif has_devcd:
            add(
                "ACTION",
                "GPU/Kernel Stability",
                "Active DRM GPU crash dump (`/sys/class/drm/.../devcoredump`) detected - indicates a recent AMDGPU reset or hang.",
                "Revert aggressive BIOS/Decky undervolt offsets and inspect `journalctl -k -b 0`.",
            )
        elif prev_cnt > 0:
            sample = (kf.get("previous_boot_samples") or [""])[0]
            detail = f" (`{sample[:140]}`)" if sample else ""
            add(
                "WARN",
                "GPU/Kernel Stability",
                f"Previous boot (`-b -1`) logged {prev_cnt} kernel AMDGPU/MCE fault(s){detail}.",
                "Monitor stability; reduce CPU/GPU undervolt if sudden reboots or freezes recur.",
            )
        elif cur_avail and prev_avail:
            add(
                "OK",
                "GPU/Kernel Stability",
                "Zero kernel AMDGPU faults, ring resets, or MCE hardware errors across current and previous boot.",
            )
        elif cur_avail:
            add(
                "OK",
                "GPU/Kernel Stability",
                "Zero kernel AMDGPU faults, ring resets, or MCE hardware errors on current boot (previous boot journal unavailable).",
            )
        else:
            reason_note = f" ({cur_err})" if cur_err else ""
            add(
                "INFO",
                "GPU/Kernel Stability",
                f"Kernel journal probe unavailable{reason_note}; could not verify boot-wide AMDGPU/MCE history (no active DRM devcoredump detected).",
            )

    if "coredumps_7d" in data:
        kf_cd = data.get("kernel_faults") or {}
        cd = data.get("coredumps_7d") or {}
        cd_cnt = int(cd.get("count") or 0)
        if cd_cnt > 0 and int(kf_cd.get("current_boot_count") or 0) == 0 and not bool(kf_cd.get("devcoredump_present")):
            exes = ", ".join(cd.get("recent_exes") or []) or "unknown"
            add("INFO", "Crash Dumps", f"{cd_cnt} user-space coredump(s) in the last 7 days (recent: {exes}).")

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

        mr = mako.get("mako_run")
        if isinstance(mr, dict):
            if mr.get("present") is False:
                add(
                    "WARN",
                    "MAKO",
                    "`~/.local/bin/mako-run` launch wrapper is missing while MAKO is installed.",
                    "Run `steamos-tune update` (or regenerate `~/.local/bin/mako-run` from MAKO Decky settings).",
                )
            elif mr.get("present"):
                older_sec = float(mr.get("older_by_sec") or 0.0)
                exp_fmt = mr.get("expected_wrapper_format")
                cur_fmt = mr.get("wrapper_format")
                fmt_drift = bool(exp_fmt and cur_fmt != exp_fmt)
                if older_sec > 60.0:
                    age_str = f"{round(older_sec / 86400.0, 1)}d" if older_sec >= 86400.0 else f"{int(older_sec)}s"
                    fmt_note = f", format `{cur_fmt or 'legacy'}` vs `{exp_fmt}`" if fmt_drift else (f", format `{cur_fmt}`" if cur_fmt else "")
                    mr_msg = f"`~/.local/bin/mako-run` is older than the installed MAKO plugin (`configuration.py` is newer by {age_str}{fmt_note})."
                elif fmt_drift:
                    mr_msg = f"`~/.local/bin/mako-run` wrapper format drifted (`{cur_fmt or 'legacy'}` vs expected `{exp_fmt}`)."
                else:
                    mr_msg = ""
                if mr_msg:
                    add(
                        "WARN",
                        "MAKO",
                        mr_msg,
                        "Regenerate `~/.local/bin/mako-run` from MAKO Decky settings so latest v5.8+ Anti-Lag & VRR wrapper updates apply.",
                    )

    # Hidden FPS cap & overlay traps (Steam QAM Gamescope caps, MangoHud fps_limit, mangoapp CPU burn)
    overlays = data.get("overlays") or {}
    gs_caps = overlays.get("gamescope_caps") or []
    if mako.get("installed") and gs_caps:
        low_gs = [c for c in gs_caps if 0 < int(c.get("target_fps") or 0) < hw.default_refresh_hz]
        if low_gs:
            preview = ", ".join(f"{str(c.get('profile_id'))[:8]}={c.get('target_fps')}fps" for c in low_gs[:4])
            more = f" (+{len(low_gs) - 4} more)" if len(low_gs) > 4 else ""
            add(
                "WARN",
                "Frame Pacing",
                f"Saved Steam QAM Gamescope FPS cap(s) below {hw.default_refresh_hz} Hz ({preview}{more}) - per-game QAM frame limits can halve MAKO 2x FG or drop panel refresh below native {hw.default_refresh_hz} Hz.",
                "In Steam Quick Access (...) -> Performance, set Frame Limit to Off / native Hz when using MAKO FG.",
            )

    for mhf in overlays.get("mangohud_fps_limits") or []:
        low_lims = [lim for lim in (mhf.get("limits") or []) if 0 < int(lim) < hw.default_refresh_hz]
        if not low_lims:
            continue
        lim_str = ",".join(str(x) for x in low_lims)
        mhp = mhf.get("path") or "MangoHud.conf"
        norm_mhp = str(mhp).replace("\\", "/")
        refs = [str(r) for r in (mhf.get("referenced_by") or []) if r]
        if "is_global" in mhf:
            is_glob = bool(mhf.get("is_global"))
        else:
            is_glob = norm_mhp == "~/.config/MangoHud/MangoHud.conf" or norm_mhp.endswith("/.config/MangoHud/MangoHud.conf")
        scope = mhf.get("scope")
        if scope not in ("active", "saved"):
            scope = "active" if (is_glob or refs) else "saved"
        if scope == "active":
            refs_preview = ", ".join(refs[:3]) + (f" (+{len(refs) - 3} more)" if len(refs) > 3 else "")
            if is_glob and refs_preview:
                who = f"Global MangoHud config `{mhp}` (referenced by {refs_preview})"
            elif is_glob:
                who = f"Global MangoHud config `{mhp}`"
            elif refs_preview:
                who = f"Active MangoHud config `{mhp}` (referenced by {refs_preview})"
            else:
                who = f"Active MangoHud config `{mhp}`"
            add(
                "WARN",
                "Overlay",
                f"{who} enforces `fps_limit={lim_str}` (below {hw.default_refresh_hz} Hz).",
                f"Set `fps_limit=0` in `{mhp}` so MangoHud does not throttle frame pacing.",
            )
        else:
            add(
                "INFO",
                "Overlay",
                f"Saved unreferenced MangoHud config `{mhp}` has `fps_limit={lim_str}` (below {hw.default_refresh_hz} Hz; not global and not referenced via `MANGOHUD_CONFIGFILE`).",
            )

    mangoapp_cpu = overlays.get("mangoapp_cpu_pct")
    if mangoapp_cpu is not None and float(mangoapp_cpu) >= 5.0:
        add(
            "WARN",
            "Overlay",
            f"Steam Performance Overlay (`mangoapp`) is burning {float(mangoapp_cpu):.1f}% CPU mid-session.",
            "Set Steam Quick Access (...) -> Performance Overlay Level to Off during normal gameplay.",
        )

    games_d = data.get("games", {})
    optis = [o for o in (games_d.get("optiscaler") or []) if "helixsr-scaler-backup" not in (o.get("path") or "").lower()]
    opti_orphans = games_d.get("optiscaler_orphans") or []
    if opti_orphans:
        add(
            "WARN",
            "OptiScaler",
            f"Orphaned OptiScaler file(s) in `~/Games/Heroic/` root: {', '.join(opti_orphans)}.",
            "Delete orphaned OptiScaler DLL/INI files from `~/Games/Heroic/` root (only install inside a specific game's executable directory).",
        )

    has_helixsr = bool(games_d.get("helixsr_manager_version"))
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

    if optis:
        verbose_optis = []
        watermark_optis = []
        for o in optis:
            if is_optiscaler_verbose_logging(o.get("log_to_file"), o.get("log_level")):
                verbose_optis.append(o["path"])
            if (o.get("watermark") or "").strip().lower() == "true":
                watermark_optis.append(o["path"])
        if verbose_optis or watermark_optis:
            issues = []
            if verbose_optis:
                issues.append(f"verbose disk logging (`LogToFile=true`, `LogLevel<=2` Trace/Debug/Info) in {', '.join(verbose_optis)}")
            if watermark_optis:
                issues.append(f"debug watermark (`Fsr4EnableWatermark=true`) in {', '.join(watermark_optis)}")
            add(
                "WARN",
                "OptiScaler",
                f"Active OptiScaler debug overhead: {'; '.join(issues)}.",
                "Set `LogToFile=false` (or `LogLevel=3` / `4` for Warning/Error only) and `Fsr4EnableWatermark=false` in OptiScaler.ini.",
            )

    launch_entries: list[tuple[str, str]] = [
        (g.get("name") or g.get("appid") or "Unknown Game", g.get("launch_options") or "")
        for g in (games_d.get("steam") or [])
    ] + [
        (f"{sc.get('name') or sc.get('appid') or 'Shortcut'} (shortcut)", sc.get("launch_options") or "")
        for sc in (games_d.get("shortcuts") or [])
    ]
    for g_name, lo in launch_entries:
        if not lo:
            continue
        env_after = detect_env_after_wrapper(lo)
        if env_after is not None:
            wrap_tok, bad_vars = env_after
            add(
                "ACTION",
                "Launch Options",
                f"`{g_name}` places env assignment(s) ({', '.join(bad_vars)}) AFTER wrapper `{wrap_tok}` (fails launch with exit 127).",
                f"Move `VAR=value` assignments BEFORE `{wrap_tok}` (e.g. `WINEDLLOVERRIDES=... ~/.local/bin/mako-run %command%`).",
            )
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


def _format_battery_summary(bat: dict[str, Any] | None) -> str | None:
    if not isinstance(bat, dict) or not bat.get("present"):
        return None
    cap = f"{bat['capacity_pct']}%" if bat.get("capacity_pct") is not None else "n/a"
    st = f" ({bat['status']})" if bat.get("status") else ""
    parts = [f"{cap}{st}"]
    if bat.get("health_pct") is not None:
        parts.append(f"Health: {bat['health_pct']}%")
    if bat.get("cycle_count"):
        parts.append(f"Cycles: {bat['cycle_count']}")
    return " | ".join(parts)


def _format_battery_markdown(bat: dict[str, Any] | None) -> str | None:
    if not isinstance(bat, dict) or not bat.get("present"):
        return None
    cap = f"{bat['capacity_pct']}%" if bat.get("capacity_pct") is not None else "n/a"
    st = f" ({bat['status']})" if bat.get("status") else ""
    parts = [f"- **Battery:** `{_md_esc(f'{cap}{st}')}`"]
    if bat.get("health_pct") is not None:
        parts.append(f"**Health:** `{_md_esc(bat['health_pct'])}%`")
    if bat.get("cycle_count"):
        parts.append(f"**Cycles:** `{_md_esc(bat['cycle_count'])}`")
    return " | ".join(parts)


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
        *([bat_md] if (bat_md := _format_battery_markdown(data.get("battery"))) else []),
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
        *([f"Battery  : {bat_t}"] if (bat_t := _format_battery_summary(data.get("battery"))) else []),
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
        help="Backup-first hardware-aware MAKO profile & per-game graphics optimizer (with --preset, --game, --rollback)",
    )
    _add_ssh_args(p_opt)
    p_opt.add_argument("--dry-run", action="store_true", help="Preview planned file optimizations without writing any changes")
    p_opt.add_argument(
        "--preset",
        choices=VALID_OPTIMIZE_PRESETS,
        default=DEFAULT_OPTIMIZE_PRESET,
        help=(
            f"Optimization preset for MAKO FG & per-game AAA configs "
            f"(default: {DEFAULT_OPTIMIZE_PRESET}; battery disables FG for lowest APU wattage)"
        ),
    )
    p_opt.add_argument(
        "--game",
        dest="game_filter",
        action="append",
        default=None,
        metavar="FILTER",
        help=(
            "Restrict optimizations to matching game(s) (repeatable or comma-separated "
            "case-insensitive name/alias, e.g. `--game cyberpunk` or `--game rdr2,witcher3,gow,tsushima,oblivion,gtav,sekiro`)"
        ),
    )
    p_opt.add_argument("--only", help=f"Comma-separated subset of targets: {','.join(VALID_OPTIMIZE_COMPONENTS)}")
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

    # 5. `live`
    p_live = sub.add_parser(
        "live",
        help="Read-only live telemetry HUD: Gamescope Hz/cap, active game runtime proof (NTSYNC, MAKO, FSR4), APU clocks/power, CPU hogs & bottleneck verdict",
    )
    _add_ssh_args(p_live)
    p_live.add_argument(
        "--sample",
        type=parse_sample_seconds,
        default=DEFAULT_SAMPLE_SEC,
        metavar="SECONDS",
        help=f"Sampling window for CPU/GPU/thread/hog telemetry, 0-30 seconds (default: {DEFAULT_SAMPLE_SEC}; 0 = instant snapshot)",
    )
    p_live.add_argument("--json", dest="as_json", action="store_true", help="Output live telemetry + verdict as JSON (secrets redacted)")
    p_live.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors (also honors NO_COLOR)")

    # 6. `clean`
    p_clean = sub.add_parser(
        "clean",
        help="Dry-run-first user-space storage & bloat cleaner (Trash, unused Protons, unused user Flatpaks, orphaned shadercache, Heroic orphans)",
    )
    _add_ssh_args(p_clean)
    clean_mode = p_clean.add_mutually_exclusive_group()
    clean_mode.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete/reclaim the planned items (without --apply, `clean` is strictly read-only dry-run)",
    )
    clean_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Explicitly run in read-only dry-run mode (already the default when --apply is omitted)",
    )
    p_clean.add_argument(
        "--only",
        help=f"Comma-separated subset of categories: {','.join(VALID_CLEAN_CATEGORIES)}",
    )
    p_clean.add_argument("--json", dest="as_json", action="store_true", help="Output storage clean plan or report as JSON")
    p_clean.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors (also honors NO_COLOR)")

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
        elif args.command == "optimize":
            if args.only:
                parse_optimize_only(args.only)
            args.preset = parse_optimize_preset(args.preset)
            args.game_filter = parse_game_filter(args.game_filter)
        elif args.command == "clean" and args.only:
            parse_clean_only(args.only)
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

    # Read-only live HUD uses its own lightweight collector (single SSH round trip)
    if cmd == "live":
        return run_live(
            host=args.host,
            key=args.key,
            known_hosts=args.known_hosts,
            port=args.port,
            timeout=args.timeout,
            batch_mode=args.batch,
            sample=args.sample,
            as_json=args.as_json,
            no_color=args.no_color,
        )

    # Dry-run-first user-space storage cleaner (single SSH round trip, zero sudo)
    if cmd == "clean":
        try:
            return run_clean(
                host=args.host,
                key=args.key,
                known_hosts=args.known_hosts,
                port=args.port,
                timeout=args.timeout,
                only=args.only,
                apply=bool(args.apply),
                batch_mode=args.batch,
                as_json=args.as_json,
                no_color=args.no_color,
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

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
                preset=args.preset,
                game_filter=args.game_filter,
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
