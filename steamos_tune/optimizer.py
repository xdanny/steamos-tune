"""
Backup-first, hardware-aware game & MAKO profile optimizer (`steamos-tune optimize`).

Features:
  - Preset-driven (`--preset {performance,balanced,quality,battery}`) and hardware-aware
    MAKO `conf.toml` tuning (`0.7` / `0.8` / `0.85` flow scale or `battery` native mode,
    `anti_lag = true`, `fg_motion_boost = "medium"` on heavy 3D profiles and `"off"` on
    60-90 FPS titles) + `mako-cli validate` verification.
  - Selective `--game <filter>` targeting across MAKO profiles, AAA game configs,
    Steam launch options, Heroic configs, and OptiScaler log/watermark hygiene.
  - Anti-cheat-safe per-game graphics tuning across Steam libraries & Heroic:
      * Cyberpunk 2077 (`UserSettings.json`: synchronized `value` + `index` including dynamic `FSR4`)
      * Red Dead Redemption 2 (`system.xml`: `asyncComputeEnabled`, `transferQueuesEnabled`, `tripleBuffered`, SSR/AF)
      * The Witcher 3 (`dx12user.settings`: `LimitFPS=0`, RT/HairWorks/VSync/MotionBlur off, `FSR2Quality`, AF/textures)
      * God of War (`settings.ini`: `LatencyStats=Off` on AMD, `Vsync=Off`, `FPSLimit=Off`, `DLSSQuality`, `ShadowQuality`)
      * Ghost of Tsushima (`pfx/user.reg`: 8-digit hex `dword:`, `AntilagMode=0`, SSR/DOF/AF/textures, `wineserver` guard)
      * Oblivion Remastered (UE5 `Engine.ini` + `GameUserSettings.ini`: PSO precaching, HW Lumen off, `FrameRateLimit=0`, `[ScalabilityGroups]`)
      * Grand Theft Auto V Enhanced (`settings.xml`: RT off on handhelds, `VSync=0`, `FrameLimit=0`, `fsr3Quality`/`dlssQuality`, AF/textures)
      * Sekiro (`GraphicsConfig.xml`: preserves BOM-less UTF-16LE!)
      * Nine Sols (`pfx/user.reg`: Unity VSync `dword:00000000`, refuses if `wineserver` is active)
  - Steam `localconfig.vdf` launch option hygiene (strips stale `~/lsfg`, `DISABLE_LSFG`, `-benchmark`
    and hoists misplaced `VAR=val` tokens only when Steam is cleanly stopped).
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

VALID_OPTIMIZE_PRESETS = (
    "performance",
    "balanced",
    "quality",
    "battery",
)
DEFAULT_OPTIMIZE_PRESET = "balanced"

_CANONICAL_GAME_ALIASES: dict[str, tuple[str, ...]] = {
    "cyberpunk": ("cyberpunk 2077", "cyberpunk2077", "cp2077", "1091500"),
    "rdr2": ("rdr2", "red dead redemption 2", "reddeadredemption2", "1174180"),
    "witcher3": ("witcher3", "witcher 3", "the witcher 3", "292030"),
    "gow": ("gow", "god of war", "godofwar", "1593500"),
    "tsushima": ("tsushima", "ghost of tsushima", "ghostoftsushima", "got", "2215430"),
    "oblivion": ("oblivion remastered", "oblivionremastered", "2623190"),
    "gtav": (
        "gtav",
        "gta v",
        "gta5",
        "gta 5",
        "grand theft auto v",
        "gtav enhanced",
        "gta5 enhanced",
        "gta5_enhanced",
        "3240220",
    ),
    "sekiro": ("sekiro", "sekiro shadows die twice", "814380"),
    "ninesols": ("ninesols", "nine sols", "1809540"),
}

_BROAD_FRANCHISE_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "gta": ("gta", "grand theft auto"),
}

STEAM_APPID_TO_CANONICAL_NAMES: dict[str, tuple[str, ...]] = {
    alias: aliases
    for aliases in _CANONICAL_GAME_ALIASES.values()
    for alias in aliases
    if alias.isdigit()
}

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


def parse_optimize_preset(preset: str | None) -> str:
    """Parse and validate `--preset {performance,balanced,quality,battery}` (default: `balanced`)."""
    if preset is None or not str(preset).strip():
        return DEFAULT_OPTIMIZE_PRESET
    norm = str(preset).strip().lower()
    if norm not in VALID_OPTIMIZE_PRESETS:
        raise ValueError(
            f"Unknown `--preset` {preset!r}. Valid presets: {', '.join(VALID_OPTIMIZE_PRESETS)}"
        )
    return norm


def parse_game_filter(game_filter: list[str] | tuple[str, ...] | str | None) -> list[str]:
    """
    Parse repeatable or comma-separated `--game <filter>` strings into normalized
    lowercase tokens. Returns `[]` when omitted (meaning all supported games).
    Raises `ValueError` if `--game` was explicitly provided with only empty tokens.
    """
    if game_filter is None:
        return []
    if isinstance(game_filter, (list, tuple)) and len(game_filter) == 0:
        return []
    raw_items = [game_filter] if isinstance(game_filter, str) else list(game_filter)
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        for part in str(raw).split(","):
            tok = part.strip().lower()
            if tok and tok not in seen:
                seen.add(tok)
                out.append(tok)
    if not out:
        raise ValueError("`--game` filter must specify at least one non-empty game name or alias.")
    return out


def _expand_filter_token(tok: str) -> tuple[tuple[str, ...], bool]:
    """
    Expand a user `--game` token. Returns `(terms, strict_boundary)`:
      - `strict_boundary=True` when `tok` names a specific canonical title/AppID
        (e.g. `witcher3`, `gtav`, `3240220`, `rdr2`, `gow`) so expanded aliases
        match on whole-word boundaries and never spill into sibling franchise titles.
      - `strict_boundary=False` for broad/substring queries (e.g. `witcher`, `gta`, `cyber`).
    """
    tok_low = tok.strip().lower()
    tok_compact = re.sub(r"[^a-z0-9]+", "", tok_low)
    for aliases in _CANONICAL_GAME_ALIASES.values():
        for al in aliases:
            if tok_low == al or (tok_compact and tok_compact == re.sub(r"[^a-z0-9]+", "", al)):
                return aliases, True
    if tok_low in _BROAD_FRANCHISE_EXPANSIONS:
        return _BROAD_FRANCHISE_EXPANSIONS[tok_low], False
    return (tok_low,), False


def _text_matches_term(
    hay_low: str,
    hay_words: str,
    hay_compact: str,
    term: str,
    strict_boundary: bool,
) -> bool:
    if not term:
        return False
    if term.isdigit():
        return re.search(rf"(?<![0-9]){re.escape(term)}(?![0-9])", hay_low) is not None
    term_words = re.sub(r"[^a-z0-9]+", " ", term.lower()).strip()
    if strict_boundary:
        if not term_words:
            return False
        if term_words in ("god of war", "godofwar"):
            return (
                re.search(rf"(?<![a-z0-9]){re.escape(term_words)}(?![a-z0-9])(?!\s*ragnar)", hay_words)
                is not None
            )
        return re.search(rf"(?<![a-z0-9]){re.escape(term_words)}(?![a-z0-9])", hay_words) is not None
    if term == "gta":
        return re.search(r"(?<![a-z0-9])gta(?:[0-9v]|(?![a-z0-9]))", hay_low) is not None
    if len(term) <= 3:
        return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", hay_low) is not None
    if term in hay_low or (term_words and term_words in hay_words):
        return True
    term_compact = re.sub(r"[^a-z0-9]+", "", term)
    return bool(len(term_compact) >= 4 and term_compact in hay_compact)


def matches_game_filter(target: str | tuple[str, ...] | list[str], filters: list[str] | None) -> bool:
    """Return True when `filters` is empty or `target` matches any `--game` filter/alias."""
    if not filters:
        return True
    if isinstance(target, str) and target in _CANONICAL_GAME_ALIASES:
        hay = " ".join(_CANONICAL_GAME_ALIASES[target])
    elif isinstance(target, (tuple, list)):
        hay = " ".join(str(x) for x in target)
    else:
        hay = str(target)
    hay_low = hay.lower()
    hay_words = re.sub(r"[^a-z0-9]+", " ", hay_low).strip()
    hay_compact = re.sub(r"[^a-z0-9]+", "", hay_low)
    for flt in filters:
        terms, strict_boundary = _expand_filter_token(flt)
        for term in terms:
            if _text_matches_term(hay_low, hay_words, hay_compact, term, strict_boundary=strict_boundary):
                return True
    return False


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


def _append_toml_key(blk: str, kv_line: str) -> str:
    stripped = blk.rstrip("\n")
    trailing = blk[len(stripped):] or "\n"
    return f"{stripped}\n{kv_line}{trailing}"


def tune_mako_conf_toml(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
    game_filters: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Tune MAKO `conf.toml` profiles according to HardwareProfile and `--preset` policy."""
    preset_norm = parse_optimize_preset(preset)
    filters = parse_game_filter(game_filters) if game_filters else []

    eol = "\r\n" if "\r\n" in text else "\n"
    norm = text.replace("\r\n", "\n")
    parts = re.split(r"(?m)(?=^\[\[profile\]\]\s*$)", norm)
    if len(parts) <= 1:
        return text, []

    flag_heavy = bool(_hw_attr(hw, "flag_quality_flow1_heavy", False)) or _is_handheld_or_low_tdp_apu(hw)
    rec_mode = str(_hw_attr(hw, "recommended_mako_mode", "balanced"))
    rec_flow = float(_hw_attr(hw, "recommended_flow_scale", 0.8))

    changes: list[str] = []
    rebuilt = [parts[0]]

    for blk in parts[1:]:
        m_name = re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"', blk)
        m_act = re.search(r'(?m)^\s*active_in\s*=\s*(.+)$', blk)
        pname = m_name.group(1) if m_name else "<unnamed>"
        pblob = f"{pname} {m_act.group(1) if m_act else ''}"
        if filters and not matches_game_filter(pblob, filters):
            rebuilt.append(blk)
            continue

        m_fg = re.search(r"(?m)^(\s*frame_generation_enabled\s*=\s*)(true|false)(.*)$", blk, re.I)
        if preset_norm == "battery":
            if m_fg:
                if m_fg.group(2).lower() == "true":
                    blk = re.sub(
                        r"(?m)^(\s*frame_generation_enabled\s*=\s*)true(.*)$",
                        r"\1false\2",
                        blk,
                        count=1,
                        flags=re.I,
                    )
                    changes.append(f"MAKO profile `{pname}`: `frame_generation_enabled = true` -> `false` (battery)")
            else:
                blk = _append_toml_key(blk, "frame_generation_enabled = false")
                changes.append(f"MAKO profile `{pname}`: set `frame_generation_enabled = false` (battery)")
        else:
            if m_fg and m_fg.group(2).lower() == "false":
                blk = re.sub(
                    r"(?m)^(\s*frame_generation_enabled\s*=\s*)false(.*)$",
                    r"\1true\2",
                    blk,
                    count=1,
                    flags=re.I,
                )
                changes.append(f"MAKO profile `{pname}`: `frame_generation_enabled = false` -> `true`")

            target_pair: tuple[str, float] | None = None
            if preset_norm == "performance":
                target_pair = ("balanced", 0.7)
            elif preset_norm == "quality":
                target_pair = ("balanced", 0.85) if flag_heavy else (rec_mode, rec_flow)
            elif flag_heavy:
                target_pair = (rec_mode, rec_flow)

            if target_pair is not None:
                tgt_mode, tgt_flow = target_pair
                tgt_flow_str = f"{tgt_flow:g}" if "." in f"{tgt_flow:g}" else f"{tgt_flow:.1f}"
                m_mode = re.search(r'(?m)^(\s*mako_fg_mode\s*=\s*)"([^"]+)"(.*)$', blk)
                m_flow = re.search(r'(?m)^(\s*flow_scale\s*=\s*)([0-9.]+)(.*)$', blk)
                cur_mode = m_mode.group(2).strip().lower() if m_mode else ""
                cur_flow = m_flow.group(2).strip() if m_flow else ""
                try:
                    flow_diff = bool(m_flow) and abs(float(cur_flow) - tgt_flow) > 1e-6
                except ValueError:
                    flow_diff = bool(m_flow) and (cur_flow != tgt_flow_str)
                mode_diff = bool(m_mode) and (cur_mode != tgt_mode.lower())
                if mode_diff or flow_diff:
                    if m_mode and mode_diff:
                        blk = re.sub(
                            r'(?m)^(\s*mako_fg_mode\s*=\s*)"[^"]+"(.*)$',
                            rf'\1"{tgt_mode}"\2',
                            blk,
                            count=1,
                        )
                    if m_flow and flow_diff:
                        blk = re.sub(
                            r'(?m)^(\s*flow_scale\s*=\s*)[0-9.]+(.*)$',
                            rf"\g<1>{tgt_flow_str}\2",
                            blk,
                            count=1,
                        )
                    old_desc = f"{cur_mode or tgt_mode} @ {cur_flow or tgt_flow_str}"
                    changes.append(f"MAKO profile `{pname}`: `{old_desc}` -> `{tgt_mode} @ {tgt_flow_str}`")

        # Ensure anti_lag = true across all presets
        m_al = re.search(r"(?m)^(\s*anti_lag\s*=\s*)(true|false)(.*)$", blk, re.I)
        if m_al:
            if m_al.group(2).lower() == "false":
                blk = re.sub(r"(?m)^(\s*anti_lag\s*=\s*)false(.*)$", r"\1true\2", blk, count=1, flags=re.I)
                changes.append(f"MAKO profile `{pname}`: `anti_lag = false` -> `true`")
        else:
            blk = _append_toml_key(blk, "anti_lag = true")
            changes.append(f"MAKO profile `{pname}`: added `anti_lag = true`")

        # Hardware-aware fg_motion_boost on handhelds when FG is active
        if flag_heavy and preset_norm != "battery":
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
                    blk = _append_toml_key(blk, f'fg_motion_boost = "{desired_mb}"')
                    changes.append(f'MAKO profile `{pname}`: set `fg_motion_boost = "{desired_mb}"`')

        rebuilt.append(blk)

    new_norm = "".join(rebuilt)
    if not changes:
        return text, []
    return (new_norm.replace("\n", "\r\n") if eol == "\r\n" else new_norm), changes


