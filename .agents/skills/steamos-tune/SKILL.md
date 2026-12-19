---
name: steamos-tune
description: >-
  End-to-end runbook for bootstrapping, auditing, updating, optimizing, and benchmarking
  a Steam Deck (LCD or OLED) or SteamOS/Bazzite handheld over SSH. Use whenever the user
  asks to set up or optimize a Steam Deck or SteamOS handheld, run steamos-tune
  setup/optimize/update/audit workflows, install or troubleshoot Decky Loader plugins
  (MAKO and HelixSR Manager), configure HLX FSR 4 Lite / OptiScaler, tune SteamOS
  kernel/sysctl/Proton/NTSYNC, optimize installed Steam or Heroic games, or run
  repeatable A/B game benchmarks.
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

Run the zero-dependency CLI from the repo root ([`./steamos-tune`](../../../steamos-tune), package [`steamos_tune/`](../../../steamos_tune/cli.py)):

```bash
# Instant run via uv (no clone needed) or from repository root
uvx --from git+https://github.com/xdanny/steamos-tune steamos-tune audit <deck@host> -i <key> --check-updates
uv run steamos-tune audit <deck@host> -i <key> --check-updates  # or: ./steamos-tune <deck@host>
uv run steamos-tune setup <deck@host> -i <key> --dry-run       # preview fresh-device bootstrap
uv run steamos-tune setup <deck@host> -i <key>                 # install Decky + MAKO 3-layer + HelixSR + GE-Proton + sysctl
uv run steamos-tune optimize <deck@host> -i <key> --dry-run    # preview hardware-aware MAKO & per-game tuning
uv run steamos-tune optimize <deck@host> -i <key>              # apply tuning (supports --list-backups / --rollback <id>)
uv run steamos-tune update <deck@host> -i <key> --dry-run      # preview incremental updates

# Install globally on PATH with uv, or run the POSIX launcher directly
uv tool install .
./steamos-tune audit <deck@host> -i <key> --check-updates
```

```powershell
# Windows (PowerShell)
uv run steamos-tune audit <deck@host> -i <key> --check-updates
.\steamos-tune.ps1 setup <deck@host> -i <key> --dry-run
.\steamos-tune.ps1 optimize <deck@host> -i <key> --dry-run
```

- Useful flags: `--bench-mako` (profiles MAKO FG GPU ms/frame at native resolution), `--markdown -o report.md`, `--json`, `--known-hosts`, `--no-root`, `--only <components>`, `--remove-conflicts`, `--set-default-proton`, `--rollback <backup-id>`, or env vars `DECK_HOST` / `DECK_KEY` / `DECK_KNOWN_HOSTS`.
- **Exit codes:** `0` = healthy (`OK`/`INFO`/`WARN` only), `1` = at least one `ACTION` item found (not a crash!), `2` = SSH or collector error.
- Review `ACTION` and `WARN` findings first: wiped `/etc/sysctl.d/` after SteamOS A/B updates, MAKO 3-layer version drift, HelixSR `OptiScaler.ini` resets (`Dx12Upscaler=dlss`), dead `plugin_loader.service`, or leftover `-benchmark` flags.

## 3. Decky Loader & Plugin Upgrades

