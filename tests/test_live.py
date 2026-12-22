from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from steamos_tune import cli, live


XPROP_GAME_MODE = """\
_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x200003
GAMESCOPE_FOCUSED_APP(CARDINAL) = 1091500
GAMESCOPE_FOCUSED_APP_GFX(CARDINAL) = 1091500
GAMESCOPE_FOCUSABLE_APPS(CARDINAL) = 769, 1091500
GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK(CARDINAL) = 90
GAMESCOPE_FPS_LIMIT(CARDINAL) = 45
GAMESCOPE_DISPLAY_SUPPORTS_HDR(CARDINAL) = 1
GAMESCOPE_DISPLAY_HDR_ENABLED(CARDINAL) = 0
"""


def _game_data(**overrides) -> dict:
    data = {
        "collector": {"sample_sec": 2, "window_sec": 2.0, "elapsed_ms": 2100, "errors": []},
        "session": {"mode": "game_mode", "steam_running": True, "display": ":0", "display_source": "steam environ"},
        "gamescope": {
            "available": True,
            "focused_app": 1091500,
            "refresh_hz": 90,
            "fps_limit": 0,
            "hdr_supported": True,
            "hdr_enabled": False,
            "atoms": {},
        },
        "game": {
            "pid": 4242,
            "kind": "proton",
            "exe": "Cyberpunk2077.exe",
            "exe_dir": "~/Games/Heroic/Cyberpunk 2077/bin/x64",
            "steam_appid": None,
            "rss_mb": 6200,
            "candidates": 1,
            "cpu_pct": 180.0,
            "busiest_thread_pct": 55.0,
            "busiest_thread": "GameThread",
            "top_threads": [{"name": "GameThread", "cpu_pct": 55.0}, {"name": "RenderThread", "cpu_pct": 41.0}],
            "ntsync_active": True,
            "ntsync_source": "wineserver",
            "layers": {"mako": True, "lsfg": False, "mangohud": False, "fsr4_dll": True, "optiscaler": False, "proxy_dlls": ["dxgi.dll"]},
            "mako_runtime": {
                "file": "~/.config/mako-render/runtime-state/4242.json",
                "matched_by": "pid",
                "age_sec": 1.2,
                "profile": "Cyberpunk-2077",
                "frame_generation_active": True,
                "model": "mako",
                "effective_flow_scale": 0.8,
                "error": None,
            },
            "upscaler_log": {
                "file": "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.log",
                "hlx_fsr4": True,
                "int8_lite": True,
                "ffx_evaluate": True,
                "model_e": False,
                "render_resolution": "853x533",
                "age_sec": 0.5,
            },
        },
        "apu": {
            "gpu_card": "card0",
            "gpu_busy_pct": 70.0,
            "gpu_busy_peak_pct": 80,
            "gpu_clk_mhz": 1400,
            "gpu_clk_max_mhz": 1600,
            "apu_power_w": 13.8,
            "apu_temp_c": 71.0,
            "cpu_avg_mhz": 2900,
            "cpu_util_pct": 48.0,
            "samples": 20,
        },
        "cpu_hogs": [{"comm": "mangoapp", "cpu_pct": 7.8, "procs": 1, "known": True}],
        "steamosctl": {"cpu_scheduler": "lavd", "cpu_boost": "enabled", "tdp_limit": "15"},
        "decky": {"rpc_ok": True},
        "steam_cef": {"ok": True, "pages": 11, "shared_js_context": True},
        "battery": {"capacity_pct": 76, "status": "Discharging", "power_w": 17.9},
    }
    for path, val in overrides.items():
        cur = data
        keys = path.split(".")
        for k in keys[:-1]:
            cur = cur[k]
        cur[keys[-1]] = val
    return data


