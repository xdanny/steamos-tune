---
name: steamos-tune
description: >-
  End-to-end runbook for bootstrapping, auditing, updating, cleaning, preset-optimizing, live
  in-game testing, and A/B benchmarking a Steam Deck (LCD or OLED) or SteamOS/Bazzite
  handheld over SSH. Use whenever the user asks to set up or optimize Steam Deck or
  SteamOS handheld performance, run steamos-tune audit/setup/optimize/update/live/clean
  workflows, reclaim Deck storage safely, optimize AAA games to a performance/balanced/quality/battery goal, install
  or troubleshoot Decky Loader plugins (MAKO and HelixSR Manager), configure HLX FSR 4
  Lite / OptiScaler, tune SteamOS kernel/sysctl/Proton/NTSYNC, or remotely launch and
  verify games in Gaming Mode.
---

# Steam Deck & SteamOS Remote Optimization Runbook

Follow this measurement-driven workflow whenever working on a Steam Deck (LCD or OLED) or SteamOS/Bazzite handheld over SSH.

## 1. SSH Access & Remote Scripting Safety

- **Line endings & PowerShell quoting:** When piping bash scripts from Windows PowerShell, use single-quoted here-strings (`@' ... '@`) so `$HOME` / `$XDG_CONFIG_HOME` expand on the remote Deck instead of locally, and strip `\r` (`tr -d '\r' | bash -s`). Use `BatchMode=yes` and `ConnectTimeout=10` for non-interactive SSH calls.
- **No recursive globs in Wine prefixes:** Never run `glob(..., recursive=True)` or symlink-following `find -L` inside `compatdata/<appid>/` because `pfx/dosdevices/z:` symlinks to `/`. Always target explicit `pfx/drive_c/...` paths or `find -P` with bounded `-maxdepth` and `-name Prefixes -prune`.
- **Steam VDF & Wine registry safety:**
  - Before editing `localconfig.vdf` or `config.vdf`, stop Steam cleanly (`steam -shutdown`) and confirm `pgrep -x steam` stays empty (in Game Mode, `gamescope-session` may respawn Steam automatically -- switch to Desktop Mode if Steam restarts immediately).
  - Before editing any game's `pfx/user.reg`, ensure the game and `wineserver` are stopped (otherwise Wine overwrites registry edits on exit) and preserve `dword:00000000` 8-digit hex formatting.
- **Back up before every edit:** Save backups under `~/.local/share/steamos-tune/backups/<backup-id>/` before modifying `conf.toml`, `OptiScaler.ini`, `localconfig.vdf`, `config.vdf`, or game settings.
- **Sudo tasks (never ask for passwords in chat):** Stage an auditable root script on the device (e.g. `~/.local/share/steamos-tune/setup_root.sh` or `update_root.sh`) and run it via interactive `ssh -t` only when root-owned work is actually needed so the user types their `sudo` password directly in their own terminal.

## 2. Turnkey CLI Workflows (`steamos-tune`)

Run the zero-dependency CLI from the repo root ([`./steamos-tune`](../../../steamos-tune), package [`steamos_tune/`](../../../steamos_tune/cli.py)) using `uv`:

```bash
# Instant run via uv (no clone needed) or from repository root
uvx --from git+https://github.com/xdanny/steamos-tune steamos-tune audit <deck@host> -i <key> --check-updates
uv run steamos-tune audit <deck@host> -i <key> --check-updates                          # read-only baseline
uv run steamos-tune setup <deck@host> -i <key> --dry-run                                # preview fresh-device bootstrap
uv run steamos-tune setup <deck@host> -i <key> --set-default-proton                     # install Decky + MAKO + HelixSR + GE-Proton + sysctl
uv run steamos-tune optimize <deck@host> -i <key> --preset balanced --dry-run           # preview preset tuning (performance|balanced|quality|battery)
uv run steamos-tune optimize <deck@host> -i <key> --preset balanced [--game <filter>]   # apply tuning (supports --list-backups / --rollback <id>)
uv run steamos-tune live <deck@host> -i <key> --sample 4                                # live mid-game HUD (NTSYNC/MAKO/FSR4/clocks/hogs/verdict)
uv run steamos-tune clean <deck@host> -i <key>                                          # dry-run storage audit (add --apply to reclaim; zero save-data risk)
uv run steamos-tune clean <deck@host> -i <key> --apply --only trash,protons,flatpak,caches,orphans
uv run steamos-tune update <deck@host> -i <key> --dry-run                               # preview incremental updates

# Install globally on PATH with uv, or run the POSIX launcher directly
uv tool install .
./steamos-tune audit <deck@host> -i <key> --check-updates
```

