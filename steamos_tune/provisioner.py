"""
Turnkey idempotent bootstrapper (`steamos-tune setup`) for fresh or partially
configured Steam Deck, SteamOS, and Bazzite/Linux gaming handhelds.

Bootstraps the full gaming performance stack in one safe, backup-first pass:
  - Decky Loader (`PluginLoader` + `plugin_loader.service`)
  - MAKO 3-layer stack (Decky plugin + native Renderer + Flatpak VulkanLayer + FG shader pre-compile + validate)
  - HelixSR Manager Decky plugin + HLX FSR 4 Lite (`Dx12Upscaler=ffx`, `Dx11Upscaler=ffx_12`, `[FSR] UpscalerIndex=0`)
  - GE-Proton11+ (SHA512-verified Steam `compatibilitytools.d` + Heroic Flatpak copy + optional `--set-default-proton`)
  - Kernel VM gaming sysctl (`/etc/sysctl.d/99-gaming.conf`) + SteamOS `scx_lavd` scheduler
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from typing import Any

from .hardware import HardwareProfile
from .updater import (
    _bash_decky_restart_root_block,
    _bash_ge_proton_block,
    _bash_helix_root_block,
    _bash_helix_user_block,
    _bash_mako_refresh_flatpak_block,
    _bash_mako_regenerate_wrapper_block,
    _bash_mako_root_block,
    _bash_mako_user_block,
    _bash_optiscaler_repair_block,
    _bash_set_default_proton_block,
    _bash_sync_heroic_proton_block,
    _bash_sysctl_root_block,
    _extract_ge_token,
    _mako_run_needs_regen,
    _norm_ver,
    _ssh_base_cmd,
    format_live_verify_reminder,
    is_anticheat_game_path,
)

VALID_SETUP_COMPONENTS = ("decky", "mako", "helixsr", "proton", "sysctl")


def parse_setup_only(only: str | None) -> set[str]:
    """Parse and validate `--only decky,mako,helixsr,proton,sysctl`."""
    if not only or not only.strip():
        return set(VALID_SETUP_COMPONENTS)
    items = {tok.strip().lower() for tok in only.split(",") if tok.strip()}
    unknown = sorted(items - set(VALID_SETUP_COMPONENTS))
    if unknown:
        raise ValueError(
            f"Unknown `--only` component(s): {', '.join(unknown)}. "
            f"Valid components: {', '.join(VALID_SETUP_COMPONENTS)}"
        )
    if not items:
        raise ValueError(f"`--only` must name at least one of: {', '.join(VALID_SETUP_COMPONENTS)}")
    return items


def build_setup_plan(
    data: dict[str, Any],
    hw: HardwareProfile,
    upstream: dict[str, dict[str, str]],
    only: str | None = None,
    remove_conflicts: bool = False,
    set_default_proton: bool = False,
) -> dict[str, Any]:
    """Compute an idempotent turnkey bootstrap plan for selected stack components."""
    selected = parse_setup_only(only)

    plan: dict[str, Any] = {
        "selected_components": sorted(selected),
        "already_configured": [],
        "user_steps": [],
        "root_steps": [],
        "install_decky_version": None,
        "ensure_decky_service": False,
        "install_mako_version": None,
        "prepare_mako_shaders": False,
        "refresh_mako_flatpak": False,
        "regenerate_mako_run": False,
        "install_helix_mgr_version": None,
        "remove_conflict_plugins": [],
        "ge_proton_target": None,
        "sync_heroic_proton_from": None,
        "set_default_proton_tool": None,
        "optiscaler_fix_paths": [],
        "configure_sysctl": False,
        "enable_lavd": False,
        "restart_decky": False,
    }

    decky = data.get("decky", {})
    plugins = decky.get("plugins") or []
    decky_installed = bool(decky.get("version") or plugins or decky.get("service_active") or decky.get("binary_present"))

    # 1. Decky Loader bootstrap
    if "decky" in selected:
        up_decky_ver = (upstream.get("decky") or {}).get("version")
        cur_decky_ver = (decky.get("version") or "").lstrip("v")
        if not decky_installed:
            target_d = up_decky_ver or "latest"
            plan["install_decky_version"] = target_d
            plan["user_steps"].append(f"Download official Decky Loader ({target_d}) release binary")
            plan["root_steps"].append(f"Install Decky Loader ({target_d}) & enable `plugin_loader.service`")
        elif up_decky_ver and cur_decky_ver and _norm_ver(up_decky_ver) > _norm_ver(cur_decky_ver):
            plan["install_decky_version"] = up_decky_ver
            plan["restart_decky"] = True
            plan["user_steps"].append(f"Download Decky Loader v{up_decky_ver} release binary")
            plan["root_steps"].append(f"Upgrade Decky Loader ({cur_decky_ver} -> {up_decky_ver}) & restart `plugin_loader.service`")
        elif not decky.get("service_active"):
            plan["ensure_decky_service"] = True
            plan["restart_decky"] = True
            plan["root_steps"].append("Enable & start `plugin_loader.service`")
        else:
            plan["already_configured"].append(f"Decky Loader active ({decky.get('version') or 'installed'})")

    # 2. MAKO 3-layer stack (Decky plugin + native Renderer + Flatpak VulkanLayer + FG shaders)
    mako = data.get("mako", {})
    if "mako" in selected:
        latest_m = re.sub(r"^(?:plugin-|render-)?v*", "", (upstream.get("mako") or {}).get("version") or "") or None
        cur_p = (mako.get("plugin_version") or "").lstrip("v")
        cur_r = (mako.get("renderer_version") or "").lstrip("v")
        needs_mako = (
            not mako.get("installed")
            or not cur_p
            or not cur_r
            or _norm_ver(cur_p) != _norm_ver(cur_r)
            or (bool(latest_m) and (_norm_ver(latest_m) > _norm_ver(cur_p) or _norm_ver(latest_m) > _norm_ver(cur_r)))
        )
        if needs_mako and latest_m:
            plan["install_mako_version"] = latest_m
            plan["regenerate_mako_run"] = True
            action_verb = "Update" if mako.get("installed") else "Install"
            plan["user_steps"].append(
                f"{action_verb} MAKO Renderer v{latest_m} + Flatpak VulkanLayer + pre-compile FG shaders + regenerate `~/.local/bin/mako-run` + validate"
            )
            plan["root_steps"].append(f"{action_verb} MAKO Decky plugin (v{latest_m})")
            plan["restart_decky"] = True
        elif mako.get("installed"):
            mako_sub_work = False
            if mako.get("shaders_state") != "ready":
                plan["prepare_mako_shaders"] = True
                plan["user_steps"].append("Pre-compile MAKO FG GPU shaders (`mako-cli prepare-mako-fg`)")
                mako_sub_work = True
            heroic_rt = data.get("flatpak", {}).get("heroic_runtime_branch")
            if heroic_rt and heroic_rt not in (mako.get("flatpak_branches") or []):
                plan["refresh_mako_flatpak"] = True
                plan["user_steps"].append(f"Install/refresh MAKO Flatpak VulkanLayer for runtime `{heroic_rt}`")
                mako_sub_work = True
            if _mako_run_needs_regen(mako):
                plan["regenerate_mako_run"] = True
                plan["user_steps"].append("Regenerate `~/.local/bin/mako-run` launch wrapper via MAKO `ConfigurationService`")
                mako_sub_work = True
            if not mako_sub_work:
                plan["already_configured"].append(f"MAKO 3-layer stack synced at v{cur_r or cur_p} (shaders=ready)")

        if remove_conflicts:
            for p in plugins:
                pdir = p.get("dir") or ""
                if "lsfg" in pdir.lower() and pdir not in plan["remove_conflict_plugins"]:
                    plan["remove_conflict_plugins"].append(pdir)
                    plan["root_steps"].append(f"Backup & remove conflicting Decky plugin `{pdir}`")
                    plan["restart_decky"] = True

    # 3. HelixSR Manager + HLX FSR 4 Lite OptiScaler enforcement
    if "helixsr" in selected:
        cur_hm = data.get("games", {}).get("helixsr_manager_version")
        latest_hm = (upstream.get("helixsr_manager") or {}).get("version")
        if (not cur_hm or (latest_hm and _norm_ver(latest_hm) > _norm_ver(cur_hm))) and latest_hm:
            plan["install_helix_mgr_version"] = latest_hm
            verb = "Update" if cur_hm else "Install"
            plan["user_steps"].append(f"Download & stage HelixSR Manager v{latest_hm}")
            plan["root_steps"].append(f"{verb} HelixSR Manager Decky plugin (v{latest_hm})")
            plan["restart_decky"] = True
        elif cur_hm:
            plan["already_configured"].append(f"HelixSR Manager active (v{cur_hm})")

        if remove_conflicts:
            for p in plugins:
                pdir = p.get("dir") or ""
                low_dir = pdir.lower()
                if "optiscaler" in low_dir and "helix" not in low_dir and pdir not in plan["remove_conflict_plugins"]:
                    plan["remove_conflict_plugins"].append(pdir)
                    plan["root_steps"].append(f"Backup & remove redundant Decky plugin `{pdir}`")
                    plan["restart_decky"] = True

        for o in data.get("games", {}).get("optiscaler", []):
            opath = o.get("path") or ""
            if is_anticheat_game_path(opath):
                continue
            dx12_bad = (o.get("dx12") or "").lower() != "ffx"
            dx11_val = (o.get("dx11") or "").lower()
            dx11_bad = dx11_val not in ("", "auto", "ffx_12", "ffx")
            idx_bad = (o.get("fsr_index") or "") != "0"
            if dx12_bad or dx11_bad or idx_bad:
                plan["optiscaler_fix_paths"].append(opath)
        if plan["optiscaler_fix_paths"]:
            plan["user_steps"].append(
                f"Enforce HLX FSR 4 Lite (`Dx12Upscaler=ffx`, `Dx11Upscaler=ffx_12`, `UpscalerIndex=0`) across {len(plan['optiscaler_fix_paths'])} OptiScaler.ini game(s)"
            )

    # 4. GE-Proton11+ (Steam compatibilitytools.d + Heroic sandbox copy + optional --set-default-proton)
    if "proton" in selected:
        proton = data.get("proton", {})
        up_ge_tag = (upstream.get("ge_proton") or {}).get("tag")
        steam_tools = proton.get("steam_custom_tools") or []
        heroic_tools = proton.get("heroic_protons") or []

        best_steam_tok: str | None = None
        best_steam_dir: str | None = None
        for item in steam_tools:
            tok = _extract_ge_token(item.get("version", "")) or _extract_ge_token(item.get("dir", ""))
            if tok and (best_steam_tok is None or _norm_ver(tok) > _norm_ver(best_steam_tok)):
                best_steam_tok = tok
                best_steam_dir = item.get("dir") or tok

        heroic_latest_tok: str | None = None
        for item in heroic_tools:
            if (item.get("dir") or "").lower() == "ge-proton-latest":
                heroic_latest_tok = _extract_ge_token(item.get("version", "")) or _extract_ge_token(item.get("dir", ""))
                break

        has_heroic = bool(data.get("flatpak", {}).get("heroic_version") or heroic_tools)

        if up_ge_tag and (not best_steam_tok or _norm_ver(up_ge_tag) > _norm_ver(best_steam_tok)):
            plan["ge_proton_target"] = up_ge_tag
            plan["user_steps"].append(f"Install SHA512-verified {up_ge_tag} into Steam compatibilitytools.d (+ Heroic copy)")
        else:
            if best_steam_tok:
                plan["already_configured"].append(f"Steam GE-Proton up to date ({best_steam_dir or best_steam_tok})")
            if has_heroic and best_steam_tok and best_steam_dir and (
                not heroic_latest_tok or _norm_ver(best_steam_tok) > _norm_ver(heroic_latest_tok)
            ):
                plan["sync_heroic_proton_from"] = best_steam_dir
                plan["user_steps"].append(f"Copy `{best_steam_dir}` into Heroic Flatpak `GE-Proton-latest`")

        if set_default_proton:
            if plan["ge_proton_target"]:
                plan["set_default_proton_tool"] = "__INSTALLED_GE_DIR__"
                plan["user_steps"].append(f"Set `{plan['ge_proton_target']}` as Steam global default Proton in `config.vdf` (requires Steam stopped)")
            elif best_steam_dir and proton.get("steam_global_compat") != best_steam_dir:
                plan["set_default_proton_tool"] = best_steam_dir
                plan["user_steps"].append(f"Set `{best_steam_dir}` as Steam global default Proton in `config.vdf` (requires Steam stopped)")

    # 5. Kernel VM gaming sysctl + SteamOS scx_lavd CPU scheduler
    if "sysctl" in selected:
        tuning = data.get("tuning", {})
        sysctl = tuning.get("sysctl", {})
        swappiness_ok = sysctl.get("vm.swappiness") is not None and int(sysctl["vm.swappiness"]) <= 20
        compact_ok = sysctl.get("vm.compaction_proactiveness") == "0"
        unfair_ok = sysctl.get("vm.page_lock_unfairness") in ("1", None)
        if not (swappiness_ok and compact_ok and unfair_ok):
            plan["configure_sysctl"] = True
            plan["root_steps"].append(
                "Configure `/etc/sysctl.d/99-gaming.conf` (swappiness=10, compaction_proactiveness=0, page_lock_unfairness=1)"
            )
        else:
            plan["already_configured"].append("Kernel VM gaming sysctl tuned (swappiness<=20, compaction=0)")

        if hw.is_steamos:
            lavd_active = tuning.get("sched_ext_state") == "enabled" and "lavd" in (tuning.get("sched_ext_ops") or "").lower()
            if not lavd_active:
                plan["enable_lavd"] = True
                plan["root_steps"].append("Enable SteamOS `scx_lavd` CPU scheduler (`steamosctl set-cpu-scheduler lavd`)")
            else:
                plan["already_configured"].append("SteamOS `scx_lavd` CPU scheduler active")

    return plan


def _build_setup_user_script(plan: dict[str, Any]) -> str:
    """Generate a self-contained bash script for user-space bootstrap + optional `setup_root.sh` staging."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'STAMP="$(date +%Y%m%d_%H%M%S)"',
        'WORK="$HOME/.local/share/steamos-tune"',
        'BAK="$WORK/backups/$STAMP"',
        'STAGE="$WORK/stage"',
        'mkdir -p "$BAK" "$STAGE/downloads"',
        'echo "=== steamos-tune: user-space setup pass ==="',
    ]

    # 1. Stage Decky Loader release binary if needed
    decky_ver = plan.get("install_decky_version")
    if decky_ver:
        if decky_ver == "latest":
            dl_url = "https://github.com/SteamDeckHomebrew/decky-loader/releases/latest/download/PluginLoader"
        else:
            dl_url = f"https://github.com/SteamDeckHomebrew/decky-loader/releases/download/v{decky_ver}/PluginLoader"
        lines += [
            f'echo "--- Downloading Decky Loader ({decky_ver}) ---"',
            f'if ! curl -fsSL --retry 3 -o "$STAGE/downloads/PluginLoader" {shlex.quote(dl_url)}; then',
            '  curl -fL --retry 3 -o "$STAGE/downloads/PluginLoader" "https://github.com/SteamDeckHomebrew/decky-loader/releases/latest/download/PluginLoader"',
            'fi',
            'python3 - "$STAGE/downloads/PluginLoader" <<\'PY\'',
            'import sys',
            'hdr = open(sys.argv[1], "rb").read(4)',
            'if hdr != b"\\x7fELF":',
            '    sys.stderr.write("Error: Downloaded PluginLoader is not a valid Linux ELF binary.\\n")',
            '    sys.exit(1)',
            'PY',
            'chmod +x "$STAGE/downloads/PluginLoader"',
            'for sdir in "$HOME/.steam/steam" "$HOME/.local/share/Steam"; do',
            '  [ -d "$sdir" ] && touch "$sdir/.cef-enable-remote-debugging" || true',
            'done',
        ]

    # 2. GE-Proton installation / Heroic sync / optional default Proton mapping
    if plan.get("ge_proton_target"):
        lines += _bash_ge_proton_block(plan["ge_proton_target"])
    elif plan.get("sync_heroic_proton_from"):
        lines += _bash_sync_heroic_proton_block(plan["sync_heroic_proton_from"])

    if plan.get("set_default_proton_tool"):
        lines += _bash_set_default_proton_block(plan["set_default_proton_tool"], command_name="setup")

    # 3. MAKO user-space renderer + Flatpak + shaders + mako-run wrapper
    if plan.get("install_mako_version"):
        lines += _bash_mako_user_block(plan["install_mako_version"], command_name="setup")
    else:
        if plan.get("prepare_mako_shaders"):
            lines.append('"$HOME/.local/share/mako-render/bin/mako-cli" prepare-mako-fg || true')
        if plan.get("refresh_mako_flatpak"):
            lines += _bash_mako_refresh_flatpak_block()
        if plan.get("regenerate_mako_run"):
            lines += _bash_mako_regenerate_wrapper_block(prefer_staged=False, command_name="setup")

    # 4. Stage HelixSR Manager zip
    if plan.get("install_helix_mgr_version"):
        lines += _bash_helix_user_block(plan["install_helix_mgr_version"])

    # 5. Enforce HLX FSR 4 Lite across OptiScaler.ini files
    if plan.get("optiscaler_fix_paths"):
        lines += _bash_optiscaler_repair_block(plan["optiscaler_fix_paths"], command_name="setup")

    # 6. Stage auditable `setup_root.sh` ONLY when root steps exist
    if plan.get("root_steps"):
        root_lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            'U="$(whoami)"',
            'WORK="$HOME/.local/share/steamos-tune"',
            'BAK="$WORK/backups/root_$(date +%Y%m%d_%H%M%S)"',
            'STAGE="$WORK/stage"',
            'mkdir -p "$BAK"',
            'echo "=== steamos-tune: root setup pass ==="',
        ]
        if decky_ver:
            root_lines += [
                f'echo "--- Installing Decky Loader ({decky_ver}) ---"',
                'sudo mkdir -p "$HOME/homebrew/services" "$HOME/homebrew/plugins" "$HOME/homebrew/data" "$HOME/homebrew/logs"',
                'sudo chown "$U:$U" "$HOME/homebrew" "$HOME/homebrew/data" "$HOME/homebrew/logs"',
                '[ -f "$HOME/homebrew/services/PluginLoader" ] && sudo cp -a "$HOME/homebrew/services/PluginLoader" "$BAK/PluginLoader.prev" || true',
                'sudo install -m 0755 -o root -g root "$STAGE/downloads/PluginLoader" "$HOME/homebrew/services/PluginLoader"',
                'sudo chown root:root "$HOME/homebrew/services" "$HOME/homebrew/plugins"',
                'if [ ! -f /etc/systemd/system/plugin_loader.service ]; then',
                '  sudo tee /etc/systemd/system/plugin_loader.service >/dev/null <<EOF',
                '[Unit]',
                'Description=SteamDeck Plugin Loader',
                'After=network-online.target',
                'Wants=network-online.target',
                '',
                '[Service]',
                'Type=simple',
                'User=root',
                'Restart=always',
                'ExecStart=$HOME/homebrew/services/PluginLoader',
                'WorkingDirectory=$HOME/homebrew/services',
                'KillSignal=SIGINT',
                'Environment=UNPRIVILEGED_PATH=$HOME/homebrew',
                'Environment=PRIVILEGED_PATH=$HOME/homebrew',
                'Environment=LOG_LEVEL=INFO',
                'Environment=DECKY_USER=$U',
                'Environment=DECKY_USER_HOME=$HOME',
                '',
                '[Install]',
                'WantedBy=multi-user.target',
                'EOF',
                'fi',
                'sudo systemctl daemon-reload',
                'sudo systemctl enable --now plugin_loader.service',
            ]
        elif plan.get("ensure_decky_service"):
            root_lines += [
                'echo "--- Enabling Decky Loader (plugin_loader.service) ---"',
                'sudo systemctl enable --now plugin_loader.service',
            ]

        for cdir in plan.get("remove_conflict_plugins") or []:
            if not re.fullmatch(r"[A-Za-z0-9._ -]+", cdir):
                continue
            q_cdir = shlex.quote(cdir)
            root_lines += [
                f'echo "--- Backing up & removing conflicting plugin: {cdir} ---"',
                f'if [ -d "$HOME/homebrew/plugins/"{q_cdir} ]; then',
                f'  sudo cp -a "$HOME/homebrew/plugins/"{q_cdir} "$BAK/"{shlex.quote(cdir + "-removed")}',
                f'  sudo rm -rf "$HOME/homebrew/plugins/"{q_cdir}',
                'fi',
            ]

        if plan.get("install_mako_version"):
            root_lines += _bash_mako_root_block(plan["install_mako_version"])

        if plan.get("install_helix_mgr_version"):
            root_lines += _bash_helix_root_block(plan["install_helix_mgr_version"])

        if plan.get("configure_sysctl") or plan.get("enable_lavd"):
            root_lines += _bash_sysctl_root_block(
                configure_sysctl=bool(plan.get("configure_sysctl")),
                enable_lavd=bool(plan.get("enable_lavd")),
            )

        if plan.get("restart_decky"):
            root_lines += _bash_decky_restart_root_block()

        root_lines += [
            'rm -rf "$STAGE/downloads" "$STAGE/Mako" "$STAGE/HelixSR-Manager" "$STAGE/helix_tmp" "$STAGE/mako_tmp"',
            'echo "STEAMOS_TUNE_ROOT_SETUP_OK"',
        ]

        lines += [
            "cat > \"$WORK/setup_root.sh\" <<'ROOTEOF'",
            *root_lines,
            "ROOTEOF",
            'chmod +x "$WORK/setup_root.sh"',
        ]
    else:
        lines += [
            'rm -f "$WORK/setup_root.sh"',
            'rm -rf "$STAGE/downloads" "$STAGE/Mako" "$STAGE/HelixSR-Manager" "$STAGE/helix_tmp" "$STAGE/mako_tmp"',
        ]

    lines.append('echo "STEAMOS_TUNE_USER_SETUP_OK"')
    return "\n".join(lines) + "\n"


