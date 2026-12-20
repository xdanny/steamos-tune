from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest import mock

from steamos_tune import cleaner


def _build_binary_shortcuts_vdf(
    entries: list[tuple[int, str] | tuple[int, str, str, str]],
) -> bytes:
    """Build a minimal Valve binary `shortcuts.vdf` payload with `(u32_appid, appname[, exe, launch_opts])`."""
    buf = bytearray(b"\x00shortcuts\x00")
    for idx, item in enumerate(entries):
        appid, name = item[0], item[1]
        exe = item[2] if len(item) > 2 else ""
        launch_opts = item[3] if len(item) > 3 else ""
        buf.extend(b"\x00" + str(idx).encode("utf-8") + b"\x00")
        buf.extend(b"\x02appid\x00" + struct.pack("<I", appid & 0xFFFFFFFF))
        buf.extend(b"\x01AppName\x00" + name.encode("utf-8") + b"\x00")
        if exe:
            buf.extend(b"\x01Exe\x00" + exe.encode("utf-8") + b"\x00")
        if launch_opts:
            buf.extend(b"\x01LaunchOptions\x00" + launch_opts.encode("utf-8") + b"\x00")
        buf.append(0x08)
    buf.extend(b"\x08\x08")
    return bytes(buf)


class TestCleanerParsersAndFlatpak(unittest.TestCase):
    def test_parse_clean_only_validation(self) -> None:
        self.assertEqual(cleaner.parse_clean_only(None), set(cleaner.VALID_CLEAN_CATEGORIES))
        self.assertEqual(cleaner.parse_clean_only(" Trash , Orphans "), {"trash", "orphans"})
        with self.assertRaises(ValueError):
            cleaner.parse_clean_only("trash,bogus")
        with self.assertRaises(ValueError):
            cleaner.parse_clean_only(" , ")

    def test_flatpak_unused_parser_ignores_pinned_and_handles_nbsp_sizes(self) -> None:
        prompt_out = (
            "\nThese runtimes in installation 'user' are pinned and won't be removed; see flatpak-pin(1):\n"
            "  runtime/org.freedesktop.Platform.VulkanLayer.MangoHud/x86_64/25.08\n\n"
            "        ID                                              Arch     Branch\n"
            " 1. [-] org.freedesktop.Platform                        x86_64   23.08\n"
            " 2. [-] org.freedesktop.Platform.GL.default             x86_64   23.08-extra\n\n"
            "Proceed with these changes to the user installation? [Y/n]: n\n"
        )
        refs = cleaner.parse_flatpak_unused_prompt_output(prompt_out)
        self.assertEqual(
            refs,
            [
                "org.freedesktop.Platform/x86_64/23.08",
                "org.freedesktop.Platform.GL.default/x86_64/23.08-extra",
            ],
        )
        self.assertEqual(cleaner.parse_flatpak_unused_prompt_output("Nothing unused to uninstall\n"), [])
        self.assertEqual(cleaner.parse_flatpak_size_to_bytes("462.1\xa0MB"), 462_100_000)
        self.assertEqual(cleaner.parse_flatpak_size_to_bytes("1.5 GB"), 1_500_000_000)
        self.assertEqual(cleaner.parse_flatpak_size_to_bytes("512 KiB"), 512 * 1024)

        list_out = (
            "runtime/org.freedesktop.Platform/x86_64/23.08\t650.0\xa0MB\n"
            "org.freedesktop.Platform.GL.default/x86_64/23.08-extra\t450.0\xa0MB\n"
        )

        # 1. Dry-run (`apply=False`) sends `n\n` and NEVER passes `-y` or `--noninteractive`
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "uninstall" in cmd and "-y" not in cmd:
                self.assertEqual(kwargs.get("input"), "n\n")
                return subprocess.CompletedProcess(cmd, 1, stdout=prompt_out, stderr="")
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=list_out, stderr="")
            if "uninstall" in cmd and "-y" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="Uninstalled\n", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch.object(cleaner.os, "name", "posix"),
            mock.patch.object(cleaner.shutil, "which", return_value="/usr/bin/flatpak"),
            mock.patch.object(cleaner.subprocess, "run", side_effect=fake_run),
        ):
            items_dry, reclaimed_dry, errs_dry = cleaner._inspect_and_clean_flatpak_user(apply=False)
            self.assertEqual(errs_dry, [])
            self.assertEqual(reclaimed_dry, 0)
            self.assertEqual(len(items_dry), 2)
            self.assertEqual(sum(it["bytes"] for it in items_dry), 1_100_000_000)
            self.assertFalse(any("-y" in c for c in calls))
            self.assertTrue(all("--user" in c for c in calls))
            self.assertFalse(any("sudo" in c for c in calls))

            # 2. Apply (`apply=True`) invokes `flatpak uninstall --user --unused -y --noninteractive`
            calls.clear()
            items_app, reclaimed_app, errs_app = cleaner._inspect_and_clean_flatpak_user(apply=True)
            self.assertEqual(errs_app, [])
            self.assertEqual(reclaimed_app, 1_100_000_000)
            self.assertTrue(all(it["reclaimed"] for it in items_app))
            self.assertTrue(any("-y" in c and "--user" in c for c in calls))