class TestLiveParsers(unittest.TestCase):
    def test_xprop_root_parser_game_mode_and_missing_atoms(self) -> None:
        gs = live.parse_xprop_root(XPROP_GAME_MODE)
        self.assertEqual(gs["focused_app"], 1091500)
        self.assertEqual(gs["refresh_hz"], 90)
        self.assertEqual(gs["fps_limit"], 45)
        self.assertIs(gs["hdr_supported"], True)
        self.assertIs(gs["hdr_enabled"], False)
        self.assertIn("GAMESCOPE_FOCUSABLE_APPS", gs["atoms"])

        desktop = live.parse_xprop_root("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n")
        for key in ("focused_app", "refresh_hz", "fps_limit", "hdr_supported", "hdr_enabled"):
            self.assertIsNone(desktop[key])
        self.assertEqual(desktop["atoms"], {})
        self.assertIsNone(live.parse_xprop_root("")["fps_limit"])

    def test_env_file_and_proc_environ_parsers(self) -> None:
        env = live.parse_env_assignments(
            "# gamescope session\nexport DISPLAY=:0\nGAMESCOPE_WAYLAND_DISPLAY='gamescope-0'\nXAUTHORITY=\"/run/user/1000/xauth_abc\"\nnot a line\n"
        )
        self.assertEqual(env, {"DISPLAY": ":0", "GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0", "XAUTHORITY": "/run/user/1000/xauth_abc"})
        penv = live.parse_environ_bytes(b"SteamAppId=1091500\x00WINEPREFIX=/home/deck/pfx\x00EMPTY=\x00junk\x00")
        self.assertEqual(penv, {"SteamAppId": "1091500", "WINEPREFIX": "/home/deck/pfx", "EMPTY": ""})

    def test_game_process_filtering_proton_native_and_helpers(self) -> None:
        cls = live.classify_game_process
        self.assertEqual(cls([r"Z:\home\deck\Games\Heroic\Cyberpunk 2077\bin\x64\Cyberpunk2077.exe"], None), "proton")
        self.assertEqual(cls([r"C:\Program Files\Game\Game-Win64-Shipping.exe", "-dx12"], {}), "proton")
        for helper in (
            r"C:\windows\system32\explorer.exe",
            r"C:\windows\system32\services.exe",
            r"C:\windows\system32\steam.exe",
            r"C:\windows\system32\winedevice.exe",
            r"C:\windows\system32\conhost.exe",
            r"C:\windows\system32\svchost.exe",
            r"C:\windows\system32\plugplay.exe",
            r"C:\windows\system32\rpcss.exe",
            r"C:\windows\system32\tabtip.exe",
            r"C:\windows\system32\start.exe",
            r"C:\Program Files (x86)\Steam\steamwebhelper.exe",
            r"Z:\home\deck\Games\CP2077\REDprelauncher\REDlauncher.exe",
            r"C:\Program Files\Rockstar Games\Launcher\Launcher.exe",
            r"C:\Program Files\Rockstar Games\Launcher\LauncherPatcher.exe",
            r"C:\Program Files\Rockstar Games\Social Club\SocialClubHelper.exe",
            r"C:\windows\system32\xalia.exe",
        ):
            self.assertIsNone(cls([helper], {"SteamAppId": "1091500"}), helper)
        # Wrapper processes carrying SteamAppId (or a .exe *argument*) are never the game
        steam_env = {"SteamAppId": "1091500"}
        self.assertIsNone(cls(["/usr/bin/python3", "/home/deck/proton", "waitforexitandrun", r"Z:\g\Game.exe"], steam_env))
        self.assertIsNone(cls(["/home/deck/.local/share/Steam/ubuntu12_32/reaper", "SteamLaunch", "AppId=1091500"], steam_env))
        self.assertIsNone(cls(["/bin/bash", "/home/deck/.local/bin/mako-run"], steam_env))
        self.assertIsNone(cls(["wineserver"], steam_env))
        self.assertIsNone(cls(["/usr/bin/timidity", "-iA"], steam_env))
        self.assertIsNone(cls(["/usr/lib/pressure-vessel/from-host/bin/pv-adverb"], steam_env))
        self.assertIsNone(cls(["/usr/bin/steam-runtime-launcher-service"], steam_env))
        # Heroic GOG service (`comet`), MAKO frame-gen host, and Flatpak/UMU helpers are never the game
        for wrapper in (
            "/app/bin/comet",
            "/home/deck/.local/share/mako-render/bin/mako-fg-host",
            "/home/deck/.local/share/mako-render/bin/mako-cli",
            "/usr/bin/flatpak-spawn",
            "/usr/bin/umu-launcher",
        ):
            self.assertIsNone(cls([wrapper], {"SteamAppId": "4052902241"}), wrapper)
        # Native Linux game: requires a non-zero SteamAppId / SteamGameId
        self.assertEqual(cls(["/home/deck/.local/share/Steam/steamapps/common/Hades II/Hades2"], steam_env), "native")
        self.assertEqual(cls(["./HollowKnight.x86_64"], {"SteamGameId": "367520"}), "native")
        self.assertIsNone(cls(["./HollowKnight.x86_64"], {"SteamAppId": "0"}))
        self.assertIsNone(cls(["/usr/bin/kwrite"], {}))
        self.assertIsNone(cls([], {}))

    def test_windows_to_unix_path_translation(self) -> None:
        w2u = live.windows_to_unix_path
        self.assertEqual(w2u(r"Z:\home\deck\Games\GTAV\GTA5_Enhanced.exe"), "/home/deck/Games/GTAV/GTA5_Enhanced.exe")
        self.assertEqual(
            w2u(r"C:\Program Files\Game\Game.exe", "/home/deck/.local/share/Steam/steamapps/compatdata/1/pfx/"),
            "/home/deck/.local/share/Steam/steamapps/compatdata/1/pfx/drive_c/Program Files/Game/Game.exe",
        )
        self.assertIsNone(w2u(r"C:\Game\Game.exe", None))
        self.assertIsNone(w2u(r"D:\Game\Game.exe", "/pfx"))
        self.assertEqual(w2u("/home/deck/Game.exe"), "/home/deck/Game.exe")
        self.assertIsNone(w2u(""))

    def test_proc_stat_and_thread_cpu_delta_calculation(self) -> None:
        total_idle = live.parse_proc_stat_cpu("cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 50 0 25 400 25 0 0 0 0 0\n")
        self.assertEqual(total_idle, (1000, 850))
        # comm containing spaces and parentheses must not shift fields
        t0 = "4242 (Render (Thread) 1) R 1 2 3 4 5 6 7 8 9 10 300 100 0 0 20 0 30 0 99 123456 1500 rest"
        t1 = "4242 (Render (Thread) 1) R 1 2 3 4 5 6 7 8 9 10 460 140 0 0 20 0 30 0 99 123456 1500 rest"
        c0, ticks0, rss0 = live.parse_pid_stat(t0)
        c1, ticks1, _ = live.parse_pid_stat(t1)
        self.assertEqual(c0, "Render (Thread) 1")
        self.assertEqual((ticks0, ticks1, rss0), (400, 600, 1500))
        # 200 ticks over 2.0 s at 100 Hz = one fully pegged core
        self.assertEqual(live.cpu_pct(ticks1 - ticks0, 2.0, 100), 100.0)
        self.assertEqual(live.cpu_pct(25, 0.5, 100), 50.0)
        self.assertIsNone(live.cpu_pct(10, 0, 100))
        self.assertIsNone(live.parse_pid_stat("garbage"))
        self.assertIsNone(live.parse_pid_stat(""))

    def test_pp_dpm_sclk_parser(self) -> None:
        self.assertEqual(live.parse_pp_dpm_sclk("0: 200Mhz \n1: 1100Mhz *\n2: 1600Mhz \n"), (1100, 1600))
        self.assertEqual(live.parse_pp_dpm_sclk("0: 200Mhz\n1: 1600Mhz\n"), (None, 1600))
        self.assertEqual(live.parse_pp_dpm_sclk(""), (None, None))

    def test_maps_layer_proof_only_counts_proxy_dlls_inside_game_dir(self) -> None:
        game_dir = "/home/deck/Games/Heroic/Cyberpunk 2077/bin/x64"
        maps = "\n".join([
            "7f00-7f10 r-xp 00000000 08:01 1 /usr/lib/libmako_vk_layer.so",
            "7f10-7f20 r-xp 00000000 08:01 2 /usr/lib/mangohud/libMangoHud.so",
            f"7f20-7f30 r--p 00000000 08:01 3 {game_dir}/dxgi.dll",
            f"7f30-7f40 r--p 00000000 08:01 4 {game_dir}/amd_fidelityfx_upscaler_dx12.dll",
            "7f40-7f50 r--p 00000000 08:01 5 /home/deck/.local/share/Steam/steamapps/common/Proton/files/lib/wine/x86_64-windows/winmm.dll",
            "7f50-7f60 rw-p 00000000 00:00 0 [heap]",
            "7f60-7f70 r--p 00000000 00:00 0",
        ])
        layers = live.scan_maps_for_layers(maps, game_dir)
        self.assertTrue(layers["mako"])
        self.assertTrue(layers["mangohud"])
        self.assertTrue(layers["fsr4_dll"])
        self.assertFalse(layers["lsfg"])
        self.assertFalse(layers["optiscaler"])
        self.assertEqual(layers["proxy_dlls"], ["dxgi.dll"])  # Wine's own winmm.dll is NOT a proxy
        self.assertEqual(live.scan_maps_for_layers("", None)["proxy_dlls"], [])

    def test_optiscaler_log_reverse_tail_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "OptiScaler.log"
            filler = "[debug] early noise line with Render Resolution: 640x360\n" * 6000
            tail = (
                "[info] FSR4 provider: HLX-FSR-4 INT8 Lite (model-e)\n"
                "[trace] FFXFeatureDx12::EvaluateInternal frame 9123\n"
                "[info] Render Resolution: 853x533 Display: 1280x800\n"
            )
            log.write_text(filler + tail, encoding="utf-8")
            text = live.read_tail(str(log), 4096)
            self.assertIsNotNone(text)
            self.assertLessEqual(len(text.encode("utf-8")), 4096)
            self.assertTrue(text.startswith("[debug]") or text.startswith("[info]"))  # partial first line dropped
            res = live.scan_upscaler_log(text)
            self.assertEqual(
                res,
                {"hlx_fsr4": True, "int8_lite": True, "ffx_evaluate": True, "model_e": True, "render_resolution": "853x533"},
            )
            self.assertIsNone(live.read_tail(str(Path(tmp) / "missing.log")))
        empty = live.scan_upscaler_log("")
        self.assertFalse(any(empty[k] for k in ("hlx_fsr4", "int8_lite", "ffx_evaluate", "model_e")))
        self.assertIsNone(empty["render_resolution"])

    def test_cpu_hog_aggregation(self) -> None:
        rows = [("steamwebhelper", 1.5), ("steamwebhelper", 2.0), ("mangoapp", 7.8), ("kworker/0:1", 0.4), ("bash", None), ("kcompactd0", 3.0)]
        hogs = live.aggregate_cpu_hogs(rows, min_pct=3.0)
        self.assertEqual([h["comm"] for h in hogs], ["mangoapp", "steamwebhelper", "kcompactd0"])
        self.assertEqual(hogs[1], {"comm": "steamwebhelper", "cpu_pct": 3.5, "procs": 2, "known": True})
        self.assertTrue(all(h["known"] for h in hogs))

    def test_mako_runtime_state_pid_matching_rejects_substring_and_conflicting_pids(self) -> None:
        sel = live.select_mako_runtime_state
        rs = "/home/deck/.config/mako-render/runtime-state/"
        unrelated = (rs + "35380.json", 2000.0, {"pid": 35380, "frame_generation_active": True})
        real = (rs + "3538.json", 1000.0, {"pid": 3538, "frame_generation_active": False})
        # Codex P2 regression: game PID 3538 must never match the newer unrelated 35380.json
        self.assertEqual(sel([unrelated, real], 3538), (rs + "3538.json", "pid"))
        self.assertEqual(sel([unrelated, real], "3538"), (rs + "3538.json", "pid"))
        # JSON pid wins even when the filename carries no pid
        self.assertEqual(sel([unrelated, (rs + "state-a.json", 10.0, {"pid": "3538"})], 3538), (rs + "state-a.json", "pid"))
        # Filename token match requires digit boundaries and no conflicting JSON pid
        tok = (rs + "mako-3538-vk.json", 500.0, {"frame_generation_active": True})
        sub_only = (rs + "35380.json", 3000.0, {"frame_generation_active": True})
        self.assertEqual(sel([sub_only, tok], 3538), (rs + "mako-3538-vk.json", "filename"))
        liar = (rs + "3538.json", 4000.0, {"pid": 9999})
        self.assertEqual(sel([liar, tok], 3538), (rs + "mako-3538-vk.json", "filename"))
        # Newest fallback skips files that declare another pid; nothing eligible -> (None, None)
        anon_old = (rs + "current.json", 100.0, {})
        self.assertEqual(sel([unrelated, liar, anon_old], 3538), (rs + "current.json", "newest"))
        self.assertEqual(sel([unrelated, liar], 3538), (None, None))
        self.assertEqual(sel([], 3538), (None, None))
        self.assertEqual(sel([(rs + "broken.json", 50.0, None)], 3538), (rs + "broken.json", "newest"))


