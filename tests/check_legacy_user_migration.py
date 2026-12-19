"""旧客户端升级：迁移旧用户数据并按原 ID 请求登录态后再同步云端。"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core import user_api, user_status, user_system


def _write(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def main():
    old_status_dir = user_status.status_dir
    old_user_dir = user_system.user_dir
    old_flags = (user_system._legacy_cache_checked,
                 user_system._legacy_restrictions_checked)
    old_profile = (user_system._PROFILE_CACHE["uid"],
                   user_system._PROFILE_CACHE["profile"])
    old_login = user_api.login
    old_login_steam = user_api.login_steam
    old_me = user_api.me
    old_register = user_api.register
    old_steam_id = user_system._local_steam_id
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_status.status_dir = lambda: tmp
            user_system.user_dir = lambda: tmp
            user_system._legacy_cache_checked = False
            user_system._legacy_restrictions_checked = False
            user_system._PROFILE_CACHE["uid"] = ""
            user_system._PROFILE_CACHE["profile"] = {}
            user_system._local_steam_id = lambda: "76561198000000123"

            legacy_settings = {
                "user_id": {"name": "用户ID", "type": "string",
                            "default": "", "value": "FL-LEGACY00000001",
                            "description": "x"},
                "unlocked_skins": {"value": ["local_skin"]},
                "completed_achievements": {"value": ["ach_local"]},
                "game_launches": {"value": 3},
                "launch_log_mark": {"value": 12.5},
                "launch_upload_pending": {"value": True},
            }
            _write(root / "settings.json", legacy_settings)
            _write(root / "session.json", {
                "cookies": {"login_user": "FL-LEGACY00000001",
                            "login_sig": "legacy-signature"},
                "saved_at": 1.0,
            })
            _write(root / "device_token.json", {"token": "legacy-device-token-123"})
            (root / "cloud_sync.marker").write_text("1", encoding="utf-8")

            login_targets = []

            def fake_login(target):
                login_targets.append(target)
                return {"ok": True, "data": {
                    "id": target,
                    "skins": ["cloud_skin"],
                    "achievements": ["ach_cloud"],
                    "game_launches": 8,
                }}

            user_api.login = fake_login
            user_api.login_steam = lambda sid: (_ for _ in ()).throw(
                AssertionError("迁移旧账号不应再走 Steam 找回或注册"))
            user_api.register = lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("已有旧 ID 时不应直接注册"))

            uid = user_system.ensure_local_identity()
            assert uid == "FL-LEGACY00000001", uid
            assert login_targets == ["FL-LEGACY00000001"], login_targets
            assert not (root / "settings.json").exists()
            assert not (root / "session.json").exists()
            assert not (root / "device_token.json").exists()
            assert not (root / "cloud_sync.marker").exists()

            status = user_status.load_status()
            user = status["user"]
            assert user["user_id"] == "FL-LEGACY00000001"
            assert "local_skin" in user["unlocked_skins"]
            assert "cloud_skin" in user["unlocked_skins"]
            assert user["unlocked_skins"].index("local_skin") < \
                user["unlocked_skins"].index("cloud_skin")
            assert user["completed_achievements"][:2] == ["ach_local", "ach_cloud"]
            assert user["game_launches"] == 8
            assert status["session"] == {"login_sig": "legacy-signature"}
            assert status["device_token"] == "legacy-device-token-123"
            assert user_status.LEGACY_LOGIN_PENDING_KEY not in status
            # 旧 cloud_sync.marker 不视为已同步，升级后需补一次完整上传。
            assert "cloud_sync" not in status

            # 本地已有旧 ID 但没有登录态：_server_identity 先 login 已有账号，
            # 不先走注册。
            user_api.me = lambda: {"ok": False}
            user_api.login = lambda target: {"ok": True, "data": {"id": target}}
            user_api.register = lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("已有账号登录成功时不应注册"))
            data, err = user_system._server_identity("FL-LEGACY00000001")
            assert err is None and data["id"] == "FL-LEGACY00000001"

        # 旧 settings.json 损坏/缺失时，至少保留旧 session 里的用户 ID。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_status.status_dir = lambda: tmp
            user_system.user_dir = lambda: tmp
            user_system._legacy_cache_checked = False
            user_system._legacy_restrictions_checked = False
            user_system._PROFILE_CACHE["uid"] = ""
            user_system._PROFILE_CACHE["profile"] = {}
            _write(root / "settings.json", [])
            _write(root / "session.json", {
                "cookies": {"login_user": "FL-SESSION00000002",
                            "login_sig": "sig-two"},
            })
            seen = []
            user_api.login = lambda target: seen.append(target) or {
                "ok": True, "data": {"id": target}}
            uid = user_system.ensure_local_identity()
            assert uid == "FL-SESSION00000002", uid
            assert seen == ["FL-SESSION00000002"], seen
            status = user_status.load_status()
            assert status["user"]["user_id"] == "FL-SESSION00000002"
    finally:
        user_status.status_dir = old_status_dir
        user_system.user_dir = old_user_dir
        user_system._legacy_cache_checked, user_system._legacy_restrictions_checked = old_flags
        user_system._PROFILE_CACHE["uid"], user_system._PROFILE_CACHE["profile"] = old_profile
        user_api.login = old_login
        user_api.login_steam = old_login_steam
        user_api.me = old_me
        user_api.register = old_register
        user_system._local_steam_id = old_steam_id
    print("Passed legacy user migration checks")


if __name__ == "__main__":
    main()