```powershell
# Windows (PowerShell)
uv run steamos-tune audit <deck@host> -i <key> --check-updates
.\steamos-tune.ps1 optimize <deck@host> -i <key> --preset balanced --dry-run
.\steamos-tune.ps1 live <deck@host> -i <key> --sample 4
.\steamos-tune.ps1 clean <deck@host> -i <key>
```

- Useful flags: `--preset {performance,balanced,quality,battery}`, `--game <filter>`, `--sample <0-30>` (on `live`), `--apply` (required to delete on `clean`), `--bench-mako`, `--markdown -o report.md`, `--json`, `--known-hosts`, `--no-root`, `--only <components>`, `--remove-conflicts`, `--set-default-proton`, `--rollback <backup-id>`, or env vars `DECK_HOST` / `DECK_KEY` / `DECK_KNOWN_HOSTS`.
- **Safe storage cleanup (`clean`):** Dry-run by default (strictly user-space, no `sudo`, never touches `compatdata/` save games). Protects all Steam/Heroic-referenced Protons + newest `GE-Proton` (`GE-Proton-latest`), skips `steamapps/downloading/` while Steam is running, protects `shadercache/` for installed `appmanifest_*.acf` and `shortcuts.vdf` non-Steam AppIDs, and rejects symlink escapes outside `$HOME`.
- **Exit codes:** `0` = healthy (`OK`/`INFO`/`WARN` only), `1` = at least one `ACTION` item found (not a crash!), `2` = SSH or collector error.
- Review `ACTION` and `WARN` findings first: wiped `/etc/sysctl.d/` after SteamOS A/B updates, GPU/MCE faults, hidden Gamescope/MangoHud FPS caps, MAKO 3-layer version drift, HelixSR `OptiScaler.ini` resets (`Dx12Upscaler=dlss`), dead `plugin_loader.service`, or leftover `-benchmark` flags.

## 3. Goal-Driven Game & MAKO Optimization (`--preset` & `--game`)

Always ask or infer the user's actual priority before tuning their library, then pass `--preset` (and optionally `--game`) to `steamos-tune optimize` so **all** installed games match what they want:

| `--preset` | User Goal | MAKO FG Profile | Game Upscaling & Detail Target |
| --- | --- | --- | --- |
| `performance` | Max FPS / 80-90 FPS smoothness in heavy AAA titles | `balanced @ flow_scale=0.7`, `anti_lag=true` | Performance upscaling (`FSR4=Performance (idx 4)`, Witcher 3 `FSR2Quality=3`, GoW `DLSSQuality=Performance`, Oblivion `sg.ResolutionQuality=50`, GTA V `fsr3Quality=3`), low shadows/SSR |
| `balanced` *(default)* | Live-verified Steam Deck OLED sweet spot | `balanced @ flow_scale=0.8`, `anti_lag=true` | Balanced upscaling (`FSR4=Balanced (idx 3)`, Witcher 3 `FSR2Quality=2` + 8x AF, GoW `DLSSQuality=Balanced`, Ghost of Tsushima `AntilagMode=0` + `TextureQuality=2` + 8x AF, Oblivion `sg.ResolutionQuality=50` + `TextureQuality=2`, GTA V `TextureQuality=1` + 8x AF, RDR2 `waterReflectionSSR=false` + 8x AF) |
| `quality` | Sharper image & higher detail | `balanced @ flow_scale=0.85`, `anti_lag=true` | Quality upscaling (`FSR4=Quality (idx 2)` + Medium shadows/LOD + 16x AF, Witcher 3 `FSR2Quality=1`, GoW `DLSSQuality=Quality` + Original shadows, Oblivion `sg.ResolutionQuality=65` + `ViewDistanceQuality=2`, GTA V `TextureQuality=2` + 16x AF) |
| `battery` | Cool, quiet native play & longer battery life | Native (`frame_generation_enabled=false`) | Balanced upscaling + handheld-friendly low shadows/volumetrics while keeping V-Sync/in-game FG/anti-lag/log hygiene fixes clean |

