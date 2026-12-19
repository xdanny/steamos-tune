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
from typing import Any

# Known portrait-mounted handheld panels that report HxW in DRM sysfs
HANDHELD_PORTRAIT_PANELS = {
    (720, 1280),
    (800, 1280),
    (1080, 1920),
    (1200, 1920),
    (1600, 2560),
}

# Known third-party PC handheld DMI product/family/version substrings & Lenovo model prefixes
HANDHELD_DMI_HINTS = (
    "rog ally",
    "rc71l",       # ASUS ROG Ally
    "rc72la",      # ASUS ROG Ally X
    "legion go",
    "83e1",        # Lenovo Legion Go
    "83l3",        # Lenovo Legion Go S (SteamOS/Windows)
    "83n6",        # Lenovo Legion Go S Z1E
    "ayaneo",
    "gpd win",
    "g1618",       # GPD Win 4
    "g1619",       # GPD Win Mini / Max
    "onexplayer",
    "msi claw",
    "claw a1m",
    "claw 8",
    "zotac zone",
)

# SMBIOS chassis types that indicate a standard laptop/notebook (NOT a handheld)
LAPTOP_CHASSIS_TYPES = {"8", "9", "10", "14", "31", "32"}  # Portable/Laptop/Notebook/SubNotebook/Convertible/Detachable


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
        l.lower()
        for l in (hw.get("vulkan_summary") or [])
        if "llvmpipe" not in l.lower() and "lavapipe" not in l.lower()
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

    os_id = (system_info.get("os_id") or "").lower()
    os_name = (system_info.get("os_name") or "").lower()
    is_steamos = os_id == "steamos" or "steamos" in os_name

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

    # 3. Third-party PC handhelds (explicit DMI hints OR chassis type 11 = Hand Held)
    if any(k in dmi_blob for k in HANDHELD_DMI_HINTS) or chassis_type == "11":
        w, h, hz, hz_det = _parse_panel_dims(system_info, (1920, 1080, 120), normalize_handheld_portrait=True)
        label = family if (family and family.lower() not in ("default string", "to be filled by o.e.m.", "none")) else product
        return HardwareProfile(
            id="handheld_generic",
            display_name=f"{label or 'PC Handheld'} ({gpu_vendor.upper()})",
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
    if system_info.get("has_battery") or chassis_type in LAPTOP_CHASSIS_TYPES:
        w, h, hz, hz_det = _parse_panel_dims(system_info, (1920, 1080, 60), normalize_handheld_portrait=False)
        return HardwareProfile(
            id="laptop_linux",
            display_name=f"{product or 'Linux Laptop'} ({gpu_vendor.upper()})",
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
    return HardwareProfile(
        id="desktop_linux",
        display_name=f"{product or 'Linux Gaming PC'} ({gpu_vendor.upper()})",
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
