"""Steam 脱敏身份与账号找回链路的离线回归：不联网、不读真实账号。"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core import steam_profile, user_api, user_system

MASKED = "st1-" + "ab" * 16
RECOVERED = "FL-TEST0000000000AA"


def main():
    # 脱敏标识：不可逆摘要，稳定、格式固定、不同 SteamID 不同。
    one = 76561197960265728 + 123456
    assert steam_profile.mask_steam_id(one) == steam_profile.mask_steam_id(one)
    assert steam_profile.mask_steam_id(one) != steam_profile.mask_steam_id(one + 1)
    masked = steam_profile.mask_steam_id(one)
    assert masked.startswith("st1-") and len(masked) == 36
    assert str(one) not in masked
    assert steam_profile.mask_steam_id(None) == ""

    old_file = user_system.user_file
    old_mask = user_system._masked_steam_id
    old_login = user_api.login_steam
    old_me = user_api.me
    old_register = user_api.register
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "settings.json")
        user_system.user_file = lambda: path
        user_system._masked_steam_id = lambda: MASKED
        try:
            # 找不到绑定账号：什么都不写，后续走原注册流程。
            user_api.login_steam = lambda sid: {"ok": True, "data": {"found": False}}
            assert user_system.ensure_local_identity() == ""
            assert not os.path.exists(path)

            # 查到旧账号：写回本地登录态与皮肤。
            user_api.login_steam = lambda sid: {
                "ok": True,
                "data": {"found": True, "id": RECOVERED, "skins": ["faust"]},
            }
            assert user_system.ensure_local_identity() == RECOVERED
            saved = json.loads(Path(path).read_text(encoding="utf-8"))
            assert saved["user_id"] == RECOVERED
            assert "faust" in saved["unlocked_skins"]

            # 已有登录态文件：不再发起查询。
            calls = []
            user_api.login_steam = lambda sid: calls.append(sid) or {"ok": False}
            assert user_system.ensure_local_identity() == ""
            assert calls == []

            # 注册时自动带上脱敏 Steam 身份。
            seen = {}

            def fake_register(uid, **kwargs):
                seen.update(kwargs)
                return {"ok": True, "data": {"id": uid}}

            user_api.me = lambda: {"ok": False}
            user_api.register = fake_register
            data, err = user_system._server_identity("FL-TEST0000000000BB")
            assert err is None and data["id"] == "FL-TEST0000000000BB"
            assert seen.get("steam_id") == MASKED, seen
        finally:
            user_system.user_file = old_file
            user_system._masked_steam_id = old_mask
            user_api.login_steam = old_login
            user_api.me = old_me
            user_api.register = old_register
    print("Passed steam identity checks")


if __name__ == "__main__":
    main()
