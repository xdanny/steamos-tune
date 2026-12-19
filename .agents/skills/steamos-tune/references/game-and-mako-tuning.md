# MAKO, HelixSR & Per-Game Steam Deck Tuning Reference

## MAKO FG V1.33 Measured GPU Cost (Steam Deck OLED, 1280x800, 2x)
Measured via `~/.local/share/mako-render/bin/mako-cli benchmark --profile -w 1280 -h 800 -m 2`:

| `mako_fg_mode` | `flow_scale` | Measured `gpu_span` | Notes |
| --- | ---: | ---: | --- |
| `quality` | `1.0` | `4.13 ms` | Heavy (~18% of 45 FPS budget); avoid on 15 W handhelds |
| `quality` | `0.8` | `2.94 ms` | −29% vs `quality @ 1.0` |
| `balanced` | `0.8` | `2.84 ms` | **Sweet spot** (−31% GPU cost + V1.33 Spectral Edge v2) |
| `balanced` | `0.7` | `2.49 ms` | −40% GPU cost; optional for ultra-heavy games |

### Key MAKO v5.8+ `conf.toml` Fields
- `frame_generation_model = "mako-fg"`
- `mako_fg_mode = "balanced"` (`quality`, `balanced`, `performance`, `extra-performance`)
- `flow_scale = 0.8`
- `anti_lag = true` (sets `VKD3D_SWAPCHAIN_LATENCY_FRAMES=1` / DXVK queue cap; verified ~0% FPS cost)
- `fg_motion_boost = "medium"` (`off`, `medium`, `strong`, `extreme`; best on <45 real FPS games)
- `fg_camera_input = "off"` / `fg_movement_input = "off"` (enable per game only if sharp turns leave ghost trails)
- `gpu_headroom_percent = 0` (try `5` if a 100%-GPU-pinned game stutters with FG)

## HelixSR / OptiScaler HLX FSR 4 Lite Keys
In each game's `OptiScaler.ini` (never place inline `#` comments on value lines):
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
*Always verify `OptiScaler.log` after a test launch for `HLX-FSR-4 loaded` and the expected `Render Resolution`.*

## Common Per-Game Config Locations & High-Impact Deck Tweaks

| Game | Config Path | Key Steam Deck Optimizations |
| --- | --- | --- |
| **Cyberpunk 2077** (Heroic/GOG or Steam `1091500`) | `<prefix>/AppData/Local/CD Projekt Red/Cyberpunk 2077/UserSettings.json` | HLX FSR 4 Lite `Quality` (`853x533->1280x800`), `VSync=Off`, `FrameGeneration=Off`, `ContactShadows=False`, `VolumetricFog=Low`, `SSR=Low`, `CascadedShadows=Low`, `GE-Proton11+` (NTSYNC), `WINEDLLOVERRIDES=dxgi=n,b` |
| **Red Dead Redemption 2** (Steam `1174180`) | `compatdata/1174180/.../Documents/Rockstar Games/Red Dead Redemption 2/Settings/system.xml` | `API=kSettingAPI_DX12`, `asyncComputeEnabled=true`, `transferQueuesEnabled=true`, `vSync=0`, `tripleBuffered=false`, `hdr=false` *(when running SDR / `DXVK_HDR=0`; keep `true` if using OLED HDR)*, `WINEDLLOVERRIDES=winmm=n,b` |
| **God of War** (Steam `1593500`) | `steamapps/common/GodOfWar/settings.ini` | `Vsync=Off`, `TripleBuffering=Off`, `DLSSQuality=Performance` (hooked by OptiScaler `Dx11Upscaler=ffx_12`), `LatencyStats=Off`, `MotionBlur=0`, `FilmGrain=0` |
| **GTA V Enhanced** (Heroic/Epic) | `<prefix>/Documents/Rockstar Games/GTAV Enhanced/settings.xml` | `FrameGenType=0`, `Raytracing_Enabled=false`, `GE-Proton11+` (NTSYNC), `WINEDLLOVERRIDES=winmm=n,b`, `launcherArgs=-nobattleye` *(Story Mode only — disables GTA Online)* |
| **Ghost of Tsushima** (Steam `2215430`) | `compatdata/2215430/pfx/user.reg` (`Graphics`) | `AsyncCompute=1`, `VSync=0`, `FrameGen=0`, `DLSSG=0`, `ShadowQuality=0`, `VolumetricFogQuality=0`, `HairQuality=1`, `MotionBlurScale=0`, `FilmGrainStrength=0` |
| **The Witcher 3** (Steam `292030`) | `compatdata/292030/.../Documents/The Witcher 3/dx12user.settings` | `EnableRT=false`, `HairWorksLevel=0`, `VSync=false`, `SSREnabled=false`, `SSAOEnabled=1`, `TextureMemoryBudget=800`, `MotionBlurIntensity=0` |
| **Oblivion Remastered** (Steam `2623190`) | `compatdata/2623190/.../Saved/Config/Windows/{GameUserSettings,Engine}.ini` | `sg.*Quality=0`, `bUseVSync=False`; in `Engine.ini` `[SystemSettings]`: `r.PSOPrecaching=1`, `r.CreateShadersOnLoad=1`, `r.Lumen.HardwareRayTracing=0`, `r.VolumetricFog.GridPixelSize=16`, `r.MotionBlurQuality=0`, `r.Tonemapper.GrainQuantization=0` |
| **Sekiro** (Steam `814380`) | `compatdata/814380/.../AppData/Roaming/Sekiro/GraphicsConfig.xml` *(BOM-less UTF-16LE)* | `SSAO=MEDIUM`, `ShadowQuality=MEDIUM`, `VolumetricEffectQuality=LOW`, `ReflectionQuality=MEDIUM`, `WaterSurfaceQuality=MEDIUM`, `DepthOfField=LOW`, `MotionBlur=OFF`, `TextureQuality=HIGH` |
| **Nine Sols** (Steam `1809540`) | `compatdata/1809540/pfx/user.reg` | `"[pref] Vsync_field_..."=dword:00000000` (avoid double V-Sync with Gamescope/MAKO) |
