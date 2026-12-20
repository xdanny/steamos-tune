# AGENTS.md

Contributor and coding-agent guide for `steamos-tune`.

For the end-to-end Steam Deck / SteamOS SSH setup, preset-driven optimization, remote Gaming Mode automation, live in-game testing, and A/B benchmarking runbook, load [`.agents/skills/steamos-tune/SKILL.md`](./.agents/skills/steamos-tune/SKILL.md).

## Git / PR Policy

- **Never commit or push directly to `main`.** Always develop on a descriptive feature branch (`feat/...`, `fix/...`) and push the branch for Pull Request review.

## Core Invariants

- **Zero external Python dependencies:** Python 3.9+ standard library + OpenSSH `ssh` only. Do not add third-party packages to `pyproject.toml` or `steamos_tune/`.
- **Safe by default:** `audit` (and shorthand `steamos-tune <host>`), `live`, and `clean` (unless `--apply` is passed) are 100% read-only. Mutating subcommands (`setup`, `optimize`, `update`) must support `--dry-run`, back up touched files under `~/.local/share/steamos-tune/backups/<backup-id>/`, and avoid unnecessary `sudo` prompts when no root-owned changes are needed.
- **Always use `uv`:** Use `uv run`, `uvx`, and `uv tool install .` for local CLI execution, packaging, and test runs (avoid legacy Python package installers).

## Module Layout

- `steamos_tune/hardware.py` -- `HardwareProfile` resolution from DMI, PCI vendor/device IDs, DRM render nodes, and EDID/CEA-861/DisplayID panel timings (Steam Deck OLED/LCD, Bazzite/ChimeraOS/CachyOS handhelds, ROG Ally, Legion Go, Linux laptops, desktops).
- `steamos_tune/cli.py` -- Single-shot `REMOTE_COLLECTOR_PY` sent over SSH (`python3 -`), `evaluate_findings` (incl. GPU/MCE faults, battery health, hidden Gamescope/MangoHud FPS caps, `shortcuts.vdf`, OptiScaler hygiene), concurrent GitHub release checks, terminal/Markdown/JSON renderers, and subcommand CLI entrypoint (`audit`, `setup`, `optimize`, `update`, `live`, `clean`, plus shorthand `<host>` -> `audit`).
- `steamos_tune/cleaner.py` -- Dry-run-by-default, user-space-only `steamos-tune clean` storage & bloat cleaner (`--apply`, `--only trash,protons,flatpak,caches,orphans`, `--json`, `--no-color`): protects Steam/Heroic-referenced Protons + newest `GE-Proton`, skips `steamapps/downloading/` while Steam is running, protects `shadercache/` for installed `appmanifest_*.acf` and `shortcuts.vdf` AppIDs, never touches `compatdata/` save-games, and blocks symlink escapes.
- `steamos_tune/live.py` -- 100% read-only `steamos-tune live` HUD collector & renderer: Gamescope `xprop -root` Hz/cap/HDR, `/proc` active game detection, `/dev/ntsync` fd proof, `/proc/<pid>/maps` MAKO/FSR4/OptiScaler DLL proof, Flatpak `NSpid` MAKO runtime-state matching, `OptiScaler.log` reverse tail, APU clocks/power/temp, `mangoapp` & background CPU hog detection, Decky RPC + Steam CEF health, and bottleneck verdict (`IDLE` / `CAP-LIMITED` / `CPU-BOUND` / `GPU-BOUND` / `BALANCED`).
- `steamos_tune/provisioner.py` -- Turnkey idempotent `setup` workflow: Decky Loader, MAKO 3-layer stack + shaders, HelixSR Manager + HLX FSR 4 Lite (`OptiScaler.ini`), SHA512-verified GE-Proton (Steam + Heroic Flatpak copy + optional `--set-default-proton`), `/etc/sysctl.d/99-gaming.conf`, and `scx_lavd` (SteamOS).
- `steamos_tune/optimizer.py` -- Backup-first, preset- & hardware-aware `optimize` workflow (`--preset performance|balanced|quality|battery`, `--game <filter>`, `--only mako-profiles,games,launch-options,heroic,optiscaler-logs`): MAKO `conf.toml` handheld profile tuning, per-game graphics tuning across 8 AAA titles + Nine Sols (anti-cheat safe, `wineserver` guard for `user.reg`, BOM-less UTF-16LE XML preservation, Cyberpunk dynamic `FSR4` value+index), Heroic config & `OptiScaler.ini` log hygiene, launch-option cleanup, and `--list-backups` / `--rollback <backup-id>`.
- `steamos_tune/updater.py` -- Incremental `update` workflow sharing safe bash quoting (`_bash_path_expr`), CRLF/LF-preserving DX12/DX11 `OptiScaler.ini` repair (`repair_optiscaler_ini_bytes`), and conditional interactive `ssh -t` root staging.
- `steamos-tune` -- POSIX executable launcher (`100755`, LF, with `uv run --no-project` fallback).
- `steamos-tune.ps1` -- Windows PowerShell launcher (CRLF, forwards `$args` verbatim without `param()` hijacking `-i`/`-o`/`-p`/`-V`).
- `tests/` -- Fast stdlib `unittest` suite (`test_hardware.py`, `test_cli.py`, `test_live.py`, `test_cleaner.py`, `test_provisioner.py`, `test_optimizer.py`, `test_updater.py`).
- `docs/STACK_GUIDE.md` -- Technical reference for MAKO, HelixSR / HLX FSR 4 Lite, NTSYNC + GE-Proton, `scx_lavd`, and VM sysctl tuning.
- `.agents/skills/steamos-tune/` -- In-repo agent skill and per-game tuning reference.
- `demo/` -- HyperFrames 1920x1080 showcase (`demo/out/steamos-tune-demo.{webp,mp4,gif}`).