class TestCleanerFilesystemSafety(unittest.TestCase):
    def test_dry_run_default_and_apply_with_proton_guards_steam_running_and_shadercache_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)

            # 1. Trash (`files` + `info`)
            trash_f = home / ".local/share/Trash/files/old_capture.webm"
            trash_i = home / ".local/share/Trash/info/old_capture.webm.trashinfo"
            trash_f.parent.mkdir(parents=True)
            trash_i.parent.mkdir(parents=True)
            trash_f.write_bytes(b"V" * 4096)
            trash_i.write_bytes(b"I" * 128)

            # 2. Protons in Steam + Heroic + non-Proton tool (`SteamTinkerLaunch`)
            ct_dir = home / ".local/share/Steam/compatibilitytools.d"
            # Newest GE-Proton (numeric sort: 10-10 > 10-9!) -> MUST be protected even if unreferenced!
            p_newest = ct_dir / "GE-Proton10-10-x86_64"
            # Referenced via config.vdf CompatToolMapping (`GE-Proton10-8` internal ID in compatibilitytool.vdf)
            p_ref_steam = ct_dir / "GE-Proton10-8-custom"
            # Referenced via Heroic GamesConfig (`Proton - GE-Proton10-7`)
            p_ref_heroic = ct_dir / "GE-Proton10-7"
            # Truly unreferenced older GE-Proton (10-9 < 10-10!) -> RECLAIMABLE!
            p_unused = ct_dir / "GE-Proton10-9"
            # Non-Proton compatibility tool -> MUST NOT be touched!
            non_proton = ct_dir / "SteamTinkerLaunch"

            for d in (p_newest, p_ref_steam, p_ref_heroic, p_unused, non_proton):
                d.mkdir(parents=True)
                (d / "payload.bin").write_bytes(b"P" * 2048)

            (p_ref_steam / "compatibilitytool.vdf").write_text(
                '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton10-8"\n    {\n      "display_name" "GE-Proton10-8"\n    }\n  }\n}\n',
                encoding="utf-8",
            )

            cfg_vdf = home / ".local/share/Steam/config/config.vdf"
            cfg_vdf.parent.mkdir(parents=True)
            cfg_vdf.write_text(
                '"InstallConfigStore"\n{\n  "Software"\n  {\n    "Valve"\n    {\n      "Steam"\n      {\n'
                '        "CompatToolMapping"\n        {\n          "1091500"\n          {\n            "name" "GE-Proton10-8"\n          }\n        }\n'
                "      }\n    }\n  }\n}\n",
                encoding="utf-8",
            )

            # Heroic `GE-Proton-latest` + older unused Heroic Proton + GamesConfig referencing `Proton - GE-Proton10-7`
            h_pdir = home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"
            hp_latest = h_pdir / "GE-Proton-latest"
            hp_old = h_pdir / "Proton-cachyos-old"
            for d in (hp_latest, hp_old):
                d.mkdir(parents=True)
                (d / "proton").write_bytes(b"H" * 1024)

            h_gcfg = home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/GamesConfig/cp2077.json"
            h_gcfg.parent.mkdir(parents=True)
            h_gcfg.write_text(
                json.dumps({"cp2077": {"wineVersion": {"name": "Proton - GE-Proton10-7", "type": "proton"}}}),
                encoding="utf-8",
            )

            # 3. Steam caches: `downloading/`, `temp/`, `shadercache/` (installed + shortcut + offline SD + orphan), AND `compatdata/` save prefix!
            sapps = home / ".local/share/Steam/steamapps"
            (sapps / "appmanifest_1174180.acf").parent.mkdir(parents=True, exist_ok=True)
            (sapps / "appmanifest_1174180.acf").write_text('"AppState"\n{\n"appid" "1174180"\n}\n', encoding="utf-8")

            # Offline/unmounted microSD card in libraryfolders.vdf holding AppID `292030`
            (sapps / "libraryfolders.vdf").write_text(
                '"libraryfolders"\n{\n  "1"\n  {\n    "path" "/nonexistent_unmounted_sdcard_xyz"\n    "apps"\n    {\n      "292030" "50000"\n    }\n  }\n}\n',
                encoding="utf-8",
            )

            # Binary shortcuts.vdf holding non-Steam AppID `2554764693`
            sc_vdf = home / ".local/share/Steam/userdata/12345/config/shortcuts.vdf"
            sc_vdf.parent.mkdir(parents=True)
            sc_vdf.write_bytes(_build_binary_shortcuts_vdf([(2554764693, "Cyberpunk Heroic")]))

            dl_file = sapps / "downloading/depot_chunk.delta"
            tmp_file = sapps / "temp/staging_chunk.tmp"
            dl_file.parent.mkdir(parents=True)
            tmp_file.parent.mkdir(parents=True)
            dl_file.write_bytes(b"D" * 1000)
            tmp_file.write_bytes(b"T" * 500)

            sc_installed = sapps / "shadercache/1174180"
            sc_shortcut = sapps / "shadercache/2554764693"
            sc_offline_sd = sapps / "shadercache/292030"
            sc_orphan = sapps / "shadercache/999888"
            compat_orphan_saves = sapps / "compatdata/999888/pfx/drive_c/savegame.sav"
            for sc in (sc_installed, sc_shortcut, sc_offline_sd, sc_orphan):
                sc.mkdir(parents=True)
                (sc / "foz.bin").write_bytes(b"S" * 3000)
            compat_orphan_saves.parent.mkdir(parents=True)
            compat_orphan_saves.write_bytes(b"SAVE_DATA_NEVER_DELETE")

            # 4. Orphans in `~/Games/Heroic/` root vs real game subdirectory `~/Games/Heroic/Cyberpunk 2077/OptiScaler.ini`
            heroic_root = home / "Games/Heroic"
            orphan_ini = heroic_root / "OptiScaler.ini"
            orphan_json = heroic_root / ".decky-optiscaler.json"
            real_game_ini = heroic_root / "Cyberpunk 2077/bin/x64/OptiScaler.ini"
            real_game_ini.parent.mkdir(parents=True)
            orphan_ini.write_bytes(b"O" * 600)
            orphan_json.write_bytes(b"J" * 200)
            real_game_ini.write_bytes(b"[Upscalers]\nDx12Upscaler=ffx\n")

            # --- PASS A: Default Dry-Run with `steam_running=True` ---
            dry_res = cleaner.execute_local_clean(home_dir=home, steam_running=True, run_flatpak=False)
            self.assertTrue(dry_res["dry_run"])
            self.assertFalse(dry_res["applied"])
            self.assertEqual(dry_res["total_reclaimed_bytes"], 0)
            self.assertGreater(dry_res["total_reclaimable_bytes"], 0)
            # `downloading/` and `temp/` MUST be skipped while `steam_running=True`!
            self.assertTrue(any("downloading" in s and "Steam is running" in s for s in dry_res["skipped"]))
            # Every single file on disk MUST still exist after default dry-run!
            for must_exist in (trash_f, trash_i, p_unused, hp_old, dl_file, tmp_file, sc_orphan, orphan_ini, orphan_json):
                self.assertTrue(must_exist.exists(), f"Dry-run deleted {must_exist}!")

            # --- PASS B: `--apply` while `steam_running=True` still protects `downloading/` & `temp/`! ---
            app_steam_on = cleaner.execute_local_clean(
                only="caches", apply=True, home_dir=home, steam_running=True, run_flatpak=False
            )
            self.assertTrue(dl_file.exists())
            self.assertTrue(tmp_file.exists())
            # Orphaned shadercache 999888 was cleaned, while installed/shortcut/offline-SD shadercaches AND compatdata saves remain intact!
            self.assertFalse(sc_orphan.exists())
            self.assertTrue(sc_installed.exists())
            self.assertTrue(sc_shortcut.exists())
            self.assertTrue(sc_offline_sd.exists())
            self.assertTrue(compat_orphan_saves.exists())
            self.assertEqual(app_steam_on["categories"]["caches"]["reclaimed_bytes"], 3000)

            # --- PASS C: `--apply` across all categories with `steam_running=False` ---
            app_all = cleaner.execute_local_clean(
                apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertFalse(app_all["dry_run"])
            self.assertTrue(app_all["applied"])
            self.assertEqual(app_all["errors"], [])

            # Trash emptied, but `Trash/files` and `Trash/info` directories preserved!
            self.assertFalse(trash_f.exists())
            self.assertFalse(trash_i.exists())
            self.assertTrue((home / ".local/share/Trash/files").is_dir())
            self.assertTrue((home / ".local/share/Trash/info").is_dir())

            # Unreferenced Protons deleted; protected Protons & non-Proton tools untouched!
            self.assertFalse(p_unused.exists())
            self.assertFalse(hp_old.exists())
            self.assertTrue(p_newest.is_dir())
            self.assertTrue(p_ref_steam.is_dir())
            self.assertTrue(p_ref_heroic.is_dir())
            self.assertTrue(hp_latest.is_dir())
            self.assertTrue(non_proton.is_dir())

            # Stale `downloading/*` and `temp/*` emptied now that Steam is stopped, keeping parent dirs
            self.assertFalse(dl_file.exists())
            self.assertFalse(tmp_file.exists())
            self.assertTrue(dl_file.parent.is_dir())
            self.assertTrue(tmp_file.parent.is_dir())

            # Heroic root orphans deleted; real Cyberpunk OptiScaler.ini & compatdata saves untouched!
            self.assertFalse(orphan_ini.exists())
            self.assertFalse(orphan_json.exists())
            self.assertTrue(real_game_ini.is_file())
            self.assertTrue(compat_orphan_saves.is_file())

    def test_symlink_escape_protection_and_nested_dosdevices_non_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as home_td, tempfile.TemporaryDirectory() as outside_td:
            home = Path(home_td)
            outside = Path(outside_td)
            canary = outside / "precious_host_file.txt"
            canary_bytes = b"DO_NOT_TOUCH_OR_MEASURE" * 500
            canary.write_bytes(canary_bytes)

            trash_files = home / ".local/share/Trash/files"
            ct_dir = home / ".local/share/Steam/compatibilitytools.d"
            sc_dir = home / ".local/share/Steam/steamapps/shadercache"
            heroic_dir = home / "Games/Heroic"
            for d in (trash_files, ct_dir, sc_dir, heroic_dir):
                d.mkdir(parents=True)

            # Ensure a newer GE-Proton exists so `GE-Proton8-1-escape` wouldn't be protected as newest
            (ct_dir / "GE-Proton11-19").mkdir()

            escape_trash = trash_files / "escape_outside"
            escape_proton = ct_dir / "GE-Proton8-1-escape"
            escape_shader = sc_dir / "777777"
            escape_orphan = heroic_dir / "dxgi.dll"

            try:
                escape_trash.symlink_to(outside, target_is_directory=True)
                escape_proton.symlink_to(outside, target_is_directory=True)
                escape_shader.symlink_to(outside, target_is_directory=True)
                escape_orphan.symlink_to(canary)
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            # Also create a real directory inside Trash containing a nested `dosdevices/z:` symlink to `outside`
            trashed_pfx = trash_files / "old_wine_prefix"
            (trashed_pfx / "dosdevices").mkdir(parents=True)
            (trashed_pfx / "local.txt").write_bytes(b"12345")
            (trashed_pfx / "dosdevices/z_drive").symlink_to(outside, target_is_directory=True)

            res = cleaner.execute_local_clean(
                apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertEqual(res["errors"], [])
            # All 4 top-level escaping symlinks MUST be skipped and left untouched!
            self.assertEqual(len(res["skipped_details"]), 4)
            self.assertTrue(os.path.islink(escape_trash))
            self.assertTrue(os.path.islink(escape_proton))
            self.assertTrue(os.path.islink(escape_shader))
            self.assertTrue(os.path.islink(escape_orphan))

            # Meanwhile, the real trashed directory WAS removed by unlinking its nested symlink WITHOUT touching `outside/precious_host_file.txt`!
            self.assertFalse(trashed_pfx.exists())
            self.assertTrue(canary.is_file())
            self.assertEqual(canary.read_bytes(), canary_bytes)

    def test_referenced_proton_symlink_alias_protects_backing_target_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ct_dir = home / ".local/share/Steam/compatibilitytools.d"
            p_newest = ct_dir / "GE-Proton11-19"
            p_backed_by_pin = ct_dir / "GE-Proton10-1"
            p_backed_by_chain = ct_dir / "GE-Proton10-2"
            p_truly_unused = ct_dir / "GE-Proton9-20"
            for d in (p_newest, p_backed_by_pin, p_backed_by_chain, p_truly_unused):
                d.mkdir(parents=True)
                (d / "proton").write_bytes(b"P" * 1024)

            alias_pinned = ct_dir / "Proton-pinned"
            alias_mid = ct_dir / "Proton-chain-mid"
            alias_top = ct_dir / "Proton-chain-top"
            try:
                # Relative symlink (`Proton-pinned -> GE-Proton10-1`) + 2-hop symlink chain
                alias_pinned.symlink_to("GE-Proton10-1", target_is_directory=True)
                alias_mid.symlink_to("GE-Proton10-2", target_is_directory=True)
                alias_top.symlink_to("Proton-chain-mid", target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            # Reference `Proton-pinned` via Steam localconfig.vdf LaunchOptions and `Proton-chain-top` via config.vdf
            lc_vdf = home / ".local/share/Steam/userdata/12345/config/localconfig.vdf"
            lc_vdf.parent.mkdir(parents=True)
            lc_vdf.write_text(
                '"UserLocalConfigStore"\n{\n  "apps"\n  {\n    "1091500"\n    {\n'
                '      "LaunchOptions" "STEAM_COMPAT_TOOL_PATHS=/home/deck/.local/share/Steam/compatibilitytools.d/Proton-pinned %command%"\n'
                "    }\n  }\n}\n",
                encoding="utf-8",
            )
            cfg_vdf = home / ".local/share/Steam/config/config.vdf"
            cfg_vdf.parent.mkdir(parents=True)
            cfg_vdf.write_text(
                '"InstallConfigStore"\n{\n  "CompatToolMapping"\n  {\n    "292030"\n    {\n      "name" "Proton-chain-top"\n    }\n  }\n}\n',
                encoding="utf-8",
            )

            res = cleaner.execute_local_clean(
                only="protons", apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertEqual(res["errors"], [])
            # ONLY truly unreferenced `GE-Proton9-20` is deleted!
            self.assertFalse(p_truly_unused.exists())
            self.assertEqual(res["categories"]["protons"]["item_count"], 1)

            # Both symlink aliases AND their resolved backing directories (`GE-Proton10-1`, `GE-Proton10-2`) MUST survive!
            self.assertTrue(os.path.islink(alias_pinned))
            self.assertTrue(p_backed_by_pin.is_dir())
            self.assertTrue((alias_pinned / "proton").is_file())
            self.assertTrue(os.path.islink(alias_top))
            self.assertTrue(os.path.islink(alias_mid))
            self.assertTrue(p_backed_by_chain.is_dir())
            self.assertTrue(p_newest.is_dir())

    def test_cross_store_same_basename_proton_symlink_protects_steam_backing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            steam_ct = home / ".local/share/Steam/compatibilitytools.d"
            heroic_pt = home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"
            steam_newest = steam_ct / "GE-Proton11-19"
            steam_older_shared = steam_ct / "GE-Proton10-1"
            steam_unused = steam_ct / "GE-Proton9-20"
            for d in (steam_newest, steam_older_shared, steam_unused):
                d.mkdir(parents=True)
                (d / "proton").write_bytes(b"P" * 1024)
            heroic_pt.mkdir(parents=True)

            # Heroic's `GE-Proton10-1` shares the EXACT same basename as Steam's `GE-Proton10-1`!
            heroic_same_name_link = heroic_pt / "GE-Proton10-1"
            try:
                heroic_same_name_link.symlink_to(steam_older_shared, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            res = cleaner.execute_local_clean(
                only="protons", apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertEqual(res["errors"], [])
            # Only unreferenced `GE-Proton9-20` is deleted; BOTH Heroic's symlink AND Steam's `GE-Proton10-1` survive!
            self.assertFalse(steam_unused.exists())
            self.assertEqual(res["categories"]["protons"]["item_count"], 1)
            self.assertTrue(os.path.islink(heroic_same_name_link))
            self.assertTrue(steam_older_shared.is_dir())
            self.assertTrue((heroic_same_name_link / "proton").is_file())
            self.assertTrue(steam_newest.is_dir())

    def test_parent_symlink_alias_steam_root_intermediate_proton_hop_protected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            real_steam = home / ".local/share/Steam"
            steam_ct = real_steam / "compatibilitytools.d"
            heroic_pt = home / ".var/app/com.heroicgameslauncher.hgl/config/heroic/tools/proton"
            steam_newest = steam_ct / "GE-Proton11-19"
            steam_backed = steam_ct / "GE-Proton10-1"
            steam_unused = steam_ct / "GE-Proton9-20"
            for d in (steam_newest, steam_backed, steam_unused):
                d.mkdir(parents=True)
                (d / "proton").write_bytes(b"P" * 1024)
            heroic_pt.mkdir(parents=True)

            # Reproduce SteamOS `~/.steam/root -> ~/.local/share/Steam` parent directory symlink!
            dot_steam = home / ".steam"
            dot_steam.mkdir(parents=True)
            steam_root_alias = dot_steam / "root"
            proton_middle = steam_ct / "Proton-middle"
            heroic_latest = heroic_pt / "GE-Proton-latest"
            try:
                steam_root_alias.symlink_to(real_steam, target_is_directory=True)
                proton_middle.symlink_to("GE-Proton10-1", target_is_directory=True)
                # `GE-Proton-latest` points through the `~/.steam/root/...` parent symlink to `Proton-middle`!
                heroic_latest.symlink_to(
                    steam_root_alias / "compatibilitytools.d/Proton-middle",
                    target_is_directory=True,
                )
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            res = cleaner.execute_local_clean(
                only="protons", apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertEqual(res["errors"], [])
            # Only unreferenced `GE-Proton9-20` is deleted; `GE-Proton-latest`, `Proton-middle`, AND `GE-Proton10-1` ALL survive!
            self.assertFalse(steam_unused.exists())
            self.assertEqual(res["categories"]["protons"]["item_count"], 1)
            self.assertTrue(os.path.islink(heroic_latest))
            self.assertTrue(os.path.islink(proton_middle))
            self.assertTrue(steam_backed.is_dir())
            self.assertTrue((heroic_latest / "proton").is_file())
            self.assertTrue(steam_newest.is_dir())

    def test_quoted_proton_folder_with_spaces_in_localconfig_and_shortcuts_and_proc_steam_root_canonicalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            real_steam = home / ".local/share/Steam"
            steam_ct = real_steam / "compatibilitytools.d"
            p_newest = steam_ct / "GE-Proton11-19"
            p_backed_vdf = steam_ct / "GE-Proton10-1"
            p_backed_sc = steam_ct / "GE-Proton10-2"
            p_active_proc = steam_ct / "GE-Proton10-3"
            p_unused = steam_ct / "GE-Proton9-20"
            for d in (p_newest, p_backed_vdf, p_backed_sc, p_active_proc, p_unused):
                d.mkdir(parents=True)
                (d / "proton").write_bytes(b"P" * 1024)

            dot_steam = home / ".steam"
            dot_steam.mkdir(parents=True)
            steam_root_alias = dot_steam / "root"
            spaced_alias_vdf = steam_ct / "Proton pinned"
            spaced_alias_sc = steam_ct / "Proton shortcut custom"
            try:
                steam_root_alias.symlink_to(real_steam, target_is_directory=True)
                spaced_alias_vdf.symlink_to("GE-Proton10-1", target_is_directory=True)
                spaced_alias_sc.symlink_to("GE-Proton10-2", target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"OS symlink privilege unavailable: {exc}")

            # 1. localconfig.vdf VDF-escaped quoted path containing spaces: `".../compatibilitytools.d/Proton pinned/proton" run %command%`
            lc_vdf = real_steam / "userdata/12345/config/localconfig.vdf"
            lc_vdf.parent.mkdir(parents=True)
            vdf_runner = (steam_ct / "Proton pinned/proton").as_posix()
            lc_vdf.write_text(
                '"UserLocalConfigStore"\n{\n  "apps"\n  {\n    "1091500"\n    {\n'
                f'      "LaunchOptions" "\\"{vdf_runner}\\" run %command%"\n'
                "    }\n  }\n}\n",
                encoding="utf-8",
            )

            # 2. Binary shortcuts.vdf referencing quoted Proton folder with spaces
            sc_vdf = real_steam / "userdata/12345/config/shortcuts.vdf"
            sc_runner = (steam_ct / "Proton shortcut custom/proton").as_posix()
            sc_vdf.write_bytes(
                _build_binary_shortcuts_vdf([(2554764693, "Spaced Game", '"/games/g.exe"', f'"{sc_runner}" run %command%')])
            )

            # 3. Running `/proc/*/cmdline` process invoked via `~/.steam/root/compatibilitytools.d/GE-Proton10-3/proton`!
            proc_argv = [
                [
                    (steam_root_alias / "compatibilitytools.d/GE-Proton10-3/proton").as_posix(),
                    "waitforexitandrun",
                    "/games/active.exe",
                ]
            ]

            res = cleaner.execute_local_clean(
                only="protons",
                apply=True,
                home_dir=home,
                steam_running=False,
                run_flatpak=False,
                running_argv=proc_argv,
            )
            self.assertEqual(res["errors"], [])
            # ONLY truly unreferenced `GE-Proton9-20` is deleted!
            self.assertFalse(p_unused.exists())
            self.assertEqual(res["categories"]["protons"]["item_count"], 1)

            # Spaced aliases, their backing directories, and the `~/.steam/root`-invoked active Proton ALL survive!
            self.assertTrue(os.path.islink(spaced_alias_vdf))
            self.assertTrue(p_backed_vdf.is_dir())
            self.assertTrue(os.path.islink(spaced_alias_sc))
            self.assertTrue(p_backed_sc.is_dir())
            self.assertTrue(p_active_proc.is_dir())
            self.assertTrue(p_newest.is_dir())

    def test_existing_empty_unmounted_mountpoint_dir_preserves_offline_library_shadercaches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            sapps = home / ".local/share/Steam/steamapps"
            sapps.mkdir(parents=True)

            # 1. Existing empty mountpoint directory (`lp.is_dir()` is True, `(lp / "steamapps").is_dir()` is False!)
            empty_sd_mount = home / "mnt/sd_mount"
            empty_sd_mount.mkdir(parents=True)

            # 2. Existing mountpoint with empty stub `steamapps/` dir (`has_sapps` True, zero `appmanifest_*.acf` files)
            stub_usb_mount = home / "mnt/usb_mount"
            (stub_usb_mount / "steamapps").mkdir(parents=True)

            sd_path_vdf = str(empty_sd_mount).replace("\\", "\\\\")
            usb_path_vdf = str(stub_usb_mount).replace("\\", "\\\\")
            (sapps / "libraryfolders.vdf").write_text(
                '"libraryfolders"\n{\n'
                f'  "1"\n  {{\n    "path" "{sd_path_vdf}"\n    "apps"\n    {{\n      "999111" "40000"\n    }}\n  }}\n'
                f'  "2"\n  {{\n    "path" "{usb_path_vdf}"\n    "apps"\n    {{\n      "999222" "50000"\n    }}\n  }}\n'
                "}\n",
                encoding="utf-8",
            )

            sc_sd = sapps / "shadercache/999111"
            sc_usb = sapps / "shadercache/999222"
            sc_orphan = sapps / "shadercache/999333"
            for sc in (sc_sd, sc_usb, sc_orphan):
                sc.mkdir(parents=True)
                (sc / "cache.foz").write_bytes(b"C" * 2048)

            res = cleaner.execute_local_clean(
                only="caches", apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertEqual(res["errors"], [])
            # Offline mountpoint shadercaches MUST be preserved; only truly orphaned 999333 is deleted!
            self.assertTrue(sc_sd.is_dir())
            self.assertTrue(sc_usb.is_dir())
            self.assertFalse(sc_orphan.exists())
            self.assertEqual(res["categories"]["caches"]["item_count"], 1)

    def test_format_clean_report_no_color_and_preserves_only_flag_in_apply_hint(self) -> None:
        fake_res = {
            "dry_run": True,
            "applied": False,
            "selected": ["trash", "orphans"],
            "total_items": 2,
            "total_reclaimable_bytes": 1048576,
            "total_reclaimed_bytes": 0,
            "categories": {
                "trash": {
                    "selected": True,
                    "item_count": 1,
                    "reclaimable_bytes": 1048000,
                    "reclaimed_bytes": 0,
                    "items": [{"path": "/home/deck/.local/share/Trash/files/a.bin", "display_path": "~/.local/share/Trash/files/a.bin", "bytes": 1048000}],
                },
                "protons": {"selected": False, "item_count": 0, "reclaimable_bytes": 0, "reclaimed_bytes": 0, "items": []},
                "flatpak": {"selected": False, "item_count": 0, "reclaimable_bytes": 0, "reclaimed_bytes": 0, "items": []},
                "caches": {"selected": False, "item_count": 0, "reclaimable_bytes": 0, "reclaimed_bytes": 0, "items": []},
                "orphans": {
                    "selected": True,
                    "item_count": 1,
                    "reclaimable_bytes": 576,
                    "reclaimed_bytes": 0,
                    "items": [{"path": "/home/deck/Games/Heroic/OptiScaler.ini", "display_path": "~/Games/Heroic/OptiScaler.ini", "bytes": 576}],
                },
            },
            "protected": [],
            "skipped": [],
            "skipped_details": [],
            "errors": [],
        }
        rep = cleaner.format_clean_report("deck@192.168.0.228", fake_res, no_color=True)
        self.assertNotIn("\x1b[", rep)
        self.assertIn("Storage Clean Plan [DRY-RUN]", rep)
        self.assertIn("steamos-tune clean deck@192.168.0.228 --only trash,orphans --apply", rep)
        self.assertNotIn("protons", rep)

    @unittest.skipUnless(os.name != "nt", "requires POSIX symlink permissions")
    def test_colon_separated_absolute_steam_compat_tool_paths_protects_all_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            steam_root = home / ".local/share/Steam"
            ctd = steam_root / "compatibilitytools.d"
            cfg_dir = steam_root / "userdata/12345/config"
            ctd.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)

            p_aux = ctd / "Proton auxiliary"
            p_old = ctd / "GE-Proton10-1"
            p_new = ctd / "GE-Proton11-19"
            p_unused = ctd / "GE-Proton9-20"
            for d in (p_aux, p_old, p_new, p_unused):
                d.mkdir(parents=True)
                (d / "proton").write_bytes(b"P" * 4096)
            p_pinned = ctd / "Proton pinned"
            os.symlink(str(p_old), str(p_pinned))

            compat_paths = f"{p_aux}:{p_pinned}"
            vdf_lo = f'STEAM_COMPAT_TOOL_PATHS=\\"{compat_paths}\\" %command%'
            (cfg_dir / "localconfig.vdf").write_text(
                '"UserLocalConfigStore"\n{\n  "Software"\n  {\n    "Valve"\n    {\n      "Steam"\n      {\n        "apps"\n        {\n          "1091500"\n          {\n            "LaunchOptions" "'
                + vdf_lo
                + '"\n          }\n        }\n      }\n    }\n  }\n}\n',
                encoding="utf-8",
            )

            res = cleaner.execute_local_clean(
                only="protons", apply=True, home_dir=home, steam_running=False, run_flatpak=False
            )
            self.assertEqual(res["errors"], [])
            # Both colon-separated absolute entries AND backing target GE-Proton10-1 MUST survive!
            self.assertTrue(p_aux.is_dir())
            self.assertTrue(p_pinned.is_symlink())
            self.assertTrue(p_old.is_dir())
            self.assertTrue(p_new.is_dir())
            self.assertFalse(p_unused.exists())


if __name__ == "__main__":
    unittest.main()
