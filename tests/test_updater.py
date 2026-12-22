from __future__ import annotations

import copy
import io
import os
import re
import shutil
import subprocess
import unittest
from unittest import mock

from steamos_tune.hardware import resolve_hardware_profile
from steamos_tune import updater


def _find_bash_runner() -> list[str] | None:
    """Return a usable POSIX bash command (native `bash` on Linux/WSL, or `wsl -e bash` on Windows)."""
    if os.name != "nt":
        bash = shutil.which("bash")
        return [bash] if bash else None
    wsl = shutil.which("wsl")
    if wsl:
        try:
            p = subprocess.run(
                [wsl, "-e", "bash", "-c", "echo ok"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            if p.returncode == 0 and b"ok" in p.stdout:
                return [wsl, "-e", "bash"]
        except Exception:
            pass
    return None


def _base_deck_telemetry() -> dict:
    return {
        "system": {"product": "Galileo", "os_id": "steamos", "gpu_pci_vendor": "0x1002", "gpu_pci_device": "0x1435"},
        "tuning": {"sysctl": {"vm.swappiness": "10", "vm.compaction_proactiveness": "0"}},
        "decky": {"service_active": True, "plugins": [{"dir": "Mako", "version": "5.8.0"}]},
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
            "steam_custom_tools": [{"dir": "GE-Proton11-19", "version": "1776000000 GE-Proton11-19"}],
            "heroic_protons": [{"dir": "GE-Proton-latest", "version": "1776000000 GE-Proton11-19"}],
        },
        "flatpak": {"heroic_version": "2.20.1", "heroic_runtime_branch": "25.08", "mesa_gl_versions": ["25.08:26.0.3"]},
        "games": {
            "optiscaler": [
                {"path": "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0"},
                {"path": "~/Games/Apex Legends/OptiScaler.ini", "dx12": "dlss", "dx11": "auto", "fsr_index": "2"},
            ],
            "helixsr_manager_version": "1.4.0",
        },
    }


def _up_to_date_upstream() -> dict:
    return {
        "mako": {"version": "5.8.0"},
        "helixsr_manager": {"version": "1.4.0"},
        "ge_proton": {"tag": "GE-Proton11-19", "version": "GE-Proton11-19"},
    }


class TestUpdaterPlanAndQuoting(unittest.TestCase):
    def setUp(self) -> None:
        self.data = _base_deck_telemetry()
        self.hw = resolve_hardware_profile(self.data["system"])
        self.upstream = _up_to_date_upstream()

    def test_healthy_deck_avoids_unnecessary_root_sudo_and_skips_anticheat(self) -> None:
        plan = updater.build_update_plan(self.data, self.hw, self.upstream)
        self.assertEqual(plan["root_steps"], [])
        self.assertFalse(plan["update_system_flatpaks"])
        self.assertFalse(plan["restore_sysctl"])
        self.assertFalse(plan["restart_decky"])
        self.assertIsNone(plan["mako_target"])
        self.assertIsNone(plan["ge_proton_target"])
        # Apex Legends is skipped automatically by anti-cheat guard!
        self.assertEqual(plan["optiscaler_fix_paths"], [])

    def test_user_only_updates_never_invoke_interactive_sudo_ssh(self) -> None:
        data = copy.deepcopy(self.data)
        data["games"]["optiscaler"][0]["dx12"] = "dlss"
        upstream = copy.deepcopy(self.upstream)
        upstream["ge_proton"] = {"tag": "GE-Proton11-20", "version": "GE-Proton11-20"}

        plan = updater.build_update_plan(data, self.hw, upstream)
        self.assertEqual(plan["ge_proton_target"], "GE-Proton11-20")
        self.assertEqual(plan["optiscaler_fix_paths"], ["~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini"])
        self.assertEqual(plan["root_steps"], [])

        script = updater._build_remote_user_script(plan)
        self.assertNotIn("cat > \"$WORK/update_root.sh\"", script)
        self.assertIn('rm -f "$WORK/update_root.sh"', script)

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            res = mock.MagicMock()
            res.returncode = 0
            return res

        with mock.patch("shutil.which", return_value="/usr/bin/ssh"):
            with mock.patch("subprocess.run", side_effect=fake_run):
                with mock.patch("sys.stdout", io.StringIO()):
                    rc = updater.apply_updates(
                        host="deck@192.168.0.228",
                        key="/tmp/id_ed25519",
                        known_hosts=None,
                        port=None,
                        timeout=10,
                        data=data,
                        hw=self.hw,
                        upstream=upstream,
                        dry_run=False,
                    )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("-t", calls[0])

    def test_root_updates_stage_root_script_and_respect_dry_run(self) -> None:
        data = copy.deepcopy(self.data)
        data["mako"]["plugin_version"] = "5.5.0"
        data["games"]["helixsr_manager_version"] = "1.2.0"
        data["tuning"]["sysctl"]["vm.swappiness"] = "60"
        data["decky"]["service_active"] = False

        plan = updater.build_update_plan(data, self.hw, self.upstream)
        self.assertEqual(plan["mako_target"], "5.8.0")
        self.assertEqual(plan["helix_mgr_target"], "1.4.0")
        self.assertTrue(plan["restore_sysctl"])
        self.assertTrue(plan["restart_decky"])
        self.assertTrue(plan["update_system_flatpaks"])

        with mock.patch("subprocess.run") as m_run:
            with mock.patch("sys.stdout", io.StringIO()):
                rc_dry = updater.apply_updates(
                    "deck@host", None, None, None, 10, data, self.hw, self.upstream, dry_run=True
                )
        self.assertEqual(rc_dry, 0)
        m_run.assert_not_called()

    def test_bash_path_quoting_with_spaces_and_apostrophes_expands_home(self) -> None:
        p1 = "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini"
        p2 = "~/Games/Baldur's Gate 3/bin/OptiScaler.ini"
        p3 = "/run/media/deck/SD Card/steamapps/common/God of War/OptiScaler.ini"

        expr1 = updater._bash_path_expr(p1)
        expr2 = updater._bash_path_expr(p2)
        expr3 = updater._bash_path_expr(p3)

        self.assertTrue(expr1.startswith('"$HOME/"\''))
        self.assertNotIn("'$HOME", expr1)
        self.assertTrue(expr2.startswith('"$HOME/"\''))
        self.assertNotIn("'$HOME", expr2)
        self.assertTrue(expr3.startswith("'"))

    def test_mako_renderer_only_lag_skips_decky_root_update_and_sudo(self) -> None:
        data = copy.deepcopy(self.data)
        data["mako"]["plugin_version"] = "5.9.0"
        data["mako"]["renderer_version"] = "5.8.0"
        upstream = copy.deepcopy(self.upstream)
        upstream["mako"] = {"version": "5.9.0"}

        plan = updater.build_update_plan(data, self.hw, upstream)
        self.assertEqual(plan["mako_target"], "5.9.0")
        self.assertTrue(plan["mako_update_renderer"])
        self.assertFalse(plan["mako_update_decky"])
        self.assertEqual(plan["root_steps"], [])
        self.assertFalse(plan["restart_decky"])
        self.assertFalse(plan["update_system_flatpaks"])

        script = updater._build_remote_user_script(plan)
        self.assertIn("InstallationService().install()", script)
        self.assertNotIn("Deploying MAKO Decky plugin", script)
        self.assertNotIn('cat > "$WORK/update_root.sh"', script)

        # Even if another root step (sysctl) is required, update_root.sh must NOT redeploy MAKO Decky
        data_sys = copy.deepcopy(data)
        data_sys["tuning"]["sysctl"]["vm.swappiness"] = "60"
        plan_sys = updater.build_update_plan(data_sys, self.hw, upstream)
        self.assertTrue(plan_sys["restore_sysctl"])
        self.assertFalse(plan_sys["mako_update_decky"])
        self.assertFalse(plan_sys["restart_decky"])
        self.assertFalse(any("MAKO Decky" in s for s in plan_sys["root_steps"]))
        script_sys = updater._build_remote_user_script(plan_sys)
        self.assertNotIn("Deploying MAKO Decky plugin", script_sys)
        self.assertIn("vm.swappiness=10", script_sys)

        # Works even when upstream check is absent/offline (syncs Renderer to newer local Decky plugin)
        plan_offline = updater.build_update_plan(data, self.hw, {})
        self.assertEqual(plan_offline["mako_target"], "5.9.0")
        self.assertTrue(plan_offline["mako_update_renderer"])
        self.assertFalse(plan_offline["mako_update_decky"])
        self.assertEqual(plan_offline["root_steps"], [])

    def test_mako_decky_only_lag_stages_plugin_without_reinstalling_renderer(self) -> None:
        data = copy.deepcopy(self.data)
        data["mako"]["plugin_version"] = "5.5.0"
        data["mako"]["renderer_version"] = "5.8.0"

        plan = updater.build_update_plan(data, self.hw, self.upstream)
        self.assertEqual(plan["mako_target"], "5.8.0")
        self.assertTrue(plan["mako_update_decky"])
        self.assertFalse(plan["mako_update_renderer"])
        self.assertTrue(plan["regenerate_mako_run"])
        self.assertTrue(plan["restart_decky"])
        self.assertTrue(any("5.5.0 -> 5.8.0" in s for s in plan["root_steps"]))

        script = updater._build_remote_user_script(plan)
        self.assertIn("MAKO-Decky-v5.8.0.zip", script)
        self.assertNotIn("InstallationService().install()", script)
        self.assertIn("staged_first", script)
        self.assertIn("Regenerated", script)
        self.assertIn("Deploying MAKO Decky plugin v5.8.0", script)

        bash_cmd = _find_bash_runner()
        if bash_cmd:
            p = subprocess.run([*bash_cmd, "-n"], input=script.encode("utf-8"), capture_output=True)
            self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", errors="replace"))

    def test_mako_newer_local_version_is_never_downgraded(self) -> None:
        data = copy.deepcopy(self.data)
        data["mako"]["plugin_version"] = "5.9.0"
        data["mako"]["renderer_version"] = "5.9.0"

        plan = updater.build_update_plan(data, self.hw, self.upstream)  # upstream=5.8.0
        self.assertIsNone(plan["mako_target"])
        self.assertFalse(plan["mako_update_decky"])
        self.assertFalse(plan["mako_update_renderer"])
        self.assertEqual(plan["root_steps"], [])


class TestOptiScalerRepairAndBashValidation(unittest.TestCase):
    def test_repair_optiscaler_ini_preserves_crlf_and_lf_and_handles_dx11(self) -> None:
        crlf_ini = (
            b"[Upscalers]\r\n"
            b"Dx12Upscaler=dlss\r\n"
            b"Dx11Upscaler=auto\r\n"
            b"\r\n"
            b"[CAS]\r\n"
            b"UpscalerIndex=2\r\n"
            b"\r\n"
            b"[FSR]\r\n"
            b"UpscalerIndex=3\r\n"
        )
        fixed_crlf = updater.repair_optiscaler_ini_bytes(crlf_ini)
        self.assertNotIn(b"\r\r\n", fixed_crlf)
        self.assertEqual(fixed_crlf.count(b"\n"), fixed_crlf.count(b"\r\n"))
        self.assertIn(b"Dx12Upscaler=ffx\r\n", fixed_crlf)
        self.assertIn(b"Dx11Upscaler=ffx_12\r\n", fixed_crlf)
        self.assertIn(b"[CAS]\r\nUpscalerIndex=2\r\n", fixed_crlf)
        self.assertIn(b"[FSR]\r\nUpscalerIndex=0\r\n", fixed_crlf)

        lf_ini = b"[Upscalers]\nDx12Upscaler=xess\n\n[FSR]\nVelocityFactor=1.0\n"
        fixed_lf = updater.repair_optiscaler_ini_bytes(lf_ini)
        self.assertNotIn(b"\r", fixed_lf)
        self.assertIn(b"Dx12Upscaler=ffx\n", fixed_lf)
        self.assertIn(b"Dx11Upscaler=ffx_12\n", fixed_lf)
        self.assertIn(b"[FSR]\nUpscalerIndex=0\n", fixed_lf)

    def test_bash_syntax_check_and_live_optiscaler_repair_with_spaces(self) -> None:
        bash_cmd = _find_bash_runner()
        if not bash_cmd:
            self.skipTest("No POSIX bash / WSL bash available on this host")

        full_plan = {
            "ge_proton_target": "GE-Proton11-19",
            "mako_target": "5.8.0",
            "helix_mgr_target": "1.4.0",
            "optiscaler_fix_paths": [
                "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini",
                "~/Games/Baldur's Gate 3/bin/OptiScaler.ini",
                "/run/media/deck/SD Card/steamapps/common/God of War/OptiScaler.ini",
            ],
            "restore_sysctl": True,
            "restart_decky": True,
            "update_user_flatpaks": True,
            "update_system_flatpaks": True,
            "root_steps": ["Update MAKO", "Restore sysctl"],
        }
        user_script = updater._build_remote_user_script(full_plan)

        p_user = subprocess.run([*bash_cmd, "-n"], input=user_script.encode("utf-8"), capture_output=True)
        self.assertEqual(p_user.returncode, 0, p_user.stderr.decode("utf-8", errors="replace"))

        m_root = re.search(r"cat > \"\$WORK/update_root\.sh\" <<'ROOTEOF'\n(.*?)\nROOTEOF", user_script, re.S)
        self.assertIsNotNone(m_root)
        p_root = subprocess.run([*bash_cmd, "-n"], input=m_root.group(1).encode("utf-8"), capture_output=True)
        self.assertEqual(p_root.returncode, 0, p_root.stderr.decode("utf-8", errors="replace"))

        opti_only_plan = {
            "optiscaler_fix_paths": [
                "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini",
                "~/Games/Baldur's Gate 3/OptiScaler.ini",
            ],
            "update_user_flatpaks": False,
            "root_steps": [],
        }
        opti_script = updater._build_remote_user_script(opti_only_plan)
        harness = (
            "set -euo pipefail\n"
            'TMPHOME="$(mktemp -d)"\n'
            'trap \'rm -rf "$TMPHOME"\' EXIT\n'
            'export HOME="$TMPHOME"\n'
            'mkdir -p "$HOME/Games/Heroic/Cyberpunk 2077/bin/x64" "$HOME/Games/Baldur\'s Gate 3"\n'
            "printf '[Upscalers]\\r\\nDx12Upscaler=dlss\\r\\nDx11Upscaler=auto\\r\\n[FSR]\\r\\nUpscalerIndex=2\\r\\n' > \"$HOME/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini\"\n"
            "printf '[Upscalers]\\nDx12Upscaler=auto\\n[FSR]\\nUpscalerIndex=1\\n' > \"$HOME/Games/Baldur's Gate 3/OptiScaler.ini\"\n"
            + opti_script
            + 'grep -q "^Dx12Upscaler=ffx" "$HOME/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini"\n'
            + 'grep -q "^Dx11Upscaler=ffx_12" "$HOME/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini"\n'
            + 'grep -q "^UpscalerIndex=0" "$HOME/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini"\n'
            + 'grep -q "^Dx12Upscaler=ffx$" "$HOME/Games/Baldur\'s Gate 3/OptiScaler.ini"\n'
            + 'grep -q "^Dx11Upscaler=ffx_12$" "$HOME/Games/Baldur\'s Gate 3/OptiScaler.ini"\n'
            + 'grep -q "^UpscalerIndex=0$" "$HOME/Games/Baldur\'s Gate 3/OptiScaler.ini"\n'
            + 'test -f "$HOME/.local/share/steamos-tune/backups/"*/manifest.json\n'
        )
        p_exec = subprocess.run([*bash_cmd, "-s"], input=harness.encode("utf-8"), capture_output=True, timeout=15)
        self.assertEqual(p_exec.returncode, 0, p_exec.stderr.decode("utf-8", errors="replace"))
        self.assertIn(b"STEAMOS_TUNE_USER_UPDATES_OK", p_exec.stdout)

    def test_steam_running_guard_never_executes_steam_binary(self) -> None:
        bash_cmd = _find_bash_runner()
        if not bash_cmd:
            self.skipTest("No POSIX bash / WSL bash available on this host")

        guard_block = "\n".join(updater._bash_set_default_proton_block("GE-Proton11-19"))
        harness = (
            "set -uo pipefail\n"
            'TMPD="$(mktemp -d)"\n'
            'trap \'rm -rf "$TMPD"\' EXIT\n'
            'mkdir -p "$TMPD/bin" "$TMPD/bak"\n'
            'cat > "$TMPD/bin/pgrep" <<\'EOF\'\n'
            "#!/usr/bin/env bash\n"
            "exit 0\n"
            "EOF\n"
            'cat > "$TMPD/bin/steam" <<EOF\n'
            "#!/usr/bin/env bash\n"
            'touch "$TMPD/steam_invoked"\n'
            "exit 0\n"
            "EOF\n"
            'chmod +x "$TMPD/bin/pgrep" "$TMPD/bin/steam"\n'
            'export PATH="$TMPD/bin:$PATH" HOME="$TMPD" BAK="$TMPD/bak" STAMP="20261219_130000"\n'
            "( set -euo pipefail\n"
            + guard_block
            + "\n)\n"
            'RC=$?\n'
            'if [ -f "$TMPD/steam_invoked" ]; then echo "STEAM_WAS_INVOKED" >&2; exit 99; fi\n'
            'if [ "$RC" -ne 1 ]; then echo "UNEXPECTED_RC=$RC" >&2; exit 98; fi\n'
            'echo "GUARD_SAFE_OK"\n'
        )
        proc = subprocess.run([*bash_cmd, "-s"], input=harness.encode("utf-8"), capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertIn(b"GUARD_SAFE_OK", proc.stdout)
        self.assertIn(b"Error: Steam is running", proc.stderr)

    def test_compat_tool_mapping_updates_zero_after_app_entries_without_duplicates(self) -> None:
        vdf_app_first = (
            '"InstallConfigStore"\n'
            "{\n"
            '\t"Software"\n'
            "\t{\n"
            '\t\t"Valve"\n'
            "\t\t{\n"
            '\t\t\t"Steam"\n'
            "\t\t\t{\n"
            '\t\t\t\t"CompatToolMapping"\n'
            "\t\t\t\t{\n"
            '\t\t\t\t\t"1593500"\n'
            "\t\t\t\t\t{\n"
            '\t\t\t\t\t\t"name"\t\t"proton_experimental"\n'
            '\t\t\t\t\t\t"config"\t\t""\n'
            '\t\t\t\t\t\t"priority"\t\t"250"\n'
            "\t\t\t\t\t}\n"
            '\t\t\t\t\t"0"\n'
            "\t\t\t\t\t{\n"
            '\t\t\t\t\t\t"name"\t\t"GE-Proton10-26"\n'
            '\t\t\t\t\t\t"config"\t\t""\n'
            '\t\t\t\t\t\t"priority"\t\t"75"\n'
            "\t\t\t\t\t}\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t}\n"
            "}\n"
        )
        self.assertEqual(updater.extract_vdf_default_compat_tool(vdf_app_first), "GE-Proton10-26")

        updated_once = updater.set_vdf_default_compat_tool(vdf_app_first, "GE-Proton11-19-x86_64")
        self.assertEqual(updater.extract_vdf_default_compat_tool(updated_once), "GE-Proton11-19-x86_64")
        self.assertEqual(len(re.findall(r'"0"\s*\{', updated_once)), 1)
        self.assertIn('"1593500"', updated_once)
        self.assertIn('"proton_experimental"', updated_once)

        # Idempotent on repeated application
        updated_twice = updater.set_vdf_default_compat_tool(updated_once, "GE-Proton11-19-x86_64")
        self.assertEqual(updated_twice, updated_once)

        # Also verify live bash block updates `"0"` in place when `"1593500"` comes first
        bash_cmd = _find_bash_runner()
        if bash_cmd:
            block = "\n".join(updater._bash_set_default_proton_block("GE-Proton11-19-x86_64"))
            harness = (
                "set -euo pipefail\n"
                'TMPD="$(mktemp -d)"\n'
                'trap \'rm -rf "$TMPD"\' EXIT\n'
                'mkdir -p "$TMPD/bin" "$TMPD/bak" "$TMPD/.local/share/Steam/config"\n'
                'printf "#!/usr/bin/env bash\\nexit 1\\n" > "$TMPD/bin/pgrep"\n'
                'chmod +x "$TMPD/bin/pgrep"\n'
                "cat > \"$TMPD/.local/share/Steam/config/config.vdf\" <<'VDFEOF'\n"
                + vdf_app_first
                + "VDFEOF\n"
                'export PATH="$TMPD/bin:$PATH" HOME="$TMPD" BAK="$TMPD/bak" STAMP="20261219_130500"\n'
                + block
                + "\n"
                'python3 - "$TMPD/.local/share/Steam/config/config.vdf" <<\'PYCHK\'\n'
                "import re, sys\n"
                't = open(sys.argv[1], encoding="utf-8").read()\n'
                'assert len(re.findall(r\'"0"\\s*\\{\', t)) == 1, t\n'
                'assert "GE-Proton11-19-x86_64" in t and "proton_experimental" in t, t\n'
                'assert "GE-Proton10-26" not in t, t\n'
                'print("BASH_VDF_INPLACE_OK")\n'
                "PYCHK\n"
            )
            p_vdf = subprocess.run([*bash_cmd, "-s"], input=harness.encode("utf-8"), capture_output=True, timeout=10)
            self.assertEqual(p_vdf.returncode, 0, p_vdf.stderr.decode("utf-8", errors="replace"))
            self.assertIn(b"BASH_VDF_INPLACE_OK", p_vdf.stdout)

    def test_mako_run_drift_regeneration_plan_bash_validation_and_live_verify_reminder(self) -> None:
        data = _base_deck_telemetry()
        hw = resolve_hardware_profile(data["system"])
        upstream = _up_to_date_upstream()

        # Stale mako-run (>60s older than configuration.py) triggers zero-sudo user-space regeneration
        data["mako"]["mako_run"] = {
            "present": True,
            "older_by_sec": 360000.0,
            "wrapper_format": "88",
            "expected_wrapper_format": "89",
        }
        plan = updater.build_update_plan(data, hw, upstream)
        self.assertTrue(plan["regenerate_mako_run"])
        self.assertEqual(plan["root_steps"], [])
        self.assertTrue(any("mako-run" in s for s in plan["user_steps"]))

        # Codex P2 regression: missing `~/.local/bin/mako-run` (`None` or `{"present": False}`) on an
        # otherwise up-to-date MAKO install also schedules user-space `mako-run` regeneration!
        for missing_mr in (None, {"present": False, "path": "~/.local/bin/mako-run"}):
            d_miss = _base_deck_telemetry()
            d_miss["mako"]["mako_run"] = missing_mr
            p_miss = updater.build_update_plan(d_miss, hw, upstream)
            self.assertTrue(p_miss["regenerate_mako_run"], missing_mr)
            self.assertEqual(p_miss["root_steps"], [])
            self.assertTrue(any("mako-run" in s for s in p_miss["user_steps"]), missing_mr)

        # Verify v-prefixed / plugin-v-prefixed upstream version never produces `vv5.9.0` or `plugin-vplugin-v5.9.0`
        for raw_ver in ("v5.9.0", "plugin-v5.9.0", "5.9.0"):
            mako_blk = "\n".join(updater._bash_mako_user_block(raw_ver))
            self.assertIn("plugin-v5.9.0/MAKO-Decky-v5.9.0.zip", mako_blk)
            self.assertNotIn("vv5.9.0", mako_blk)
            self.assertNotIn("plugin-vplugin-", mako_blk)

        # Non-dry-run apply_updates prints the mandatory `Next step (verify live in-game):` reminder
        buf = io.StringIO()
        fake_proc = mock.MagicMock(returncode=0)
        with mock.patch("shutil.which", return_value="/usr/bin/ssh"):
            with mock.patch("subprocess.run", return_value=fake_proc):
                with mock.patch("sys.stdout", buf):
                    rc = updater.apply_updates(
                        "deck@192.168.0.228", "/tmp/k", None, None, 10, data, hw, upstream, dry_run=False
                    )
        self.assertEqual(rc, 0)
        self.assertIn("Next step (verify live in-game):", buf.getvalue())
        self.assertIn("steamos-tune live deck@192.168.0.228", buf.getvalue())

        # Execute `_bash_mako_regenerate_wrapper_block` end-to-end in bash with a mock ConfigurationService
        bash_cmd = _find_bash_runner()
        if bash_cmd:
            regen_block = "\n".join(updater._bash_mako_regenerate_wrapper_block(prefer_staged=False, command_name="update"))
            p_syn = subprocess.run([*bash_cmd, "-n"], input=regen_block.encode("utf-8"), capture_output=True)
            self.assertEqual(p_syn.returncode, 0, p_syn.stderr.decode("utf-8", errors="replace"))

            harness = (
                "set -euo pipefail\n"
                'TMPD="$(mktemp -d)"\n'
                'trap \'rm -rf "$TMPD"\' EXIT\n'
                'mkdir -p "$TMPD/bak" "$TMPD/.local/bin" "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin"\n'
                'printf "#!/usr/bin/env bash\\n# old-wrapper\\nexec \\\"\\$@\\\"\\n" > "$TMPD/.local/bin/mako-run"\n'
                'chmod +x "$TMPD/.local/bin/mako-run"\n'
                'cat > "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin/__init__.py" <<\'EOF\'\n'
                "EOF\n"
                'cat > "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin/configuration.py" <<\'EOF\'\n'
                "import os\n"
                "class ConfigurationService:\n"
                "    def __init__(self):\n"
                '        self.mako_script_path = os.path.join(os.path.expanduser("~"), ".local/bin/mako-run")\n'
                "    def _get_profile_data(self):\n"
                '        return {"current_profile": "mako"}\n'
                "    def _generate_script_content_for_profile(self, profile_data):\n"
                '        return "#!/usr/bin/env bash\\n# mako-wrapper-format: 89\\nexport MAKO_PROFILE=mako\\nexec \\\"$@\\\"\\n"\n'
                "EOF\n"
                'export HOME="$TMPD" BAK="$TMPD/bak" STAMP="20261220_164500"\n'
                + regen_block
                + "\n"
                'test -x "$TMPD/.local/bin/mako-run"\n'
                'grep -q "mako-wrapper-format: 89" "$TMPD/.local/bin/mako-run"\n'
                'test -f "$TMPD/bak/mako-run.bak"\n'
                'grep -q "old-wrapper" "$TMPD/bak/mako-run.bak"\n'
                'test -f "$TMPD/bak/manifest.json"\n'
                'echo "MAKO_RUN_REGEN_E2E_OK"\n'
            )
            p_regen = subprocess.run([*bash_cmd, "-s"], input=harness.encode("utf-8"), capture_output=True, timeout=15)
            self.assertEqual(p_regen.returncode, 0, p_regen.stderr.decode("utf-8", errors="replace"))
            self.assertIn(b"MAKO_RUN_REGEN_E2E_OK", p_regen.stdout)

            # Also verify the fallback `update_mako_script_from_profile_data` path records manifest.json
            # on success AND auto-reverts `mako-run` from backup if `bash -n` fails!
            fb_harness = (
                "set -uo pipefail\n"
                'TMPD="$(mktemp -d)"\n'
                'trap \'rm -rf "$TMPD"\' EXIT\n'
                'mkdir -p "$TMPD/bak1" "$TMPD/bak2" "$TMPD/.local/bin" "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin"\n'
                'printf "#!/usr/bin/env bash\\n# orig-safe-wrapper\\nexec \\\"\\$@\\\"\\n" > "$TMPD/.local/bin/mako-run"\n'
                'chmod 0755 "$TMPD/.local/bin/mako-run"\n'
                'touch "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin/__init__.py"\n'
                # 1. Broken bash output -> must fail AND restore orig-safe-wrapper intact
                'cat > "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin/configuration.py" <<\'EOF\'\n'
                "import os\n"
                "class ConfigurationService:\n"
                "    def __init__(self):\n"
                '        self.mako_script_path = os.path.join(os.path.expanduser("~"), ".local/bin/mako-run")\n'
                "    def _get_profile_data(self):\n"
                '        return {"current_profile": "mako"}\n'
                "    def update_mako_script_from_profile_data(self, profile_data):\n"
                '        open(self.mako_script_path, "w").write("if [ broken syntax\\n")\n'
                '        return {"success": True}\n'
                "EOF\n"
                'export HOME="$TMPD" BAK="$TMPD/bak1" STAMP="20261220_165000"\n'
                "( set -euo pipefail\n"
                + regen_block
                + "\n)\n"
                'RC=$?\n'
                'test "$RC" -ne 0\n'
                'grep -q "orig-safe-wrapper" "$TMPD/.local/bin/mako-run"\n'
                'test -x "$TMPD/.local/bin/mako-run"\n'
                'test ! -f "$TMPD/bak1/manifest.json"\n'
                # 2. Valid bash output via fallback (written 0644 by service) -> chmod 0755 + manifest.json recorded
                'cat > "$TMPD/homebrew/plugins/Mako/py_modules/mako_plugin/configuration.py" <<\'EOF\'\n'
                "import os\n"
                "class ConfigurationService:\n"
                "    def __init__(self):\n"
                '        self.mako_script_path = os.path.join(os.path.expanduser("~"), ".local/bin/mako-run")\n'
                "    def _get_profile_data(self):\n"
                '        return {"current_profile": "mako"}\n'
                "    def update_mako_script_from_profile_data(self, profile_data):\n"
                '        open(self.mako_script_path, "w").write("#!/usr/bin/env bash\\n# fallback-89\\nexec \\\"$@\\\"\\n")\n'
                "        os.chmod(self.mako_script_path, 0o644)\n"
                '        return {"success": True}\n'
                "EOF\n"
                'export HOME="$TMPD" BAK="$TMPD/bak2" STAMP="20261220_165100"\n'
                "( set -euo pipefail\n"
                + regen_block
                + "\n)\n"
                'test $? -eq 0\n'
                'test -x "$TMPD/.local/bin/mako-run"\n'
                'grep -q "fallback-89" "$TMPD/.local/bin/mako-run"\n'
                'test -f "$TMPD/bak2/manifest.json"\n'
                'grep -q "mako_wrapper" "$TMPD/bak2/manifest.json"\n'
                'echo "FALLBACK_GUARD_AND_MANIFEST_OK"\n'
            )
            p_fb = subprocess.run([*bash_cmd, "-s"], input=fb_harness.encode("utf-8"), capture_output=True, timeout=15)
            self.assertEqual(p_fb.returncode, 0, p_fb.stderr.decode("utf-8", errors="replace"))
            self.assertIn(b"FALLBACK_GUARD_AND_MANIFEST_OK", p_fb.stdout)


if __name__ == "__main__":
    unittest.main()
