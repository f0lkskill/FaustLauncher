"""Steam 身份与账号找回链路的离线回归：不联网、不读真实账号。"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core import steam_profile, user_api, user_status, user_system


def main():
    # 注册表取不到账号时回退 userdata 目录（Steam 客户端未运行）。
    old_reg = steam_profile._account_from_registry
    old_ud = steam_profile._account_from_userdata
    try:
        steam_profile._account_from_registry = lambda: None
        steam_profile._account_from_userdata = lambda: 123
        assert steam_profile.local_steam_id() == steam_profile.STEAM_ID64_BASE + 123
        steam_profile._account_from_registry = lambda: 456
        assert steam_profile.local_steam_id() == steam_profile.STEAM_ID64_BASE + 456
        steam_profile._account_from_registry = lambda: None
        steam_profile._account_from_userdata = lambda: None
        assert steam_profile.local_steam_id() is None
    finally:
        steam_profile._account_from_registry = old_reg
        steam_profile._account_from_userdata = old_ud

    # SteamID64 文本读取：没有 Steam 账号时返回空串而不是 "None"。
    old_local = steam_profile.local_steam_id
    steam_profile.local_steam_id = lambda: None
    assert steam_profile.local_steam_id_text() == ""
    steam_profile.local_steam_id = lambda: int("76561198000000123")
    assert steam_profile.local_steam_id_text() == "76561198000000123"
    steam_profile.local_steam_id = old_local

    old_file = user_system.user_file
    old_dir = user_system.user_dir
    old_status_dir = user_status.status_dir
    old_steam = user_system._local_steam_id
    old_login = user_api.login_steam
    old_me = user_api.me
    old_register = user_api.register
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "user_status.json")
        user_status.status_dir = lambda: tmp
        user_system.user_dir = lambda: tmp
        user_system._local_steam_id = lambda: "76561198000000123"
        try:
            # 找不到绑定账号：什么都不写，后续走原注册流程。
            user_api.login_steam = lambda sid: {"ok": True, "data": {"found": False}}
            assert user_system.ensure_local_identity() == ""
            assert not os.path.exists(path)

            # 查到旧账号：写回本地登录态与皮肤。
            seen_ids = []

            def fake_login(sid):
                seen_ids.append(sid)
                return {"ok": True,
                        "data": {"found": True, "id": "FL-TEST0000000000AA", "skins": ["faust"]}}

            user_api.login_steam = fake_login
            assert user_system.ensure_local_identity() == "FL-TEST0000000000AA"
            assert seen_ids == ["76561198000000123"]
            saved_doc = json.loads(Path(path).read_text(encoding="utf-8"))
            saved = saved_doc["user"]
            assert saved["user_id"] == "FL-TEST0000000000AA"
            assert "faust" in saved["unlocked_skins"]

            # 已有真实进度的登录态文件：不再发起查询。
            saved["completed_achievements"] = ["ach_steam"]
            Path(path).write_text(json.dumps(saved_doc, ensure_ascii=False),
                                  encoding="utf-8")
            calls = []
            user_api.login_steam = lambda sid: calls.append(sid) or {"ok": False}
            assert user_system.ensure_local_identity() == ""
            assert calls == []

            # 残留的空身份（旧版 bug 生成的新账号）：用 Steam 身份找回并覆盖，
            # 云端成就与启动次数必须一起恢复。
            Path(path).write_text(json.dumps(
                {"user": user_system._new_user("FL-FRESH0000000000")},
                ensure_ascii=False), encoding="utf-8")
            user_api.login_steam = lambda sid: {
                "ok": True, "data": {"found": True, "id": "FL-TEST0000000000AA", "skins": ["faust"],
                                     "achievements": ["ach_steam", "ach_click_1"],
                                     "game_launches": 3}}
            assert user_system.ensure_local_identity() == "FL-TEST0000000000AA"
            restored = json.loads(
                Path(path).read_text(encoding="utf-8"))["user"]
            assert restored["user_id"] == "FL-TEST0000000000AA"
            assert restored["completed_achievements"] == ["ach_steam", "ach_click_1"]
            assert restored["game_launches"] == 3

            # 空身份且服务器返回的就是当前账号：把云端成就并回本地。
            Path(path).write_text(json.dumps(
                {"user": user_system._new_user("FL-TEST0000000000AA")},
                ensure_ascii=False), encoding="utf-8")
            user_api.login_steam = lambda sid: {
                "ok": True, "data": {"found": True, "id": "FL-TEST0000000000AA", "skins": [],
                                     "achievements": ["ach_battle_01"],
                                     "game_launches": 5}}
            assert user_system.ensure_local_identity() == ""
            merged = json.loads(Path(path).read_text(encoding="utf-8"))["user"]
            assert merged["completed_achievements"] == ["ach_battle_01"]
            assert merged["game_launches"] == 5
            # 登录已有账号：云端成就 / 启动次数 / 皮肤一并恢复。
            old_login_fn = user_api.login
            old_get_manager = user_system.get_player_manager
            user_api.login = lambda target: {"ok": True, "data": {
                "id": target, "skins": ["faust"],
                "achievements": ["ach_steam"], "game_launches": 7,
                "user_name": "tester"}}
            user_system.get_player_manager = lambda: type(
                "ManagerStub", (), {"trigger": lambda self, event: None})()
            try:
                result = user_system.login_user("FL-TEST0000000000CC", None)
                assert result["ok"], result
                logged = json.loads(
                    Path(path).read_text(encoding="utf-8"))["user"]
                assert logged["user_id"] == "FL-TEST0000000000CC"
                assert "ach_steam" in logged["completed_achievements"]
                assert logged["game_launches"] == 7
            finally:
                user_api.login = old_login_fn
                user_system.get_player_manager = old_get_manager

            seen = {}

            def fake_register(uid, **kwargs):
                seen.update(kwargs)
                return {"ok": True, "data": {"id": uid}}

            user_api.me = lambda: {"ok": False}
            user_api.login = lambda target: {"ok": False, "error": "not found"}
            user_api.register = fake_register
            data, err = user_system._server_identity("FL-TEST0000000000BB")
            assert err is None and data["id"] == "FL-TEST0000000000BB"
            assert seen.get("steam_id") == "76561198000000123", seen
        finally:
            user_system.user_file = old_file
            user_system.user_dir = old_dir
            user_status.status_dir = old_status_dir
            user_system._local_steam_id = old_steam
            user_api.login_steam = old_login
            user_api.me = old_me
            user_api.register = old_register
    print("Passed steam identity checks")


if __name__ == "__main__":
    main()
