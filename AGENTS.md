# AGENTS.md

Contributor and coding-agent guide for `steamos-doctor`.

For the end-to-end Steam Deck / SteamOS SSH optimization and benchmarking runbook, load [`.agents/skills/steamos-doctor/SKILL.md`](./.agents/skills/steamos-doctor/SKILL.md).

## Core Invariants

- **Zero external Python dependencies:** Python 3.9+ standard library + OpenSSH `ssh` only. Do not add third-party packages to `pyproject.toml` or `steamos_doctor/`.
- **Read-only by default:** Normal CLI runs must never write to the remote device. Remote changes are strictly opt-in behind `--apply-updates`, must support `--dry-run`, and must back up touched files under `~/.local/share/steamos-doctor/backups/` first.

## Module Layout

- `steamos_doctor/hardware.py` -- `HardwareProfile` resolution from DMI, PCI vendor/device IDs, DRM render nodes, and EDID/CEA-861/DisplayID panel timings (Steam Deck OLED/LCD, Bazzite/ChimeraOS/CachyOS handhelds, ROG Ally, Legion Go, Linux laptops, desktops).
- `steamos_doctor/cli.py` -- Single-shot `REMOTE_COLLECTOR_PY` sent over SSH (`python3 -`), `evaluate_findings`, concurrent GitHub release checks, terminal/Markdown/JSON renderers, and CLI entrypoint (`main`).
- `steamos_doctor/updater.py` -- Opt-in `--apply-updates` planner (`build_update_plan`), safe bash path quoting (`_bash_path_expr`), CRLF/LF-preserving DX12/DX11 `OptiScaler.ini` repair (`repair_optiscaler_ini_bytes`), user-space update script, and conditional interactive `ssh -t` root execution.
- `steamos-doctor` -- POSIX executable launcher (`100755`, LF).
- `steamos-doctor.ps1` -- Windows PowerShell launcher (CRLF, forwards `$args` verbatim without `param()` hijacking `-i`/`-o`/`-p`/`-V`).
- `tests/` -- Fast stdlib `unittest` suite (`test_hardware.py`, `test_cli.py`, `test_updater.py`).
- `docs/STACK_GUIDE.md` -- Technical reference for MAKO, HelixSR / HLX FSR 4 Lite, NTSYNC + GE-Proton, `scx_lavd`, and VM sysctl tuning.
- `.agents/skills/steamos-doctor/` -- In-repo agent skill and per-game tuning reference.
- `demo/` -- HyperFrames 1920x1080 showcase (`demo/out/steamos-doctor-demo.{webp,mp4,gif}`).

## Running Tests

Run the full stdlib test suite before finishing any code change:

```bash
# Linux / macOS / WSL
python3 -m unittest discover -s tests -v
```

```powershell
# Windows
python -m unittest discover -s tests -v
# or
py -3 -m unittest discover -s tests -v
```

On Linux/WSL, `tests/test_updater.py` also runs `bash -n` syntax validation and live `$HOME`-with-spaces script execution tests automatically.

## Safe Live Testing Over SSH

1. Start read-only:
   ```bash
   ./steamos-doctor deck@<host> -i <key> --check-updates
   ./steamos-doctor deck@<host> -i <key> --json
   ```
2. Always preview mutations with `--dry-run` before touching a live device:
   ```bash
   ./steamos-doctor deck@<host> -i <key> --apply-updates --dry-run
   ```
3. Never hardcode credentials or ask for `sudo` passwords in scripts/chat. Root steps are staged to `~/.local/share/steamos-doctor/update_root.sh` and executed only when required via interactive `ssh -t`.

## Wine `dosdevices/z:` & Remote Shell Safety

- **Never recurse into Wine prefixes:** Never use `glob(..., recursive=True)`, `os.walk(..., followlinks=True)`, or `find -L` inside `compatdata/<appid>/` or Heroic prefixes. `pfx/dosdevices/z:` symlinks directly to `/`, which causes runaway filesystem traversal. Always use explicit `pfx/drive_c/...` paths or `find -P` with bounded `-maxdepth` and `-name Prefixes -prune`.
- **Safe remote quoting:** Paths under `~/` can contain spaces or apostrophes (e.g. `~/Games/Heroic/Cyberpunk 2077/...`). Expand `"$HOME/"` outside single quotes and `shlex.quote` only the literal tail (see `_bash_path_expr` in `steamos_doctor/updater.py`).
- **Windows-to-Linux piping:** Strip `\r` (`tr -d '\r' | bash -s`) whenever piping shell scripts from Windows over SSH.

## Encoding, Permissions & Repo Hygiene

- **UTF-8 without BOM:** Every tracked text file must decode cleanly as strict UTF-8 without BOM and contain zero Windows-1252 mojibake.
- **Line endings (`.gitattributes`):** LF for `*.py`, `*.md`, `*.sh`, `*.toml`, `.gitignore`, and `steamos-doctor`; CRLF only for `*.ps1`.
- **Executable bit:** Preserve mode `100755` on `steamos-doctor`.
- **Demo artifacts:** Keep `demo/node_modules/`, `demo/.hyperframes/`, and raw snapshot PNGs ignored while tracking `demo/out/steamos-doctor-demo.{webp,mp4,gif}` and `demo/out/snapshots/contact-sheet.jpg`.
