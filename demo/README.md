# steamos-doctor Demo Video (HyperFrames)

A 22-second, 1920×1080 @ 30fps deterministic HTML/GSAP promo video for **`steamos-doctor`**, built with [HyperFrames](https://github.com/heygen-com/hyperframes).

## Structure

- `index.html` — Root composition (`main`, 22s, 1920×1080), ambient OLED backdrop, progress hairline, and editable composition variables.
- `compositions/scene1-hook.html` — **0.0s–4.2s**: Kinetic title intro (frame-0 thumbnail ready), emblem SVG draw-on, zero-dependency & read-only badges.
- `compositions/scene2-audit.html` — **4.2s–10.6s**: Animated terminal typing `./steamos-doctor deck@steamdeck.local --check-updates --bench-mako` with staggered hardware detection and `[OK]` audit badges.
- `compositions/scene3-benchmarks.html` — **10.6s–18.2s**: Animated bar charts and metric counters for verified Steam Deck OLED gains (Kernel NTSYNC on Cyberpunk 2077 + MAKO v5.8.0 "Pandora" GPU profile tuning).
- `compositions/scene4-outro.html` — **18.2s–22.0s**: Cross-platform pills (`Linux · macOS · WSL · Windows`), `github.com/xdanny/steamos-doctor` CTA, crisp fade-out.

## Commands

```bash
# Lint composition syntax and timelines
npx hyperframes lint

# Full check (lint + headless Chrome runtime & layout audit)
npx hyperframes check

# Interactive live preview in browser
npx hyperframes preview

# Render 1080p30 MP4 (requires FFmpeg + unzip for managed Chrome)
npx hyperframes render --fps 30 --quality high --output out/steamos-doctor-demo.mp4
```
