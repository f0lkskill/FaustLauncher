"""回归：第三方汉化源下用户 changes.json 仍作用于当前汉化包。"""

from pathlib import Path
import os
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.game.game_launcher import GameLauncher
from functions.web_update import translation_source as ts


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")


def _norm(paths):
    return [os.path.normcase(os.path.abspath(p)) for p in paths]


def main():
    launcher = GameLauncher.__new__(GameLauncher)
    old_sources = list(ts.extend_translate_source)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            lang_root = Path(tmp) / "Lang"
            builtin = lang_root / "LLC_zh-CN"
            ourplay = lang_root / "OurPlayHanHua"
            custom = lang_root / "LCTA_AU"
            for folder in (builtin, ourplay, custom):
                _write(folder / "AbDlg.json")

            # 第三方源启用时，工具生成的旧内置前缀改投到当前第三方目录。
            ts.set_extend_translate_source([
                ts.CustomTranslateSource("addons/LCTA插件/LCTA_AU", "LCTA_AU")])
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "LLC_zh-CN/AbDlg.json")) == _norm([custom / "AbDlg.json"])
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "OurPlayHanHua/AbDlg.json")) == _norm([custom / "AbDlg.json"])
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "LCTA_AU/AbDlg.json")) == _norm([custom / "AbDlg.json"])
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "AbDlg.json")) == _norm([custom / "AbDlg.json"])

            # 插件/Mod 补丁仍忽略前缀，强制只改当前目录。
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "LLC_zh-CN/AbDlg.json", force_current=True)) == _norm(
                    [custom / "AbDlg.json"])

            # 未启用第三方源时继续尊重用户显式写的子汉化包目录。
            ts.set_extend_translate_source([])
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "LLC_zh-CN/AbDlg.json")) == _norm([builtin / "AbDlg.json"])
            assert _norm(launcher._resolve_change_targets(
                str(lang_root), "OurPlayHanHua/AbDlg.json")) == _norm(
                    [ourplay / "AbDlg.json"])
    finally:
        ts.set_extend_translate_source(old_sources)

    print("check translation source changes ok")


if __name__ == "__main__":
    main()