## Running Tests & Local CLI

Run the full stdlib test suite before pushing any branch (prefer `uv` everywhere):

```bash
# Preferred (Linux / macOS / WSL / Windows via uv)
uv run python -m unittest discover -s tests -v

# Direct stdlib fallbacks
python3 -m unittest discover -s tests -v    # Linux / macOS / WSL
python -m unittest discover -s tests -v     # Windows
```

Run or install the CLI locally via `uv`:

```bash
uv run steamos-tune audit deck@<host> -i <key> --check-updates
uv run steamos-tune live deck@<host> -i <key> --sample 4
uv tool install .
```

On Linux/WSL, the test suite also validates generated remote bash scripts with `bash -n` and live `$HOME`-with-spaces execution automatically.

## Safe Live Testing Over SSH & Mandatory In-Game Verification

1. Start read-only:
   ```bash
   ./steamos-tune audit deck@<host> -i <key> --check-updates
   ./steamos-tune live deck@<host> -i <key> --sample 4
   ./steamos-tune clean deck@<host> -i <key>
   ```
2. Always preview mutating subcommands with `--dry-run` before touching a live device:
   ```bash
   ./steamos-tune setup deck@<host> -i <key> --dry-run
   ./steamos-tune optimize deck@<host> -i <key> --preset balanced --dry-run
   ./steamos-tune update deck@<host> -i <key> --dry-run
   ```
3. **Mandatory live in-game verification rule:** Never assume config edits worked on disk alone. After optimizing games, **always launch the tuned game(s) live on the Deck** and run `steamos-tune live <host> --sample 4` mid-game to verify:
   - active `/dev/ntsync` fds on the game process,
   - active MAKO FG runtime-state (including Flatpak `NSpid` resolution),
   - mapped HLX FSR 4 / OptiScaler proxy DLL in `/proc/<pid>/maps`,
   - expected GPU/CPU headroom with no hidden Gamescope or in-game FPS cap, and
   - Steam Performance Overlay (`mangoapp`) **OFF** (use MAKO's built-in overlay for real + generated FPS).
   Run built-in A/B benchmarks where available (e.g. Cyberpunk 2077, Red Dead Redemption 2).
4. Never hardcode credentials or ask for `sudo` passwords in scripts/chat. Root steps are staged to `~/.local/share/steamos-tune/{setup,update}_root.sh` and executed only when needed via interactive `ssh -t`.

## Wine `dosdevices/z:` & Remote Shell Safety

- **Never recurse into Wine prefixes:** Never use `glob(..., recursive=True)`, `os.walk(..., followlinks=True)`, or `find -L` inside `compatdata/<appid>/` or Heroic prefixes. `pfx/dosdevices/z:` symlinks directly to `/`, which causes runaway filesystem traversal. Always use explicit `pfx/drive_c/...` paths or `find -P` with bounded `-maxdepth` and `-name Prefixes -prune`.
- **Wine registry & Steam VDF guards:** Refuse to modify `pfx/user.reg` while `wineserver` is running, and confirm `pgrep -x steam` is empty before editing `config.vdf` or `localconfig.vdf`. Preserve BOM-less UTF-16LE encoding on FromSoftware XML configs.
- **Safe remote quoting:** Paths under `~/` can contain spaces or apostrophes (e.g. `~/Games/Heroic/Cyberpunk 2077/...`). Expand `"$HOME/"` outside single quotes and `shlex.quote` only the literal tail (see `_bash_path_expr`).
- **Windows-to-Linux piping:** Strip `\r` (`tr -d '\r' | bash -s`) whenever piping shell scripts from Windows over SSH.

## Encoding, Permissions & Repo Hygiene

- **UTF-8 without BOM:** Every tracked text file must decode cleanly as strict UTF-8 without BOM and contain zero Windows-1252 mojibake.
- **Line endings (`.gitattributes`):** LF for `*.py`, `*.md`, `*.sh`, `*.toml`, `.gitignore`, and `steamos-tune`; CRLF only for `*.ps1`.
- **Executable bit:** Preserve mode `100755` on `steamos-tune`.
- **Demo artifacts:** Keep `demo/node_modules/`, `demo/.hyperframes/`, and raw snapshot PNGs ignored while tracking `demo/out/steamos-tune-demo.{webp,mp4,gif}` and `demo/out/snapshots/contact-sheet.jpg`.
