from __future__ import annotations

import copy
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from steamos_doctor.hardware import resolve_hardware_profile
from steamos_doctor import updater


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
        },
        "proton": {
            "steam_custom_tools": [{"dir": "GE-Proton11-19", "version": "1776000000 GE-Proton11-19"}],
            "heroic_protons": [{"dir": "GE-Proton-latest", "version": "1776000000 GE-Proton11-19"}],
        },
        "flatpak": {"heroic_version": "2.20.1", "heroic_runtime_branch": "25.08", "mesa_gl_versions": ["25.08:26.0.3"]},
        "games": {
            "optiscaler": [
                {"path": "~/Games/Heroic/Cyberpunk 2077/bin/x64/OptiScaler.ini", "dx12": "ffx", "dx11": "auto", "fsr_index": "0"}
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

    def test_healthy_deck_avoids_unnecessary_root_sudo(self) -> None:
        plan = updater.build_update_plan(self.data, self.hw, self.upstream)
        self.assertEqual(plan["root_steps"], [])
        self.assertFalse(plan["update_system_flatpaks"])
        self.assertFalse(plan["restore_sysctl"])
        self.assertFalse(plan["restart_decky"])
        self.assertIsNone(plan["mako_target"])
        self.assertIsNone(plan["ge_proton_target"])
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
        # Only 1 SSH invocation (non-interactive user-space script), zero `ssh -t` root prompts!
        self.assertEqual(len(calls), 1)
        self.assertNotIn("-t", calls[0])

    def test_root_updates_stage_root_script_and_respect_dry_run_and_skip_root(self) -> None:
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
        self.assertGreaterEqual(len(plan["root_steps"]), 4)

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

        # $HOME must be double-quoted (never single-quoted!) while spaces/quotes in path tail are single-quoted
        self.assertTrue(expr1.startswith('"$HOME/"\''))
        self.assertNotIn("'$HOME", expr1)
        self.assertTrue(expr2.startswith('"$HOME/"\''))
        self.assertNotIn("'$HOME", expr2)
        self.assertTrue(expr3.startswith("'"))

        plan = {
            "ge_proton_target": "GE-Proton11-19",
            "mako_target": "5.8.0",
            "helix_mgr_target": "1.4.0",
            "optiscaler_fix_paths": [p1, p2, p3],
            "restore_sysctl": True,
            "restart_decky": True,
            "update_user_flatpaks": True,
            "update_system_flatpaks": True,
            "root_steps": ["Update MAKO"],
        }
        script = updater._build_remote_user_script(plan)
        self.assertNotIn("'$HOME/", script)
        self.assertIn("GE_EXTRACTED_DIR", script)
        self.assertIn("GE_DIR_NAME", script)
        self.assertNotIn('cp -aL "$HOME/.local/share/Steam/compatibilitytools.d/GE-Proton11-19-x86_64"', script)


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
        # Every newline in fixed_crlf must remain CRLF (zero bare LF, zero \r\r\n)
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

        # 1. Validate full user_script with `bash -n`
        p_user = subprocess.run([*bash_cmd, "-n"], input=user_script.encode("utf-8"), capture_output=True)
        self.assertEqual(p_user.returncode, 0, p_user.stderr.decode("utf-8", errors="replace"))

        # 2. Extract embedded update_root.sh heredoc and validate with `bash -n`
        m_root = re.search(r"cat > \"\$WORK/update_root\.sh\" <<'ROOTEOF'\n(.*?)\nROOTEOF", user_script, re.S)
        self.assertIsNotNone(m_root)
        p_root = subprocess.run([*bash_cmd, "-n"], input=m_root.group(1).encode("utf-8"), capture_output=True)
        self.assertEqual(p_root.returncode, 0, p_root.stderr.decode("utf-8", errors="replace"))

        # 3. Execute OptiScaler-only user script inside a real temp $HOME in bash to prove $HOME expands on paths with spaces!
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
        )
        p_exec = subprocess.run([*bash_cmd, "-s"], input=harness.encode("utf-8"), capture_output=True, timeout=15)
        self.assertEqual(p_exec.returncode, 0, p_exec.stderr.decode("utf-8", errors="replace"))
        self.assertIn(b"STEAMOS_DOCTOR_USER_UPDATES_OK", p_exec.stdout)


if __name__ == "__main__":
    unittest.main()
