# steamos-doctor

[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-2ea043?style=flat-square)](#quick-start)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776ab?style=flat-square)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20WSL%20%7C%20Windows-555?style=flat-square)](#quick-start)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](./LICENSE)

Zero-dependency SSH diagnostic and performance stack auditor for **Steam Deck (LCD & OLED)**, **SteamOS / Bazzite handhelds** (ROG Ally, Legion Go, Ayaneo, GPD, Claw), and **Linux gaming rigs**.

Built strictly on the Python 3.9+ standard library + OpenSSH -- no `pip install`, no agent installed on the target device, and **read-only by default**.

<p align="center">
  <img src="./demo/out/steamos-doctor-demo.webp" alt="steamos-doctor Steam Deck OLED terminal demo" width="900" />
  <br />
  <a href="./demo/out/steamos-doctor-demo.mp4">Watch full 1080p MP4 (3.6 MB)</a> &middot; <a href="./demo/out/steamos-doctor-demo.gif">GIF</a> &middot; <a href="./docs/STACK_GUIDE.md">SteamOS Performance Stack Guide</a>
</p>

## Quick Start

Enable SSH on your Steam Deck / handheld once (Desktop Mode Konsole):

```bash
passwd && sudo systemctl enable --now sshd
```

### Linux / macOS / WSL

```bash
# Audit over SSH + check latest GitHub releases (read-only)
./steamos-doctor deck@steamdeck.local --check-updates

# Custom SSH key + live MAKO FG GPU micro-benchmark at native panel resolution
./steamos-doctor deck@192.168.0.228 -i ~/.ssh/deck_ed25519 --check-updates --bench-mako

# Export Markdown or JSON reports (ANSI stripped automatically)
./steamos-doctor deck@steamdeck.local --check-updates --markdown -o report.md
./steamos-doctor deck@steamdeck.local --json -o report.json

# Optional: install globally on PATH
pipx install .
```

### Windows (PowerShell)

```powershell
.\steamos-doctor.ps1 deck@steamdeck.local -i C:\path\to\deck_ed25519 --check-updates

# Or invoke via Python directly
python -m steamos_doctor deck@192.168.0.228 --check-updates
```

## Example Output

```text
=== steamos-doctor v1.0.0 :: deck@steamdeck.local ===
Hardware : Steam Deck OLED (1280x800@90Hz, BIOS F7G0112, card0) | Session: game_mode
SteamOS  : 3.9 (20261215.1000, main) | Kernel 7.2.0-valve1
Memory   : 14.5 GB RAM (11.2 GB avail) | zram 8.0 GB
Disks    : / 1.8 GB free (62.1%) | /home 312.4 GB free (64.8%)
Tuning   : sched=lavd_1.0.14 | boost=enabled | ntsync=OK
Sysctl   : swappiness=10 compaction=0 unfairness=1
Stack    : Decky v3.1.5 | MAKO 5.8.0/5.8.0 (shaders=ready) | Heroic 2.16.1 | Mesa 26.08:25.3.1
Proton   : Steam global=GE-Proton11-19 | Custom=2 Steam, 1 Heroic

Audit Findings:
  [OK    ] Scheduler: LAVD scheduler active (lavd_1.0.14).
  [OK    ] NTSYNC: Kernel /dev/ntsync is present and accessible.
  [OK    ] MAKO: MAKO Decky & Renderer synced at v5.8.0 (shaders=ready).
  [OK    ] HelixSR: All 4 OptiScaler.ini game configs verified on HLX FSR 4 Lite (`Dx12Upscaler=ffx`, `UpscalerIndex=0`).
  [OK    ] Updates: MAKO is up to date (`5.8.0`).
  [OK    ] Updates: GE-Proton is up to date (`GE-Proton11-19`).

Summary: 6 OK | 0 WARN | 0 ACTION
```

## Opt-In Updates (`--apply-updates` & `--dry-run`)

Default runs never modify the remote machine. Pass `--apply-updates` to apply needed updates safely over SSH, or preview the exact plan first with `--dry-run`:

```bash
# 1. Inspect user-space and root steps without touching the remote device
./steamos-doctor deck@steamdeck.local --apply-updates --dry-run

# 2. Apply updates and automatically run a post-update verification audit
./steamos-doctor deck@steamdeck.local --apply-updates

# 3. User-space only (stage ~/.local/share/steamos-doctor/update_root.sh without prompting for sudo)
./steamos-doctor deck@steamdeck.local --apply-updates --no-root
```

How `--apply-updates` stays safe:
- **Backup-first:** Snapshots modified configs and plugins under `~/.local/share/steamos-doctor/backups/<timestamp>/`.
- **Two-stage execution:** Runs user-space updates without `sudo` (GE-Proton SHA512 verification + Steam & Heroic sandbox copy, MAKO native Renderer + Flatpak VulkanLayer + shader pre-compilation, `OptiScaler.ini` HLX FSR 4 Lite DX12/DX11 drift repair, user Flatpaks), and only prompts for interactive `ssh -t` root execution when root-owned work is actually needed (Decky plugin installs, `/etc/sysctl.d/99-gaming.conf`, `plugin_loader.service` restart).

## What It Audits

- **Hardware-Aware Profiling (`steamos_doctor/hardware.py`):** Probes DMI, GPU PCI vendor/device ID, DRM render node, and internal panel resolution + EDID refresh rate (`eDP-*` prioritized over docked displays). Adapts thresholds automatically for Steam Deck OLED (`1280x800@90Hz`), Steam Deck LCD (`1280x800@60Hz`), third-party handhelds, Linux laptops, and desktops.
- **OS, Kernel, Scheduler & Sysctl:** SteamOS/Linux version, kernel, Mesa RADV driver, `sched_ext` (`scx_lavd`), CPU boost, `/dev/ntsync`, storage/RAM/zram, and VM sysctls (`vm.swappiness`, `vm.compaction_proactiveness`, `vm.page_lock_unfairness` -- catches SteamOS A/B updates wiping `/etc/sysctl.d/`).
- **MAKO 3-Layer Stack:** Verifies MAKO Decky plugin vs native Renderer vs Flatpak Vulkan layer (`org.freedesktop.Platform.VulkanLayer.makorender`), pre-compiled MAKO FG shaders, `mako-vrr-lease`, `mako-cli validate`, per-game profile tuning (`mako_fg_mode`, `flow_scale`, `anti_lag`, `fg_motion_boost`), and optional live GPU micro-benchmarking (`--bench-mako`).
- **HelixSR / OptiScaler:** Scans all Steam libraries (`libraryfolders.vdf` + removable media) and Heroic for `OptiScaler.ini`, flagging updates that reset `Dx12Upscaler` away from `ffx` or `[FSR] UpscalerIndex` away from `0`.
- **Proton, NTSYNC & Heroic:** Verifies Steam global compatibility tool, installed GE-Proton versions, Heroic Proton/logging/wrapper configs, and leftover `-benchmark` / `--launcher-skip` flags.
- **Decky, Launch Options & Game Configs:** Checks `plugin_loader.service`, conflicting plugins (MAKO + LSFG-VK, HelixSR Manager + Decky OptiScaler), stale `~/lsfg` wrappers, and known FPS traps (RDR2 `asyncComputeEnabled=false` on AMD, Witcher 3 RT on handhelds, Sekiro `HIGH` SSAO/Shadows, double Frame Gen with MAKO).
- **Concurrent Upstream Check (`--check-updates`):** Checks latest GitHub releases for MAKO, Decky Loader, GE-Proton, HelixSR Manager, and Heroic in parallel.

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `DECK_HOST` | Default SSH target (e.g. `deck@steamdeck.local` or `deck@192.168.0.228`) |
| `DECK_KEY` | Default SSH private key path (`-i`) |
| `DECK_KNOWN_HOSTS` | Custom SSH `known_hosts` file (`--known-hosts`) |
| `GITHUB_TOKEN` / `GH_TOKEN` | Optional GitHub token for higher `--check-updates` API rate limits |
| `NO_COLOR` | Disable ANSI terminal colors when set |

## Exit Codes

- `0` -- Healthy (`OK`, `INFO`, or `WARN` findings only)
- `1` -- One or more `ACTION` items detected (version mismatch, inactive Decky service, conflicting FG wrappers, or upstream update available)
- `2` -- SSH connection or remote collection error

## Performance Stack Guide

For a deep technical reference on the stack `steamos-doctor` audits -- **MAKO** (3-layer architecture, FG V1.33 `balanced@0.8`, Anti-Lag, Motion Boost), **HelixSR / HLX FSR 4 Lite** (`OptiScaler.ini`), **Kernel NTSYNC + `GE-Proton11+`**, **`scx_lavd`**, and **VM sysctl** tuning with Steam Deck OLED A/B benchmarks -- see **[`docs/STACK_GUIDE.md`](./docs/STACK_GUIDE.md)**.

## Agent Skill

Coding agents working in this repository can load the bundled skill and contributor guide directly:
- **[`.agents/skills/steamos-doctor/SKILL.md`](./.agents/skills/steamos-doctor/SKILL.md)** -- End-to-end Steam Deck / SteamOS SSH audit, update, optimization, and A/B benchmarking runbook (with [per-game & MAKO tuning reference](./.agents/skills/steamos-doctor/references/game-and-mako-tuning.md)).
- **[`AGENTS.md`](./AGENTS.md)** -- Module layout, `unittest` commands, safe SSH / `--dry-run` testing, Wine `dosdevices/z:` safety rules, and repo hygiene.

## License

[MIT](./LICENSE)
