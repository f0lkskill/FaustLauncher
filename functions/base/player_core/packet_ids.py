"""操作 packetId 的每日拉取与本地缓存。

官方 ``LoadUserDataAll`` 的请求/响应 packetId 随游戏版本变化，曾经由本机
``dump.cs`` + ``GameAssembly.dll`` 静态解析（见已废弃的 dump_packet_ids.py）。
现在改为从我们自己的服务端固定记录获取，并保存在 ``user_status.json`` 的
``packet_ids`` 分区里；每天最多拉取一次，拉取失败时沿用旧记录。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, time as dt_time, timedelta
from urllib.request import Request, urlopen

from functions.base.player_core import user_status


class PacketIdsError(RuntimeError):
    """packetId 获取或格式校验失败；消息只含稳定原因码。"""


def _official_config() -> dict:
    """读取 web_config.json 的 official_api 配置段。"""
    try:
        from functions.base.config.web_config import get_official_api_config
        data = get_official_api_config()
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def _config_text(key: str) -> str:
    return str(_official_config().get(key) or "").strip()


def _section() -> str:
    """user_status.json 里存放 packetId 记录的分区名（来自配置）。"""
    name = _config_text("packet_ids_section")
    if not name:
        raise PacketIdsError("packet_ids_config_missing")
    return name


def _operation() -> str:
    """当前全量资料操作名，复用 web_config.json 的官方配置。"""
    name = _config_text("load_user_data_operation")
    if not name:
        raise PacketIdsError("packet_ids_config_missing")
    return name


def _refresh_seconds() -> float:
    try:
        value = float(_official_config().get("packet_ids_ttl_seconds") or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        raise PacketIdsError("packet_ids_config_missing")
    return value


def _cached_section() -> dict:
    data = user_status.get_section(_section())
    return data if isinstance(data, dict) else {}


def _entry_pair(section: dict, operation: str):
    """从缓存分区里取出某操作的 (req, res)；不完整返回 None。"""
    packet_ids = section.get("packet_ids") if isinstance(section, dict) else None
    if not isinstance(packet_ids, dict):
        return None
    entry = packet_ids.get(operation)
    if not isinstance(entry, dict):
        return None
    req, res = entry.get("req"), entry.get("res")
    if type(req) is int and type(res) is int:
        return req, res
    return None


def _cached_pair(operation=None):
    section = _cached_section()
    pair = _entry_pair(section, operation or _operation())
    if pair is None:
        return None, None
    return pair, section


def _now():
    """当前本地时间；独立成函数便于测试替换。"""
    return datetime.now()


def _next_weekly_check(now):
    """返回下一次必须向服务器确认 packetId 的本地时间戳。

    官方服务器每周四更新游戏数据。为了避免「周四更新前刚拉过一次，随后
    一整天都命中缓存」的情况：周四写入的缓存不算已经确认，第二天（周五）
    零点再强制确认一次；其它时间写入的缓存在下一个周四零点强制确认。
    """
    days_ahead = (3 - now.weekday()) % 7  # 0=周一，3=周四
    if days_ahead == 0:
        days_ahead = 1
    target_date = now.date() + timedelta(days=days_ahead)
    return datetime.combine(target_date, dt_time.min).timestamp()


def _fresh(section, now=None) -> bool:
    if not isinstance(section, dict):
        return False
    try:
        fetched_at = float(section.get("fetched_at") or 0)
    except (TypeError, ValueError):
        return False
    if fetched_at <= 0:
        return False
    current = (now or _now()).timestamp()
    return current - fetched_at < _refresh_seconds()


def _weekly_due(section, now=None) -> bool:
    """是否已经跨过需要强制确认的周四刷新点。"""
    if not isinstance(section, dict):
        return True
    try:
        check_at = float(section.get("weekly_check_at") or 0)
    except (TypeError, ValueError):
        return True
    if check_at <= 0:
        # 旧版缓存没有周检记录：先向服务器确认一次，写回新的周检时间。
        return True
    current = (now or _now()).timestamp()
    return current >= check_at


def fetch_packet_ids(timeout=None) -> dict:
    """从服务端拉取 packetId 固定记录，返回解析后的字典。"""
    origin = _config_text("materials_origin").rstrip("/")
    path = _config_text("packet_ids_path")
    if not origin or not path.startswith("/"):
        raise PacketIdsError("packet_ids_config_missing")
    user_agent = _config_text("materials_user_agent") or "FaustLauncher-Client/1.0"
    if timeout is None:
        try:
            timeout = float(_config_text("materials_timeout") or 0) or 10.0
        except ValueError:
            timeout = 10.0
    url = origin + path
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": user_agent,
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except OSError as exc:
        raise PacketIdsError("packet_ids_unavailable") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PacketIdsError("packet_ids_invalid") from exc
    if not isinstance(data, dict):
        raise PacketIdsError("packet_ids_invalid")
    packet_ids = data.get("packet_ids")
    if not isinstance(packet_ids, dict) or not packet_ids:
        raise PacketIdsError("packet_ids_invalid")
    return data


def _save(data: dict) -> None:
    packet_ids = data.get("packet_ids") if isinstance(data, dict) else None
    if not isinstance(packet_ids, dict):
        return
    now = _now()
    section = {
        "fetched_at": now.timestamp(),
        "weekday": now.weekday(),
        "weekly_check_at": _next_weekly_check(now),
        "game_version": str(data.get("game_version") or ""),
        "synchronous_data_version": data.get("synchronous_data_version"),
        "packet_ids": packet_ids,
    }
    user_status.set_section(_section(), section)


def _version_matches(section, game_version=None, synchronous_data_version=None) -> bool:
    """判断本地 packetId 记录是否与当前协议版本一致。

    游戏更新后旧记录虽然可能还没到 TTL，但 packetId 已随构建随机化，
    继续沿用会被官方以 ``state=104`` 拒绝，因此版本/同步版本不一致时强制刷新。
    """
    if not isinstance(section, dict):
        return False
    if game_version is not None:
        cached = str(section.get("game_version") or "").strip()
        if cached != str(game_version).strip():
            return False
    if synchronous_data_version is not None:
        cached = section.get("synchronous_data_version")
        if type(cached) is not int or cached != int(synchronous_data_version):
            return False
    return True


def ensure_packet_ids(force: bool = False, game_version=None,
                      synchronous_data_version=None) -> dict:
    """确保 ``user_status.json`` 里有可用的 packetId 记录。

    - 已有记录、未满一天、未跨过周四周检时间且版本匹配：直接返回；
    - 没有记录、已过期、跨过周四周检时间或协议版本不匹配：从服务器重新拉取
      并写回；拉取失败时若有旧记录则沿用，旧记录也没有才抛
      :class:`PacketIdsError`。
    """
    current = _cached_section()
    operation = _operation()
    now = _now()
    if (not force and _fresh(current, now)
            and not _weekly_due(current, now)
            and _entry_pair(current, operation)
            and _version_matches(current, game_version,
                                 synchronous_data_version)):
        return current
    try:
        data = fetch_packet_ids()
    except PacketIdsError:
        pair = _entry_pair(current, operation)
        if pair is not None:
            print("[Player] packetId 拉取失败，沿用上次记录")
            return current
        raise
    _save(data)
    print("[Player] packetId 记录已更新")
    return _cached_section()


def get_operation_pair(operation: str | None = None, force: bool = False,
                       game_version=None, synchronous_data_version=None):
    """返回某操作的 ``(request_id, response_id)``。"""
    operation = operation or _operation()
    section = ensure_packet_ids(
        force=force, game_version=game_version,
        synchronous_data_version=synchronous_data_version)
    pair = _entry_pair(section, operation)
    if pair is None:
        raise PacketIdsError("packet_id_missing")
    return pair
