"""玩家只读视图：把内存快照整理成前端可直接展示的结构。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from functions.base.config.settings_manager import get_settings_manager


def _enabled():
    return get_settings_manager().get_setting("enable_local_player") is not False


@lru_cache(maxsize=8)
def _load_item_details(lang_dir):
    """读取 Items*.json 合并后的物品名称、功能描述与背景文本。"""
    details = {}
    if not lang_dir or not os.path.isdir(lang_dir):
        return details
    try:
        filenames = sorted(name for name in os.listdir(lang_dir)
                           if name.endswith(".json") and name.startswith("Items"))
    except OSError:
        return details
    for filename in filenames:
        try:
            with open(os.path.join(lang_dir, filename), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        rows = data.get("dataList") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                item_id = int(row.get("id", -1))
            except (TypeError, ValueError):
                continue
            if item_id <= 0:
                continue
            entry = details.setdefault(item_id,
                                       {"name": "", "desc": "", "flavor": ""})
            name = row.get("name")
            if name and not entry["name"]:
                entry["name"] = str(name)
            for key in ("desc", "flavor"):
                value = row.get(key)
                if value and not entry[key]:
                    entry[key] = str(value)
    return details


@lru_cache(maxsize=8)
def _load_item_names(lang_dir):
    return {item_id: entry["name"]
            for item_id, entry in _load_item_details(lang_dir).items()
            if entry.get("name")}


def _lang_dir():
    """当前汉化包的真实本地目录。

    内置来源位于 ``lang/<目录名>``，插件注册的自定义来源（例如 LCTA）
    则可能位于 ``addons/...`` 下，必须优先按来源路径解析，而不是继续
    拼 ``lang/<目录名>``。来源目录不存在时再退回内置汉化包。
    """
    try:
        from functions.base.common.path_utils import get_app_root
        root = get_app_root()
    except Exception:  # noqa: BLE001
        root = os.path.abspath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
    candidates = []
    try:
        from functions.web_update.translation_source import (
            get_builtin_translation_dir, get_translation_dir,
            get_translation_dir_name)
        source_dir = get_translation_dir()
        if source_dir:
            candidates.append(
                source_dir if os.path.isabs(source_dir)
                else os.path.join(root, source_dir))
        lang_name = get_translation_dir_name()
        if lang_name:
            candidates.append(os.path.join(root, "lang", lang_name))
        builtin_dir = get_builtin_translation_dir()
        if builtin_dir:
            candidates.append(
                builtin_dir if os.path.isabs(builtin_dir)
                else os.path.join(root, builtin_dir))
    except Exception:  # noqa: BLE001
        pass
    candidates.append(os.path.join(root, "lang", "LLC_zh-CN"))
    for path in candidates:
        if os.path.isdir(path):
            return path
    return candidates[0] if candidates else ""


def _item_names():
    return _load_item_names(_lang_dir())


def _item_details():
    return _load_item_details(_lang_dir())


@lru_cache(maxsize=8)
def _load_stage_chapters(lang_dir):
    """读取 StageChapterText*.json，按子章节 id 映射章节标题。"""
    chapters = {}
    if not lang_dir or not os.path.isdir(lang_dir):
        return chapters
    try:
        filenames = sorted(name for name in os.listdir(lang_dir)
                           if name.endswith(".json")
                           and name.startswith("StageChapterText"))
    except OSError:
        return chapters
    for filename in filenames:
        try:
            with open(os.path.join(lang_dir, filename), "r",
                      encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        rows = data.get("dataList") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            identifier = str(row.get("id") or "")
            if not identifier.startswith("chapter_"):
                continue
            try:
                subchapter_id = int(identifier.rsplit("_", 1)[1])
            except (TypeError, ValueError):
                continue
            number = str(row.get("chapterNumber") or "").strip()
            label = str(row.get("chapter") or "").strip()
            title = str(row.get("chaptertitle") or "").strip()
            if not label and number:
                label = "章节 " + number
            names = chapters.setdefault(subchapter_id, {})
            if label:
                names.setdefault("chapter", label)
            if title:
                names.setdefault("title", title)
    return chapters


def _stage_chapters():
    return _load_stage_chapters(_lang_dir())


STAMINA_RECOVER_INTERVAL = timedelta(minutes=5)
STAMINA_CAP_TABLE = (
    (1, 60), (8, 80), (21, 105), (50, 130),
    (86, 145), (100, 150), (300, 216),
)


def stamina_cap(level):
    """按等级里程碑线性插值得到脑啡肽上限。"""
    try:
        lv = int(level)
    except (TypeError, ValueError):
        return STAMINA_CAP_TABLE[-1][1]
    if lv <= STAMINA_CAP_TABLE[0][0]:
        return STAMINA_CAP_TABLE[0][1]
    for (prev_lv, prev_cap), (cur_lv, cur_cap) in zip(
            STAMINA_CAP_TABLE, STAMINA_CAP_TABLE[1:]):
        if lv <= cur_lv:
            ratio = (lv - prev_lv) / (cur_lv - prev_lv)
            return round(prev_cap + (cur_cap - prev_cap) * ratio)
    return STAMINA_CAP_TABLE[-1][1]


def _parse_utc(stamp):
    if isinstance(stamp, datetime):
        moment = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        moment = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def effective_stamina(snapshot, now=None):
    """按云端最后恢复时间推算当前脑啡肽与上限。

    返回 ``(当前数量, 上限, 推算基准时间)``；基准时间对齐到最近一次
    5 分钟恢复点，前端从该时间继续每 5 分钟 +1，不会重复累加离线部分。
    """
    cap = stamina_cap(snapshot.profile.level)
    resources = dict(snapshot.resources or {})
    raw = resources.get("stamina")
    if type(raw) is not int or raw < 0:
        return None, cap, None
    current = now if isinstance(now, datetime) else _parse_utc(now)
    if current is None:
        current = datetime.now(timezone.utc)
    elif current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)
    if raw >= cap:
        return cap, cap, current.isoformat()
    stamp = (snapshot.stamina_recover_at or snapshot.game_updated_at
             or snapshot.captured_at)
    when = _parse_utc(stamp)
    if when is None or when > current:
        return raw, cap, current.isoformat()
    interval_seconds = int(STAMINA_RECOVER_INTERVAL.total_seconds())
    ticks = max(0, int((current - when).total_seconds() // interval_seconds))
    value = min(cap, raw + ticks)
    if value >= cap:
        return cap, cap, current.isoformat()
    return value, cap, (when + timedelta(seconds=ticks * interval_seconds)).isoformat()


def _core_resources(resources, stamina_value=None):
    return [
        {"key": "lunacy", "name": "狂气", "count": resources.get("lunacy")},
        {"key": "stamina", "name": "脑啡肽",
         "count": resources.get("stamina") if stamina_value is None
         else stamina_value},
        {"key": "modules", "name": "脑啡肽模块",
         "count": resources.get("modules")},
    ]


_ITEM_ICON_EXTS = (".png", ".webp", ".jpg", ".jpeg", ".svg")


def _item_id_pattern_match(pattern, ident):
    """文件名模式匹配物品 ID：数字位必须一致，x 可匹配任意单字符。"""
    if len(pattern) != len(ident):
        return False
    for p, c in zip(pattern, ident):
        if p in ("x", "X"):
            continue
        if p != c:
            return False
    return True


_ITEM_ICON_URL_PREFIX = "../../assets/images/items/"


def find_item_icon(art_dir, item_id, url_prefix=_ITEM_ICON_URL_PREFIX):
    """按物品 ID 查找图标：精确文件名优先，其次使用文件名中的 x 通配。"""
    if not art_dir or not os.path.isdir(art_dir):
        return ""
    try:
        ident = str(int(item_id))
    except (TypeError, ValueError):
        return ""
    try:
        names = sorted(os.listdir(art_dir))
    except OSError:
        return ""
    exact = {}
    wildcard = {}
    for name in names:
        stem, ext = os.path.splitext(name)
        ext_lower = ext.lower()
        if ext_lower not in _ITEM_ICON_EXTS:
            continue
        if not os.path.isfile(os.path.join(art_dir, name)):
            continue
        if stem == ident:
            exact.setdefault(ext_lower, name)
        elif any(ch in "xX" for ch in stem) and _item_id_pattern_match(stem, ident):
            wildcard.setdefault(ext_lower, name)
    if not url_prefix.endswith("/"):
        url_prefix += "/"
    for group in (exact, wildcard):
        for ext in _ITEM_ICON_EXTS:
            if ext in group:
                return url_prefix + group[ext]
    return ""


def attach_item_icons(data, art_dir, url_prefix=_ITEM_ICON_URL_PREFIX):
    """为仓库物品附加图片路径，并隐藏没有对应图片的物品。"""
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return data
    items = []
    for item in data["items"]:
        if not isinstance(item, dict):
            continue
        icon = find_item_icon(art_dir, item.get("id"), url_prefix)
        if not icon:
            continue
        row = dict(item)
        row["icon"] = icon
        items.append(row)
    result = dict(data)
    result["items"] = items
    return result


def _other_items(resources, item_names, item_details=None):
    items = []
    detail_map = item_details or {}
    seen = set()

    def append_item(item_id, count):
        detail = detail_map.get(item_id) or {}
        items.append({
            "id": item_id,
            "name": (detail.get("name") or (item_names or {}).get(item_id)
                     or f"物品 #{item_id}"),
            "count": count,
            "desc": detail.get("desc") or "",
            "flavor": detail.get("flavor") or "",
        })
        seen.add(item_id)

    for key, count in resources.items():
        if not key.startswith("item:"):
            continue
        try:
            item_id = int(key.split(":", 1)[1])
        except (TypeError, ValueError):
            continue
        # 付费/免费狂气走汇总后的「狂气」(id 3)，使用 3.png 图标。
        if item_id in (1, 2) or item_id in seen:
            continue
        append_item(item_id, count)
    lunacy = resources.get("lunacy")
    if 3 not in seen and type(lunacy) is int and lunacy > 0:
        append_item(3, lunacy)
    modules = resources.get("modules")
    if 11 not in seen and type(modules) is int and modules > 0:
        append_item(11, modules)
    items.sort(key=lambda row: row["id"])
    return items


def _story_progress(snapshot, chapter_names):
    subchapter_id = snapshot.story_subchapter_id
    if subchapter_id is None:
        return None
    meta = (chapter_names or {}).get(subchapter_id) or {}
    chapter = meta.get("chapter") or ""
    title = meta.get("title") or ""
    if chapter and title:
        label = chapter + " · " + title
    elif chapter:
        label = chapter
    elif title:
        label = title
    else:
        label = "章节 #" + str(subchapter_id)
    return {
        "subchapter_id": subchapter_id,
        "label": label,
        "cleared_nodes": snapshot.story_cleared_nodes,
        "total_nodes": snapshot.story_total_nodes,
    }


def format_player_overview(snapshot, *, enabled=True, item_names=None,
                           chapter_names=None, item_details=None, now=None):
    """把快照格式化为前端数据；无快照时只返回可用性标记。"""
    if snapshot is None:
        return {"ok": True, "available": False, "enabled": bool(enabled)}
    profile = snapshot.profile
    resources = dict(snapshot.resources) if snapshot.resources is not None else None
    has_game_data = resources is not None
    stamina_value = stamina_max = stamina_as_of = None
    if resources is not None:
        stamina_value, stamina_max, stamina_as_of = effective_stamina(snapshot, now)
    return {
        "ok": True,
        "available": True,
        "enabled": bool(enabled),
        "profile": {
            "name": profile.name,
            "level": profile.level,
            "exp": profile.exp,
            "game_uid": profile.game_uid,
            "friend_code": getattr(profile, "friend_code", None),
            "steam_seconds": profile.steam_seconds,
            "achievements": len(profile.achievements),
        },
        "identities": None if snapshot.identities is None else len(snapshot.identities),
        "egos": None if snapshot.egos is None else len(snapshot.egos),
        "has_game_data": has_game_data,
        "core_resources": (_core_resources(resources, stamina_value)
                           if resources is not None else []),
        "items": (_other_items(resources, item_names or {}, item_details)
                  if resources is not None else []),
        "current_story_node": snapshot.current_story_node,
        "story_progress": _story_progress(snapshot, chapter_names),
        "stamina_recover_at": snapshot.stamina_recover_at,
        "stamina_as_of": stamina_as_of,
        "stamina_max": stamina_max,
        "mail_count": snapshot.mail_count,
        "modules_crafted_at": snapshot.modules_crafted_at,
        "captured_at": snapshot.captured_at,
        "game_updated_at": snapshot.game_updated_at,
    }


def get_player_overview():
    """读取当前内存快照（只读，不触发任何网络请求）。"""
    from functions.base.player_core.user_system import get_player_manager
    enabled = _enabled()
    snapshot = get_player_manager().snapshot() if enabled else None
    try:
        names = _item_names()
    except Exception:  # noqa: BLE001
        names = {}
    try:
        details = _item_details()
    except Exception:  # noqa: BLE001
        details = {}
    try:
        chapters = _stage_chapters()
    except Exception:  # noqa: BLE001
        chapters = {}
    return format_player_overview(snapshot, enabled=enabled,
                                  item_names=names, chapter_names=chapters,
                                  item_details=details)
