"""回归：缺少本地汉化版本信息时必须判定需要更新；蓝奏云镜像缺失时可回退。"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from functions.web_update import translation_source as ts
from functions.web_update import zeroasso_download as zd


def main():
    old_source = ts.get_translate_source
    try:
        ts.get_translate_source = lambda: ts.SOURCE_ZERO
        old_builtin = ts.get_builtin_translation_dir
        try:
            ts.get_builtin_translation_dir = lambda: "lang/__missing_translation_dir__"
            assert ts.check_need_up_translate("2026121801") is True
        finally:
            ts.get_builtin_translation_dir = old_builtin
    finally:
        ts.get_translate_source = old_source

    note = {
        "llc_version": "2026121801",
        "llc_download_url": {
            "seven": "https://github.com/LocalizeLimbusCompany/LocalizeLimbusCompany/releases/download/2026121801/LimbusLocalize_2026121801.7z",
        },
        "llc_download_mirror": {
            "seven": {"direct": "https://upfile.live/download/6f78ddcf/"},
        },
    }
    old_webnote = zd.get_webnote
    old_fetch = zd._fetch_download_path
    try:
        zd.get_webnote = lambda _name: ("FaustLauncher", "")
        zd._fetch_download_path = lambda _addr, _pwd, get_path: (get_path(note), note["llc_version"])
        result = zd.get_download_path_ByLanzouyun()
        assert result is not None
        url, version = result
        assert version == "2026121801"
        assert url.startswith("https://gh-proxy.org/https://github.com/")
    finally:
        zd.get_webnote = old_webnote
        zd._fetch_download_path = old_fetch

    state_js = (Path(__file__).resolve().parents[1] / "web/app/js/core/state.js").read_text(
        encoding="utf-8")
    assert "key: 'bubble'" not in state_js
    print("check translation download fallback ok")


if __name__ == "__main__":
    main()
