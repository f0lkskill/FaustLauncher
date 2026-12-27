"""Isolated offline regression checks. Never start the real game, plugins or login services."""

# ruff: noqa: E402 -- allow direct execution from a source checkout
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import unittest
import zipfile
from contextlib import ExitStack, chdir, closing
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from functions.base.common import deploy, json_io
from functions.base.config import settings_manager
from functions.base.player_core import user_status
from functions.launcher import presentation, workbench
from functions.launcher.__main__ import LIMIT, Server
from functions.launcher.preferences import (
    desktop_options,
    game_folder,
    save_options,
)
from functions.launcher.service import Service


class Isolated(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(chdir(self.root))
        stack.enter_context(patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")}))
        stack.enter_context(
            patch("socket.socket.connect", side_effect=AssertionError("unexpected connection"))
        )
        config = self.root / "config"
        config.mkdir()
        self.file = config / "settings.json"
        shutil.copyfile(ROOT / "config/settings.json", self.file)
        self.manager = settings_manager.SettingsManager(self.file)
        stack.enter_context(patch.object(settings_manager, "_settings_manager", self.manager))
        self.api = Service(self.root, lambda *_: None, self.manager)
        self.addCleanup(self.api.runtime.close)

    def game(self):
        folder = self.root / "Steam" / "边狱巴士"
        folder.mkdir(parents=True)
        (folder / "LimbusCompany.exe").touch()
        return folder

    def manifest(self, kind, name, **extra):
        target = self.root / (kind + "s") / name / (kind + "_info.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        json_io.write_json(target, {"name": name, **extra})
        return target


class Configuration(Isolated):
    def test_no_display_or_network_on_boot(self):
        with patch.object(self.api.runtime, "api", side_effect=AssertionError("host started")):
            result = self.api.snapshot()
            self.assertTrue(result["settings"])
            self.assertIsNone(result["player"]["stamina"])
            self.assertIsNone(result["player"]["level"])
            self.assertNotIn("login_sig", json.dumps(result))
            self.assertFalse(
                {"ai_app_key", "mems", "steam_launch_with_launcher"}
                & {f["key"] for f in result["settings"]}
            )
            self.assertIsNone(self.api.runtime._api)

    def test_compatibility_keys_and_noop(self):
        self.manager.settings["plugin"] = {"value": {"nested": [1]}}
        self.manager.save_settings()
        self.api.preferences.commit({"user_name": "测试甲"})
        saved = json_io.read_json(self.file)
        self.assertEqual(saved["plugin"]["value"]["nested"], [1])
        self.assertEqual(saved["user_name"]["value"], "测试甲")
        self.assertEqual(json_io.read_json(str(self.file) + ".bak")["plugin"], saved["plugin"])
        with patch.object(self.manager, "save_settings", side_effect=AssertionError("duplicate write")):
            self.api.preferences.commit({"user_name": "测试甲"})
        self.manager.get_all_settings()["plugin"]["value"]["nested"].clear()
        self.assertEqual(self.manager.get_setting("plugin"), {"nested": [1]})

    def test_validate_before_writing(self):
        before = self.file.read_bytes()
        for key, value in (
            ("mod_loader_threads", 11),
            ("mod_loader_threads", 1.25),
            ("translate_source", -1),
            ("translate_source", True),
            ("enable_mods", "false"),
            ("mems", {}),
            ("ai_app_key", "a"),
            ("game_path", ""),
            ("bg_color", None),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.api.preferences.commit({"user_name": "never", key: value})
        self.assertEqual(before, self.file.read_bytes())
        self.assertNotEqual(self.manager.get_setting("user_name"), "never")

    def test_failed_atomic_save_keeps_previous_file(self):
        original = self.file.read_bytes()
        nickname = self.manager.get_setting("user_name")
        with patch.object(json_io.os, "replace", side_effect=PermissionError("locked")):
            self.assertFalse(self.manager.commit_changes({"user_name": "lost"}))
        self.assertEqual(nickname, self.manager.get_setting("user_name"))
        self.assertEqual(original, self.file.read_bytes())
        self.assertFalse(list(self.file.parent.glob("*.tmp")))

    def test_rollback_on_exception(self):
        old = self.manager.get_setting("enable_mods")
        with (
            patch.object(self.manager, "save_settings", side_effect=OSError("disk")),
            self.assertRaises(OSError),
        ):
            self.manager.commit_changes({"enable_mods": not old})
        self.assertEqual(old, self.manager.get_setting("enable_mods"))

    def test_restore_from_backup(self):
        self.manager.commit_changes({"user_name": "备份"})
        self.manager.commit_changes({"user_name": "新值"})
        self.file.write_text("broken", encoding="utf8")
        restored = settings_manager.SettingsManager(self.file)
        self.assertEqual(restored.get_setting("user_name"), "备份")
        self.assertEqual(json_io.read_json(self.file)["user_name"]["value"], "备份")

    def test_preserve_bom_and_format(self):
        self.file.write_bytes(b"\xef\xbb\xbf" + self.file.read_bytes())
        self.manager.load_settings()
        self.assertTrue(self.manager.commit_changes({"user_name": "新名字"}))
        self.assertTrue(self.file.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_path_picker_handles_windows_variants(self):
        folder = self.game()
        for path in (folder, folder.parent, folder / "LimbusCompany.exe"):
            self.assertEqual(Path(game_folder(str(path))), folder)
        other = folder.parent / "Other"
        other.mkdir()
        (other / "LimbusCompany.exe").touch()
        with self.assertRaises(ValueError):
            game_folder(str(folder.parent))
        result = self.api.dispatch(
            "save", {"changes": {"game_path": str(folder / "LimbusCompany.exe")}}
        )
        self.assertTrue(result["game"]["ready"])
        self.assertEqual(Path(result["game"]["path"]), folder)

    def test_user_preferences_do_not_replace_progress(self):
        user_status.set_section("user", {"game_launches": 32})
        save_options({"parallax": False, "reduce_motion": True})
        self.assertFalse(desktop_options()["parallax"])
        self.assertTrue(desktop_options()["reduce_motion"])
        self.assertEqual(user_status.get_section("user"), {"game_launches": 32})
        with self.assertRaises(ValueError):
            save_options({"skip_login": 1})


class FilesAndProfiles(Isolated):
    def test_library_cache_and_malformed_entry(self):
        a = self.manifest("addon", "依赖", permanent=True, settings={"enable": False})
        b = self.manifest("mod", "Mod", requires=["依赖", "未安装"])
        with patch("functions.launcher.library.read_json", wraps=json_io.read_json) as read:
            items = self.api.library.scan()
            self.assertEqual(read.call_count, 2)
            self.assertTrue(items[0]["enabled"])
            self.assertEqual(items[1]["missing"], ["未安装"])
            self.api.library.scan()
            self.assertEqual(read.call_count, 2)
            a.write_text("{", encoding="utf8")
            items = self.api.library.scan()
            self.assertEqual(read.call_count, 3)
            self.assertIn("error", items[0])
            self.assertEqual(len(items), 2)
            self.assertTrue(b.is_file())

    def test_character_settings_and_installed_art(self):
        fields = {f["key"]: f for f in self.api.snapshot()["settings"]}
        self.assertEqual(fields["char_enabled"]["page"], "外观")
        self.assertEqual(fields["char_appear_interval"]["type"], "range2")
        key = "char_speech_interval"
        for invalid in [[0, 15], [2, 61], [10, 5], [10, True], [3], [10, 10.25], "2,4"]:
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                self.api.preferences.commit({key: invalid})
        self.api.preferences.commit({key: [5, 11]})
        self.assertEqual(json_io.read_json(self.file)[key]["value"], [5, 11])
        self.assertEqual(json_io.read_json(self.file)[key]["page"], "其它")
        art = self.root / "_internal" / "assets" / "images" / "character"
        art.mkdir(parents=True)
        (art / "sample.PNG").write_bytes(b"fixture")
        (art / "skip.txt").touch()
        json_io.write_json(
            self.file.parent / "character_greetings.json", {"Sample.png": ["一句", 24, " ", "二句"]}
        )
        self.assertEqual(
            self.api.snapshot()["characters"],
            [{"image": str(art / "sample.PNG"), "lines": ["一句", "二句"]}],
        )
        self.assertFalse(self.api.dispatch("save", {"changes": {"char_enabled": False}})["characters"])
        with patch.object(
            presentation, "try_read_json", side_effect=AssertionError("should not load art")
        ):
            self.assertEqual(presentation.characters(self.root, self.manager), [])
        self.assertTrue(self.api.dispatch("save", {"changes": {"char_enabled": True}})["characters"])

    def test_resource_enable_and_required_guard(self):
        self.manifest("addon", "shared", permanent=True)
        mod = self.manifest("mod", "星空", settings={"enable": False, "keep": 6})
        with self.assertRaises(ValueError):
            self.api.dispatch("toggle", {"kind": "addon", "key": "shared", "enabled": False})
        self.api.dispatch("toggle", {"kind": "mod", "key": "星空", "enabled": True})
        self.assertEqual(json_io.read_json(mod)["settings"], {"enable": True, "keep": 6})
        for key in ("", "..", "../x", "a\\b", "C:"):
            with self.assertRaises(ValueError):
                self.api.library.path("mod", key)

    def test_cached_level_and_stamina_are_account_scoped(self):
        from functions.base.player_core import user_player

        now = datetime.now(timezone.utc).isoformat()
        user = {"user_id": "SYNTHETIC-A"}
        user_status.set_section("user", user)
        db_path = Path(user_status.status_dir()) / "player.db"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE profiles (account TEXT PRIMARY KEY,payload TEXT)")
            payload = {
                "profile": {"name": "Sample", "level": 12, "steam_seconds": None, "steam_accounts": 0},
                "captured_at": now,
                "resources": [["stamina", 63]],
            }
            db.execute(
                "INSERT INTO profiles VALUES (?,?)", (user_player._account(user), json.dumps(payload))
            )
            db.commit()
        self.manager.set_setting("enable_local_player", True)
        summary = self.api.dispatch("player", {})
        self.assertEqual((summary["level"], summary["stamina"], summary["maximum"]), (12, 63, 88))
        self.manager.set_setting("enable_local_player", False)
        self.assertIsNone(self.api.dispatch("player", {})["level"])
        self.manager.set_setting("enable_local_player", True)
        user_status.set_section("user", {"user_id": "SYNTHETIC-B"})
        self.assertIsNone(self.api.dispatch("player", {})["level"])

    def test_manual_files_and_cleanup(self):
        file = self.root / "demo.carra2"
        file.write_bytes(b"test fixture")
        rows = workbench.manual_mods("import", path=str(file))
        self.assertTrue(rows[0]["enabled"])
        rows = workbench.manual_mods("toggle", key=rows[0]["key"])
        self.assertFalse(rows[0]["enabled"])
        self.assertEqual(workbench.manual_mods("delete", key=rows[0]["key"]), [])
        self.assertTrue(file.is_file())

    def test_patch_roundtrip_and_stale_edits(self):
        source = self.root / "lang" / "sample.json"
        source.parent.mkdir()
        source.write_text('{"text":"原文"}', encoding="utf8")
        editor = workbench.Editor(self.root)
        self.assertIn("sample.json", editor.files()["files"])
        with self.assertRaises(ValueError):
            editor.dispatch("open", file="../config/settings.json")
        row = editor.dispatch("open", file="sample.json")["rows"][-1]
        self.assertEqual(row["v"], "原文")
        editor.dispatch("create", marker="手动")
        args = {"file": "sample.json", "field": row["p"], "value": "译文", "previous": "原文"}
        result = editor.dispatch("save", **args)
        self.assertEqual(result["rows"][-1]["v"], "译文")
        self.assertEqual(json_io.read_json(source)["text"], "原文")
        self.assertTrue((source.parent / "changes_手动.json").is_file())
        with self.assertRaises(ValueError):
            editor.dispatch("save", **args)
        new = workbench.Editor(self.root)
        new.files()
        self.assertEqual(new.dispatch("open", file="sample.json")["rows"][-1]["v"], "译文")

    def test_layer_state_cannot_succeed_on_io_failure(self):
        from functions.pages.tools.custom_translation_window import (
            LAYER_STATE_FILE,
            TranslationEngine,
        )

        root = self.root / "lang"
        engine = TranslationEngine(str(root))
        initial = engine.list_layers()
        original = os.replace

        def locked(src, dst):
            if Path(dst).name == LAYER_STATE_FILE:
                raise PermissionError("locked")
            original(src, dst)

        with patch.object(os, "replace", side_effect=locked):
            self.assertFalse(engine.create_layer("test")["ok"])
        self.assertEqual(engine.list_layers(), initial)
        self.assertFalse((root / "changes_test.json").exists())
        self.assertTrue(engine.create_layer("test")["ok"])
        with patch.object(os, "replace", side_effect=locked):
            self.assertFalse(engine.set_active_layer("")["ok"])
            self.assertFalse(engine.set_layer_disabled("test", True)["ok"])
            self.assertFalse(engine.rename_layer("test", "other")["ok"])
            self.assertFalse(engine.delete_layer("test")["ok"])
        self.assertTrue((root / "changes_test.json").is_file())
        self.assertFalse((root / "changes_other.json").exists())
        self.assertEqual(engine.list_layers(), TranslationEngine(str(root)).list_layers())
        self.assertTrue(engine.set_layer_disabled("test", True)["ok"])

    def test_concurrent_editor_does_not_overwrite_other_changes(self):
        folder = self.root / "lang"
        folder.mkdir()
        file = folder / "sample.json"
        json_io.write_json(file, {"text": "原文"})
        editor = workbench.Editor(self.root)
        editor.files()
        row = editor.dispatch("open", file="sample.json")["rows"][-1]
        other = folder / "changes_external.json"
        json_io.write_json(other, {"sample.json": {"text": "他处修改"}})
        before = other.read_bytes()
        with self.assertRaisesRegex(ValueError, "别处修改"):
            editor.dispatch(
                "save", file="sample.json", field=row["p"], previous=row["v"], value="旧窗口"
            )
        self.assertEqual(other.read_bytes(), before)
        self.assertFalse((folder / "changes.json").exists())

    def test_install_failure_does_not_damage_resource(self):
        target = self.root / "installed"
        source = self.root / "incoming"
        target.mkdir()
        source.mkdir()
        (target / "old").touch()
        with self.assertRaises(ValueError):
            deploy.replace_tree(source, target)
        (source / "new").touch()
        original = os.replace

        def locked(src, dst):
            if Path(src).name == "new":
                raise PermissionError("locked")
            original(src, dst)

        with patch.object(deploy.os, "replace", side_effect=locked), self.assertRaises(PermissionError):
            deploy.replace_tree(source, target)
        self.assertTrue((target / "old").exists())
        deploy.replace_tree(source, target)
        self.assertTrue((target / "new").exists())
        self.assertFalse((target / "old").exists())
        self.assertEqual(list(self.root.glob(".faust-stage-*")), [])

    def test_rollback_failure_preserves_a_locatable_backup(self):
        target = self.root / "installed"
        source = self.root / "incoming"
        target.mkdir()
        source.mkdir()
        (source / "new").touch()
        (target / "old").touch()
        replace = os.replace

        def locked(src, dst):
            if Path(dst) == target:
                raise PermissionError("locked")
            return replace(src, dst)

        with (
            patch.object(deploy.os, "replace", side_effect=locked),
            self.assertRaises(OSError) as raised,
        ):
            deploy.replace_tree(source, target)
        backup = next(self.root.glob(".faust-stage-*/old"))
        self.assertIn(str(backup), str(raised.exception))
        self.assertTrue((backup / "old").exists())
        self.assertTrue((source / "new").exists())

    def test_optional_resource_retries_and_caches_only_a_success(self):
        from functions.web_update import update_resource, zeroasso_download

        spec = {"fixture": {"version_info": "2", "url": "mock", "name": "Demo"}}
        attempts = []

        def download(gui, folder, files, close):
            attempts.append(folder)
            (Path(folder) / ("bad" if len(attempts) == 1 else "ok")).touch()
            return len(attempts) > 1

        with (
            patch.object(update_resource, "_catalog", return_value=spec),
            patch.object(zeroasso_download, "download_and_extract_gui", side_effect=download),
        ):
            for _ in range(2):
                update_resource.check_resource_update(SimpleNamespace(is_downloading=True))
        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(*attempts)
        folder = self.root / "resources"
        self.assertTrue((folder / "fixture/ok").is_file())
        self.assertFalse((folder / "fixture/bad").exists())
        self.assertEqual(
            json_io.read_json(folder / "resource_info.json")["fixture"],
            {"name": "Demo", "version_info": "2"},
        )

    def test_failed_optional_update_retains_previous_version(self):
        from types import SimpleNamespace

        from functions.web_update import update_resource, zeroasso_download

        folder = self.root / "resources" / "demo"
        folder.mkdir(parents=True)
        (folder / "previous").touch()
        spec = {"demo": {"version_info": "2", "url": "mock", "name": "Demo"}}
        with (
            patch.object(update_resource, "_catalog", return_value=spec),
            patch.object(zeroasso_download, "download_and_extract_gui", return_value=False) as mocked,
        ):
            gui = SimpleNamespace(is_downloading=True)
            update_resource.check_resource_update(gui)
            self.assertFalse(gui.is_downloading)
            self.assertEqual(mocked.call_count, 3)
        self.assertTrue((folder / "previous").exists())
        self.assertFalse((folder.parent / "resource_info.json").exists())

    def test_font_and_gradient_validation(self):
        font = self.root / "fake.ttf"
        font.write_bytes(b"not a font")
        with self.assertRaises(ValueError):
            workbench.fonts(self.root, "context", str(font))
        with self.assertRaises(ValueError):
            workbench.gradient("x", "#wrong", "#112233", 1)
        self.assertIn("色", workbench.gradient("色彩", "#ffffff", "#2288ff", 1))

    def test_offline_achievements_do_not_start_skin_sync(self):
        user_status.set_section("user", {"completed_achievements": {"value": ["ach_steam"]}})
        with patch(
            "functions.base.player_core.user_system.load_user",
            side_effect=AssertionError("side effect"),
        ):
            achievements = presentation.achievements()
        self.assertTrue(next(row["completed"] for row in achievements if row["id"] == "ach_steam"))


class Pipeline(Isolated):
    """Use the actual download worker and pipeline with offline file fixtures."""

    def setUp(self):
        super().setUp()
        from functions.base.game import game_launcher, load_mod
        from functions.fancy import bubble_transfer
        from functions.pages.app import page_loader
        from functions.pages.download.headless_gui import HeadlessDownloadGUI
        from functions.web_update import update_resource
        from functions.web_update import zeroasso_download as zd

        stack = ExitStack()
        self.addCleanup(stack.close)
        self.manager.commit_changes(
            {
                "game_path": str(self.game()),
                "translate_source": 0,
                "check_translate_update": True,
                "translate_download_way": 0,
            }
        )
        self.zd = zd
        self.loader = page_loader
        self.addCleanup(page_loader.clear_cancel)
        self.events = []
        self.api.runtime.emit = lambda *args: self.events.append(args)
        api = SimpleNamespace(core=SimpleNamespace(addon_manager=None))
        stack.enter_context(patch.object(self.api.runtime, "api", return_value=api))
        stack.enter_context(patch.object(self.api.runtime, "with_plugins", return_value=api))
        stack.enter_context(patch.object(load_mod, "_game_is_running", return_value=False))
        stack.enter_context(patch.object(zd, "_PROJECT_ROOT", str(self.root)))
        stack.enter_context(patch.object(zd, "_web_progress", self.api.runtime.progress, create=True))
        self.start = stack.enter_context(
            patch.object(game_launcher, "GameLauncher")
        ).return_value.launch
        self.start.return_value = True
        self.sync = stack.enter_context(patch.object(page_loader, "sync_cloud_resources"))
        self.transfer = stack.enter_context(patch.object(bubble_transfer, "main"))
        stack.enter_context(patch.object(update_resource, "_catalog", return_value={}))
        stack.enter_context(
            patch.object(
                zd,
                "DownloadGUI",
                side_effect=lambda parent, *args, **kwargs: HeadlessDownloadGUI(*args, **kwargs),
            )
        )
        stack.enter_context(
            patch.object(
                zd,
                "main_gui",
                side_effect=lambda parent, folder: HeadlessDownloadGUI(
                    folder, download_func=zd.download_and_extract_gui
                ),
            )
        )
        self.fetch = stack.enter_context(
            patch.object(zd, "get_download_path_ByLanzouyun", return_value=("fixture", "20261227"))
        )
        self.copy = stack.enter_context(
            patch.object(zd, "download_file_with_gui", side_effect=self.fake_download)
        )
        self.installed = self.root / "lang" / "LLC_zh-CN"
        self.installed.mkdir(parents=True)
        (self.installed / "old").touch()
        self.font = self.root / "assets/Font/Context/ChineseFont.ttf"
        self.font.parent.mkdir(parents=True)
        self.font.touch()

    @staticmethod
    def fake_download(url, filename, gui, label):
        with zipfile.ZipFile(filename, "w") as archive:
            prefix = "LimbusCompany_Data/Lang/LLC_zh-CN/"
            archive.writestr(prefix + "dialogue.json", json.dumps({"line": "original" * 150}))
            archive.writestr(
                prefix + "info/version.json", '{"version":"20261227","platform":"zeroasso"}'
            )
        return True

    def test_all_four_source_indices(self):
        for index, name in enumerate(
            (
                "get_download_path_ByLanzouyun",
                "get_download_path_ByGhProxy",
                "get_download_path_ByNote",
                "get_github_release_url",
            )
        ):
            self.manager.set_setting("translate_download_way", index)
            with (
                self.subTest(name=name),
                patch.object(self.zd, name, return_value=("local", "1")) as choice,
            ):
                self.assertEqual(
                    self.zd._zero_release(SimpleNamespace(is_downloading=True)), ("local", "1")
                )
                choice.assert_called_once_with()

    def test_failed_translation_never_reported_as_font_success(self):
        self.copy.side_effect = None
        self.copy.return_value = False
        with self.assertRaisesRegex(RuntimeError, "汉化包下载失败"):
            self.api.dispatch("launch", {})
        self.start.assert_not_called()
        self.sync.assert_not_called()
        self.assertTrue((self.installed / "old").exists())
        self.assertFalse(self.loader.downloading)
        self.assertEqual(list(self.installed.parent.glob(".translation-*")), [])

    def test_empty_translation_payload_is_not_an_update(self):
        def unrelated(url, filename, *_):
            with zipfile.ZipFile(filename, "w") as archive:
                archive.writestr("unrelated.txt", "!" * 1500)
            return True

        self.copy.side_effect = unrelated
        with self.assertRaisesRegex(RuntimeError, "汉化包下载失败"):
            self.api.dispatch("translate", {})
        self.assertTrue((self.installed / "old").exists())

    def test_update_keeps_stale_directory_separate_and_skips_current_version(self):
        leftover = self.installed.parent / "LimbusCompany_Data/Lang/LLC_zh-CN"
        leftover.mkdir(parents=True)
        (leftover / "stale").touch()
        result = self.api.dispatch("translate", {})
        self.assertEqual(result["message"], "汉化检查完成")
        self.assertTrue((self.installed / "dialogue.json").exists())
        self.assertFalse((self.installed / "old").exists())
        self.assertFalse((self.installed / "stale").exists())
        self.assertTrue((leftover / "stale").exists())
        self.assertTrue(self.transfer.called)
        self.copy.reset_mock()
        self.api.dispatch("translate", {})
        self.copy.assert_not_called()
        self.start.assert_not_called()

    def test_ourplay_failure_then_retry(self):
        from functions.web_update import ourplay_download

        self.manager.set_setting("translate_source", 1)
        target = self.installed.parent / "OurPlayHanHua"
        target.mkdir()
        (target / "old").touch()

        def prepare(*args, **kwargs):
            folder = self.root / "expanded"
            (folder / "Font" / "Title").mkdir(parents=True)
            (folder / "Font" / "Title" / "unused.ttf").touch()
            (folder / "dialogue.json").write_text("{}", encoding="utf8")
            return str(folder), str(folder)

        with (
            patch.object(
                ourplay_download, "get_ourplay_download_info", return_value=("fixture", "", 0, "12")
            ),
            patch.object(ourplay_download, "prepare_ourplay_dir", side_effect=prepare),
        ):
            with (
                patch.object(deploy.shutil, "copytree", side_effect=PermissionError("locked")),
                self.assertRaisesRegex(RuntimeError, "汉化包下载失败"),
            ):
                self.api.dispatch("translate", {})
            self.assertTrue((target / "old").is_file())
            self.assertFalse((target / "info/version.json").is_file())
            self.assertFalse((self.root / "expanded").exists())
            self.api.runtime.reset()
            self.api.dispatch("translate", {})
        self.assertFalse((target / "old").exists())
        self.assertFalse((target / "Font/Title/unused.ttf").exists())
        self.assertEqual(
            json_io.read_json(target / "info/version.json"),
            {"version": "12", "platform": "ourplay_normal"},
        )

    def test_disabled_auto_update_and_launch_failure(self):
        self.manager.set_setting("check_translate_update", False)
        self.api.dispatch("launch", {})
        self.start.assert_called_once()
        self.sync.assert_called_once()
        self.fetch.assert_not_called()
        self.start.return_value = False
        with self.assertRaisesRegex(RuntimeError, "未能启动游戏"):
            self.api.dispatch("launch", {})
        self.api.runtime.reset()
        self.api.dispatch("translate", {})
        self.fetch.assert_called_once()

    def test_cancel_waits_for_download_then_releases_guard(self):
        copying = threading.Event()
        stopped = threading.Event()
        errors = []

        def download(url, filename, gui, label):
            copying.set()
            for _ in range(150):
                if not gui.is_downloading:
                    stopped.set()
                    return False
                stopped.wait(0.01)
            return False

        self.copy.side_effect = download

        def run():
            try:
                self.api.dispatch("launch", {})
            except Exception as exc:
                errors.append(exc)

        job = threading.Thread(target=run)
        job.start()
        self.assertTrue(copying.wait(3))
        self.assertFalse(self.loader.download_and_launch(need_run_game=True))
        self.api.runtime.cancel()
        job.join(3)
        self.assertFalse(job.is_alive())
        self.assertTrue(stopped.is_set())
        self.assertEqual(str(errors[0]), "已取消。")
        self.assertTrue((self.installed / "old").exists())
        self.start.assert_not_called()
        self.assertFalse(self.loader.is_cancel_requested())
        self.api.runtime.reset()
        self.copy.side_effect = self.fake_download
        self.api.dispatch("translate", {})
        self.assertTrue((self.installed / "dialogue.json").exists())

    def test_late_cancel_cannot_abort_next_pipeline(self):
        self.api.runtime.cancel()
        self.assertFalse(self.loader.is_cancel_requested())
        self.api.runtime.reset()
        result = self.api.dispatch("translate", {})
        self.assertIn("检查完成", result["message"])


class Catalog(Isolated):
    def test_page_metadata_and_author_links(self):
        from functions.launcher.library import profile

        row = profile(
            "addon",
            "Demo",
            {
                "name": "Demo",
                "authors": {"A": "https://example.com/", "B": "bad"},
                "is_new": True,
                "tags": ["汉化", "汉化"],
                "download_count": 127,
            },
        )
        self.assertTrue(row["is_new"])
        self.assertEqual(row["tags"], ["汉化"])
        self.assertEqual(row["download_count"], 127)
        self.assertEqual(
            row["authors"], [{"name": "A", "url": "https://example.com/"}, {"name": "B", "url": ""}]
        )
        self.assertTrue(profile("mod", "tag", {"tags": ["新发布"]})["is_new"])
        self.assertEqual(profile("mod", "bad", {"download_count": -1})["download_count"], 0)

    def test_read_all_catalog_pages_once_and_reject_incomplete_data(self):
        from functions.web_update.web_trigger import WebTrigger

        trigger = WebTrigger()
        pages = [{"total_page": 2}, [{"name": "A"}], {"items": [{"name": "B"}]}]
        with patch.object(trigger, "_get_note_info", return_value=pages) as get:
            self.assertEqual(trigger.fetch_all_addon_info(True), [[{"name": "A"}], [{"name": "B"}]])
            get.assert_called_once_with(trigger.addon_info, allow_refresh=True)
        for invalid in ({}, [{"total_page": 2}, []], [{"total_page": 1}, None]):
            with (
                self.subTest(invalid=invalid),
                patch.object(trigger, "_get_note_info", return_value=invalid),
                self.assertRaises(ValueError),
            ):
                trigger.fetch_all_mod_info()

    def test_background_icons_match_urls_and_survive_a_second_request(self):
        from io import BytesIO

        from PIL import Image

        from functions.base.common import icon_fetch

        store = self.api.icons
        image = BytesIO()
        Image.new("RGBA", (40, 40), (205, 148, 32, 255)).save(image, format="PNG")
        offline = threading.Event()
        responses = []
        row = {"name": "示例"}
        store.describe(row, "https://example.com/image.png")

        def publish(data):
            responses.append(data)
            offline.set()

        with patch.object(icon_fetch, "download_image", return_value=image.getvalue()) as downloader:
            store.request([row["icon_ref"], "https://invalid.invalid/other"], publish)
            self.assertTrue(offline.wait(3))
            store.describe(row, "https://example.com/image.png")
            self.assertEqual(responses[0]["path"], row["icon"])
            self.assertTrue(Path(row["icon"]).is_file())
            self.assertEqual(downloader.call_count, 1)
            changed = {"name": "示例"}
            store.describe(changed, "https://example.com/new.png")
            self.assertNotIn("icon", changed)
            self.assertNotEqual(row["icon_ref"], changed["icon_ref"])
            invalid = {"name": "Bad"}
            store.describe(invalid, "file:///demo")
            self.assertNotIn("icon_ref", invalid)
            with self.assertRaises(ValueError):
                store.request(["too many"] * 13, publish)

    def test_invalid_icon_is_not_cached(self):
        from functions.base.common import icon_fetch

        with patch.object(icon_fetch, "download_image", return_value=b"<html>missing</html>"):
            self.assertFalse(self.api.icons.fetch("https://example.com/retry.png", "test"))
        self.assertFalse((self.root / "cache/icons").exists())

    def test_official_release_when_mirror_is_unconfigured(self):
        from functions.web_update import zeroasso_download as zd

        self.manager.set_setting("translate_download_way", 0)
        with (
            patch.object(zd, "get_webnote", return_value=("", "")),
            patch.object(zd, "get_github_release_url", return_value=("fixture", "12")),
        ):
            from functions.pages.download.headless_gui import HeadlessDownloadGUI

            self.assertEqual(zd._zero_release(HeadlessDownloadGUI(auto_start=False)), ("fixture", "12"))


class Imports(Isolated):
    def setUp(self):
        super().setUp()
        from functions.pages.app.app_web import AppApi

        api = AppApi.__new__(AppApi)
        api._resource_install_lock = threading.Lock()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.api.runtime, "api", return_value=api))
        self.folder = self.root / "input" / "Sample"
        self.folder.mkdir(parents=True)
        json_io.write_json(
            self.folder / "mod_info.json",
            {"name": "样本", "version": "2", "settings": {"enable": False}},
        )

    def test_zip_mod_import_and_missing_manifest(self):
        archive = self.root / "mod.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.write(self.folder / "mod_info.json", "Sample/mod_info.json")
        args = {"kind": "mod", "path": str(archive)}
        items = self.api.dispatch("import", args)
        self.assertEqual(items[0]["name"], "样本")
        self.assertFalse(items[0]["enabled"])
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("sample.txt", "no manifest")
        with self.assertRaisesRegex(ValueError, "mod_info.json"):
            self.api.dispatch("import", args)
        self.assertEqual(self.api.library.scan(), items)

    @unittest.skipUnless(os.name == "nt" and shutil.which("tar.exe"), "Windows archive reader")
    def test_7z_mod_import_without_asset_pack(self):
        archive = self.root / "mod.7z"
        subprocess.run(
            [
                "tar.exe",
                "--format",
                "7zip",
                "-cf",
                str(archive),
                "-C",
                str(self.folder.parent),
                "Sample",
            ],
            check=True,
        )
        items = self.api.dispatch("import", {"kind": "mod", "path": str(archive)})
        self.assertEqual(items[0]["name"], "样本")


class Protocol(Isolated):
    def test_offline_boot_and_clean_shutdown(self):
        args = [sys.executable, "-X", "utf8", "-u", "-m", "functions.launcher"]
        child = subprocess.Popen(
            args,
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf8",
            env=dict(os.environ, APPDATA=str(self.root)),
        )
        stdout, stderr = child.communicate('{"v":1,"id":1,"action":"snapshot"}\n', timeout=12)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(len(stdout.splitlines()), 1)
        response = json.loads(stdout)
        self.assertEqual(response["id"], 1)
        self.assertIn("game", response["data"])
        self.assertNotIn("device_token", stdout)

    def test_legacy_log_and_protocol_use_utf8_on_non_utf8_console(self):
        result = subprocess.run(
            [
                sys.executable,
                "-u",
                "-c",
                "from functions.launcher.__main__ import main; main(); print('中文 🎮')",
            ],
            cwd=ROOT,
            env=dict(os.environ, PYTHONIOENCODING="gbk", APPDATA=str(self.root)),
            input=b'{"v":1,"id":2,"action":"snapshot"}\n',
            timeout=12,
            capture_output=True,
            check=True,
        )
        self.assertEqual(json.loads(result.stdout.decode("utf8"))["id"], 2)
        self.assertIn("中文 🎮", result.stderr.decode("utf8"))

    def test_invalid_input_and_bounded_frames(self):
        output = StringIO()
        server = Server(output, self.root)
        server.run(StringIO("no\n{}\n" + "x" * (LIMIT + 1) + "\n"))
        self.assertEqual(len(output.getvalue().splitlines()), 3)
        self.assertTrue(all("error" in json.loads(line) for line in output.getvalue().splitlines()))

    def test_busy_guard_and_cancel_correlate_ids(self):
        output = StringIO()
        server = Server(output, self.root)
        gate = threading.Event()
        started = threading.Event()

        def work(*_):
            started.set()
            gate.wait(timeout=4)
            return {"ok": True}

        with (
            patch.object(server.service, "dispatch", side_effect=work),
            patch.object(server.service.runtime, "cancel", side_effect=gate.set) as cancel,
        ):
            server.receive({"v": 1, "id": 1, "action": "launch"})
            self.assertTrue(started.wait(2))
            server.receive({"v": 1, "id": 2, "action": "launch"})
            server.receive({"v": 1, "id": 3, "action": "cancel", "args": {"id": 999}})
            cancel.assert_not_called()
            server.receive({"v": 1, "id": 4, "action": "cancel", "args": {"id": 1}})
            server.worker.join(timeout=2)
            self.assertFalse(server.worker.is_alive())
            cancel.assert_called_once()
        events = {r["id"]: r for r in map(json.loads, output.getvalue().splitlines())}
        self.assertIn("error", events[2])
        self.assertIn("error", events[3])
        self.assertTrue(events[4]["data"]["requested"])

    def test_cancel_may_publish_progress_synchronously(self):
        output = StringIO()
        server = Server(output, self.root)
        server.current = (11, "translate")

        def cancel():
            server.event("progress", {"text": "正在取消"})

        with patch.object(server.service.runtime, "cancel", side_effect=cancel):
            request = threading.Thread(
                target=server.receive,
                args=({"v": 1, "id": 12, "action": "cancel", "args": {"id": 11}},),
                daemon=True,
            )
            request.start()
            request.join(2)
            self.assertFalse(request.is_alive(), "cancellation deadlocked")
        events = list(map(json.loads, output.getvalue().splitlines()))
        self.assertEqual([r["id"] for r in events], [11, 12])

    def test_transport_rejects_unrepresentable_request_ids_and_boolean_versions(self):
        server = Server(StringIO(), self.root)
        for version, request_id in [(True, 1), (1, True), (1, 0), (1, -1), (1, 2**64)]:
            with self.subTest(version=version, id=request_id), self.assertRaises(ValueError):
                server.receive({"v": version, "id": request_id, "action": "snapshot"})
        self.assertIsNone(server.current)

    def test_old_download_events_cannot_end_a_new_task(self):
        runtime = self.api.runtime
        runtime._download = ("mod", "Demo", "21")
        runtime.progress("completed", {"task": "Demo", "download_kind": "mod", "download_id": "20"})
        self.assertFalse(runtime._download_done.is_set())
        runtime.progress("failed", {"task": "Demo", "download_kind": "mod", "download_id": "21"})
        self.assertTrue(runtime._download_done.is_set())
        self.assertEqual(runtime._result, "failed")

    def test_reader_closing_during_a_large_response_is_a_clean_shutdown(self):
        import errno
        from unittest.mock import Mock

        sink = Mock()
        sink.write.side_effect = OSError(errno.EINVAL, "closed reader")
        server = Server(sink, self.root)
        server.send(id=1, data="data" * 20000)
        server.send(id=2, event="icon", data={})
        self.assertTrue(server.disconnected)
        sink.write.assert_called_once()
        sink.close.assert_called_once()
        other = Mock()
        other.write.side_effect = OSError(errno.ENOSPC, "disk full")
        with self.assertRaises(OSError):
            Server(other, self.root).send(id=1, data={})

    def test_unknown_command(self):
        with self.assertRaises(ValueError):
            self.api.dispatch("not_a_command", {})


if __name__ == "__main__":
    unittest.main()
