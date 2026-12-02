"""验证用户汉化包补丁优先级与子目录解析。"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from functions.base.game_launcher import GameLauncher


class TranslationPatchTargetTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.lang = Path(self._tmp.name) / "Lang"
        self.ours = self.lang / "OurPlayHanHua"
        self.other = self.lang / "LLC_zh-CN"
        for folder in (self.ours, self.other):
            folder.mkdir(parents=True)
        for folder in (self.ours, self.other):
            (folder / "AbDlg.json").write_text("{}", encoding="utf-8")
        (self.ours / "only_b.json").write_text("{}", encoding="utf-8")
        (self.other / "only_a.json").write_text("{}", encoding="utf-8")
        (self.lang / "root.json").write_text("{}", encoding="utf-8")
        self.launcher = GameLauncher.__new__(GameLauncher)
        patcher = patch(
            "functions.base.game_launcher.translation_source_lib.get_translation_dir_name",
            return_value="OurPlayHanHua")
        patcher.start()
        self.addCleanup(patcher.stop)

    def targets(self, relative, force_current=False):
        return [os.path.normcase(path) for path in self.launcher._resolve_change_targets(
            str(self.lang), relative, force_current=force_current)]

    def test_user_patch_respects_explicit_language_folder(self):
        self.assertEqual(
            self.targets("LLC_zh-CN/AbDlg.json"),
            [os.path.normcase(str(self.other / "AbDlg.json"))])

    def test_user_bare_name_only_targets_current_language_folder(self):
        self.assertEqual(
            self.targets("AbDlg.json"),
            [os.path.normcase(str(self.ours / "AbDlg.json"))])

    def test_user_bare_name_does_not_leak_to_other_language_folders(self):
        self.assertEqual(self.targets("only_a.json"), [])

    def test_plugin_patch_ignores_language_prefix_and_forces_current(self):
        self.assertEqual(
            self.targets("LLC_zh-CN/AbDlg.json", force_current=True),
            [os.path.normcase(str(self.ours / "AbDlg.json"))])

    def test_plugin_patch_does_not_target_other_language_folder(self):
        self.assertEqual(
            self.targets("LLC_zh-CN/only_a.json", force_current=True), [])

    def test_user_root_level_file_still_resolves(self):
        self.assertEqual(
            self.targets("root.json"),
            [os.path.normcase(str(self.lang / "root.json"))])

    def test_user_main_layer_is_applied_last(self):
        # 目录里放一个附加层，用户主层必须排到最后才能覆盖它。
        engine_dir = Path(self._tmp.name) / "layers"
        engine_dir.mkdir()
        (engine_dir / "changes.json").write_text("{}", encoding="utf-8")
        (engine_dir / "changes_extra.json").write_text("{}", encoding="utf-8")
        default = GameLauncher._list_changes_files(str(engine_dir))
        user = GameLauncher._list_changes_files(str(engine_dir), primary_last=True)
        self.assertEqual(default, ["changes.json", "changes_extra.json"])
        self.assertEqual(user, ["changes_extra.json", "changes.json"])


if __name__ == "__main__":
    unittest.main()
