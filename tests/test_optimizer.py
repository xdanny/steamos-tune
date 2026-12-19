from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from steamos_tune.hardware import resolve_hardware_profile
from steamos_tune import optimizer


class TestOptimizerTransformers(unittest.TestCase):
    def setUp(self) -> None:
        self.deck_hw = resolve_hardware_profile({
            "product": "Galileo",
            "os_id": "steamos",
            "gpu_pci_vendor": "0x1002",
            "gpu_pci_device": "0x1435",
        })
        self.desktop_rtx = resolve_hardware_profile({
            "product": "Desktop",
            "chassis_type": "3",
            "has_battery": False,
            "gpu_pci_vendor": "0x10de",
        })

    def test_mako_conf_toml_hardware_aware_tuning(self) -> None:
        conf = (
            'version = 2\n\n'
            '[[profile]]\n'
            'name = "Cyberpunk 2077"\n'
            'mako_fg_mode = "quality"\n'
            'flow_scale = 1.0\n'
            'anti_lag = false\n'
            'fg_motion_boost = "off"\n\n'
            '[[profile]]\n'
            'name = "Nine Sols"\n'
            'mako_fg_mode = "balanced"\n'
            'flow_scale = 0.8\n'
            'anti_lag = true\n'
            'fg_motion_boost = "strong"\n'
        )
        tuned, changes = optimizer.tune_mako_conf_toml(conf, self.deck_hw)
        self.assertGreaterEqual(len(changes), 4)
        self.assertIn('mako_fg_mode = "balanced"', tuned)
        self.assertIn("flow_scale = 0.8", tuned)
        self.assertNotIn("anti_lag = false", tuned)
        # Cyberpunk 2077 -> medium, Nine Sols -> off
        blocks = tuned.split("[[profile]]")
        self.assertIn('fg_motion_boost = "medium"', blocks[1])
        self.assertIn('fg_motion_boost = "off"', blocks[2])

        # Desktop RTX keeps quality @ 1.0 untouched while enabling anti_lag = true
        dt_tuned, _ = optimizer.tune_mako_conf_toml(conf, self.desktop_rtx)
        self.assertIn('mako_fg_mode = "quality"', dt_tuned)
        self.assertIn("flow_scale = 1.0", dt_tuned)
        self.assertNotIn("anti_lag = false", dt_tuned)

    def test_sekiro_bomless_utf16le_xml_preserved_byte_for_byte_encoding(self) -> None:
        xml_str = (
            '<?xml version="1.0" encoding="UTF-16" ?>\r\n'
            "<config>\r\n"
            "  <TextureQuality>HIGH</TextureQuality>\r\n"
            "  <SSAO>HIGH</SSAO>\r\n"
            "  <ShadowQuality>MAX</ShadowQuality>\r\n"
            "  <VolumetricEffectQuality>HIGH</VolumetricEffectQuality>\r\n"
            "  <MotionBlur>MEDIUM</MotionBlur>\r\n"
            "</config>\r\n"
        )
        raw_nobom = xml_str.encode("utf-16-le")
        self.assertFalse(raw_nobom.startswith(b"\xff\xfe"))

        new_raw, changes = optimizer.tune_sekiro_graphics_xml_bytes(raw_nobom, self.deck_hw)
        self.assertEqual(len(changes), 4)
        # Must remain BOM-less UTF-16LE!
        self.assertFalse(new_raw.startswith(b"\xff\xfe"))
        self.assertIn(b"\x00", new_raw[:32])
        decoded = new_raw.decode("utf-16-le")
        self.assertIn("<TextureQuality>HIGH</TextureQuality>\r\n", decoded)
        self.assertIn("<SSAO>MEDIUM</SSAO>\r\n", decoded)
        self.assertIn("<ShadowQuality>MEDIUM</ShadowQuality>\r\n", decoded)
        self.assertIn("<VolumetricEffectQuality>LOW</VolumetricEffectQuality>\r\n", decoded)
        self.assertIn("<MotionBlur>OFF</MotionBlur>\r\n", decoded)

    def test_rdr2_witcher3_oblivion_gow_and_wine_user_reg_format(self) -> None:
        # RDR2
        rdr = '<rage>\n  <asyncComputeEnabled value="false" />\n  <transferQueuesEnabled value="false" />\n  <tripleBuffered value="true" />\n</rage>\n'
        rdr_out, rdr_chg = optimizer.tune_rdr2_system_xml(rdr, self.deck_hw)
        self.assertEqual(len(rdr_chg), 3)
        self.assertIn('<asyncComputeEnabled value="true" />', rdr_out)
        self.assertIn('<transferQueuesEnabled value="true" />', rdr_out)
        self.assertIn('<tripleBuffered value="false" />', rdr_out)

        # Witcher 3
        w3 = "[Rendering]\nEnableRT=true\nHairWorksLevel=2\nVSync=true\nMotionBlurIntensity=1.0\nTextureMemoryBudget=800\n"
        w3_out, w3_chg = optimizer.tune_witcher3_dx12_settings(w3, self.deck_hw)
        self.assertEqual(len(w3_chg), 4)
        self.assertIn("EnableRT=false", w3_out)
        self.assertIn("HairWorksLevel=0", w3_out)
        self.assertIn("VSync=false", w3_out)
        self.assertIn("MotionBlurIntensity=0", w3_out)

        # Oblivion Remastered UE5 Engine.ini
        ob = "[Core.System]\nPaths=../../../Engine/Content\n\n[SystemSettings]\nr.Lumen.HardwareRayTracing=1\n"
        ob_out, ob_chg = optimizer.tune_oblivion_engine_ini(ob, self.deck_hw)
        self.assertGreaterEqual(len(ob_chg), 5)
        self.assertIn("r.PSOPrecaching=1", ob_out)
        self.assertIn("r.CreateShadersOnLoad=1", ob_out)
        self.assertIn("r.Lumen.HardwareRayTracing=0", ob_out)
        self.assertIn("r.VolumetricFog.GridPixelSize=16", ob_out)

        # God of War
        gow = "[Graphics]\nVsync=On\nTripleBuffering=On\nLatencyStats=On\nDLSSQuality=Performance\n"
        gow_out, gow_chg = optimizer.tune_gow_settings_ini(gow, self.deck_hw)
        self.assertEqual(len(gow_chg), 3)
        self.assertIn("LatencyStats=Off", gow_out)
        self.assertIn("Vsync=Off", gow_out)

        # Ghost of Tsushima & Nine Sols Wine user.reg (8-digit hex dword preservation!)
        got_reg = (
            "WINE REGISTRY Version 2\n\n"
            "[Software\\\\OtherGame\\\\Graphics] 1700000000\n"
            '"VSync"=dword:00000001\n\n'
            "[Software\\\\Sucker Punch Productions\\\\Ghost of Tsushima DIRECTOR'S CUT\\\\Graphics] 1700000001\n"
            '"AsyncCompute"=dword:00000000\n'
            '"VSync"=dword:00000001\n'
            '"FrameGen"=dword:00000001\n'
            '"DLSSG"=dword:00000001\n'
            '"ShadowQuality"=dword:00000003\n'
        )
        got_out, got_chg = optimizer.tune_got_user_reg(got_reg, self.deck_hw)
        self.assertEqual(len(got_chg), 5)
        # OtherGame's VSync must NOT be touched!
        self.assertIn('[Software\\\\OtherGame\\\\Graphics] 1700000000\n"VSync"=dword:00000001', got_out)
        self.assertIn('"AsyncCompute"=dword:00000001', got_out)
        self.assertIn('"VSync"=dword:00000000', got_out)
        self.assertIn('"FrameGen"=dword:00000000', got_out)
        self.assertIn('"ShadowQuality"=dword:00000000', got_out)

        ns_reg = (
            "[Software\\\\RedCandleGames\\\\NineSols] 1700000002\n"
            '"[pref] Vsync_field_h12345"=dword:00000001\n'
        )
        ns_out, ns_chg = optimizer.tune_ninesols_user_reg(ns_reg, self.deck_hw)
        self.assertEqual(len(ns_chg), 1)
        self.assertIn('"[pref] Vsync_field_h12345"=dword:00000000', ns_out)

    def test_launch_options_hygiene(self) -> None:
        vdf = (
            '"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n'
            '\t\t\t\t\t"1091500"\n\t\t\t\t\t{\n\t\t\t\t\t\t"LaunchOptions"\t\t"DISABLE_LSFG=1 ~/lsfg ~/.local/bin/mako-run %command% -benchmark"\n\t\t\t\t\t}\n'
            '\t\t\t\t\t"814380"\n\t\t\t\t\t{\n\t\t\t\t\t\t"LaunchOptions"\t\t"~/lsfg %command%"\n\t\t\t\t\t}\n'
            '\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n'
        )
        out, chg = optimizer.tune_localconfig_vdf(vdf)
        self.assertEqual(len(chg), 2)
        self.assertIn('"~/.local/bin/mako-run %command%"', out)
        self.assertIn('"LaunchOptions"\t\t""', out)


