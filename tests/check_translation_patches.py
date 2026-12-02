import ast
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.fancy.dialog_colorful import apply_color_gradient_custom
from functions.pages.tools.custom_translation_window import TranslationEngine, _diff_union


def load_functions(relative, scope, names, class_name=None):
    path = Path(__file__).resolve().parents[1] / relative
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), str(path))
    body = tree.body
    if class_name:
        body = next(node.body for node in body if getattr(node, "name", "") == class_name)
    selected = [node for node in body if isinstance(node, ast.ImportFrom)
                and node.module == "functions.base.common.translation_patches"
                or isinstance(node, ast.FunctionDef) and node.name in names]
    if class_name:
        selected = [node for node in tree.body if isinstance(node, ast.ImportFrom)
                    and node.module == "functions.base.common.translation_patches"] + selected
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), scope)


load_functions("functions/base/game_launcher.py", globals(), {"apply_changes_to_data"})
classic_methods = {}
load_functions("functions/pages/tools/custom_translation.py", classic_methods,
               {"_compute_diff", "_recursive_apply"}, "CustomTranslationTool")
ClassicEditor = type("ClassicEditor", (), classic_methods)


class TranslationPatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lang = Path(self.tmp.name)
        self.source = self.lang / "example.json"

    def open(self, data=None):
        if data is not None:
            self.source.write_text(json.dumps(data), encoding="utf-8")
        editor = TranslationEngine(str(self.lang))
        self.assertTrue(editor.open_file(self.source.name)["ok"])
        return editor

    def patch(self, filename="changes.json"):
        return json.loads((self.lang / filename).read_text(encoding="utf-8"))[self.source.name]

    def test_mixed_id_and_positional_layers_keep_all_translations(self):
        original = [{"id": 1, "text": "A"}, {"id": 2, "text": "B"}]
        id_style = [{"id": 1, "changes": {"text": "X"}}]
        legacy_style = [{}, {"text": "Y"}]  # 旧位置格式：下标 1 对应原数据第 2 行
        merged = _diff_union(id_style, legacy_style, original)
        by_id = {str(item["id"]): item["changes"] for item in merged}
        self.assertEqual(by_id, {"1": {"text": "X"}, "2": {"text": "Y"}})

    def test_plain_list_round_trip_in_every_reader(self):
        original = {"dataList": [{"texts": ["A", "B", "C"], "other": "old"}],
                    "title": "before"}
        editor = self.open(original)
        self.assertTrue(editor.set_value("root/dataList/[0]/texts/[2]", "X")["ok"])
        self.assertTrue(editor.set_value("root/title", "after")["ok"])
        self.assertTrue(editor.compute_and_save()["ok"])
        expected = {"dataList": [{"texts": ["A", "B", "X"], "other": "old"}],
                    "title": "after"}
        classic = ClassicEditor()
        for patch in (self.patch(), classic._compute_diff(original, expected)):
            self.assertEqual(apply_changes_to_data(original, patch), expected)
            classic_data = json.loads(json.dumps(original))
            classic._recursive_apply(classic_data, patch)
            self.assertEqual(classic_data, expected)
        self.assertEqual(self.open().modified_data, expected)

    def test_partial_revert_keeps_other_changes_across_layers(self):
        original = {"lines": ["A", "B", "C"], "name": "old"}
        editor = self.open(original)
        editor.set_value("root/lines/[0]", "first")
        editor.compute_and_save()
        editor.create_layer("extra")
        editor.set_value("root/lines/[1]", "second")
        editor.set_value("root/lines/[2]", "third")
        editor.compute_and_save()
        editor.set_value("root/lines/[1]", "B")
        editor.compute_and_save()
        expected = {"lines": ["first", "B", "third"], "name": "old"}
        self.assertEqual(self.open().modified_data, expected)
        self.assertEqual(apply_changes_to_data(apply_changes_to_data(original, self.patch()),
                                               self.patch("changes_extra.json")), expected)
        editor.set_layer_disabled("extra", True)
        self.assertEqual(self.open().modified_data, {"lines": ["first", "B", "C"], "name": "old"})

    def test_restore_layer_value_and_keep_disabled_patch(self):
        original = {"a": "one", "b": "two"}
        (self.lang / "changes.json").write_text(json.dumps({self.source.name: {"a": "base"}}))
        (self.lang / "changes_extra.json").write_text(json.dumps({self.source.name: {"a": "extra", "b": "TWO"}}))
        (self.lang / "changes_hidden.json").write_text(json.dumps({self.source.name: {"b": "private"}}))
        editor = self.open(original)
        editor.set_layer_disabled("hidden", True)
        editor.set_active_layer("extra")
        editor.set_value("a", "base")
        editor.compute_and_save()
        self.assertEqual(self.open().modified_data, {"a": "base", "b": "TWO"})
        self.assertEqual(self.patch("changes_extra.json"), {"b": "TWO"})
        self.assertEqual(self.patch("changes_hidden.json"), {"b": "private"})

    def test_legacy_id_and_positional_edits_keep_working(self):
        original = {"dataList": [{"id": 1, "value": "a"}, {"id": 2, "value": "b"}],
                    "lines": ["A", "B", "C"]}
        patch = {"dataList": [{"id": 2, "changes": {"value": "B"}, "action": "modified"}],
                 "lines": ["first", "second"]}
        (self.lang / "changes.json").write_text(json.dumps({self.source.name: patch}))
        editor = self.open(original)
        expected = {"dataList": [{"id": 1, "value": "a"}, {"id": 2, "value": "B"}],
                    "lines": ["first", "second", "C"]}
        self.assertEqual(editor.modified_data, expected)
        self.assertEqual(apply_changes_to_data(original, patch), expected)
        self.assertTrue(editor.remove_field("root/lines/[0]")["ok"])
        expected["lines"][0] = "A"
        self.assertEqual(self.open().modified_data, expected)

    def test_revert_one_saved_field_preserves_another_pending_edit(self):
        editor = self.open(["A", "B", "C"])
        editor.set_value("root/[1]", "saved")
        editor.compute_and_save()
        editor.set_value("root/[2]", "pending")
        self.assertTrue(editor.remove_field("root/[1]")["ok"])
        self.assertEqual(editor.modified_data, ["A", "B", "pending"])
        self.assertEqual(editor.unsaved_count()["count"], 1)
        editor.save_all()
        self.assertEqual(self.open().modified_data, ["A", "B", "pending"])
        self.assertEqual(apply_changes_to_data(["A", "B", "C"], self.patch()),
                         ["A", "B", "pending"])

    def test_id_legacy_row_reorder_preserves_other_fields_and_array_indices(self):
        original = [{"id": 1, "lines": ["A", "B", "C"], "title": "old"},
                    {"id": 2, "lines": ["D", "E", "F"], "title": "second"}]
        patch = [{"id": "1", "changes": {"title": "saved", "lines": ["old-A"]}, "action": "modified"}]
        (self.lang / "changes.json").write_text(json.dumps({self.source.name: patch}))
        editor = self.open(original)
        editor.set_value("root/[0]/lines/[2]", "new-C")
        editor.compute_and_save()
        reordered = list(reversed(original))
        expected = [reordered[0], {"id": 1, "lines": ["old-A", "B", "new-C"], "title": "saved"}]
        self.assertEqual(self.open(reordered).modified_data, expected)
        self.assertEqual(apply_changes_to_data(reordered, self.patch()), expected)

    def test_bulk_replace_can_restore_one_array_value(self):
        editor = self.open({"lines": ["base-a", "base-b", "base-c"]})
        editor.set_value("root/lines/[1]", "change-b")
        editor.set_value("root/lines/[2]", "change-c")
        editor.compute_and_save()
        self.assertEqual(editor.replace_current_values("change-b", "base-b")["count"], 1)
        expected = {"lines": ["base-a", "base-b", "change-c"]}
        self.assertEqual(self.open().modified_data, expected)
        self.assertEqual(apply_changes_to_data({"lines": ["base-a", "base-b", "base-c"]},
                                               self.patch()), expected)

    def test_patch_metadata_names_remain_editable_text_keys(self):
        editor = self.open({"action": "old", "changes": {"text": "before"}})
        editor.set_value("root/action", "new")
        editor.set_value("root/changes/text", "after")
        editor.compute_and_save()
        self.assertEqual(self.open().modified_data,
                         {"action": "new", "changes": {"text": "after"}})

    def test_bom_changes_file_loads_and_broken_file_is_not_overwritten(self):
        source = self.lang / "Demo.json"
        source.write_text(json.dumps({"dataList": [{"text": "A"}, {"text": "B"}]}),
                          encoding="utf-8")
        patch = {"Demo.json": {"dataList": {"[1]": {"text": "B2"}}}}
        # 记事本另存为常带 UTF-8 BOM，read_json 必须能读，工具不能当成空补丁。
        (self.lang / "changes.json").write_text(json.dumps(patch), encoding="utf-8-sig")
        engine = TranslationEngine(str(self.lang))
        self.assertEqual(engine._layers.get(""), patch)
        self.assertTrue(engine.open_file("Demo.json")["ok"])
        self.assertEqual(engine.modified_data["dataList"][1]["text"], "B2")

        # 真正损坏的文件不能被保存覆盖成空对象。
        (self.lang / "changes.json").write_text("{oops", encoding="utf-8")
        broken = TranslationEngine(str(self.lang))
        before = (self.lang / "changes.json").read_text(encoding="utf-8")
        broken.open_file("Demo.json")
        broken.compute_and_save()
        self.assertEqual((self.lang / "changes.json").read_text(encoding="utf-8"), before)

    def test_game_patch_handles_mixed_id_and_null_placeholders(self):
        original = [{"id": 1, "text": "A"}, {"id": 2, "text": "B"}]
        mixed = [{"id": 2, "changes": {"text": "B2"}}, None]
        result = apply_changes_to_data(original, mixed)
        self.assertEqual(result[0]["text"], "A")
        self.assertEqual(result[1]["text"], "B2")
        sparse = apply_changes_to_data(
            [{"text": "A"}, {"text": "B"}], {"[0]": None, "[1]": {"text": "B3"}})
        self.assertEqual(sparse[0]["text"], "A")
        self.assertEqual(sparse[1]["text"], "B3")

    def test_gradient_transitions_without_forcing_endpoint(self):
        # 历史规则：首字符是起始色，末字符只按系数逐步接近终点，
        # 不能被硬拉成目标色（那样过渡太生硬）。
        generated = apply_color_gradient_custom("渐变文本", "#ffffff", "#2323ff", 1)
        colors = [c.lower() for c in re.findall(r'<color=#([0-9a-fA-F]{6})>', generated)]
        self.assertTrue(colors)
        self.assertEqual(colors[0], "ffffff")
        self.assertNotEqual(colors[-1], "2323ff")
        self.assertEqual(apply_color_gradient_custom("A", "#123456", "#ffffff", 2),
                         "<color=#123456>A</color>")

    def test_persist_layer_replaces_atomically_and_leaves_no_temp(self):
        editor = self.open({"title": "a"})
        self.assertTrue(editor._persist_layer(""))
        self.assertEqual(json.loads((self.lang / "changes.json").read_text(encoding="utf-8")), {})
        self.assertFalse((self.lang / "changes.json.tmp").exists())

    def test_save_without_edits_reports_zero_clearly(self):
        editor = self.open({"title": "a"})
        result = editor.compute_and_save()
        self.assertEqual(result["count"], 0)
        self.assertIn("没有需要写入", result["msg"])

    def test_save_rewrites_target_when_disk_file_was_emptied(self):
        editor = self.open({"title": "a"})
        self.assertTrue(editor.set_value("root/title", "b")["ok"])
        self.assertTrue(editor.compute_and_save()["ok"])
        changes = self.lang / "changes.json"
        changes.write_text("", encoding="utf-8")  # 模拟被外部清空
        result = editor.compute_and_save()
        self.assertTrue(result["ok"])
        self.assertEqual(self.patch(), {"title": "b"})

    def test_failed_write_reports_error_and_keeps_old_file(self):
        editor = self.open({"title": "a"})
        self.assertTrue(editor.set_value("root/title", "b")["ok"])
        changes = self.lang / "changes.json"
        changes.write_text('{"old": 1}', encoding="utf-8")
        with patch("functions.pages.tools.custom_translation_window.os.replace",
                   side_effect=OSError("locked")):
            result = editor.compute_and_save()
        self.assertFalse(result["ok"])
        self.assertIn("保存失败", result["msg"])
        self.assertEqual(json.loads(changes.read_text(encoding="utf-8")), {"old": 1})
        self.assertFalse((self.lang / "changes.json.tmp").exists())

    def test_empty_layer_file_loads_as_empty_and_can_be_saved(self):
        (self.lang / "changes.json").write_text("", encoding="utf-8")
        editor = self.open({"title": "a"})
        self.assertNotIn("", editor._broken_layers)
        self.assertTrue(editor.set_value("root/title", "b")["ok"])
        self.assertTrue(editor.compute_and_save()["ok"])
        self.assertEqual(self.patch(), {"title": "b"})

    def test_corrupt_layer_allows_recovery_only_after_file_becomes_empty(self):
        editor = self.open({"title": "a"})
        changes = self.lang / "changes.json"
        changes.write_text("{oops", encoding="utf-8")
        editor._broken_layers.add("")
        self.assertFalse(editor._persist_layer(""))
        self.assertIn("解析失败", editor._last_persist_error)
        changes.write_text("", encoding="utf-8")
        self.assertTrue(editor._persist_layer(""))
        self.assertNotIn("", editor._broken_layers)
        self.assertEqual(json.loads(changes.read_text(encoding="utf-8")), {})


if __name__ == "__main__":
    unittest.main()
