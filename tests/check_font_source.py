"""检查插件自定义字体源接口与启动流程字体转移。"""

from pathlib import Path
import json
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.web_update import font_source as fs
from functions.web_update import translation_source as ts


def _read(path: Path) -> bytes:
    return path.read_bytes()


def main():
    print("check font source...")
    old_global = list(fs.extend_font_source)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 单个字体文件: kind=context / title / both 与默认值。
            font = root / "custom.ttf"
            font.write_bytes(b"custom-font")
            target = root / "out1"
            assert fs.apply_custom_font_sources(str(target), [
                fs.CustomFontSource(str(font), "默认字体")]) == 1
            assert _read(target / "context" / "ChineseFont.ttf") == b"custom-font"
            assert not (target / "title" / "ChineseFont.ttf").exists()

            target = root / "out2"
            assert fs.apply_custom_font_sources(str(target), [
                fs.CustomFontSource(str(font), "标题字体", kind="title")]) == 1
            assert _read(target / "title" / "ChineseFont.ttf") == b"custom-font"
            assert not (target / "context" / "ChineseFont.ttf").exists()

            target = root / "out3"
            assert fs.apply_custom_font_sources(str(target), [
                fs.CustomFontSource(str(font), "双字体", kind="both")]) == 2
            assert _read(target / "context" / "ChineseFont.ttf") == b"custom-font"
            assert _read(target / "title" / "ChineseFont.ttf") == b"custom-font"

            # 目录型字体源: 保留 context/title 结构，后注册覆盖先注册。
            tree = root / "tree"
            (tree / "Context").mkdir(parents=True)
            (tree / "Title").mkdir(parents=True)
            (tree / "Context" / "ChineseFont.ttf").write_bytes(b"ctx-from-tree")
            (tree / "Title" / "ChineseFont.ttf").write_bytes(b"title-from-tree")
            target = root / "out4"
            assert fs.apply_custom_font_sources(str(target), [
                fs.CustomFontSource(str(font), "基础"),
                fs.CustomFontSource(str(tree), "字体树")]) >= 3
            assert _read(target / "context" / "ChineseFont.ttf") == b"ctx-from-tree"
            assert _read(target / "title" / "ChineseFont.ttf") == b"title-from-tree"

            # 目录内散落的字体文件按文件名推断用途。
            flat = root / "flat"
            flat.mkdir()
            (flat / "MyFont.ttf").write_bytes(b"flat-context")
            (flat / "TitleFont.ttf").write_bytes(b"flat-title")
            target = root / "out5"
            assert fs.apply_custom_font_sources(str(target), [
                fs.CustomFontSource(str(flat), "散装字体")]) == 2
            assert _read(target / "context" / "ChineseFont.ttf") == b"flat-context"
            assert _read(target / "title" / "ChineseFont.ttf") == b"flat-title"

            # 不存在或非字体文件只跳过，不抛异常。
            target = root / "out6"
            assert fs.apply_custom_font_sources(str(target), [
                fs.CustomFontSource(str(root / "missing.ttf"), "缺失"),
                fs.CustomFontSource(str(font), "非法类型", kind="unknown"),
            ]) == 1
            assert _read(target / "context" / "ChineseFont.ttf") == b"custom-font"

            # 全局面板列表同步。
            fs.set_extend_font_source([fs.CustomFontSource(str(font), "同步")])
            assert len(fs.extend_font_source) == 1
            assert fs.extend_font_source[0].name == "同步"

        # 插件管理器: ADDON_ARG 注入 ExtendFontSource，记录归属并在卸载时回收。
        from functions.extension.addon.addon_utils import AddonManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addons = root / "addons"
            plugin = addons / "自定义字体插件"
            plugin.mkdir(parents=True)
            (plugin / "addon_info.json").write_text(json.dumps({
                "name": "自定义字体插件",
                "desc": "test",
                "authors": {},
                "requires": [],
                "settings": {"enable": True},
                "version": "1.0",
            }, ensure_ascii=False), encoding="utf-8")
            (plugin / "scr.py").write_text(
                "from functions.web_update.font_source import CustomFontSource\n"
                "ADDON_ARG['ExtendFontSource'].append(\n"
                "    CustomFontSource('addons/自定义字体插件/font.ttf', '插件字体'))\n",
                encoding="utf-8")
            manager = AddonManager()
            manager.addons_dir = str(addons)
            manager.scan_addons()
            old_manager_sources = list(manager.extend_font_source)
            try:
                assert manager.run_addon("自定义字体插件", {})
                assert len(manager.extend_font_source) == 1
                assert manager.extend_font_source[0].name == "插件字体"
                manager._sync_extend_font_source()
                assert fs.extend_font_source
                assert fs.extend_font_source[0] is manager.extend_font_source[0]
                assert manager.unload_addon("自定义字体插件")
                assert manager.extend_font_source == []
                manager._sync_extend_font_source()
                assert fs.extend_font_source == []
            finally:
                manager.extend_font_source[:] = old_manager_sources

        # 启动流程 _copy_fonts 同时复制内置字体并应用自定义字体源。
        from functions.base.game import game_launcher as gl
        from functions.web_update import zeroasso_download as zd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset_font = root / "assets" / "Font" / "context"
            asset_font.mkdir(parents=True)
            (asset_font / "ChineseFont.ttf").write_bytes(b"builtin-font")
            custom = root / "custom.ttf"
            custom.write_bytes(b"plugin-font")
            game = root / "game"
            old_project_root = zd._PROJECT_ROOT
            old_translate = list(ts.extend_translate_source)
            old_font = list(fs.extend_font_source)
            zd._PROJECT_ROOT = str(root)
            ts.set_extend_translate_source([
                ts.CustomTranslateSource("dummy/LLC_zh-CN", "内置")])
            fs.set_extend_font_source([fs.CustomFontSource(str(custom), "启动自定义")])
            try:
                launcher = gl.GameLauncher.__new__(gl.GameLauncher)
                launcher._game_path = str(game)
                launcher._addon_manager = None
                launcher._copy_fonts()
                out = (game / "LimbusCompany_Data" / "Lang" / "LLC_zh-CN"
                       / "Font" / "context" / "ChineseFont.ttf")
                assert _read(out) == b"plugin-font"
            finally:
                zd._PROJECT_ROOT = old_project_root
                ts.set_extend_translate_source(old_translate)
                fs.set_extend_font_source(old_font)
    finally:
        fs.set_extend_font_source(old_global)
    print("Passed font source checks")


if __name__ == "__main__":
    main()
