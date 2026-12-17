"""资料获取链路的离线回归：合成响应、不联网、不包含真实凭据。"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core.official_login import (
    OfficialProtocolError, ProtocolMaterials, SimpleCryptoCodec,
    _checked_state, _decode_envelope, _packet_pair, _summarize_updated)
from functions.base.player_core.user_player import (
    PlayerProfile, PlayerSnapshot, parse_full_response)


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
    }
    parsed = parse_full_response(placeholder, {"updated": payload})
    resources = dict(parsed.resources)
    assert parsed.profile.level == 5 and parsed.profile.name == "loader"
    assert parsed.profile.steam_seconds == 60 and parsed.profile.achievements == ("a",)
    assert parsed.profile.game_uid == 77 and parsed.profile.exp == 1234
    assert parsed.identities == (10101, 10601)
    assert parsed.egos == (20101, 20102)
    assert parsed.current_story_node == 9001
    assert parsed.stamina_recover_at == "2026-12-17T00:00:00Z"
    assert resources["stamina"] == 12
    assert resources["lunacy"] == 3 and resources["modules"] == 4
    assert parsed.summary() == {
        "level": 5, "exp": 1234, "game_updated_at": parsed.game_updated_at,
        "achievements": 1, "steam_seconds": 60, "steam_accounts": 1,
        "identities": 2, "egos": 2, "stamina": 12, "lunacy": 3, "modules": 4}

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
    legacy.pop("current_story_node")
    legacy.pop("stamina_recover_at")
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE profiles (account TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    db.execute("INSERT INTO profiles VALUES (?, ?)",
               ("k", json.dumps(legacy, ensure_ascii=False)))
    loaded = _cache(db, "k")
    assert loaded.profile.level is None and loaded.profile.game_uid is None
    assert loaded.identities is None and loaded.current_story_node is None
    print("Passed player fetch chain checks")


if __name__ == "__main__":
    main()
