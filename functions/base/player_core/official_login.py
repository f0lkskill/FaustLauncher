"""本机官方玩家数据读取链路：Steam 票据 -> 官方登录 -> 游戏会话（只读）。

只使用用户自己的 Steam 会话与游戏安装。票据与游戏会话凭据只存在于内存，
不打印、不写文件；失败时抛出的异常只包含稳定原因码，不含原始响应。
游戏进程运行期间拒绝取票与官方登录：重新登录会覆盖/顶掉游戏内登录态。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import json
import ssl
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from functions.base.player_core import protocol_probe
from functions.base.player_core.steam_ticket import (
    SteamTicketError,
    acquire_steam_ticket,
)


class OfficialProtocolError(RuntimeError):
    """协议或传输失败；消息只含稳定原因码，不含凭据与响应体。"""


def _game_running_self_check() -> bool:
    """自检游戏是否正在运行；任一探针异常都按运行中处理（fail-closed）。

    多个独立信号取并集：进程快照接口、严格进程查询、钩子模块进程查找。
    只要有一个认为游戏在跑，或检查本身失败，就禁止读取官方资料，避免
    Steam 票据重新登录把游戏内登录态顶掉。
    """
    try:
        from functions.extension.addon.addon_host import game_running
        if game_running():
            return True
    except Exception:
        return True
    try:
        from functions.extension.addon.addon_host import game_running_strict
        if game_running_strict():
            return True
    except Exception:
        return True
    try:
        from functions.hook.memory import is_process_running
        if is_process_running("LimbusCompany.exe"):
            return True
    except Exception:
        return True
    return False


def _ensure_game_not_running():
    """游戏运行中直接拒绝；错误码供上层保留待刷新标签等待游戏退出。"""
    if _game_running_self_check():
        raise OfficialProtocolError("game_running_skipped")


def _official_config() -> dict:
    """读取 web_config.json 的 official_api 配置段。"""
    try:
        from functions.base.config.web_config import get_official_api_config
        data = get_official_api_config()
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def _required_text(cfg: dict, key: str) -> str:
    value = str(cfg.get(key) or "").strip()
    if not value:
        raise OfficialProtocolError(f"official_api_config_missing:{key}")
    return value


def _required_number(cfg: dict, key: str, *, integer: bool = False,
                     allow_zero: bool = False):
    raw = cfg.get(key)
    if isinstance(raw, bool):
        raw = None
    try:
        value = int(raw) if integer else float(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or (value < 0 if allow_zero else value <= 0):
        raise OfficialProtocolError(f"official_api_config_missing:{key}")
    return value


def _materials_ttl_seconds():
    """材料缓存时长；配置缺失时返回 None（缓存按可用处理）。"""
    raw = _official_config().get("materials_ttl_seconds")
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


class SimpleCryptoCodec:
    """与游戏客户端一致的紧凑 JSON + 旋转 XOR 流编码。"""

    def __init__(self, xor_source: str, base64_source: str):
        self._xor_source = xor_source.encode("utf-8")
        try:
            self._base64_source = base64.b64decode(
                base64_source, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise OfficialProtocolError("codec_literals_invalid") from exc
        if not self._xor_source or not self._base64_source:
            raise OfficialProtocolError("codec_literals_invalid")

        mid = bytearray()
        for index, byte in enumerate(self._base64_source):
            value = ((byte ^ self._xor_source[
                index % len(self._xor_source)]) + 5) & 0xFF
            mid.append(((value >> 4) | (value << 4)) & 0xFF)
        self._key = hashlib.sha512(bytes(mid)).digest()

    def _xor_stream(self, data: bytes, unix_ms: int) -> bytes:
        start = (unix_ms - 3) % len(self._key)
        return bytes(
            byte ^ self._key[(start + index) % len(self._key)]
            for index, byte in enumerate(data)
        )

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
    """GET 公开材料；只对连接阶段做有限重试，不重试游戏业务请求。"""
    cfg = _official_config()
    user_agent = _required_text(cfg, "materials_user_agent")
    timeout = _required_number(cfg, "materials_timeout")
    max_bytes = int(_required_number(cfg, "max_material_bytes", integer=True))
    retries = int(_required_number(cfg, "materials_retry_count", integer=True))
    delay = _required_number(cfg, "materials_retry_delay", allow_zero=True)
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": user_agent,
    })
    raw = None
    for attempt in range(retries):
        try:
            # 材料主机的 TLS 握手偶发很慢；单次超时收紧，失败时由调用方
            # 决定是否沿用旧材料。
            with urlopen(request, timeout=timeout) as response:
                if response.geturl() != url:
                    raise OfficialProtocolError("materials_redirected")
                if response.headers.get_content_type() == "text/html":
                    raise OfficialProtocolError("materials_frontend_html")
                raw = response.read(max_bytes + 1)
            break
        except OSError as exc:
            if attempt == retries - 1:
                raise OfficialProtocolError("materials_unavailable") from exc
            time.sleep(delay)

    if raw is None:
        raise OfficialProtocolError("materials_unavailable")
    if len(raw) > max_bytes:
        raise OfficialProtocolError("materials_too_large")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise OfficialProtocolError("materials_invalid_json") from exc


_materials_lock = threading.Lock()
_materials_cache = {"at": 0.0, "materials": None}


def _fetch_materials_remote():
    """并发拉取两份公开材料并校验完整性；材料不稳定，单次刷新内只取一次。"""
    cfg = _official_config()
    origin = _required_text(cfg, "materials_origin").rstrip("/")
    path_template = _required_text(cfg, "materials_path")
    sign_in_op = _required_text(cfg, "sign_in_operation")
    urls = {
        kind: origin + path_template.format(kind=kind)
        for kind in ("profile", "codec-literals")
    }
    with ThreadPoolExecutor(max_workers=2,
                            thread_name_prefix="materials") as pool:
        futures = {
            kind: pool.submit(_fetch_json, url)
            for kind, url in urls.items()
        }
        envelopes = {
            kind: future.result()
            for kind, future in futures.items()
        }

    for kind, envelope in envelopes.items():
        check = protocol_probe.inspect_material(kind, envelope)
        if check["status"] != "shape_valid" or not check["integrity_verified"]:
            raise OfficialProtocolError(f"{kind}_integrity_failed")

    profile = envelopes["profile"].get("profile", envelopes["profile"])
    literals = envelopes["codec-literals"].get(
        "literals", envelopes["codec-literals"])
    packet_ids = profile.get("packet_ids", {})
    if sign_in_op not in packet_ids:
        raise OfficialProtocolError("sign_in_operation_missing")
    codec = SimpleCryptoCodec(
        literals["xor_source"], literals["base64_source"])
    return ProtocolMaterials(profile=profile, literals=literals, codec=codec)


def reset_materials_cache():
    """测试或版本变化时清空进程内材料缓存。"""
    with _materials_lock:
        _materials_cache["materials"] = None
        _materials_cache["at"] = 0.0


def fetch_materials(force=False):
    """取得协议材料；在配置的 TTL 内复用同一次结果，避免每次刷新重复拉取。"""
    if not force:
        with _materials_lock:
            cached = _materials_cache["materials"]
            cached_at = _materials_cache["at"]
        if cached is not None:
            ttl = _materials_ttl_seconds()
            fresh = (ttl is None
                     or time.monotonic() - cached_at < ttl)
            if fresh:
                return cached

    try:
        materials = _fetch_materials_remote()
    except OfficialProtocolError:
        # 材料主机抖动时沿用上次材料；若版本已变化，登录会失败并保留旧快照，
        # 下次刷新会重新拉取材料。
        with _materials_lock:
            stale = _materials_cache["materials"]
        if stale is not None:
            print("[Player] 协议材料获取失败，沿用上次材料")
            return stale
        raise

    with _materials_lock:
        _materials_cache["materials"] = materials
        _materials_cache["at"] = time.monotonic()
    return materials


def _post_encrypted(path, body, unix_ms, packet_id):
    """向官方接口发送加密请求体并读取原始响应。"""
    cfg = _official_config()
    origin = _required_text(cfg, "server_origin")
    user_agent = _required_text(cfg, "user_agent")
    timeout = _required_number(cfg, "request_timeout")
    max_bytes = int(_required_number(cfg, "max_response_bytes", integer=True))
    parts = urlsplit(origin)
    if parts.scheme != "https" or not parts.hostname:
        raise OfficialProtocolError("official_api_config_invalid:server_origin")
    prefix = parts.path.rstrip("/")
    target_path = (prefix + "/" + path.lstrip("/")) if prefix else path
    connection = http.client.HTTPSConnection(
        parts.hostname,
        parts.port or 443,
        timeout=timeout,
        context=ssl.create_default_context(),
    )
    headers = {
        "Content-Type": "application/json",
        "Content-Encrypted": str(unix_ms),
        "request-id": str(packet_id),
        "request-uuid": str(uuid.uuid4()),
        "User-Agent": user_agent,
        "Content-Length": str(len(body)),
    }
    try:
        connection.putrequest("POST", target_path, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()
        connection.send(body)
        response = connection.getresponse()
        status = response.status
        response_headers = {
            name.lower(): value
            for name, value in response.getheaders()
        }
        raw = response.read(max_bytes + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise OfficialProtocolError("transport_failed") from exc
    finally:
        connection.close()

    if len(raw) > max_bytes:
        raise OfficialProtocolError("response_too_large")
    return status, raw, response_headers


def _packet_pair(materials, operation):
    """从材料中读取某个操作对应的 (request_id, response_id)。"""
    if operation not in materials.profile.get("packet_ids", {}):
        raise OfficialProtocolError(f"{operation}_operation_missing")
    pair = materials.profile["packet_ids"][operation]
    if isinstance(pair, dict):
        return pair["request"], pair["response"]
    return pair[0], pair[1]


def _decode_envelope(materials, status, raw, headers):
    """按官方传输约定解码响应信封，返回 (decoded|None, error|None)。"""
    if status != 200:
        return None, "http_status"

    encrypted_header = headers.get("content-encrypted")
    try:
        decrypt_ms = (
            int(str(encrypted_header).strip())
            if encrypted_header is not None else 0
        )
    except ValueError:
        return None, "response_header_invalid"

    if decrypt_ms > 0:
        try:
            return materials.codec.decode_response(raw, decrypt_ms), None
        except OfficialProtocolError as exc:
            return None, str(exc)

    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "response_unreadable"
    if not isinstance(decoded, dict):
        return None, "response_unreadable"
    return decoded, None


def _checked_state(decoded, response_id):
    """返回 ``(state, error|None)``；state 非 ok 或 packetId 不符时给出原因。"""
    state = decoded.get("state")
    if not isinstance(state, str) or state.lower() != "ok":
        return state, "state_rejected"
    if decoded.get("packetId") != response_id:
        return state, "packet_id_mismatch"
    return state, None


def _sign_in(materials):
    """取 Steam 票据并单次请求官方登录，返回 ``(脱敏摘要, 会话)``。

    取票前与发送登录请求前各做一次游戏运行自检，缩小游戏中途启动的竞态窗口。
    """
    _ensure_game_not_running()
    cfg = _official_config()
    request_id, response_id = _packet_pair(
        materials, _required_text(cfg, "sign_in_operation"))
    sign_in_path = _required_text(cfg, "sign_in_path")
    game_version = materials.profile["game_version"]
    synchronous_version = materials.profile["synchronous_data_version"]

    # 票据通过独立短命子进程获取，主进程不加载游戏的 steam_api64.dll，
    # 避免 Steam 将启动器登记为 AppID 1973530 的运行中进程；用后立即清零。
    ticket = acquire_steam_ticket()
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
    # 取票子进程可能耗时数秒；真正发送登录请求前再自检一次。
    _ensure_game_not_running()
    status, raw, headers = _post_encrypted(
        sign_in_path, body, unix_ms, request_id)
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
    decoded, error = _decode_envelope(materials, status, raw, headers)
    if error is not None:
        summary["error"] = error
        return summary, None

    state, error = _checked_state(decoded, response_id)
    summary["state"] = state
    summary["packet_id_matched"] = decoded.get("packetId") == response_id
    if error is not None:
        summary["error"] = error
        return summary, None

    result = decoded.get("result")
    if (not isinstance(result, dict)
            or not isinstance(result.get("userAuth"), dict)):
        summary["error"] = "no_userauth_block"
        return summary, None
    summary["result_fields"] = sorted(
        str(key) for key in result.keys())[:32]

    user_auth = result["userAuth"]
    uid = user_auth.get("uid")
    auth_code = user_auth.get("auth_code", user_auth.get("authCode"))
    uid = uid if type(uid) is int and uid > 0 else 0
    auth_code = auth_code if isinstance(auth_code, str) else ""
    summary["uid_present"] = uid > 0
    summary["auth_code_len"] = min(len(auth_code), 512)
    if uid <= 0 or not auth_code or len(auth_code) > 512:
        summary["error"] = "session_shape_invalid"
        return summary, None

    summary["ok"] = True
    session = OfficialSession(
        uid=uid,
        game_version=game_version,
        synchronous_data_version=synchronous_version,
        materials=materials,
        auth_code=auth_code,
    )
    return summary, session


def _authenticated_request(session, path, parameters,
                           request_id, response_id):
    """携带游戏会话的只读请求；返回 ``(decoded|None, status, error|None)``。"""
    unix_ms = int(time.time() * 1000)
    envelope = {
        "userAuth": {
            "uid": session.uid,
            "dbid": 0,
            "authCode": session.auth_code,
            "version": session.game_version,
            "synchronousDataVersion": session.synchronous_data_version,
        },
        "parameters": parameters,
        "packetId": request_id,
    }
    body = session.materials.codec.encode_request(envelope, unix_ms)
    del envelope
    status, raw, headers = _post_encrypted(
        path, body, unix_ms, request_id)
    del body

    decoded, error = _decode_envelope(
        session.materials, status, raw, headers)
    if error is not None:
        return None, status, error

    state, error = _checked_state(decoded, response_id)
    if error is not None:
        return decoded, status, f"{error}:{state}"
    return decoded, status, None


def _load_user_data_packet_ids(session=None):
    """从服务器获取全量资料接口的请求/响应 packetId（记录缓存在 user_status）。"""
    from functions.base.player_core import packet_ids

    operation = _required_text(
        _official_config(), "load_user_data_operation")
    try:
        return packet_ids.get_operation_pair(
            operation,
            game_version=(session.game_version if session is not None else None),
            synchronous_data_version=(
                session.synchronous_data_version if session is not None else None))
    except packet_ids.PacketIdsError as exc:
        raise OfficialProtocolError(
            f"packet_id_resolve_failed:{exc}") from None


def _summarize_updated(updated):
    """只汇总结构与数量，不输出任何玩家具体数值或原始载荷。"""
    if not isinstance(updated, dict):
        return {"present": False}
    info = updated.get("userInfo")
    items = updated.get("itemList")
    summary = {
        "present": True,
        "field_count": len(updated),
        "field_names": sorted(str(key) for key in updated.keys())[:80],
        "has_user_info": isinstance(info, dict),
        "has_item_list": isinstance(items, list),
        "item_row_count": len(items) if isinstance(items, list) else 0,
    }
    if isinstance(info, dict):
        summary["user_info_fields"] = sorted(
            str(key) for key in info.keys())[:80]
    return summary


def _load_user_data(session):
    """在已登录会话上单次读取全量玩家资料，并立即清除会话凭据。"""
    request_id, response_id = _load_user_data_packet_ids(session)
    load_path = _required_text(_official_config(), "load_user_data_path")
    try:
        _ensure_game_not_running()
        decoded, status, error = _authenticated_request(
            session, load_path, {}, request_id, response_id)
    finally:
        session.auth_code = ""
        session.uid = 0
    return decoded, status, error, response_id


def _extract_public_uid(decoded):
    """从官方响应顶层 result.profile 中取出好友码。"""
    result = decoded.get("result") if isinstance(decoded, dict) else None
    result_profile = (
        result.get("profile") if isinstance(result, dict) else None)
    raw = (result_profile.get("public_uid")
           if isinstance(result_profile, dict) else None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def fetch_profile_response():
    """取票 -> 登录 -> 单次 LoadUserDataAll，返回供解析的完整响应。

    游戏运行中直接拒绝（``game_running_skipped``），避免覆盖游戏登录态。
    返回含 ``updated`` 与顶层 ``public_uid``（好友码，可能为 None）的字典；
    任一步失败抛出 ``OfficialProtocolError``，错误信息只含稳定原因码，
    不包含凭据或原始响应。
    """
    _ensure_game_not_running()
    materials = fetch_materials()
    summary, session = _sign_in(materials)
    if session is None:
        if summary.get("error") in ("state_rejected", "packet_id_mismatch"):
            # 材料可能已随游戏更新过期；清缓存，下次刷新重新拉取。
            reset_materials_cache()
        raise OfficialProtocolError(
            summary.get("error") or "sign_in_failed")

    decoded, status, error, response_id = _load_user_data(session)
    if error is not None:
        raise OfficialProtocolError(error)
    if not isinstance(decoded, dict):
        raise OfficialProtocolError("response_unreadable")
    updated = decoded.get("updated")
    if not isinstance(updated, dict):
        raise OfficialProtocolError("no_updated_block")

    return {
        "updated": updated,
        "public_uid": _extract_public_uid(decoded),
    }


def fetch_profile_once():
    """取票 -> 登录 -> 单次 LoadUserDataAll，返回脱敏摘要与白名单解析结果。"""
    _ensure_game_not_running()
    materials = fetch_materials()
    summary, session = _sign_in(materials)
    if session is None:
        return {"ok": False, "stage": "sign_in", "sign_in": summary}

    decoded, status, error, response_id = _load_user_data(session)
    outcome = {
        "ok": False,
        "stage": "load_user_data",
        "sign_in": summary,
        "http_status": status,
        "state": (None if not isinstance(decoded, dict)
                  else decoded.get("state")),
        "packet_id_matched": (
            isinstance(decoded, dict)
            and decoded.get("packetId") == response_id
        ),
    }
    if error is not None:
        outcome["error"] = error
        return outcome
    if not isinstance(decoded, dict):
        outcome["error"] = "response_unreadable"
        return outcome

    updated = decoded.get("updated")
    outcome["updated"] = _summarize_updated(updated)
    if not isinstance(updated, dict):
        outcome["error"] = "no_updated_block"
        return outcome

    try:
        from functions.base.player_core.user_player import (
            PlayerProfile,
            PlayerSnapshot,
            parse_full_response,
        )
        placeholder = PlayerSnapshot(PlayerProfile("", (), None, 0), "")
        parsed = parse_full_response(placeholder, {
            "updated": updated,
            "public_uid": _extract_public_uid(decoded),
        })
    except (ValueError, TypeError) as exc:
        outcome["error"] = f"parse_failed:{exc}"
        return outcome

    outcome["parsed"] = {
        "level_present": type(parsed.profile.level) is int,
        "game_uid_present": parsed.profile.game_uid is not None,
        "friend_code_present": parsed.profile.friend_code is not None,
        "exp_present": parsed.profile.exp is not None,
        "identity_count": (
            0 if parsed.identities is None else len(parsed.identities)),
        "ego_count": 0 if parsed.egos is None else len(parsed.egos),
        "resource_count": (
            0 if parsed.resources is None else len(parsed.resources)),
        "lunacy_present": (
            parsed.resources is not None
            and any(key == "lunacy" for key, _ in parsed.resources)),
        "modules_present": (
            parsed.resources is not None
            and any(key == "modules" for key, _ in parsed.resources)),
        "story_node_present": parsed.current_story_node is not None,
        "stamina_recover_present": parsed.stamina_recover_at is not None,
    }
    outcome["ok"] = True
    return outcome


def login_once():
    """取票并单次请求官方登录，返回脱敏摘要；游戏运行期间拒绝。"""
    _ensure_game_not_running()
    summary, session = _sign_in(fetch_materials())
    if session is not None:
        session.auth_code = ""
        session.uid = 0
    return summary


if __name__ == "__main__":
    try:
        outcome = fetch_profile_once()
    except OfficialProtocolError as exc:
        outcome = {"ok": False, "error": str(exc)}
    except SteamTicketError as exc:
        outcome = {"ok": False, "error": str(exc)}
    print(json.dumps(outcome, ensure_ascii=True, indent=2))
