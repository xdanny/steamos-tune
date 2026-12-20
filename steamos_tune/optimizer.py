"""
Backup-first, hardware-aware game & MAKO profile optimizer (`steamos-tune optimize`).

Features:
  - Hardware-aware MAKO `conf.toml` tuning (`quality @ 1.0` -> `balanced @ 0.8` on
    15 W/30 W handhelds, `anti_lag = true`, `fg_motion_boost = "medium"` on heavy 3D
    profiles and `"off"` on 60-90 FPS titles) + `mako-cli validate` verification.
  - Anti-cheat-safe per-game graphics tuning across Steam libraries & Heroic:
      * Red Dead Redemption 2 (`system.xml`: `asyncComputeEnabled`, `transferQueuesEnabled`, `tripleBuffered`)
      * Sekiro (`GraphicsConfig.xml`: preserves BOM-less UTF-16LE!)
      * Ghost of Tsushima (`pfx/user.reg`: 8-digit hex `dword:`, refuses if `wineserver` is active)
      * The Witcher 3 (`dx12user.settings`: disables RT/HairWorks/VSync/MotionBlur on handhelds)
      * Oblivion Remastered (UE5 `Engine.ini` `[SystemSettings]`: PSO precaching, disable HW Lumen RT)
      * God of War (`settings.ini`: `LatencyStats=Off` on AMD, `Vsync=Off`, `TripleBuffering=Off`)
      * Nine Sols (`pfx/user.reg`: Unity VSync `dword:00000000`, refuses if `wineserver` is active)
  - Steam `localconfig.vdf` launch option hygiene (strips stale `~/lsfg`, `DISABLE_LSFG`, `-benchmark`
    only when Steam is cleanly stopped).
  - Full snapshot backup & `--list-backups` / `--rollback <backup-id>` under
    `~/.local/share/steamos-tune/backups/<backup-id>/manifest.json`.

Note: Intentionally avoids runtime relative imports so this module executes both locally
and directly over SSH (`python3 - --remote-json ...`) with zero external dependencies.
"""

from __future__ import annotations

from dataclasses import asdict
import datetime as _dt
import glob
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .hardware import HardwareProfile

VALID_OPTIMIZE_COMPONENTS = (
    "mako-profiles",
    "games",
    "launch-options",
    "heroic",
    "optiscaler-logs",
)
OPTIMIZE_CATEGORIES = VALID_OPTIMIZE_COMPONENTS

