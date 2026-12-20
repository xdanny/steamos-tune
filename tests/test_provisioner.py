from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import unittest
from unittest import mock

from steamos_tune.hardware import resolve_hardware_profile
from steamos_tune import provisioner


def _find_bash_runner() -> list[str] | None:
    if os.name != "nt":
        bash = shutil.which("bash")
        return [bash] if bash else None
    wsl = shutil.which("wsl")
    if wsl:
        try:
            p = subprocess.run([wsl, "-e", "bash", "-c", "echo ok"], capture_output=True, timeout=5)
            if p.returncode == 0 and b"ok" in p.stdout:
                return [wsl, "-e", "bash"]
        except Exception:
            pass
    return None


def _upstream_fixture() -> dict:
    return {
        "decky": {"version": "3.2.0", "tag": "v3.2.0"},
        "mako": {"version": "5.8.0", "tag": "plugin-v5.8.0"},
        "helixsr_manager": {"version": "1.4.0", "tag": "v1.4.0"},
        "ge_proton": {"version": "GE-Proton11-19", "tag": "GE-Proton11-19"},
    }


class TestProvisionerSetup(unittest.TestCase):
    def test_parse_setup_only_validation(self) -> None:
        self.assertEqual(provisioner.parse_setup_only(None), set(provisioner.VALID_SETUP_COMPONENTS))
        self.assertEqual(provisioner.parse_setup_only("mako, proton "), {"mako", "proton"})
        with self.assertRaises(ValueError):
            provisioner.parse_setup_only("mako,unknown")

    def test_fresh_factory_steam_deck_bootstraps_full_stack(self) -> None:
        fresh_deck = {
            "system": {"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002", "gpu_pci_device": "0x1435"},
            "tuning": {
                "sched_ext_state": "disabled",
                "sched_ext_ops": "",
                "sysctl": {"vm.swappiness": "60", "vm.compaction_proactiveness": "20", "vm.page_lock_unfairness": "5"},
            },
            "decky": {"service_active": False, "binary_present": False, "version": None, "plugins": []},
            "mako": {"installed": False},
            "proton": {"steam_global_compat": None, "steam_custom_tools": [], "heroic_protons": []},
            "flatpak": {"heroic_version": "2.20.1", "heroic_runtime_branch": "25.08", "mesa_gl_versions": ["25.08:26.0.3"]},
            "games": {"optiscaler": [], "helixsr_manager_version": None},
        }
        hw = resolve_hardware_profile(fresh_deck["system"])
        plan = provisioner.build_setup_plan(
            fresh_deck, hw, _upstream_fixture(), set_default_proton=True
        )
        self.assertEqual(plan["install_decky_version"], "3.2.0")
        self.assertEqual(plan["install_mako_version"], "5.8.0")
        self.assertEqual(plan["install_helix_mgr_version"], "1.4.0")
        self.assertEqual(plan["ge_proton_target"], "GE-Proton11-19")
        self.assertEqual(plan["set_default_proton_tool"], "__INSTALLED_GE_DIR__")
        self.assertTrue(plan["configure_sysctl"])
        self.assertTrue(plan["enable_lavd"])
        self.assertTrue(plan["restart_decky"])
        self.assertGreaterEqual(len(plan["user_steps"]), 4)
        self.assertGreaterEqual(len(plan["root_steps"]), 5)

    def test_already_configured_deck_is_idempotent_with_zero_root_steps(self) -> None:
        tuned = {
            "system": {"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002", "gpu_pci_device": "0x1435"},
            "tuning": {
                "sched_ext_state": "enabled",
                "sched_ext_ops": "lavd_1.1.3",
                "sysctl": {"vm.swappiness": "10", "vm.compaction_proactiveness": "0", "vm.page_lock_unfairness": "1"},
            },
            "decky": {
                "service_active": True,
                "binary_present": True,
                "version": "v4.0.0",
                "plugins": [
                    {"dir": "Mako", "version": "5.8.0"},
                    {"dir": "HelixSR-Manager", "version": "1.4.0"},
                ],
            },
            "mako": {
                "installed": True,
                "plugin_version": "5.8.0",
                "renderer_version": "5.8.0",
                "shaders_state": "ready",
                "flatpak_branches": ["25.08"],
                "mako_run": {
                    "present": True,
                    "path": "~/.local/bin/mako-run",
                    "older_by_sec": 0.0,
                    "wrapper_format": "89",
                    "expected_wrapper_format": "89",
                },
            },
            "proton": {
                "steam_global_compat": "GE-Proton11-19-x86_64",
                "steam_custom_tools": [{"dir": "GE-Proton11-19-x86_64", "version": "1776000000 GE-Proton11-19"}],
                "heroic_protons": [{"dir": "GE-Proton-latest", "version": "1776000000 GE-Proton11-19"}],
            },
            "flatpak": {"heroic_version": "2.22.4", "heroic_runtime_branch": "25.08"},
            "games": {
                "optiscaler": [{"path": "~/Games/CP2077/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0"}],
                "helixsr_manager_version": "1.4.0",
            },
        }
        hw = resolve_hardware_profile(tuned["system"])
        plan = provisioner.build_setup_plan(tuned, hw, _upstream_fixture())
        self.assertEqual(plan["user_steps"], [])
        self.assertEqual(plan["root_steps"], [])
        self.assertGreaterEqual(len(plan["already_configured"]), 5)

        with mock.patch("subprocess.run") as m_run:
            with mock.patch("sys.stdout", io.StringIO()):
                rc = provisioner.run_setup(
                    "deck@host", None, None, None, 10, tuned, hw, _upstream_fixture(), dry_run=False
                )
        self.assertEqual(rc, 0)
        m_run.assert_not_called()

    def test_selective_only_and_remove_conflicts_and_heroic_proton_sync(self) -> None:
        partial = {
            "system": {"product": "83E1", "os_id": "bazzite", "gpu_pci_vendor": "0x1002", "has_battery": True},
            "tuning": {"sysctl": {"vm.swappiness": "60", "vm.compaction_proactiveness": "20"}},
            "decky": {
                "service_active": True,
                "version": "v3.2.0",
                "plugins": [
                    {"dir": "decky-lsfg-vk", "version": "1.0.0"},
                    {"dir": "Decky-OptiScaler", "version": "0.9.0"},
                ],
            },
            "mako": {"installed": False},
            "proton": {
                "steam_global_compat": "proton_experimental",
                "steam_custom_tools": [{"dir": "GE-Proton11-19-x86_64", "version": "1776000000 GE-Proton11-19"}],
                "heroic_protons": [],
            },
            "flatpak": {"heroic_version": "2.20.1", "heroic_runtime_branch": "25.08"},
            "games": {"optiscaler": [], "helixsr_manager_version": None},
        }
        hw = resolve_hardware_profile(partial["system"])
        plan = provisioner.build_setup_plan(
            partial,
            hw,
            _upstream_fixture(),
            only="mako,helixsr,proton,sysctl",
            remove_conflicts=True,
            set_default_proton=True,
        )
        self.assertEqual(plan["remove_conflict_plugins"], ["decky-lsfg-vk", "Decky-OptiScaler"])
        self.assertIsNone(plan["ge_proton_target"])
        self.assertEqual(plan["sync_heroic_proton_from"], "GE-Proton11-19-x86_64")
        self.assertEqual(plan["set_default_proton_tool"], "GE-Proton11-19-x86_64")
        # Non-SteamOS (Bazzite) should configure VM sysctl without calling steamosctl
        self.assertTrue(plan["configure_sysctl"])
        self.assertFalse(plan["enable_lavd"])

    def test_decky_upgrade_on_active_service_sets_restart_decky(self) -> None:
        older_active_decky = {
            "system": {"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002", "gpu_pci_device": "0x1435"},
            "tuning": {},
            "decky": {
                "service_active": True,
                "binary_present": True,
                "version": "v3.1.0",
                "plugins": [],
            },
            "mako": {"installed": False},
            "proton": {},
            "flatpak": {},
            "games": {},
        }
        hw = resolve_hardware_profile(older_active_decky["system"])
        plan = provisioner.build_setup_plan(
            older_active_decky, hw, _upstream_fixture(), only="decky"
        )
        self.assertEqual(plan["install_decky_version"], "3.2.0")
        self.assertTrue(plan["restart_decky"])
        script = provisioner._build_setup_user_script(plan)
        self.assertIn("sudo systemctl restart plugin_loader.service", script)

        bash_cmd = _find_bash_runner()
        if bash_cmd:
            p_chk = subprocess.run([*bash_cmd, "-n"], input=script.encode("utf-8"), capture_output=True)
            self.assertEqual(p_chk.returncode, 0, p_chk.stderr.decode("utf-8", errors="replace"))

    def test_generated_setup_user_and_root_scripts_pass_bash_n(self) -> None:
        bash_cmd = _find_bash_runner()
        if not bash_cmd:
            self.skipTest("No POSIX bash / WSL bash available")

        full_plan = {
            "install_decky_version": "3.2.0",
            "ensure_decky_service": False,
            "install_mako_version": "5.8.0",
            "prepare_mako_shaders": False,
            "refresh_mako_flatpak": False,
            "install_helix_mgr_version": "1.4.0",
            "remove_conflict_plugins": ["decky-lsfg-vk", "Decky-OptiScaler"],
            "ge_proton_target": "GE-Proton11-19",
            "sync_heroic_proton_from": None,
            "set_default_proton_tool": "__INSTALLED_GE_DIR__",
            "optiscaler_fix_paths": [
                "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini",
                "~/Games/Baldur's Gate 3/OptiScaler.ini",
            ],
            "configure_sysctl": True,
            "enable_lavd": True,
            "restart_decky": True,
            "root_steps": ["Install Decky", "Install MAKO", "Configure sysctl"],
        }
        user_script = provisioner._build_setup_user_script(full_plan)
        p_user = subprocess.run([*bash_cmd, "-n"], input=user_script.encode("utf-8"), capture_output=True)
        self.assertEqual(p_user.returncode, 0, p_user.stderr.decode("utf-8", errors="replace"))

        m_root = re.search(r"cat > \"\$WORK/setup_root\.sh\" <<'ROOTEOF'\n(.*?)\nROOTEOF", user_script, re.S)
        self.assertIsNotNone(m_root)
        p_root = subprocess.run([*bash_cmd, "-n"], input=m_root.group(1).encode("utf-8"), capture_output=True)
        self.assertEqual(p_root.returncode, 0, p_root.stderr.decode("utf-8", errors="replace"))

    def test_setup_regenerates_drifted_mako_run_and_prints_live_verify_reminder(self) -> None:
        drifted = {
            "system": {"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002", "gpu_pci_device": "0x1435"},
            "tuning": {
                "sched_ext_state": "enabled",
                "sched_ext_ops": "lavd_1.1.3",
                "sysctl": {"vm.swappiness": "10", "vm.compaction_proactiveness": "0", "vm.page_lock_unfairness": "1"},
            },
            "decky": {"service_active": True, "binary_present": True, "version": "v4.0.0", "plugins": [{"dir": "Mako", "version": "5.8.0"}]},
            "mako": {
                "installed": True,
                "plugin_version": "5.8.0",
                "renderer_version": "5.8.0",
                "shaders_state": "ready",
                "flatpak_branches": ["25.08"],
                "mako_run": {"present": True, "older_by_sec": 99999.0, "wrapper_format": "88", "expected_wrapper_format": "89"},
            },
            "proton": {},
            "flatpak": {},
            "games": {},
        }
        hw = resolve_hardware_profile(drifted["system"])
        plan = provisioner.build_setup_plan(drifted, hw, _upstream_fixture(), only="mako")
        self.assertTrue(plan["regenerate_mako_run"])
        self.assertEqual(plan["root_steps"], [])

        # Missing `mako-run` (`None` or `{"present": False}`) on an otherwise up-to-date MAKO install also regenerates
        for missing_mr in (None, {"present": False, "path": "~/.local/bin/mako-run"}):
            d_miss = dict(drifted)
            d_miss["mako"] = {**drifted["mako"], "mako_run": missing_mr}
            p_miss = provisioner.build_setup_plan(d_miss, hw, _upstream_fixture(), only="mako")
            self.assertTrue(p_miss["regenerate_mako_run"], missing_mr)
            self.assertEqual(p_miss["root_steps"], [])
            self.assertTrue(any("mako-run" in s for s in p_miss["user_steps"]), missing_mr)

        buf = io.StringIO()
        fake_proc = mock.MagicMock(returncode=0)
        with mock.patch("shutil.which", return_value="/usr/bin/ssh"):
            with mock.patch("subprocess.run", return_value=fake_proc):
                with mock.patch("sys.stdout", buf):
                    rc = provisioner.run_setup(
                        "deck@host", "/tmp/k", None, None, 10, drifted, hw, _upstream_fixture(), only="mako", dry_run=False
                    )
        self.assertEqual(rc, 0)
        self.assertIn("Next step (verify live in-game):", buf.getvalue())
        self.assertIn("steamos-tune live deck@host", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