class TestEndToEndFilesystemOptimizeAndRollback(unittest.TestCase):
    def test_optimize_wineserver_and_steam_guards_and_full_backup_rollback(self) -> None:
        hw = resolve_hardware_profile({"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002"})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            mako_conf = home / ".config/mako-render/conf.toml"
            mako_conf.parent.mkdir(parents=True)
            orig_mako = b'[[profile]]\nname = "Cyberpunk 2077"\nmako_fg_mode = "quality"\nflow_scale = 1.0\nanti_lag = false\n'
            mako_conf.write_bytes(orig_mako)

            sek_p = home / ".local/share/Steam/steamapps/compatdata/814380/pfx/drive_c/users/steamuser/AppData/Roaming/Sekiro/GraphicsConfig.xml"
            sek_p.parent.mkdir(parents=True)
            orig_sek = "<config><SSAO>HIGH</SSAO><ShadowQuality>HIGH</ShadowQuality></config>".encode("utf-16-le")
            sek_p.write_bytes(orig_sek)

            got_reg = home / ".local/share/Steam/steamapps/compatdata/2215430/pfx/user.reg"
            got_reg.parent.mkdir(parents=True)
            orig_reg = b"[Software\\\\Sucker Punch Productions\\\\Ghost of Tsushima\\\\Graphics]\n\"VSync\"=dword:00000001\n"
            got_reg.write_bytes(orig_reg)

            vdf_p = home / ".local/share/Steam/userdata/12345/config/localconfig.vdf"
            vdf_p.parent.mkdir(parents=True)
            orig_vdf = b'"apps"\n{\n"814380"\n{\n"LaunchOptions" "~/lsfg %command%"\n}\n}\n'
            vdf_p.write_bytes(orig_vdf)

            # 1. Active wineserver + active steam must skip user.reg and localconfig.vdf safely!
            guarded = optimizer.execute_local_optimize(
                hw, home_dir=home, dry_run=True, wineserver_running=True, steam_running=True
            )
            self.assertEqual(len(guarded["skipped"]), 2)
            self.assertEqual(mako_conf.read_bytes(), orig_mako)

            # 2. Live optimize when wineserver & steam are stopped backs up & updates all 4 files
            res = optimizer.execute_local_optimize(
                hw, home_dir=home, dry_run=False, wineserver_running=False, steam_running=False
            )
            self.assertIsNotNone(res["backup_id"])
            self.assertEqual(len(res["changes"]), 4)
            self.assertNotEqual(mako_conf.read_bytes(), orig_mako)
            self.assertNotEqual(sek_p.read_bytes(), orig_sek)
            self.assertNotEqual(got_reg.read_bytes(), orig_reg)
            self.assertNotEqual(vdf_p.read_bytes(), orig_vdf)

            # 3. List backups finds the snapshot
            backups = optimizer.execute_local_list_backups(home)
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0]["backup_id"], res["backup_id"])
            self.assertEqual(backups[0]["file_count"], 4)

            # 4. Rollback blocked if wineserver is running
            with self.assertRaises(RuntimeError):
                optimizer.execute_local_rollback(
                    "latest", home_dir=home, wineserver_running=True, steam_running=False
                )

            # 5. Clean rollback (`latest`) restores all 4 files byte-for-byte!
            rb = optimizer.execute_local_rollback(
                "latest", home_dir=home, wineserver_running=False, steam_running=False
            )
            self.assertEqual(rb["backup_id"], res["backup_id"])
            self.assertEqual(mako_conf.read_bytes(), orig_mako)
            self.assertEqual(sek_p.read_bytes(), orig_sek)
            self.assertEqual(got_reg.read_bytes(), orig_reg)
            self.assertEqual(vdf_p.read_bytes(), orig_vdf)

    def test_symlinked_config_preserved_across_optimize_and_rollback(self) -> None:
        hw = resolve_hardware_profile({"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002"})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            dotfile_conf = home / "dotfiles/mako/conf.toml"
            dotfile_conf.parent.mkdir(parents=True)
            orig_bytes = b'[[profile]]\nname = "Cyberpunk 2077"\nmako_fg_mode = "quality"\nflow_scale = 1.0\nanti_lag = false\n'
            dotfile_conf.write_bytes(orig_bytes)

            mako_link = home / ".config/mako-render/conf.toml"
            mako_link.parent.mkdir(parents=True)
            try:
                mako_link.symlink_to(dotfile_conf)
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            self.assertTrue(mako_link.is_symlink())

            res = optimizer.execute_local_optimize(
                hw, only="mako-profiles", home_dir=home, dry_run=False, wineserver_running=False, steam_running=False
            )
            self.assertIsNotNone(res["backup_id"])
            # Symlink MUST remain a symlink, and underlying dotfile MUST be updated!
            self.assertTrue(mako_link.is_symlink())
            self.assertIn(b'mako_fg_mode = "balanced"', dotfile_conf.read_bytes())
            self.assertEqual(mako_link.read_bytes(), dotfile_conf.read_bytes())

            rb = optimizer.execute_local_rollback(
                res["backup_id"], home_dir=home, wineserver_running=False, steam_running=False
            )
            self.assertEqual(rb["backup_id"], res["backup_id"])
            self.assertTrue(mako_link.is_symlink())
            self.assertEqual(dotfile_conf.read_bytes(), orig_bytes)
            self.assertEqual(mako_link.read_bytes(), orig_bytes)

    def test_symlinked_vdf_and_user_reg_with_custom_basenames_enforce_rollback_process_guards(self) -> None:
        hw = resolve_hardware_profile({"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002"})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Dotfile targets intentionally lack `.vdf` / `user.reg` suffixes!
            dot_vdf = home / "dotfiles/steam-localconfig-blob"
            dot_reg = home / "dotfiles/got-wine-registry-blob"
            dot_vdf.parent.mkdir(parents=True)
            orig_vdf = b'"apps"\n{\n"814380"\n{\n"LaunchOptions" "~/lsfg %command%"\n}\n}\n'
            orig_reg = b"[Software\\\\Sucker Punch Productions\\\\Ghost of Tsushima\\\\Graphics]\n\"VSync\"=dword:00000001\n"
            dot_vdf.write_bytes(orig_vdf)
            dot_reg.write_bytes(orig_reg)

            vdf_link = home / ".local/share/Steam/userdata/12345/config/localconfig.vdf"
            reg_link = home / ".local/share/Steam/steamapps/compatdata/2215430/pfx/user.reg"
            vdf_link.parent.mkdir(parents=True)
            reg_link.parent.mkdir(parents=True)
            try:
                vdf_link.symlink_to(dot_vdf)
                reg_link.symlink_to(dot_reg)
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            res = optimizer.execute_local_optimize(
                hw, home_dir=home, dry_run=False, wineserver_running=False, steam_running=False
            )
            self.assertIsNotNone(res["backup_id"])
            self.assertTrue(vdf_link.is_symlink())
            self.assertTrue(reg_link.is_symlink())

            # Rollback MUST refuse if Steam is running (even though dot_vdf has no .vdf suffix!)
            with self.assertRaisesRegex(RuntimeError, "Steam VDF"):
                optimizer.execute_local_rollback(
                    res["backup_id"], home_dir=home, wineserver_running=False, steam_running=True
                )

            # Rollback MUST refuse if wineserver is running (even though dot_reg has no user.reg suffix!)
            with self.assertRaisesRegex(RuntimeError, "wineserver"):
                optimizer.execute_local_rollback(
                    res["backup_id"], home_dir=home, wineserver_running=True, steam_running=False
                )

            # Once both Steam and wineserver are stopped, rollback restores both targets cleanly & preserves symlinks
            rb = optimizer.execute_local_rollback(
                res["backup_id"], home_dir=home, wineserver_running=False, steam_running=False
            )
            self.assertEqual(rb["backup_id"], res["backup_id"])
            self.assertTrue(vdf_link.is_symlink())
            self.assertTrue(reg_link.is_symlink())
            self.assertEqual(dot_vdf.read_bytes(), orig_vdf)
            self.assertEqual(dot_reg.read_bytes(), orig_reg)

    def test_optimize_report_non_contradictory_skip_details_and_only_scope(self) -> None:
        hw = resolve_hardware_profile({"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002"})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            vdf_p = home / ".local/share/Steam/userdata/12345/config/localconfig.vdf"
            vdf_p.parent.mkdir(parents=True)
            vdf_p.write_bytes(b'"apps"\n{\n"814380"\n{\n"LaunchOptions" "~/lsfg %command%"\n}\n}\n')

            res = optimizer.execute_local_optimize(
                hw, home_dir=home, dry_run=True, wineserver_running=False, steam_running=True
            )
            self.assertEqual(res["changes"], [])
            self.assertEqual(len(res["skipped"]), 1)
            self.assertEqual(len(res["skipped_details"]), 1)
            self.assertIn("removed `~/lsfg`", res["skipped"][0])
            self.assertEqual(
                res["skipped_details"][0]["pending_changes"],
                ["Steam app `814380` LaunchOptions: removed `~/lsfg`"],
            )

            report_skip = optimizer.format_optimize_report(
                hw_name=hw.display_name, host="deck@192.168.0.228", res=res, only=None, dry_run=True
            )
            self.assertNotIn("already optimal", report_skip)
            self.assertIn("No immediate changes to apply (1 pending item(s) skipped -- see below).", report_skip)
            self.assertIn("- pending: Steam app `814380` LaunchOptions: removed `~/lsfg`", report_skip)

            res_clean = optimizer.execute_local_optimize(
                hw, only="mako-profiles", home_dir=home, dry_run=True, wineserver_running=False, steam_running=True
            )
            report_only = optimizer.format_optimize_report(
                hw_name=hw.display_name, host="deck@192.168.0.228", res=res_clean, only="mako-profiles", dry_run=True
            )
            self.assertIn("All checked MAKO profiles are already optimal!", report_only)
            self.assertNotIn("launch options", report_only)


if __name__ == "__main__":
    unittest.main()
