"""供桌面端和兼容界面共享的成就列表。"""

import os


def get_achievements(*, local_only=False):
    """按插件和内置成就合并本地进度。"""
    try:
        from functions.achievement.achievements import achievements
        from functions.base.common.path_utils import get_web_root
        from functions.base.player_core.user_system import (
            completed_achievements,
            completed_plugin_achievements,
        )

        art_dir = get_web_root("app", "assets", "achievement")
        if local_only:
            # load_user() normalizes skins and can start a remote catalog fetch.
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
            if not aid:
                continue
            if getattr(ach, "wip", False):
                continue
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
        n_done = sum(1 for it in items if it["completed"])
        return {"ok": True, "items": items, "completed": n_done, "total": len(items)}
    except Exception as exc:  # noqa: BLE001
        print(f"[AchPage] 读取失败: {type(exc).__name__}: {exc}")
        return {
            "ok": False,
            "items": [],
            "completed": 0,
            "total": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