def tune_rdr2_system_xml(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """Tune Red Dead Redemption 2 `system.xml` for AMD DX12 async compute, frame pacing, and handheld preset."""
    preset_norm = parse_optimize_preset(preset)
    changes: list[str] = []
    out = text
    targets: list[tuple[str, str]] = [("tripleBuffered", "false")]
    if _hw_attr(hw, "gpu_vendor") == "amd":
        targets = [
            ("asyncComputeEnabled", "true"),
            ("transferQueuesEnabled", "true"),
            ("tripleBuffered", "false"),
        ]
    if _is_handheld_or_low_tdp_apu(hw):
        if preset_norm in ("performance", "battery"):
            targets.extend([("waterReflectionSSR", "false"), ("anisotropicFiltering", "4")])
        elif preset_norm == "balanced":
            targets.extend([("waterReflectionSSR", "false"), ("anisotropicFiltering", "8")])
        elif preset_norm == "quality":
            targets.append(("anisotropicFiltering", "16"))

    for tag, desired in targets:
        pat = re.compile(rf'(<{tag}\s+value=")([^"]+)(")', re.I)
        m = pat.search(out)
        if m and m.group(2).strip().lower() != desired.lower():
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


def tune_sekiro_graphics_xml_bytes(
    raw: bytes,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[bytes, list[str]]:
    """Tune Sekiro `GraphicsConfig.xml` while strictly preserving BOM-less UTF-16LE encoding."""
    preset_norm = parse_optimize_preset(preset)
    if not (_hw_attr(hw, "flag_high_presets_in_heavy_games", False) or _is_handheld_or_low_tdp_apu(hw)):
        return raw, []
    enc = _detect_xml_encoding(raw)
    text = _decode_encoded_xml(raw, enc)
    out = text
    changes: list[str] = []

    tiers = {"LOW", "MEDIUM", "HIGH", "MAX"}
    if preset_norm in ("performance", "battery"):
        ssao_tgt, shd_tgt, vol_tgt = "LOW", "LOW", "LOW"
    elif preset_norm == "quality":
        ssao_tgt, shd_tgt, vol_tgt = "HIGH", "HIGH", "MEDIUM"
    else:
        ssao_tgt, shd_tgt, vol_tgt = "MEDIUM", "MEDIUM", "LOW"

    rules = [
        ("SSAO", tiers - {ssao_tgt}, ssao_tgt),
        ("ShadowQuality", tiers - {shd_tgt}, shd_tgt),
        ("VolumetricEffectQuality", tiers - {vol_tgt}, vol_tgt),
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


def tune_witcher3_dx12_settings(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """Tune The Witcher 3 `dx12user.settings` according to HardwareProfile and `--preset`."""
    preset_norm = parse_optimize_preset(preset)
    out = text
    changes: list[str] = []
    desired_pairs: list[tuple[str, set[str] | None, str]] = [("LimitFPS", None, "0")]
    if _hw_attr(hw, "flag_ray_tracing", False) or _is_handheld_or_low_tdp_apu(hw):
        desired_pairs.append(("EnableRT", {"true", "1"}, "false"))
    if _hw_attr(hw, "flag_high_presets_in_heavy_games", False) or _is_handheld_or_low_tdp_apu(hw):
        desired_pairs.extend([
            ("HairWorksLevel", {"1", "2", "3"}, "0"),
            ("VSync", {"true", "1"}, "false"),
            ("MotionBlurIntensity", None, "0"),
            ("DLSSGMode", None, "0"),
            ("FSRFramegen", None, "0"),
        ])
    if _is_handheld_or_low_tdp_apu(hw):
        if preset_norm == "performance":
            fsr2_q, aniso, downscale = "3", "8", "1"
        elif preset_norm == "quality":
            fsr2_q, aniso, downscale = "1", "16", "0"
        else:
            fsr2_q, aniso, downscale = "2", "8", "1"
        desired_pairs.extend([
            ("FSR2Quality", {"0", "1", "2", "3", "4"} - {fsr2_q}, fsr2_q),
            ("MaxTextureAnizotropy", {"1", "2", "4", "8", "16"} - {aniso}, aniso),
            ("TextureDownscale", {"0", "1", "2", "3"} - {downscale}, downscale),
            ("DetailTextureDownscale", {"0", "1", "2", "3"} - {downscale}, downscale),
            ("AtlasTextureDownscale", {"0", "1", "2", "3"} - {downscale}, downscale),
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


def tune_oblivion_engine_ini(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """Tune Oblivion Remastered UE5 `Engine.ini` `[SystemSettings]`."""
    preset_norm = parse_optimize_preset(preset)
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
    if _hw_attr(hw, "flag_ray_tracing", False) or _is_handheld_or_low_tdp_apu(hw):
        desired.append(("r.Lumen.HardwareRayTracing", "0"))
    if _hw_attr(hw, "flag_high_presets_in_heavy_games", False) or _is_handheld_or_low_tdp_apu(hw):
        fog_grid = "8" if preset_norm == "quality" else "16"
        desired.append(("r.VolumetricFog.GridPixelSize", fog_grid))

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


def _oblivion_scalability_targets(preset_norm: str) -> dict[str, tuple[str, str]]:
    if preset_norm in ("performance", "battery"):
        pairs = (
            ("sg.ResolutionQuality", "50"),
            ("sg.ViewDistanceQuality", "0"),
            ("sg.ShadowQuality", "0"),
            ("sg.GlobalIlluminationQuality", "0"),
            ("sg.ReflectionQuality", "0"),
            ("sg.FoliageQuality", "0"),
            ("sg.TextureQuality", "1"),
        )
    elif preset_norm == "quality":
        pairs = (
            ("sg.ResolutionQuality", "65"),
            ("sg.ViewDistanceQuality", "2"),
            ("sg.ShadowQuality", "1"),
            ("sg.GlobalIlluminationQuality", "1"),
            ("sg.ReflectionQuality", "1"),
            ("sg.FoliageQuality", "1"),
            ("sg.TextureQuality", "2"),
        )
    else:
        pairs = (
            ("sg.ResolutionQuality", "50"),
            ("sg.ViewDistanceQuality", "1"),
            ("sg.ShadowQuality", "0"),
            ("sg.GlobalIlluminationQuality", "0"),
            ("sg.ReflectionQuality", "0"),
            ("sg.FoliageQuality", "0"),
            ("sg.TextureQuality", "2"),
        )
    return {k.lower(): (k, v) for k, v in pairs}


def tune_oblivion_game_user_settings_ini(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """
    Clear hidden in-game FPS cap and double V-Sync in Oblivion Remastered
    `GameUserSettings.ini`, and tune `[ScalabilityGroups]` on handhelds.
    """
    preset_norm = parse_optimize_preset(preset)
    sg_targets = _oblivion_scalability_targets(preset_norm) if _is_handheld_or_low_tdp_apu(hw) else {}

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

        if sec == "scalabilitygroups" and sg_targets and "=" in ln and not ln.lstrip().startswith((";", "#")):
            k_raw, v_raw = ln.split("=", 1)
            k_low = k_raw.strip().lower()
            v = v_raw.strip()
            if k_low in sg_targets:
                canon_k, want_v = sg_targets[k_low]
                try:
                    same_num = abs(float(v) - float(want_v)) <= 1e-6
                except ValueError:
                    same_num = (v == want_v)
                if not same_num:
                    out.append(f"{canon_k}={want_v}")
                    changes.append(f"Oblivion GameUserSettings.ini `{canon_k}`: `{v}` -> `{want_v}`")
                else:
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


def tune_gow_settings_ini(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """Tune God of War `settings.ini` (disable NVIDIA LatencyStats on AMD, VSync/FPSLimit, and handheld preset)."""
    preset_norm = parse_optimize_preset(preset)
    out = text
    changes: list[str] = []
    rules: list[tuple[str, str]] = [("Vsync", "Off"), ("TripleBuffering", "Off"), ("FPSLimit", "Off")]
    if _hw_attr(hw, "gpu_vendor") != "nvidia":
        rules.insert(0, ("LatencyStats", "Off"))
    if _is_handheld_or_low_tdp_apu(hw):
        if preset_norm == "performance":
            rules.extend([("DLSSQuality", "Performance"), ("ShadowQuality", "Low")])
        elif preset_norm == "quality":
            rules.extend([("DLSSQuality", "Quality"), ("ShadowQuality", "Original")])
        else:
            rules.extend([("DLSSQuality", "Balanced"), ("ShadowQuality", "Low")])

    for key, target in rules:
        pat = re.compile(rf"(?im)^({re.escape(key)}=)([^\s;\r\n]+)")
        m = pat.search(out)
        if m and m.group(2).strip().lower() != target.lower():
            old_v = m.group(2).strip()
            out = pat.sub(rf"\g<1>{target}", out, count=1)
            changes.append(f"God of War `{key}`: `{old_v}` -> `{target}`")
    return (out if changes else text), changes


def tune_got_user_reg(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """
    Tune Ghost of Tsushima Wine `user.reg` (`Graphics` key) while strictly
    preserving 8-digit lowercase hex `dword:00000000` formatting.
    """
    preset_norm = parse_optimize_preset(preset)
    eol = "\r\n" if "\r\n" in text else "\n"
    had_nl = text.endswith("\n")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    if had_nl and lines and lines[-1] == "":
        lines.pop()

    desired: dict[str, int] = {
        "VSync": 0,
        "FrameGen": 0,
        "DLSSG": 0,
        "AntilagMode": 0,
        "MotionBlurScale": 0,
        "FilmGrainStrength": 0,
    }
    clamp_max_keys: dict[str, int] = {}
    if _hw_attr(hw, "gpu_vendor") == "amd":
        desired["AsyncCompute"] = 1
    if _hw_attr(hw, "flag_high_presets_in_heavy_games", False) or _is_handheld_or_low_tdp_apu(hw):
        desired["Vignette"] = 0
        desired["LensFlares"] = 0
        if preset_norm in ("performance", "battery"):
            desired["ShadowQuality"] = 0
            desired["VolumetricFogQuality"] = 0
            desired["ScreenSpaceReflections"] = 0
            desired["DOFQuality"] = 0
            desired["TextureQuality"] = 1
            desired["TextureFiltering"] = 3
        elif preset_norm == "quality":
            desired["ShadowQuality"] = 1
            desired["VolumetricFogQuality"] = 1
            desired["ScreenSpaceReflections"] = 1
            desired["DOFQuality"] = 1
            desired["TextureQuality"] = 2
            desired["TextureFiltering"] = 4
            clamp_max_keys = {"ScreenSpaceReflections": 1, "DOFQuality": 1}
        else:
            desired["ShadowQuality"] = 0
            desired["VolumetricFogQuality"] = 0
            desired["ScreenSpaceReflections"] = 0
            desired["DOFQuality"] = 0
            desired["TextureQuality"] = 2
            desired["TextureFiltering"] = 3
            clamp_max_keys = {"ShadowQuality": 1, "VolumetricFogQuality": 1}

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
                if k in clamp_max_keys and cur_val <= clamp_max_keys[k]:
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


def tune_gtav_settings_xml(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """
    Tune Grand Theft Auto V Enhanced `settings.xml` (clears VSync, FrameLimit,
    double FrameGen, Reflex on non-NVIDIA, RT on handhelds, and scales FSR3/DLSS/AF/textures).
    """
    preset_norm = parse_optimize_preset(preset)
    out = text
    changes: list[str] = []
    targets: list[tuple[str, str]] = [
        ("VSync", "0"),
        ("FrameLimit", "0"),
        ("FrameGenType", "0"),
    ]
    if _hw_attr(hw, "gpu_vendor") != "nvidia":
        targets.append(("ReflexMode", "0"))
    if _hw_attr(hw, "flag_ray_tracing", False) or _is_handheld_or_low_tdp_apu(hw):
        targets.extend([
            ("Raytracing_Enabled", "false"),
            ("RTShadows_Enabled", "false"),
            ("RTAmbientOcclusion_Enabled", "false"),
            ("RTReflection_Enabled", "false"),
            ("RTIndirectDiffuse_Enabled", "false"),
        ])
    if _is_handheld_or_low_tdp_apu(hw):
        targets.append(("MotionBlurStrength", "0.000000"))
        if preset_norm == "performance":
            targets.extend([
                ("ResScalingType", "3"),
                ("fsr3Quality", "3"),
                ("dlssQuality", "3"),
                ("TextureQuality", "1"),
                ("AnisotropicFiltering", "8"),
                ("ShadowQuality", "0"),
            ])
        elif preset_norm == "quality":
            targets.extend([
                ("ResScalingType", "3"),
                ("fsr3Quality", "1"),
                ("dlssQuality", "1"),
                ("TextureQuality", "2"),
                ("AnisotropicFiltering", "16"),
                ("ShadowQuality", "1"),
            ])
        else:
            targets.extend([
                ("ResScalingType", "3"),
                ("fsr3Quality", "2"),
                ("dlssQuality", "2"),
                ("TextureQuality", "1"),
                ("AnisotropicFiltering", "8"),
                ("ShadowQuality", "1"),
            ])

    for tag, desired in targets:
        pat = re.compile(rf'(<{re.escape(tag)}\s+value=")([^"]+)(")', re.I)
        m = pat.search(out)
        if not m:
            continue
        cur_v = m.group(2).strip()
        if tag == "MotionBlurStrength":
            try:
                is_same = float(cur_v) == 0.0
            except ValueError:
                is_same = (cur_v.lower() == desired.lower())
        else:
            is_same = (cur_v.lower() == desired.lower())
        if not is_same:
            out = pat.sub(rf"\g<1>{desired}\3", out, count=1)
            changes.append(f"GTA V Enhanced `{tag}`: `{cur_v}` -> `{desired}`")

    return (out if changes else text), changes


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


def _cyberpunk_handheld_targets(preset_norm: str) -> tuple[tuple[str, Any, int | None], ...]:
    if preset_norm == "performance":
        fsr4 = ("Performance", 4)
        aniso, shd, decals, sss, lod = 8, "Low", "Low", "Low", "Low"
    elif preset_norm == "quality":
        fsr4 = ("Quality", 2)
        aniso, shd, decals, sss, lod = 16, "Medium", "Medium", "Medium", "Medium"
    else:
        fsr4 = ("Balanced", 3)
        aniso, shd, decals, sss, lod = 8, "Low", "Low", "Low", "Low"
    return (
        ("FSR4", fsr4[0], fsr4[1]),
        ("Anisotropy", aniso, None),
        ("ShadowMeshQuality", shd, None),
        ("VolumetricCloudsQuality", "Off", None),
        ("MaxDynamicDecals", decals, None),
        ("ScreenSpaceReflectionsQuality", "Off", None),
        ("SubsurfaceScatteringQuality", sss, None),
        ("MirrorQuality", "Low", None),
        ("LODPreset", lod, None),
        ("MotionBlur", "Off", None),
        ("HDDMode2", "Off", None),
        ("RyzenSMTUtilization", "On", None),
        ("FSR_AntiLag2Mode", "Disabled", None),
    )


_CYBERPUNK_HANDHELD_TARGETS = _cyberpunk_handheld_targets(DEFAULT_OPTIMIZE_PRESET)


def _detect_json_indent(text: str, default: int = 4) -> int:
    for ln in text.splitlines():
        m = re.match(r"^( +)\"", ln)
        if m:
            width = len(m.group(1))
            if width in (2, 4):
                return width
            break
    return default


def tune_cyberpunk_user_settings_json(
    text: str,
    hw: Any,
    preset: str = DEFAULT_OPTIMIZE_PRESET,
) -> tuple[str, list[str]]:
    """
    Tune Cyberpunk 2077 `UserSettings.json` for handhelds / <=20 W shared-TDP APUs,
    synchronizing both `value` and `index` (`values.index(want)`, or dynamic `FSR4`
    indices `2=Quality`, `3=Balanced`, `4=Performance`).
    Leaves desktop / high-TDP dGPU rigs untouched.
    """
    preset_norm = parse_optimize_preset(preset)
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
    target_map = {name: (want, fb_idx) for name, want, fb_idx in _cyberpunk_handheld_targets(preset_norm)}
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


def tune_heroic_game_config_json(
    text: str,
    game_filters: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Disable `verboseLogs` and strip leftover `-benchmark` / `--launcher-skip` flags in Heroic `GamesConfig/*.json`."""
    filters = parse_game_filter(game_filters) if game_filters else []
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

    entries: list[tuple[str, str, dict[str, Any]]] = []
    for k, v in doc.items():
        if isinstance(v, dict) and any(
            fld in v for fld in ("wineVersion", "verboseLogs", "launcherArgs", "targetExe", "winePrefix")
        ):
            label = os.path.basename(str(v.get("targetExe") or v.get("winePrefix") or k).rstrip("/\\")) or str(k)
            blob = f"{k} {label} {v.get('winePrefix') or ''} {v.get('targetExe') or ''}"
            entries.append((label, blob, v))
    if not entries and any(fld in doc for fld in ("wineVersion", "verboseLogs", "launcherArgs")):
        blob = f"game {doc.get('winePrefix') or ''} {doc.get('targetExe') or ''}"
        entries.append(("game", blob, doc))

    for label, blob, entry in entries:
        if filters and not matches_game_filter(blob, filters):
            continue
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


def tune_localconfig_vdf(
    text: str,
    game_filters: list[str] | None = None,
    appid_names: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Clean stale `~/lsfg`, `DISABLE_LSFG`, and `-benchmark` tokens across `localconfig.vdf`."""
    filters = parse_game_filter(game_filters) if game_filters else []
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
            appid = stack[-1] if stack else "app"
            if filters:
                appid_str = str(appid or "")
                appid_tokens: list[str] = [appid_str]
                if appid_str in STEAM_APPID_TO_CANONICAL_NAMES:
                    appid_tokens.extend(STEAM_APPID_TO_CANONICAL_NAMES[appid_str])
                if appid_names and appid_str in appid_names:
                    appid_tokens.append(appid_names[appid_str])
                if not matches_game_filter(appid_tokens, filters):
                    out.append(ln)
                    continue
            raw_val = m_kv.group(2)
            unesc = raw_val.replace('\\"', '"').replace("\\\\", "\\")
            cleaned, diffs = clean_launch_option_string(unesc)
            if diffs:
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


def _discover_steam_appid_names(steam_libs: list[Path]) -> dict[str, str]:
    """Read installed Steam `appmanifest_<appid>.acf` titles (1-level glob; never traverses `compatdata`)."""
    names: dict[str, str] = {}
    for lib in steam_libs:
        for acf_str in sorted(glob.glob(str(lib / "steamapps/appmanifest_*.acf"))):
            acf_p = Path(acf_str)
            m_id = re.match(r"^appmanifest_(\d+)\.acf$", acf_p.name, re.I)
            if not m_id or not acf_p.is_file():
                continue
            appid = m_id.group(1)
            if appid in names:
                continue
            try:
                txt = acf_p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            m_name = re.search(r'(?m)^\s*"name"\s+"((?:\\.|[^"\\])+)"', txt)
            m_dir = re.search(r'(?m)^\s*"installdir"\s+"((?:\\.|[^"\\])+)"', txt)
            parts = [m.group(1) for m in (m_name, m_dir) if m]
            if parts:
                names[appid] = " ".join(parts)
    return names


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


def _discover_gtav_settings_xml(home: Path, steam_libs: list[Path]) -> list[Path]:
    """
    Locate GTA V Enhanced `settings.xml` across Heroic prefixes and Steam `compatdata`
    using explicit non-recursive paths only (never traverses `dosdevices/z:`),
    deduplicating symlinked `pfx/` and `users/*` aliases via `.resolve()`.
    """
    rel_gta = "drive_c/users/steamuser/Documents/Rockstar Games/GTAV Enhanced/settings.xml"
    raw_cands: list[Path] = [
        home / "Games/Heroic/Prefixes/default/Grand Theft Auto V Enhanced/pfx" / rel_gta,
        home / "Games/Heroic/Prefixes/default/Grand Theft Auto V Enhanced" / rel_gta,
    ]
    for pat in (
        str(home / "Games/Heroic/Prefixes/*/Grand Theft Auto V*/pfx/drive_c/users/*/Documents/Rockstar Games/GTAV Enhanced/settings.xml"),
        str(home / "Games/Heroic/Prefixes/*/Grand Theft Auto V*/drive_c/users/*/Documents/Rockstar Games/GTAV Enhanced/settings.xml"),
        str(home / "Games/Heroic/Prefixes/*/*GTA*/pfx/drive_c/users/*/Documents/Rockstar Games/GTAV Enhanced/settings.xml"),
        str(home / "Games/Heroic/Prefixes/*/*GTA*/drive_c/users/*/Documents/Rockstar Games/GTAV Enhanced/settings.xml"),
    ):
        for hit in sorted(glob.glob(pat)):
            raw_cands.append(Path(hit))
    for lib in steam_libs:
        for appid in ("3240220", "271590"):
            raw_cands.append(lib / "steamapps/compatdata" / appid / "pfx" / rel_gta)

    found: list[Path] = []
    seen_real: set[Path] = set()
    for cand in raw_cands:
        if cand.is_file():
            real_p = cand.resolve()
            if real_p not in seen_real:
                seen_real.add(real_p)
                found.append(cand)
    return found


def _optiscaler_game_match_blob(ini_p: Path, home: Path, steam_libs: list[Path]) -> str:
    roots = [*(lib / "steamapps/common" for lib in steam_libs), home / "Games/Heroic"]
    for root in roots:
        try:
            return ini_p.relative_to(root).as_posix()
        except ValueError:
            pass
        try:
            return ini_p.resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            pass
    return "/".join(ini_p.parts[-3:])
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
    preset: str | None = None,
    game_filter: list[str] | tuple[str, ...] | str | None = None,
) -> dict[str, Any]:
    """
    Inspect and optionally optimize MAKO profiles, per-game graphics configs,
    and Steam launch options under `home_dir` (defaults to `Path.home()`).
    """
    selected = parse_optimize_only(only)
    preset_norm = parse_optimize_preset(preset)
    filters = parse_game_filter(game_filter)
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
            new_txt, diffs = tune_mako_conf_toml(txt, hw, preset=preset_norm, game_filters=filters)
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
        if matches_game_filter("rdr2", filters):
            for p in find_compat("1174180", "drive_c/users/steamuser/Documents/Rockstar Games/Red Dead Redemption 2/Settings/system.xml"):
                if is_anticheat_path(p):
                    continue
                txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_rdr2_system_xml(txt, hw, preset=preset_norm)
                if diffs:
                    pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Sekiro (BOM-less UTF-16LE preserved!)
        if matches_game_filter("sekiro", filters):
            for p in find_compat("814380", "drive_c/users/steamuser/AppData/Roaming/Sekiro/GraphicsConfig.xml"):
                raw = p.read_bytes()
                new_raw, diffs = tune_sekiro_graphics_xml_bytes(raw, hw, preset=preset_norm)
                if diffs:
                    pending_writes.append((p, new_raw, diffs, "games"))

        # The Witcher 3
        if matches_game_filter("witcher3", filters):
            for p in find_compat("292030", "drive_c/users/steamuser/Documents/The Witcher 3/dx12user.settings"):
                txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_witcher3_dx12_settings(txt, hw, preset=preset_norm)
                if diffs:
                    pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Oblivion Remastered (UE5 Engine.ini + GameUserSettings.ini)
        if matches_game_filter("oblivion", filters):
            for rel_ob in (
                "drive_c/users/steamuser/Documents/My Games/Oblivion Remastered/Saved/Config/Windows/Engine.ini",
                "drive_c/users/steamuser/AppData/Local/OblivionRemastered/Saved/Config/Windows/Engine.ini",
            ):
                for p in find_compat("2623190", rel_ob):
                    txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                    new_txt, diffs = tune_oblivion_engine_ini(txt, hw, preset=preset_norm)
                    if diffs:
                        pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

            for rel_gus in (
                "drive_c/users/steamuser/Documents/My Games/Oblivion Remastered/Saved/Config/Windows/GameUserSettings.ini",
                "drive_c/users/steamuser/AppData/Local/OblivionRemastered/Saved/Config/Windows/GameUserSettings.ini",
            ):
                for p in find_compat("2623190", rel_gus):
                    txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                    new_txt, diffs = tune_oblivion_game_user_settings_ini(txt, hw, preset=preset_norm)
                    if diffs:
                        pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Cyberpunk 2077 (`UserSettings.json` - handheld / <=20 W APU profiles only)
        if matches_game_filter("cyberpunk", filters):
            for cp_p in _discover_cyberpunk_user_settings(home, steam_libs):
                if is_anticheat_path(cp_p):
                    continue
                txt = cp_p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_cyberpunk_user_settings_json(txt, hw, preset=preset_norm)
                if diffs:
                    pending_writes.append((cp_p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # GTA V Enhanced (`settings.xml` across Heroic & Steam compatdata)
        if matches_game_filter("gtav", filters):
            for gta_p in _discover_gtav_settings_xml(home, steam_libs):
                if is_anticheat_path(gta_p):
                    continue
                txt = gta_p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_gtav_settings_xml(txt, hw, preset=preset_norm)
                if diffs:
                    pending_writes.append((gta_p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # God of War
        if matches_game_filter("gow", filters):
            for lib in steam_libs:
                gow_p = lib / "steamapps/common/GodOfWar/settings.ini"
                if gow_p.is_file():
                    txt = gow_p.read_bytes().decode("utf-8", errors="surrogateescape")
                    new_txt, diffs = tune_gow_settings_ini(txt, hw, preset=preset_norm)
                    if diffs:
                        pending_writes.append((gow_p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Ghost of Tsushima (`user.reg` - guarded against active wineserver!)
        if matches_game_filter("tsushima", filters):
            for p in find_compat("2215430", "user.reg"):
                txt = p.read_bytes().decode("utf-8", errors="surrogateescape")
                new_txt, diffs = tune_got_user_reg(txt, hw, preset=preset_norm)
                if diffs:
                    if ws_active:
                        record_skip(f"Ghost of Tsushima `{p}`", p, "games", "`wineserver` is running", diffs)
                    else:
                        pending_writes.append((p, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "games"))

        # Nine Sols (`user.reg` - guarded against active wineserver!)
        if matches_game_filter("ninesols", filters):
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
        appid_names = _discover_steam_appid_names(steam_libs) if filters else None
        for vdf_str in sorted(glob.glob(str(steam_root / "userdata/*/config/localconfig.vdf"))):
            vp = Path(vdf_str)
            if not vp.is_file():
                continue
            txt = vp.read_bytes().decode("utf-8", errors="surrogateescape")
            new_txt, diffs = tune_localconfig_vdf(txt, game_filters=filters, appid_names=appid_names)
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
                new_txt, diffs = tune_heroic_game_config_json(txt, game_filters=filters)
                if diffs:
                    pending_writes.append((hp, new_txt.encode("utf-8", errors="surrogateescape"), diffs, "heroic"))

    # 5. Active OptiScaler.ini log & watermark hygiene (skips HelixSR-Scaler-backup/ and ~/Games/Heroic/ root)
    if "optiscaler-logs" in selected:
        for ini_p in _discover_active_optiscaler_inis(home, steam_libs):
            if filters and not matches_game_filter(_optiscaler_game_match_blob(ini_p, home, steam_libs), filters):
                continue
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
            "preset": preset_norm,
            "game_filter": filters,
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
                "preset": preset_norm,
                "game_filter": filters,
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
        "preset": preset_norm,
        "game_filter": filters,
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
    preset: str = DEFAULT_OPTIMIZE_PRESET,
    game_filter: list[str] | tuple[str, ...] | str | None = None,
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
    preset_norm = parse_optimize_preset(preset)
    filters = parse_game_filter(game_filter)
    hw_dict = hw if isinstance(hw, dict) else (asdict(hw) if hw is not None else {})
    res = _invoke_remote_optimizer(
        host,
        key,
        known_hosts,
        port,
        timeout,
        batch_mode,
        {
            "action": "optimize",
            "hw": hw_dict,
            "only": only,
            "dry_run": dry_run,
            "preset": preset_norm,
            "game_filter": filters,
        },
    )

    if as_json:
        print(json.dumps({"host": host, "command": "optimize", **res}, indent=2))
        return 0

    hw_name = hw_dict.get("display_name") or host
    print(
        format_optimize_report(
            hw_name=hw_name,
            host=host,
            res=res,
            only=only,
            dry_run=dry_run,
            preset=preset_norm,
            game_filter=filters,
        )
    )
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
    preset: str | None = None,
    game_filter: list[str] | tuple[str, ...] | str | None = None,
) -> str:
    """Render a clear, non-contradictory terminal report for `steamos-tune optimize`."""
    selected = parse_optimize_only(only)
    preset_norm = parse_optimize_preset(preset or res.get("preset"))
    raw_gf = game_filter if game_filter is not None else res.get("game_filter")
    filters = parse_game_filter(raw_gf) if raw_gf else []

    labels = [_SCOPE_LABELS[k] for k in VALID_OPTIMIZE_COMPONENTS if k in selected]
    if len(labels) == 1:
        scope_str = labels[0]
    elif len(labels) == 2:
        scope_str = f"{labels[0]} and {labels[1]}"
    else:
        scope_str = f"{', '.join(labels[:-1])}, and {labels[-1]}"

    meta_parts = [hw_name, f"preset: {preset_norm}"]
    if filters:
        meta_parts.append(f"games: {', '.join(filters)}")
    lines = [f"=== steamos-tune :: Optimization {'Plan' if dry_run else 'Report'} ({' | '.join(meta_parts)}) ==="]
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
                    preset=payload.get("preset"),
                    game_filter=payload.get("game_filter"),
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