def run_setup(
    host: str,
    key: str | None,
    known_hosts: str | None,
    port: int | None,
    timeout: int,
    data: dict[str, Any],
    hw: HardwareProfile,
    upstream: dict[str, dict[str, str]],
    only: str | None = None,
    remove_conflicts: bool = False,
    set_default_proton: bool = False,
    dry_run: bool = False,
    skip_root: bool = False,
    batch_mode: bool = False,
    as_json: bool = False,
) -> int:
    """Plan and execute turnkey idempotent setup over SSH."""
    plan = build_setup_plan(
        data=data,
        hw=hw,
        upstream=upstream,
        only=only,
        remove_conflicts=remove_conflicts,
        set_default_proton=set_default_proton,
    )

    if as_json and dry_run:
        print(json.dumps({"host": host, "command": "setup", "dry_run": True, "plan": plan}, indent=2))
        return 0

    print(f"=== steamos-tune :: Turnkey Setup Plan ({hw.display_name}) ===")
    if plan["already_configured"]:
        print("Already configured (idempotent skip):")
        for item in plan["already_configured"]:
            print(f"  [OK] {item}")

    print("User-space steps (no sudo):")
    if plan["user_steps"]:
        for s in plan["user_steps"]:
            print(f"  - {s}")
    else:
        print("  - (none)")

    if plan["root_steps"]:
        print("Root steps (via interactive `ssh -t` + `~/.local/share/steamos-tune/setup_root.sh`):")
        for s in plan["root_steps"]:
            print(f"  - {s}")
    else:
        print("Root steps: none (no sudo required)")

    if dry_run:
        print("\n[DRY-RUN] No changes were made on the remote device.")
        return 0

    if not plan["user_steps"] and not plan["root_steps"]:
        print("\nAll selected components are already configured. Nothing to do!")
        return 0

    user_script = _build_setup_user_script(plan)
    cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, interactive_tty=False, batch_mode=batch_mode)
    cmd += ["--", host, "tr -d '\\r' | bash -s"]
    print("\nRunning user-space setup over SSH...")
    proc = subprocess.run(cmd, input=user_script.encode("utf-8"))
    if proc.returncode != 0:
        print(f"User-space setup failed (exit {proc.returncode}).", file=sys.stderr)
        return proc.returncode

    if not plan["root_steps"]:
        print("\nTurnkey setup completed cleanly (no sudo/root changes required)!")
        print("\n" + format_live_verify_reminder(host))
        return 0

    if skip_root:
        print("\n[--no-root] Skipped root step. Run manually on the device anytime:")
        print("  bash ~/.local/share/steamos-tune/setup_root.sh")
        print("\n" + format_live_verify_reminder(host))
        return 0

    print("\nRunning root setup via interactive SSH (enter your Deck sudo password when prompted)...")
    root_cmd = _ssh_base_cmd(host, key, known_hosts, port, timeout, interactive_tty=True, batch_mode=False)
    root_cmd += ["--", host, "bash ~/.local/share/steamos-tune/setup_root.sh"]
    rproc = subprocess.run(root_cmd)
    if rproc.returncode != 0:
        print(f"Root setup script exited with code {rproc.returncode}.", file=sys.stderr)
        return rproc.returncode

    print("\nTurnkey setup completed cleanly!")
    print("\n" + format_live_verify_reminder(host))
    return 0
