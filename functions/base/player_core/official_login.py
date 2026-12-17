"""本机单次验证链路：Steam 票据 -> 官方登录 -> 游戏会话（只读验证）。

只使用用户自己的 Steam 会话与游戏安装。票据与游戏会话凭据只存在于内存，
不打印、不写文件；输出只含脱敏状态字段。游戏运行期间拒绝执行。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import json
import ssl
import time
import uuid
from dataclasses import dataclass, field
from urllib.request import Request, urlopen

from functions.base.player_core import protocol_probe
from functions.base.player_core.steam_ticket import SteamTicketError, SteamTicketSession

SERVER_ORIGIN = "https://www.limbuscompanyapi.com"
MATERIALS_ORIGIN = protocol_probe.DEFAULT_BASE_URL
USER_AGENT = "UnityPlayer/6000.3.12f1 (UnityWebRequest/1.0, libcurl/7.86.0-DEV)"
SIGN_IN_PATH = "/login/SignInAsSteam"
SIGN_IN_OP = "auth.sign_in_steam"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class OfficialProtocolError(RuntimeError):
    """协议或传输失败；消息只含稳定原因码，不含凭据与响应体。"""


class SimpleCryptoCodec:
    """与游戏客户端一致的紧凑 JSON + 旋转 XOR 流编码。"""

    def __init__(self, xor_source: str, base64_source: str):
        self._xor_source = xor_source.encode("utf-8")
        try:
            self._base64_source = base64.b64decode(base64_source, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise OfficialProtocolError("codec_literals_invalid") from exc
        if not self._xor_source or not self._base64_source:
            raise OfficialProtocolError("codec_literals_invalid")
        mid = bytearray()
        for index, byte in enumerate(self._base64_source):
            value = ((byte ^ self._xor_source[index % len(self._xor_source)]) + 5) & 0xFF
            mid.append(((value >> 4) | (value << 4)) & 0xFF)
        self._key = hashlib.sha512(bytes(mid)).digest()

    def _xor_stream(self, data: bytes, unix_ms: int) -> bytes:
        start = (unix_ms - 3) % len(self._key)
        return bytes(byte ^ self._key[(start + index) % len(self._key)]
                     for index, byte in enumerate(data))

    def encode_request(self, envelope: dict, unix_ms: int) -> bytes:
        plain = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(self._xor_stream(plain, unix_ms))

    def decode_response(self, raw_body: bytes, unix_ms: int) -> dict:
        try:
            text = raw_body.decode("ascii")
        except UnicodeDecodeError as exc:
            raise OfficialProtocolError("response_not_ascii_base64") from exc
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1]
        try:
            cipher = base64.b64decode(text, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise OfficialProtocolError("response_not_ascii_base64") from exc
        plain = self._xor_stream(cipher, unix_ms)
        try:
            decoded = json.loads(plain.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise OfficialProtocolError("response_decrypt_failed") from exc
        if not isinstance(decoded, dict):
            raise OfficialProtocolError("response_not_object")
        return decoded


@dataclass
class ProtocolMaterials:
    profile: dict
    literals: dict
    codec: SimpleCryptoCodec = field(repr=False)


@dataclass
class OfficialSession:
    uid: int
    game_version: str
    synchronous_data_version: int
    materials: ProtocolMaterials = field(repr=False)
    auth_code: str = field(repr=False, default="")

    def summary(self):
        return {
            "ok": True,
            "uid_present": self.uid > 0,
            "auth_code_len": len(self.auth_code),
            "game_version": self.game_version,
            "synchronous_data_version": self.synchronous_data_version,
        }


def _fetch_json(url):
    request = Request(url, headers={
        "Accept": "application/json", "User-Agent": protocol_probe.USER_AGENT})
    try:
        with urlopen(request, timeout=10) as response:
            if response.geturl() != url:
                raise OfficialProtocolError("materials_redirected")
            if response.headers.get_content_type() == "text/html":
                raise OfficialProtocolError("materials_frontend_html")
            raw = response.read(protocol_probe.MAX_BYTES + 1)
    except OSError as exc:
        raise OfficialProtocolError("materials_unavailable") from exc
    if len(raw) > protocol_probe.MAX_BYTES:
        raise OfficialProtocolError("materials_too_large")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise OfficialProtocolError("materials_invalid_json") from exc


def fetch_materials():
    profile_envelope = _fetch_json(
        f"{MATERIALS_ORIGIN}/api/v1/protocol/profile")
    literals_envelope = _fetch_json(
        f"{MATERIALS_ORIGIN}/api/v1/protocol/codec-literals")
    for kind, envelope in (("profile", profile_envelope),
                           ("codec-literals", literals_envelope)):
        check = protocol_probe.inspect_material(kind, envelope)
        if check["status"] != "shape_valid" or not check["integrity_verified"]:
            raise OfficialProtocolError(f"{kind}_integrity_failed")
    profile = profile_envelope.get("profile", profile_envelope)
    literals = literals_envelope.get("literals", literals_envelope)
    packet_ids = profile.get("packet_ids", {})
    if SIGN_IN_OP not in packet_ids:
        raise OfficialProtocolError("sign_in_operation_missing")
    codec = SimpleCryptoCodec(literals["xor_source"], literals["base64_source"])
    return ProtocolMaterials(profile=profile, literals=literals, codec=codec)


def _post_encrypted(path, body, unix_ms, packet_id):
    connection = http.client.HTTPSConnection(
        "www.limbuscompanyapi.com", 443, timeout=15, context=ssl.create_default_context())
    headers = {
        "Content-Type": "application/json",
        "Content-Encrypted": str(unix_ms),
        "request-id": str(packet_id),
        "request-uuid": str(uuid.uuid4()),
        "User-Agent": USER_AGENT,
        "Content-Length": str(len(body)),
    }
    try:
        connection.putrequest("POST", path, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()
        connection.send(body)
        response = connection.getresponse()
        status = response.status
        response_headers = {name.lower(): value for name, value in response.getheaders()}
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise OfficialProtocolError("transport_failed") from exc
    finally:
        connection.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise OfficialProtocolError("response_too_large")
    return status, raw, response_headers


def login_once():
    """取票并单次请求官方登录；游戏运行期间拒绝。"""
    from functions.extension.addon.addon_host import game_running

    if game_running():
        raise OfficialProtocolError("game_running_skipped")
    materials = fetch_materials()
    packet_ids = materials.profile["packet_ids"][SIGN_IN_OP]
    if isinstance(packet_ids, dict):
        request_id, response_id = packet_ids["request"], packet_ids["response"]
    else:
        request_id, response_id = packet_ids
    game_version = materials.profile["game_version"]
    synchronous_version = materials.profile["synchronous_data_version"]

    with SteamTicketSession() as steam:
        ticket = steam.acquire_ticket()
        try:
            unix_ms = int(time.time() * 1000)
            envelope = {
                "userAuth": {
                    "uid": 0,
                    "dbid": 0,
                    "authCode": "",
                    "version": game_version,
                    "synchronousDataVersion": synchronous_version,
                },
                "parameters": {
                    "steamToken": bytes(ticket).hex().upper(),
                    "version": game_version,
                    "deviceModel": "Desktop",
                    "deviceLanguage": "ChineseSimplified",
                },
                "packetId": request_id,
            }
            body = materials.codec.encode_request(envelope, unix_ms)
            del envelope
        finally:
            for index in range(len(ticket)):
                ticket[index] = 0
            del ticket
        status, raw, headers = _post_encrypted(SIGN_IN_PATH, body, unix_ms, request_id)
        del body

    summary = {
        "ok": False,
        "http_status": status,
        "state": None,
        "packet_id_matched": False,
        "uid_present": False,
        "auth_code_len": 0,
        "result_fields": [],
    }
    if status != 200:
        summary["error"] = "http_status"
        return summary
    text_prefix = raw[:100].lstrip()
    if len(raw) < 100 and text_prefix.startswith(b"{"):
        try:
            plain = json.loads(raw)
            summary["state"] = plain.get("state")
        except ValueError:
            pass
        summary["error"] = "plaintext_rejection"
        return summary
    encrypted_header = headers.get("content-encrypted")
    if encrypted_header is None:
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            summary["error"] = "response_unreadable"
            return summary
    else:
        try:
            decrypt_ms = int(encrypted_header.strip())
        except ValueError:
            summary["error"] = "response_header_invalid"
            return summary
        try:
            decoded = materials.codec.decode_response(raw, decrypt_ms)
        except OfficialProtocolError as exc:
            summary["error"] = str(exc)
            return summary
    if not isinstance(decoded, dict):
        summary["error"] = "response_unreadable"
        return summary
    state = decoded.get("state")
    summary["state"] = state
    summary["packet_id_matched"] = decoded.get("packetId") == response_id
    if not isinstance(state, str) or state.lower() != "ok":
        summary["error"] = "state_rejected"
        return summary
    if not summary["packet_id_matched"]:
        summary["error"] = "packet_id_mismatch"
        return summary
    result = decoded.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("userAuth"), dict):
        summary["error"] = "no_userauth_block"
        return summary
    summary["result_fields"] = sorted(str(key) for key in result.keys())[:32]
    user_auth = result["userAuth"]
    uid = user_auth.get("uid")
    auth_code = user_auth.get("auth_code", user_auth.get("authCode"))
    uid = uid if type(uid) is int and uid > 0 else 0
    auth_code = auth_code if isinstance(auth_code, str) else ""
    summary["uid_present"] = uid > 0
    summary["auth_code_len"] = min(len(auth_code), 512)
    if uid <= 0 or not auth_code or len(auth_code) > 512:
        summary["error"] = "session_shape_invalid"
        return summary
    summary["ok"] = True
    return summary


if __name__ == "__main__":
    try:
        outcome = login_once()
    except OfficialProtocolError as exc:
        outcome = {"ok": False, "error": str(exc)}
    except SteamTicketError as exc:
        outcome = {"ok": False, "error": str(exc)}
    print(json.dumps(outcome, ensure_ascii=True, indent=2))