class TestLiveVerdict(unittest.TestCase):
    def test_idle_when_no_game_still_reports_hogs(self) -> None:
        v = live.classify_live_verdict(_game_data(game=None))
        self.assertEqual(v["verdict"], "IDLE")
        self.assertIn("mangoapp", v["reason"])
        self.assertEqual(live.classify_live_verdict({})["verdict"], "IDLE")

    def test_cpu_bound(self) -> None:
        v = live.classify_live_verdict(_game_data(**{"game.busiest_thread_pct": 97.0, "apu.gpu_busy_pct": 62.0}))
        self.assertEqual(v["verdict"], "CPU-BOUND")
        self.assertIn("GameThread", v["reason"])

    def test_gpu_bound_at_max_clocks_and_power_limited(self) -> None:
        v = live.classify_live_verdict(_game_data(**{"apu.gpu_busy_pct": 96.0, "apu.gpu_clk_mhz": 1600}))
        self.assertEqual(v["verdict"], "GPU-BOUND")
        # 97% busy at low clocks without a cap -> TDP/power-limited GPU-BOUND
        v_pwr = live.classify_live_verdict(_game_data(**{"apu.gpu_busy_pct": 97.0, "apu.gpu_clk_mhz": 900}))
        self.assertEqual(v_pwr["verdict"], "GPU-BOUND")
        self.assertIn("power/TDP-limited", v_pwr["reason"])

    def test_cap_limited_including_downclocked_busy_gpu_under_cap(self) -> None:
        v = live.classify_live_verdict(_game_data(**{"gamescope.fps_limit": 45}))
        self.assertEqual(v["verdict"], "CAP-LIMITED")
        self.assertIn("45", v["reason"])
        self.assertIn("90 Hz", v["reason"])
        # amdgpu downclocks under a cap so busy % rises: 90% busy @ 800/1600 MHz is still CAP-LIMITED
        v_dc = live.classify_live_verdict(_game_data(**{"gamescope.fps_limit": 45, "apu.gpu_busy_pct": 90.0, "apu.gpu_clk_mhz": 800}))
        self.assertEqual(v_dc["verdict"], "CAP-LIMITED")
        # Cap at panel refresh with plenty of headroom -> CAP-LIMITED (must NOT print "90 < 90 Hz panel")
        v_eq = live.classify_live_verdict(_game_data(**{"gamescope.fps_limit": 90, "apu.gpu_busy_pct": 50.0, "game.busiest_thread_pct": 40.0}))
        self.assertEqual(v_eq["verdict"], "CAP-LIMITED")
        self.assertIn("Gamescope FPS limit 90;", v_eq["reason"])
        self.assertNotIn("< 90 Hz", v_eq["reason"])
        # Cap below panel but GPU saturated at max clocks -> game cannot reach the cap -> GPU-BOUND
        v_gpu = live.classify_live_verdict(_game_data(**{"gamescope.fps_limit": 60, "apu.gpu_busy_pct": 99.0, "apu.gpu_clk_mhz": 1600}))
        self.assertEqual(v_gpu["verdict"], "GPU-BOUND")

    def test_balanced(self) -> None:
        v = live.classify_live_verdict(_game_data())
        self.assertEqual(v["verdict"], "BALANCED")
        self.assertIn(v["verdict"], live.LIVE_VERDICTS)


