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

        # Optimize, presets, --game filter & rollback
        o_def = cli.parse_args(["optimize", "deck@192.168.0.228"])
        self.assertEqual(o_def.command, "optimize")
        self.assertEqual(o_def.preset, "balanced")
        self.assertEqual(o_def.game_filter, [])

        for preset_name in ("performance", "balanced", "quality", "battery"):
            op = cli.parse_args(["optimize", "deck@192.168.0.228", "--preset", preset_name])
            self.assertEqual(op.preset, preset_name)

        og = cli.parse_args([
            "optimize",
            "deck@192.168.0.228",
            "--preset",
            "performance",
            "--game",
            "Cyberpunk",
            "--game",
            "rdr2,witcher3,gow,tsushima,oblivion,gtav,sekiro,cyberpunk",
        ])
        self.assertEqual(og.preset, "performance")
        self.assertEqual(
            og.game_filter,
            ["cyberpunk", "rdr2", "witcher3", "gow", "tsushima", "oblivion", "gtav", "sekiro"],
        )

        o1 = cli.parse_args(["optimize", "deck@192.168.0.228", "--rollback", "20261219_120000"])
        self.assertEqual(o1.command, "optimize")
        self.assertEqual(o1.rollback, "20261219_120000")

        # Update
        u1 = cli.parse_args(["update", "deck@192.168.0.228", "--dry-run", "--no-root"])
        self.assertEqual(u1.command, "update")
        self.assertTrue(u1.dry_run)
        self.assertTrue(u1.no_root)

        # Clean (dry-run by default!)
        c_def = cli.parse_args(["clean", "deck@192.168.0.228"])
        self.assertEqual(c_def.command, "clean")
        self.assertFalse(c_def.apply)
        self.assertIsNone(c_def.only)

        c_app = cli.parse_args(["clean", "deck@192.168.0.228", "--apply", "--only", "trash,protons,caches", "--json"])
        self.assertEqual(c_app.command, "clean")
        self.assertTrue(c_app.apply)
        self.assertEqual(c_app.only, "trash,protons,caches")
        self.assertTrue(c_app.as_json)

    def test_invalid_only_flag_fails_fast_with_system_exit(self) -> None:
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx1:
                cli.parse_args(["setup", "deck@host", "--only", "bogus"])
            self.assertEqual(ctx1.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx2:
                cli.parse_args(["optimize", "deck@host", "--only", "bogus"])
            self.assertEqual(ctx2.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx3:
                cli.parse_args(["optimize", "deck@host", "--preset", "ultra"])
            self.assertEqual(ctx3.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx4:
                cli.parse_args(["optimize", "deck@host", "--game", " , "])
            self.assertEqual(ctx4.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx5:
                cli.parse_args(["clean", "deck@host", "--only", "savegames"])
            self.assertEqual(ctx5.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx6:
                cli.parse_args(["clean", "deck@host", "--apply", "--dry-run"])
            self.assertEqual(ctx6.exception.code, 2)

    def test_main_clean_routes_directly_to_run_clean_with_dry_run_default(self) -> None:
        with (
            mock.patch.object(cli, "_collect_with_optional_upstream") as m_col,
            mock.patch.object(cli, "run_clean", return_value=0) as m_clean,
        ):
            rc = cli.main(["clean", "deck@192.168.0.228", "--only", "trash,orphans"])
        self.assertEqual(rc, 0)
        m_col.assert_not_called()
        m_clean.assert_called_once()
        self.assertIs(m_clean.call_args.kwargs["apply"], False)
        self.assertEqual(m_clean.call_args.kwargs["only"], "trash,orphans")

    def test_main_optimize_forwards_preset_and_game_filter(self) -> None:
        fake_data = _healthy_deck_data()
        with (
            mock.patch.object(cli, "_collect_with_optional_upstream", return_value=(fake_data, None)),
            mock.patch.object(cli, "run_optimize", return_value=0) as m_opt,
        ):
            rc = cli.main([
                "optimize",
                "deck@192.168.0.228",
                "--preset",
                "quality",
                "--game",
                "witcher3,gow",
                "--dry-run",
            ])
        self.assertEqual(rc, 0)
        m_opt.assert_called_once()
        kwargs = m_opt.call_args.kwargs
        self.assertEqual(kwargs["preset"], "quality")
        self.assertEqual(kwargs["game_filter"], ["witcher3", "gow"])
        self.assertTrue(kwargs["dry_run"])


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


class TestAuditIntelligencePR3(unittest.TestCase):
    def setUp(self) -> None:
        self.deck_data = _healthy_deck_data()
        self.deck_hw = resolve_hardware_profile(self.deck_data["system"])

    def test_kernel_fault_filter_excludes_cmdline_and_benign_mce_and_flags_faults(self) -> None:
        benign_dmesg = "\n".join([
            "Dec 19 10:00:01 steamdeck kernel: Command line: BOOT_IMAGE=/efi/steamos/vmlinuz amdgpu.lockup_timeout=5000,10000,10000,5000 amdgpu.gpu_recovery=1",
            "Dec 19 10:00:01 steamdeck kernel: Kernel command line: quiet splash amdgpu.hang=0 amdgpu.gpu_reset=1",
            "Dec 19 10:00:02 steamdeck kernel: MCE: In-kernel MCE decoding enabled.",
            "Dec 19 10:00:02 steamdeck kernel: mce: CPU0 supports 8 MCE banks",
        ])
        self.assertEqual(cli.filter_kernel_fault_lines(benign_dmesg), [])

        fault_dmesg = benign_dmesg + "\n" + "\n".join([
            "Dec 19 11:12:00 steamdeck kernel: amdgpu 0000:04:00.0: amdgpu: [gfxhub] page fault (src_id:0 ring:24 vmid:3)",
            "Dec 19 11:12:01 steamdeck kernel: amdgpu 0000:04:00.0: amdgpu: ring gfx_0.0.0 timeout, signaled seq=42, emitted seq=44",
            "Dec 19 11:12:02 steamdeck kernel: mce: [Hardware Error]: Machine check events logged",
        ])
        hits = cli.filter_kernel_fault_lines(fault_dmesg)
        self.assertEqual(len(hits), 3)

        # Current-boot GPU/MCE fault -> ACTION
        d_cur = copy.deepcopy(self.deck_data)
        d_cur["kernel_faults"] = {
            "current_boot_count": 1,
            "current_boot_samples": [hits[0]],
            "previous_boot_count": 0,
            "previous_boot_samples": [],
            "devcoredump_present": False,
        }
        d_cur["coredumps_7d"] = {"count": 2, "recent_exes": ["Cyberpunk2077.exe", "reaper"]}
        f_cur = cli.evaluate_findings(d_cur, self.deck_hw)
        self.assertTrue(any(f["area"] == "GPU/Kernel Stability" and f["severity"] == "ACTION" for f in f_cur))

        # Previous-boot fault -> WARN; user-space coredumps -> INFO
        d_prev = copy.deepcopy(self.deck_data)
        d_prev["kernel_faults"] = {
            "current_boot_count": 0,
            "current_boot_samples": [],
            "previous_boot_count": 1,
            "previous_boot_samples": [hits[1]],
            "devcoredump_present": False,
        }
        d_prev["coredumps_7d"] = cli.parse_coredumpctl_output(
            '[{"exe":"/usr/bin/reaper"},{"exe":"/home/deck/Games/CP2077/Cyberpunk2077.exe"}]'
        )
        self.assertEqual(d_prev["coredumps_7d"], {"count": 2, "recent_exes": ["reaper", "Cyberpunk2077.exe"]})
        f_prev = cli.evaluate_findings(d_prev, self.deck_hw)
        self.assertTrue(any(f["area"] == "GPU/Kernel Stability" and f["severity"] == "WARN" for f in f_prev))
        self.assertTrue(any(f["area"] == "Crash Dumps" and f["severity"] == "INFO" for f in f_prev))

        # Active DRM devcoredump with 0 current-boot journal faults -> clean phrasing (no "0 kernel AMDGPU/MCE fault(s)")
        d_devcd = copy.deepcopy(self.deck_data)
        d_devcd["kernel_faults"] = {
            "current_boot_count": 0,
            "current_boot_samples": [],
            "previous_boot_count": 0,
            "previous_boot_samples": [],
            "devcoredump_present": True,
        }
        f_devcd = cli.evaluate_findings(d_devcd, self.deck_hw)
        devcd_msgs = [f["message"] for f in f_devcd if f["area"] == "GPU/Kernel Stability" and f["severity"] == "ACTION"]
        self.assertEqual(len(devcd_msgs), 1)
        self.assertIn("Active DRM GPU crash dump", devcd_msgs[0])
        self.assertNotIn("0 kernel AMDGPU/MCE fault", devcd_msgs[0])

        # Clean kernel (both boots available) + 0 coredumps -> OK across current and previous boot
        d_ok = copy.deepcopy(self.deck_data)
        d_ok["kernel_faults"] = {
            "current_boot_available": True,
            "previous_boot_available": True,
            "current_boot_count": 0,
            "previous_boot_count": 0,
            "devcoredump_present": False,
        }
        d_ok["coredumps_7d"] = {"count": 0, "recent_exes": []}
        f_ok = cli.evaluate_findings(d_ok, self.deck_hw)
        self.assertTrue(
            any(
                f["area"] == "GPU/Kernel Stability"
                and f["severity"] == "OK"
                and "across current and previous boot" in f["message"]
                for f in f_ok
            )
        )

        # Only current boot journal available (e.g. volatile journal / first boot, no `-b -1`) -> OK noting previous unavailable
        d_cur_only = copy.deepcopy(self.deck_data)
        d_cur_only["kernel_faults"] = {
            "current_boot_available": True,
            "previous_boot_available": False,
            "previous_boot_error": "Specifying boot ID or boot offset has no effect, no persistent journal was found.",
            "current_boot_count": 0,
            "previous_boot_count": 0,
            "devcoredump_present": False,
        }
        f_cur_only = cli.evaluate_findings(d_cur_only, self.deck_hw)
        self.assertTrue(
            any(
                f["area"] == "GPU/Kernel Stability"
                and f["severity"] == "OK"
                and "current boot (previous boot journal unavailable)" in f["message"]
                for f in f_cur_only
            )
        )

        # Neither boot journal available (permissions / missing journal / timeout) -> INFO instead of unconditional OK
        self.assertEqual(
            cli.classify_kernel_journal_probe(0, benign_dmesg, ""),
            (True, None),
        )
        self.assertEqual(
            cli.classify_kernel_journal_probe(
                0,
                "-- No entries --",
                "Hint: You are currently not seeing messages from other users and the system.\nNo journal files were opened due to insufficient permissions.",
            ),
            (False, "No journal files were opened due to insufficient permissions."),
        )
        self.assertEqual(
            cli.classify_kernel_journal_probe(1, "", "No journal files were found."),
            (False, "No journal files were found."),
        )
        self.assertEqual(
            cli.classify_kernel_journal_probe(0, "-- Logs begin at Sat 2026-12-19 --\n-- No entries --", ""),
            (False, "-- No entries --"),
        )
        self.assertEqual(
            cli.classify_kernel_journal_probe(-1, "", "", present=False),
            (False, "journalctl not found"),
        )

        d_unavail = copy.deepcopy(self.deck_data)
        d_unavail["kernel_faults"] = {
            "current_boot_available": False,
            "current_boot_error": "No journal files were found.",
            "previous_boot_available": False,
            "previous_boot_error": "No journal files were found.",
            "current_boot_count": 0,
            "previous_boot_count": 0,
            "devcoredump_present": False,
        }
        f_unavail = cli.evaluate_findings(d_unavail, self.deck_hw)
        stab_unavail = [f for f in f_unavail if f["area"] == "GPU/Kernel Stability"]
        self.assertEqual(len(stab_unavail), 1)
        self.assertEqual(stab_unavail[0]["severity"], "INFO")
        self.assertIn("Kernel journal probe unavailable", stab_unavail[0]["message"])
        self.assertIn("No journal files were found.", stab_unavail[0]["message"])

    def test_battery_health_rendering_desktop_skip_and_degraded_warn(self) -> None:
        d_bat = copy.deepcopy(self.deck_data)
        d_bat["battery"] = {
            "present": True,
            "name": "BAT1",
            "status": "Not charging",
            "capacity_pct": 76,
            "health_pct": 98.1,
            "cycle_count": 42,
        }
        findings_ok = cli.evaluate_findings(d_bat, self.deck_hw)
        self.assertFalse(any(f["area"] == "Battery" for f in findings_ok))
        term = cli.render_terminal("deck@host", d_bat, self.deck_hw, findings_ok, no_color=True)
        md = cli.render_markdown("deck@host", d_bat, self.deck_hw, findings_ok)
        self.assertIn("Battery  : 76% (Not charging) | Health: 98.1% | Cycles: 42", term)
        self.assertIn("- **Battery:** `76% (Not charging)` | **Health:** `98.1%` | **Cycles:** `42`", md)
        self.assertNotIn("\\|", md)

        # Desktop with no battery omits Battery line completely
        d_nobat = copy.deepcopy(self.deck_data)
        d_nobat["battery"] = None
        term_nb = cli.render_terminal("pc@host", d_nobat, self.deck_hw, findings_ok, no_color=True)
        self.assertNotIn("Battery  :", term_nb)

        # Degraded battery (<80%) emits WARN
        d_deg = copy.deepcopy(d_bat)
        d_deg["battery"]["health_pct"] = 74.2
        f_deg = cli.evaluate_findings(d_deg, self.deck_hw)
        self.assertTrue(any(f["area"] == "Battery" and f["severity"] == "WARN" for f in f_deg))

    def test_gamescope_qam_caps_mangohud_fps_limit_and_mangoapp_cpu_traps(self) -> None:
        vdf_gs = (
            '"UserLocalConfigStore"\n{\n\t"Gamescope"\n\t{\n'
            '\t\t"AppTargetFrameRate"\n\t\t{\n\t\t\t"e3b0c44298fc1c14"\t\t"45"\n\t\t\t"disabledhash1234"\t\t"30"\n\t\t}\n'
            '\t\t"DisableFrameLimit"\n\t\t{\n\t\t\t"e3b0c44298fc1c14"\t\t"0"\n\t\t\t"disabledhash1234"\t\t"1"\n\t\t}\n'
            '\t\t"RefreshRate"\n\t\t{\n\t\t\t"e3b0c44298fc1c14"\t\t"90"\n\t\t}\n'
            "\t}\n}\n"
        )
        caps = cli.parse_gamescope_vdf_caps(vdf_gs)
        self.assertEqual(caps, [{"profile_id": "e3b0c44298fc1c14", "target_fps": 45, "refresh_hz": 90}])
        # MangoHud comma-separated toggle slots: ONLY the first slot of the effective (last) line is active at launch
        self.assertEqual(cli.parse_mangohud_fps_limits("# fps_limit=30\nfps_limit=45,0\n"), [45])
        self.assertEqual(cli.parse_mangohud_fps_limits("fps_limit=0,60,90\n"), [])
        self.assertEqual(cli.parse_mangohud_fps_limits("fps_limit=45\nfps_limit=0,60,90\n"), [])
        self.assertEqual(cli.parse_mangohud_fps_limits("fps_limit=0\nfps_limit=45,90\n"), [45])

        # Verify active vs unreferenced saved MangoHud config classification + findings severity
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmpdir:
            mh_dir = Path(tmpdir) / ".config" / "MangoHud"
            mh_dir.mkdir(parents=True)
            (mh_dir / "MangoHud.conf").write_text("fps_limit=45,0\n", encoding="utf-8")
            (mh_dir / "cp2077.conf").write_text("fps_limit=60\n", encoding="utf-8")
            (mh_dir / "old-game.conf").write_text("fps_limit=40\n", encoding="utf-8")
            (mh_dir / "uncapped.conf").write_text("fps_limit=0,60,90\n", encoding="utf-8")

            refs = [
                (p, "Cyberpunk 2077 (1091500)")
                for p in cli.extract_mangohud_configfiles_from_lo(
                    'MANGOHUD_CONFIGFILE="~/.config/MangoHud/cp2077.conf" %command%'
                )
            ]
            scanned = cli.scan_mangohud_configs(tmpdir, refs)
            by_path = {entry["path"]: entry for entry in scanned}
            self.assertEqual(set(by_path), {
                "~/.config/MangoHud/MangoHud.conf",
                "~/.config/MangoHud/cp2077.conf",
                "~/.config/MangoHud/old-game.conf",
            })
            self.assertEqual(by_path["~/.config/MangoHud/MangoHud.conf"]["scope"], "active")
            self.assertTrue(by_path["~/.config/MangoHud/MangoHud.conf"]["is_global"])
            self.assertEqual(by_path["~/.config/MangoHud/cp2077.conf"]["scope"], "active")
            self.assertFalse(by_path["~/.config/MangoHud/cp2077.conf"]["is_global"])
            self.assertEqual(by_path["~/.config/MangoHud/cp2077.conf"]["referenced_by"], ["Cyberpunk 2077 (1091500)"])
            self.assertEqual(by_path["~/.config/MangoHud/old-game.conf"]["scope"], "saved")
            self.assertEqual(by_path["~/.config/MangoHud/old-game.conf"]["referenced_by"], [])

        d_ov = copy.deepcopy(self.deck_data)
        d_ov["overlays"] = {
            "gamescope_caps": caps,
            "mangohud_fps_limits": scanned,
            "mangoapp_cpu_pct": 6.8,
        }
        f_ov = cli.evaluate_findings(d_ov, self.deck_hw)
        self.assertTrue(any(f["area"] == "Frame Pacing" and f["severity"] == "WARN" and "45fps" in f["message"] for f in f_ov))
        # Global MangoHud.conf -> WARN
        self.assertTrue(
            any(
                f["area"] == "Overlay"
                and f["severity"] == "WARN"
                and "Global MangoHud config `~/.config/MangoHud/MangoHud.conf`" in f["message"]
                and "fps_limit=45" in f["message"]
                for f in f_ov
            )
        )
        # Active MANGOHUD_CONFIGFILE= ref -> WARN naming referencing app
        self.assertTrue(
            any(
                f["area"] == "Overlay"
                and f["severity"] == "WARN"
                and "`~/.config/MangoHud/cp2077.conf`" in f["message"]
                and "Cyberpunk 2077 (1091500)" in f["message"]
                and "fps_limit=60" in f["message"]
                for f in f_ov
            )
        )
        # Unreferenced saved ~/.config/MangoHud/old-game.conf -> INFO (never WARN!)
        self.assertTrue(
            any(
                f["area"] == "Overlay"
                and f["severity"] == "INFO"
                and "Saved unreferenced MangoHud config `~/.config/MangoHud/old-game.conf`" in f["message"]
                and "fps_limit=40" in f["message"]
                for f in f_ov
            )
        )
        self.assertFalse(
            any(
                f["area"] == "Overlay"
                and f["severity"] == "WARN"
                and "old-game.conf" in f["message"]
                for f in f_ov
            )
        )
        self.assertTrue(any(f["area"] == "Overlay" and f["severity"] == "WARN" and "mangoapp" in f["message"] for f in f_ov))

    def test_binary_shortcuts_vdf_parser_and_env_after_wrapper_footgun(self) -> None:
        import struct

        appid = 0x9ABCDEF0
        expected_rungameid = ((appid & 0xFFFFFFFF) << 32) | 0x02000000
        payload = (
            b"\x00shortcuts\x00"
            b"\x000\x00"
            b"\x02appid\x00" + struct.pack("<I", appid)
            + b"\x01AppName\x00Cyberpunk 2077 (Heroic)\x00"
            + b"\x01Exe\x00\"/usr/bin/flatpak\"\x00"
            + b"\x01LaunchOptions\x00~/lsfg WINEDLLOVERRIDES=\"dxgi=n,b\" %command% -benchmark\x00"
            + b"\x00tags\x00\x010\x00favorite\x00\x08"
            + b"\x08\x08"
        )
        shortcuts = cli.parse_binary_shortcuts_vdf(payload)
        self.assertEqual(len(shortcuts), 1)
        self.assertEqual(shortcuts[0]["appid"], appid)
        self.assertEqual(shortcuts[0]["rungameid"], expected_rungameid)
        self.assertEqual(shortcuts[0]["name"], "Cyberpunk 2077 (Heroic)")

        # Valid env-before-wrapper and explicit `env` (including GNU `env` options with separate operands) must NOT false-positive
        self.assertIsNone(cli.detect_env_after_wrapper('WINEDLLOVERRIDES="dxgi=n,b" ~/.local/bin/mako-run %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('gamescope -W 1280 -H 800 -- env WINEDLLOVERRIDES="dxgi=n,b" %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('~/.local/bin/mako-run env -u LD_PRELOAD WINEDLLOVERRIDES="dxgi=n,b" %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('mako-run env -C /tmp -u FOO BAR=1 %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('mako-run env -iu LD_PRELOAD -uFOO --unset=BAR --chdir /tmp BAZ=1 %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('mako-run env -- FOO=1 %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('mako-run env --ignore-signal PIPE FOO=1 %command%'))
        self.assertIsNone(cli.detect_env_after_wrapper('mako-run env --ignore-signal FOO=1 %command%'))
        # Lowercase / mixed-case Linux gaming env vars (e.g. mesa_glthread=true, vblank_mode=0) + CLI `--opt=val` flags
        self.assertIsNone(
            cli.detect_env_after_wrapper('mako-run env mesa_glthread=true WINEDLLOVERRIDES="dxgi=n,b" %command%')
        )
        self.assertIsNone(cli.detect_env_after_wrapper("mesa_glthread=true vblank_mode=0 mako-run %command%"))
        self.assertIsNone(
            cli.detect_env_after_wrapper("mako-run flatpak run --env=FOO=1 com.heroicgameslauncher.hgl %command%")
        )
        self.assertIsNone(
            cli.detect_env_after_wrapper("flatpak run --env=FOO=1 com.heroicgameslauncher.hgl %command%")
        )
        self.assertIsNone(
            cli.detect_env_after_wrapper('mako-run bash -c \'FOO=bar exec "$@"\' -- %command%')
        )
        self.assertEqual(
            cli.detect_env_after_wrapper("mako-run mesa_glthread=true %command%"),
            ("mako-run", ["mesa_glthread=..."]),
        )
        self.assertIsNotNone(cli.detect_env_after_wrapper('~/lsfg WINEDLLOVERRIDES="dxgi=n,b" %command%'))
        self.assertEqual(
            cli.detect_env_after_wrapper('mako-run env -u LD_PRELOAD mywrapper BAR=1 %command%'),
            ("mako-run", ["BAR=..."]),
        )
        self.assertEqual(
            cli.detect_env_after_wrapper('mako-run env -- -subwrapper BAR=1 %command%'),
            ("mako-run", ["BAR=..."]),
        )

        d_sc = copy.deepcopy(self.deck_data)
        d_sc["games"]["shortcuts"] = shortcuts
        f_sc = cli.evaluate_findings(d_sc, self.deck_hw)
        lo_findings = [f for f in f_sc if f["area"] == "Launch Options"]
        self.assertTrue(any(f["severity"] == "ACTION" and "exit 127" in f["message"] for f in lo_findings))
        self.assertTrue(any(f["severity"] == "WARN" and "leftover benchmark" in f["message"] for f in lo_findings))

    def test_mako_run_freshness_drift_and_optiscaler_hygiene(self) -> None:
        d = copy.deepcopy(self.deck_data)
        d["mako"]["mako_run"] = {
            "present": True,
            "older_by_sec": 345600.0,  # 4 days older than configuration.py
            "wrapper_format": "v1",
            "expected_wrapper_format": "v2",
        }
        d["games"]["optiscaler_orphans"] = ["~/Games/Heroic/OptiScaler.ini", "~/Games/Heroic/dxgi.dll"]
        d["games"]["optiscaler"] = [
            # Backup path must be ignored completely (even with drifted dx12="dlss")
            {"path": "~/Games/CP2077/HelixSR-Scaler-backup/OptiScaler.ini", "dx12": "dlss", "dx11": "auto", "fsr_index": "2"},
            # Active game with verbose logging (LogLevel=2 Info; 0=Trace, 1=Debug, 2=Info) + watermark
            {
                "path": "~/Games/CP2077/bin/x64/OptiScaler.ini",
                "dx12": "ffx",
                "dx11": "auto",
                "fsr_index": "0",
                "log_to_file": "true",
                "log_level": "2",
                "watermark": "true",
            },
            # Quiet warning/error levels (LogLevel=3 Warning, LogLevel=4 Error) and LogToFile=false must NOT flag verbose logging
            {
                "path": "~/Games/RDR2/OptiScaler.ini",
                "dx12": "ffx",
                "dx11": "auto",
                "fsr_index": "0",
                "log_to_file": "true",
                "log_level": "3",
                "watermark": "false",
            },
            {
                "path": "~/Games/Witcher3/OptiScaler.ini",
                "dx12": "ffx",
                "dx11": "auto",
                "fsr_index": "0",
                "log_to_file": "true",
                "log_level": "4",
                "watermark": "false",
            },
            {
                "path": "~/Games/Sekiro/OptiScaler.ini",
                "dx12": "ffx",
                "dx11": "auto",
                "fsr_index": "0",
                "log_to_file": "false",
                "log_level": "0",
                "watermark": "false",
            },
        ]
        # Direct unit checks across OptiScaler LogLevel enum (0=Trace, 1=Debug, 2=Info, 3=Warning, 4=Error, auto)
        for lvl in ("0", "1", "2", "auto", ""):
            self.assertTrue(cli.is_optiscaler_verbose_logging("true", lvl), f"Expected verbose for LogLevel={lvl!r}")
            self.assertFalse(cli.is_optiscaler_verbose_logging("false", lvl), f"Expected quiet when LogToFile=false (lvl={lvl!r})")
        for quiet_lvl in ("3", "4"):
            self.assertFalse(cli.is_optiscaler_verbose_logging("true", quiet_lvl), f"Expected quiet for LogLevel={quiet_lvl!r}")

        findings = cli.evaluate_findings(d, self.deck_hw)
        # HelixSR must still report OK because the drifted entry was inside HelixSR-Scaler-backup!
        self.assertTrue(any(f["area"] == "HelixSR" and f["severity"] == "OK" for f in findings))
        # mako-run drift WARN (older timestamp)
        self.assertTrue(any(f["area"] == "MAKO" and f["severity"] == "WARN" and "newer by 4.0d" in f["message"] for f in findings))
        # mako-run format drift when mako-run is NEWER than configuration.py (negative older_by_sec) must NOT emit "-12s"
        d_newer = copy.deepcopy(self.deck_data)
        d_newer["mako"]["mako_run"] = {
            "present": True,
            "older_by_sec": -12.0,
            "wrapper_format": "v1",
            "expected_wrapper_format": "v2",
        }
        f_newer = cli.evaluate_findings(d_newer, self.deck_hw)
        mr_msgs = [f["message"] for f in f_newer if f["area"] == "MAKO" and f["severity"] == "WARN" and "mako-run" in f["message"]]
        self.assertEqual(len(mr_msgs), 1)
        self.assertIn("wrapper format drifted (`v1` vs expected `v2`)", mr_msgs[0])
        self.assertNotIn("-12s", mr_msgs[0])
        # Missing mako-run (`{"present": False}`) while MAKO is installed emits WARN
        d_missing_mr = copy.deepcopy(self.deck_data)
        d_missing_mr["mako"]["mako_run"] = {"present": False, "path": "~/.local/bin/mako-run"}
        f_missing_mr = cli.evaluate_findings(d_missing_mr, self.deck_hw)
        self.assertTrue(
            any(
                f["area"] == "MAKO" and f["severity"] == "WARN" and "launch wrapper is missing" in f["message"]
                for f in f_missing_mr
            )
        )
        # OptiScaler orphan WARN + single concise verbose/watermark WARN (only CP2077 flagged, NOT RDR2/Witcher3/Sekiro)
        opti_warns = [f for f in findings if f["area"] == "OptiScaler" and f["severity"] == "WARN"]
        self.assertEqual(len(opti_warns), 2)
        self.assertTrue(any("Orphaned OptiScaler" in f["message"] for f in opti_warns))
        dbg_warns = [f for f in opti_warns if "verbose disk logging" in f["message"]]
        self.assertEqual(len(dbg_warns), 1)
        self.assertIn("CP2077", dbg_warns[0]["message"])
        self.assertIn("debug watermark", dbg_warns[0]["message"])
        self.assertNotIn("RDR2", dbg_warns[0]["message"])
        self.assertNotIn("Witcher3", dbg_warns[0]["message"])
        self.assertNotIn("Sekiro", dbg_warns[0]["message"])
        self.assertIn("LogLevel=3", dbg_warns[0]["fix"])
        self.assertNotIn("LogLevel=0", dbg_warns[0]["fix"])

        # Also verify evaluate_findings flags LogLevel=0, 1, auto and stays quiet when only LogLevel=3/4 exist
        for verbose_lvl in ("0", "1", "auto"):
            d_v = copy.deepcopy(self.deck_data)
            d_v["games"]["optiscaler"] = [
                {"path": "~/Games/Test/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0", "log_to_file": "true", "log_level": verbose_lvl, "watermark": "false"}
            ]
            f_v = cli.evaluate_findings(d_v, self.deck_hw)
            self.assertTrue(any(f["area"] == "OptiScaler" and f["severity"] == "WARN" and "verbose disk logging" in f["message"] for f in f_v), verbose_lvl)

        d_q = copy.deepcopy(self.deck_data)
        d_q["games"]["optiscaler"] = [
            {"path": "~/Games/Quiet3/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0", "log_to_file": "true", "log_level": "3", "watermark": "false"},
            {"path": "~/Games/Quiet4/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0", "log_to_file": "true", "log_level": "4", "watermark": "false"},
            {"path": "~/Games/Off/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0", "log_to_file": "false", "log_level": "0", "watermark": "false"},
        ]
        f_q = cli.evaluate_findings(d_q, self.deck_hw)
        self.assertFalse(any(f["area"] == "OptiScaler" and f["severity"] == "WARN" for f in f_q))


if __name__ == "__main__":
    unittest.main()
