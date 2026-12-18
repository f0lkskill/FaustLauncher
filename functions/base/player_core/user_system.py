"""用户系统：本地/云端用户状态、昵称、下载上报与登录态维护。"""


from __future__ import annotations

import ctypes
import json
import os
import secrets
import string
import sys
import threading
import time
from ctypes import wintypes

from functions.base.player_core import user_api
from functions.base.common.json_io import read_json, write_json
from functions.base.player_core.user_api import user_data_dir

_USER_LOCK = threading.RLock()
_USER_FILE_NAME = "settings.json"
_legacy_cache_checked = False

def user_dir() -> str:
    """用户目录相关处理。"""
    return user_data_dir()

def user_file() -> str:
    """用户文件相关处理。"""
    return os.path.join(user_dir(), _USER_FILE_NAME)

def _project_root() -> str:
    """内部project根相关处理。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

def drop_legacy_user_cache() -> None:
    """droplegacy用户（缓存）相关处理。"""
    global _legacy_cache_checked
    if _legacy_cache_checked:
        return
    _legacy_cache_checked = True
    try:
        cache_dir = os.path.join(_project_root(), "cache", "webnote")
        for name in ("FaustLauncher.users.txt", "FaustLauncher_users.txt"):
            path = os.path.join(cache_dir, name)
            if os.path.isfile(path):
                os.remove(path)
    except Exception:
        pass

RENAME_COOLDOWN_SEC = 3600
LOGIN_COOLDOWN_SEC = 12 * 3600
_RESTRICTIONS_FILE = "restrictions.json"

def restrictions_file() -> str:
    """restrictions文件相关处理。"""
    return os.path.join(user_dir(), _RESTRICTIONS_FILE)

def _load_restrictions() -> dict:
    """内部加载restrictions。"""
    try:
        data = read_json(restrictions_file())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}

def _save_restrictions(data: dict) -> None:
    """内部保存restrictions。"""
    path = restrictions_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, data if isinstance(data, dict) else {}, indent=4, fsync=True)
    except Exception as exc:
        print(f"[User] 保存用户限制失败: {exc}")

def _left_seconds(stamp, cooldown: int) -> int:
    """内部leftseconds相关处理。"""
    try:
        last = float(stamp or 0)
    except (TypeError, ValueError):
        last = 0.0
    if last <= 0:
        return 0
    left = cooldown - (time.time() - last)
    if left <= 0:
        return 0
    return int(left) + 1

def format_left(seconds) -> str:
    """格式化left。"""
    total = int(seconds or 0)
    if total <= 0:
        return ""
    if total >= 86400:
        days, rest = divmod(total, 86400)
        hours = rest // 3600
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if total >= 3600:
        hours, rest = divmod(total, 3600)
        minutes = rest // 60
        return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
    return f"{max(1, total // 60)} 分钟"

def get_restrictions() -> dict:
    """获取restrictions。"""
    data = _load_restrictions()
    return {
        "rename_left": _left_seconds(data.get("last_rename_at"), RENAME_COOLDOWN_SEC),
        "login_left": _left_seconds(data.get("last_login_at"), LOGIN_COOLDOWN_SEC),
        "rename_cooldown": RENAME_COOLDOWN_SEC,
        "login_cooldown": LOGIN_COOLDOWN_SEC,
    }

def check_rename_allowed() -> str:
    """检查renameallowed。"""
    left = _left_seconds(_load_restrictions().get("last_rename_at"), RENAME_COOLDOWN_SEC)
    if left <= 0:
        return ""
    return f"用户名 1 小时内只能修改一次，请 {format_left(left)}后再试"

def check_login_allowed() -> str:
    """检查loginallowed。"""
    left = _left_seconds(_load_restrictions().get("last_login_at"), LOGIN_COOLDOWN_SEC)
    if left <= 0:
        return ""
    return f"登录 12 小时内只能进行一次，请 {format_left(left)}后再试"

def _mark_time(kind: str) -> None:
    """内部mark时间相关处理。"""
    data = _load_restrictions()
    data[f"last_{kind}_at"] = time.time()
    _save_restrictions(data)

def mark_renamed() -> None:
    """markrenamed相关处理。"""
    _mark_time("rename")

def mark_logged_in() -> None:
    """markloggedin相关处理。"""
    _mark_time("login")

def _setting(name, type_name, value, default, description):
    """内部setting相关处理。"""
    return {
        "name": name,
        "type": type_name,
        "default": default,
        "value": value,
        "description": description,
    }

def _new_user(user_id: str | None = None) -> dict:
    """内部new用户相关处理。"""
    uid = user_id or _make_user_id()
    return {
        "user_id": _setting("用户ID", "string", uid, "", "用于跨设备同步用户解锁信息。"),
        "unlocked_skins": _setting("已解锁皮肤", "list", [], [], "已解锁的皮肤 ID 列表。"),
        "completed_achievements": _setting("已完成成就", "list", [], [],
                                           "已完成的成就 ID 列表 (成就页据此判定完成)。"),
        "game_launches": _setting("游戏启动次数", "int", 0, 0,
                                  "启动器记录的游戏启动次数。"),
        "launch_log_mark": _setting("游戏日志启动标记", "float", 0.0, 0.0,
                                    "上次分析游戏日志时记录的最新活动时间。"),
        "launch_upload_pending": _setting("启动次数待上传", "bool", False, False,
                                          "新的启动记录尚未上传到云端。"),
        "server_profile": _setting("服务端资料", "dict", {}, {},
                                   "服务端返回的完整用户资料快照 (原样镜像, 不挑选字段)。"),
    }

def _make_user_id() -> str:
    """内部生成用户id。"""
    alphabet = string.ascii_uppercase + string.digits
    return "FL-" + "".join(secrets.choice(alphabet) for _ in range(16))

def _value(data: dict, key: str, fallback):
    """内部值相关处理。"""
    item = data.get(key)
    if isinstance(item, dict):
        return item.get("value", item.get("default", fallback))
    return fallback

def _skin_root() -> str:
    """内部皮肤根相关处理。"""
    from functions.base.common.path_utils import get_web_root
    return get_web_root("app_skins")

def skin_metadata() -> dict[str, dict]:
    """全部皮肤的元数据: 本地已安装的 + 云端清单里的 (含未下载的皮肤)。

    未安装的云端皮肤也要能参与解锁校验 (``verify_skin`` / ``unlock_skin``),
    否则用户在"未下载"的卡片上点解锁会被判成"皮肤不存在"。
    名字与解锁条件以云端清单为准 (本地 config.json 只在云端没写时兜底)。
    """
    out: dict[str, dict] = {}
    try:
        from functions.base.ui.skin_store import cloud_theme_map, local_skins
        installed = local_skins()
        themes = cloud_theme_map()
    except Exception:
        installed = {}
        themes = {}

    for sid, item in installed.items():
        meta = dict(item.get("meta") or {})
        meta["id"] = sid
        out[sid] = meta

    for sid, theme in themes.items():
        unlock = theme.get("unlock")
        if not isinstance(unlock, dict):
            continue
        if sid in out:
            out[sid]["name"] = str(theme.get("name") or out[sid].get("name") or sid)
            out[sid]["unlock"] = dict(unlock)
            continue
        out[sid] = {
            "id": sid,
            "name": str(theme.get("name") or sid),
            "unlock": dict(unlock),
            "installed": False,
        }
    return out

def _free_skin_ids() -> list[str]:
    """内部free皮肤ids相关处理。"""
    result = []
    for sid, meta in skin_metadata().items():
        unlock = meta.get("unlock")
        if isinstance(unlock, dict) and str(unlock.get("type") or "").lower() == "free":
            result.append(sid)
    return result

def _normalize(data: dict) -> dict:
    """内部规范化相关操作。"""
    if not isinstance(data, dict):
        data = {}
    uid = str(_value(data, "user_id", "")).strip() or _make_user_id()
    raw_skins = _value(data, "unlocked_skins", [])
    if not isinstance(raw_skins, list):
        raw_skins = []
    skins = []
    for sid in raw_skins:
        sid = str(sid).strip()
        if sid and sid not in skins:
            skins.append(sid)
    for sid in _free_skin_ids():
        if sid not in skins:
            skins.append(sid)
    raw_done = _value(data, "completed_achievements", [])
    if not isinstance(raw_done, list):
        raw_done = []
    done = []
    for aid in raw_done:
        aid = str(aid).strip()
        if aid and aid not in done:
            done.append(aid)
    profile = _value(data, "server_profile", {})
    if not isinstance(profile, dict):
        profile = {}
    try:
        launches = max(0, int(_value(data, "game_launches", 0) or 0))
    except (TypeError, ValueError):
        launches = 0
    try:
        mark = max(0.0, float(_value(data, "launch_log_mark", 0.0) or 0.0))
    except (TypeError, ValueError):
        mark = 0.0
    pending = bool(_value(data, "launch_upload_pending", False))
    normalized = _new_user(uid)
    normalized["unlocked_skins"]["value"] = skins
    normalized["completed_achievements"]["value"] = done
    normalized["game_launches"]["value"] = launches
    normalized["launch_log_mark"]["value"] = mark
    normalized["launch_upload_pending"]["value"] = pending
    normalized["server_profile"]["value"] = profile
    return normalized

def _store_server_profile(data: dict, payload: dict) -> dict:
    """内部storeserverprofile相关处理。"""
    if isinstance(payload, dict) and payload:
        snapshot = {k: v for k, v in payload.items() if k != "ok"}
        data["server_profile"]["value"] = snapshot
    return data

def server_profile() -> dict:
    """serverprofile相关处理。"""
    profile = _value(load_user(), "server_profile", {})
    return profile if isinstance(profile, dict) else {}

def _refresh_profile_from(payload: dict) -> dict:
    """内部刷新profilefrom。"""
    if not isinstance(payload, dict) or not payload:
        return load_user()
    save_user(_store_server_profile(load_user(), payload))
    return load_user()

def load_user() -> dict:
    """加载用户。"""
    with _USER_LOCK:
        path = user_file()
        try:
            data = read_json(path)
        except Exception:
            data = _new_user()
        normalized = _normalize(data)
        if data != normalized:
            save_user(normalized)
        return normalized

def save_user(data: dict) -> bool:
    """保存用户。"""
    normalized = _normalize(data)
    path = user_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, normalized, indent=4, fsync=True)
        return True
    except Exception as exc:
        print(f"[User] 保存本地用户信息失败: {exc}")
        return False

def _apply_user_name(settings_manager, name: str) -> str:
    """内部应用用户名称。"""
    name = str(name or "").strip()
    if not name or settings_manager is None:
        return ""
    try:
        if "user_name" not in settings_manager.settings:
            settings_manager.settings["user_name"] = {
                "name": "用户名",
                "type": "string",
                "default": "Player",
                "value": "Player",
                "description": "你的用户名，将显示在边狱巴士的个人车票上。",
                "page": "美化",
            }
        if str(settings_manager.get_setting("user_name") or "") != name:
            settings_manager.set_setting("user_name", name)
            settings_manager.save_settings()
    except Exception as exc:
        print(f"[User] 同步昵称失败: {exc}")
    return name

def _merge_skins(*lists) -> list[str]:
    """内部mergeskins相关处理。"""
    out: list[str] = []
    for seq in lists:
        for sid in (seq or []):
            sid = str(sid or "").strip()
            if sid and sid not in out:
                out.append(sid)
    return out

def _server_identity(uid: str, defaults: dict | None = None) -> tuple[dict | None, dict | None]:
    """内部serveridentity相关处理。"""
    result = user_api.me()
    if result.get("ok"):
        remote_id = str((result.get("data") or {}).get("id") or "")
        if remote_id == uid:
            return result["data"], None

    reg = user_api.register(uid, **dict(defaults or {}))
    if reg.get("ok"):
        return reg["data"], None
    if reg.get("offline"):
        return None, reg

    login_result = user_api.login(uid)
    if login_result.get("ok"):
        return login_result["data"], None
    return None, (login_result if login_result.get("error") else reg)

def pull_achievements_from_cloud(mode: str = "union") -> dict:
    """拉取achievementsfromcloud。"""
    result = user_api.me()
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "云端读取失败"}
    payload = result.get("data")
    if not isinstance(payload, dict) or not isinstance(payload.get("achievements"), list):
        return {"ok": False, "error": "云端响应缺少成就列表"}
    remote = [str(x).strip() for x in payload["achievements"] if str(x).strip()]
    with _USER_LOCK:
        local = load_user()
        current = _value(local, "completed_achievements", [])
        mine = [str(x).strip() for x in current] if isinstance(current, list) else []
        mine = [x for x in mine if x]
        if mode == "overwrite":
            merged = list(remote)
        else:
            merged = list(mine)
            for aid in remote:
                if aid not in merged:
                    merged.append(aid)
        local["completed_achievements"]["value"] = merged
        local = _normalize(local)
        save_user(local)
    added = len(merged) - len(mine)
    return {"ok": True, "mode": mode, "count": len(remote), "achievements": merged,
            "local_before": len(mine), "local_after": len(merged), "added": added}

def push_achievement(achievement_id: str, uid: str = "") -> dict:
    """推送成就。"""
    aid = str(achievement_id or "").strip()
    if not aid:
        return {"ok": False, "error": "成就 ID 为空"}
    target = str(uid or "").strip() or str(_value(load_user(), "user_id", "") or "").strip()
    if not target:
        print("[User] 未登录，跳过成就上报")
        return {"ok": False, "error": "未登录"}
    result = user_api.add_achievement(aid, target)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if result.get("ok"):
        assert data is not None
        return {"ok": True, "added": bool(data.get("added")),
                "known": data.get("known"),
                "count": int(data.get("count") or 0)}
    print(f"[User] 成就上报失败: {result.get('error') or '云端无响应'}")
    return {"ok": False, "error": str(result.get("error") or "")}

def push_achievements_to_cloud() -> dict:
    """推送achievementstocloud。"""
    ids = completed_achievements()
    result = user_api.push_achievements(ids)
    if result.get("ok"):
        return {**result, "method": "me", "count": len(ids)}
    uid = str(_value(load_user(), "user_id", "")).strip()
    fallback = user_api.overwrite_achievements(ids, uid)
    return {**fallback, "method": "overwrite", "count": len(ids),
            "first_error": result.get("error")}

def sync_achievements(pull: bool = True, mode: str = "union") -> dict:
    """同步achievements。"""
    pulled: dict = {"ok": False, "skipped": True}
    if pull:
        pulled = pull_achievements_from_cloud(mode=mode)
        if not pulled.get("ok"):
            return {"ok": False, "pull": pulled, "push": {"ok": False, "skipped": True},
                    "local_count": len(completed_achievements())}
    pushed = push_achievements_to_cloud()
    return {"ok": bool(pushed.get("ok")), "pull": pulled, "push": pushed,
            "local_count": len(completed_achievements())}

def sync_playtime(overwrite: bool = True) -> dict:
    """同步playtime。"""
    try:
        from functions.base.player_core import steam_playtime
        info = steam_playtime.read_playtime()
    except Exception as exc:  # noqa: BLE001
        print(f"[User] 读取游玩时长失败: {exc}")
        return {"ok": False, "error": str(exc)}
    if not info.get("ok"):
        print(f"[User] 游玩时长未上报: {info.get('error') or '读取失败'}")
        return {"ok": False, "skipped": True, "error": str(info.get("error") or "")}
    launches = game_launches()
    result = user_api.report_playtime(int(info["seconds"]), overwrite=overwrite,
                                      game_launches=launches)
    ok = bool(result.get("ok"))
    if ok:
        mark_launches_uploaded(launches)
    print("[User] 游玩时长已同步" if ok else
          f"[User] 游玩时长同步失败: {result.get('error') or '云端无响应'}")
    return {"ok": ok, "seconds": int(info["seconds"]), "hours": info["hours"],
            "minutes": int(info["minutes"]), "game_launches": launches,
            "error": str(result.get("error") or "")}

def sync_user(settings_manager=None) -> dict:
    """同步用户。"""
    drop_legacy_user_cache()
    with _USER_LOCK:
        local = load_user()
        uid = str(_value(local, "user_id", "")).strip()
        if not uid:
            return {"ok": False, "user": local, "error": "本地没有用户 ID"}

        local_name = ""
        if settings_manager is not None:
            local_name = str(settings_manager.get_setting("user_name") or "").strip()
        local_skins = list(_value(local, "unlocked_skins", []))

        data, err = _server_identity(uid, {
            "user_name": local_name,
            "skins": local_skins,
        })
        if data is None:
            err = err or {}
            message = err.get("error") or "云端读取失败"
            print(f"[User] 账号同步失败: {message}")
            return {"ok": False, "offline": bool(err.get("offline")), "user": local,
                    "error": message}

        remote_skins = [str(s).strip() for s in (data.get("skins") or []) if str(s).strip()]
        merged = _merge_skins(local_skins, remote_skins)
        local = _store_server_profile(local, data)

        pushed, push_error = True, ""
        if sorted(merged) != sorted(remote_skins):
            push = user_api.push_skins(merged)
            pushed = bool(push.get("ok"))
            if not pushed:
                push_error = push.get("error") or "云端写入失败"
                print(f"[User] 皮肤同步失败: {push_error}")
            else:
                print("[User] 皮肤已同步")

        local["unlocked_skins"]["value"] = merged
        local = _normalize(local)
        save_user(local)

        try:
            ach = sync_achievements(pull=True)
            if ach.get("ok"):
                print("[User] 成就已同步")
            else:
                error = (ach.get("push") or {}).get("error") or "云端读取失败"
                print(f"[User] 成就同步失败: {error}")
        except Exception as exc:  # noqa: BLE001
            print(f"[User] 成就同步失败，已跳过: {exc}")

        try:
            sync_playtime(overwrite=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[User] 游玩时长同步失败，已跳过: {exc}")

        remote_name = str(data.get("user_name") or "").strip()
        if remote_name:
            _apply_user_name(settings_manager, remote_name)

        print("[User] 账号同步完成")
        return {"ok": True, "user": local, "cloud": data,
                "pushed": pushed, "push_error": push_error}

def push_skins(settings_manager=None) -> dict:
    """推送skins。"""
    with _USER_LOCK:
        local = load_user()
        uid = str(_value(local, "user_id", "")).strip()
        if not uid:
            return {"ok": False, "user": local, "error": "本地没有用户 ID"}

        local_skins = list(_value(local, "unlocked_skins", []))
        data, err = _server_identity(uid, {"skins": local_skins})
        if data is None:
            err = err or {}
            message = err.get("error") or "云端读取失败"
            print(f"[User] 皮肤同步失败: {message}")
            return {"ok": False, "offline": bool(err.get("offline")), "user": local,
                    "error": message}

        remote = [str(s).strip() for s in (data.get("skins") or []) if str(s).strip()]
        merged = _merge_skins(local_skins, remote)
        local["unlocked_skins"]["value"] = merged
        save_user(local)

        if sorted(merged) == sorted(remote):
            return {"ok": True, "user": load_user(), "cloud": data, "skipped": True}

        result = user_api.push_skins(merged)
        if not result.get("ok"):
            print(f"[User] 皮肤同步失败: {result.get('error') or '云端无响应'}")
            return {"ok": False, "offline": bool(result.get("offline")),
                    "user": load_user(), "error": result.get("error") or "云端写入失败"}
        print("[User] 皮肤已同步")
        _refresh_profile_from(result.get("data") or {})
        return {"ok": True, "user": load_user(), "cloud": result.get("data") or {}}

def push_name(name: str, settings_manager=None) -> dict:
    """推送名称。"""
    clean = str(name or "").strip()
    if not clean:
        return {"ok": False, "error": "昵称不能为空"}
    with _USER_LOCK:
        uid = str(_value(load_user(), "user_id", "")).strip()
        if not uid:
            return {"ok": False, "error": "本地没有用户 ID"}

        data, err = _server_identity(uid, {"user_name": clean})
        if data is None:
            err = err or {}
            message = err.get("error") or "云端读取失败"
            print(f"[User] 昵称同步失败: {message}")
            return {"ok": False, "offline": bool(err.get("offline")), "error": message}

        result = user_api.push_name(clean)
        if not result.get("ok"):
            print(f"[User] 昵称同步失败: {result.get('error') or '云端无响应'}")
            return {"ok": False, "offline": bool(result.get("offline")),
                    "error": result.get("error") or "云端写入失败"}
        print("[User] 昵称已同步")
        _refresh_profile_from(result.get("data") or {})
        return {"ok": True, "cloud": result.get("data") or {}}

def login_user(user_id: str, settings_manager=None) -> dict:
    """login用户相关处理。"""
    uid = str(user_id or "").strip()
    if not uid:
        return {"ok": False, "error": "用户 ID 不能为空"}
    blocked = check_login_allowed()
    if blocked:
        print(f"[User] 登录受限: {blocked}")
        return {"ok": False, "limited": True, "error": blocked}
    with _USER_LOCK:
        old_id = str(_value(load_user(), "user_id", "")).strip()
        if old_id and old_id == uid:
            return {"ok": False, "error": "当前已经是该账号"}

        result = user_api.login(uid)
        if not result.get("ok"):
            message = result.get("error") or "登录失败"
            print(f"[User] 登录失败: {message}")
            return {"ok": False, "offline": bool(result.get("offline")), "error": message}

        data = result.get("data") or {}
        local = _new_user(uid)
        _store_server_profile(local, data)
        local["unlocked_skins"]["value"] = [str(s) for s in (data.get("skins") or []) if str(s).strip()]
        local = _normalize(local)
        if not save_user(local):
            return {"ok": False, "error": "本地用户信息保存失败"}

        remote_name = str(data.get("user_name") or "").strip()
        if remote_name:
            _apply_user_name(settings_manager, remote_name)

        print("[User] 登录成功" + ("（管理员）" if data.get("is_admin") else ""))
        mark_logged_in()
        get_player_manager().trigger("account")
        return {"ok": True, "user": local, "cloud": data}

def playtime_text(seconds: int) -> str:
    """playtime文本相关处理。"""
    total = max(0, int(seconds or 0))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {rest % 60} 秒"
    return f"{total} 秒"

def get_user_info(settings_manager=None) -> dict:
    """获取用户信息。"""
    data = load_user()
    user_name = "Player"
    if settings_manager is not None:
        user_name = str(settings_manager.get_setting("user_name") or "Player")
    profile = _value(data, "server_profile", {})
    profile = profile if isinstance(profile, dict) else {}

    base = ""
    try:
        base = str(user_api.api_base() or "").rstrip("/")
    except Exception:  # noqa: BLE001
        base = ""
    token = str(profile.get("profile_token") or "").strip()
    avatar = str(profile.get("avatar") or "").strip()
    if avatar.startswith("//"):
        avatar = "https:" + avatar
    elif avatar.startswith("/"):
        avatar = base + avatar
    elif avatar and not avatar.startswith(("http://", "https://")):
        avatar = (base + "/" + avatar.lstrip("/")) if base else avatar

    play: dict = {}
    try:
        from functions.base.player_core import steam_playtime
        play = steam_playtime.read_playtime()
    except Exception as exc:  # noqa: BLE001
        play = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    seconds = int(play.get("seconds") or 0)

    return {"user": data, "user_name": user_name, "user_path": user_file(),
            "restrictions": get_restrictions(),
            "logged_in": user_api.has_session(),
            "profile": profile,
            "avatar": avatar,
            "profile_url": f"{base}/user/{token}" if base and token else "",
            "leaderboard_url": f"{base}/leaderboard" if base else "",
            "playtime": {"ok": bool(play.get("ok")), "seconds": seconds,
                         "hours": float(play.get("hours") or 0),
                         "text": f"{float(play.get('hours') or 0):.1f} 小时"
                                 if play.get("ok") else "",
                         "detail": playtime_text(seconds) if play.get("ok") else "",
                         "error": str(play.get("error") or "")}}

def completed_achievements() -> list[str]:
    """completedachievements相关处理。"""
    done = _value(load_user(), "completed_achievements", [])
    return [str(x) for x in done] if isinstance(done, list) else []


def _game_launches_in(data: dict) -> int:
    """从用户数据字典安全读取累计启动次数。"""
    try:
        return max(0, int(_value(data, "game_launches", 0) or 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def game_launches() -> int:
    """读取启动器记录的累计游戏启动次数。"""
    return _game_launches_in(load_user())


def launches_upload_pending() -> bool:
    """是否存在尚未上传到云端的启动记录。"""
    data = load_user()
    return bool(_value(data, "launch_upload_pending", False)) if isinstance(data, dict) else False


def _ensure_launch_fields(data: dict) -> dict:
    """确保用户数据字典带有启动次数相关字段（兼容旧数据/精简测试桩）。"""
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("game_launches"), dict):
        data["game_launches"] = _setting("游戏启动次数", "int", 0, 0,
                                         "启动器记录的游戏启动次数。")
    if not isinstance(data.get("launch_log_mark"), dict):
        data["launch_log_mark"] = _setting("游戏日志启动标记", "float", 0.0, 0.0,
                                           "上次分析游戏日志时记录的最新活动时间。")
    if not isinstance(data.get("launch_upload_pending"), dict):
        data["launch_upload_pending"] = _setting("启动次数待上传", "bool", False, False,
                                                 "新的启动记录尚未上传到云端。")
    return data


def record_game_launches_from_logs(game_dir: str | None = None) -> dict:
    """从本地游戏日志分析新增启动次数并写入统一玩家数据。

    首次没有任何日志标记时只建立基准，不把历史日志算作新启动；之后
    Player.log / Player-prev.log 中活动时间晚于基准的会话都会计数。
    """
    from functions.base.game.game_log import launches_since_mark
    with _USER_LOCK:
        data = _ensure_launch_fields(load_user())
        mark = _value(data, "launch_log_mark", 0.0)
        added, latest = launches_since_mark(mark, game_dir)
        count = _game_launches_in(data)
        # 没有日志时也写入当前时间作为后续启动的基准。
        target_mark = latest if latest is not None else max(time.time(), float(mark or 0))
        changed = False
        if added > 0:
            count += int(added)
            data["game_launches"]["value"] = count
            data["launch_upload_pending"]["value"] = True
            changed = True
        if target_mark != mark:
            data["launch_log_mark"]["value"] = target_mark
            changed = True
        if changed:
            save_user(data)
        return {"added": int(added), "count": count, "mark": target_mark}


def mark_launches_uploaded(uploaded_count: int | None = None) -> None:
    """云端成功接收启动次数后清除待上传标记。"""
    with _USER_LOCK:
        data = _ensure_launch_fields(load_user())
        current = _game_launches_in(data)
        if uploaded_count is not None and int(uploaded_count) < current:
            return
        if _value(data, "launch_upload_pending", False):
            data["launch_upload_pending"]["value"] = False
            save_user(data)


def get_player_manager():
    """本地玩家库，不进入用户资料的网络序列化流程。"""
    from functions.base.player_core.user_player import manager
    return manager

_PLUGIN_ACH_FILE_NAME = "plugin_achievements.json"

def plugin_achievements_file() -> str:
    """pluginachievements文件相关处理。"""
    return os.path.join(user_dir(), _PLUGIN_ACH_FILE_NAME)

def _load_plugin_achievements() -> dict:
    """内部加载pluginachievements。"""
    path = plugin_achievements_file()
    if not os.path.isfile(path):
        return {"version": 1, "completed": [], "by_addon": {}}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return {"version": 1, "completed": [], "by_addon": {}}
    if not isinstance(data, dict):
        return {"version": 1, "completed": [], "by_addon": {}}
    data.setdefault("version", 1)
    data.setdefault("completed", [])
    data.setdefault("by_addon", {})
    return data

def completed_plugin_achievements() -> list[str]:
    """completedpluginachievements相关处理。"""
    done = _load_plugin_achievements().get("completed", [])
    return [str(x).strip() for x in done if str(x).strip()] if isinstance(done, list) else []

def record_plugin_achievements(achievement_ids, addon: str = "") -> list[str]:
    """记录pluginachievements。"""
    wanted: list[str] = []
    for aid in achievement_ids or ():
        aid = str(aid or "").strip()
        if aid and aid not in wanted:
            wanted.append(aid)
    if not wanted:
        return []
    with _USER_LOCK:
        data = _load_plugin_achievements()
        current = data.get("completed", [])
        merged = [str(x).strip() for x in current if str(x).strip()] \
            if isinstance(current, list) else []
        added = [aid for aid in wanted if aid not in merged]
        if not added:
            return merged
        merged.extend(added)
        data["completed"] = merged
        by_addon = data.get("by_addon")
        if not isinstance(by_addon, dict):
            by_addon = {}
        if addon:
            bucket = by_addon.get(addon)
            bucket = [str(x) for x in bucket] if isinstance(bucket, list) else []
            for aid in added:
                if aid not in bucket:
                    bucket.append(aid)
            by_addon[addon] = bucket
        data["by_addon"] = by_addon
        try:
            os.makedirs(user_dir(), exist_ok=True)
            tmp = plugin_achievements_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, plugin_achievements_file())
        except Exception as exc:  # noqa: BLE001
            print(f"[User] 插件成就记录保存失败: {exc}")
            return merged
        return merged

def record_achievements(achievement_ids) -> list[str]:
    """记录achievements。"""
    wanted: list[str] = []
    for aid in achievement_ids or ():
        aid = str(aid or "").strip()
        if aid and aid not in wanted:
            wanted.append(aid)
    if not wanted:
        return []
    with _USER_LOCK:
        data = load_user()
        current = _value(data, "completed_achievements", [])
        merged = [str(x).strip() for x in current] if isinstance(current, list) else []
        merged = [x for x in merged if x]
        added = [aid for aid in wanted if aid not in merged]
        if not added:
            return merged
        merged.extend(added)
        data["completed_achievements"]["value"] = merged
        save_user(data)
        return merged

def unlock_skin(skin_id: str, settings_manager=None) -> dict:
    """unlock皮肤相关处理。"""
    sid = str(skin_id or "").strip()
    if not sid:
        return {"ok": False, "error": "默认皮肤无需解锁"}
    if not skin_metadata().get(sid):
        return {"ok": False, "error": "皮肤不存在"}
    with _USER_LOCK:
        data = load_user()
        skins = list(_value(data, "unlocked_skins", []))
        if sid not in skins:
            skins.append(sid)
        data["unlocked_skins"]["value"] = skins
        save_user(data)
        pushed = push_skins(settings_manager)
        if not pushed.get("ok"):
            print(f"[User] 皮肤上报未完成，本地已保留: {pushed.get('error') or '云端无响应'}")
    return {"ok": True, "user": load_user(), "sync": pushed}

def _edge_title_contains(keyword: str) -> tuple[bool, str]:
    """内部edgetitlecontains相关处理。"""
    keyword = str(keyword or "DeepSeek").lower()
    found = []
    if os.name != "nt":
        return False, ""
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return False, ""
    try:
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _lparam):
            """回调相关处理。"""
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if keyword in title.lower() and ("edge" in title.lower() or "deepseek" in title.lower()):
                found.append(title)
                return False
            return True
        user32.EnumWindows(callback_type(callback), 0)
    except Exception:
        return False, ""
    return bool(found), (found[0] if found else "")

def verify_skin(skin_id: str) -> dict:
    """verify皮肤相关处理。"""
    sid = str(skin_id or "").strip()
    meta = skin_metadata().get(sid)
    if not meta:
        return {"ok": False, "unlocked": False, "error": "皮肤不存在"}
    unlock = meta.get("unlock") if isinstance(meta.get("unlock"), dict) else {"type": "free"}
    assert unlock is not None
    kind = str(unlock.get("type") or "free").lower()
    if kind == "free":
        return {"ok": True, "unlocked": True, "condition": unlock}
    if kind == "edge_window_title":
        assert unlock is not None
        passed, title = _edge_title_contains(unlock.get("title_keyword") or "DeepSeek")
        return {"ok": True, "unlocked": passed, "title": title, "condition": unlock}
    return {"ok": False, "unlocked": False, "condition": unlock, "error": "未知解锁条件"}