ANTICHEAT_MARKERS = (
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

HEAVY_3D_PROFILE_HINTS = (
    "cyberpunk",
    "cp2077",
    "red dead",
    "rdr2",
    "witcher",
    "god of war",
    "gow",
    "ghost of tsushima",
    "tsushima",
    "oblivion",
    "alan wake",
    "baldur",
    "bg3",
    "starfield",
    "hogwarts",
    "elden ring",
    "wukong",
    "black myth",
    "horizon",
    "stalker",
    "indiana jones",
    "silent hill",
    "monster hunter",
    "dragon's dogma",
    "final fantasy",
    "gtav",
    "gta v",
    "returnal",
    "ratchet",
    "spider-man",
    "last of us",
)

LIGHT_60_90_PROFILE_HINTS = (
    "nine sols",
    "ninesols",
    "hollow knight",
    "silksong",
    "hades",
    "dead cells",
    "celeste",
    "balatro",
    "stardew",
    "slay the spire",
    "ori",
    "cuphead",
    "dave the diver",
    "vampire survivors",
    "animal well",
    "blasphemous",
    "ender lilies",
    "sekiro",
)


def _hw_attr(hw: Any, key: str, default: Any = None) -> Any:
    if isinstance(hw, dict):
        return hw.get(key, default)
    return getattr(hw, key, default)


def _is_handheld_or_low_tdp_apu(hw: Any) -> bool:
    """Return True for handhelds or <=20 W shared-TDP APUs (protects desktop dGPUs from preset downgrades)."""
    if bool(_hw_attr(hw, "is_handheld", False)) or _hw_attr(hw, "form_factor") == "handheld":
        return True
    tdp = _hw_attr(hw, "shared_apu_tdp_w")
    return isinstance(tdp, (int, float)) and tdp <= 20


def parse_optimize_only(only: str | None) -> set[str]:
    """Parse and validate `--only mako-profiles,games,launch-options`."""
    if not only or not only.strip():
        return set(VALID_OPTIMIZE_COMPONENTS)
    items = {tok.strip().lower() for tok in only.split(",") if tok.strip()}
    unknown = sorted(items - set(VALID_OPTIMIZE_COMPONENTS))
    if unknown:
        raise ValueError(
            f"Unknown `--only` target(s): {', '.join(unknown)}. "
            f"Valid targets: {', '.join(VALID_OPTIMIZE_COMPONENTS)}"
        )
    if not items:
        raise ValueError(f"`--only` must name at least one of: {', '.join(VALID_OPTIMIZE_COMPONENTS)}")
    return items


def is_anticheat_path(path: str | os.PathLike[str]) -> bool:
    low = str(path).replace("\\", "/").lower()
    return any(tok in low for tok in ANTICHEAT_MARKERS)


# ---------------------------------------------------------------------------
# Pure deterministic file transformers (used both locally in tests & remotely)
# ---------------------------------------------------------------------------

def _classify_profile_motion_boost(profile_blob: str) -> str | None:
    low = profile_blob.lower()
    if any(k in low for k in LIGHT_60_90_PROFILE_HINTS):
        return "off"
    if any(k in low for k in HEAVY_3D_PROFILE_HINTS):
        return "medium"
    return None


def tune_mako_conf_toml(text: str, hw: Any) -> tuple[str, list[str]]:
    """Tune MAKO `conf.toml` profiles according to HardwareProfile policy."""
    eol = "\r\n" if "\r\n" in text else "\n"
    norm = text.replace("\r\n", "\n")
    parts = re.split(r"(?m)(?=^\[\[profile\]\]\s*$)", norm)
    if len(parts) <= 1:
        return text, []

    flag_heavy = bool(_hw_attr(hw, "flag_quality_flow1_heavy", False))
    rec_mode = str(_hw_attr(hw, "recommended_mako_mode", "balanced"))
    rec_flow = _hw_attr(hw, "recommended_flow_scale", 0.8)

    changes: list[str] = []
    rebuilt = [parts[0]]

    for blk in parts[1:]:
        m_name = re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"', blk)
        m_act = re.search(r'(?m)^\s*active_in\s*=\s*(.+)$', blk)
        pname = m_name.group(1) if m_name else "<unnamed>"
        pblob = f"{pname} {m_act.group(1) if m_act else ''}"

        m_mode = re.search(r'(?m)^(\s*mako_fg_mode\s*=\s*)"([^"]+)"(.*)$', blk)
        m_flow = re.search(r'(?m)^(\s*flow_scale\s*=\s*)([0-9.]+)(.*)$', blk)
        cur_mode = m_mode.group(2).strip().lower() if m_mode else ""
        cur_flow = m_flow.group(2).strip() if m_flow else ""

        if flag_heavy and cur_mode == "quality" and cur_flow in ("1.0", "1"):
            blk = re.sub(
                r'(?m)^(\s*mako_fg_mode\s*=\s*)"[^"]+"(.*)$',
                rf'\1"{rec_mode}"\2',
                blk,
                count=1,
            )
            blk = re.sub(
                r'(?m)^(\s*flow_scale\s*=\s*)[0-9.]+(.*)$',
                rf"\g<1>{rec_flow}\2",
                blk,
                count=1,
            )
            changes.append(f"MAKO profile `{pname}`: `quality @ {cur_flow}` -> `{rec_mode} @ {rec_flow}`")

        # Ensure anti_lag = true
        m_al = re.search(r"(?m)^(\s*anti_lag\s*=\s*)(true|false)(.*)$", blk, re.I)
        if m_al:
            if m_al.group(2).lower() == "false":
                blk = re.sub(r"(?m)^(\s*anti_lag\s*=\s*)false(.*)$", r"\1true\2", blk, count=1, flags=re.I)
                changes.append(f"MAKO profile `{pname}`: `anti_lag = false` -> `true`")
        else:
            blk = blk.rstrip("\n") + "\nanti_lag = true\n"
            changes.append(f"MAKO profile `{pname}`: added `anti_lag = true`")

        # Hardware-aware fg_motion_boost on handhelds
        if flag_heavy:
            desired_mb = _classify_profile_motion_boost(pblob)
            if desired_mb is not None:
                m_mb = re.search(r'(?m)^(\s*fg_motion_boost\s*=\s*)"([^"]+)"(.*)$', blk)
                if m_mb:
                    if m_mb.group(2).lower() != desired_mb:
                        old_mb = m_mb.group(2)
                        blk = re.sub(
                            r'(?m)^(\s*fg_motion_boost\s*=\s*)"[^"]+"(.*)$',
                            rf'\1"{desired_mb}"\2',
                            blk,
                            count=1,
                        )
                        changes.append(f"MAKO profile `{pname}`: `fg_motion_boost` `{old_mb}` -> `{desired_mb}`")
                else:
                    blk = blk.rstrip("\n") + f'\nfg_motion_boost = "{desired_mb}"\n'
                    changes.append(f'MAKO profile `{pname}`: set `fg_motion_boost = "{desired_mb}"`')

        rebuilt.append(blk)

    new_norm = "".join(rebuilt)
    if not changes:
        return text, []
    return (new_norm.replace("\n", "\r\n") if eol == "\r\n" else new_norm), changes


def tune_rdr2_system_xml(text: str, hw: Any) -> tuple[str, list[str]]:
    """Tune Red Dead Redemption 2 `system.xml` for AMD DX12 async compute & frame pacing."""
    changes: list[str] = []
    out = text
    targets: list[tuple[str, str]] = [("tripleBuffered", "false")]
    if _hw_attr(hw, "gpu_vendor") == "amd":
        targets = [
            ("asyncComputeEnabled", "true"),
            ("transferQueuesEnabled", "true"),
            ("tripleBuffered", "false"),
        ]
    for tag, desired in targets:
        pat = re.compile(rf'(<{tag}\s+value=")([^"]+)(")', re.I)
        m = pat.search(out)
        if m and m.group(2).lower() != desired:
            old_v = m.group(2)
            out = pat.sub(rf"\g<1>{desired}\3", out, count=1)
            changes.append(f"RDR2 `{tag}`: `{old_v}` -> `{desired}`")
    return (out if changes else text), changes


def _detect_xml_encoding(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe"):
        return "utf-16-le-bom"
    if raw.startswith(b"\xfe\xff"):
        return "utf-16-be-bom"
    if b"\x00" in raw[:64]:
        return "utf-16-le-nobom"
    return "utf-8"


def _decode_encoded_xml(raw: bytes, enc: str) -> str:
    if enc == "utf-16-le-bom":
        return raw[2:].decode("utf-16-le", errors="ignore")
    if enc == "utf-16-be-bom":
        return raw[2:].decode("utf-16-be", errors="ignore")
    if enc == "utf-16-le-nobom":
        return raw.decode("utf-16-le", errors="ignore")
    return raw.decode("utf-8", errors="surrogateescape")


def _encode_encoded_xml(text: str, enc: str) -> bytes:
    if enc == "utf-16-le-bom":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if enc == "utf-16-be-bom":
        return b"\xfe\xff" + text.encode("utf-16-be")
    if enc == "utf-16-le-nobom":
        return text.encode("utf-16-le")
    return text.encode("utf-8", errors="surrogateescape")


def tune_sekiro_graphics_xml_bytes(raw: bytes, hw: Any) -> tuple[bytes, list[str]]:
    """Tune Sekiro `GraphicsConfig.xml` while strictly preserving BOM-less UTF-16LE encoding."""
    if not _hw_attr(hw, "flag_high_presets_in_heavy_games", False):
        return raw, []
    enc = _detect_xml_encoding(raw)
    text = _decode_encoded_xml(raw, enc)
    out = text
    changes: list[str] = []

    rules = [
        ("SSAO", {"HIGH", "MAX"}, "MEDIUM"),
        ("ShadowQuality", {"HIGH", "MAX"}, "MEDIUM"),
        ("VolumetricEffectQuality", {"HIGH", "MAX", "MEDIUM"}, "LOW"),
        ("MotionBlur", {"HIGH", "MAX", "MEDIUM", "LOW", "ON"}, "OFF"),
    ]
    for tag, bad_vals, target in rules:
        pat = re.compile(rf"(<{tag}>)([^<]+)(</{tag}>)")
        m = pat.search(out)
        if m and m.group(2).strip().upper() in bad_vals:
            old_v = m.group(2).strip()
            out = pat.sub(rf"\g<1>{target}\3", out, count=1)
            changes.append(f"Sekiro `{tag}`: `{old_v}` -> `{target}`")

    if not changes:
        return raw, []
    return _encode_encoded_xml(out, enc), changes


def tune_witcher3_dx12_settings(text: str, hw: Any) -> tuple[str, list[str]]:
    """Tune The Witcher 3 `dx12user.settings` according to HardwareProfile (and clear hidden LimitFPS caps)."""
    out = text
    changes: list[str] = []
    desired_pairs: list[tuple[str, set[str] | None, str]] = [("LimitFPS", None, "0")]
    if _hw_attr(hw, "flag_ray_tracing", False):
        desired_pairs.append(("EnableRT", {"true", "1"}, "false"))
    if _hw_attr(hw, "flag_high_presets_in_heavy_games", False):
        desired_pairs.extend([
            ("HairWorksLevel", {"1", "2", "3"}, "0"),
            ("VSync", {"true", "1"}, "false"),
            ("MotionBlurIntensity", None, "0"),
        ])

    for key, trigger_set, desired in desired_pairs:
        pat = re.compile(rf"(?m)^({re.escape(key)}=)([^\r\n]+)")
        m = pat.search(out)
        if not m:
            continue
        cur = m.group(2).strip()
        should_change = (cur.lower() in trigger_set) if trigger_set is not None else (cur not in ("0", "0.0", "0.00"))
        if should_change and cur != desired:
            out = pat.sub(rf"\g<1>{desired}", out, count=1)
            changes.append(f"Witcher 3 `{key}`: `{cur}` -> `{desired}`")

    return (out if changes else text), changes


def tune_oblivion_engine_ini(text: str, hw: Any) -> tuple[str, list[str]]:
    """Tune Oblivion Remastered UE5 `Engine.ini` `[SystemSettings]`."""
    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n") or not text
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if text.endswith("\n") and lines and lines[-1] == "":
        lines.pop()

    desired: list[tuple[str, str]] = [
        ("r.PSOPrecaching", "1"),
        ("r.CreateShadersOnLoad", "1"),
        ("r.MotionBlurQuality", "0"),
        ("r.Tonemapper.GrainQuantization", "0"),
    ]
    if _hw_attr(hw, "flag_ray_tracing", False):
        desired.append(("r.Lumen.HardwareRayTracing", "0"))
    if _hw_attr(hw, "flag_high_presets_in_heavy_games", False):
        desired.append(("r.VolumetricFog.GridPixelSize", "16"))

    desired_map = dict(desired)
    seen_keys: set[str] = set()
    changes: list[str] = []

    sec = ""
    sys_sec_start: int | None = None
    sys_sec_end: int | None = None
    out: list[str] = []

    for idx, ln in enumerate(lines):
        m_sec = re.match(r"^\s*\[([^\]]+)\]\s*$", ln)
        if m_sec:
            if sec == "systemsettings" and sys_sec_end is None:
                sys_sec_end = len(out)
            sec = m_sec.group(1).strip().lower()
            if sec == "systemsettings" and sys_sec_start is None:
                sys_sec_start = len(out)
            out.append(ln)
            continue

        if sec == "systemsettings" and "=" in ln and not ln.lstrip().startswith((";", "#")):
            k_raw, v_raw = ln.split("=", 1)
            k = k_raw.strip()
            for dk, dv in desired:
                if k.lower() == dk.lower():
                    seen_keys.add(dk.lower())
                    if v_raw.strip() != dv:
                        out.append(f"{dk}={dv}")
                        changes.append(f"Oblivion Engine.ini `{dk}`: `{v_raw.strip()}` -> `{dv}`")
                    else:
                        out.append(ln)
                    break
            else:
                out.append(ln)
        else:
            out.append(ln)

    if sec == "systemsettings" and sys_sec_end is None:
        sys_sec_end = len(out)

    missing = [(dk, dv) for dk, dv in desired if dk.lower() not in seen_keys]
    if missing:
        add_lines = [f"{dk}={dv}" for dk, dv in missing]
        for dk, dv in missing:
            changes.append(f"Oblivion Engine.ini `{dk}`: set `{dv}`")
        if sys_sec_start is not None:
            insert_at = sys_sec_end if sys_sec_end is not None else len(out)
            while insert_at > sys_sec_start + 1 and not out[insert_at - 1].strip():
                insert_at -= 1
            out[insert_at:insert_at] = add_lines
        else:
            if out and out[-1].strip():
                out.append("")
            out.append("[SystemSettings]")
            out.extend(add_lines)

    if not changes:
        return text, []
    rendered = eol.join(out) + (eol if had_nl else "")
    return rendered, changes


_OBLIVION_GUS_SECTIONS = (
    "/script/altar.altargameusersetting",
    "/script/engine.gameusersettings",
)


def tune_oblivion_game_user_settings_ini(text: str, hw: Any) -> tuple[str, list[str]]:
    """Clear hidden in-game FPS cap and double V-Sync in Oblivion Remastered `GameUserSettings.ini`."""
    del hw
    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n") or not text
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if text.endswith("\n") and lines and lines[-1] == "":
        lines.pop()

    seen_frl = False
    seen_vsync = False
    changes: list[str] = []
    sec = ""
    sec_bounds: dict[str, tuple[int, int]] = {}
    cur_sec_start: int | None = None
    out: list[str] = []

    for ln in lines:
        m_sec = re.match(r"^\s*\[([^\]]+)\]\s*$", ln)
        if m_sec:
            if sec in _OBLIVION_GUS_SECTIONS and cur_sec_start is not None:
                sec_bounds[sec] = (cur_sec_start, len(out))
            sec = m_sec.group(1).strip().lower()
            cur_sec_start = len(out) if sec in _OBLIVION_GUS_SECTIONS else None
            out.append(ln)
            continue

        if sec in _OBLIVION_GUS_SECTIONS and "=" in ln and not ln.lstrip().startswith((";", "#")):
            k_raw, v_raw = ln.split("=", 1)
            k = k_raw.strip()
            v = v_raw.strip()
            if k.lower() == "frameratelimit":
                seen_frl = True
                try:
                    is_zero = float(v) == 0.0
                except ValueError:
                    is_zero = False
                if not is_zero:
                    out.append("FrameRateLimit=0.000000")
                    changes.append(f"Oblivion GameUserSettings.ini `FrameRateLimit`: `{v}` -> `0.000000`")
                else:
                    out.append(ln)
                continue
            if k.lower() == "busevsync":
                seen_vsync = True
                if v.lower() != "false":
                    out.append("bUseVSync=False")
                    changes.append(f"Oblivion GameUserSettings.ini `bUseVSync`: `{v}` -> `False`")
                else:
                    out.append(ln)
                continue
        out.append(ln)

    if sec in _OBLIVION_GUS_SECTIONS and cur_sec_start is not None:
        sec_bounds[sec] = (cur_sec_start, len(out))

    missing: list[tuple[str, str]] = []
    if not seen_vsync:
        missing.append(("bUseVSync", "False"))
    if not seen_frl:
        missing.append(("FrameRateLimit", "0.000000"))

    if missing:
        add_lines = [f"{dk}={dv}" for dk, dv in missing]
        for dk, dv in missing:
            changes.append(f"Oblivion GameUserSettings.ini `{dk}`: set `{dv}`")
        target_sec = next((s for s in _OBLIVION_GUS_SECTIONS if s in sec_bounds), None)
        if target_sec is not None:
            s_start, s_end = sec_bounds[target_sec]
            insert_at = s_end
            while insert_at > s_start + 1 and not out[insert_at - 1].strip():
                insert_at -= 1
            out[insert_at:insert_at] = add_lines
        else:
            if out and out[-1].strip():
                out.append("")
            out.append("[/Script/Altar.AltarGameUserSetting]")
            out.extend(add_lines)

    if not changes:
        return text, []
    return eol.join(out) + (eol if had_nl else ""), changes


def tune_gow_settings_ini(text: str, hw: Any) -> tuple[str, list[str]]:
    """Tune God of War `settings.ini` (disable NVIDIA LatencyStats on AMD + double VSync + hidden FPSLimit)."""
    out = text
    changes: list[str] = []
    rules: list[tuple[str, str]] = [("Vsync", "Off"), ("TripleBuffering", "Off"), ("FPSLimit", "Off")]
    if _hw_attr(hw, "gpu_vendor") != "nvidia":
        rules.insert(0, ("LatencyStats", "Off"))
    for key, target in rules:
        pat = re.compile(rf"(?im)^({re.escape(key)}=)([^\s;\r\n]+)")
        m = pat.search(out)
        if m and m.group(2).strip().lower() != target.lower():
            old_v = m.group(2).strip()
            out = pat.sub(rf"\g<1>{target}", out, count=1)
            changes.append(f"God of War `{key}`: `{old_v}` -> `{target}`")
    return (out if changes else text), changes


def tune_got_user_reg(text: str, hw: Any) -> tuple[str, list[str]]:
    """
    Tune Ghost of Tsushima Wine `user.reg` (`Graphics` key) while strictly
    preserving 8-digit lowercase hex `dword:00000000` formatting.
    """
    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if had_nl and lines and lines[-1] == "":
        lines.pop()

    desired: dict[str, int] = {
        "VSync": 0,
        "FrameGen": 0,
        "DLSSG": 0,
        "MotionBlurScale": 0,
        "FilmGrainStrength": 0,
    }
    if _hw_attr(hw, "gpu_vendor") == "amd":
        desired["AsyncCompute"] = 1
    if _hw_attr(hw, "flag_high_presets_in_heavy_games", False):
        desired["ShadowQuality"] = 0
        desired["VolumetricFogQuality"] = 0

    in_got_gfx = False
    changes: list[str] = []
    out: list[str] = []

    for ln in lines:
        if ln.startswith("["):
            low = ln.lower()
            in_got_gfx = ("sucker punch" in low or "ghost of tsushima" in low) and "\\graphics]" in low
            out.append(ln)
            continue
        if in_got_gfx:
            m = re.match(r'^"([^"]+)"=dword:([0-9a-fA-F]{8})\s*$', ln)
            if m and m.group(1) in desired:
                k = m.group(1)
                cur_val = int(m.group(2), 16)
                tgt_val = desired[k]
                # For ShadowQuality / VolumetricFogQuality only clamp presets > 1
                if k in ("ShadowQuality", "VolumetricFogQuality") and cur_val <= 1:
                    out.append(ln)
                    continue
                if cur_val != tgt_val:
                    out.append(f'"{k}"=dword:{tgt_val:08x}')
                    changes.append(f"Ghost of Tsushima `{k}`: `dword:{m.group(2).lower()}` -> `dword:{tgt_val:08x}`")
                    continue
        out.append(ln)

    if not changes:
        return text, []
    return eol.join(out) + (eol if had_nl else ""), changes


def tune_ninesols_user_reg(text: str, hw: Any) -> tuple[str, list[str]]:
    """Disable double V-Sync in Nine Sols Wine `user.reg` (`dword:00000000`)."""
    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if had_nl and lines and lines[-1] == "":
        lines.pop()

    in_ninesols = False
    changes: list[str] = []
    out: list[str] = []

    for ln in lines:
        if ln.startswith("["):
            low = ln.lower()
            in_ninesols = "redcandlegames" in low and "ninesols" in low
            out.append(ln)
            continue
        if in_ninesols:
            m = re.match(r'^"(\[pref\]\s*Vsync[^"]*)"=dword:([0-9a-fA-F]{8})\s*$', ln, re.I)
            if m and int(m.group(2), 16) != 0:
                k = m.group(1)
                out.append(f'"{k}"=dword:00000000')
                changes.append(f"Nine Sols `{k}`: `dword:{m.group(2).lower()}` -> `dword:00000000`")
                continue
        out.append(ln)

    if not changes:
        return text, []
    return eol.join(out) + (eol if had_nl else ""), changes


_CYBERPUNK_HANDHELD_TARGETS: tuple[tuple[str, Any, int | None], ...] = (
    ("FSR4", "Balanced", 3),
    ("Anisotropy", 8, None),
    ("ShadowMeshQuality", "Low", None),
    ("VolumetricCloudsQuality", "Off", None),
    ("MaxDynamicDecals", "Low", None),
    ("ScreenSpaceReflectionsQuality", "Off", None),
    ("SubsurfaceScatteringQuality", "Low", None),
    ("MirrorQuality", "Low", None),
    ("LODPreset", "Low", None),
    ("MotionBlur", "Off", None),
    ("HDDMode2", "Off", None),
    ("RyzenSMTUtilization", "On", None),
    ("FSR_AntiLag2Mode", "Disabled", None),
)


def _detect_json_indent(text: str, default: int = 4) -> int:
    for ln in text.splitlines():
        m = re.match(r"^( +)\"", ln)
        if m:
            width = len(m.group(1))
            if width in (2, 4):
                return width
            break
    return default


def tune_cyberpunk_user_settings_json(text: str, hw: Any) -> tuple[str, list[str]]:
    """
    Tune Cyberpunk 2077 `UserSettings.json` for handhelds / <=20 W shared-TDP APUs,
    synchronizing both `value` and `index` (`values.index(want)`, or `index=3` for dynamic `FSR4`).
    Leaves desktop / high-TDP dGPU rigs untouched.
    """
    if not _is_handheld_or_low_tdp_apu(hw):
        return text, []
    try:
        doc = json.loads(text)
    except ValueError:
        return text, []
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        return text, []

    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n")
    indent = _detect_json_indent(text, default=4)
    target_map = {name: (want, fb_idx) for name, want, fb_idx in _CYBERPUNK_HANDHELD_TARGETS}
    changes: list[str] = []

    for grp in doc["data"]:
        if not isinstance(grp, dict) or not isinstance(grp.get("options"), list):
            continue
        for opt in grp["options"]:
            if not isinstance(opt, dict):
                continue
            name = opt.get("name")
            if name not in target_map:
                continue
            want_val, fallback_idx = target_map[name]
            vals = opt.get("values")
            if isinstance(vals, list) and vals:
                matched_idx: int | None = None
                for i, item in enumerate(vals):
                    if item == want_val and type(item) is type(want_val):
                        matched_idx = i
                        break
                if matched_idx is None:
                    for i, item in enumerate(vals):
                        if str(item).lower() == str(want_val).lower():
                            matched_idx = i
                            break
                if matched_idx is None:
                    continue
                desired_val = vals[matched_idx]
                desired_idx: int | None = matched_idx
            else:
                desired_val = want_val
                desired_idx = fallback_idx

            cur_val = opt.get("value")
            cur_idx = opt.get("index")
            val_diff = (cur_val != desired_val) or (type(cur_val) is not type(desired_val))
            idx_diff = (desired_idx is not None) and (cur_idx != desired_idx)
            if val_diff or idx_diff:
                opt["value"] = desired_val
                if desired_idx is not None:
                    opt["index"] = desired_idx
                    changes.append(
                        f"Cyberpunk 2077 `{name}`: `{cur_val}` (idx {cur_idx}) -> `{desired_val}` (idx {desired_idx})"
                    )
                else:
                    changes.append(f"Cyberpunk 2077 `{name}`: `{cur_val}` -> `{desired_val}`")

    if not changes:
        return text, []
    rendered = json.dumps(doc, indent=indent)
    if eol == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    if had_nl:
        rendered += eol
    return rendered, changes


_KNOWN_LAUNCH_WRAPPERS = frozenset({"lsfg", "mako-run", "mangohud", "gamescope", "gamemoderun"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ENV_SHORT_ARG_OPTS = frozenset({"a", "u", "C", "S"})
_ENV_REQ_LONG_OPTS = frozenset({"--unset", "--chdir", "--split-string", "--argv0"})
_ENV_OPT_SIG_LONG_OPTS = frozenset({"--default-signal", "--ignore-signal", "--block-signal"})
_GAMESCOPE_ARG_OPTS = frozenset({
    "-W", "-H", "-w", "-h", "-r", "-o", "-m", "-S", "-F", "-O", "-s", "-g", "-T",
    "--nested-width", "--nested-height", "--output-width", "--output-height",
    "--nested-refresh", "--nested-unfocused-refresh", "--max-scale", "--scaler",
    "--filter", "--sharpness", "--fsr-sharpness", "--prefer-output", "--cursor",
    "--cursor-hotspot", "--cursor-scale-height", "--stats-path", "--PID",
    "--prefer-vk-device", "--orientation", "--display-index", "--reshade-effect",
    "--reshade-technique-idx",
})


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


def tune_heroic_game_config_json(text: str) -> tuple[str, list[str]]:
    """Disable `verboseLogs` and strip leftover `-benchmark` / `--launcher-skip` flags in Heroic `GamesConfig/*.json`."""
    try:
        doc = json.loads(text)
    except ValueError:
        return text, []
    if not isinstance(doc, dict):
        return text, []

    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n")
    indent = _detect_json_indent(text, default=2)
    changes: list[str] = []

    entries: list[tuple[str, dict[str, Any]]] = []
    for k, v in doc.items():
        if isinstance(v, dict) and any(
            fld in v for fld in ("wineVersion", "verboseLogs", "launcherArgs", "targetExe", "winePrefix")
        ):
            label = os.path.basename(str(v.get("targetExe") or v.get("winePrefix") or k).rstrip("/\\")) or str(k)
            entries.append((label, v))
    if not entries and any(fld in doc for fld in ("wineVersion", "verboseLogs", "launcherArgs")):
        entries.append(("game", doc))

    for label, entry in entries:
        if entry.get("verboseLogs") is True:
            entry["verboseLogs"] = False
            changes.append(f"Heroic `{label}`: `verboseLogs` `true` -> `false`")
        la = entry.get("launcherArgs")
        if isinstance(la, str) and la.strip():
            la_toks = _split_raw_shell_tokens(la.strip())
            if la_toks:
                kept: list[str] = []
                removed: list[str] = []
                for rtok in la_toks:
                    utok = _unquote_tok(rtok)
                    if utok in ("-benchmark", "--launcher-skip"):
                        removed.append(utok)
                    else:
                        kept.append(rtok)
                if removed:
                    entry["launcherArgs"] = " ".join(kept)
                    changes.append(f"Heroic `{label}`: `launcherArgs` removed `{', '.join(removed)}`")

    if not changes:
        return text, []
    rendered = json.dumps(doc, indent=indent)
    if eol == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    if had_nl:
        rendered += eol
    return rendered, changes


def _is_verbose_optiscaler_loglevel(val: str) -> bool:
    low = val.strip().lower()
    if low in ("0", "1", "2", "auto", "trace", "debug", "info"):
        return True
    try:
        return int(low) <= 2
    except ValueError:
        return False


def tune_optiscaler_ini_hygiene_bytes(raw: bytes) -> tuple[bytes, list[str]]:
    """
    Quiet verbose disk logging and debug watermark in active `OptiScaler.ini` files:
      - When `LogToFile=true` or `LogLevel` is `0`/`1`/`2`/`auto`, sets `LogToFile=false`
        and `LogLevel=3` (Warning-only -- NEVER `LogLevel=0`!).
      - Sets `Fsr4EnableWatermark=false` if `true`.
      - Strictly preserves original CRLF vs LF line endings.
    """
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8", errors="surrogateescape")
    had_nl = text.endswith("\n")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if had_nl and lines and lines[-1] == "":
        lines.pop()

    # First pass: inspect current LogToFile / LogLevel / Fsr4EnableWatermark values
    cur_ltf: str | None = None
    cur_ll: str | None = None
    for ln in lines:
        s = ln.lstrip()
        if not s or s.startswith((";", "#", "[")):
            continue
        m = re.match(r"^([A-Za-z0-9_]+)\s*=\s*([^\r\n;#]*)", s)
        if not m:
            continue
        key_low, val = m.group(1).lower(), m.group(2).strip()
        if key_low == "logfile" or key_low == "logtofile":
            if key_low == "logtofile":
                cur_ltf = val
        elif key_low == "loglevel":
            cur_ll = val

    needs_log_hygiene = (cur_ltf is not None and cur_ltf.lower() == "true") or (
        cur_ll is not None and _is_verbose_optiscaler_loglevel(cur_ll)
    )

    changes: list[str] = []
    out: list[str] = []
    for ln in lines:
        m = re.match(r"^(\s*)(LogToFile|LogLevel|Fsr4EnableWatermark)(\s*=\s*)([^\r\n;#]*)(.*)$", ln, re.I)
        if not m:
            out.append(ln)
            continue
        lead, key_raw, eq, val_raw, comment = m.groups()
        key_low = key_raw.lower()
        cur_v = val_raw.strip()
        if key_low == "logtofile" and needs_log_hygiene and cur_v.lower() != "false":
            trail = (" " + comment.lstrip()) if comment.strip() else ""
            out.append(f"{lead}LogToFile{eq}false{trail}")
            changes.append(f"OptiScaler `LogToFile`: `{cur_v}` -> `false`")
            continue
        if key_low == "loglevel" and needs_log_hygiene and _is_verbose_optiscaler_loglevel(cur_v):
            trail = (" " + comment.lstrip()) if comment.strip() else ""
            out.append(f"{lead}LogLevel{eq}3{trail}")
            changes.append(f"OptiScaler `LogLevel`: `{cur_v}` -> `3`")
            continue
        if key_low == "fsr4enablewatermark" and cur_v.lower() == "true":
            trail = (" " + comment.lstrip()) if comment.strip() else ""
            out.append(f"{lead}Fsr4EnableWatermark{eq}false{trail}")
            changes.append(f"OptiScaler `Fsr4EnableWatermark`: `{cur_v}` -> `false`")
            continue
        out.append(ln)

    if not changes:
        return raw, []
    rendered = eol.join(out) + (eol if had_nl else "")
    return rendered.encode("utf-8", errors="surrogateescape"), changes


def clean_launch_option_string(lo: str) -> tuple[str, list[str]]:
    """
    Clean Steam LaunchOptions:
      - Removes legacy `~/lsfg`, `DISABLE_LSFG`, `ENABLE_LSFG`, `LSFG_*`, and leftover `-benchmark` / `--launcher-skip` flags.
      - Hoists misplaced `VAR=val` assignments appearing *after* wrappers (`mako-run`, `mangohud`,
        `gamescope`, `gamemoderun`, `lsfg`) and before `%command%` when not preceded by GNU `env`,
        preventing exit-127 launch failures.
      - Stops both legacy-LSFG removal and env hoisting once a non-wrapper downstream executable
        (e.g. `bash -c ...`, `sh`, `python3`, `flatpak`) is reached so its arguments stay intact.
    """
    if not lo or not lo.strip():
        return lo, []

    tokens = _split_raw_shell_tokens(lo.strip())
    if not tokens:
        return lo, []
    cmd_pos = next((i for i, t in enumerate(tokens) if _unquote_tok(t) == "%command%"), None)
    if cmd_pos is not None:
        prefix_toks = tokens[:cmd_pos]
        suffix_toks = tokens[cmd_pos:]
    else:
        prefix_toks = tokens
        suffix_toks = []

    kept_prefix: list[str] = []
    removed: list[str] = []

    first_wrapper_idx: int | None = None
    first_wrapper_tok: str | None = None
    in_env_cmd = False
    env_opts_open = False
    env_expect_arg: str | None = None
    in_gamescope_opts = False
    gs_expect_arg = False
    downstream_cmd_reached = False
    hoist_indices: list[int] = []
    hoisted_names: list[str] = []

    for rtok in prefix_toks:
        if downstream_cmd_reached:
            kept_prefix.append(rtok)
            continue

        utok = _unquote_tok(rtok)
        if in_env_cmd and env_expect_arg == "req":
            env_expect_arg = None
            kept_prefix.append(rtok)
            continue
        if in_env_cmd and env_expect_arg == "sig":
            env_expect_arg = None
            if re.fullmatch(r"[A-Z0-9_,]+", utok):
                kept_prefix.append(rtok)
                continue

        if in_gamescope_opts:
            if gs_expect_arg:
                gs_expect_arg = False
                kept_prefix.append(rtok)
                continue
            if utok == "--":
                in_gamescope_opts = False
                kept_prefix.append(rtok)
                continue
            if utok.startswith("-"):
                if utok in ("-benchmark", "--launcher-skip"):
                    removed.append(rtok)
                    continue
                if "=" not in utok and utok in _GAMESCOPE_ARG_OPTS:
                    gs_expect_arg = True
                kept_prefix.append(rtok)
                continue
            in_gamescope_opts = False

        if not in_env_cmd and utok in ("-benchmark", "--launcher-skip"):
            removed.append(rtok)
            continue

        low = utok.lower()
        if utok in ("~/lsfg", "$HOME/lsfg") or low.endswith("/lsfg"):
            in_env_cmd = False
            env_opts_open = False
            env_expect_arg = None
            removed.append(rtok)
            continue

        base = os.path.basename(utok.replace("\\", "/")).lower()
        if base == "env":
            in_env_cmd = True
            env_opts_open = True
            env_expect_arg = None
            kept_prefix.append(rtok)
            continue

        if in_env_cmd and env_opts_open and utok.startswith("-"):
            if utok == "--":
                env_opts_open = False
                kept_prefix.append(rtok)
                continue
            if utok == "-":
                kept_prefix.append(rtok)
                continue
            if utok.startswith("--"):
                if "=" not in utok:
                    if utok in _ENV_REQ_LONG_OPTS:
                        env_expect_arg = "req"
                    elif utok in _ENV_OPT_SIG_LONG_OPTS:
                        env_expect_arg = "sig"
                kept_prefix.append(rtok)
                continue
            for c_idx, ch in enumerate(utok[1:]):
                if ch in _ENV_SHORT_ARG_OPTS:
                    if c_idx == len(utok) - 2:
                        env_expect_arg = "req"
                    break
            kept_prefix.append(rtok)
            continue

        # POSIX shell only treats words starting with an UNQUOTED `NAME=` prefix as env assignments;
        # outer-quoted tokens like `'DISABLE_LSFG=1 exec "$@"'` or `"FOO=1"` are literal words.
        if _ENV_ASSIGN_RE.match(rtok):
            var_low = rtok.split("=", 1)[0].lower()
            if var_low in ("disable_lsfg", "enable_lsfg") or var_low.startswith("lsfg_"):
                if in_env_cmd:
                    env_opts_open = False
                removed.append(rtok)
                continue
            if in_env_cmd:
                env_opts_open = False
                kept_prefix.append(rtok)
                continue
            if first_wrapper_idx is not None:
                hoist_indices.append(len(kept_prefix))
                hoisted_names.append(rtok.split("=", 1)[0] + "=...")
            kept_prefix.append(rtok)
            continue

        if in_env_cmd and _ENV_ASSIGN_RE.match(utok):
            env_opts_open = False
            kept_prefix.append(rtok)
            continue

        in_env_cmd = False
        env_opts_open = False
        env_expect_arg = None
        if base in _KNOWN_LAUNCH_WRAPPERS:
            if first_wrapper_idx is None:
                first_wrapper_idx = len(kept_prefix)
                first_wrapper_tok = rtok
            if base == "gamescope":
                in_gamescope_opts = True
                gs_expect_arg = False
            kept_prefix.append(rtok)
            continue

        # Allow simple wrapper flags (e.g. `mangohud --dlsym`) while still in the wrapper chain
        if first_wrapper_idx is not None and utok.startswith("-"):
            kept_prefix.append(rtok)
            continue

        # Reached a non-wrapper downstream executable (e.g. `bash -c ...`, `flatpak`, `python3`):
        # stop both legacy-LSFG removal and env hoisting for all its arguments!
        downstream_cmd_reached = True
        kept_prefix.append(rtok)

    kept_suffix: list[str] = []
    if suffix_toks:
        kept_suffix.append(suffix_toks[0])
        for rtok in suffix_toks[1:]:
            if _unquote_tok(rtok) in ("-benchmark", "--launcher-skip"):
                removed.append(rtok)
            else:
                kept_suffix.append(rtok)

    if hoist_indices and first_wrapper_idx is not None:
        hoist_set = set(hoist_indices)
        hoisted_toks = [kept_prefix[i] for i in hoist_indices]
        kept_prefix = (
            kept_prefix[:first_wrapper_idx]
            + hoisted_toks
            + [kept_prefix[i] for i in range(first_wrapper_idx, len(kept_prefix)) if i not in hoist_set]
        )

    if not removed and not hoist_indices:
        return lo, []

    kept = kept_prefix + kept_suffix
    if kept == ["%command%"]:
        cleaned = ""
    else:
        cleaned = " ".join(kept)

    notes: list[str] = []
    if removed:
        notes.append(f"removed `{', '.join(removed)}`")
    if hoisted_names and first_wrapper_tok:
        notes.append(f"hoisted `{', '.join(hoisted_names)}` before `{first_wrapper_tok}`")
    return cleaned, ["; ".join(notes)]


def tune_localconfig_vdf(text: str) -> tuple[str, list[str]]:
    """Clean stale `~/lsfg`, `DISABLE_LSFG`, and `-benchmark` tokens across `localconfig.vdf`."""
    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if had_nl and lines and lines[-1] == "":
        lines.pop()

    stack: list[str | None] = []
    pending: str | None = None
    changes: list[str] = []
    out: list[str] = []

    for ln in lines:
        s = ln.strip()
        if s == "{":
            stack.append(pending)
            pending = None
            out.append(ln)
            continue
        if s == "}":
            if stack:
                stack.pop()
            pending = None
            out.append(ln)
            continue

        m_kv = re.match(r'^(\s*"LaunchOptions"\s+")((?:\\.|[^"\\])*)("\s*)$', ln)
        if m_kv:
            raw_val = m_kv.group(2)
            unesc = raw_val.replace('\\"', '"').replace("\\\\", "\\")
            cleaned, diffs = clean_launch_option_string(unesc)
            if diffs:
                appid = stack[-1] if stack else "app"
                esc = cleaned.replace("\\", "\\\\").replace('"', '\\"')
                out.append(f"{m_kv.group(1)}{esc}{m_kv.group(3)}")
                changes.append(f"Steam app `{appid}` LaunchOptions: {diffs[0]}")
                continue
        else:
            m1 = re.match(r'^"([^"]+)"$', s)
            if m1:
                pending = m1.group(1)

        out.append(ln)

    if not changes:
        return text, []
    return eol.join(out) + (eol if had_nl else ""), changes


# ---------------------------------------------------------------------------
# Local / Remote Filesystem Optimization & Backup/Rollback Engine
# ---------------------------------------------------------------------------

def _is_proc_running(exact_name: str) -> bool:
    if os.name == "nt":
        return False
    try:
        p = subprocess.run(["pgrep", "-x", exact_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3)
        return p.returncode == 0
    except Exception:
        return False


def _discover_steam_libraries(home: Path) -> list[Path]:
    roots = [
        p
        for p in (home / ".local/share/Steam", home / ".var/app/com.valvesoftware.Steam/.local/share/Steam")
        if p.is_dir()
    ]
    steam_root = roots[0] if roots else (home / ".local/share/Steam")
    libs = [steam_root]
    lf_path = steam_root / "steamapps/libraryfolders.vdf"
    if lf_path.is_file():
        try:
            txt = lf_path.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                lp = Path(m.group(1))
                if lp.is_dir() and lp not in libs:
                    libs.append(lp)
        except OSError:
            pass
    for mm in sorted(glob.glob("/run/media/*/*")):
        mp = Path(mm)
        if (mp / "steamapps").is_dir() and mp not in libs:
            libs.append(mp)
    return libs


def _discover_cyberpunk_user_settings(home: Path, steam_libs: list[Path]) -> list[Path]:
    rel_cp = "drive_c/users/steamuser/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json"
    raw_cands: list[Path] = [
        home / "Games/Heroic/Prefixes/default/Cyberpunk 2077/pfx" / rel_cp,
        home / "Games/Heroic/Prefixes/default/Cyberpunk 2077" / rel_cp,
    ]
    for pat in (
        str(home / "Games/Heroic/Prefixes/*/Cyberpunk 2077*/pfx/drive_c/users/*/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json"),
        str(home / "Games/Heroic/Prefixes/*/Cyberpunk 2077*/drive_c/users/*/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json"),
    ):
        for hit in sorted(glob.glob(pat)):
            raw_cands.append(Path(hit))
    for lib in steam_libs:
        raw_cands.append(lib / "steamapps/compatdata/1091500/pfx" / rel_cp)

    found: list[Path] = []
    seen_real: set[Path] = set()
    for cand in raw_cands:
        if cand.is_file():
            real_p = cand.resolve()
            if real_p not in seen_real:
                seen_real.add(real_p)
                found.append(cand)
    return found


_PRUNE_OPTISCALER_DIRS = frozenset({
    "prefixes",
    "compatdata",
    "dosdevices",
    "drive_c",
    "helixsr-scaler-backup",
    "easyanticheat",
    "battleye",
    "gameguard",
})


def _discover_active_optiscaler_inis(home: Path, steam_libs: list[Path]) -> list[Path]:
    """
    Locate active game `OptiScaler.ini` files under Steam `steamapps/common` and
    `~/Games/Heroic/<game>`, explicitly skipping `HelixSR-Scaler-backup/`,
    `~/Games/Heroic/` root orphans, Wine prefixes/`dosdevices`, and anti-cheat games.
    """
    heroic_root = home / "Games/Heroic"
    heroic_root_real = heroic_root.resolve() if heroic_root.is_dir() else None
    roots: list[Path] = []
    seen_roots: set[Path] = set()
    for r in [*(lib / "steamapps/common" for lib in steam_libs), heroic_root]:
        if r.is_dir():
            rr = r.resolve()
            if rr not in seen_roots:
                seen_roots.add(rr)
                roots.append(r)

    found: list[Path] = []
    seen_files: set[Path] = set()
    for root in roots:
        root_parts = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            dp = Path(dirpath)
            depth = len(dp.parts) - root_parts
            if depth >= 6:
                dirnames[:] = []
            else:
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not d.startswith(".") and d.lower() not in _PRUNE_OPTISCALER_DIRS
                )
            if heroic_root_real is not None and dp.resolve() == heroic_root_real:
                continue
            for fn in sorted(filenames):
                if fn.lower() != "optiscaler.ini":
                    continue
                ini_p = dp / fn
                if not ini_p.is_file():
                    continue
                if "helixsr-scaler-backup" in str(ini_p).lower() or is_anticheat_path(ini_p):
                    continue
                if any(
                    (dp / ac).is_dir() or (dp.parent / ac).is_dir()
                    for ac in ("EasyAntiCheat", "BattlEye", "GameGuard")
                ):
                    continue
                real_ini = ini_p.resolve()
                if real_ini not in seen_files:
                    seen_files.add(real_ini)
                    found.append(ini_p)
    return found


def execute_local_list_backups(home_dir: str | os.PathLike[str] | None = None) -> list[dict[str, Any]]:
    """List available snapshots under `~/.local/share/steamos-tune/backups/`."""
    home = Path(home_dir) if home_dir else Path.home()
    broot = home / ".local/share/steamos-tune/backups"
    if not broot.is_dir():
        return []
    snapshots: list[dict[str, Any]] = []
    for entry in sorted(broot.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        mf_path = entry / "manifest.json"
        if mf_path.is_file():
            try:
                mf = json.loads(mf_path.read_text(encoding="utf-8"))
                snapshots.append({
                    "backup_id": mf.get("backup_id") or entry.name,
                    "created_at": mf.get("created_at") or "",
                    "command": mf.get("command") or "optimize",
                    "file_count": len(mf.get("files") or []),
                    "files": [f.get("logical_path") or f.get("original_path") for f in (mf.get("files") or [])],
                })
                continue
            except Exception:
                pass
        bak_files = [p.name for p in entry.iterdir() if p.name != "manifest.json"]
        if bak_files:
            snapshots.append({
                "backup_id": entry.name,
                "created_at": "",
                "command": "legacy",
                "file_count": len(bak_files),
                "files": bak_files,
            })
    return snapshots


def _classify_config_guard_kind(logical_path: str | os.PathLike[str], resolved_path: str | os.PathLike[str], category: str = "") -> str:
    for p in (logical_path, resolved_path):
        name = Path(p).name.lower()
        if name in ("user.reg", "system.reg", "userdef.reg") or name.endswith(".reg"):
            return "wine_reg"
        if name.endswith(".vdf"):
            return "steam_vdf"
    return category or "file"


def _entry_needs_wineserver_stopped(entry: dict[str, Any]) -> bool:
    if entry.get("kind") == "wine_reg":
        return True
    for key in ("logical_path", "original_path"):
        val = str(entry.get(key) or "").lower()
        if val.endswith(("user.reg", "system.reg", "userdef.reg", ".reg")):
            return True
    return False


def _entry_needs_steam_stopped(entry: dict[str, Any]) -> bool:
    if entry.get("kind") == "steam_vdf":
        return True
    for key in ("logical_path", "original_path"):
        val = str(entry.get(key) or "").lower()
        if val.endswith(".vdf"):
            return True
    return False


def execute_local_rollback(
    backup_id: str,
    home_dir: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
    wineserver_running: bool | None = None,
    steam_running: bool | None = None,
) -> dict[str, Any]:
    """Restore backed-up files from `~/.local/share/steamos-tune/backups/<backup_id>/`."""
    home = Path(home_dir) if home_dir else Path.home()
    broot = home / ".local/share/steamos-tune/backups"

    if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        raise ValueError(f"Invalid backup ID: {backup_id!r}")

    if backup_id.lower() == "latest":
        snaps = [s for s in execute_local_list_backups(home) if s["command"] != "legacy" and s["file_count"] > 0]
        if not snaps:
            raise RuntimeError("No restorable backup snapshots found under ~/.local/share/steamos-tune/backups/.")
        backup_id = snaps[0]["backup_id"]

    bdir = broot / backup_id
    mf_path = bdir / "manifest.json"
    if not mf_path.is_file():
        raise RuntimeError(f"Backup snapshot `{backup_id}` not found (missing {mf_path}).")

    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    files = mf.get("files") or []

    ws_active = _is_proc_running("wineserver") if wineserver_running is None else wineserver_running
    st_active = _is_proc_running("steam") if steam_running is None else steam_running

    if any(_entry_needs_wineserver_stopped(f) for f in files) and ws_active and not dry_run:
        raise RuntimeError("Cannot restore Wine `user.reg` while `wineserver` is running. Exit running Proton games first.")
    if any(_entry_needs_steam_stopped(f) for f in files) and st_active and not dry_run:
        raise RuntimeError("Cannot restore Steam VDF config while `steam` is running. Run `steam -shutdown` in Desktop Mode first.")

    restored: list[str] = []
    for item in files:
        orig = Path(item["original_path"]).resolve()
        src = bdir / item["backup_name"]
        if not src.is_file():
            raise RuntimeError(f"Backup payload missing: {src}")
        if not dry_run:
            orig.parent.mkdir(parents=True, exist_ok=True)
            tmp = orig.with_name(orig.name + ".steamos_tune_rb.tmp")
            shutil.copy2(src, tmp)
            if "mode" in item and isinstance(item["mode"], int):
                try:
                    os.chmod(tmp, item["mode"])
                except OSError:
                    pass
            os.replace(tmp, orig)
        restored.append(str(orig))

    return {"backup_id": backup_id, "dry_run": dry_run, "restored": restored}


def execute_local_optimize(
    hw: Any,
    only: str | None = None,
    dry_run: bool = False,
    home_dir: str | os.PathLike[str] | None = None,
    wineserver_running: bool | None = None,
    steam_running: bool | None = None,
) -> dict[str, Any]:
    """
    Inspect and optionally optimize MAKO profiles, per-game graphics configs,
    and Steam launch options under `home_dir` (defaults to `Path.home()`).
    """
    selected = parse_optimize_only(only)
    home = Path(home_dir) if home_dir else Path.home()
    steam_libs = _discover_steam_libraries(home)

    ws_active = _is_proc_running("wineserver") if wineserver_running is None else wineserver_running
    st_active = _is_proc_running("steam") if steam_running is None else steam_running

    pending_writes: list[tuple[Path, bytes, list[str], str]] = []  # (path, new_bytes, changes, category)
    skipped: list[str] = []
    skipped_details: list[dict[str, Any]] = []

    def record_skip(label_path: str, raw_path: Path, category: str, reason: str, diffs: list[str]) -> None:
        preview = "; ".join(diffs)
        skipped.append(f"Skipped {label_path} ({len(diffs)} pending change(s): {preview}): {reason}.")
        skipped_details.append({
            "path": str(raw_path),
            "category": category,
            "reason": reason,
            "pending_changes": list(diffs),
        })

    # 1. MAKO profiles (`~/.config/mako-render/conf.toml`)
    if "mako-profiles" in selected:
        conf_p = home / ".config/mako-render/conf.toml"
        if conf_p.is_file():
            raw = conf_p.read_bytes()
            txt = raw.decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_mako_conf_toml(txt, hw)
            if diffs:
                pending_writes.append((conf_p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "mako-profiles"))

    # 2. Per-game config tuning (explicit non-recursive paths only; never traverses dosdevices/z:)
    if "games" in selected:
        def find_compat(appid: str, rel: str) -> list[Path]:
            found = []
            for lib in steam_libs:
                cand = lib / "steamapps/compatdata" / appid / "pfx" / rel
                if cand.is_file() and cand not in found:
                    found.append(cand)
            return found

        # RDR2
        for p in find_compat("1174180", "drive_c/users/steamuser/Documents/Rockstar Games/Red Dead Redemption 2/Settings/system.xml"):
            if is_anticheat_path(p):
                continue
            txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_rdr2_system_xml(txt, hw)
            if diffs:
                pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Sekiro (BOM-less UTF-16LE preserved!)
        for p in find_compat("814380", "drive_c/users/steamuser/AppData/Roaming/Sekiro/GraphicsConfig.xml"):
            raw = p.read_bytes()
            new_raw, diffs = tune_sekiro_graphics_xml_bytes(raw, hw)
            if diffs:
                pending_writes.append((p, new_raw, diffs, "games"))

        # The Witcher 3
        for p in find_compat("292030", "drive_c/users/steamuser/Documents/The Witcher 3/dx12user.settings"):
            txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_witcher3_dx12_settings(txt, hw)
            if diffs:
                pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Oblivion Remastered (UE5 Engine.ini + GameUserSettings.ini)
        for rel_ob in (
            "drive_c/users/steamuser/Documents/My Games/Oblivion Remastered/Saved/Config/Windows/Engine.ini",
            "drive_c/users/steamuser/AppData/Local/OblivionRemastered/Saved/Config/Windows/Engine.ini",
        ):
            for p in find_compat("2623190", rel_ob):
                txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_oblivion_engine_ini(txt, hw)
                if diffs:
                    pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        for rel_gus in (
            "drive_c/users/steamuser/Documents/My Games/Oblivion Remastered/Saved/Config/Windows/GameUserSettings.ini",
            "drive_c/users/steamuser/AppData/Local/OblivionRemastered/Saved/Config/Windows/GameUserSettings.ini",
        ):
            for p in find_compat("2623190", rel_gus):
                txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_oblivion_game_user_settings_ini(txt, hw)
                if diffs:
                    pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Cyberpunk 2077 (`UserSettings.json` - handheld / <=20 W APU profiles only)
        for cp_p in _discover_cyberpunk_user_settings(home, steam_libs):
            if is_anticheat_path(cp_p):
                continue
            txt = cp_p.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_cyberpunk_user_settings_json(txt, hw)
            if diffs:
                pending_writes.append((cp_p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # God of War
        for lib in steam_libs:
            gow_p = lib / "steamapps/common/GodOfWar/settings.ini"
            if gow_p.is_file():
                txt = gow_p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_gow_settings_ini(txt, hw)
                if diffs:
                    pending_writes.append((gow_p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Ghost of Tsushima (`user.reg` - guarded against active wineserver!)
        for p in find_compat("2215430", "user.reg"):
            txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_got_user_reg(txt, hw)
            if diffs:
                if ws_active:
                    record_skip(f"Ghost of Tsushima `{p}`", p, "games", "`wineserver` is running", diffs)
                else:
                    pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Nine Sols (`user.reg` - guarded against active wineserver!)
        for p in find_compat("1809540", "user.reg"):
            txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_ninesols_user_reg(txt, hw)
            if diffs:
                if ws_active:
                    record_skip(f"Nine Sols `{p}`", p, "games", "`wineserver` is running", diffs)
                else:
                    pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

    # 3. Steam LaunchOptions hygiene (`userdata/*/config/localconfig.vdf` - guarded against running Steam!)
    if "launch-options" in selected:
        steam_root = steam_libs[0]
        for vdf_str in sorted(glob.glob(str(steam_root / "userdata/*/config/localconfig.vdf"))):
            vp = Path(vdf_str)
            if not vp.is_file():
                continue
            txt = vp.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_localconfig_vdf(txt)
            if diffs:
                if st_active:
                    record_skip(
                        f"`{vp}`",
                        vp,
                        "launch-options",
                        "Steam is running (`steam -shutdown` in Desktop Mode first)",
                        diffs,
                    )
                else:
                    pending_writes.append((vp, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "launch-options"))

    # 4. Heroic game configs (`GamesConfig/*.json`: verboseLogs=False, strip -benchmark / --launcher-skip)
    if "heroic" in selected:
        seen_hcfg: set[Path] = set()
        for hpat in (
            str(home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/GamesConfig/*.json"),
            str(home / ".config/heroic/GamesConfig/*.json"),
        ):
            for hp_str in sorted(glob.glob(hpat)):
                hp = Path(hp_str)
                if not hp.is_file() or hp.name.lower() == "default.json":
                    continue
                real_hp = hp.resolve()
                if real_hp in seen_hcfg:
                    continue
                seen_hcfg.add(real_hp)
                txt = hp.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_heroic_game_config_json(txt)
                if diffs:
                    pending_writes.append((hp, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "heroic"))

    # 5. Active OptiScaler.ini log & watermark hygiene (skips HelixSR-Scaler-backup/ and ~/Games/Heroic/ root)
    if "optiscaler-logs" in selected:
        for ini_p in _discover_active_optiscaler_inis(home, steam_libs):
            raw = ini_p.read_bytes()
            new_raw, diffs = tune_optiscaler_ini_hygiene_bytes(raw)
            if diffs:
                pending_writes.append((ini_p, new_raw, diffs, "optiscaler-logs"))

    planned_changes = [
        {"path": str(p), "category": cat, "changes": diffs}
        for (p, _raw, diffs, cat) in pending_writes
    ]

    if dry_run or not pending_writes:
        return {
            "dry_run": dry_run,
            "selected": sorted(selected),
            "backup_id": None,
            "changes": planned_changes,
            "skipped": skipped,
            "skipped_details": skipped_details,
            "mako_validated": None,
        }

    # Create backup snapshot with manifest.json BEFORE modifying any file
    now = _dt.datetime.now()
    base_stamp = now.strftime("%Y%m%d_%H%M%S")
    broot = home / ".local/share/steamos-tune/backups"
    stamp = base_stamp
    seq = 1
    while (broot / stamp).exists():
        stamp = f"{base_stamp}_{seq}"
        seq += 1
    bdir = broot / stamp
    bdir.mkdir(parents=True, exist_ok=True)

    manifest_files: list[dict[str, Any]] = []
    mako_conf_backup: Path | None = None
    mako_conf_target: Path | None = None
    resolved_writes: list[tuple[Path, bytes]] = []

    for idx, (target_p, new_bytes, _diffs, cat) in enumerate(pending_writes):
        # Preserve both logical path (for process-stopped guards) and resolved target (so dotfile symlinks stay intact)
        logical_p = Path(os.path.abspath(target_p))
        real_target = target_p.resolve()
        guard_kind = _classify_config_guard_kind(logical_p, real_target, cat)
        safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", logical_p.name).strip("_")
        bak_name = f"{idx:02d}_{safe_slug}.bak"
        bak_file = bdir / bak_name
        shutil.copy2(real_target, bak_file)
        st_mode = real_target.stat().st_mode & 0o777
        manifest_files.append({
            "original_path": str(real_target),
            "logical_path": str(logical_p),
            "kind": guard_kind,
            "backup_name": bak_name,
            "mode": st_mode,
        })
        resolved_writes.append((real_target, new_bytes))
        if cat == "mako-profiles":
            mako_conf_backup = bak_file
            mako_conf_target = real_target

    (bdir / "manifest.json").write_text(
        json.dumps(
            {
                "backup_id": stamp,
                "created_at": now.isoformat(timespec="seconds"),
                "command": "optimize",
                "files": manifest_files,
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    # Atomically write all updates in each resolved target's parent directory (preserves symlinks!)
    for real_target, new_bytes in resolved_writes:
        tmp_p = real_target.with_name(real_target.name + ".steamos_tune.tmp")
        tmp_p.write_bytes(new_bytes)
        shutil.copymode(real_target, tmp_p)
        os.replace(tmp_p, real_target)

    # Validate MAKO conf.toml via mako-cli validate if present; auto-revert on failure
    mako_validated: bool | None = None
    mako_cli = home / ".local/share/mako-render/bin/mako-cli"
    if mako_conf_target is not None and mako_cli.is_file():
        vproc = subprocess.run([str(mako_cli), "validate"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        if vproc.returncode != 0:
            if mako_conf_backup is not None:
                shutil.copy2(mako_conf_backup, mako_conf_target)
            err_msg = (vproc.stderr or vproc.stdout).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"`mako-cli validate` failed after conf.toml edit (auto-reverted from backup): {err_msg}")
        mako_validated = True

    return {
        "dry_run": False,
        "selected": sorted(selected),
        "backup_id": stamp,
        "changes": planned_changes,
        "skipped": skipped,
        "skipped_details": skipped_details,
        "mako_validated": mako_validated,
    }


# ---------------------------------------------------------------------------
# SSH Remote Orchestration (`steamos-tune optimize <host> ...`)
# ---------------------------------------------------------------------------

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


def _invoke_remote_optimizer(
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
        timeout=max(timeout + 45, 60),
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Remote optimize failed (exit {proc.returncode}): {err}")
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    for ln in reversed(out.splitlines()):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            res = json.loads(ln)
            if "error" in res:
                raise RuntimeError(res["error"])
            return res
    raise RuntimeError(f"Unexpected remote optimizer output: {out[:300]}")


def run_optimize(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    hw: HardwareProfile | dict[str, Any] | None,
    only: str | None = None,
    dry_run: bool = False,
    list_backups: bool = False,
    rollback_id: str | None = None,
    batch_mode: bool = False,
    as_json: bool = False,
) -> int:
    """Execute `--list-backups`, `--rollback`, or hardware-aware `optimize` over SSH."""
    if list_backups:
        res = _invoke_remote_optimizer(
            host, key, known_hosts, port, timeout, batch_mode, {"action": "list_backups"}
        )
        snaps = res.get("backups") or []
        if as_json:
            print(json.dumps({"host": host, "backups": snaps}, indent=2))
            return 0
        print(f"=== steamos-tune :: Backups on {host} ===")
        if not snaps:
            print("  (no backups found under ~/.local/share/steamos-tune/backups/)")
        else:
            for s in snaps:
                ts = f" ({s['created_at']})" if s.get("created_at") else ""
                print(f"  - {s['backup_id']} [{s['command']}]{ts}: {s['file_count']} file(s)")
        return 0

    if rollback_id:
        res = _invoke_remote_optimizer(
            host,
            key,
            known_hosts,
            port,
            timeout,
            batch_mode,
            {"action": "rollback", "backup_id": rollback_id, "dry_run": dry_run},
        )
        if as_json:
            print(json.dumps({"host": host, **res}, indent=2))
            return 0
        verb = "Would restore" if dry_run else "Restored"
        print(f"=== steamos-tune :: Rollback `{res['backup_id']}` on {host} ===")
        for fp in res.get("restored") or []:
            print(f"  - {verb}: {fp}")
        if dry_run:
            print("\n[DRY-RUN] No files were modified.")
        return 0

    parse_optimize_only(only)
    hw_dict = hw if isinstance(hw, dict) else (asdict(hw) if hw is not None else {})
    res = _invoke_remote_optimizer(
        host,
        key,
        known_hosts,
        port,
        timeout,
        batch_mode,
        {"action": "optimize", "hw": hw_dict, "only": only, "dry_run": dry_run},
    )

    if as_json:
        print(json.dumps({"host": host, "command": "optimize", **res}, indent=2))
        return 0

    hw_name = hw_dict.get("display_name") or host
    print(format_optimize_report(hw_name=hw_name, host=host, res=res, only=only, dry_run=dry_run))
    return 0


_SCOPE_LABELS: dict[str, str] = {
    "mako-profiles": "MAKO profiles",
    "games": "game configs",
    "launch-options": "launch options",
    "heroic": "Heroic configs",
    "optiscaler-logs": "OptiScaler log settings",
}


def format_live_verify_reminder(host: str) -> str:
    """Return the mandatory post-apply live in-game verification reminder block."""
    return (
        "Next step (verify live in-game):\n"
        f"  Launch each tuned game and run: steamos-tune live {host}\n"
        "  Confirm real FPS/headroom, MAKO FG active, /dev/ntsync, FSR 4 DLL loaded,\n"
        "  zero `mangoapp` CPU hog, and no hidden FPS cap -- never assume config edits worked without testing live!"
    )


def format_optimize_report(
    hw_name: str,
    host: str,
    res: dict[str, Any],
    only: str | None = None,
    dry_run: bool = False,
) -> str:
    """Render a clear, non-contradictory terminal report for `steamos-tune optimize`."""
    selected = parse_optimize_only(only)
    labels = [_SCOPE_LABELS[k] for k in VALID_OPTIMIZE_COMPONENTS if k in selected]
    if len(labels) == 1:
        scope_str = labels[0]
    elif len(labels) == 2:
        scope_str = f"{labels[0]} and {labels[1]}"
    else:
        scope_str = f"{', '.join(labels[:-1])}, and {labels[-1]}"

    lines = [f"=== steamos-tune :: Optimization {'Plan' if dry_run else 'Report'} ({hw_name}) ==="]
    changes = res.get("changes") or []
    skipped = res.get("skipped") or []
    skipped_details = res.get("skipped_details") or []

    if changes:
        for entry in changes:
            lines.append(f"  File: {entry['path']}")
            for c in entry["changes"]:
                lines.append(f"    - {c}")
    elif skipped or skipped_details:
        n_skip = len(skipped_details) or len(skipped)
        lines.append(f"No immediate changes to apply ({n_skip} pending item(s) skipped -- see below).")
    else:
        lines.append(f"All checked {scope_str} are already optimal!")

    if skipped_details:
        for sd in skipped_details:
            lines.append(f"  [SKIP] {sd['path']} ({sd['reason']})")
            for pc in sd.get("pending_changes") or []:
                lines.append(f"    - pending: {pc}")
    else:
        for sk in skipped:
            lines.append(f"  [SKIP] {sk}")

    if dry_run:
        lines.append("")
        lines.append("[DRY-RUN] No changes were made on the remote device.")
    elif res.get("backup_id"):
        lines.append("")
        lines.append(f"Backup snapshot saved: `{res['backup_id']}`")
        lines.append(f"Rollback anytime with: steamos-tune optimize {host} --rollback {res['backup_id']}")
        if res.get("mako_validated"):
            lines.append("MAKO validation      : `mako-cli validate` OK")
        lines.append("")
        lines.append(format_live_verify_reminder(host))
    return "\n".join(lines)


def _remote_entrypoint() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--remote-json":
        try:
            payload = json.loads(sys.argv[2])
            act = payload.get("action")
            if act == "list_backups":
                print(json.dumps({"backups": execute_local_list_backups()}))
                return 0
            if act == "rollback":
                out = execute_local_rollback(
                    backup_id=payload["backup_id"],
                    dry_run=bool(payload.get("dry_run")),
                )
                print(json.dumps(out))
                return 0
            if act == "optimize":
                out = execute_local_optimize(
                    hw=payload.get("hw") or {},
                    only=payload.get("only"),
                    dry_run=bool(payload.get("dry_run")),
                )
                print(json.dumps(out))
                return 0
            print(json.dumps({"error": f"Unknown remote action: {act}"}))
            return 2
        except Exception as exc:
            print(json.dumps({"error": str(exc)}))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_remote_entrypoint())
