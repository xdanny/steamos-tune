# steamos-tune

[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-2ea043?style=flat-square)](#quick-start-fresh-steam-deck)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776ab?style=flat-square)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20WSL%20%7C%20Windows-555?style=flat-square)](#quick-start-fresh-steam-deck)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](./LICENSE)

Run the sharpest AI upscaling (**HLX FSR 4.1.2 Lite**) and lowest-overhead Vulkan Frame Generation (**MAKO FG V1.33 "Pandora"**) on your **Steam Deck (LCD & OLED)**, **SteamOS / Bazzite handheld** (ROG Ally, Legion Go, Ayaneo, GPD, Claw), or **Linux gaming rig** -- installed, tailored to your FPS/visual/battery goal, verified live in-game, and kept tuned automatically over SSH.

Built strictly on the Python 3.9+ standard library + OpenSSH with zero external dependencies, backup-first safety, and full `--dry-run` / `--rollback` support.

<p align="center">
  <img src="./demo/out/steamos-tune-demo.webp" alt="steamos-tune Steam Deck OLED turnkey setup and optimization demo" width="900" />
  <br />
  <a href="./demo/out/steamos-tune-demo.mp4">Watch full 1080p MP4 (3.6 MB)</a> &middot; <a href="./demo/out/steamos-tune-demo.gif">GIF</a> &middot; <a href="./docs/CLI_TUTORIAL.md">Hands-On CLI Tutorial (with Screenshots)</a> &middot; <a href="./docs/STACK_GUIDE.md">SteamOS Performance Stack Guide</a>
</p>

## What This Repo Unlocks for Your Games

Getting modern upscaling, Vulkan frame generation, and kernel sync right on a 15 W handheld usually takes hours of manual Decky installs, Flatpak runtime matching, `OptiScaler.ini` edits, and sysctl fixes after every SteamOS update. **`steamos-tune` automates the entire stack over SSH:**

- **HLX FSR 4.1.2 Lite Upscaling (HelixSR + OptiScaler):** Brings modern AI upscaling to RDNA2 handhelds without FP8/Tensor cores -- delivering far cleaner temporal stability and less shimmering than built-in FSR 2/3 (`853x533 -> 1280x800` at Quality). Installs HelixSR Manager, enforces `Dx12Upscaler=ffx`, `Dx11Upscaler=ffx_12`, and `[FSR] UpscalerIndex=0` across all Steam libraries & Heroic, disables noisy `OptiScaler.log` disk spam, and automatically repairs config resets after plugin updates.
- **MAKO v5.8+ ("Pandora") Frame Generation (MAKO FG V1.33):** Installs and syncs all 3 layers of native open-weight Vulkan Frame Generation (**Decky plugin + native Renderer + Flatpak VulkanLayer** for Heroic), pre-compiles GPU shaders (`mako-cli prepare-mako-fg`) to eliminate first-launch stutters, and tunes handheld profiles to **`balanced @ 0.8`** (`4.13 ms -> 2.84 ms`, -31% FG GPU cost) with **Spectral Edge v2** (-40.8% ghost outlines), **Anti-Lag** (1-frame DXVK/VKD3D queue cap at ~0% FPS cost), and **Motion Boost** for <45 FPS camera pans.
- **Kernel NTSYNC (`GE-Proton11+`) + `scx_lavd` + VM Sysctl:** Downloads SHA512-verified `GE-Proton11+` into both Steam (`compatibilitytools.d`) and Heroic's Flatpak sandbox (`cp -aL`), moving Windows synchronization into kernel `/dev/ntsync` so a 15 W shared-TDP APU shifts saved CPU wattage straight into higher GPU clocks. Configures `scx_lavd` and `/etc/sysctl.d/99-gaming.conf` (`vm.swappiness=10`, `vm.compaction_proactiveness=0`, `vm.page_lock_unfairness=1`) and restores them automatically if a SteamOS A/B update wipes `/etc/sysctl.d/`.
- **Goal-Driven AAA Per-Game Tuning (`--preset` & `--game`) + Rollback:** Auto-detects Steam Deck OLED (`1280x800@90Hz`), Steam Deck LCD (`1280x800@60Hz`), ROG Ally, Legion Go, Ayaneo, GPD, Claw, Linux laptops, and desktops via DMI/PCI/EDID. Tunes **Cyberpunk 2077**, **Red Dead Redemption 2**, **The Witcher 3**, **God of War**, **Ghost of Tsushima** (`wineserver`-guarded), **Oblivion Remastered**, **GTA V Enhanced**, **Sekiro** (UTF-16LE safe), and **Nine Sols** to match your chosen `--preset` (`performance`, `balanced`, `quality`, or `battery`) -- disabling double Frame Gen, double V-Sync, motion blur, and film grain, with every edit backed up for instant `--rollback`.
- **Live In-Game Verification HUD (`steamos-tune live`):** Proves mid-game over SSH that `/dev/ntsync` fds, MAKO FG runtime-state (including Flatpak `NSpid` namespaces), and HLX FSR 4 DLLs are actually loaded in the running game process, reports Gamescope Hz/cap/HDR and APU clocks/power/bottleneck verdicts, and catches hidden CPU hogs like Steam Performance Overlay (`mangoapp`).

### Measured Steam Deck OLED Results

Verified A/B in Game Mode on a **15 W Steam Deck OLED (`RADV VANGOGH`, `1280x800@90Hz`)** running **Cyberpunk 2077** with **HLX FSR 4.1.2 Lite (Quality)** + **MAKO v5.8.0 FG 2x** (plus `mako-cli benchmark --profile` for FG GPU cost):

| Metric | Stock / Default | Tuned by `steamos-tune` | Delta |
| --- | ---: | ---: | ---: |
| **Cyberpunk 2077 Real Avg FPS** (`WINEFSYNC` -> `GE-Proton11-19` NTSYNC) | `40.56 FPS` | **`42.43 FPS`** | **+4.6%** |
| **Cyberpunk 2077 Displayed FPS** (~2x MAKO FG V1.33) | `~81 FPS` | **`~85 FPS`** | **+4 FPS** |
| **Cyberpunk 2077 1% Low (p99)** | `26.2 fps` | **`28.4 fps`** | **+8.4%** |
| **Avg GPU Clock (15 W shared TDP)** | `1187 MHz` | **`1346 MHz`** | **+159 MHz** |
| **MAKO FG V1.33 GPU Cost** (`quality @ 1.0` -> `balanced @ 0.8`) | `4.13 ms` | **`2.84 ms`** | **-31% GPU cost** |

## Turnkey Workflow

| Command | Purpose | Remote Changes |
| --- | --- | --- |
| `steamos-tune setup <host>` | Bootstrap a fresh or partial handheld: Decky Loader, MAKO v5.8+ 3-layer stack + shaders, HelixSR Manager + HLX FSR 4 Lite, SHA512-verified GE-Proton11+ (Steam + Heroic), `scx_lavd`, and VM sysctl | Backup-first (`--dry-run` supported) |
| `steamos-tune optimize <host>` | Tailor MAKO `conf.toml` profiles, Heroic configs, OptiScaler logs, and all supported AAA game configs to `--preset <performance\|balanced\|quality\|battery>` (optionally filtered via `--game`) | Backup-first (`--dry-run` & `--rollback`) |
| `steamos-tune live <host>` | Live Gaming/Desktop Mode telemetry HUD: Gamescope Hz/cap/HDR, active `/dev/ntsync` fd & `/proc/<pid>/maps` MAKO/FSR4 proof, Flatpak `NSpid` MAKO state, APU clocks/power, `mangoapp` CPU hog detection, Decky/CEF health & bottleneck verdict | **100% read-only** (`--sample N`) |
| `steamos-tune update <host>` | Incrementally update GE-Proton, MAKO 3-layer + shaders, HelixSR Manager, `OptiScaler.ini` drift, VM sysctl, and Flatpaks (skips `sudo` if no root changes needed) | Backup-first (`--dry-run` & `--no-root`) |
| `steamos-tune clean <host>` | Safe user-space storage & bloat cleaner (`trash`, unused `protons`, unused user `flatpak` runtimes, orphaned Steam `caches`, `~/Games/Heroic/` root `orphans`) -- never touches `compatdata/` save games | **Dry-run by default** (`--apply` required) |
| `steamos-tune audit <host>` | Fast sub-second health check across hardware, OS/kernel/sysctl, GPU/MCE faults, battery health, hidden FPS caps, MAKO 3-layer, HelixSR, Proton/NTSYNC, Heroic, game configs, and upstream releases | **100% read-only** (shorthand: `steamos-tune <host>`) |

### Optimization Presets (`--preset`)

Pick the preset that matches how you play (default: `balanced`):

| Preset | Best For | MAKO FG Profile | Game Upscaling & Detail Target |
| --- | --- | --- | --- |
| `performance` | Smooth 80-90 FPS in heavy AAA titles | `balanced @ flow_scale=0.7`, `anti_lag=true` | Performance upscaling (`FSR4=Performance`, `FSR2Quality=3`, `DLSSQuality=Performance`), low shadows/SSR |
| `balanced` *(default)* | Live-verified Steam Deck OLED sweet spot | `balanced @ flow_scale=0.8`, `anti_lag=true` | Balanced upscaling (`FSR4=Balanced`, `FSR2Quality=2`, `DLSSQuality=Balanced`), 8x AF, crisp textures |
| `quality` | Sharper image & higher draw detail | `balanced @ flow_scale=0.85`, `anti_lag=true` | Quality upscaling (`FSR4=Quality`, `FSR2Quality=1`, `DLSSQuality=Quality`), higher LOD/textures & 16x AF |
| `battery` | Cool, quiet native play & longer battery | Native (`frame_generation_enabled=false`) | Balanced upscaling + low shadows/volumetrics while keeping all V-Sync/anti-lag/log hygiene fixes active |

## Always Test Tuned Games Live

Never assume config edits worked on disk alone -- games and launchers can overwrite settings, inherit hidden Gamescope FPS caps, or fail to load proxy DLLs. **After running `steamos-tune optimize`, always test your tuned games live:**

1. Launch the tuned game in Game Mode on your Deck / handheld.
2. Run **`steamos-tune live <host> --sample 4`** from your PC while in gameplay to verify:
   - `/dev/ntsync` fds are open on the game process,
   - MAKO FG runtime-state is active (`frame_generation_active=true`, effective flow scale matches your preset),
   - HLX FSR 4 Lite / OptiScaler proxy DLL is mapped in `/proc/<pid>/maps`,
   - No hidden Gamescope or in-game FPS cap is throttling headroom, and
   - Steam's built-in Performance Overlay (`mangoapp`) is **OFF** (keep `mangoapp` off to avoid ~6-15% CPU overhead; use MAKO's built-in overlay to read both real and generated FPS).