- Filter specific titles anytime with `--game <filter>` (repeatable or comma-separated case-insensitive substrings, e.g. `--game cyberpunk` or `--game rdr2,witcher3,gow,tsushima,oblivion,gtav,sekiro`).
- Supported targets for `--only`: `mako-profiles,games,launch-options,heroic,optiscaler-logs`.
- Every run creates a full snapshot under `~/.local/share/steamos-tune/backups/<backup-id>/` restorable with `optimize --rollback <backup-id|latest>`.

## 4. Mandatory Live In-Game Testing Rule

**NEVER assume config edits worked on disk alone.** Games, launchers, Proton prefixes, and Gamescope can silently reset settings, fail to map proxy DLLs, or enforce hidden frame caps. After ANY `setup` or `optimize` pass:

1. **Launch each tuned game live in Game Mode** on the Deck / handheld.
2. **Run `steamos-tune live <deck@host> --sample 4` mid-game** and verify ALL of the following:
   - **`/dev/ntsync` active:** Open `/dev/ntsync` fd confirmed on the game PID.
   - **MAKO FG active:** MAKO runtime-state JSON (resolved via Flatpak `NSpid` + `process_start_ticks` when needed) reports `frame_generation_active=true` (or disabled as intended on `--preset battery`) with the expected `effective_flow_scale` and no errors.
   - **HLX FSR 4 Lite / OptiScaler mapped:** Proxy DLL (`dxgi.dll`/`winmm.dll`) and HLX FSR 4 modules appear in `/proc/<pid>/maps` (and `OptiScaler.log` if temporarily enabled).
   - **No hidden FPS cap & healthy bottleneck verdict:** Gamescope `GAMESCOPE_FPS_LIMIT`, in-game caps, and GPU/CPU clocks match the expected target (`GPU-BOUND` / `BALANCED` rather than `CAP-LIMITED`).
   - **Steam Performance Overlay (`mangoapp`) OFF:** Confirm `mangoapp` is not burning CPU (~6-15% overhead on 15 W APUs); use **MAKO's built-in overlay** to read both real and generated FPS cleanly.
3. **Run built-in A/B benchmarks where available** (Cyberpunk 2077, Red Dead Redemption 2) after cold shader warm-up to prove real avg FPS and 1% low gains before signing off.

## 5. Remote Gaming Mode Automation Playbook

Battle-tested recipes for launching, driving, screenshotting, and verifying games remotely over SSH in Gaming Mode without dropping sessions:

- **Launch Steam games reliably (NEVER bare `nohup ... &` over SSH, which drops on disconnect!):**
  ```bash
  systemd-run --user --collect /usr/bin/steam -ifrunning 'steam://rungameid/<appid>'
  # The Witcher 3 (skip REDlauncher cleanly):
  systemd-run --user --collect /usr/bin/steam -ifrunning 'steam://run/292030//--launcher-skip/'
  ```
- **Prevent screensaver / idle sleep during remote test runs:**
  ```bash
  systemd-inhibit --what=idle --who=steamos-tune --why="live test" sleep 300 &
  DISPLAY=:0 xdotool mousemove_relative -- 2 0
  ```
- **Inspect live Gamescope state & capture screenshots:**
  ```bash
  DISPLAY=:0 xprop -root GAMESCOPE_FOCUSED_APP GAMESCOPE_FPS_LIMIT GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK
  # Async screenshot flush -- always wait ~1.3s before reading/copying the PNG!
  WAYLAND_DISPLAY=gamescope-0 gamescopectl screenshot /tmp/deck-shot.png && sleep 1.3
  ```
