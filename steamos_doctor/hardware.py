"""
Hardware abstraction layer for steamos-doctor.

Maps raw remote hardware telemetry (DMI product/family/version/chassis, GPU PCI
vendor/device, DRM panel modes & EDID refresh rate) into a typed HardwareProfile
so audit thresholds, MAKO guidance, and micro-benchmark dimensions adapt cleanly:
  - Steam Deck OLED (Galileo, 1280x800 @ 90 Hz, 15 W Van Gogh RDNA2)
  - Steam Deck LCD  (Jupiter, 1280x800 @ 60 Hz, 15 W Aerith RDNA2)
  - Third-party PC handhelds (ROG Ally, Legion Go / Go S, Ayaneo, GPD, Claw, etc.)
  - Linux laptops (distinct from low-TDP handhelds)
  - Steam Machines / Desktop Linux gaming rigs
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import struct
from typing import Any

# Known portrait-mounted handheld panels that report HxW in DRM sysfs
HANDHELD_PORTRAIT_PANELS = {
    (720, 1280),
    (800, 1280),
    (900, 1600),
    (1080, 1920),
    (1200, 1920),
    (1440, 2560),
    (1600, 2560),
}

# Known third-party PC handheld DMI product/family/version substrings & OEM model prefixes
HANDHELD_DMI_HINTS = (
    "rog ally",
    "rc71l",       # ASUS ROG Ally
    "rc72la",      # ASUS ROG Ally X
    "rc73",        # ASUS ROG Xbox Ally
    "legion go",
    "83e1",        # Lenovo Legion Go
    "83l3",        # Lenovo Legion Go S (SteamOS/Windows)
    "83n6",        # Lenovo Legion Go S Z1E
    "83n0",        # Lenovo Legion Go 2
    "83n1",        # Lenovo Legion Go 2
    "ayaneo",
    "aya neo",
    "air plus",
    "next lite",
    "gpd win",
    "g1617",       # GPD Win 3
    "g1618",       # GPD Win 4
    "g1619",       # GPD Win Mini / Max
    "onexplayer",
    "onexfly",
    "msi claw",
    "claw a1m",
    "claw 8",
    "claw 7",
    "a2vm",
    "zotac zone",
    "zotac gaming zone",
    "g0a1w",
    "nitro blaze",
    "core hs",
    "orangepi neo",
    "aokzoe",
    "win600",
)

# Friendly model names when DMI only exposes bare OEM SKU codes
_HANDHELD_SKU_NAMES: tuple[tuple[str, str], ...] = (
    ("83e1", "Lenovo Legion Go"),
    ("83l3", "Lenovo Legion Go S"),
    ("83n6", "Lenovo Legion Go S"),
    ("83n0", "Lenovo Legion Go 2"),
    ("83n1", "Lenovo Legion Go 2"),
    ("rc72la", "ASUS ROG Ally X"),
    ("rc71l", "ASUS ROG Ally"),
    ("rc73", "ASUS ROG Ally"),
    ("g1618", "GPD Win 4"),
    ("g1619", "GPD Win Mini/Max"),
    ("g1617", "GPD Win 3"),
)

# SMBIOS chassis types that indicate a standard laptop/notebook (NOT a handheld)
LAPTOP_CHASSIS_TYPES = {"8", "9", "10", "14", "31", "32"}  # Portable/Laptop/Notebook/SubNotebook/Convertible/Detachable

# Handheld OS edition tokens (Bazzite-Deck, CachyOS Handheld, Nobara SteamDeck, etc.)
_HANDHELD_OS_VARIANTS = {"handheld", "steamdeck", "deck"}
_HANDHELD_OS_IMAGE_HINTS = ("bazzite-deck", "bazzite-ally", "bazzite-legion", "handheld", "-deck")

# Standard CTA-861 VIC -> (width, height, refresh_hz) progressive timings
_CEA_VIC_TIMINGS: dict[int, tuple[int, int, int]] = {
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


@dataclass(frozen=True)
class HardwareProfile:
    """Normalized hardware capabilities and tuning policy for a target device."""

    id: str
    display_name: str
    form_factor: str  # "handheld" | "laptop" | "desktop"
    gpu_vendor: str   # "amd" | "nvidia" | "intel" | "unknown"
    is_steamos: bool
    shared_apu_tdp_w: int | None
    default_width: int
    default_height: int
    default_refresh_hz: int
    refresh_detected: bool
    # MAKO FG tuning thresholds
    flag_quality_flow1_heavy: bool
    recommended_mako_mode: str
    recommended_flow_scale: float
    # Gaming config thresholds
    flag_ray_tracing: bool
    flag_high_presets_in_heavy_games: bool
    ntsync_tdp_headroom_note: bool

    @property
    def is_steam_deck(self) -> bool:
        return self.id in ("steam_deck_oled", "steam_deck_lcd")

    @property
    def is_handheld(self) -> bool:
        return self.form_factor == "handheld"

    @property
    def resolution_str(self) -> str:
        suffix = "" if self.refresh_detected else "~"
        return f"{self.default_width}x{self.default_height}@{suffix}{self.default_refresh_hz}Hz"


def _parse_dtd_18(dtd: bytes) -> tuple[int, int, int] | None:
    """Parse an 18-byte EDID Detailed Timing Descriptor into (h_active, v_active, refresh_hz)."""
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
    h_total = h_active + h_blank
    v_total = v_active + v_blank
    hz = round((pclk_10khz * 10000.0) / (h_total * v_total))
    return (h_active, v_active, hz) if 24 <= hz <= 480 else None


def parse_edid_refresh_bytes(raw: bytes) -> int | None:
    """
    Parse maximum native-resolution refresh rate from raw EDID bytes.

    Inspects all 4 base-block 18-byte DTD slots (bytes 54..125) plus CEA-861 (0x02)
    and DisplayID 1.x/2.0 (0x70) extension blocks so 90 Hz OLED and 120/144 Hz
    handheld panels that advertise 60 Hz in DTD #0 still report their true peak Hz.
    """
    if len(raw) < 72 or raw[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return None

    modes: list[tuple[int, int, int]] = []
    base_limit = min(len(raw), 128)
    for off in (54, 72, 90, 108):
        if off + 18 <= base_limit:
            m = _parse_dtd_18(raw[off : off + 18])
            if m:
                modes.append(m)

    native_dims: set[tuple[int, int]] = set()
    if modes:
        native_dims = {(modes[0][0], modes[0][1]), (modes[0][1], modes[0][0])}

    for blk_start in range(128, len(raw) - 127, 128):
        ext = raw[blk_start : blk_start + 128]
        tag = ext[0]
        if tag == 0x02:  # CEA-861 / CTA-861 extension
            dtd_off = ext[2]
            if 4 <= dtd_off <= 127:
                pos = 4
                while pos < dtd_off:
                    hdr = ext[pos]
                    btag = (hdr >> 5) & 0x07
                    blen = hdr & 0x1F
                    if pos + 1 + blen > dtd_off:
                        break
                    if btag == 2:  # Video Data Block (SVDs)
                        for svd in ext[pos + 1 : pos + 1 + blen]:
                            vic = svd if (128 <= svd <= 219) else (svd & 0x7F)
                            if vic in _CEA_VIC_TIMINGS:
                                modes.append(_CEA_VIC_TIMINGS[vic])
                    pos += 1 + blen
                off = dtd_off
                while off + 18 <= 127:
                    m = _parse_dtd_18(ext[off : off + 18])
                    if m:
                        modes.append(m)
                    off += 18
        elif tag == 0x70:  # DisplayID 1.x / 2.0 extension
            payload_len = ext[2]
            end = min(5 + payload_len, 126)
            pos = 5
            while pos + 3 <= end:
                btag, _brev, blen = ext[pos], ext[pos + 1], ext[pos + 2]
                if pos + 3 + blen > end:
                    break
                if btag in (0x03, 0x22):  # Type I (10 kHz) or Type VII (1 kHz) Detailed Timing
                    unit_hz = 1000.0 if btag == 0x22 else 10000.0
                    off = pos + 3
                    while off + 20 <= pos + 3 + blen:
                        d = ext[off : off + 20]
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


def parse_edid_refresh(edid_path: str | os.PathLike[str]) -> int | None:
    """Read raw EDID file from sysfs and return peak native refresh rate in Hz."""
    try:
        return parse_edid_refresh_bytes(Path(edid_path).read_bytes())
    except OSError:
        return None


def _read_sysfs_text(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def detect_drm_hardware(drm_root: str | os.PathLike[str] = "/sys/class/drm") -> dict[str, Any]:
    """
    Select the primary render GPU card from sysfs without leaking state across cards.

    Prefers discrete GPUs (e.g. NVIDIA RTX on hybrid Optimus laptops) for render GPU
    selection, prioritizes internal eDP/DSI panels over external DP/HDMI monitors when
    docked, and inherits internal laptop eDP panel geometry on muxless hybrid setups.
    """
    root = Path(drm_root)
    candidates: list[tuple[int, dict[str, Any]]] = []
    internal_panel_fallback: tuple[int | None, int | None, int | None] | None = None

    try:
        entries = sorted(os.listdir(root))
    except OSError:
        entries = []

    for name in entries:
        if not re.fullmatch(r"card\d+", name):
            continue
        card = root / name
        dev = card / "device"
        vendor = (_read_sysfs_text(dev / "vendor") or "").strip().lower()
        device = (_read_sysfs_text(dev / "device") or "").strip().lower()
        if not vendor:
            continue
        busy_path = dev / "gpu_busy_percent"
        busy_ok = os.access(busy_path, os.R_OK)

        conns: list[tuple[int, int | None, int | None, int | None]] = []
        try:
            for sub in sorted(card.iterdir()):
                if not sub.name.startswith(name + "-"):
                    continue
                status = (_read_sysfs_text(sub / "status") or "").strip()
                if status != "connected":
                    continue
                low_name = sub.name.lower()
                is_internal = any(tok in low_name for tok in ("edp", "dsi", "lvds"))
                modes = (_read_sysfs_text(sub / "modes") or "").splitlines()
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

        # Discrete NVIDIA (0x10de) always outscores an iGPU with eDP on Optimus laptops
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

        candidates.append(
            (
                score,
                {
                    "drm_card": name,
                    "gpu_pci_vendor": vendor,
                    "gpu_pci_device": device or None,
                    "gpu_busy_readable": busy_ok,
                    "panel_width": pw,
                    "panel_height": ph,
                    "panel_refresh_hz": hz,
                },
            )
        )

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


def _detect_gpu_vendor(hw: dict[str, Any]) -> str:
    # Prioritize authoritative PCI vendor ID of the selected render GPU first
    pci_vendor = (hw.get("gpu_pci_vendor") or "").lower()
    if pci_vendor == "0x10de":
        return "nvidia"
    if pci_vendor == "0x1002":
        return "amd"
    if pci_vendor == "0x8086":
        return "intel"

    # Fallback to non-software vulkaninfo device lines
    vulkan_lines = [
        line.lower()
        for line in (hw.get("vulkan_summary") or [])
        if "llvmpipe" not in line.lower() and "lavapipe" not in line.lower()
    ]
    blob = " ".join(vulkan_lines)
    if "nvidia" in blob:
        return "nvidia"
    if "amd" in blob or "radv" in blob or "radeon" in blob:
        return "amd"
    if "intel" in blob or "anv" in blob:
        return "intel"
    return "unknown"


def _parse_panel_dims(
    hw: dict[str, Any],
    fallback: tuple[int, int, int],
    normalize_handheld_portrait: bool,
) -> tuple[int, int, int, bool]:
    w = hw.get("panel_width") or fallback[0]
    h = hw.get("panel_height") or fallback[1]
    detected_hz = hw.get("panel_refresh_hz")
    hz = detected_hz or fallback[2]
    if normalize_handheld_portrait and (w, h) in HANDHELD_PORTRAIT_PANELS:
        w, h = h, w
    return int(w), int(h), int(hz), bool(detected_hz)


def _clean_dmi_field(val: str) -> str:
    placeholder = {"default string", "to be filled by o.e.m.", "none", "invalid", "not applicable", "system product name"}
    return "" if val.strip().lower() in placeholder else val.strip()


def _resolve_handheld_label(product: str, family: str, version: str, dmi_blob: str) -> str:
    clean_family = _clean_dmi_field(family)
    clean_product = _clean_dmi_field(product)
    clean_version = _clean_dmi_field(version)

    for sku, friendly in _HANDHELD_SKU_NAMES:
        if sku in dmi_blob:
            for candidate in (clean_family, clean_version, clean_product):
                if candidate and candidate.lower() != sku and any(w in candidate.lower() for w in ("ally", "legion", "gpd", "win")):
                    return candidate
            return f"{friendly} ({sku.upper()})" if clean_product.lower() == sku else friendly

    return clean_family or clean_product or clean_version or "PC Handheld"


def resolve_hardware_profile(system_info: dict[str, Any]) -> HardwareProfile:
    """Resolve a HardwareProfile from collected remote system/hardware facts."""
    product = (system_info.get("product") or "").strip()
    family = (system_info.get("product_family") or "").strip()
    version = (system_info.get("product_version") or "").strip()
    sys_vendor = (system_info.get("sys_vendor") or "").strip()
    chassis_type = str(system_info.get("chassis_type") or "").strip()
    dmi_blob = f"{product} {family} {version} {sys_vendor}".lower()
    pci_device = (system_info.get("gpu_pci_device") or "").lower()
    gpu_vendor = _detect_gpu_vendor(system_info)

    os_id = (system_info.get("os_id") or "").strip().lower()
    os_name = (system_info.get("os_name") or "").strip().lower()
    os_variant = (system_info.get("os_variant") or "").strip().lower()
    os_image = (system_info.get("os_image") or "").strip().lower()
    is_steamos = os_id == "steamos" or "steamos" in os_name
    is_handheld_os_variant = (
        os_variant in _HANDHELD_OS_VARIANTS
        or any(tok in os_image for tok in _HANDHELD_OS_IMAGE_HINTS)
        or "handheld" in os_name
    )

    has_battery = bool(system_info.get("has_battery"))
    raw_panel = (system_info.get("panel_width"), system_info.get("panel_height"))
    has_portrait_handheld_panel = raw_panel in HANDHELD_PORTRAIT_PANELS

    # 1. Steam Deck OLED (Galileo, Van Gogh / Sephiroth 1002:1435)
    if product.lower() == "galileo" or ("valve" in sys_vendor.lower() and pci_device == "0x1435"):
        w, h, hz, hz_det = _parse_panel_dims(system_info, (1280, 800, 90), normalize_handheld_portrait=True)
        return HardwareProfile(
            id="steam_deck_oled",
            display_name="Steam Deck OLED (Galileo)",
            form_factor="handheld",
            gpu_vendor="amd",
            is_steamos=is_steamos,
            shared_apu_tdp_w=15,
            default_width=w,
            default_height=h,
            default_refresh_hz=hz,
            refresh_detected=hz_det,
            flag_quality_flow1_heavy=True,
            recommended_mako_mode="balanced",
            recommended_flow_scale=0.8,
            flag_ray_tracing=True,
            flag_high_presets_in_heavy_games=True,
            ntsync_tdp_headroom_note=True,
        )

    # 2. Steam Deck LCD (Jupiter, Aerith 1002:163f)
    if product.lower() == "jupiter" or ("valve" in sys_vendor.lower() and pci_device == "0x163f"):
        w, h, hz, hz_det = _parse_panel_dims(system_info, (1280, 800, 60), normalize_handheld_portrait=True)
        return HardwareProfile(
            id="steam_deck_lcd",
            display_name="Steam Deck LCD (Jupiter)",
            form_factor="handheld",
            gpu_vendor="amd",
            is_steamos=is_steamos,
            shared_apu_tdp_w=15,
            default_width=w,
            default_height=h,
            default_refresh_hz=hz,
            refresh_detected=hz_det,
            flag_quality_flow1_heavy=True,
            recommended_mako_mode="balanced",
            recommended_flow_scale=0.8,
            flag_ray_tracing=True,
            flag_high_presets_in_heavy_games=True,
            ntsync_tdp_headroom_note=True,
        )

    # 3. Third-party PC handhelds (DMI hints, chassis 11, portrait handheld panel, or Bazzite/CachyOS/ChimeraOS handheld edition)
    is_third_party_handheld = (
        any(k in dmi_blob for k in HANDHELD_DMI_HINTS)
        or chassis_type == "11"
        or (has_portrait_handheld_panel and (has_battery or is_steamos or is_handheld_os_variant))
        or (is_handheld_os_variant and has_battery and gpu_vendor != "nvidia" and chassis_type not in LAPTOP_CHASSIS_TYPES)
    )
    if is_third_party_handheld:
        w, h, hz, hz_det = _parse_panel_dims(system_info, (1920, 1080, 120), normalize_handheld_portrait=True)
        label = _resolve_handheld_label(product, family, version, dmi_blob)
        return HardwareProfile(
            id="handheld_generic",
            display_name=f"{label} ({gpu_vendor.upper()})",
            form_factor="handheld",
            gpu_vendor=gpu_vendor,
            is_steamos=is_steamos,
            shared_apu_tdp_w=30,
            default_width=w,
            default_height=h,
            default_refresh_hz=hz,
            refresh_detected=hz_det,
            flag_quality_flow1_heavy=True,
            recommended_mako_mode="balanced",
            recommended_flow_scale=0.8,
            flag_ray_tracing=True,
            flag_high_presets_in_heavy_games=True,
            ntsync_tdp_headroom_note=True,
        )

    # 4. Linux laptop (do NOT misclassify gaming laptops as 30 W handhelds)
    if has_battery or chassis_type in LAPTOP_CHASSIS_TYPES:
        w, h, hz, hz_det = _parse_panel_dims(system_info, (1920, 1080, 60), normalize_handheld_portrait=False)
        clean_prod = _clean_dmi_field(product) or _clean_dmi_field(family) or "Linux Laptop"
        return HardwareProfile(
            id="laptop_linux",
            display_name=f"{clean_prod} ({gpu_vendor.upper()})",
            form_factor="laptop",
            gpu_vendor=gpu_vendor,
            is_steamos=is_steamos,
            shared_apu_tdp_w=None,
            default_width=w,
            default_height=h,
            default_refresh_hz=hz,
            refresh_detected=hz_det,
            flag_quality_flow1_heavy=False,
            recommended_mako_mode="balanced",
            recommended_flow_scale=0.8,
            flag_ray_tracing=False,
            flag_high_presets_in_heavy_games=False,
            ntsync_tdp_headroom_note=False,
        )

    # 5. Steam Machine / Desktop Linux
    w, h, hz, hz_det = _parse_panel_dims(system_info, (1920, 1080, 60), normalize_handheld_portrait=False)
    clean_prod = _clean_dmi_field(product) or _clean_dmi_field(family) or "Linux Gaming PC"
    return HardwareProfile(
        id="desktop_linux",
        display_name=f"{clean_prod} ({gpu_vendor.upper()})",
        form_factor="desktop",
        gpu_vendor=gpu_vendor,
        is_steamos=is_steamos,
        shared_apu_tdp_w=None,
        default_width=w,
        default_height=h,
        default_refresh_hz=hz,
        refresh_detected=hz_det,
        flag_quality_flow1_heavy=False,
        recommended_mako_mode="balanced",
        recommended_flow_scale=0.8,
        flag_ray_tracing=False,
        flag_high_presets_in_heavy_games=False,
        ntsync_tdp_headroom_note=False,
    )
