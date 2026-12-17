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

    placeholder = PlayerSnapshot(PlayerProfile("", (), None, 0), "")
    parsed = parse_full_response(placeholder, {"updated": {
        "userInfo": {"level": 5, "stamina": 12},
        "itemList": [{"item_id": 2, "num": 3}, {"item_id": 11, "num": 4}]}})
    resources = dict(parsed.resources)
    assert parsed.profile.level == 5 and parsed.profile.name == ""
    assert resources["stamina"] == 12
    assert resources["lunacy"] == 3 and resources["modules"] == 4
    print("Passed player fetch chain checks")


if __name__ == "__main__":
    main()
