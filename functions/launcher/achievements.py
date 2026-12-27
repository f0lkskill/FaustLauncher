"""供桌面端和兼容界面共享的成就列表。"""

from __future__ import annotations

import os


def _error_payload(exc):
    """把读取成就时的异常转换成页面可直接展示的失败结果。"""
    print(f"[AchPage] 读取失败: {type(exc).__name__}: {exc}")
    return {
        "ok": False,
        "items": [],
        "completed": 0,
        "total": 0,
        "error": f"{type(exc).__name__}: {exc}",
    }


def get_achievements(*, local_only=False):
    """按插件和内置成就合并本地进度，返回待展示的成就列表。"""
    try:
        from functions.achievement.achievements import achievements
        from functions.base.common.path_utils import get_web_root
        from functions.base.player_core.user_system import (
            completed_achievements,
            completed_plugin_achievements,
        )

        art_dir = get_web_root("app", "assets", "achievement")

        # 桌面端首次渲染时只读本地缓存，避免 load_user() 触发皮肤归一化
        # 或远端目录请求，拖慢启动首屏。
        if local_only:
            from functions.base.player_core import user_status

            data = user_status.get_section("user", {})
            ids = data.get("completed_achievements", []) if isinstance(data, dict) else []
            if isinstance(ids, dict):
                ids = ids.get("value", [])
            done = {str(item) for item in ids} if isinstance(ids, list) else set()
        else:
            done = set(completed_achievements())
        done.update(completed_plugin_achievements())

        items = []
        for ach in achievements:
            aid = str(getattr(ach, "id", "") or "").strip()
            if not aid or getattr(ach, "wip", False):
                continue

            # 依次寻找存在的成就图标，最终由调用方拼成完整资源路径。
            icon = ""
            for ext in (".png", ".webp", ".jpg", ".svg"):
                fname = aid + ext
                if art_dir and os.path.isfile(os.path.join(art_dir, fname)):
                    icon = "assets/achievement/" + fname
                    break

            items.append(
                {
                    "id": aid,
                    "name": str(getattr(ach, "name", "") or ""),
                    "description": str(getattr(ach, "description", "") or ""),
                    "rarity": str(getattr(ach, "rarity", "") or ""),
                    "hidden": bool(getattr(ach, "hidden", False)),
                    "completed": aid in done,
                    "icon": icon,
                    "plugin": bool(getattr(ach, "plugin", False)),
                    "addon": str(getattr(ach, "addon", "") or ""),
                    "cloud": not bool(getattr(ach, "plugin", False)),
                }
            )

        completed = sum(1 for item in items if item["completed"])
        return {
            "ok": True,
            "items": items,
            "completed": completed,
            "total": len(items),
        }
    except (
        ImportError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RuntimeError,
    ) as exc:
        return _error_payload(exc)
