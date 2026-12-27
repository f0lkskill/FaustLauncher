"""原子写失败时必须清理临时文件，不能留下半截文件或残留。"""

from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check_json_io():
    from functions.base.common import json_io

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        target = root / "settings.json"
        json_io.write_json(target, {"old": 1})
        before = target.read_bytes()
        with mock.patch.object(json_io.os, "replace", side_effect=PermissionError("locked")):
            try:
                json_io.write_json(target, {"new": 2})
            except OSError:
                pass
            else:
                raise AssertionError("write_json 应抛出替换失败")
        assert target.read_bytes() == before
        assert not list(root.glob("*.tmp"))


def check_deploy():
    from functions.base.common import deploy

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "source"
        target = root / "target"
        source.mkdir()
        (source / "new.txt").write_text("new", encoding="utf-8")
        target.mkdir()
        (target / "old.txt").write_text("old", encoding="utf-8")
        with mock.patch.object(deploy.os, "replace", side_effect=PermissionError("locked")):
            try:
                deploy.replace_tree(source, target)
            except OSError:
                pass
            else:
                raise AssertionError("replace_tree 应抛出替换失败")
        assert (target / "old.txt").is_file()
        assert not list(root.glob(".faust-stage-*"))


def check_workbench_fonts():
    from functions.launcher import workbench

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        destination = root / "assets" / "Font" / "context" / "ChineseFont.ttf"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old")
        source = root / "font.ttf"
        source.write_bytes(b"\x00\x01\x00\x00rest")
        with mock.patch.object(workbench.os, "replace", side_effect=PermissionError("locked")):
            try:
                workbench.fonts(root, kind="context", path=str(source))
            except OSError:
                pass
            else:
                raise AssertionError("字体替换应失败")
        assert destination.read_bytes() == b"old"
        assert sorted(p.name for p in destination.parent.iterdir()) == ["ChineseFont.ttf"]


def check_lanzou_cache():
    from functions.web_update import lanzou_utils

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        old_file = lanzou_utils.LINK_CACHE_FILE
        old_cache = dict(lanzou_utils._link_cache)
        lanzou_utils.LINK_CACHE_FILE = str(root / "links.json")
        lanzou_utils._link_cache = {"https://example.com": {"direct": "https://cdn.example.com/a"}}
        try:
            with mock.patch.object(lanzou_utils.os, "replace", side_effect=PermissionError("locked")):
                lanzou_utils._SaveLinkCache()
        finally:
            lanzou_utils.LINK_CACHE_FILE = old_file
            lanzou_utils._link_cache = old_cache
        assert not list(root.glob("*.tmp"))


def check_steam_options():
    from functions.base.steam import steam_launch_options

    with TemporaryDirectory() as tmp:
        target = Path(tmp) / "localconfig.vdf"
        target.write_bytes(b"old")
        with mock.patch.object(steam_launch_options.os, "replace", side_effect=PermissionError("locked")):
            try:
                steam_launch_options._write_text_atomic(str(target), "new", False)
            except OSError:
                pass
            else:
                raise AssertionError("文本替换应失败")
        assert target.read_bytes() == b"old"
        assert not list(Path(tmp).glob("*.tmp"))


def check_mod_manifest():
    from functions.extension.mod import mod_utils

    with TemporaryDirectory() as tmp:
        mod_root = Path(tmp) / "mod"
        mod_root.mkdir()
        manifest = mod_utils._manifest_path(str(mod_root))
        bat_state = mod_root / mod_utils.BAT_STATE_NAME
        with mock.patch.object(mod_utils.os, "replace", side_effect=PermissionError("locked")):
            mod_utils._write_manifest(str(mod_root), {})
            mod_utils._write_bat_state(str(mod_root), {})
        assert not Path(manifest + ".tmp").exists()
        assert not Path(str(bat_state) + ".tmp").exists()