- **Local Steam CEF & Decky Loader RPC probes (`127.0.0.1` only -- never print/log auth tokens!):**
  - Steam CEF debug targets: `curl -sf http://127.0.0.1:8080/json/list` (`SharedJSContext` exposes `settingsStore` for live Steam QAM/overlay inspection).
  - Decky Loader WebSocket RPC auth token endpoint: `http://127.0.0.1:1337/auth/token` (keep tokens strictly in-process; never return or echo them in logs/JSON).
- **Critical per-game & runtime gotchas:**
  - **Cyberpunk 2077 `UserSettings.json`:** Dynamic `FSR4` option requires updating **BOTH** `value` AND `index` together (`Quality` = `2`, `Balanced` = `3`, `Performance` = `4`), otherwise the game ignores or reverts the preset.
  - **OptiScaler `LogLevel`:** Scale is `0=Trace .. 4=Error`. Keep `LogToFile=false` and `LogLevel=3` (Warn/Error) for normal play to prevent multi-MB log I/O overhead; only flip `LogToFile=true` briefly when debugging DLL load.
  - **Heroic `GamesConfig/*.json` typo:** Heroic spells environment variables as **`enviromentOptions`** (missing the `n`) -- preserve that exact key name when reading or editing Heroic game configs!
  - **Flatpak PID namespaces (`NSpid`):** Games launched via Heroic Flatpak write their container-local PID into MAKO runtime-state filenames; match host `/proc/<pid>/status` `NSpid` entries + `process_start_ticks` (as `steamos-tune live` does automatically) instead of matching raw host PIDs.

## 6. Decky Loader & Plugin Upgrades

- **Ownership:** `~/homebrew/plugins/<Plugin>` (e.g. `/home/deck/homebrew/plugins/Mako`) and its `plugin.json` are `root:root`; inner files are `deck:deck`. Updating plugins requires `sudo` + `sudo systemctl restart plugin_loader.service`.
- **Avoid conflicting layers:** Never run Decky LSFG-VK alongside MAKO, or Decky OptiScaler alongside HelixSR Manager. Never stack `~/lsfg` with `mako-run` in launch options.
- **MAKO 3-layer upgrade order (do not invert!):**
  1. Download `MAKO-Decky-vX.Y.Z.zip` from `eugeniosegala/MAKO` releases (bundles native Renderer + Flatpak extensions) and extract to a staging folder.
  2. **Either** (a) deploy `/home/deck/homebrew/plugins/Mako` via `sudo` + restart `plugin_loader.service` **first**, then run **Install MAKO Renderer** & **Flatpak Setup -> Update**; **or** (b) run `InstallationService().install()` and `FlatpakService().refresh_installed_extensions()` explicitly with `PYTHONPATH` pointing to the **newly staged** `Mako/py_modules` before deploying the plugin via `sudo`. *(Never invoke `InstallationService().install()` from the old plugin directory!)*
  3. Pre-compile MAKO FG GPU shaders: `~/.local/share/mako-render/bin/mako-cli prepare-mako-fg` (eliminates first-launch hitches).
  4. Verify `~/.local/bin/mako-run` wrapper format matches the new plugin, run `mako-cli validate` and `mako-cli launch-profile -- <Game.exe>`, check `~/homebrew/logs/Mako/*.log` for clean load, and confirm `mako-vrr-lease --watch-flatpak` is running.

## 7. OS, Kernel, Proton & NTSYNC Tuning

- **VM sysctl (`/etc/sysctl.d/99-gaming.conf` -- no `steamos-readonly disable` needed):**
  ```ini
  vm.swappiness=10
  vm.compaction_proactiveness=0
  vm.page_lock_unfairness=1
  ```
  Apply & verify: `sudo sysctl --system && sysctl vm.swappiness vm.compaction_proactiveness vm.page_lock_unfairness`.
