"""本机验证链路编解码回归：使用合成字面量，不联网、不含真实凭据或协议常量。"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core.official_login import (OfficialProtocolError,
                                                        SimpleCryptoCodec)


def main():
    xor_source = "xy"
    b64_source = base64.b64encode(b"synthetic-base64-source").decode()
    codec = SimpleCryptoCodec(xor_source, b64_source)
    envelope = {"userAuth": {"uid": 0, "authCode": ""},
                "parameters": {"steamToken": "00FF", "note": "中文"},
                "packetId": 7}
    unix_ms = 1760000000123
    body = codec.encode_request(envelope, unix_ms)
    raw = codec._xor_stream(base64.b64decode(body), unix_ms)
    assert json.loads(raw.decode("utf-8")) == envelope
    assert raw == json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    # 响应外层可带双引号
    response = {"state": "ok", "packetId": 9, "result": {"userAuth": {"uid": 1}}}
    cipher = codec._xor_stream(json.dumps(response).encode(), unix_ms)
    quoted = b'"' + base64.b64encode(cipher) + b'"'
    assert codec.decode_response(quoted, unix_ms) == response
    for broken in (b"not-base64!", quoted + b"x", b'"AAAA"'):
        try:
            codec.decode_response(broken, unix_ms)
        except OfficialProtocolError:
            pass
        else:
            raise AssertionError("invalid response accepted")
    try:
        SimpleCryptoCodec("x", "%%")
    except OfficialProtocolError:
        pass
    else:
        raise AssertionError("invalid literals accepted")
    print("Passed official login codec checks")


if __name__ == "__main__":
    main()