def check_project_atomic_writes():
    from functions.base.runtime import cheat_offsets
    from functions.pages.app import app_web
    from functions.base.player_core import user_api, user_system
    from functions.base.ui import sound_utils

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache = root / "offsets.json"
        with mock.patch.object(cheat_offsets, "cache_path", return_value=str(cache)), \
                mock.patch.object(cheat_offsets.os, "replace", side_effect=OSError("locked")):
            assert cheat_offsets.save_cached({}) is False
        assert not Path(str(cache) + ".tmp").exists()

        plugin_file = root / "plugin_achievements.json"
        with mock.patch.object(user_system, "plugin_achievements_file", return_value=str(plugin_file)), \
                mock.patch.object(user_system, "user_dir", return_value=str(root)), \
                mock.patch.object(user_system, "_load_plugin_achievements",
                                  return_value={"version": 1, "completed": [], "by_addon": {}}), \
                mock.patch.object(user_system.os, "replace", side_effect=OSError("locked")):
            user_system.record_plugin_achievements(["ach"], "demo")
        assert not Path(str(plugin_file) + ".tmp").exists()

        with mock.patch.object(user_api, "avatar_cache_dir", return_value=str(root)), \
                mock.patch.object(user_api, "_resolve_avatar_url", return_value="https://example.com/a.png"), \
                mock.patch.object(user_api, "_image_mime", return_value="image/png"), \
                mock.patch.object(user_api, "write_json"), \
                mock.patch.object(user_api.os, "replace", side_effect=OSError("locked")):
            assert user_api.save_avatar_local("https://example.com/a.png", b"data", "image/png") is False
        assert not list(root.glob("*.tmp"))

        icon_dir = root / "res_icons"
        source_dir = root / "addons" / "demo"
        source_dir.mkdir(parents=True)
        (source_dir / "icon.png").write_bytes(b"icon")
        old_dir = app_web._RES_ICON_DISK_DIR
        app_web._RES_ICON_DISK_DIR = str(icon_dir)
        try:
            from functions.base.common import icon_fetch

            with mock.patch.object(icon_fetch, "shrink_image", return_value=b"small"), \
                    mock.patch.object(app_web.os, "replace", side_effect=OSError("locked")):
                app_web._res_icon_uri(str(root / "addons"), "demo")
        finally:
            app_web._RES_ICON_DISK_DIR = old_dir
        assert not list(icon_dir.glob("*.tmp"))

        sound_path = root / "sound.wav"
        player = sound_utils._MixerPlayer.__new__(sound_utils._MixerPlayer)
        fd = os.open(str(sound_path), os.O_CREAT | os.O_RDWR)
        with mock.patch.object(sound_utils.tempfile, "mkstemp", return_value=(fd, str(sound_path))), \
                mock.patch.object(sound_utils, "_playsound_wav", side_effect=RuntimeError("audio")):
            try:
                player._play_async(b"wav")
            except RuntimeError:
                pass
            else:
                raise AssertionError("播放应失败")
        assert not sound_path.exists()


def check_workflow():
    from tools.workflow import core

    with TemporaryDirectory() as tmp:
        target = Path(tmp) / "data.json"
        with mock.patch.object(core.os, "replace", side_effect=OSError("locked")):
            assert core._write_json(target, {"a": 1}) is False
        assert not Path(str(target) + ".tmp").exists()


def check_steam_ticket_cleanup():
    from functions.base.player_core import steam_ticket

    with TemporaryDirectory() as tmp:
        appid_dir = Path(tmp) / "appid"
        appid_dir.mkdir()
        with mock.patch.object(steam_ticket, "find_steam_api_dll", return_value="fake.dll"), \
                mock.patch.object(steam_ticket.tempfile, "mkdtemp", return_value=str(appid_dir)), \
                mock.patch.object(steam_ticket.Path, "write_text", side_effect=OSError("disk")):
            try:
                with steam_ticket.SteamTicketSession():
                    pass
            except OSError:
                pass
            else:
                raise AssertionError("Steam 票据会话初始化应失败")
        assert not appid_dir.exists()


def main():
    check_json_io()
    check_deploy()
    check_workbench_fonts()
    check_lanzou_cache()
    check_steam_options()
    check_mod_manifest()
    check_project_atomic_writes()
    check_workflow()
    check_steam_ticket_cleanup()
    print("check atomic write cleanup ok")


if __name__ == "__main__":
    main()