- **Ownership:** `~/homebrew/plugins/<Plugin>` (e.g. `/home/deck/homebrew/plugins/Mako`) and its `plugin.json` are `root:root`; inner files are `deck:deck`. Updating plugins requires `sudo` + `sudo systemctl restart plugin_loader.service`.
- **Avoid conflicting layers:** Never run Decky LSFG-VK alongside MAKO, or Decky OptiScaler alongside HelixSR Manager. Never stack `~/lsfg` with `mako-run` in launch options.
- **MAKO 3-layer upgrade order (do not invert!):**
  1. Download `MAKO-Decky-vX.Y.Z.zip` from `eugeniosegala/MAKO` releases (bundles native Renderer + Flatpak extensions) and extract to a staging folder.
  2. **Either** (a) deploy `/home/deck/homebrew/plugins/Mako` via `sudo` + restart `plugin_loader.service` **first**, then run **Install MAKO Renderer** & **Flatpak Setup -> Update**; **or** (b) run `InstallationService().install()` and `FlatpakService().refresh_installed_extensions()` explicitly with `PYTHONPATH` pointing to the **newly staged** `Mako/py_modules` before deploying the plugin via `sudo`. *(Never invoke `InstallationService().install()` from the old plugin directory!)*
  3. Pre-compile MAKO FG GPU shaders: `~/.local/share/mako-render/bin/mako-cli prepare-mako-fg` (eliminates first-launch hitches).
  4. Verify `~/.local/bin/mako-run` wrapper format matches the new plugin, run `mako-cli validate` and `mako-cli launch-profile -- <Game.exe>`, check `~/homebrew/logs/Mako/*.log` for clean load, and confirm `mako-vrr-lease --watch-flatpak` is running.

## 4. OS, Kernel, Proton & NTSYNC Tuning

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

## 5. Optimizing Installed Games

See [references/game-and-mako-tuning.md](./references/game-and-mako-tuning.md) for MAKO GPU benchmarks, HelixSR keys, and per-game config paths.
- **Anti-cheat safety:** Never inject OptiScaler/HelixSR DLLs into online anti-cheat games (GameGuard, EAC, BattlEye).
- **Display-aware MAKO targets:** Steam Deck **OLED (90 Hz)** pairs naturally with Adaptive 90 Hz (45->90 or 30->60 FPS); **LCD (60 Hz)** targets 60 Hz (30->60 FPS). Avoid conflicting Steam QAM frame caps with MAKO pacing.
- **MAKO profile sweet spot on 15 W handhelds:** Avoid `quality @ flow_scale=1.0` (~4.1 ms/frame). Prefer `balanced @ flow_scale=0.8` (~2.8 ms/frame, -31% FG GPU cost) + `anti_lag = true`. Use `fg_motion_boost = "medium"` on heavy 3D games running <45 real FPS and `"off"` on 60-90 FPS titles. Keep Mapped Controls `"off"` by default.
- **In-game hygiene:** Disable in-game Frame Generation (never double-FG with MAKO), double V-Sync, Motion Blur, and Film Grain (noise degrades MAKO FG optical flow). Detect BOM-less **UTF-16LE** XML configs (e.g. FromSoftware `GraphicsConfig.xml`) via `\x00` bytes and preserve encoding on write.

## 6. Benchmarking & A/B Methodology

1. **Always benchmark in Game Mode** (`steamosctl switch-to-game-mode`) under real Gamescope, keeping AC/battery power and Steam QAM TDP/frame-cap settings identical across runs.
2. **Discard cold shader-cache runs:** Warm shaders once after any SteamOS, Mesa, Proton, or MAKO upgrade before recording A/B numbers.
3. **Change one variable at a time** (Proton, MAKO FG mode, flow scale, Anti-Lag, CPU boost, or graphics setting).
4. **Capture full telemetry dynamically:**
   - Built-in benchmark avg/min/max FPS + frame-time CSV (`p50`, `p95`, `p99` / 1% lows), or MangoHud CSV logging for games without a built-in benchmark.
   - Discover sensors dynamically (never hardcode `card0`/`hwmon7`): find `amdgpu` hwmon via `grep -l '^amdgpu$' /sys/class/hwmon/hwmon*/name` and log GPU clock, wattage, temp, `gpu_busy_percent`, and CPU clock every 2-4 s.
   - Verify runtime state: MAKO `~/.config/mako-render/runtime-state/*.json` (`frame_generation_active`, `effective_flow_scale`, `error`), `OptiScaler.log` (`HLX-FSR-4 loaded`, `Render Resolution`), and `journalctl -k --since "<start>"` for `amdgpu` faults.
5. **Clean up & re-verify:** Remove temporary `-benchmark` / `--launcher-skip` flags and re-run `./steamos-tune audit <deck@host> --check-updates` to confirm **`0 ACTION`**.