3. For titles with built-in benchmarks (**Cyberpunk 2077**, **Red Dead Redemption 2**), run a quick A/B benchmark pass after shader warm-up to confirm real FPS and 1% low gains.

## Quick Start (Fresh Steam Deck)

### 1. Enable SSH on Your Handheld (One-Time)

Open Konsole in Desktop Mode on your Steam Deck / handheld and run:

```bash
passwd && sudo systemctl enable --now sshd
```

*(Optional: copy your SSH key with `ssh-copy-id deck@steamdeck.local` for passwordless runs.)*

### 2. Run Turnkey Setup, Optimization & Live Verification

#### Instant Run or Global Install with `uv` (Linux / macOS / WSL / Windows)

```bash
# Run directly without cloning (preview first -- no changes made)
uvx --from git+https://github.com/xdanny/steamos-tune steamos-tune setup deck@steamdeck.local --dry-run

# Or install globally on PATH via uv
uv tool install git+https://github.com/xdanny/steamos-tune
steamos-tune setup deck@steamdeck.local --set-default-proton
```

#### From a Local Clone (Linux / macOS / WSL)

```bash
git clone https://github.com/xdanny/steamos-tune.git && cd steamos-tune

# 1. Preview & bootstrap the complete stack (Decky, MAKO, HelixSR, GE-Proton, sysctl, LAVD)
./steamos-tune setup deck@steamdeck.local --dry-run
./steamos-tune setup deck@steamdeck.local --set-default-proton

# 2. Tailor MAKO profiles and all installed AAA games to your goal
./steamos-tune optimize deck@steamdeck.local --preset balanced --dry-run
./steamos-tune optimize deck@steamdeck.local --preset balanced

# Or target specific games / a different goal (performance | balanced | quality | battery)
./steamos-tune optimize deck@steamdeck.local --preset performance --game cyberpunk,rdr2

# 3. Launch a game in Game Mode and verify live in-game telemetry
./steamos-tune live deck@steamdeck.local --sample 4

# 4. Reclaim storage bloat safely (dry-run by default; pass --apply to delete)
./steamos-tune clean deck@steamdeck.local
./steamos-tune clean deck@steamdeck.local --apply --only trash,protons,flatpak,caches,orphans

# 5. Keep everything up to date or run a sub-second read-only audit anytime
./steamos-tune update deck@steamdeck.local --dry-run
./steamos-tune audit deck@steamdeck.local --check-updates --bench-mako

# Optional: run via uv or install globally from the local checkout
uv run steamos-tune audit deck@steamdeck.local --check-updates
uv tool install .
```

