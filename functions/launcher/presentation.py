"""Small display models, detached from WebView assets and the account's private fields."""

from __future__ import annotations

from pathlib import Path

from functions.base.common.json_io import try_read_json
from functions.base.common.path_utils import get_web_root
from functions.base.player_core import user_status


def value(data, key, default):
    raw = data.get(key, default) if isinstance(data, dict) else default
    return raw.get("value", default) if isinstance(raw, dict) else raw


def local_skins():
    from functions.base.ui import skin_store

    owned = value(user_status.get_section("user"), "unlocked_skins", [])
    result = [{"id": "", "name": "默认", "color": "#649ef8", "available": True, "image": ""}]
    for sid, item in skin_store.local_skins().items():
        meta = item["meta"]
        directory = Path(item["dir"]).resolve()
        unlocked = sid in (owned if isinstance(owned, list) else [])
        available = unlocked or (meta.get("unlock") or {}).get("type") == "free"
        art = ""
        if available:
            for prefix in ("assets/launcher/background", "assets/launcher/images/background"):
                for file in sorted((directory / prefix).glob("*")):
                    if (
                        file.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
                        and file.is_file()
                        and file.resolve().is_relative_to(directory)
                    ):
                        art = str(file)
                        break
                if art:
                    break
        result.append(
            {
                "id": sid,
                "name": str(meta.get("name") or sid),
                "color": str(meta.get("theme_color") or ""),
                "image": art,
                "available": available,
            }
        )
    return result


def select_skin(manager, sid):
    selected = next((s for s in local_skins() if s["id"] == sid), None)
    if not selected or not selected["available"]:
        raise ValueError("皮肤未安装或尚未解锁。")
    if not manager.commit_changes({"skin": sid}):
        raise OSError("未能保存皮肤。")
    return selected


def credits(root):
    info = try_read_json(root / "config" / "contributors.json", {})
    people = info.get("contributors", []) if isinstance(info, dict) else []
    result = []
    for person in people:
        if not isinstance(person, dict):
            continue
        name = str(person.get("icon") or "")
        image = ""
        if name and Path(name).name == name:
            for directory in (
                root / "assets/images/contributor",
                root / "previews/readme/contributors",
            ):
                if (directory / name).is_file():
                    image = str(directory / name)
                    break
        links = person.get("links") or {}
        result.append(
            {
                "name": str(person.get("name") or ""),
                "role": str(person.get("role") or ""),
                "image": image,
                "description": str(person.get("description") or ""),
                "links": {
                    key: url
                    for key, url in links.items()
                    if isinstance(url, str) and url.startswith("https://")
                }
                if isinstance(links, dict)
                else {},
            }
        )
    return result


def achievements():
    from .achievements import get_achievements

    result = get_achievements(local_only=True)
    if not result.get("ok"):
        raise ValueError("无法读取成就信息。")
    for row in result["items"]:
        if row.get("icon"):
            row["icon"] = get_web_root("app", row["icon"])
    return result["items"]


def local_version_notes(root):
    for name in ("CHANGELOG.md", "_internal/CHANGELOG.md"):
        file = root / name
        if file.is_file():
            return file.read_text(encoding="utf-8-sig", errors="replace")[:32000]
    return ""


def player_summary(manager, *, refresh=False):
    """Read the selected account only. Never substitute the launcher rank for the in-game level."""
    from functions.base.player_core import user_api, user_system

    user = user_status.get_section("user", {})
    uid = str(value(user, "user_id", "") or "").strip()
    result = {"level": None, "stamina": None, "maximum": None, "as_of": None, "avatar": ""}
    if not uid:
        return result
    if refresh and user_api.has_session():
        user_system.refresh_server_profile()
    profile = user_system._cached_server_profile(uid)
    raw = str(profile.get("avatar") or "")
    if raw:
        target = user_api._resolve_avatar_url(raw)
        if target:
            if refresh:
                user_api.check_avatar_update(target)
            if user_api.load_avatar_local(target):
                result["avatar"] = str(
                    Path(user_api.avatar_cache_dir()) / (user_api._avatar_cache_key(target) + ".bin")
                )
    if manager.get_setting("enable_local_player") is False:
        return result
    from functions.base.player_core import player_view, user_player

    cached = user_player.read_cached_snapshot(user=user)
    if cached is None:
        return result
    level = cached.profile.level
    if type(level) is int and level > 0:
        result["level"] = level
        if cached.resources is not None:
            try:
                amount, cap, as_of = player_view.effective_stamina(cached)
            except (ValueError, TypeError, OverflowError):
                pass
            else:
                result.update(stamina=amount, maximum=cap, as_of=as_of)
    return result


def characters(root, manager):
    """Match the legacy art pack by filename. GPUI decodes the selected image on demand."""
    if manager.get_setting("char_enabled") is False:
        return []
    greetings = {}
    for base in (root, root / "_internal"):
        table = try_read_json(base / "config/character_greetings.json", {})
        if isinstance(table, dict) and table:
            greetings = {
                name.casefold(): [
                    line.strip()[:140] for line in rows[:100] if isinstance(line, str) and line.strip()
                ]
                for name, rows in table.items()
                if isinstance(rows, list)
            }
            break
    sprites = []
    seen = set()
    for base in (root, root / "_internal"):
        folder = base / "assets/images/character"
        try:
            if not folder.is_dir() or folder.resolve() != folder:
                continue
            for file in sorted(folder.iterdir(), key=lambda p: p.name.casefold()):
                key = file.name.casefold()
                if key in seen or file.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                    continue
                if (
                    file.is_file()
                    and file.resolve() == file
                    and 0 < file.stat().st_size <= 16 * 1024**2
                ):
                    seen.add(key)
                    sprites.append({"image": str(file), "lines": greetings.get(key) or []})
        except OSError:
            continue
    return sprites
