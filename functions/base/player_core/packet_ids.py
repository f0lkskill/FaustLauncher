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


WEEKLY_UPDATE_WEEKDAY = 3  # 0=周一，3=周四
WEEKLY_UPDATE_HOUR = 11


def _weekly_cycle_anchor(now):
    """当前所属更新周期的起点（最近一个周四 11:00 的本地时间戳）。

    官方服务器每周四更新游戏数据。周四 11:00 之后上一周期的缓存全部视为
    过期，必须重新向服务器确认；拿到的 packetId 若与旧缓存完全相同，则
    仍视为未更新，不写回确认标记，下次继续重试，避免白等一天。
    """
    days_since = (now.weekday() - WEEKLY_UPDATE_WEEKDAY) % 7
    candidate = datetime.combine(
        now.date() - timedelta(days=days_since),
        dt_time(WEEKLY_UPDATE_HOUR, 0))
    if candidate > now:
        candidate -= timedelta(days=7)
    return candidate.timestamp()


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
    """缓存是否不属于当前周四 11:00 之后的更新周期。"""
    if not isinstance(section, dict):
        return True
    try:
        anchor = float(section.get("weekly_anchor") or 0)
    except (TypeError, ValueError):
        return True
    if anchor <= 0:
        # 旧版缓存没有周期记录：当作过期处理，强制向服务器确认。
        return True
    current_now = now or _now()
    return _weekly_cycle_anchor(current_now) != anchor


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
        "weekly_anchor": _weekly_cycle_anchor(now),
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


def _packet_ids_signature(section):
    """只比较 packetId 映射本身，用于判断更新周期内是否拿到了新记录。"""
    if not isinstance(section, dict):
        return None
    packet_ids = section.get("packet_ids")
    if not isinstance(packet_ids, dict):
        return None
    try:
        return json.dumps(packet_ids, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def _validate_fetched(data, game_version=None, synchronous_data_version=None):
    """校验服务器返回的 packetId 是否匹配当前协议版本。"""
    if game_version is not None:
        got = str(data.get("game_version") or "").strip()
        if got != str(game_version).strip():
            raise PacketIdsError("packet_ids_version_mismatch")
    if synchronous_data_version is not None:
        got = data.get("synchronous_data_version")
        if type(got) is not int or got != int(synchronous_data_version):
            raise PacketIdsError("packet_ids_version_mismatch")


def ensure_packet_ids(force: bool = False, game_version=None,
                      synchronous_data_version=None) -> dict:
    """确保 ``user_status.json`` 里有可用的 packetId 记录。

    - 已有记录、未满一天、属于当前周四 11:00 更新周期且版本匹配：直接返回；
    - 没有记录、已过期、跨过周四 11:00、协议版本不匹配或服务器返回的
      packetId 仍与旧记录相同：从服务器重新拉取并写回；周四更新周期内若
      拉到的 packetId 与旧记录完全一样，则视为服务器尚未更新，不写回确认
      标记并抛 :class:`PacketIdsError`，下次调用继续重试；周四 11:00 后
      拉取失败也不再沿用上一周期的旧记录。
    """
    current = _cached_section()
    operation = _operation()
    now = _now()
    weekly_due = _weekly_due(current, now)
    if (not force and _fresh(current, now)
            and not weekly_due
            and _entry_pair(current, operation)
            and _version_matches(current, game_version,
                                 synchronous_data_version)):
        return current
    try:
        data = fetch_packet_ids()
    except PacketIdsError:
        pair = _entry_pair(current, operation)
        if pair is not None and not weekly_due:
            print("[Player] packetId 拉取失败，沿用上次记录")
            return current
        # 周四 11:00 后旧周期记录已过期，拉取失败也不能继续拿来用。
        raise
    _validate_fetched(data, game_version, synchronous_data_version)
    if weekly_due:
        old_signature = _packet_ids_signature(current)
        new_signature = _packet_ids_signature(data)
        if old_signature is not None and old_signature == new_signature:
            raise PacketIdsError("packet_ids_not_updated")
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