#### Windows (PowerShell)

```powershell
# Run via uv (works out of the box even without system Python on PATH)
uv run steamos-tune setup deck@steamdeck.local -i C:\path\to\deck_ed25519 --dry-run
uv tool install .

# Or use the Windows PowerShell launcher directly
.\steamos-tune.ps1 setup deck@steamdeck.local -i C:\path\to\deck_ed25519 --dry-run
.\steamos-tune.ps1 optimize deck@steamdeck.local -i C:\path\to\deck_ed25519 --preset balanced
.\steamos-tune.ps1 live deck@steamdeck.local -i C:\path\to\deck_ed25519 --sample 4
.\steamos-tune.ps1 clean deck@steamdeck.local -i C:\path\to\deck_ed25519
.\steamos-tune.ps1 audit deck@steamdeck.local -i C:\path\to\deck_ed25519 --check-updates
```

## Example Audit Output

```text
=== steamos-tune v1.0.0 :: deck@steamdeck.local ===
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

## Safety Guarantees & Selective Flags

Every mutating command (`setup`, `optimize`, `update`) follows strict safety rules:
- **Dry-run first:** Pass `--dry-run` to inspect the exact user-space and root plan without touching the handheld.
- **Backup-first with one-command rollback:** Every modified config or plugin is snapshotted under `~/.local/share/steamos-tune/backups/<backup-id>/`. List or restore any snapshot anytime:
  ```bash
  ./steamos-tune optimize deck@steamdeck.local --list-backups
  ./steamos-tune optimize deck@steamdeck.local --rollback <backup-id>
  ```
- **Minimal, TTY-local `sudo`:** User-space steps run without `sudo`. Root-owned work (Decky plugin install, `/etc/sysctl.d/99-gaming.conf`, `plugin_loader.service` restart) is staged to `~/.local/share/steamos-tune/` and executed via interactive `ssh -t` only when required (or skipped with `--no-root`).
- **Anti-cheat & Wine safety:** Never injects upscalers into online anti-cheat titles, refuses `user.reg` edits while `wineserver` is active, preserves BOM-less UTF-16LE XML configs (e.g. FromSoftware `GraphicsConfig.xml`), and never traverses Wine `dosdevices/z:` symlinks.
- **Zero save-data risk in `clean`:** `steamos-tune clean` is **dry-run by default** (requires `--apply` to delete), runs strictly in user-space (no `sudo`), never touches `compatdata/` save-games, protects every Steam/Heroic-referenced Proton plus the newest `GE-Proton` (`GE-Proton-latest`), skips `steamapps/downloading/` while Steam is running, protects `shadercache/` for installed games and `shortcuts.vdf` non-Steam shortcuts, and refuses symlink escapes outside `$HOME`.

```bash
# Bootstrap only specific components (comma-separated: decky,mako,helixsr,proton,sysctl)
./steamos-tune setup deck@steamdeck.local --only mako,proton,sysctl --remove-conflicts

