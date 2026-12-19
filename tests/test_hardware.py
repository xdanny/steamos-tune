from __future__ import annotations

from pathlib import Path
import struct
import tempfile
import unittest

from steamos_doctor.hardware import (
    detect_drm_hardware,
    parse_edid_refresh,
    parse_edid_refresh_bytes,
    resolve_hardware_profile,
)


def _make_dtd(h_active: int, h_blank: int, v_active: int, v_blank: int, refresh_hz: int) -> bytes:
    """Construct a valid 18-byte EDID Detailed Timing Descriptor."""
    pclk_10khz = round(((h_active + h_blank) * (v_active + v_blank) * refresh_hz) / 10000.0)
    b = bytearray(18)
    struct.pack_into("<H", b, 0, pclk_10khz)
    b[2] = h_active & 0xFF
    b[3] = h_blank & 0xFF
    b[4] = ((h_active >> 8) & 0x0F) << 4 | ((h_blank >> 8) & 0x0F)
    b[5] = v_active & 0xFF
    b[6] = v_blank & 0xFF
    b[7] = ((v_active >> 8) & 0x0F) << 4 | ((v_blank >> 8) & 0x0F)
    return bytes(b)


def _make_base_edid(*dtds: bytes) -> bytearray:
    """Construct a 128-byte base EDID block with up to 4 DTDs."""
    edid = bytearray(128)
    edid[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    for idx, dtd in enumerate(dtds[:4]):
        off = 54 + idx * 18
        edid[off : off + 18] = dtd
    edid[127] = (-sum(edid[:127])) & 0xFF
    return edid


class TestEdidParser(unittest.TestCase):
    def test_single_dtd_60hz_and_90hz(self) -> None:
        edid_60 = bytes(_make_base_edid(_make_dtd(800, 160, 1280, 40, 60)))
        edid_90 = bytes(_make_base_edid(_make_dtd(800, 160, 1280, 40, 90)))
        self.assertEqual(parse_edid_refresh_bytes(edid_60), 60)
        self.assertEqual(parse_edid_refresh_bytes(edid_90), 90)

    def test_multi_dtd_picks_peak_native_refresh(self) -> None:
        # DTD #0 advertises safe 60 Hz boot timing; DTD #1 advertises 90 Hz OLED peak timing
        dtd0 = _make_dtd(800, 160, 1280, 40, 60)
        dtd1 = _make_dtd(800, 160, 1280, 40, 90)
        edid = bytes(_make_base_edid(dtd0, dtd1))
        self.assertEqual(parse_edid_refresh_bytes(edid), 90)

    def test_multi_dtd_ignores_lower_res_high_refresh(self) -> None:
        # Native 1920x1080@60 monitor that also supports 640x480@120 legacy mode
        dtd0 = _make_dtd(1920, 280, 1080, 45, 60)
        dtd1 = _make_dtd(640, 160, 480, 45, 120)
        edid = bytes(_make_base_edid(dtd0, dtd1))
        self.assertEqual(parse_edid_refresh_bytes(edid), 60)

    def test_cea861_extension_dtd_and_svd_120hz(self) -> None:
        base = _make_base_edid(_make_dtd(1920, 280, 1080, 45, 60))
        base[126] = 1
        cea = bytearray(128)
        cea[0] = 0x02  # CEA-861 tag
        cea[1] = 0x03
        # Video Data Block (tag=2, len=2) with VIC 16 (1080p60) and VIC 63 (1080p120)
        cea[4] = (2 << 5) | 2
        cea[5] = 16
        cea[6] = 63
        cea[2] = 7  # DTD start offset
        cea[7 : 7 + 18] = _make_dtd(1920, 280, 1080, 45, 120)
        self.assertEqual(parse_edid_refresh_bytes(bytes(base + cea)), 120)

    def test_displayid_extension_144hz_panel(self) -> None:
        # Legion Go 1600x2560 portrait panel with 60 Hz base DTD and 144 Hz DisplayID Type I timing
        base = _make_base_edid(_make_dtd(1600, 160, 2560, 60, 60))
        base[126] = 1
        did = bytearray(128)
        did[0] = 0x70  # DisplayID extension tag
        did[1] = 0x13  # DisplayID v1.3
        did[2] = 23    # Payload bytes (3-byte block header + 20-byte timing)
        did[5] = 0x03  # Type I Detailed Timing block
        did[6] = 0x00
        did[7] = 20
        ha, hb, va, vb, hz = 1600, 160, 2560, 60, 144
        pclk_raw = round(((ha + hb) * (va + vb) * hz) / 10000.0) - 1
        did[8] = pclk_raw & 0xFF
        did[9] = (pclk_raw >> 8) & 0xFF
        did[10] = (pclk_raw >> 16) & 0xFF
        struct.pack_into("<H", did, 12, ha - 1)
        struct.pack_into("<H", did, 14, hb - 1)
        struct.pack_into("<H", did, 20, va - 1)
        struct.pack_into("<H", did, 22, vb - 1)
        self.assertEqual(parse_edid_refresh_bytes(bytes(base + did)), 144)

    def test_invalid_or_missing_edid_returns_none(self) -> None:
        self.assertIsNone(parse_edid_refresh_bytes(b""))
        self.assertIsNone(parse_edid_refresh_bytes(b"short"))
        self.assertIsNone(parse_edid_refresh_bytes(b"\x00" * 128))
        zero_pclk = bytes(_make_base_edid(b"\x00" * 18))
        self.assertIsNone(parse_edid_refresh_bytes(zero_pclk))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "edid"
            self.assertIsNone(parse_edid_refresh(p))
            p.write_bytes(bytes(_make_base_edid(_make_dtd(800, 160, 1280, 40, 90))))
            self.assertEqual(parse_edid_refresh(p), 90)


class TestHardwareProfiles(unittest.TestCase):
    def test_steam_deck_oled_galileo_portrait_normalized(self) -> None:
        hw = resolve_hardware_profile({
            "product": "Galileo",
            "sys_vendor": "Valve",
            "os_id": "steamos",
            "gpu_pci_vendor": "0x1002",
            "gpu_pci_device": "0x1435",
            "panel_width": 800,
            "panel_height": 1280,
            "panel_refresh_hz": 90,
        })
        self.assertEqual(hw.id, "steam_deck_oled")
        self.assertTrue(hw.is_steam_deck)
        self.assertTrue(hw.is_handheld)
        self.assertTrue(hw.is_steamos)
        self.assertEqual(hw.gpu_vendor, "amd")
        self.assertEqual(hw.shared_apu_tdp_w, 15)
        self.assertEqual((hw.default_width, hw.default_height, hw.default_refresh_hz), (1280, 800, 90))
        self.assertEqual(hw.resolution_str, "1280x800@90Hz")
        self.assertTrue(hw.flag_quality_flow1_heavy)
        self.assertTrue(hw.flag_ray_tracing)

    def test_steam_deck_lcd_jupiter_and_bazzite_variant(self) -> None:
        hw = resolve_hardware_profile({
            "product": "Jupiter",
            "sys_vendor": "Valve",
            "os_id": "bazzite",
            "os_name": "Bazzite 41",
            "gpu_pci_vendor": "0x1002",
            "gpu_pci_device": "0x163f",
            "panel_width": 800,
            "panel_height": 1280,
            "panel_refresh_hz": None,
        })
        self.assertEqual(hw.id, "steam_deck_lcd")
        self.assertTrue(hw.is_steam_deck)
        self.assertFalse(hw.is_steamos)
        self.assertEqual(hw.default_refresh_hz, 60)
        self.assertFalse(hw.refresh_detected)
        self.assertEqual(hw.resolution_str, "1280x800@~60Hz")

    def test_legion_go_83e1_and_legion_go_s_83l3(self) -> None:
        go = resolve_hardware_profile({
            "product": "83E1",
            "sys_vendor": "LENOVO",
            "os_id": "bazzite",
            "gpu_pci_vendor": "0x1002",
            "panel_width": 1600,
            "panel_height": 2560,
            "panel_refresh_hz": 144,
            "has_battery": True,
        })
        self.assertEqual(go.id, "handheld_generic")
        self.assertTrue(go.is_handheld)
        self.assertFalse(go.is_steam_deck)
        self.assertEqual(go.shared_apu_tdp_w, 30)
        self.assertIn("Legion Go", go.display_name)
        self.assertEqual(go.resolution_str, "2560x1600@144Hz")

        gos = resolve_hardware_profile({
            "product": "83L3",
            "product_family": "Legion Go S 83L3",
            "sys_vendor": "LENOVO",
            "os_id": "steamos",
            "gpu_pci_vendor": "0x1002",
            "panel_width": 1920,
            "panel_height": 1200,
            "panel_refresh_hz": 120,
            "has_battery": True,
        })
        self.assertEqual(gos.id, "handheld_generic")
        self.assertTrue(gos.is_steamos)
        self.assertIn("Legion Go S", gos.display_name)
        self.assertEqual(gos.resolution_str, "1920x1200@120Hz")

    def test_rog_ally_rc71l(self) -> None:
        ally = resolve_hardware_profile({
            "product": "ROG Ally RC71L_RC71L",
            "sys_vendor": "ASUSTeK COMPUTER INC.",
            "os_id": "bazzite",
            "gpu_pci_vendor": "0x1002",
            "panel_width": 1920,
            "panel_height": 1080,
            "panel_refresh_hz": 120,
            "has_battery": True,
        })
        self.assertEqual(ally.id, "handheld_generic")
        self.assertTrue(ally.is_handheld)
        self.assertEqual(ally.gpu_vendor, "amd")
        self.assertEqual(ally.resolution_str, "1920x1080@120Hz")

    def test_cachyos_and_chimeraos_handheld_detection(self) -> None:
        cachy = resolve_hardware_profile({
            "product": "Default string",
            "os_id": "cachyos",
            "os_variant": "handheld",
            "gpu_pci_vendor": "0x1002",
            "has_battery": True,
            "chassis_type": "3",
        })
        self.assertEqual(cachy.id, "handheld_generic")
        self.assertTrue(cachy.is_handheld)

        chimera = resolve_hardware_profile({
            "product": "Default string",
            "os_id": "chimeraos",
            "gpu_pci_vendor": "0x1002",
            "panel_width": 800,
            "panel_height": 1280,
            "panel_refresh_hz": 60,
            "has_battery": True,
        })
        self.assertEqual(chimera.id, "handheld_generic")
        self.assertEqual(chimera.resolution_str, "1280x800@60Hz")

    def test_linux_gaming_laptop_battery_plus_rtx_gpu(self) -> None:
        laptop = resolve_hardware_profile({
            "product": "ROG Zephyrus G16",
            "chassis_type": "10",
            "has_battery": True,
            "os_id": "bazzite",
            "os_image": "bazzite-nvidia-open",
            "gpu_pci_vendor": "0x10de",
            "panel_width": 2560,
            "panel_height": 1600,
            "panel_refresh_hz": 240,
        })
        self.assertEqual(laptop.id, "laptop_linux")
        self.assertEqual(laptop.form_factor, "laptop")
        self.assertFalse(laptop.is_handheld)
        self.assertEqual(laptop.gpu_vendor, "nvidia")
        self.assertIsNone(laptop.shared_apu_tdp_w)
        self.assertFalse(laptop.flag_quality_flow1_heavy)
        self.assertFalse(laptop.flag_ray_tracing)
        self.assertEqual(laptop.resolution_str, "2560x1600@240Hz")

    def test_desktop_amd_and_nvidia_and_vulkan_fallback(self) -> None:
        amd_pc = resolve_hardware_profile({
            "product": "B650 Gaming X",
            "chassis_type": "3",
            "has_battery": False,
            "os_id": "arch",
            "gpu_pci_vendor": "0x1002",
            "panel_width": 2560,
            "panel_height": 1440,
            "panel_refresh_hz": 165,
        })
        self.assertEqual(amd_pc.id, "desktop_linux")
        self.assertEqual(amd_pc.form_factor, "desktop")
        self.assertEqual(amd_pc.gpu_vendor, "amd")
        self.assertFalse(amd_pc.flag_ray_tracing)

        nv_pc = resolve_hardware_profile({
            "product": "System Product Name",
            "chassis_type": "3",
            "has_battery": False,
            "os_id": "chimeraos",
            "gpu_pci_vendor": None,
            "vulkan_summary": [
                "deviceName = llvmpipe (LLVM 19.1.0, 256 bits)",
                "deviceName = NVIDIA GeForce RTX 4080 SUPER",
            ],
            "panel_width": 3840,
            "panel_height": 2160,
            "panel_refresh_hz": 120,
        })
        self.assertEqual(nv_pc.id, "desktop_linux")
        self.assertEqual(nv_pc.gpu_vendor, "nvidia")
        self.assertIn("Linux Gaming PC (NVIDIA)", nv_pc.display_name)


class TestDrmDetection(unittest.TestCase):
    def _write_card(
        self,
        root: Path,
        card_name: str,
        vendor: str,
        device: str,
        connectors: dict[str, tuple[str, str, bytes | None]],
        has_busy: bool = True,
    ) -> None:
        card = root / card_name
        dev = card / "device"
        dev.mkdir(parents=True)
        (dev / "vendor").write_text(vendor + "\n", encoding="utf-8")
        (dev / "device").write_text(device + "\n", encoding="utf-8")
        if has_busy:
            (dev / "gpu_busy_percent").write_text("12\n", encoding="utf-8")
        for cname, (status, modes, edid) in connectors.items():
            cdir = card / f"{card_name}-{cname}"
            cdir.mkdir()
            (cdir / "status").write_text(status + "\n", encoding="utf-8")
            if modes:
                (cdir / "modes").write_text(modes + "\n", encoding="utf-8")
            if edid is not None:
                (cdir / "edid").write_bytes(edid)

    def test_docked_handheld_prioritizes_internal_edp_over_external_dp_hdmi(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            edid_60 = bytes(_make_base_edid(_make_dtd(3840, 560, 2160, 90, 60)))
            edid_90 = bytes(_make_base_edid(_make_dtd(800, 160, 1280, 40, 90)))
            self._write_card(
                root,
                "card0",
                "0x1002",
                "0x1435",
                {
                    "DP-1": ("connected", "3840x2160", edid_60),
                    "HDMI-A-1": ("connected", "1920x1080", edid_60),
                    "eDP-1": ("connected", "800x1280", edid_90),
                },
            )
            drm = detect_drm_hardware(root)
            self.assertEqual(drm["drm_card"], "card0")
            self.assertEqual((drm["panel_width"], drm["panel_height"], drm["panel_refresh_hz"]), (800, 1280, 90))

    def test_optimus_hybrid_laptop_picks_rtx_dgpu_and_inherits_igpu_edp_panel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 2560x1600@165Hz exceeds EDID 1.4's 655.35 MHz 16-bit DTD cap, so real panels store 60Hz in DTD0 + 165Hz in 24-bit DisplayID!
            base = _make_base_edid(_make_dtd(2560, 160, 1600, 60, 60))
            base[126] = 1
            did = bytearray(128)
            did[0], did[1], did[2] = 0x70, 0x13, 23
            did[5], did[6], did[7] = 0x03, 0x00, 20
            ha, hb, va, vb, hz = 2560, 160, 1600, 60, 165
            pclk_raw = round(((ha + hb) * (va + vb) * hz) / 10000.0) - 1
            did[8], did[9], did[10] = pclk_raw & 0xFF, (pclk_raw >> 8) & 0xFF, (pclk_raw >> 16) & 0xFF
            struct.pack_into("<H", did, 12, ha - 1)
            struct.pack_into("<H", did, 14, hb - 1)
            struct.pack_into("<H", did, 20, va - 1)
            struct.pack_into("<H", did, 22, vb - 1)
            edid_165 = bytes(base + did)
            # card0 = AMD iGPU driving internal eDP-1; card1 = muxless NVIDIA RTX 4070 dGPU
            self._write_card(
                root,
                "card0",
                "0x1002",
                "0x15bf",
                {"eDP-1": ("connected", "2560x1600", edid_165)},
                has_busy=True,
            )
            self._write_card(
                root,
                "card1",
                "0x10de",
                "0x2860",
                {"HDMI-A-1": ("disconnected", "", None)},
                has_busy=False,
            )
            drm = detect_drm_hardware(root)
            self.assertEqual(drm["drm_card"], "card1")
            self.assertEqual(drm["gpu_pci_vendor"], "0x10de")
            self.assertEqual((drm["panel_width"], drm["panel_height"], drm["panel_refresh_hz"]), (2560, 1600, 165))


if __name__ == "__main__":
    unittest.main()