class TestLiveRenderingAndRedaction(unittest.TestCase):
    def test_terminal_render_game_and_idle_have_no_none(self) -> None:
        data = _game_data(**{"gamescope.fps_limit": 45})
        out = live.render_live_terminal("deck@host", data, live.classify_live_verdict(data), no_color=True)
        self.assertIn("Verdict  : CAP-LIMITED", out)
        self.assertIn("Gamescope 90 Hz | FPS limit 45 | HDR off (supported)", out)
        self.assertIn("Cyberpunk2077.exe (Proton", out)
        self.assertIn("NTSYNC yes (wineserver fd)", out)
        self.assertIn("MAKO, FSR4 DLL, proxy dxgi.dll", out)
        self.assertIn("MAKO FG  : active (profile Cyberpunk-2077", out)
        self.assertIn("HLX-FSR-4 yes, INT8 Lite yes", out)
        self.assertIn("mangoapp 7.8% [Steam Performance Overlay]", out)
        self.assertIn("Decky RPC OK | Steam CEF OK (11 pages, SharedJSContext)", out)
        self.assertNotIn("None", out)
        self.assertNotIn("\x1b[", out)

        idle = _game_data(game=None, apu={}, steamosctl=None, battery=None, cpu_hogs=[], gamescope={"available": False, "error": "xprop or DISPLAY unavailable"})
        idle["collector"]["sample_sec"] = 0
        out_idle = live.render_live_terminal("deck@host", idle, live.classify_live_verdict(idle), no_color=True)
        self.assertIn("Verdict  : IDLE", out_idle)
        self.assertIn("instant snapshot", out_idle)
        self.assertIn("Game     : none running (idle)", out_idle)
        self.assertNotIn("None", out_idle)

    def test_secret_redaction(self) -> None:
        payload = {
            "decky": {"rpc_ok": True, "token": "s3cr3t-token", "auth_token": "abc"},
            "steam_cef": {"ok": True, "pages": [{"title": "SharedJSContext", "webSocketDebuggerUrl": "ws://127.0.0.1:8080/devtools/page/X"}]},
            "nested": [{"Authorization": "Bearer xyz", "keep": 1}],
        }
        red = live.redact_live_payload(payload)
        dumped = json.dumps(red)
        for secret in ("s3cr3t-token", "abc", "Bearer xyz", "ws://127.0.0.1"):
            self.assertNotIn(secret, dumped)
        self.assertEqual(red["decky"], {"rpc_ok": True})
        self.assertEqual(red["nested"], [{"keep": 1}])
        # Collector source never returns the Decky token body
        self.assertIn("/auth/token", live.REMOTE_LIVE_PY)
        self.assertNotIn('"token"', live.REMOTE_LIVE_PY)

    def test_run_live_json_output_redacts_and_includes_verdict(self) -> None:
        data = _game_data(**{"game.busiest_thread_pct": 97.0, "apu.gpu_busy_pct": 60.0})
        data["decky"]["token"] = "leaky"
        buf = io.StringIO()
        with mock.patch.object(live, "run_live_collector", return_value=data), mock.patch("sys.stdout", buf):
            rc = live.run_live("deck@host", None, None, None, 10, False, 2, as_json=True, no_color=True)
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["verdict"]["verdict"], "CPU-BOUND")
        self.assertNotIn("leaky", buf.getvalue())
        self.assertEqual(doc["host"], "deck@host")

        err = io.StringIO()
        with mock.patch.object(live, "run_live_collector", side_effect=RuntimeError("SSH live probe failed (exit 255)")), mock.patch("sys.stderr", err):
            self.assertEqual(live.run_live("deck@host", None, None, None, 10, False, 2, as_json=False, no_color=True), 2)
        self.assertIn("SSH live probe failed", err.getvalue())


