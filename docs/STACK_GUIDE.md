# SteamOS & Handheld Performance Stack Guide

A concise technical reference covering the core tools bootstrapped, tuned, and audited by **`steamos-tune`**: **MAKO**, **HelixSR / HLX FSR 4 Lite**, **OptiScaler**, **Kernel NTSYNC + GE-Proton**, **`scx_lavd`**, and **VM sysctl tuning**.

---

## 1. MAKO — Vulkan Frame Generation, Scaling & Shaders

- **Project:** [`eugeniosegala/MAKO`](https://github.com/eugeniosegala/MAKO)
- **What it does:** Open-weight Vulkan graphics layer built for Linux / SteamOS (AMD RADV). Provides native **MAKO FG** frame generation (2×–5× Fixed, Adaptive, and Partitioned), **MAKO Scaler** spatial upscaling, **Anti-Lag**, and bundled shaders — without requiring Lossless Scaling.

### The 3-Layer Architecture (Keep All 3 in Sync!)
A common source of breakage on SteamOS is updating only the Decky ZIP without refreshing the native Renderer or Flatpak Vulkan layer:

| Layer | Location | Owner | Used By |
| --- | --- | --- | --- |
| **1. MAKO Decky Plugin** | `~/homebrew/plugins/Mako` | `root` (Decky) | Game Mode QAM UI & profile management |
| **2. MAKO Native Renderer** | `~/.local/share/mako-render` & `~/.local/bin/mako-run` | user (`deck`) | Native Steam / Proton games |
| **3. MAKO Flatpak Layer** | `org.freedesktop.Platform.VulkanLayer.makorender//<branch>` | user (`flatpak --user`) | Flatpak launchers (Heroic, Lutris, emulators) |

After every MAKO update:
1. Install the new `MAKO-Decky-vX.Y.Z.zip` and restart `plugin_loader.service` (or reboot).
2. In MAKO Decky, select **Install MAKO Renderer** (updates Layer 2) and **Flatpak Setup -> Update** (updates Layer 3 for Heroic's runtime branch, e.g. `26.08`).
3. Pre-compile MAKO FG GPU shaders to eliminate first-launch shader hitches:
   ```bash
   ~/.local/share/mako-render/bin/mako-cli prepare-mako-fg
   ~/.local/share/mako-render/bin/mako-cli validate
   ```

### MAKO FG V1.33 ("Pandora", v5.8.0+) Tuning on 15 W Handhelds
Measured on **Steam Deck OLED (`RADV VANGOGH`, `1280×800`, 2×)** via `mako-cli benchmark --profile`:

| `mako_fg_mode` | `flow_scale` | Measured GPU Time (`gpu_span`) | Recommendation |
| --- | ---: | ---: | --- |
| `quality` | `1.0` | `4.13 ms` | Avoid on 15 W handhelds (~18% of a 45 FPS budget) |
| `quality` | `0.8` | `2.94 ms` | −29% GPU cost vs `quality @ 1.0` |
| **`balanced`** | **`0.8`** | **`2.84 ms`** | **Handheld sweet spot** (−31% GPU cost + Spectral Edge v2 −40.8% ghost outlines) |
| `balanced` | `0.7` | `2.49 ms` | −40% GPU cost; optional for ultra-heavy titles |

**Key v5.8+ Profile Knobs (`~/.config/mako-render/conf.toml`):**
- **`anti_lag = true`:** Requests a 1-frame swapchain queue cap in DXVK 3.2+ and VKD3D-Proton (`VKD3D_SWAPCHAIN_LATENCY_FRAMES=1`). Benchmarked at **~0% FPS cost** with noticeably lower FG input latency.
- **`fg_motion_boost = "medium"`:** Softens moving detail in generated frames during rapid camera pans — recommended for heavy 3D games running **<45 real FPS**; keep `"off"` for 60–90 FPS titles.
- **`fg_camera_input` / `fg_movement_input` (Mapped Controls):** Leave `"off"` by default (uses extra GPU time); enable per game only if sharp turns leave ghost trails.
- **Display targets:** Steam Deck **OLED (90 Hz)** pairs cleanly with Adaptive 90 Hz (45→90 or 30→60 FPS); **LCD (60 Hz)** targets 60 Hz (30→60 FPS).
- **Never double-stack:** Disable in-game Frame Generation, disable in-game V-Sync, disable Motion Blur & Film Grain (noise degrades optical flow), and never combine `mako-run` with LSFG-VK.

---

## 2. HelixSR, HelixSR Scaler & HLX FSR 4 Lite

- **Projects:**
  - [`lonewolf0622/HelixSR`](https://github.com/lonewolf0622/HelixSR) — compute-shader runtime enabling modern AI upscalers (**HLX FSR 4.1.2 Lite / Full** & **HLX DLSS**) on GPUs without native FP8/Tensor cores (such as the Steam Deck's RDNA2 APU).
  - [`lonewolf0622/HelixSR-Scaler`](https://github.com/lonewolf0622/HelixSR-Scaler) — OptiScaler-based injection layer that hooks a game's DLSS/FSR/XeSS inputs and feeds them to HelixSR.
  - [`PeroTuncay/DeckyHelixSRManager`](https://github.com/PeroTuncay/DeckyHelixSRManager) — Decky plugin for installing/managing HelixSR Scaler in Steam & Heroic games.

### Why HLX FSR 4 Lite on Steam Deck?
- **HLX FSR 4.1.2 Lite** delivers dramatically cleaner temporal stability and shimmering reduction than FSR 2/3 while using significantly less compute time than FSR 4 Full — ideal for 800p handheld targets (`853×533 -> 1280×800` at Quality, or `753×471 -> 1280×800` at Balanced).

### Required `OptiScaler.ini` Configuration
```ini
[Upscalers]
Dx12Upscaler=ffx
; Required for DX11 titles (e.g. God of War):
Dx11Upscaler=ffx_12

[Libraries]
FfxDx12SRPath=auto

[FSR]
UpscalerIndex=0
```

> **Important Gotcha:** Updating HelixSR Scaler resets `Dx12Upscaler=ffx` back to `dlss`. Always re-apply `Dx12Upscaler=ffx` + `[FSR] UpscalerIndex=0` after updates, or run `steamos-tune audit` / `steamos-tune update` to catch and repair any drift automatically.

### Verification & Safety
- **Verify active upscaler:** Check `<game_dir>/OptiScaler.log` after launching for:
  - `Upscalers.Dx12Upscaler: ffx`
  - `HLX-FSR-4 loaded`
  - `SetInitParameters Render Resolution: 853x533, Display Resolution 1280x800`
- **Proton DLL override:** Games need `WINEDLLOVERRIDES="dxgi=n,b"` (or `winmm=n,b` for Rockstar/RDR2/GTA V Enhanced) so Proton loads OptiScaler's hook DLL.
- **Anti-Cheat Warning:** **Never** install HelixSR / OptiScaler into online multiplayer games using anti-cheat (EAC, BattlEye, GameGuard, Ricochet).

---

## 3. Kernel NTSYNC, GE-Proton11+, `scx_lavd` & VM Sysctl

### Kernel NTSYNC (`/dev/ntsync`) on Shared-TDP Handhelds
SteamOS 3.9+ ships Linux Kernel 7.2+ with `/dev/ntsync` enabled natively. **`GE-Proton11+`** enables `WINENTSYNC=1` by default, replacing older user-space `WINEFSYNC`/`ESYNC` synchronization with in-kernel NT sync primitives.

On a **15 W shared-TDP Steam Deck APU**, lower CPU synchronization overhead directly shifts power budget to GPU clocks. Verified A/B in **Cyberpunk 2077** (Game Mode, MAKO v5.8.0 FG 2× active + HLX FSR 4.1.2 Lite Quality):

| Proton | Sync | Real Avg FPS | Est. Displayed (~2×) | 1% Low (p99) | Avg GPU / CPU Clock |
| --- | --- | ---: | ---: | ---: | --- |
| Proton Experimental | `WINEFSYNC` | `40.56` | `~81 FPS` | `26.2 fps` | `1187 / 2831 MHz` |
| **`GE-Proton11-19`** | **`WINENTSYNC`** | **`42.43` (+4.6%)** | **`~85 FPS`** | **`28.4 fps` (+8.4%)** | **`1346 / 2658 MHz`** *(+159 / −173 MHz)* |

> **Heroic Flatpak Sandbox Trap:** Heroic runs inside a Flatpak sandbox and cannot follow symlinks pointing outside its mounts (such as `~/.local/share/Steam/compatibilitytools.d`). Always **copy** `GE-Proton` directly into `~/.var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton/GE-Proton-latest`.

### CPU Scheduler (`scx_lavd`) & VM Sysctl
- **`scx_lavd`:** SteamOS 3.9+ runs `scx_lavd` natively via `scx.service` (check with `steamosctl get-cpu-scheduler`). Keep **CPU Boost ON** globally — with NTSYNC + LAVD active, GPU-bound games naturally stay power-efficient while CPU-heavy titles retain burst headroom.
- **VM Sysctl (`/etc/sysctl.d/99-gaming.conf`):** Reduces mid-game `kcompactd0` / `kswapd0` micro-stutters without disabling SteamOS read-only mode:
  ```ini
  vm.swappiness=10
  vm.compaction_proactiveness=0
  vm.page_lock_unfairness=1
  ```
  Apply live: `sudo sysctl --system`.  
  *(Note: SteamOS A/B OS updates wipe `/etc/sysctl.d/` — `steamos-tune audit` automatically flags when these revert to defaults, and `steamos-tune setup` / `update` restores them cleanly.)*

---

## 4. Putting It Together (Single-Game Pipeline)

```text
Game Engine (V-Sync OFF, Motion Blur OFF, Film Grain OFF, In-Game FG OFF)
  └──► GE-Proton11+ (Kernel /dev/ntsync -> lower CPU watts, higher GPU clocks)
        └──► HelixSR Scaler / OptiScaler (HLX FSR 4.1.2 Lite: 853x533 -> 1280x800)
              └──► MAKO v5.8.0 (MAKO FG V1.33 balanced@0.8, Anti-Lag, Motion Boost)
                    └──► Gamescope (90 Hz OLED / 60 Hz LCD) + scx_lavd + VM sysctl
```

Run `uv run steamos-tune setup <user@host>` (or `./steamos-tune setup <user@host>`) on a fresh handheld to bootstrap this stack, `uv run steamos-tune optimize <user@host>` to apply hardware-aware MAKO & per-game tuning, and `uv run steamos-tune audit <user@host> --check-updates --bench-mako` (or `uvx --from git+https://github.com/xdanny/steamos-tune steamos-tune audit <user@host>`) anytime after an OS, Decky, MAKO, or game update to verify every layer in under a second.
