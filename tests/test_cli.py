from __future__ import annotations

import copy
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from steamos_tune import cli
from steamos_tune.hardware import resolve_hardware_profile


def _healthy_deck_data() -> dict:
    return {
        "system": {
            "hostname": "steamdeck",
            "user": "deck",
            "product": "Galileo",
            "sys_vendor": "Valve",
            "bios": "F7G0112",
            "os_id": "steamos",
            "os_name": "SteamOS",
            "steamos_version": "3.9",
            "steamos_build": "20261110.100",
            "steamos_branch": "main",
            "kernel": "6.14.0-valve1-1-neptune",
            "session_mode": "game_mode",
            "drm_card": "card0",
            "gpu_pci_vendor": "0x1002",
            "gpu_pci_device": "0x1435",
            "panel_width": 800,
            "panel_height": 1280,
            "panel_refresh_hz": 90,
            "has_battery": True,
        },
        "storage_memory": {
            "disks": [
                {"mount": "/", "total_gb": 5.0, "avail_gb": 1.8, "used_pct": 64.0},
                {"mount": "/home", "total_gb": 930.0, "avail_gb": 310.5, "used_pct": 66.6},
            ],
            "ram_total_gb": 14.5,
            "ram_avail_gb": 11.2,
            "zram_gb": 8.0,
        },
        "tuning": {
            "sched_ext_state": "enabled",
            "sched_ext_ops": "lavd",
            "steamos_scheduler": "lavd",
            "steamos_cpu_boost": "enabled",
            "ntsync_present": True,
            "ntsync_accessible": True,
            "sysctl": {
                "vm.swappiness": "10",
                "vm.compaction_proactiveness": "0",
                "vm.page_lock_unfairness": "1",
            },
        },
        "decky": {
            "service_active": True,
            "binary_present": True,
            "version": "v3.2.0",
            "plugins": [
                {"dir": "Mako", "name": "MAKO", "version": "5.8.0"},
                {"dir": "HelixSR-Manager", "name": "HelixSR Manager", "version": "1.4.0"},
            ],
        },
        "mako": {
            "installed": True,
            "plugin_version": "5.8.0",
            "renderer_version": "5.8.0",
            "flatpak_branches": ["25.08"],
            "shaders_state": "ready",
            "vrr_lease_running": True,
            "validate": {"ok": True, "output": "OK"},
            "profiles": [
                {
                    "name": "Cyberpunk 2077",
                    "mode": "balanced",
                    "flow_scale": 0.8,
                    "adaptive": True,
                    "target_fps": 90,
                    "anti_lag": True,
                    "motion_boost": "medium",
                }
            ],
        },
        "proton": {
            "steam_global_compat": "GE-Proton11-19",
            "steam_custom_tools": [{"dir": "GE-Proton11-19", "version": "1776000000 GE-Proton11-19"}],
            "heroic_protons": [{"dir": "GE-Proton-latest", "version": "1776000000 GE-Proton11-19"}],
        },
        "flatpak": {
            "heroic_version": "2.20.1",
            "heroic_runtime_branch": "25.08",
            "mesa_gl_versions": ["25.08:26.0.3"],
        },
        "games": {
            "steam": [
                {"appid": "1174180", "name": "Red Dead Redemption 2", "launch_options": "~/.local/bin/mako-run %command%"}
            ],
            "heroic": [
                {
                    "id": "Cyberpunk2077",
                    "exe": "Cyberpunk2077.exe",
                    "proton": "Proton - GE-Proton-latest",
                    "verbose_logs": False,
                    "launcher_args": "",
                }
            ],
            "optiscaler": [
                {
                    "path": "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini",
                    "dx12": "ffx",
                    "dx11": "auto",
                    "fsr_index": "0",
                }
            ],
            "helixsr_manager_version": "1.4.0",
        },
        "game_checks": [
            {"game": "Red Dead Redemption 2", "async_compute": "true"},
            {"game": "Cyberpunk 2077", "FrameGeneration": "Off"},
        ],
    }


