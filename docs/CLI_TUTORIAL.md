# Steam Deck & SteamOS CLI Optimization Tutorial (Hands-On Guide)

This tutorial walks through the **entire** Steam Deck / SteamOS performance stack from a clean device to live-verified 80-90 FPS AAA gameplay - step by step, with real screenshots from a **Steam Deck OLED (`Galileo`)**.

Every section shows **both**:
1. **The `steamos-tune` CLI command** (fast, hardware-aware, dry-run previewable, backed up with `--rollback`), and
2. **The exact manual SSH / shell commands** underneath, in case you want to understand every file and do everything by hand.

> **Target stack:** **Decky Loader** + **HelixSR Manager (HLX FSR 4.1.2 Lite)** + **MAKO (FG V1.33)** + **GE-Proton11+ (Kernel `/dev/ntsync`)** + **`scx_lavd`** + **VM `sysctl`** + **per-game goal presets** + **mandatory live in-game verification**.

---

## Table of Contents

1. [Prerequisites: Enable SSH & Install `steamos-tune` with `uv`](#1-prerequisites-enable-ssh--install-steamos-tune-with-uv)
2. [Step 1: Run a Read-Only Baseline Audit](#2-step-1-run-a-read-only-baseline-audit)
3. [Step 2: Bootstrap the Modern Stack (`setup` or By Hand)](#3-step-2-bootstrap-the-modern-stack-setup-or-by-hand)
4. [Step 3: Optimize Games for Your Goal (`--preset` & `--game`)](#4-step-3-optimize-games-for-your-goal---preset----game)
5. [Step 4: Live In-Game Verification (Mandatory)](#5-step-4-live-in-game-verification-mandatory)
6. [Step 5: Reclaim Storage Safely (`clean`)](#6-step-5-reclaim-storage-safely-clean)
7. [Step 6: Keep the Stack Updated & Roll Back Anytime](#7-step-6-keep-the-stack-updated--roll-back-anytime)
8. [Troubleshooting Cheatsheet](#8-troubleshooting-cheatsheet)

---

## 1. Prerequisites: Enable SSH & Install `steamos-tune` with `uv`

### 1.1 Enable SSH once on your Steam Deck (Desktop Mode)

Switch to **Desktop Mode**, open **Konsole**, set a user password (if you haven't already), and start `sshd`:

```bash
passwd
sudo systemctl enable --now sshd
ip -4 addr show wlan0 | grep inet
```

Note your Deck's IP address (or use `steamdeck.local` if mDNS works on your network).

### 1.2 Set up passwordless SSH keys from your PC / Mac / WSL

On your main computer, generate an ED25519 key (skip if you already have `~/.ssh/id_ed25519`) and copy it to the Deck:

```bash
ssh-keygen -t ed25519 -C "steamdeck"
ssh-copy-id deck@steamdeck.local
```

Optional but super convenient - add a host alias to `~/.ssh/config`:

```sshconfig
Host deck
    HostName steamdeck.local
    User deck
    IdentityFile ~/.ssh/id_ed25519
```

Test it:

```bash
ssh deck "uname -nr"
```

### 1.3 Run `steamos-tune` with `uv` (zero system installs)

We use [`uv`](https://docs.astral.sh/uv/) everywhere - run directly with `uvx` or install permanently as a CLI tool:

```bash
# Run on demand without installing
uvx --from git+https://github.com/xdanny/steamos-tune.git steamos-tune --version

# Or install once onto your PATH
uv tool install git+https://github.com/xdanny/steamos-tune.git
steamos-tune --version
```

*(Windows PowerShell works identically with `uvx` / `uv tool install`, or you can clone the repo and run `.\steamos-tune.ps1` / `./steamos-tune` directly.)*

---

## 2. Step 1: Run a Read-Only Baseline Audit

Always start with a 100% read-only audit before changing anything. It detects your exact handheld/GPU hardware, display refresh rate, kernel/scheduler, battery health, AMDGPU/MCE stability, Decky/MAKO/HelixSR/Proton versions, hidden FPS caps, and game launch options in ~0.5 seconds over a single SSH connection.

```bash
steamos-tune audit deck@steamdeck.local
```

![steamos-tune audit baseline output](images/01-audit.png)

### How to read the output

- **Hardware & SteamOS header:** Confirms your detected panel (`1280x800@90Hz` on Deck OLED, `60Hz` on LCD, `120Hz` on ROG Ally), BIOS, active session (`game_mode` vs `desktop_mode`), and battery health (`charge_full / charge_full_design`).
- **`[OK]`:** Verified healthy.
- **`[WARN]`:** Non-fatal performance drag or hygiene issue (e.g., a saved Steam QAM `60 fps` cap that halves MAKO 2x FG, orphaned `~/Games/Heroic/OptiScaler.ini`, verbose OptiScaler disk logging, or a stale `mako-run` script).
- **`[ACTION]`:** Something actively broken or conflicting (dead `plugin_loader.service`, version mismatch between MAKO Decky plugin and Renderer, AMDGPU ring reset / MCE fault from an unstable undervolt, or a malformed launch option that will fail with exit 127).
- **Exit codes:** `0` = healthy (`OK`/`INFO`/`WARN` only), `1` = at least one `ACTION` item, `2` = SSH or collector error.

Add `--check-updates` to compare every component against upstream GitHub releases, or `--bench-mako` to time MAKO FG V1.33 GPU frame cost (`quality@1.0`, `balanced@0.8`, `balanced@0.7`):

```bash
steamos-tune audit deck@steamdeck.local --check-updates --bench-mako
```

<details>
<summary><strong>Do it by hand over SSH (manual audit commands)</strong></summary>

```bash
ssh deck '
  echo "=== Kernel & NTSYNC ==="
  uname -r; ls -l /dev/ntsync 2>/dev/null || echo "NO /dev/ntsync"

  echo "=== Scheduler & Sysctl ==="
  cat /sys/kernel/sched_ext/ops 2>/dev/null || echo "no sched_ext"
  sysctl vm.swappiness vm.compaction_proactiveness vm.page_lock_unfairness

  echo "=== Battery Health ==="
  awk "BEGIN{printf \"%.1f%%\n\", 100*$(cat /sys/class/power_supply/BAT1/charge_full)/$(cat /sys/class/power_supply/BAT1/charge_full_design)}"

  echo "=== AMDGPU / MCE Kernel Faults (current boot) ==="
  journalctl -k -b 0 --no-pager | grep -vi "command line:" | grep -iE "mce|hardware error|amdgpu.*(page fault|ring .* timeout|ring reset|device wedged|hang)" | tail -n 10

  echo "=== Decky & MAKO ==="
  systemctl is-active plugin_loader.service
  ~/.local/share/mako-render/bin/mako-cli validate 2>/dev/null || echo "mako-cli missing"
'
```

</details>

---

## 3. Step 2: Bootstrap the Modern Stack (`setup` or By Hand)

Once you've seen your baseline, preview the turnkey stack plan with `--dry-run`. `setup` is idempotent - anything already healthy is skipped cleanly.

```bash
steamos-tune setup deck@steamdeck.local --dry-run
```

![steamos-tune setup dry-run output](images/02-setup.png)

When the plan looks good, run it without `--dry-run` (or target specific components with `--only decky,mako,helixsr,proton,sysctl` - note `sysctl` covers both VM sysctl and `scx_lavd`):

```bash
steamos-tune setup deck@steamdeck.local
```

User-space components run with **zero `sudo`**. If root steps are needed (Decky Loader, root-owned plugin dirs, `/etc/sysctl.d/99-agy-gaming.conf`), `steamos-tune` stages a reviewable script at `~/.local/share/steamos-tune/setup_root.sh` and opens an interactive `ssh -t` sudo prompt.

<details>
<summary><strong>Do it by hand over SSH (manual step-by-step stack install)</strong></summary>

### A. Install Decky Loader
```bash
ssh -t deck 'curl -L https://github.com/SteamDeckHomebrew/decky-installer/releases/latest/download/install_release.sh | sh'
```

### B. Install HelixSR Manager (HLX FSR 4.1.2 Lite)
1. Download the latest `DeckyHelixSRManager` release zip from `https://github.com/PeroTuncay/DeckyHelixSRManager/releases`, extract into `~/homebrew/plugins/HelixSR-Manager`, and restart Decky (`sudo systemctl restart plugin_loader.service`).
2. In Game Mode (**`...` -> Decky -> HelixSR Manager**), install **HLX FSR 4.1.2 Lite** into your DX12 single-player games.
3. Verify each game's `OptiScaler.ini` (never touch `HelixSR-Scaler-backup/`):
   ```ini
   [Upscalers]
   Dx12Upscaler=ffx

   [FSR]
   UpscalerIndex=0

   [Log]
   LogToFile=false
   LogLevel=3
   ```
   > **Gotcha:** OptiScaler uses spdlog severity levels (`0 = Trace`, `1 = Debug`, `2 = Info`, `3 = Warning`, `4 = Error`). `LogLevel=0` enables maximum disk spam! Always use `LogToFile=false` and `LogLevel=3` (or `4`).

### C. Install MAKO (Frame Generation V1.33)
1. Download the matching `plugin-vX.Y.Z` Decky zip (into `~/homebrew/plugins/Mako`) and `render-vX.Y.Z` Renderer bundle from `https://github.com/eugeniosegala/MAKO/releases`.
2. Install the Flatpak Vulkan layer matching Heroic's runtime branch (e.g. `26.08` for Heroic v2.22+):
   ```bash
   flatpak info com.heroicgameslauncher.hgl | grep Runtime:
   # Install the matching org.freedesktop.Platform.VulkanLayer.makorender//<branch> flatpak bundle
   ```
3. Validate MAKO and pre-compile FG shaders:
   ```bash
   ~/.local/share/mako-render/bin/mako-cli validate
   ```
4. Ensure `~/.local/bin/mako-run` is regenerated after every MAKO upgrade (via MAKO Decky UI or `steamos-tune update`).

### D. Install GE-Proton11+ (Kernel `/dev/ntsync`)
1. Download the latest `GE-Proton11-*.tar.gz` from `https://github.com/GloriousEggroll/proton-ge-custom/releases` and extract to `~/.local/share/Steam/compatibilitytools.d/`:
   ```bash
   mkdir -p ~/.local/share/Steam/compatibilitytools.d
   tar -xf GE-Proton11-*.tar.gz -C ~/.local/share/Steam/compatibilitytools.d/
   ```
2. For **Heroic Flatpak**, **copy** the single newest build cleanly into a fresh `GE-Proton-latest` directory (do **not** symlink - Flatpak's sandbox cannot follow symlinks outside its mounts, and do not `cp` directly onto an existing directory or it will nest inside it):
   ```bash
   HEROIC_PROTON=~/.var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton
   LATEST=$(ls -1d ~/.local/share/Steam/compatibilitytools.d/GE-Proton11-* | sort -V | tail -n 1)
   [ -d "$LATEST" ] && mkdir -p "$HEROIC_PROTON" \
     && rm -rf "$HEROIC_PROTON/GE-Proton-latest.new" \
     && cp -aL "$LATEST" "$HEROIC_PROTON/GE-Proton-latest.new" \
     && rm -rf "$HEROIC_PROTON/GE-Proton-latest" \
     && mv "$HEROIC_PROTON/GE-Proton-latest.new" "$HEROIC_PROTON/GE-Proton-latest"
   ```
3. In Steam (**Settings -> Compatibility**), set the default Proton to your installed `GE-Proton11-*`.

### E. Enable `scx_lavd` Scheduler & Gaming VM `sysctl`
```bash
# Enable LAVD over SSH (requires user D-Bus env!)
XDG_RUNTIME_DIR=/run/user/1000 \
DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
steamosctl set-cpu-scheduler lavd

# Persist low-stutter VM parameters (re-apply after SteamOS image updates)
sudo tee /etc/sysctl.d/99-agy-gaming.conf >/dev/null <<'EOF'
vm.swappiness=10
vm.compaction_proactiveness=0
vm.page_lock_unfairness=1
EOF
sudo sysctl --system
```

> **Important:** Keep **CPU Boost ON** globally and **GPU clock on Auto**. Turning CPU Boost off starves CPU-bound DX11 games like God of War, and locking GPU clocks to 1600 MHz starves the CPU inside a shared 15 W APU envelope.

</details>

---

## 4. Step 3: Optimize Games for Your Goal (`--preset` & `--game`)

Every player values smoothness, sharpness, and battery life differently. `steamos-tune optimize` adapts **both** MAKO FG profiles and handheld game configs to the preset you choose - and backs up every single touched file into `~/.local/share/steamos-tune/backups/<timestamp>/manifest.json` before writing.

| Preset | Best For | MAKO FG | Upscaler & In-Game Graphics |
| --- | --- | --- | --- |
| `performance` | Maximum FPS headroom in heavy AAA zones (e.g. Dogtown) | `balanced @ flow 0.7`, `anti_lag=true` | FSR 4 Performance, Low shadows/clouds/SSR/LOD |
| `balanced` *(default)* | Everyday Steam Deck OLED sweet spot (80-90 FPS displayed) | `balanced @ flow 0.8`, `anti_lag=true` | FSR 4 Balanced, High textures + 8x AF, trimmed shadows/volumetrics/SSR |
| `quality` | Sharper image & higher detail | `balanced @ flow 0.85`, `anti_lag=true` | FSR 4 Quality, High textures + 16x AF, Medium shadows/LOD |
| `battery` | Cool, quiet, longer battery life (native 40-45 Hz) | `frame_generation_enabled=false` | Native low-wattage preset, VSync/anti-lag conflicts cleared |

### Preview first with `--dry-run`

```bash
# Preview performance preset for Cyberpunk 2077 and GTA V Enhanced only
steamos-tune optimize deck@steamdeck.local --preset performance --game cyberpunk,gtav --dry-run

# Or preview balanced tuning across all detected AAA games + MAKO + Heroic + OptiScaler logs
steamos-tune optimize deck@steamdeck.local --preset balanced --dry-run
```

![steamos-tune optimize preset preview](images/03-optimize.png)

### Apply your chosen preset

```bash
steamos-tune optimize deck@steamdeck.local --preset balanced
```

- Use `--only mako-profiles,games,launch-options,heroic,optiscaler-logs` to scope by category.
- Use `--game <filter>` (`cyberpunk`, `rdr2`, `witcher3`, `gow`, `tsushima`, `oblivion`, `gtav`, `sekiro`, or any Steam AppID) to tune individual titles.
- **Process guards:** `steamos-tune` refuses to edit `localconfig.vdf` while Steam is running or Wine `user.reg` while `wineserver` is running, showing you the exact pending diff so Steam/Wine never overwrite your edits on exit.

### Launch options rule (Steam & Heroic)

Always place environment variables **before** wrapper scripts so the shell exports them instead of passing `VAR=val` as a command to `exec` (which crashes with exit 127):

```bash
# CORRECT
WINEDLLOVERRIDES="dxgi=n,b" ~/.local/bin/mako-run %command%

# WRONG (crashes with exit 127!)
~/.local/bin/mako-run WINEDLLOVERRIDES="dxgi=n,b" %command%
```

<details>
<summary><strong>Do it by hand: exact config files & gotchas for all 8 AAA games</strong></summary>

1. **Cyberpunk 2077** (`.../AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json`)
   - **Critical gotcha:** Cyberpunk ignores `"value"` unless `"index"` is updated too! For dynamic `FSR4` (`"is_dynamic": true`), `Quality = 2`, `Balanced = 3`, `Performance = 4`.
   - Disable `VSync`, `FSR_AntiLag2Mode`, `MotionBlur`, `VolumetricCloudsQuality`, `ScreenSpaceReflectionsQuality`; set `RyzenSMTUtilization = On`, `HDDMode2 = Off`, `Anisotropy = 8`.
2. **Red Dead Redemption 2** (`.../Documents/Rockstar Games/Red Dead Redemption 2/Settings/system.xml`)
   - Use `<API>kSettingAPI_DX12</API>`, `<asyncComputeEnabled value="true" />`, `<transferQueuesEnabled value="true" />`, `<tripleBuffered value="false" />`, `<vSync value="0" />`, `<waterReflectionSSR value="false" />`, `<anisotropicFiltering value="8" />`, Ultra textures, Low shadows/volumetrics.
3. **The Witcher 3** (`.../Documents/The Witcher 3/dx12user.settings`)
   - Set `VSync=false`, `LimitFPS=0`, `HairWorksLevel=0`, `SSREnabled=false`, `FSR2Quality=2` (Balanced), `MaxTextureAnizotropy=8`, `TextureDownscale=1`. Launch via `steam://run/292030//--launcher-skip/` to bypass REDlauncher.
4. **God of War (2018)** (`.../steamapps/common/GodOfWar/settings.ini`)
   - Set `Vsync=Off`, `TripleBuffering=Off`, `FPSLimit=Off`, `LatencyStats=Off`, `DLSSQuality=Balanced` (hooked by OptiScaler -> HLX FSR 4 Lite), `ShadowQuality=Low`, `AtmosphereQuality=Low`.
5. **Ghost of Tsushima** (`.../compatdata/2215430/pfx/user.reg`, under `[Software\\Sucker Punch Productions\\Ghost of Tsushima DIRECTOR'S CUT\\Graphics]`)
   - **Close all games (`wineserver` stopped) first!** Set `"AntilagMode"=dword:00000000` (avoids fighting MAKO anti-lag), `"VSync"=dword:00000000`, `"FrameGen"=dword:00000000`, `"DLSSG"=dword:00000000`, `"TextureQuality"=dword:00000002`, `"TextureFiltering"=dword:00000003` (8x AF), `"ScreenSpaceReflections"=dword:00000000`, `"DOFQuality"=dword:00000000`.
6. **Oblivion Remastered** (`.../My Games/Oblivion Remastered/Saved/Config/Windows/GameUserSettings.ini` & `Engine.ini`)
   - Set `bUseVSync=False`, `FrameRateLimit=0.000000`, `sg.ResolutionQuality=50`, `sg.TextureQuality=2`, `sg.ViewDistanceQuality=1`, remaining `sg.*=0`.
7. **GTA V Enhanced** (`.../Documents/Rockstar Games/GTAV Enhanced/settings.xml`)
   - Use **`winmm.dll`** proxy (not `dxgi.dll`, which causes AMDGPU ring resets in `vkd3d_queue`), set `<Raytracing_Enabled value="false" />` and all `RT*_Enabled` to `false`, `<FrameGenType value="0" />`, `<fsr3Quality value="2" />`, `<TextureQuality value="1" />`, `<AnisotropicFiltering value="8" />`.
8. **Sekiro** (`.../AppData/Roaming/Sekiro/GraphicsConfig.xml`)
   - **Encoding gotcha:** File is **BOM-less UTF-16LE** - editing with a UTF-8 editor corrupts it! Preserve raw UTF-16LE without BOM; set `1280x800`, `FULLSCREEN`, `MotionBlur=OFF`, `VolumetricEffectQuality=LOW`.

</details>

---

## 5. Step 4: Live In-Game Verification (Mandatory)

**Never assume a config tweak worked until you test the game live.** A saved Steam QAM 60 Hz cap, an active Steam Performance Overlay (`mangoapp`), a missing Flatpak layer, or a silent `UserSettings.json` index mismatch will ruin frame pacing while looking fine on disk.

Launch the game on your Steam Deck, load into gameplay (or run its built-in benchmark), and from your PC/Mac/WSL run:

```bash
steamos-tune live deck@steamdeck.local --sample 3
```

![steamos-tune live mid-game proof on Cyberpunk 2077](images/04-live-ingame.png)

### What to check in the live HUD

1. **`Verdict` & `APU`:** Is the GPU pegged at `99%` with zero headroom (lower upscaler/shadows one notch) or `CAP-LIMITED` below 90 Hz (turn off Steam QAM Frame Limit)?
2. **`Runtime`:** Confirms **`NTSYNC yes (wineserver fd)`** and exact loaded DLLs (`MAKO`, `FSR4 DLL`, `OptiScaler`, `proxy dxgi.dll` or `winmm.dll`).
3. **`MAKO FG`:** Confirms **`active`** with the right profile and `flow` scale (works for both native Steam and Flatpak Heroic games via Linux `NSpid`).
4. **`Hogs`:** Watch for **`mangoapp 15-20% [Steam Performance Overlay]`**! Notice in the screenshot above how `steamos-tune live` caught `mangoapp` burning **18.5% CPU** right inside Cyberpunk 2077.

### How to check FPS with MAKO (without `mangoapp` CPU tax)

1. Press **`...` (Quick Access)** -> **Performance (lightning icon)** -> set **Performance Overlay Level** to **Off** (eliminates `mangoapp`'s 12-20% CPU burn).
2. Press **`...`** -> **Decky Loader (plug icon)** -> **MAKO - Frame Generation** -> select your game's profile -> turn **Overlay ON** (`Bar` or `Rectangle`).
3. MAKO's built-in overlay runs directly inside the Vulkan layer and displays **Real FPS + Generated FPS = Output FPS** with negligible overhead.

<details>
<summary><strong>Do it by hand over SSH (live probes, remote launch & screenshots)</strong></summary>

```bash
# 1. Check live Gamescope refresh rate, active FPS limit & focused AppID
ssh deck 'DISPLAY=:0 xprop -root | grep -E "FOCUSED_APP\(|FPS_LIMIT|DISPLAY_REFRESH_RATE_FEEDBACK|DISPLAY_HDR_ENABLED"'

# 2. Prove the running game is really using kernel /dev/ntsync
ssh deck 'WS=$(pgrep -x wineserver | head -1); ls -l /proc/$WS/fd | grep -c ntsync'

# 3. Prove libmako, FSR4 DLL, and your proxy DLL are mapped into the running game
ssh deck 'PID=$(pgrep -f Cyberpunk2077.exe | head -1); grep -iE "libmako|fidelityfx|dxgi\.dll|winmm\.dll" /proc/$PID/maps | awk "{print \$NF}" | sort -u'

# 4. Inspect MAKO live runtime state
ssh deck 'cat ~/.config/mako-render/runtime-state/*.json'

# 5. Launch a Steam game remotely over SSH (always use systemd-run --user --collect, never bare nohup!)
ssh deck 'XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus systemd-run --user --collect /usr/bin/steam -ifrunning "steam://rungameid/1593500"'

# 6. Capture a native Gaming Mode screenshot over SSH (wait ~1.3s for async flush!)
ssh deck 'WAYLAND_DISPLAY=gamescope-0 XDG_RUNTIME_DIR=/run/user/1000 gamescopectl screenshot /tmp/deck.png && sleep 1.3 && ls -lh /tmp/deck.png'
```

</details>

---

## 6. Step 5: Reclaim Storage Safely (`clean`)

Desktop Mode Trash, old unreferenced Protons, unused user Flatpak runtimes, and orphaned shader caches quietly eat gigabytes on internal NVMe storage. `steamos-tune clean` is **100% read-only dry-run by default** and never requires `sudo`.

```bash
steamos-tune clean deck@steamdeck.local
```

![steamos-tune clean dry-run output](images/05-clean.png)

### Safety guarantees

- **Never touches `compatdata/`** (your Wine prefixes and save-games stay untouched).
- **Protects every referenced Proton** across Steam `config.vdf`, `localconfig.vdf`, binary `shortcuts.vdf`, Heroic configs, active `/proc` processes, `GE-Proton-latest`, the newest installed `GE-Proton*`, and all backing directories of symlinked aliases.
- **Protects `shadercache/`** for installed Steam apps, non-Steam shortcuts, and even unmounted SD card libraries recorded in `libraryfolders.vdf`.
- **Skips `downloading/` and `temp/`** while Steam is running so active downloads are never interrupted.

To actually delete the reported items, pass `--apply` (optionally scoped with `--only trash,protons,flatpak,caches,orphans`):

```bash
steamos-tune clean deck@steamdeck.local --apply
```

<details>
<summary><strong>Do it by hand over SSH (manual safe disk audit)</strong></summary>

```bash
ssh deck '
  du -sh ~/.local/share/Trash \
         ~/.local/share/Steam/compatibilitytools.d/* \
         ~/.local/share/Steam/steamapps/downloading \
         ~/.local/share/Steam/steamapps/temp 2>/dev/null
  # Read-only preview (never pass --noninteractive here, which implies yes!)
  LC_ALL=C flatpak uninstall --user --unused <<< "n" 2>/dev/null || true
'
```

</details>

---

## 7. Step 6: Keep the Stack Updated & Roll Back Anytime

### Preview and apply stack updates

```bash
steamos-tune update deck@steamdeck.local --dry-run
steamos-tune update deck@steamdeck.local
```

![steamos-tune update dry-run output](images/06-update.png)

When MAKO updates, `steamos-tune` automatically refreshes the Decky plugin, native Renderer, Flatpak Vulkan layer, pre-compiled FG shaders, and `~/.local/bin/mako-run` (validated with `bash -n` before replacing).

### Roll back any optimization cleanly

Every `optimize` run writes a timestamped backup snapshot with `manifest.json`:

```bash
# List available backup snapshots
steamos-tune optimize deck@steamdeck.local --list-backups

# Restore a specific snapshot (enforces stopped-process guards for Steam/Wine)
steamos-tune optimize deck@steamdeck.local --rollback 20261220-161000
```

---

## 8. Troubleshooting Cheatsheet

| Symptom | Quick Diagnosis | Fix |
| --- | --- | --- |
| Game feels sluggish (~30 FPS) with MAKO FG on | Run `steamos-tune live deck --sample 3` and `steamos-tune audit deck` | 1. Turn Steam Performance Overlay (`mangoapp`) **Off**.<br>2. Set Steam QAM Frame Limit to **Off / 90 Hz** (a 60 Hz cap halves 2x FG to 30+30).<br>3. If `GPU 99% busy`, run `steamos-tune optimize deck --preset performance --game <name>`. |
| Game fails immediately with exit `127` | Run `steamos-tune audit deck` (checks env-after-wrapper) | Move `WINEDLLOVERRIDES=...` **before** `~/.local/bin/mako-run %command%` (or run `steamos-tune optimize deck --only launch-options`). |
| GTA V Enhanced crashes with AMDGPU ring reset | Check `steamos-tune audit deck` (`GPU/Kernel Stability`) | Switch GTA V's OptiScaler proxy from `dxgi.dll` to **`winmm.dll`** (`WINEDLLOVERRIDES="winmm=n,b"`). |
| Heroic game won't launch with `GE-Proton11+` | Check if Heroic's `tools/proton/GE-Proton-latest` is a symlink | Replace the symlink with a real copy (`cp -aL`) inside Heroic's Flatpak config directory, or run `steamos-tune setup deck --only proton`. |
| SteamOS update wiped `sysctl` tweaks | `steamos-tune audit deck` flags `swappiness=60` | Re-apply with `steamos-tune setup deck --only sysctl`. |
| After HelixSR update, game stopped using HLX FSR 4 | `steamos-tune audit deck` flags `Dx12Upscaler=dlss` | Run `steamos-tune update deck --no-root` (repairs `Dx12Upscaler=ffx` and `UpscalerIndex=0` without sudo), and `steamos-tune optimize deck --only optiscaler-logs` to silence verbose disk logging. |
