# steamos-doctor

A fast, zero-dependency remote diagnostic and performance auditor for **Steam Deck (LCD & OLED)**, **SteamOS / Bazzite handhelds** (ROG Ally, Legion Go, Ayaneo, GPD, Claw), and **Linux gaming rigs** over SSH.

Built with Python 3.9+ standard library only — no `pip install` required, no agent installed on the target device, and **100% read-only**. Works natively on **Linux, macOS, WSL, and Windows**.

## What It Checks
- **Hardware-Aware Profiling (`steamos_doctor/hardware.py`):** Dynamically probes DMI (`product_name`, `product_family`, `chassis_type`), GPU PCI vendor/device ID, DRM render node, and connected panel resolution + EDID refresh rate (`eDP-*` prioritized over docked displays). Adapts audit thresholds and benchmark targets automatically for Steam Deck OLED (`1280×800@90Hz`), Steam Deck LCD (`1280×800@60Hz`), third-party handhelds, Linux laptops, and desktops.
- **OS, Kernel & Scheduler Tuning:** SteamOS/Linux version, kernel, Mesa RADV driver, `sched_ext` (`scx_lavd`), CPU boost state, `/dev/ntsync` readiness, storage/RAM/zram, and VM sysctls (`vm.swappiness`, `vm.compaction_proactiveness`, `vm.page_lock_unfairness` — catches SteamOS A/B updates wiping `/etc/sysctl.d/`).
- **MAKO 3-Layer Stack:** Verifies MAKO Decky plugin vs native Renderer vs Flatpak Vulkan layer (`org.freedesktop.Platform.VulkanLayer.makorender`), pre-compiled MAKO FG shaders, `mako-vrr-lease`, `mako-cli validate`, and per-game profile tuning (`mako_fg_mode`, `flow_scale`, `anti_lag`, `fg_motion_boost`), plus optional live GPU micro-benchmarking (`--bench-mako`).
- **HelixSR / OptiScaler:** Scans all Steam libraries (`libraryfolders.vdf` + removable media) and Heroic for `OptiScaler.ini` and catches updates that reset `Dx12Upscaler` away from `ffx` or `[FSR] UpscalerIndex` away from `0`.
- **Proton, NTSYNC & Heroic:** Checks Steam global compatibility tool, installed GE-Proton versions, Heroic Proton/logging/wrapper configs, and leftover `-benchmark` flags.
- **Decky Loader & Launch Options:** Checks `plugin_loader.service`, flags redundant/conflicting plugins (e.g. MAKO + LSFG-VK or HelixSR Manager + Decky OptiScaler), and catches stale wrappers in `localconfig.vdf`.
- **Game Graphics Config Health:** Spots common FPS traps (e.g. RDR2 `asyncComputeEnabled=false` on AMD, Witcher 3 RT on handhelds, Sekiro `HIGH` SSAO/Shadows, double Frame Gen with MAKO).
- **Upstream Release Check (`--check-updates`):** Concurrently checks latest GitHub releases for MAKO, Decky Loader, GE-Proton, HelixSR Manager, and Heroic.

## Prerequisites
1. **Python 3.9+** and **OpenSSH (`ssh`)** on your Linux, macOS, WSL, or Windows machine.
2. **SSH enabled on your Steam Deck / handheld** (Desktop Mode Konsole):
   ```bash
   passwd                     # set a password for your user if not already set
   sudo systemctl enable --now sshd
   ```
   *(Optional: copy your SSH public key with `ssh-copy-id deck@steamdeck.local` for passwordless checks.)*

## Usage

### Linux / macOS / WSL
```bash
# Run directly with the POSIX launcher (symlink-safe for ~/.local/bin)
./steamos-doctor deck@steamdeck.local --check-updates

# With a custom SSH key + live MAKO FG GPU micro-benchmark
./steamos-doctor deck@192.168.0.228 -i ~/.ssh/deck_ed25519 --check-updates --bench-mako

# Export Markdown or JSON report
./steamos-doctor deck@steamdeck.local --check-updates --markdown -o report.md
./steamos-doctor deck@steamdeck.local --json -o report.json

# Preview or apply all needed updates automatically (backup-first, interactive sudo only when needed)
./steamos-doctor deck@steamdeck.local --apply-updates --dry-run
./steamos-doctor deck@steamdeck.local --apply-updates

# Optional: install globally on PATH via pipx / pip
pipx install .
steamos-doctor deck@steamdeck.local --check-updates
```

### Windows (PowerShell)
```powershell
.\steamos-doctor.ps1 deck@steamdeck.local -i C:\path\to\deck_ed25519 --check-updates
# or directly:
python -m steamos_doctor deck@192.168.0.228 --check-updates
```

### Environment Variables
| Variable | Purpose |
| --- | --- |
| `DECK_HOST` | Default SSH target (e.g. `deck@steamdeck.local` or `deck@192.168.0.228`) |
| `DECK_KEY` | Default SSH private key path |
| `DECK_KNOWN_HOSTS` | Optional custom `known_hosts` path |
| `NO_COLOR` | Disable ANSI terminal colors when set |

## Exit Codes
- `0` — Healthy (only `OK`, `INFO`, or `WARN` findings)
- `1` — At least one `ACTION` item found (e.g. version mismatch, dead Decky service, conflicting FG wrappers, or upstream update available)
- `2` — SSH connection or collection error

## Documentation & Demo
- **[SteamOS & Handheld Performance Stack Guide (`docs/STACK_GUIDE.md`)](./docs/STACK_GUIDE.md):** Clean technical reference covering **MAKO** (3-layer architecture, FG V1.33, Spectral Edge v2, Motion Boost, Anti-Lag), **HelixSR / HLX FSR 4 Lite** (`OptiScaler.ini`), **Kernel NTSYNC + `GE-Proton11+`**, **`scx_lavd`**, and **VM sysctl** tuning with real Steam Deck OLED benchmarks.
- **[HyperFrames Demo (demo/)](./demo):** 1920�1080 animated showcase built with [heygen-com/hyperframes](https://github.com/heygen-com/hyperframes).

![steamos-doctor HyperFrames demo preview](./demo/out/snapshots/contact-sheet.jpg)

## License
MIT