class TestSubcommandRouting(unittest.TestCase):
    def test_shorthand_and_explicit_subcommands_parse_cleanly(self) -> None:
        # Shorthand without subcommand -> audit
        a1 = cli.parse_args(["deck@192.168.0.228", "--check-updates", "--no-color"])
        self.assertEqual(a1.command, "audit")
        self.assertEqual(a1.host, "deck@192.168.0.228")
        self.assertTrue(a1.check_updates)

        # Explicit audit
        a2 = cli.parse_args(["audit", "deck@192.168.0.228", "--json"])
        self.assertEqual(a2.command, "audit")
        self.assertTrue(a2.as_json)

        # Turnkey setup
        s1 = cli.parse_args(["setup", "deck@192.168.0.228", "--dry-run", "--only", "mako,proton", "--remove-conflicts", "--set-default-proton"])
        self.assertEqual(s1.command, "setup")
        self.assertTrue(s1.dry_run)
        self.assertEqual(s1.only, "mako,proton")
        self.assertTrue(s1.remove_conflicts)
        self.assertTrue(s1.set_default_proton)

        # Optimize & rollback
        o1 = cli.parse_args(["optimize", "deck@192.168.0.228", "--rollback", "20261219_120000"])
        self.assertEqual(o1.command, "optimize")
        self.assertEqual(o1.rollback, "20261219_120000")

        # Update
        u1 = cli.parse_args(["update", "deck@192.168.0.228", "--dry-run", "--no-root"])
        self.assertEqual(u1.command, "update")
        self.assertTrue(u1.dry_run)
        self.assertTrue(u1.no_root)

    def test_invalid_only_flag_fails_fast_with_system_exit(self) -> None:
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx1:
                cli.parse_args(["setup", "deck@host", "--only", "bogus"])
            self.assertEqual(ctx1.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx2:
                cli.parse_args(["optimize", "deck@host", "--only", "bogus"])
            self.assertEqual(ctx2.exception.code, 2)


class TestEvaluateFindings(unittest.TestCase):
    def setUp(self) -> None:
        self.deck_data = _healthy_deck_data()
        self.deck_hw = resolve_hardware_profile(self.deck_data["system"])

    def test_healthy_deck_has_zero_warn_and_zero_action(self) -> None:
        upstream = {
            "mako": {"label": "MAKO", "repo": "eugeniosegala/MAKO", "version": "5.8.0", "published": "2026-11-01"},
            "decky": {"label": "Decky Loader", "repo": "SteamDeckHomebrew/decky-loader", "version": "3.2.0", "published": "2026-10-15"},
            "helixsr_manager": {"label": "HelixSR Manager", "repo": "PeroTuncay/DeckyHelixSRManager", "version": "1.4.0", "published": "2026-10-20"},
            "heroic": {"label": "Heroic", "repo": "Heroic-Games-Launcher/HeroicGamesLauncher", "version": "2.20.1", "published": "2026-10-10"},
            "ge_proton": {"label": "GE-Proton", "repo": "GloriousEggroll/proton-ge-custom", "version": "GE-Proton11-19", "published": "2026-11-12"},
        }
        findings = cli.evaluate_findings(self.deck_data, self.deck_hw, upstream=upstream)
        severities = [f["severity"] for f in findings]
        self.assertNotIn("WARN", severities)
        self.assertNotIn("ACTION", severities)
        self.assertGreaterEqual(severities.count("OK"), 5)

    def test_vanilla_deck_without_decky_mako_heroic(self) -> None:
        vanilla = {
            "system": {"product": "Jupiter", "os_id": "steamos"},
            "storage_memory": {"disks": [{"mount": "/home", "total_gb": 256.0, "avail_gb": 180.0, "used_pct": 30.0}]},
            "tuning": {"sched_ext_state": "enabled", "sched_ext_ops": "lavd", "ntsync_present": False, "ntsync_accessible": False, "sysctl": {"vm.swappiness": "10"}},
            "decky": {"service_active": False, "version": None, "plugins": []},
            "mako": {"installed": False},
            "proton": {"steam_global_compat": None, "steam_custom_tools": [], "heroic_protons": []},
            "flatpak": {"heroic_version": None, "heroic_runtime_branch": None, "mesa_gl_versions": []},
            "games": {"steam": [], "heroic": [], "optiscaler": [], "helixsr_manager_version": None},
            "game_checks": [],
        }
        hw = resolve_hardware_profile(vanilla["system"])
        findings = cli.evaluate_findings(vanilla, hw)
        areas = {f["area"] for f in findings}
        self.assertNotIn("Decky", areas)
        self.assertNotIn("MAKO", areas)
        self.assertNotIn("Heroic", areas)
        self.assertNotIn("HelixSR", areas)
        self.assertFalse(any(f["severity"] == "ACTION" for f in findings))

    def test_drifted_optiscaler_dx12_dx11_and_fsr_index(self) -> None:
        data = copy.deepcopy(self.deck_data)
        data["games"]["optiscaler"] = [
            {"path": "~/Games/CP2077/OptiScaler.ini", "dx12": "dlss", "dx11": "auto", "fsr_index": "1"},
            {"path": "~/Games/GodOfWar/OptiScaler.ini", "dx12": "ffx", "dx11": "fsr22", "fsr_index": "0"},
        ]
        findings = cli.evaluate_findings(data, self.deck_hw)
        helix_warns = [f["message"] for f in findings if f["area"] == "HelixSR" and f["severity"] == "WARN"]
        self.assertEqual(len(helix_warns), 3)
        self.assertTrue(any("Dx12Upscaler" in m for m in helix_warns))
        self.assertTrue(any("Dx11Upscaler" in m for m in helix_warns))
        self.assertTrue(any("UpscalerIndex" in m for m in helix_warns))

    def test_mako_missing_renderer_mismatch_and_heavy_profile(self) -> None:
        data = copy.deepcopy(self.deck_data)
        data["mako"]["renderer_version"] = None
        data["mako"]["shaders_state"] = "missing"
        data["mako"]["profiles"] = [{"name": "Heavy", "mode": "quality", "flow_scale": "1.0", "anti_lag": False}]
        findings = cli.evaluate_findings(data, self.deck_hw)
        mako_acts = [f for f in findings if f["area"] == "MAKO" and f["severity"] == "ACTION"]
        mako_warns = [f for f in findings if f["area"] == "MAKO" and f["severity"] == "WARN"]
        self.assertTrue(any("native MAKO Renderer is missing" in f["message"] for f in mako_acts))
        self.assertTrue(any("shaders state" in f["message"] for f in mako_warns))
        self.assertTrue(any("quality @ 1.0" in f["message"] for f in mako_warns))

        desktop_hw = resolve_hardware_profile({"product": "Desktop", "chassis_type": "3", "has_battery": False, "gpu_pci_vendor": "0x10de"})
        desktop_findings = cli.evaluate_findings(data, desktop_hw)
        self.assertFalse(any("quality @ 1.0" in f["message"] for f in desktop_findings))

    def test_dead_decky_service_and_conflicting_plugins(self) -> None:
        data = copy.deepcopy(self.deck_data)
        data["decky"]["service_active"] = False
        data["decky"]["plugins"].append({"dir": "decky-lsfg-vk", "name": "LSFG-VK", "version": "1.0.0"})
        findings = cli.evaluate_findings(data, self.deck_hw)
        decky_acts = [f["message"] for f in findings if f["area"] == "Decky" and f["severity"] == "ACTION"]
        self.assertTrue(any("plugin_loader.service" in m for m in decky_acts))
        self.assertTrue(any("LSFG-VK" in m for m in decky_acts))

    def test_heroic_checks_with_and_without_ntsync_and_leftover_benchmark_flags(self) -> None:
        data = copy.deepcopy(self.deck_data)
        data["games"]["heroic"] = [
            {
                "id": "CP2077",
                "exe": "Cyberpunk2077.exe",
                "proton": "Proton - GE-Proton10-26",
                "verbose_logs": True,
                "launcher_args": "-benchmark --launcher-skip",
            }
        ]
        data["games"]["steam"] = [
            {
                "appid": "292030",
                "name": "The Witcher 3",
                "launch_options": "~/lsfg ~/.local/bin/mako-run %command% -benchmark",
            }
        ]
        with_ntsync = cli.evaluate_findings(data, self.deck_hw)
        heroic_msgs = [(f["severity"], f["message"]) for f in with_ntsync if f["area"] == "Heroic"]
        self.assertTrue(any(sev == "INFO" and "GE-Proton11+" in msg for sev, msg in heroic_msgs))
        self.assertTrue(any(sev == "WARN" and "Verbose logging" in msg for sev, msg in heroic_msgs))
        self.assertTrue(any(sev == "WARN" and "benchmark flags" in msg for sev, msg in heroic_msgs))

        data["tuning"]["ntsync_present"] = False
        data["tuning"]["ntsync_accessible"] = False
        without_ntsync = cli.evaluate_findings(data, self.deck_hw)
        heroic_no_nt = [(f["severity"], f["message"]) for f in without_ntsync if f["area"] == "Heroic"]
        self.assertFalse(any("GE-Proton11+" in msg for _, msg in heroic_no_nt))
        self.assertTrue(any(sev == "WARN" and "Verbose logging" in msg for sev, msg in heroic_no_nt))
        self.assertTrue(any(sev == "WARN" and "benchmark flags" in msg for sev, msg in heroic_no_nt))

    def test_numeric_ge_proton_and_semver_prerelease_sorting(self) -> None:
        self.assertGreater(cli._norm_ver("GE-Proton10-26"), cli._norm_ver("GE-Proton10-9"))
        self.assertGreater(cli._norm_ver("GE-Proton11-2"), cli._norm_ver("GE-Proton9-27"))
        self.assertGreater(cli._norm_ver("3.1.2"), cli._norm_ver("3.1.2-pre2"))
        self.assertGreater(cli._norm_ver("3.1.2-pre2"), cli._norm_ver("3.1.2-pre1"))
        self.assertEqual(cli._norm_ver("5.8"), cli._norm_ver("5.8.0"))


class TestRenderersAndCli(unittest.TestCase):
    def test_render_terminal_and_markdown_have_zero_none_and_zero_empty_backticks(self) -> None:
        for sample in ({}, _healthy_deck_data()):
            data = copy.deepcopy(sample)
            if data:
                data["mako_benchmark"] = [{"width": 1280, "height": 800, "mode": "balanced", "flow_scale": 0.8, "avg_gpu_ms": 2.84}]
                data["mako"]["profiles"].append({"name": "Pipe|Back`tick", "mode": None, "flow_scale": None})
            hw = resolve_hardware_profile(data.get("system", {}))
            findings = cli.evaluate_findings(data, hw)

            term = cli.render_terminal("deck@192.168.0.228", data, hw, findings, no_color=True)
            md = cli.render_markdown("deck@192.168.0.228", data, hw, findings)

            self.assertNotIn("None", term)
            self.assertNotIn("None", md)
            self.assertNotIn("``", md)
            self.assertNotIn("\x1b[", term)
            self.assertIn("steamos-tune", term)
            self.assertIn("Summary:", term)
            self.assertIn("## System Overview", md)

    def test_ansi_color_stripping_and_main_exit_codes_and_out_file(self) -> None:
        data = _healthy_deck_data()
        action_data = copy.deepcopy(data)
        action_data["decky"]["service_active"] = False

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "report.txt"
            fake_tty = mock.MagicMock(wraps=io.StringIO())
            fake_tty.isatty.return_value = True

            with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
                os.environ.pop("NO_COLOR", None)
                with mock.patch("steamos_tune.cli.run_remote_collector", return_value=data):
                    with mock.patch("sys.stdout", fake_tty):
                        rc_ok = cli.main(["deck@192.168.0.228", "-o", str(out_file)])

            self.assertEqual(rc_ok, 0)
            saved = out_file.read_text(encoding="utf-8")
            self.assertNotIn("\x1b[", saved)
            self.assertIn("Summary:", saved)
            self.assertNotIn("None", saved)

            with mock.patch("steamos_tune.cli.run_remote_collector", return_value=action_data):
                with mock.patch("sys.stdout", io.StringIO()):
                    rc_act = cli.main(["audit", "deck@192.168.0.228", "--json"])
            self.assertEqual(rc_act, 1)

            with mock.patch("steamos_tune.cli.run_remote_collector", side_effect=RuntimeError("SSH timeout")):
                with mock.patch("sys.stderr", io.StringIO()):
                    rc_err = cli.main(["deck@192.168.0.228"])
            self.assertEqual(rc_err, 2)

    def test_remote_collector_py_compiles_cleanly(self) -> None:
        code = compile(cli.REMOTE_COLLECTOR_PY, "<REMOTE_COLLECTOR_PY>", "exec")
        self.assertIsNotNone(code)

    def test_ssh_dash_o_option_muscle_memory_guard_fails_fast(self) -> None:
        for bad_opt, expected_hint in (
            ("UserKnownHostsFile=/tmp/kh", "--known-hosts"),
            ("IdentityFile=/tmp/id_ed25519", "-i"),
            ("Port=2222", "-p"),
            ("StrictHostKeyChecking=no", "OpenSSH"),
        ):
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                with self.assertRaises(SystemExit) as ctx:
                    cli.parse_args(["-o", bad_opt, "deck@192.168.0.228"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn(expected_hint, err_buf.getvalue())

        # Valid output file paths must still parse cleanly
        ok_args = cli.parse_args(["-o", "audit-report.md", "--markdown", "deck@192.168.0.228"])
        self.assertEqual(ok_args.out, "audit-report.md")

    def test_bench_mako_two_decimal_formatting(self) -> None:
        data = _healthy_deck_data()
        data["mako_benchmark"] = [
            {"width": 1280, "height": 800, "mode": "quality", "flow_scale": 1.0, "avg_gpu_ms": 4.08},
            {"width": 1280, "height": 800, "mode": "balanced", "flow_scale": 0.8, "avg_gpu_ms": 2.8},
            {"width": 1280, "height": 800, "mode": "balanced", "flow_scale": 0.7, "avg_gpu_ms": 2.37},
        ]
        hw = resolve_hardware_profile(data["system"])
        findings = cli.evaluate_findings(data, hw)

        term = cli.render_terminal("deck@192.168.0.228", data, hw, findings, no_color=True)
        md = cli.render_markdown("deck@192.168.0.228", data, hw, findings)

        self.assertIn("2.80 ms/frame", term)
        self.assertNotIn("2.8 ms/frame", term)
        self.assertIn("**2.80 ms**", md)
        self.assertNotIn("**2.8 ms**", md)


if __name__ == "__main__":
    unittest.main()
