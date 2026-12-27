"""回归：字体包地址必须来自云端配置，不在下载代码里硬编码。"""

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from functions.web_update import fast_download, zeroasso_download as zd

FONT_URL = "https://example.invalid/fonts/LLCCN-Font.7z"


class FakeVar:
    """记录界面状态文案的替身。"""

    def __init__(self):
        self.value = ""

    def set(self, value):
        self.value = value


class FakeGui:
    """只提供可选字体流程需要的进度字段。"""

    def __init__(self):
        self.current_file_var = FakeVar()
        self.is_downloading = True


def check_no_hardcoded_font_url():
    for module in (zd, fast_download):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "irAGt3iha71c" not in source, f"{module.__name__} 仍硬编码字体包地址"
        assert "lz.qaiu.top/parser" not in source, f"{module.__name__} 仍硬编码字体解析地址"


def check_missing_config_skips_fonts():
    gui = FakeGui()
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(
        zd, "_PROJECT_ROOT", temp_dir
    ), patch.object(zd, "get_webnote", return_value=("", "")) as get_webnote, patch.object(
        zd, "_transfer"
    ) as transfer:
        zd._optional_fonts(gui, Path(temp_dir))

    get_webnote.assert_called_once_with("font")
    transfer.assert_not_called()
    assert gui.current_file_var.value == ""


def check_configured_font_url_is_used():
    gui = FakeGui()
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(
        zd, "_PROJECT_ROOT", temp_dir
    ), patch.object(zd, "get_webnote", return_value=(FONT_URL, "")) as get_webnote, patch.object(
        zd, "_transfer", return_value=True
    ) as transfer, patch.object(zd, "_install_fonts", return_value=True) as install:
        zd._optional_fonts(gui, Path(temp_dir))

    get_webnote.assert_called_once_with("font")
    args = transfer.call_args.args
    assert args[0] is gui
    assert args[1] == FONT_URL
    assert args[2] == Path(temp_dir) / "LLCCN-Font.7z"
    install.assert_called_once_with(str(Path(temp_dir) / "LLCCN-Font.7z"))


def check_failed_font_keeps_translation_flow():
    gui = FakeGui()
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(
        zd, "_PROJECT_ROOT", temp_dir
    ), patch.object(zd, "get_webnote", return_value=(FONT_URL, "")), patch.object(
        zd, "_transfer", return_value=True
    ), patch.object(zd, "_install_fonts", return_value=False):
        zd._optional_fonts(gui, Path(temp_dir))

    assert gui.current_file_var.value == "字体未更新，保留当前字体"


def main():
    check_no_hardcoded_font_url()
    check_missing_config_skips_fonts()
    check_configured_font_url_is_used()
    check_failed_font_keeps_translation_flow()
    print("check font url config ok")


if __name__ == "__main__":
    main()