# Optimize specific targets (mako-profiles,games,launch-options,heroic,optiscaler-logs) and games
./steamos-tune optimize deck@steamdeck.local --preset quality --only mako-profiles,games --game witcher3,gow

# Inspect or reclaim storage safely (dry-run by default; categories: trash,protons,flatpak,caches,orphans)
./steamos-tune clean deck@steamdeck.local --json
./steamos-tune clean deck@steamdeck.local --apply --only trash,protons,caches

# Live in-game telemetry snapshot or JSON output (secrets redacted)
./steamos-tune live deck@steamdeck.local --sample 4
./steamos-tune live deck@steamdeck.local --sample 0 --json

# Export Markdown or JSON audit reports (ANSI stripped automatically)
./steamos-tune audit deck@steamdeck.local --check-updates --markdown -o report.md
./steamos-tune audit deck@steamdeck.local --json -o report.json
```

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `DECK_HOST` | Default SSH target (e.g. `deck@steamdeck.local` or `deck@192.168.0.228`) |
| `DECK_KEY` | Default SSH private key path (`-i`) |
| `DECK_KNOWN_HOSTS` | Custom SSH `known_hosts` file (`--known-hosts`) |
| `GITHUB_TOKEN` / `GH_TOKEN` | Optional GitHub token for higher release-check API rate limits |
| `NO_COLOR` | Disable ANSI terminal colors when set |

## Exit Codes

- `0` -- Healthy (`OK`, `INFO`, or `WARN` findings only; or mutating/live command succeeded)
- `1` -- One or more `ACTION` items detected during `audit` (version mismatch, inactive Decky service, conflicting wrappers, or upstream update available)
- `2` -- SSH connection, validation, or remote collection error

## Guides & Tutorials

- **[`docs/CLI_TUTORIAL.md`](./docs/CLI_TUTORIAL.md)** -- Step-by-step hands-on CLI tutorial with real Steam Deck OLED screenshots covering both `steamos-tune` commands and the raw manual SSH commands underneath (SSH setup, audit, Decky/HelixSR/MAKO/GE-Proton/`scx_lavd`/sysctl install, `--preset` & `--game` optimization for all 8 AAA games, mandatory live in-game verification, MAKO FPS overlay vs `mangoapp`, safe storage cleanup, rollback, and troubleshooting).
- **[`docs/STACK_GUIDE.md`](./docs/STACK_GUIDE.md)** -- Deep technical reference on the stack `steamos-tune` builds and audits (**MAKO** 3-layer architecture & FG V1.33, **HelixSR / HLX FSR 4 Lite**, **Kernel NTSYNC + `GE-Proton11+`**, **`scx_lavd`**, and **VM sysctl** benchmarks).

## Agent Skill

Coding agents working in this repository can load the bundled skill and contributor guide directly:
- **[`.agents/skills/steamos-tune/SKILL.md`](./.agents/skills/steamos-tune/SKILL.md)** -- End-to-end Steam Deck / SteamOS SSH setup, preset-driven optimization, live in-game verification, remote Gaming Mode automation, and A/B benchmarking runbook (with [per-game & MAKO tuning reference](./.agents/skills/steamos-tune/references/game-and-mako-tuning.md)).
- **[`AGENTS.md`](./AGENTS.md)** -- Git/PR branch policy, module layout, `unittest` commands, safe SSH `--dry-run` & mandatory live in-game testing, Wine `dosdevices/z:` safety rules, and repo hygiene.

## License

[MIT](./LICENSE)