class TestLiveCliAndCollector(unittest.TestCase):
    def test_cli_arg_parsing_and_sample_validation(self) -> None:
        self.assertIn("live", cli.SUBCOMMANDS)
        a = cli.parse_args(["live", "deck@192.168.0.228", "--sample", "5", "--json", "-i", "/tmp/key", "--timeout", "7"])
        self.assertEqual((a.command, a.host, a.sample, a.as_json, a.key, a.timeout), ("live", "deck@192.168.0.228", 5, True, "/tmp/key", 7))
        d = cli.parse_args(["live"])
        self.assertEqual((d.sample, d.as_json, d.no_color), (2, False, False))
        self.assertEqual(cli.parse_args(["live", "--sample", "0", "--no-color"]).sample, 0)
        for bad in ("31", "-1", "two"):
            with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                cli.parse_args(["live", "--sample", bad])

    def test_main_dispatches_live_without_audit_collector(self) -> None:
        with mock.patch.object(cli, "run_live", return_value=0) as m_live, mock.patch.object(cli, "run_remote_collector") as m_audit:
            self.assertEqual(cli.main(["live", "deck@host", "--sample", "3"]), 0)
        m_audit.assert_not_called()
        kwargs = m_live.call_args.kwargs
        self.assertEqual((kwargs["host"], kwargs["sample"], kwargs["as_json"]), ("deck@host", 3, False))

    def test_ssh_command_and_collector_compiles(self) -> None:
        with mock.patch("shutil.which", return_value="/usr/bin/ssh"):
            cmd = live.build_live_ssh_cmd("deck@host", "/k", None, 2222, 9, False, 4)
        self.assertEqual(cmd[-3:], ["--", "deck@host", "python3 - --sample 4"])
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("2222", cmd)
        compile(live.REMOTE_LIVE_PY, "<REMOTE_LIVE_PY>", "exec")
        self.assertTrue(live.REMOTE_LIVE_PY.startswith(live._LIVE_HELPERS_SRC))
        self.assertNotIn("pgrep", live.REMOTE_LIVE_PY)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.path.isdir("/proc/self"), "requires Linux /proc")
    def test_end_to_end_collector_detects_fake_proton_game_busy_thread_and_log(self) -> None:
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("sh not available")
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp) / "Fake Game" / "bin"
            game_dir.mkdir(parents=True)
            fake_home = Path(tmp) / "home"
            rs_dir = fake_home / ".config" / "mako-render" / "runtime-state"
            rs_dir.mkdir(parents=True)
            (game_dir / "OptiScaler.log").write_text(
                "[info] HLX-FSR-4 INT8 Lite\n[info] Render Resolution: 960x600\n", encoding="utf-8"
            )
            win_exe = "Z:" + str(game_dir / "FakeGame.exe").replace("/", "\\")
            proc = subprocess.Popen(
                [win_exe, "-c", "while :; do :; done"],
                executable=sh,
                cwd=str(game_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                # Real state for the game pid (older) + unrelated newer state whose name contains the pid as a substring
                real_state = rs_dir / f"{proc.pid}.json"
                real_state.write_text(
                    json.dumps({"pid": proc.pid, "frame_generation_active": False, "applied": {"name": "Fake-Game"}}),
                    encoding="utf-8",
                )
                os.utime(real_state, (time.time() - 60, time.time() - 60))
                (rs_dir / f"{proc.pid}0.json").write_text(
                    json.dumps({"pid": proc.pid * 10, "frame_generation_active": True, "applied": {"name": "Other"}}),
                    encoding="utf-8",
                )
                time.sleep(0.2)
                res = subprocess.run(
                    [sys.executable, "-", "--sample", "1"],
                    input=live.REMOTE_LIVE_PY,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env={**os.environ, "HOME": str(fake_home)},
                )
            finally:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout.strip().splitlines()[-1])
        for key in ("collector", "session", "gamescope", "game", "apu", "cpu_hogs", "decky", "steam_cef", "battery"):
            self.assertIn(key, data)
        game = data["game"]
        self.assertIsNotNone(game, data)
        self.assertEqual(game["pid"], proc.pid)
        self.assertEqual((game["exe"], game["kind"]), ("FakeGame.exe", "proton"))
        self.assertGreaterEqual(game["busiest_thread_pct"], 50.0)
        self.assertIs(game["ntsync_active"], False)
        self.assertTrue(game["upscaler_log"]["hlx_fsr4"])
        self.assertEqual(game["upscaler_log"]["render_resolution"], "960x600")
        mrt = game["mako_runtime"]
        self.assertIsNotNone(mrt)
        self.assertEqual((mrt["file"], mrt["matched_by"]), (f"~/.config/mako-render/runtime-state/{proc.pid}.json", "pid"))
        self.assertIs(mrt["frame_generation_active"], False)
        self.assertEqual(mrt["profile"], "Fake-Game")
        self.assertNotIn("token", json.dumps(data["decky"]).lower())
        self.assertIn(live.classify_live_verdict(data)["verdict"], live.LIVE_VERDICTS)

    def test_flatpak_nspid_start_ticks_and_steamosctl_cleaning(self) -> None:
        self.assertEqual(live.parse_nspids("Name:\tCyberpunk\nNSpid:\t39371\t795\nState:\tR\n"), [39371, 795])
        self.assertEqual(live.parse_nspids("Name:\tfoo\n"), [])
        # /proc/<pid>/stat field 22 (fields[19] after `) `) is starttime
        stat_sample = "39371 (GameThread) R 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 14459964 20 21"
        self.assertEqual(live.parse_pid_start_ticks(stat_sample), 14459964)
        self.assertEqual(live.clean_steamosctl_value("CPU Scheduler: lavd"), "lavd")
        self.assertEqual(live.clean_steamosctl_value("CPU Boost State: enabled"), "enabled")
        self.assertEqual(live.clean_steamosctl_value("TDP limit: 15"), "15")
        self.assertEqual(live.clean_steamosctl_value("lavd"), "lavd")
        entries = [
            ("/rs/795-14459964-frame-generation.json", 100.0, {"pid": 795, "process_start_ticks": 14459964, "frame_generation_active": True}),
            ("/rs/795-99999999-frame-generation.json", 200.0, {"pid": 795, "process_start_ticks": 99999999, "frame_generation_active": False}),
        ]
        chosen, how = live.select_mako_runtime_state(entries, 39371, game_pids=[39371, 795], game_start_ticks=14459964)
        self.assertEqual((chosen, how), ("/rs/795-14459964-frame-generation.json", "pid"))
        # Float formatting strips f32 tail noise
        data = _game_data()
        data["game"]["mako_runtime"]["effective_flow_scale"] = 0.800000012
        out = live.render_live_terminal("deck@host", data, live.classify_live_verdict(data), no_color=True)
        self.assertIn("flow 0.8,", out)
        self.assertNotIn("0.800000012", out)

    def test_select_game_candidate_prefers_focused_appid_over_rss(self) -> None:
        bg_big = (900000, 1001, "proton", {"SteamAppId": "1091500"})
        fg_small = (250000, 2002, "proton", {"SteamAppId": "1593500"})
        fg_shortcut = (180000, 3003, "proton", {"SteamGameId": str((4052902241 << 32) | 0x02000000)})
        # Focused Steam AppID wins over larger background RSS
        self.assertEqual(live.select_game_candidate([bg_big, fg_small], focused_app=1593500)[1], 2002)
        # Focused non-Steam shortcut 32-bit AppID matches 64-bit SteamGameId
        self.assertEqual(live.select_game_candidate([bg_big, fg_shortcut], focused_app=4052902241)[1], 3003)
        # Heroic/UMU overrides SteamAppId to the upstream Protonfixes ID (1091500) while keeping the
        # shortcut's 64-bit GameID in SteamOverlayGameId / UMU_STEAM_GAME_ID -> must still match focused_app!
        fg_umu = (
            250000,
            3004,
            "proton",
            {
                "SteamAppId": "1091500",
                "SteamGameId": "1091500",
                "STEAM_COMPAT_APP_ID": "1091500",
                "SteamOverlayGameId": str((4052902241 << 32) | 0x02000000),
                "UMU_STEAM_GAME_ID": str((4052902241 << 32) | 0x02000000),
            },
        )
        self.assertEqual(live.select_game_candidate([bg_big, fg_umu], focused_app=4052902241)[1], 3004)
        # Even if a tiny native helper also carries SteamAppId=4052902241, UMU game matches focused_app and wins by RSS
        tiny_helper = (2560, 3005, "native", {"SteamAppId": "4052902241"})
        self.assertEqual(live.select_game_candidate([tiny_helper, fg_umu], focused_app=4052902241)[1], 3004)
        # Steam UI (769) or unknown focus falls back to largest RSS
        self.assertEqual(live.select_game_candidate([bg_big, fg_small], focused_app=769)[1], 1001)
        self.assertEqual(live.select_game_candidate([bg_big, fg_small], focused_app=None)[1], 1001)
        # Unset WINEPREFIX normalizes to <home>/.wine and does not match other prefixes
        default_pfx = live.normalized_wineprefix({}, "/home/deck")
        self.assertEqual(default_pfx, live.normalized_wineprefix({"WINEPREFIX": "/home/deck/.wine/"}, "/home/deck"))
        self.assertNotEqual(default_pfx, live.normalized_wineprefix({"WINEPREFIX": "/home/deck/Games/Other"}, "/home/deck"))

    def test_select_game_candidate_prefers_unattributed_flatpak_proton_over_tiny_native_helper(self) -> None:
        # Unknown 10 MB native sidecar inherits shortcut AppID while Flatpak strips it from Cyberpunk2077.exe
        tiny_sidecar = (2560, 69743, "native", {"SteamAppId": "4052902241"})
        flatpak_cp2077 = (1500000, 69945, "proton", {"WINEPREFIX": "/home/deck/Games/Heroic/Prefixes/default/Cyberpunk 2077/pfx"})
        self.assertEqual(
            live.select_game_candidate([tiny_sidecar, flatpak_cp2077], focused_app=4052902241)[1],
            69945,
        )
        # STEAM_COMPAT_APP_ID="0" also counts as unattributed
        flatpak_zero = (1500000, 69946, "proton", {"STEAM_COMPAT_APP_ID": "0"})
        self.assertEqual(
            live.select_game_candidate([tiny_sidecar, flatpak_zero], focused_app=4052902241)[1],
            69946,
        )
        # Focused small native Steam indie game still wins over a background Proton game
        # both with a different SteamAppId AND with no Steam IDs at all (Codex P2 regression)
        small_native_game = (12800, 5001, "native", {"SteamAppId": "999999"})
        bg_steam_proton = (1000000, 5002, "proton", {"SteamAppId": "1091500"})
        bg_unattributed_proton = (1000000, 5003, "proton", {"WINEPREFIX": "/home/deck/Games/Heroic/Prefixes/default/Bg/pfx"})
        self.assertEqual(
            live.select_game_candidate([small_native_game, bg_steam_proton], focused_app=999999)[1],
            5001,
        )
        self.assertEqual(
            live.select_game_candidate([small_native_game, bg_unattributed_proton], focused_app=999999)[1],
            5001,
        )
        # Focused substantial native non-Steam game (>= 64 MiB RSS) still wins over an unattributed Proton process
        big_native_game = (80000, 6001, "native", {"SteamAppId": "4052902241"})
        self.assertEqual(
            live.select_game_candidate([big_native_game, flatpak_cp2077], focused_app=4052902241)[1],
            6001,
        )


if __name__ == "__main__":
    unittest.main()
