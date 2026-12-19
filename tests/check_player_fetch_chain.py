"""资料获取链路的离线回归：合成响应、不联网、不包含真实凭据。"""
import base64
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core.official_login import (
    OfficialProtocolError, ProtocolMaterials, SimpleCryptoCodec,
    _checked_state, _decode_envelope, _packet_pair, _summarize_updated)
from functions.base.player_core.user_player import (
    PlayerProfile, PlayerSnapshot, _account, _snapshot_signature, parse_full_response)


def main():
    codec = SimpleCryptoCodec("xy", base64.b64encode(b"synthetic-literal-source").decode())
    materials = ProtocolMaterials(
        profile={"game_version": "0.0.0", "synchronous_data_version": 1,
                 "packet_ids": {"auth.sign_in_steam": {"request": 3, "response": 4},
                                "list_op": [9, 10]}},
        literals={}, codec=codec)
    assert _packet_pair(materials, "auth.sign_in_steam") == (3, 4)
    assert _packet_pair(materials, "list_op") == (9, 10)
    try:
        _packet_pair(materials, "missing")
    except OfficialProtocolError:
        pass
    else:
        raise AssertionError("missing operation accepted")

    # 明文响应（无 Content-Encrypted 头）
    plain = json.dumps({"state": "ok", "packetId": 10,
                        "updated": {"userInfo": {"level": 5, "stamina": 12},
                                    "itemList": [{"item_id": 2, "num": 3},
                                                 {"item_id": 11, "num": 4}]}}).encode()
    decoded, error = _decode_envelope(materials, 200, plain, {})
    assert error is None and decoded["state"] == "ok"
    assert _checked_state(decoded, 10) == ("ok", None)
    assert _checked_state(decoded, 11) == ("ok", "packet_id_mismatch")
    assert _checked_state({"state": "103", "packetId": 10}, 10) == ("103", "state_rejected")

    # 加密响应（Content-Encrypted 头）
    body = {"state": "ok", "packetId": 4, "result": {"x": 1}}
    ms = 1760000000123
    cipher = codec._xor_stream(json.dumps(body).encode(), ms)
    raw = b'"' + base64.b64encode(cipher) + b'"'
    decoded, error = _decode_envelope(materials, 200, raw,
                                      {"content-encrypted": str(ms)})
    assert error is None and decoded == body
    decoded, error = _decode_envelope(materials, 200, raw, {"content-encrypted": "bad"})
    assert decoded is None and error == "response_header_invalid"
    decoded, error = _decode_envelope(materials, 429, b"", {})
    assert decoded is None and error == "http_status"

    summary = _summarize_updated(decoded.get("updated") if isinstance(decoded, dict) else None)
    assert summary == {"present": False}
    updated = {"userInfo": {"level": 5, "stamina": 12}, "itemList": [1, 2], "other": 0}
    summary = _summarize_updated(updated)
    assert summary["field_count"] == 3 and summary["item_row_count"] == 2
    assert summary["field_names"] == ["itemList", "other", "userInfo"]
    assert "5" not in json.dumps(summary) and "12" not in json.dumps(summary)

    placeholder = PlayerSnapshot(PlayerProfile("loader", ("a",), 60, 1), "")
    payload = {
        "userInfo": {
            "uid": 77, "level": 5, "exp": 1234, "stamina": 12,
            "last_stamina_recover": "2026-12-17T00:00:00Z",
            "current_storybattle_nodeid": 9001,
            "first_login_today": "2026-12-17T00:00:00Z",
        },
        "itemList": [{"item_id": 2, "num": 3}, {"item_id": 11, "num": 4}],
        "personalityList": [{"personality_id": 10601, "level": 80},
                            {"personality_id": 10101, "level": 1}],
        "egoList": [{"ego_id": 20101}, {"ego_id": 20102}],
        "mailList": [{"mail_id": 1}, {"mail_id": 2}],
        "mainChapterStateList": [
            {"id": 1, "subcss": [
                {"id": 100, "nss": [{"id": 10001, "ct": 2}]},
                {"id": 110, "nss": [{"id": 11001, "ct": 1},
                                    {"id": 11002, "ct": 0}]},
            ]},
            {"id": 91, "subcss": [
                {"id": 9130, "nss": [{"id": 913001, "ct": 2}]},
            ]},
        ],
    }
    parsed = parse_full_response(
        placeholder, {"updated": payload, "public_uid": "FRIEND01"})
    resources = dict(parsed.resources)
    assert parsed.profile.level == 5 and parsed.profile.name == "loader"
    assert parsed.profile.steam_seconds == 60 and parsed.profile.achievements == ("a",)
    assert parsed.profile.game_uid == 77 and parsed.profile.exp == 1234
    assert parsed.profile.friend_code == "FRIEND01"
    # 后续有效响应未带好友码时保留上次已取得的值。
    kept = parse_full_response(parsed, {"updated": payload})
    assert kept.profile.friend_code == "FRIEND01"
    assert parsed.identities == (10101, 10601)
    assert parsed.egos == (20101, 20102)
    assert parsed.current_story_node == 9001
    assert parsed.story_subchapter_id == 110
    assert parsed.story_cleared_nodes == 1 and parsed.story_total_nodes == 2
    assert parsed.stamina_recover_at == "2026-12-17T00:00:00Z"
    assert parsed.mail_count == 2
    assert parsed.profile.game_launches == 0
    # 模块数量变化不再生成旧合成时间字段，启动次数由启动器本地字段统一维护。
    crafted = parse_full_response(
        parsed, {"updated": dict(payload, itemList=[
            {"item_id": 2, "num": 3}, {"item_id": 11, "num": 9}])})
    assert not hasattr(crafted, "modules_crafted_at")
    assert crafted.profile.game_launches == 0
    unchanged = parse_full_response(crafted, {"updated": payload})
    assert unchanged.profile.game_launches == 0
    # 邮件字段缺失时保留上次数量；空列表表示已确认没有未领取邮件。
    kept_mail = parse_full_response(
        parsed, {"updated": {k: v for k, v in payload.items() if k != "mailList"}})
    assert kept_mail.mail_count == 2
    assert parse_full_response(
        parsed, {"updated": dict(payload, mailList=[])}).mail_count == 0
    assert resources["stamina"] == 12
    assert resources["lunacy"] == 3 and resources["modules"] == 4
    assert parsed.summary() == {
        "level": 5, "exp": 1234, "game_updated_at": parsed.game_updated_at,
        "achievements": 1, "game_launches": 0,
        "steam_seconds": 60, "steam_accounts": 1,
        "identities": 2, "egos": 2, "stamina": 12, "lunacy": 3, "modules": 4}

    # 官方数据「是否有变化」的签名：只比较服务器展示字段。
    base_snap = PlayerSnapshot(
        PlayerProfile("n", ("a",), 60, 1, level=5, game_uid=77), "t1",
        resources=(("stamina", 12),), story_subchapter_id=110, mail_count=2)
    same_snap = replace(
        base_snap, captured_at="t2", game_updated_at="t3",
        profile=replace(base_snap.profile, steam_seconds=99,
                        achievements=("b",), game_launches=9))
    assert _snapshot_signature(base_snap) == _snapshot_signature(same_snap)
    assert _snapshot_signature(base_snap) != _snapshot_signature(
        replace(base_snap, resources=(("stamina", 13),)))
    assert _snapshot_signature(base_snap) != _snapshot_signature(
        replace(base_snap, story_subchapter_id=111))
    assert _snapshot_signature(None) is None

    # 空持有列表是已确认的空，不等于未知。
    empty = dict(payload, personalityList=[], egoList=[])
    parsed_empty = parse_full_response(placeholder, {"updated": empty})
    assert parsed_empty.identities == () and parsed_empty.egos == ()
    assert parsed_empty.summary()["identities"] == 0

    # 缺失或损坏的集合视图必须整体拒绝，不能把旧收藏清空。
    for broken in (
        {k: v for k, v in payload.items() if k != "personalityList"},
        {k: v for k, v in payload.items() if k != "egoList"},
        dict(payload, personalityList=[{"personality_id": 1}, {"personality_id": 1}]),
        dict(payload, egoList=[{"ego_id": "1"}]),
        dict(payload, itemList=[{"item_id": 2, "num": 1}, {"item_id": 2, "num": 2}]),
    ):
        try:
            parse_full_response(placeholder, {"updated": broken})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid full view accepted")

    # 旧快照缺少新增字段时仍可加载。
    import sqlite3
    from dataclasses import asdict
    from functions.base.player_core.user_player import _cache
    old = PlayerSnapshot(placeholder.profile, "t0",
                         identities=None, egos=None, resources=None)
    legacy = asdict(old)
    legacy["profile"].pop("game_uid")
    legacy["profile"].pop("exp")
    legacy["profile"].pop("friend_code")
    legacy["profile"].pop("game_launches")
    legacy.pop("current_story_node")
    legacy.pop("stamina_recover_at")
    legacy.pop("modules_crafted_at", None)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE profiles (account TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    db.execute("INSERT INTO profiles VALUES (?, ?)",
               ("k", json.dumps(legacy, ensure_ascii=False)))
    loaded = _cache(db, "k")
    assert loaded.profile.level is None and loaded.profile.game_uid is None
    assert loaded.profile.friend_code is None
    assert loaded.profile.game_launches == 0
    assert loaded.identities is None and loaded.current_story_node is None

    # 启动器账号与游戏 UID 一对一绑定校验。
    from functions.base.player_core.user_player import (
        PlayerManager, _check_binding)
    db2 = sqlite3.connect(":memory:")
    assert _check_binding(db2, "a", 77)
    assert _check_binding(db2, "a", 77)
    assert not _check_binding(db2, "a", 78)
    assert not _check_binding(db2, "b", 77)
    assert _check_binding(db2, "b", 99)

    # 官方登录入口不再因为游戏正在运行而提前拒绝，能够继续进入取材料阶段。
    from functions.base.player_core import official_login
    from functions.extension.addon import addon_host
    saved_running = addon_host.game_running
    saved_materials = official_login.fetch_materials
    addon_host.game_running = lambda: True

    def _probe_materials():
        raise OfficialProtocolError("materials_probe")

    official_login.fetch_materials = _probe_materials
    try:
        for fetch in (official_login.fetch_profile_response,
                      official_login.fetch_profile_once,
                      official_login.login_once):
            try:
                fetch()
            except OfficialProtocolError as exc:
                assert str(exc) == "materials_probe"
            else:
                raise AssertionError("fetch stopped before materials stage")
    finally:
        official_login.fetch_materials = saved_materials
        addon_host.game_running = saved_running

    # 旧版分散状态文件迁移进统一状态：保留账号进度，旧文件清理掉。
    import tempfile as _tempfile
    from functions.base.player_core import user_status, user_system
    with _tempfile.TemporaryDirectory() as user_tmp:
        user_path = Path(user_tmp) / "settings.json"
        legacy_record = {
            "user_id": {"name": "用户ID", "type": "string",
                        "default": "", "value": "FL-OLD",
                        "description": "x"},
            "unlocked_skins": {"name": "已解锁皮肤", "type": "list",
                               "default": [], "value": ["faust"],
                               "description": "x"},
            "completed_achievements": {"name": "已完成成就", "type": "list",
                                       "default": [], "value": ["ach"],
                                       "description": "x"},
            "game_launches": {"name": "游戏启动次数", "type": "int",
                              "default": 0, "value": 4,
                              "description": "x"},
            "launch_log_mark": {"name": "游戏日志启动标记", "type": "float",
                                "default": 0.0, "value": 1.5,
                                "description": "x"},
            "launch_upload_pending": {"name": "启动次数待上传", "type": "bool",
                                      "default": False, "value": True,
                                      "description": "x"},
            "server_profile": {"name": "服务端资料", "type": "dict",
                               "default": {}, "value": {"id": "FL-OLD"},
                               "description": "x"},
        }
        user_path.write_text(json.dumps(legacy_record, ensure_ascii=False),
                             encoding="utf-8")
        restrictions_path = Path(user_tmp) / "restrictions.json"
        restrictions_path.write_text("{}", encoding="utf-8")

        saved_user_dir = user_system.user_dir
        saved_status_dir = user_status.status_dir
        saved_restrictions_flag = user_system._legacy_restrictions_checked
        saved_profile = (user_system._PROFILE_CACHE["uid"],
                         user_system._PROFILE_CACHE["profile"])
        user_system.user_dir = lambda: user_tmp
        user_status.status_dir = lambda: user_tmp
        user_system._legacy_restrictions_checked = False
        try:
            migrated = user_system.load_user()
            # 旧记录迁移保留原账号与进度，不再重新生成身份。
            assert migrated["user_id"] == "FL-OLD"
            assert "faust" in migrated["unlocked_skins"]
            assert migrated["completed_achievements"] == ["ach"]
            assert migrated["game_launches"] == 4
            assert migrated["launch_log_mark"] == 1.5
            assert migrated["launch_upload_pending"] is True
            assert not user_path.exists()
            assert not restrictions_path.exists()
            status_path = Path(user_tmp) / "user_status.json"
            on_disk = json.loads(status_path.read_text(encoding="utf-8"))
            assert "server_profile" not in on_disk["user"]
            assert isinstance(on_disk["user"]["unlocked_skins"], list)
            # 旧 cloud_sync.marker 不沿用，升级后补一次完整同步。
            assert "cloud_sync" not in on_disk
            assert on_disk.get("legacy_login_pending") == "FL-OLD"

            # 服务端资料只放内存缓存，不会写入状态文件。
            user_system._remember_server_profile(
                fresh["user_id"], {"ok": True, "profile_token": "tok",
                                   "user_name": "name"})
            assert user_system.server_profile()["profile_token"] == "tok"
            after_cache = json.loads(status_path.read_text(encoding="utf-8"))
            assert "server_profile" not in after_cache["user"]
        finally:
            user_system.user_dir = saved_user_dir
            user_status.status_dir = saved_status_dir
            user_system._legacy_restrictions_checked = saved_restrictions_flag
            user_system._PROFILE_CACHE["uid"] = saved_profile[0]
            user_system._PROFILE_CACHE["profile"] = saved_profile[1]

    # PlayerManager 接入模拟提供器：首次绑定、冲突保留旧快照、失败保留旧值。
    import copy
    import os
    import tempfile
    import time
    from functions.base.player_core import user_api
    from functions.base.player_core import user_player as up
    saved = (up.get_settings_manager, up.steam_playtime.read_playtime,
             up.user_system.load_user, up.user_system.save_user,
             up.user_system.user_dir)

    class _Settings:
        def get_setting(self, key):
            return {"enable_local_player": True,
                    "refresh_player_on_start": True,
                    "user_name": "tester"}.get(key)

    def _payload(uid, level):
        return {"userInfo": {"uid": uid, "level": level, "exp": level * 10,
                             "stamina": 12},
                "itemList": [{"item_id": 2, "num": 3}, {"item_id": 11, "num": 4}],
                "personalityList": [{"personality_id": 10101}],
                "egoList": [{"ego_id": 20101}],
                "mainChapterStateList": [
                    {"id": 1, "subcss": [
                        {"id": 110, "nss": [{"id": 11001, "ct": 2}]},
                    ]},
                ]}

    with tempfile.TemporaryDirectory() as tmp:
        log_dir = os.path.join(tmp, "logs")
        os.makedirs(log_dir, exist_ok=True)
        old_log_env = os.environ.get("LIMBUS_LOG_DIR")
        os.environ["LIMBUS_LOG_DIR"] = log_dir
        state = {"user": up.user_system._new_user("FL-TEST")}
        state["user"]["completed_achievements"] = ["ach"]

        def _load_user():
            return copy.deepcopy(state["user"])

        def _save_user(data):
            state["user"] = copy.deepcopy(data)
            return True

        up.get_settings_manager = lambda: _Settings()
        up.steam_playtime.read_playtime = lambda: {"ok": False, "error": "offline"}
        up.user_system.load_user = _load_user
        up.user_system.save_user = _save_user
        up.user_system.user_dir = lambda: tmp
        try:
            calls = []
            current = {"uid": 77, "level": 5}

            def fetch(key, event):
                calls.append(event)
                return {"updated": json.loads(json.dumps(
                    _payload(current["uid"], current["level"]))),
                    "public_uid": "FRIEND01"}

            managers = []

            legacy_key = _account({"user_id": {"value": "FL-TEST"}})

            def new_manager(**kwargs):
                manager = PlayerManager(
                    fetch_official=kwargs.pop("fetch_official", fetch),
                    game_running=kwargs.pop("game_running", lambda: False))
                managers.append(manager)
                return manager

            try:
                m1 = new_manager()
                first = m1.trigger("startup").result(timeout=5)
                assert first.profile.game_uid == 77 and first.profile.level == 5
                assert first.profile.friend_code == "FRIEND01"
                assert first.identities == (10101,) and first.egos == (20101,)
                assert first.story_subchapter_id == 110
                assert calls == ["startup"]

                # 没有玩过游戏：再次启动启动器只读缓存，不再获取。
                m2 = new_manager()
                cached = m2.trigger("startup").result(timeout=5)
                assert calls == ["startup"]
                assert cached.profile.level == 5

                # 游戏启动只打待刷新标签；退出时必定获取一次。
                current.update(uid=88, level=9)
                m3 = new_manager()
                m3.trigger("startup").result(timeout=5)
                assert calls == ["startup"]
                m3.trigger("game_start").result(timeout=5)
                second = m3.trigger("game_exit").result(timeout=5)
                assert calls == ["startup", "game_exit"]
                # 游戏账号与启动器账号绑定冲突：保留旧数据，标签仍待刷新。
                assert second.profile.game_uid == 77 and second.profile.level == 5
                m4 = new_manager()
                retry = m4.trigger("startup").result(timeout=5)
                assert calls == ["startup", "game_exit", "startup"]
                assert retry.profile.game_uid == 77

                # 同一游戏账号的正常退出会写回数据并清除标签。
                current.update(uid=77, level=7)
                m4.trigger("game_start").result(timeout=5)
                updated = m4.trigger("game_exit").result(timeout=5)
                assert calls[-1] == "game_exit"
                assert updated.profile.level == 7
                m5 = new_manager()
                clean = m5.trigger("startup").result(timeout=5)
                assert calls == ["startup", "game_exit", "startup", "game_exit"]
                assert clean.profile.level == 7

                # 游戏启动后启动器被关闭（未看到退出）：下次初始化补刷。
                m5.trigger("game_start").result(timeout=5)
                m6 = new_manager()
                crash = m6.trigger("startup").result(timeout=5)
                assert calls[-1] == "startup" and crash.profile.level == 7

                # 退出刷新失败不清标签，下次初始化继续重试。
                m6.trigger("game_start").result(timeout=5)
                m6._fetch_official = lambda key, event: (_ for _ in ()).throw(
                    OfficialProtocolError("transport_failed"))
                failed = m6.trigger("game_exit").result(timeout=5)
                assert failed.profile.level == 7
                m6._fetch_official = fetch
                m7 = new_manager()
                retried = m7.trigger("startup").result(timeout=5)
                assert calls[-1] == "startup" and retried.profile.level == 7

                # 标签已清除时，单纯切换/刷新账号不应联网。
                before = len(calls)
                m7.trigger("account").result(timeout=5)
                assert len(calls) == before

                # 同步按钮触发的强制刷新忽略待刷新标签，直接取官方数据。
                current.update(uid=77, level=8)
                forced = m7.refresh_now(timeout=5)
                assert calls[-1] == "manual"
                assert forced is not None and forced.profile.level == 8
                assert forced.profile.friend_code == "FRIEND01"
                before = len(calls)
                m7.trigger("account").result(timeout=5)
                assert len(calls) == before

                # 旧快照缺少好友码时，初始化补取一次，之后恢复只读缓存。
                legacy_data = json.loads(json.dumps(asdict(forced)))
                legacy_data["profile"]["friend_code"] = None
                path = Path(tmp) / "player.db"
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE profiles SET payload=? WHERE account=?",
                               (json.dumps(legacy_data), legacy_key))
                current.update(uid=77, level=9)
                m8 = new_manager()
                backfilled = m8.trigger("startup").result(timeout=5)
                assert calls[-1] == "startup"
                assert backfilled.profile.friend_code == "FRIEND01"
                assert backfilled.profile.level == 9
                before = len(calls)
                m9 = new_manager()
                m9.trigger("startup").result(timeout=5)
                assert len(calls) == before
                for manager in (m8, m9):
                    managers.remove(manager)
                    manager._pool.shutdown(wait=True)

                # 官方资料超过一天未同步时，初始化即使标签为 clean 也强制刷新一次。
                with closing(sqlite3.connect(path)) as db, db:
                    row = db.execute(
                        "SELECT payload FROM profiles WHERE account=?",
                        (legacy_key,)).fetchone()
                    stale = json.loads(row[0])
                    stale["game_updated_at"] = "2000-01-01T00:00:00+00:00"
                    db.execute("UPDATE profiles SET payload=? WHERE account=?",
                               (json.dumps(stale), legacy_key))
                before = len(calls)
                m10 = new_manager()
                daily = m10.trigger("startup").result(timeout=5)
                assert calls[-1] == "startup" and len(calls) == before + 1
                assert daily.profile.level == 9
                for manager in (m10,):
                    managers.remove(manager)
                    manager._pool.shutdown(wait=True)
                before = len(calls)

                # 游戏运行中启动器初始化同样允许获取官方数据（不再拦截取票）。
                m7.trigger("game_start").result(timeout=5)
                locked = new_manager(game_running=lambda: True)
                running_data = locked.trigger("startup").result(timeout=5)
                assert calls[-1] == "startup" and len(calls) == before + 1
                assert running_data.profile.level == 9
                locked.trigger("game_exit").result(timeout=5)
                assert calls[-1] == "game_exit"

                # 初始化检查本地日志：空日志只建立基准，不触发启动变化。
                before = len(calls)
                m11 = new_manager()
                baseline = m11.trigger("startup").result(timeout=5)
                assert len(calls) == before and baseline.profile.level == 9
                assert m11.wait_startup() is False
                assert up.user_system.game_launches() == 0

                # 模拟启动器关闭期间游戏自行启动两次：日志活动时间晚于标记。
                old_mark = time.time() - 100
                state["user"]["launch_log_mark"] = old_mark
                for idx, name in enumerate(("Player-prev.log", "Player.log")):
                    log_path = os.path.join(log_dir, name)
                    with open(log_path, "w", encoding="utf-8") as fh:
                        fh.write("session\n")
                    stamp = time.time() - 50 + idx * 5
                    os.utime(log_path, (stamp, stamp))
                current.update(uid=77, level=10)
                before = len(calls)
                m12 = new_manager()
                offline = m12.trigger("startup").result(timeout=5)
                assert len(calls) == before + 1 and calls[-1] == "startup"
                assert offline.profile.level == 10
                assert offline.profile.game_launches == 2
                assert m12.wait_startup() is True
                assert up.user_system.game_launches() == 2
                assert up.user_system.launches_upload_pending() is True

                # 无新增启动但仍有待上传记录：初始化只触发上传标记，不重取资料。
                before = len(calls)
                m13 = new_manager()
                m13.trigger("startup").result(timeout=5)
                assert len(calls) == before
                assert m13.wait_startup() is True
                up.user_system.mark_launches_uploaded(2)
                assert up.user_system.launches_upload_pending() is False
                before = len(calls)
                m14 = new_manager()
                m14.trigger("startup").result(timeout=5)
                assert len(calls) == before
                assert m14.wait_startup() is False

                # 启动器运行期间游戏启动再退出：退出时记录一次并刷新资料。
                log_path = os.path.join(log_dir, "Player.log")
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write("another session\n")
                # Windows 上创建时间也会计入活动时间，用晚于标记的修改时间模拟新会话。
                stamp = time.time() + 2
                os.utime(log_path, (stamp, stamp))
                current.update(uid=77, level=11)
                m14.trigger("game_start").result(timeout=5)
                exited = m14.trigger("game_exit").result(timeout=5)
                assert calls[-1] == "game_exit"
                assert exited.profile.level == 11
                assert exited.profile.game_launches == 3
                assert up.user_system.launches_upload_pending() is True
                # 旧计数上传不能清掉更新后的 pending。
                up.user_system.mark_launches_uploaded(2)
                assert up.user_system.launches_upload_pending() is True
                up.user_system.mark_launches_uploaded(3)
                assert up.user_system.launches_upload_pending() is False

                # 游玩时长上报携带启动次数，失败不清 pending。
                captured = {}
                old_request = user_api._request
                try:
                    def fake_request(method, path, payload=None, **kwargs):
                        captured["method"] = method
                        captured["path"] = path
                        captured["payload"] = payload
                        return {"ok": True, "data": {}}
                    user_api._request = fake_request
                    res = user_api.report_playtime(3600, overwrite=True,
                                                   game_launches=3)
                    assert res.get("ok") and captured["payload"] == {
                        "playtime": 3600, "game_launches": 3}
                    user_api.report_playtime(60, overwrite=False,
                                             game_launches=3)
                    assert captured["payload"] == {"add": 60, "game_launches": 3}
                finally:
                    user_api._request = old_request

                # 成功上报启动次数后清除待上传标记；失败时保留以便下次重试。
                state["user"]["launch_upload_pending"] = True
                old_report = user_api.report_playtime
                old_playtime = up.steam_playtime.read_playtime
                reported = []
                try:
                    up.steam_playtime.read_playtime = lambda: {
                        "ok": True, "seconds": 120, "hours": 0, "minutes": 2}
                    user_api.report_playtime = lambda seconds, overwrite=True, game_launches=None: (
                        reported.append((seconds, overwrite, game_launches)) or
                        {"ok": True, "data": {}})
                    synced = up.user_system.sync_playtime(overwrite=True)
                    assert synced.get("ok") is True
                    assert reported == [(120, True, 3)]
                    assert up.user_system.launches_upload_pending() is False
                    state["user"]["launch_upload_pending"] = True
                    user_api.report_playtime = lambda *args, **kwargs: {
                        "ok": False, "error": "offline"}
                    failed = up.user_system.sync_playtime(overwrite=True)
                    assert failed.get("ok") is False
                    assert up.user_system.launches_upload_pending() is True
                finally:
                    user_api.report_playtime = old_report
                    up.steam_playtime.read_playtime = old_playtime
            finally:
                for manager in managers:
                    manager._pool.shutdown(wait=True)
        finally:
            (up.get_settings_manager, up.steam_playtime.read_playtime,
             up.user_system.load_user, up.user_system.save_user,
             up.user_system.user_dir) = saved
            if old_log_env is None:
                os.environ.pop("LIMBUS_LOG_DIR", None)
            else:
                os.environ["LIMBUS_LOG_DIR"] = old_log_env

    # 日志启动统计：无标记只建立基准，之后按晚于标记的活动时间计数。
    from functions.base.game import game_log
    with tempfile.TemporaryDirectory() as log_tmp:
        assert game_log.launches_since_mark(0, log_tmp) == (0, None)
        base = time.time() + 1000
        player_log = Path(log_tmp) / "Player.log"
        player_log.write_text("x", encoding="utf-8")
        os.utime(player_log, (base, base))
        assert game_log.launches_since_mark(0, log_tmp) == (0, base)
        assert game_log.launches_since_mark(base, log_tmp) == (0, base)
        prev_log = Path(log_tmp) / "Player-prev.log"
        prev_log.write_text("y", encoding="utf-8")
        os.utime(prev_log, (base + 10, base + 10))
        assert game_log.launches_since_mark(base - 5, log_tmp) == (2, base + 10)
        assert game_log.launches_since_mark(base + 5, log_tmp) == (1, base + 10)
        assert len(game_log.log_sessions(log_tmp)) == 2

    # 协议材料在进程内复用，避免每次刷新重复拉取；拉取失败时沿用上次材料。
    from functions.base.player_core import official_login
    calls = []
    remote = official_login._fetch_materials_remote
    try:
        official_login.reset_materials_cache()
        official_login._fetch_materials_remote = lambda: (calls.append(1), materials)[1]
        first = official_login.fetch_materials()
        second = official_login.fetch_materials()
        assert first is second and len(calls) == 1

        def broken():
            raise OfficialProtocolError("materials_unavailable")

        official_login._fetch_materials_remote = broken
        # 缓存过期后拉取失败时沿用上次材料。
        official_login._materials_cache["at"] = 0.0
        assert official_login.fetch_materials() is first
        official_login.reset_materials_cache()
        try:
            official_login.fetch_materials()
        except OfficialProtocolError:
            pass
        else:
            raise AssertionError("missing stale materials fallback")
    finally:
        official_login._fetch_materials_remote = remote
        official_login.reset_materials_cache()

    # 玩家快照上传：整理公开字段，并通过配置的 me_player 路由提交。
    from functions.base.player_core import player_view, user_api
    saved_overview = player_view.get_player_overview
    try:
        player_view.get_player_overview = lambda: {
            "ok": True, "available": True, "enabled": True,
            "has_game_data": True,
            "profile": {
                "level": 12, "exp": 345, "friend_code": "FRIEND01",
                "steam_seconds": 7200, "achievements": 2,
                "game_launches": 3,
            },
            "identities": 3, "egos": 2,
            "core_resources": [
                {"key": "lunacy", "name": "狂气", "count": 30},
                {"key": "stamina", "name": "脑啡肽", "count": 16},
                {"key": "modules", "name": "脑啡肽模块", "count": 7},
            ],
            "items": [{
                "id": 201, "name": "纺锤", "count": 9,
                "desc": "可兑换物品", "flavor": "背景故事",
            }],
            "current_story_node": 1234,
            "story_progress": {
                "subchapter_id": 110, "label": "章节X",
                "cleared_nodes": 6, "total_nodes": 7,
            },
            "stamina_recover_at": "2026-12-17T02:00:00Z",
            "stamina_as_of": "2026-12-17T02:25:00+00:00",
            "stamina_max": 88,
            "mail_count": 3,
            "captured_at": "2026-12-17T02:25:00+00:00",
            "game_updated_at": "2026-12-17T02:00:00+00:00",
        }
        payload = up.user_system._build_player_payload()
        assert payload and payload["available"]
        assert payload["profile"]["level"] == 12
        assert payload["profile"]["game_launches"] == 3
        assert payload["core_resources"] == [
            {"key": "lunacy", "count": 30},
            {"key": "stamina", "count": 16},
            {"key": "modules", "count": 7},
        ]
        assert payload["items"] == [{"id": 201, "count": 9}]
        assert "name" not in payload["items"][0]
        assert "desc" not in payload["items"][0]
        assert "flavor" not in payload["items"][0]
        assert "game_uid" not in payload["profile"]
        captured = {}
        old_request = user_api._request
        try:
            def fake_request(method, path, payload=None, **kwargs):
                captured.update({
                    "method": method, "path": path, "payload": payload,
                })
                return {"ok": True, "data": {}}

            user_api._request = fake_request
            res = user_api.push_player(payload)
            assert res.get("ok")
            assert captured["method"] == "POST"
            config_path = user_api.api_path("me_player")
            if config_path:
                assert captured["path"] == config_path
                assert config_path.endswith("/api/me/player")
            assert captured["payload"] is payload
        finally:
            user_api._request = old_request

        # 没有可用快照时跳过上传。
        player_view.get_player_overview = lambda: {
            "ok": True, "available": False, "enabled": True,
        }
        assert up.user_system._build_player_payload() is None
    finally:
        player_view.get_player_overview = saved_overview
    print("Passed player fetch chain checks")


if __name__ == "__main__":
    main()
