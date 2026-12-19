# steamos-tune Demo Video (HyperFrames)

A 17.5-second, 1920x1080 @ 30fps deterministic HTML/GSAP cinematic hardware & terminal demo for **`steamos-tune`**, built with [HyperFrames](https://github.com/heygen-com/hyperframes).

## Scenes

- `compositions/scene1-deck-pushin.html` (**0.0s - 4.0s**): Matte-black Steam Deck OLED hardware silhouette in studio rim lighting, waking into `ssh deck@steamdeck.local` with a smooth camera push-in through the 16:10 OLED bezel.
- `compositions/scene2-terminal.html` (**4.0s - 10.5s**): Full-bleed `#0b0e14` terminal running `./steamos-tune setup deck@steamdeck.local` (Decky Loader, MAKO v5.8.0 3-layer, HelixSR / HLX FSR 4 Lite, GE-Proton11-19, NTSYNC, VM sysctl, `scx_lavd`) and `./steamos-tune optimize deck@steamdeck.local` (15 W MAKO profiles + per-game configs + rollback snapshot) to `Summary: 9 OK | 0 WARN | 0 ACTION`.
- `compositions/scene3-pullback-hud.html` (**10.5s - 15.0s**): Smooth camera pull-back to the Steam Deck OLED displaying an authentic Linux Gamescope/MangoHud telemetry overlay with a live frametime graph smoothing from jagged spikes to locked 11.8 ms (`Cyberpunk 2077 | HLX FSR 4 Lite | MAKO FG v5.8.0`).
- `compositions/scene4-outro.html` (**15.0s - 17.5s**): Minimal monospace outro (`steamos-tune` + `github.com/xdanny/steamos-tune`) with blinking cursor and fade to black.

## Outputs

- `out/steamos-tune-demo.mp4` - 1920x1080 @ 30fps master video
- `out/steamos-tune-demo.webp` - 960px @ 15fps looping animated WebP for GitHub README
- `out/steamos-tune-demo.gif` - 800px @ 12fps palette-optimized GIF fallback
- `out/snapshots/contact-sheet.jpg` - Keyframe contact sheet

## Commands

```bash
# Lint composition syntax and timelines
npx hyperframes lint --verbose

# Full check (lint + headless Chrome runtime & layout audit)
npx hyperframes check --no-browser-gpu

# Capture verification snapshots
npx hyperframes snapshot --no-browser-gpu

# Render 1080p30 MP4 (requires ffmpeg + ffprobe on PATH)
npx hyperframes render --fps 30 --quality high --no-browser-gpu --output out/steamos-tune-demo.mp4
```
