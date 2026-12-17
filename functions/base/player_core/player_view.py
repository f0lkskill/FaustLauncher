"""玩家只读视图：把内存快照整理成前端可直接展示的结构。"""
from __future__ import annotations

import json
import os
from functools import lru_cache

from functions.base.config.settings_manager import get_settings_manager


def _enabled():
    return get_settings_manager().get_setting("enable_local_player") is not False


@lru_cache(maxsize=8)
def _load_item_names(lang_dir):
    names = {}
    if not lang_dir or not os.path.isdir(lang_dir):
        return names
    try:
        filenames = sorted(name for name in os.listdir(lang_dir)
                           if name.endswith(".json") and name.startswith("Items"))
    except OSError:
        return names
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
            name = row.get("name")
            if item_id > 0 and name:
                names.setdefault(item_id, str(name))
    return names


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


def _core_resources(resources):
    return [
        {"key": "lunacy", "name": "狂气", "count": resources.get("lunacy")},
        {"key": "stamina", "name": "脑啡肽", "count": resources.get("stamina")},
        {"key": "modules", "name": "脑啡肽模块",
         "count": resources.get("modules")},
    ]


def _other_items(resources, item_names):
    items = []
    for key, count in resources.items():
        if not key.startswith("item:"):
            continue
        try:
            item_id = int(key.split(":", 1)[1])
        except (TypeError, ValueError):
            continue
        if item_id in (2, 11):
            continue
        items.append({
            "id": item_id,
            "name": item_names.get(item_id) or f"物品 #{item_id}",
            "count": count,
        })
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
                           chapter_names=None):
    """把快照格式化为前端数据；无快照时只返回可用性标记。"""
    if snapshot is None:
        return {"ok": True, "available": False, "enabled": bool(enabled)}
    profile = snapshot.profile
    resources = dict(snapshot.resources) if snapshot.resources is not None else None
    has_game_data = resources is not None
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
        "core_resources": (_core_resources(resources)
                           if resources is not None else []),
        "items": (_other_items(resources, item_names or {})
                  if resources is not None else []),
        "current_story_node": snapshot.current_story_node,
        "story_progress": _story_progress(snapshot, chapter_names),
        "stamina_recover_at": snapshot.stamina_recover_at,
        "mail_count": snapshot.mail_count,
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
        chapters = _stage_chapters()
    except Exception:  # noqa: BLE001
        chapters = {}
    return format_player_overview(snapshot, enabled=enabled,
                                  item_names=names, chapter_names=chapters)