- **CPU scheduler & boost:** Keep `scx_lavd` enabled (`steamosctl get-cpu-scheduler`; SteamOS 3.9+ runs `scx_lavd` natively via `scx.service`). Keep CPU Boost enabled globally unless a specific game benchmark proves otherwise.
- **Proton & `/dev/ntsync`:**
  - On Kernel 6.14+ / SteamOS 3.9+ with `/dev/ntsync`, prefer latest **`GE-Proton11+`** (`WINENTSYNC=1` default) over older `WINEFSYNC`-only builds -- on 15 W shared-TDP Steam Decks, lower CPU sync overhead shifts watts straight to GPU clocks (measured +159 MHz GPU clock, +4.6% avg FPS, +8.4% 1% lows in Cyberpunk 2077). Do not leave `PROTON_NO_NTSYNC=1` set.
  - On older SteamOS (<3.9 without `/dev/ntsync`), fall back to `WINEFSYNC=1` and `steamos-session-select` if `steamosctl` is unavailable.
- **Heroic Flatpak sandbox trap:** Heroic runs inside Flatpak and cannot follow symlinks outside its sandbox mounts (e.g. `~/.local/share/Steam/compatibilitytools.d`). Stop Heroic/games, remove stale `GE-Proton-latest`, **copy** (`cp -aL`) the new `GE-Proton` directly into `~/.var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton/GE-Proton-latest`, and verify inside the sandbox:
  `flatpak run --command=sh com.heroicgameslauncher.hgl -c 'cat "$XDG_CONFIG_HOME/heroic/tools/proton/GE-Proton-latest/version"'`.
- **Flatpak Mesa & logging:** Update both `--user` and `--system` Flatpaks so Heroic receives the latest `org.freedesktop.Platform.GL.default` Mesa RADV. Disable Heroic `verboseLogs` per game.

## 8. Per-Game Safety & A/B Benchmarking Methodology

See [references/game-and-mako-tuning.md](./references/game-and-mako-tuning.md) for MAKO GPU benchmarks, HelixSR keys, and per-game config paths.
- **Anti-cheat safety:** Never inject OptiScaler/HelixSR DLLs into online anti-cheat games (GameGuard, EAC, BattlEye).
- **Display-aware MAKO targets:** Steam Deck **OLED (90 Hz)** pairs naturally with Adaptive 90 Hz (45->90 or 30->60 FPS); **LCD (60 Hz)** targets 60 Hz (30->60 FPS). Avoid conflicting Steam QAM frame caps with MAKO pacing.
- **In-game hygiene:** Disable in-game Frame Generation (never double-FG with MAKO), double V-Sync, Motion Blur, and Film Grain (noise degrades MAKO FG optical flow). Detect BOM-less **UTF-16LE** XML configs (e.g. FromSoftware `GraphicsConfig.xml`) via `\x00` bytes and preserve encoding on write.
- **A/B benchmark rules:**
  1. **Always benchmark in Game Mode** (`steamosctl switch-to-game-mode`) under real Gamescope, keeping AC/battery power and Steam QAM TDP/frame-cap settings identical across runs, with Steam Performance Overlay (`mangoapp`) OFF.
  2. **Discard cold shader-cache runs:** Warm shaders once after any SteamOS, Mesa, Proton, or MAKO upgrade before recording A/B numbers.
  3. **Change one variable at a time** (Proton, `--preset`, MAKO FG mode, flow scale, Anti-Lag, CPU boost, or graphics setting).
  4. **Capture full telemetry dynamically:** Use `steamos-tune live <host> --sample 4` mid-run plus built-in benchmark CSVs (Cyberpunk 2077, RDR2). Discover sensors dynamically (`grep -l '^amdgpu$' /sys/class/hwmon/hwmon*/name`) and check `journalctl -k --since "<start>"` for `amdgpu` faults.
  5. **Clean up & re-verify:** Remove temporary `-benchmark` / `--launcher-skip` flags and re-run `steamos-tune audit <deck@host> --check-updates` to confirm **`0 ACTION`**.
