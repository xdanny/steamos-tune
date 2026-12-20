from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import shutil
import subprocess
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

        # Witcher 3 (including hidden LimitFPS cap)
        w3 = "[Rendering]\nLimitFPS=60\nEnableRT=true\nHairWorksLevel=2\nVSync=true\nMotionBlurIntensity=1.0\nTextureMemoryBudget=800\n"
        w3_out, w3_chg = optimizer.tune_witcher3_dx12_settings(w3, self.deck_hw)
        self.assertEqual(len(w3_chg), 5)
        self.assertIn("LimitFPS=0", w3_out)
        self.assertIn("EnableRT=false", w3_out)
        self.assertIn("HairWorksLevel=0", w3_out)
        self.assertIn("VSync=false", w3_out)
        self.assertIn("MotionBlurIntensity=0", w3_out)

        # Oblivion Remastered UE5 Engine.ini + GameUserSettings.ini
        ob = "[Core.System]\nPaths=../../../Engine/Content\n\n[SystemSettings]\nr.Lumen.HardwareRayTracing=1\n"
        ob_out, ob_chg = optimizer.tune_oblivion_engine_ini(ob, self.deck_hw)
        self.assertGreaterEqual(len(ob_chg), 5)
        self.assertIn("r.PSOPrecaching=1", ob_out)
        self.assertIn("r.CreateShadersOnLoad=1", ob_out)
        self.assertIn("r.Lumen.HardwareRayTracing=0", ob_out)
        self.assertIn("r.VolumetricFog.GridPixelSize=16", ob_out)

        ob_gus = "[ScalabilityGroups]\nsg.ShadowQuality=2\n\n[/Script/Altar.AltarGameUserSetting]\nbUseVSync=True\nFrameRateLimit=60.000000\n"
        gus_out, gus_chg = optimizer.tune_oblivion_game_user_settings_ini(ob_gus, self.deck_hw)
        self.assertEqual(len(gus_chg), 2)
        self.assertIn("bUseVSync=False", gus_out)
        self.assertIn("FrameRateLimit=0.000000", gus_out)
        self.assertEqual(optimizer.tune_oblivion_game_user_settings_ini(gus_out, self.deck_hw)[1], [])

        # God of War (including hidden FPSLimit cap)
        gow = "[Graphics]\nVsync=On\nTripleBuffering=On\nLatencyStats=On\nFPSLimit=60\nDLSSQuality=Performance\n"
        gow_out, gow_chg = optimizer.tune_gow_settings_ini(gow, self.deck_hw)
        self.assertEqual(len(gow_chg), 4)
        self.assertIn("LatencyStats=Off", gow_out)
        self.assertIn("Vsync=Off", gow_out)
        self.assertIn("FPSLimit=Off", gow_out)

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
            '\t\t\t\t\t"292030"\n\t\t\t\t\t{\n\t\t\t\t\t\t"LaunchOptions"\t\t"~/.local/bin/mako-run WINEDLLOVERRIDES=\\"dxgi=n,b\\" mesa_glthread=true %command% -dx12"\n\t\t\t\t\t}\n'
            '\t\t\t\t\t"1174180"\n\t\t\t\t\t{\n\t\t\t\t\t\t"LaunchOptions"\t\t"~/.local/bin/mako-run env -u LD_PRELOAD WINEDLLOVERRIDES=\\"dxgi=n,b\\" %command%"\n\t\t\t\t\t}\n'
            '\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n'
        )
        out, chg = optimizer.tune_localconfig_vdf(vdf)
        # 1091500, 814380, and 292030 changed; 1174180 (`env -u LD_PRELOAD ...`) stays untouched!
        self.assertEqual(len(chg), 3)
        self.assertIn('"~/.local/bin/mako-run %command%"', out)
        self.assertIn('"LaunchOptions"\t\t""', out)
        self.assertIn('"WINEDLLOVERRIDES=\\"dxgi=n,b\\" mesa_glthread=true ~/.local/bin/mako-run %command% -dx12"', out)
        self.assertIn('"~/.local/bin/mako-run env -u LD_PRELOAD WINEDLLOVERRIDES=\\"dxgi=n,b\\" %command%"', out)

        # Codex P2 regression: downstream executable arguments (e.g. `bash -c 'FOO=bar exec "$@"'` or `'DISABLE_LSFG=1 exec "$@"'`) must NEVER be hoisted or stripped!
        bash_lo = 'mako-run bash -c \'FOO=bar exec "$@"\' -- %command%'
        self.assertEqual(optimizer.clean_launch_option_string(bash_lo), (bash_lo, []))
        bash_lsfg = 'mako-run bash -c \'DISABLE_LSFG=1 exec "$@"\' -- %command%'
        self.assertEqual(optimizer.clean_launch_option_string(bash_lsfg), (bash_lsfg, []))
        bash_lsfg_unq = "mako-run bash -c DISABLE_LSFG=1 -- %command%"
        self.assertEqual(optimizer.clean_launch_option_string(bash_lsfg_unq), (bash_lsfg_unq, []))
        bash_unq = "mako-run bash -c FOO=bar -- %command%"
        self.assertEqual(optimizer.clean_launch_option_string(bash_unq), (bash_unq, []))
        quoted_cmd = 'mako-run "FOO=1" %command%'
        self.assertEqual(optimizer.clean_launch_option_string(quoted_cmd), (quoted_cmd, []))
        # Unquoted leading `DISABLE_LSFG=1 ~/lsfg %command%` strips both legacy tokens cleanly
        self.assertEqual(
            optimizer.clean_launch_option_string("DISABLE_LSFG=1 ~/lsfg %command%"),
            ("", ["removed `DISABLE_LSFG=1, ~/lsfg`"]),
        )
        self.assertEqual(
            optimizer.clean_launch_option_string("DISABLE_LSFG=1 ENABLE_LSFG=0 ~/lsfg %command% -dx12"),
            ("%command% -dx12", ["removed `DISABLE_LSFG=1, ENABLE_LSFG=0, ~/lsfg`"]),
        )
        # Legacy `~/lsfg` before `VAR=val` removes `~/lsfg` cleanly leaving `VAR=val` at the front
        self.assertEqual(
            optimizer.clean_launch_option_string('~/lsfg WINEDLLOVERRIDES="dxgi=n,b" %command%'),
            ('WINEDLLOVERRIDES="dxgi=n,b" %command%', ["removed `~/lsfg`"]),
        )
        # Gamescope options before `--` still allow hoisting misplaced env vars before `gamescope`
        self.assertEqual(
            optimizer.clean_launch_option_string('gamescope -W 1280 -H 800 -r 90 -- WINEDLLOVERRIDES="dxgi=n,b" %command%')[0],
            'WINEDLLOVERRIDES="dxgi=n,b" gamescope -W 1280 -H 800 -r 90 -- %command%',
        )
        # Escaped double quotes inside double-quoted values & backslash-escaped spaces must stay intact and pass `bash -n`
        esc_lo = 'DISABLE_LSFG=1 FOO="a \\" b" mako-run %command%'
        cleaned_esc, esc_diffs = optimizer.clean_launch_option_string(esc_lo)
        self.assertEqual(cleaned_esc, 'FOO="a \\" b" mako-run %command%')
        self.assertEqual(esc_diffs, ["removed `DISABLE_LSFG=1`"])
        bash_bin = shutil.which("bash") if os.name != "nt" else None
        if bash_bin:
            shell_probe = cleaned_esc.replace("%command%", "/bin/true") + "\n"
            chk = subprocess.run([bash_bin, "-n"], input=shell_probe.encode("utf-8"), capture_output=True)
            self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", errors="replace"))
        # Unmatched quotes or trailing dangling backslash return untouched (lossless safety)
        for malformed in (
            'DISABLE_LSFG=1 FOO="unterminated mako-run %command%',
            "DISABLE_LSFG=1 FOO='unterminated mako-run %command%",
            "DISABLE_LSFG=1 mako-run %command% \\",
        ):
            self.assertEqual(optimizer.clean_launch_option_string(malformed), (malformed, []))

    def test_cyberpunk_user_settings_handheld_and_asdict_gate_vs_desktop_skip(self) -> None:
        cp_fixture = json.dumps(
            {
                "version": 80,
                "data": [
                    {
                        "group_name": "/graphics/presets",
                        "options": [
                            {"name": "FSR4", "type": "string_list", "is_dynamic": True, "value": "Quality", "index": 2},
                        ],
                    },
                    {
                        "group_name": "/video/display",
                        "options": [
                            {"name": "FSR_AntiLag2Mode", "type": "string_list", "value": "Enabled", "index": 1, "values": ["Disabled", "Enabled"]},
                        ],
                    },
                    {
                        "group_name": "/graphics/advanced",
                        "options": [
                            {"name": "Anisotropy", "type": "int_list", "value": 16, "index": 3, "values": [1, 4, 8, 16]},
                            {"name": "ShadowMeshQuality", "type": "string_list", "value": "High", "index": 2, "values": ["Low", "Medium", "High"]},
                            {"name": "VolumetricCloudsQuality", "type": "string_list", "value": "High", "index": 2, "values": ["Off", "Medium", "High", "Ultra"]},
                            {"name": "MaxDynamicDecals", "type": "string_list", "value": "High", "index": 2, "values": ["Low", "Medium", "High", "Ultra"]},
                            {"name": "ScreenSpaceReflectionsQuality", "type": "string_list", "value": "High", "index": 3, "values": ["Off", "Low", "Medium", "High", "Ultra", "Insane"]},
                            {"name": "SubsurfaceScatteringQuality", "type": "string_list", "value": "High", "index": 2, "values": ["Low", "Medium", "High"]},
                            {"name": "MirrorQuality", "type": "string_list", "value": "High", "index": 2, "values": ["Low", "Medium", "High"]},
                            {"name": "LODPreset", "type": "string_list", "value": "High", "index": 2, "values": ["Low", "Medium", "High"]},
                        ],
                    },
                    {
                        "group_name": "/graphics/basic",
                        "options": [
                            {"name": "MotionBlur", "type": "string_list", "value": "High", "index": 2, "values": ["Off", "Low", "High"]},
                        ],
                    },
                    {
                        "group_name": "/utilities",
                        "options": [
                            {"name": "HDDMode2", "type": "name_list", "value": "Auto", "index": 2, "values": ["Off", "On", "Auto"]},
                            {"name": "RyzenSMTUtilization", "type": "name_list", "value": "Auto", "index": 0, "values": ["Auto", "On", "Off"]},
                        ],
                    },
                ],
            },
            indent=4,
        ) + "\n"

        # Desktop RTX profile MUST NOT downgrade Cyberpunk presets!
        dt_out, dt_chg = optimizer.tune_cyberpunk_user_settings_json(cp_fixture, self.desktop_rtx)
        self.assertEqual(dt_chg, [])
        self.assertEqual(dt_out, cp_fixture)

        # Handheld profile (both HardwareProfile instance AND serialized `asdict(hw)` over SSH) tunes all 13 options
        for hw_obj in (self.deck_hw, asdict(self.deck_hw)):
            tuned_txt, chg = optimizer.tune_cyberpunk_user_settings_json(cp_fixture, hw_obj)
            self.assertEqual(len(chg), 13)
            parsed = json.loads(tuned_txt)
            by_name = {
                opt["name"]: opt
                for grp in parsed["data"]
                for opt in grp["options"]
            }
            self.assertEqual((by_name["FSR4"]["value"], by_name["FSR4"]["index"]), ("Balanced", 3))
            self.assertEqual((by_name["Anisotropy"]["value"], by_name["Anisotropy"]["index"]), (8, 2))
            self.assertIsInstance(by_name["Anisotropy"]["value"], int)
            self.assertEqual((by_name["ShadowMeshQuality"]["value"], by_name["ShadowMeshQuality"]["index"]), ("Low", 0))
            self.assertEqual((by_name["VolumetricCloudsQuality"]["value"], by_name["VolumetricCloudsQuality"]["index"]), ("Off", 0))
            self.assertEqual((by_name["ScreenSpaceReflectionsQuality"]["value"], by_name["ScreenSpaceReflectionsQuality"]["index"]), ("Off", 0))
            self.assertEqual((by_name["RyzenSMTUtilization"]["value"], by_name["RyzenSMTUtilization"]["index"]), ("On", 1))
            self.assertEqual((by_name["HDDMode2"]["value"], by_name["HDDMode2"]["index"]), ("Off", 0))
            self.assertEqual((by_name["FSR_AntiLag2Mode"]["value"], by_name["FSR_AntiLag2Mode"]["index"]), ("Disabled", 0))
            # Idempotent on second pass
            self.assertEqual(optimizer.tune_cyberpunk_user_settings_json(tuned_txt, hw_obj)[1], [])

    def test_heroic_config_tuner_and_optiscaler_log_hygiene_transformers(self) -> None:
        h_json = json.dumps(
            {
                "1423049311": {
                    "verboseLogs": True,
                    "winePrefix": "/home/deck/Games/Heroic/Prefixes/default/Cyberpunk 2077",
                    "launcherArgs": "-nobattleye -benchmark --launcher-skip",
                    "wineVersion": {"name": "GE-Proton-latest"},
                },
                "version": "v0",
            },
            indent=2,
        ) + "\n"
        h_out, h_chg = optimizer.tune_heroic_game_config_json(h_json)
        self.assertEqual(len(h_chg), 2)
        h_doc = json.loads(h_out)
        self.assertIs(h_doc["1423049311"]["verboseLogs"], False)
        self.assertEqual(h_doc["1423049311"]["launcherArgs"], "-nobattleye")
        self.assertEqual(optimizer.tune_heroic_game_config_json(h_out)[1], [])

        # OptiScaler CRLF hygiene: LogToFile=true + LogLevel=2 + Watermark=true -> LogToFile=false + LogLevel=3 (NEVER 0!) + Watermark=false
        crlf_opti = b"[Log]\r\nLogToFile=true\r\nLogLevel=2\r\n[FSR]\r\nFsr4EnableWatermark=true\r\n"
        cleaned_opti, o_chg = optimizer.tune_optiscaler_ini_hygiene_bytes(crlf_opti)
        self.assertEqual(len(o_chg), 3)
        self.assertNotIn(b"\r\r\n", cleaned_opti)
        self.assertEqual(cleaned_opti.count(b"\n"), cleaned_opti.count(b"\r\n"))
        self.assertIn(b"LogToFile=false\r\n", cleaned_opti)
        self.assertIn(b"LogLevel=3\r\n", cleaned_opti)
        self.assertNotIn(b"LogLevel=0", cleaned_opti)
        self.assertIn(b"Fsr4EnableWatermark=false\r\n", cleaned_opti)
        # Idempotent and preserves quiet LogLevel=4
        self.assertEqual(optimizer.tune_optiscaler_ini_hygiene_bytes(cleaned_opti)[1], [])
        quiet_4 = b"[Log]\nLogToFile=false\nLogLevel=4\n[FSR]\nFsr4EnableWatermark=false\n"
        self.assertEqual(optimizer.tune_optiscaler_ini_hygiene_bytes(quiet_4)[1], [])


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

    def test_e2e_cyberpunk_heroic_optiscaler_logs_exclusions_backup_rollback_and_live_reminder(self) -> None:
        hw = resolve_hardware_profile({"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002"})
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)

            # 1. Cyberpunk 2077 UserSettings.json inside Heroic prefix
            cp_p = (
                home
                / "Games/Heroic/Prefixes/default/Cyberpunk 2077/pfx/drive_c/users/steamuser/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json"
            )
            cp_p.parent.mkdir(parents=True)
            orig_cp = (
                json.dumps(
                    {
                        "version": 80,
                        "data": [
                            {"group_name": "/graphics/presets", "options": [{"name": "FSR4", "is_dynamic": True, "value": "Ultra", "index": 1}]},
                            {"group_name": "/utilities", "options": [{"name": "RyzenSMTUtilization", "value": "Auto", "index": 0, "values": ["Auto", "On", "Off"]}]},
                        ],
                    },
                    indent=4,
                )
                + "\n"
            ).encode("utf-8")
            cp_p.write_bytes(orig_cp)

            # 2. Heroic GamesConfig JSON
            hcfg_p = home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/GamesConfig/1423049311.json"
            hcfg_p.parent.mkdir(parents=True)
            orig_hcfg = b'{\n  "1423049311": {\n    "verboseLogs": true,\n    "launcherArgs": "-benchmark -dx12",\n    "wineVersion": {}\n  }\n}\n'
            hcfg_p.write_bytes(orig_hcfg)

            # 3. Active game OptiScaler.ini vs Heroic root orphan vs HelixSR-Scaler-backup (orphans & backups MUST be skipped!)
            active_opti = home / "Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini"
            backup_opti = home / "Games/Heroic/Cyberpunk 2077/HelixSR-Scaler-backup/OptiScaler.ini"
            orphan_opti = home / "Games/Heroic/OptiScaler.ini"
            active_opti.parent.mkdir(parents=True)
            backup_opti.parent.mkdir(parents=True)
            orig_opti = b"[Log]\nLogToFile=true\nLogLevel=2\n[FSR]\nFsr4EnableWatermark=true\n"
            active_opti.write_bytes(orig_opti)
            backup_opti.write_bytes(orig_opti)
            orphan_opti.write_bytes(orig_opti)

            # Ensure Steam root dir exists
            (home / ".local/share/Steam/steamapps/common").mkdir(parents=True)

            res = optimizer.execute_local_optimize(
                hw, only="games,heroic,optiscaler-logs", home_dir=home, dry_run=False, wineserver_running=False, steam_running=False
            )
            self.assertIsNotNone(res["backup_id"])
            self.assertEqual(len(res["changes"]), 3)
            # Backup and root orphan OptiScaler.ini MUST remain untouched!
            self.assertEqual(backup_opti.read_bytes(), orig_opti)
            self.assertEqual(orphan_opti.read_bytes(), orig_opti)
            self.assertIn(b"LogToFile=false\nLogLevel=3\n", active_opti.read_bytes())
            self.assertIn(b'"verboseLogs": false', hcfg_p.read_bytes())
            self.assertIn(b'"index": 3', cp_p.read_bytes())

            # Report includes mandatory `Next step (verify live in-game):` reminder
            rep = optimizer.format_optimize_report(hw.display_name, "deck@192.168.0.228", res, only="games,heroic,optiscaler-logs", dry_run=False)
            self.assertIn("Next step (verify live in-game):", rep)
            self.assertIn("steamos-tune live deck@192.168.0.228", rep)

            # Full `--rollback latest` restores Cyberpunk, Heroic JSON, and OptiScaler.ini byte-for-byte!
            rb = optimizer.execute_local_rollback("latest", home_dir=home, wineserver_running=False, steam_running=False)
            self.assertEqual(rb["backup_id"], res["backup_id"])
            self.assertEqual(cp_p.read_bytes(), orig_cp)
            self.assertEqual(hcfg_p.read_bytes(), orig_hcfg)
            self.assertEqual(active_opti.read_bytes(), orig_opti)


if __name__ == "__main__":
    unittest.main()
