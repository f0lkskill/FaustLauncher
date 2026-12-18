"""用户系统：本地用户记录、云端身份同步与登录态维护。

本地用户文件 ``<user>/settings.json`` 只保存需要跨次启动保留的原始值，
结构保持扁平，不再为每个字段附加 name / type / default / description
这类说明性包装。服务端返回的资料仅缓存在进程内存中，不写入本地文件。

旧版本文件会在首次加载时自动迁移到扁平结构，并清理已废弃的限制记录文件。
"""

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

from functions.base.common.json_io import read_json, write_json
from functions.base.player_core import user_api
from functions.base.player_core.user_api import user_data_dir

_USER_LOCK = threading.RLock()
_USER_FILE_NAME = "settings.json"
_LEGACY_RESTRICTIONS_FILE = "restrictions.json"
_legacy_cache_checked = False
_legacy_restrictions_checked = False

# 服务端资料只在当前进程内有效，不落盘；不同账号之间按 user_id 隔离。
_PROFILE_CACHE = {"uid": "", "profile": {}}


def user_dir() -> str:
    """返回启动器用户数据目录。"""
    return user_data_dir()


def user_file() -> str:
    """返回本地用户记录文件路径。"""
    return os.path.join(user_dir(), _USER_FILE_NAME)


def _project_root() -> str:
    """返回项目根目录（兼容源码运行与打包后的可执行文件）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))


def _cleanup_legacy_user_files() -> None:
    """一次性清理旧版本残留：旧版用户缓存文本和客户端冷却记录。"""
    global _legacy_cache_checked, _legacy_restrictions_checked

    if not _legacy_cache_checked:
        _legacy_cache_checked = True
        try:
            cache_dir = os.path.join(_project_root(), "cache", "webnote")
            for name in ("FaustLauncher.users.txt", "FaustLauncher_users.txt"):
                path = os.path.join(cache_dir, name)
                if os.path.isfile(path):
                    os.remove(path)
        except Exception:
            pass

    if not _legacy_restrictions_checked:
        _legacy_restrictions_checked = True
        try:
            os.remove(os.path.join(user_dir(), _LEGACY_RESTRICTIONS_FILE))
        except OSError:
            pass


def drop_legacy_user_cache() -> None:
    """清理旧版遗留文件（保留原函数名供外部调用）。"""
    _cleanup_legacy_user_files()


def _make_user_id() -> str:
    """生成一个新的启动器账号 ID。"""
    alphabet = string.ascii_uppercase + string.digits
    return "FL-" + "".join(secrets.choice(alphabet) for _ in range(16))


def _new_user(user_id: str | None = None) -> dict:
    """构造一份空白的本地用户记录（扁平结构，直接存值）。"""
    return {
        "user_id": user_id or _make_user_id(),
        "unlocked_skins": [],
        "completed_achievements": [],
        "game_launches": 0,
        "launch_log_mark": 0.0,
        "launch_upload_pending": False,
    }


def _value(data: dict, key: str, fallback):
    """读取用户字段，兼容新版扁平记录与旧版 ``{value: ...}`` 包装。"""
    if not isinstance(data, dict) or key not in data:
        return fallback
    raw = data.get(key)
    if isinstance(raw, dict) and "value" in raw:
        return raw.get("value", fallback)
    return raw


def _skin_root() -> str:
    from functions.base.common.path_utils import get_web_root
    return get_web_root("app_skins")


def skin_metadata() -> dict[str, dict]:
    """全部皮肤元数据：本地已安装皮肤 + 云端清单中的未下载皮肤。"""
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
            out[sid]["name"] = str(
                theme.get("name") or out[sid].get("name") or sid)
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
    """返回云端/本地元数据中标记为免费（free）的皮肤 ID。"""
    result = []
    for sid, meta in skin_metadata().items():
        unlock = meta.get("unlock")
        if (isinstance(unlock, dict)
                and str(unlock.get("type") or "").lower() == "free"):
            result.append(sid)
    return result


def _normalize(data: dict) -> dict:
    """把任意版本的本地记录规范化为扁平结构，并丢弃废弃字段。

    兼容旧版把每个字段包成 ``{name, type, default, value, description}``
    的 ``settings.json``。旧的 ``server_profile`` 不再写入本地文件。
    """
    if not isinstance(data, dict):
        data = {}

    uid = str(_value(data, "user_id", "") or "").strip() or _make_user_id()

    raw_skins = _value(data, "unlocked_skins", [])
    if not isinstance(raw_skins, list):
        raw_skins = []
    skins: list[str] = []
    for sid in raw_skins:
        sid = str(sid or "").strip()
        if sid and sid not in skins:
            skins.append(sid)
    for sid in _free_skin_ids():
        if sid not in skins:
            skins.append(sid)

    raw_done = _value(data, "completed_achievements", [])
    if not isinstance(raw_done, list):
        raw_done = []
    done: list[str] = []
    for aid in raw_done:
        aid = str(aid or "").strip()
        if aid and aid not in done:
            done.append(aid)

    try:
        launches = max(0, int(_value(data, "game_launches", 0) or 0)) # type: ignore
    except (TypeError, ValueError):
        launches = 0
    try:
        mark = max(0.0, float(_value(data, "launch_log_mark", 0.0) or 0.0)) # type: ignore
    except (TypeError, ValueError):
        mark = 0.0
    pending = bool(_value(data, "launch_upload_pending", False))

    return {
        "user_id": uid,
        "unlocked_skins": skins,
        "completed_achievements": done,
        "game_launches": launches,
        "launch_log_mark": mark,
        "launch_upload_pending": pending,
    }


def _remember_server_profile(uid: str, payload: dict) -> None:
    """把服务端响应缓存到内存（不写文件），供用户页与主页链接即时使用。"""
    uid = str(uid or "").strip()
    if not uid or not isinstance(payload, dict) or not payload:
        return
    snapshot = {key: value for key, value in payload.items() if key != "ok"}
    if not snapshot:
        return
    with _USER_LOCK:
        current = {}
        if _PROFILE_CACHE.get("uid") == uid:
            raw = _PROFILE_CACHE.get("profile")
            if isinstance(raw, dict):
                current = dict(raw)
        current.update(snapshot)
        _PROFILE_CACHE["uid"] = uid
        _PROFILE_CACHE["profile"] = current


def _cached_server_profile(uid: str) -> dict:
    """按账号读取进程内服务端资料缓存，不匹配时返回空字典。"""
    uid = str(uid or "").strip()
    with _USER_LOCK:
        if uid and _PROFILE_CACHE.get("uid") == uid:
            raw = _PROFILE_CACHE.get("profile")
            return dict(raw) if isinstance(raw, dict) else {}
    return {}


def server_profile() -> dict:
    """返回当前账号最近一次服务端响应的内存缓存；重启后为空。"""
    uid = str(_value(load_user(), "user_id", "") or "").strip()
    return _cached_server_profile(uid)


def _refresh_profile_from(payload: dict) -> None:
    """把皮肤/昵称等写接口返回的资料更新到内存缓存。"""
    uid = str(_value(load_user(), "user_id", "") or "").strip()
    _remember_server_profile(uid, payload)


def load_user() -> dict:
    """加载本地用户记录；旧格式文件会被迁移并以扁平结构写回。"""
    _cleanup_legacy_user_files()
    with _USER_LOCK:
        path = user_file()
        existed = os.path.isfile(path)
        try:
            data = read_json(path)
        except Exception:
            data = _new_user()
        normalized = _normalize(data)
        if not existed or data != normalized:
            save_user(normalized)
        return normalized


def save_user(data: dict) -> bool:
    """以扁平结构保存本地用户记录（不包含 server_profile）。"""
    normalized = _normalize(data)
    path = user_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, normalized, indent=4, fsync=True)
        return True
    except Exception as exc:
        print(f"[User] 保存本地用户信息失败: {exc}")
        return False


def _local_steam_id() -> str:
    """本机 Steam 账号的 SteamID64 文本；Steam 未登录或读取失败时返回空串。"""
    try:
        from functions.base.player_core.steam_profile import local_steam_id_text
        return local_steam_id_text()
    except Exception:
        return ""


def _local_identity_unused() -> bool:
    """本地账号是否还是一份没用过的空身份。

    判据：没有已完成成就、没有启动次数、本地玩家快照也没有有效等级。
    这种身份可以安全地被 Steam 身份找回的旧账号覆盖；已有真实进度的
    账号绝不参与找回，避免把数据换掉。
    """
    try:
        local = load_user()
    except Exception:
        return False
    if _value(local, "completed_achievements", []):
        return False
    try:
        if int(_value(local, "game_launches", 0) or 0) > 0: # type: ignore
            return False
    except (TypeError, ValueError):
        return False
    try:
        from functions.base.player_core.user_player import read_cached_snapshot
        snapshot = read_cached_snapshot()
    except Exception:
        snapshot = None
    if snapshot is not None and snapshot.profile.level is not None:
        return False
    return True


def ensure_local_identity() -> str:
    """本地没有登录态、或只有一份空身份时，先用 Steam 找回旧账号。

    在启动器创建/使用本地账号之前静默执行：向服务器查询该 Steam 账号
    是否已经绑定过启动器账号，查到就写回本地，避免把启动器复制到别的
    机器后反复注册新空号；查不到（或没登录 Steam）时什么都不做，后续
    仍走原来的注册流程。

    Returns:
        str: 找回的用户 ID；没有找回时返回空串。
    """
    try:
        if os.path.isfile(user_file()) and not _local_identity_unused():
            return ""
    except Exception:
        return ""
    steam_id = _local_steam_id()
    if not steam_id:
        print("[User] 未检测到本机 Steam 账号，跳过 Steam 身份找回")
        return ""
    try:
        result = user_api.login_steam(steam_id)
    except Exception as exc:  # noqa: BLE001 - 找回失败不影响正常启动
        print(f"[User] Steam 身份查询失败，按新账号处理: {exc}")
        return ""
    data = result.get("data") if result.get("ok") else None
    if not isinstance(data, dict) or not data.get("found"):
        print("[User] 未找到该 Steam 身份绑定的旧账号，准备注册新账号")
        return ""
    uid = str(data.get("id") or "").strip()
    if not uid:
        return ""
    with _USER_LOCK:
        if os.path.isfile(user_file()) and not _local_identity_unused():
            return ""      # 并发下别处已有真实登录态，绝不覆盖
        local = load_user()
        current = str(_value(local, "user_id", "") or "").strip()
        if current != uid:
            # 用云端账号覆盖这份空身份：成就、启动次数、皮肤一起恢复，
            # 否则找回来的账号会在本地显示成 0 成就。
            local = _new_user(uid)
            local["unlocked_skins"] = [
                str(s) for s in (data.get("skins") or []) if str(s).strip()]
            local["completed_achievements"] = [
                str(a) for a in (data.get("achievements") or [])
                if str(a).strip()]
            try:
                local["game_launches"] = max(0, int(data.get("game_launches") or 0))
            except (TypeError, ValueError):
                pass
            if not save_user(local):
                return ""
            _remember_server_profile(uid, data)
            print("[User] 已通过 Steam 身份找回账号。")
            return uid

        # 已经是这个账号（本地仍是空身份）：把云端成就 / 启动次数并回本地。
        merged = [
            str(a) for a in (_value(local, "completed_achievements", []) or [])
            if str(a).strip()]
        changed = False
        for item in (data.get("achievements") or []):
            text = str(item).strip()
            if text and text not in merged:
                merged.append(text)
                changed = True
        local["completed_achievements"] = merged
        try:
            launches = max(0, int(data.get("game_launches") or 0))
        except (TypeError, ValueError):
            launches = 0
        if launches > int(_value(local, "game_launches", 0) or 0):
            local["game_launches"] = launches
            changed = True
        if changed:
            save_user(local)
        _remember_server_profile(uid, data)
        return ""


def refresh_server_profile() -> dict:
    """补拉一次当前账号的云端资料（昵称/头像/角色），只写内存缓存。

    启动器重启后 ``server_profile`` 是空的；没有完整同步时用户页就拿不到
    头像地址，只能显示首字母占位。这里只做一次轻量 ``GET /api/me``。

    Returns:
        dict: 刷新到的资料；未登录或请求失败时返回空字典。
    """
    local = load_user()
    uid = str(_value(local, "user_id", "") or "").strip()
    if not uid:
        return {}
    result = user_api.me()
    if not result.get("ok"):
        return {}
    data = result.get("data")
    if not isinstance(data, dict) or not data:
        return {}
    remote_id = str(data.get("id") or "").strip()
    if remote_id and remote_id != uid:
        # 本地保存的会话属于另一个账号：不能把资料写进当前账号的缓存。
        return {}
    _remember_server_profile(uid, data)
    return data


def _apply_user_name(settings_manager, name: str) -> str:
    """把云端昵称写回设置项，供主页问候语和设置页共用。"""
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
    """按顺序合并多份皮肤列表并去重。"""
    out: list[str] = []
    for seq in lists:
        for sid in (seq or []):
            sid = str(sid or "").strip()
            if sid and sid not in out:
                out.append(sid)
    return out


def _server_identity(uid: str, defaults: dict | None = None):
    """确认云端当前身份与本地 uid 一致，返回 ``(data, error)``。

    顺序：``GET /api/me`` -> 用本地资料 ``register`` -> ``login``。
    """
    result = user_api.me()
    if result.get("ok"):
        remote_id = str((result.get("data") or {}).get("id") or "")
        if remote_id == uid:
            return result["data"], None

    payload = dict(defaults or {})
    steam_id = _local_steam_id()
    if steam_id:
        # 注册时把 Steam 身份一起登记，服务器据此建立「Steam → 账号」绑定。
        payload.setdefault("steam_id", steam_id)
    reg = user_api.register(uid, **payload)
    if reg.get("ok"):
        return reg["data"], None
    if reg.get("offline"):
        return None, reg

    login_result = user_api.login(uid)
    if login_result.get("ok"):
        return login_result["data"], None
    return None, (login_result if login_result.get("error") else reg)


def pull_achievements_from_cloud(mode: str = "union") -> dict:
    """从云端拉取成就并与本地合并（``overwrite`` 时直接采用云端列表）。"""
    result = user_api.me()
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "云端读取失败"}
    payload = result.get("data")
    if not isinstance(payload, dict) or not isinstance(
            payload.get("achievements"), list):
        return {"ok": False, "error": "云端响应缺少成就列表"}

    remote = [str(x).strip() for x in payload["achievements"] if str(x).strip()]
    with _USER_LOCK:
        local = load_user()
        current = _value(local, "completed_achievements", [])
        mine = ([str(x).strip() for x in current]
                if isinstance(current, list) else [])
        mine = [x for x in mine if x]
        if mode == "overwrite":
            merged = list(remote)
        else:
            merged = list(mine)
            for aid in remote:
                if aid not in merged:
                    merged.append(aid)
        local["completed_achievements"] = merged
        local = _normalize(local)
        save_user(local)

    return {
        "ok": True,
        "mode": mode,
        "count": len(remote),
        "achievements": merged,
        "local_before": len(mine),
        "local_after": len(merged),
        "added": len(merged) - len(mine),
    }


def push_achievement(achievement_id: str, uid: str = "") -> dict:
    """立即上报单条内置成就。"""
    aid = str(achievement_id or "").strip()
    if not aid:
        return {"ok": False, "error": "成就 ID 为空"}
    target = str(uid or "").strip()
    if not target:
        target = str(_value(load_user(), "user_id", "") or "").strip()
    if not target:
        print("[User] 未登录，跳过成就上报")
        return {"ok": False, "error": "未登录"}
    result = user_api.add_achievement(aid, target)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if result.get("ok"):
        assert data is not None
        return {
            "ok": True,
            "added": bool(data.get("added")),
            "known": data.get("known"),
            "count": int(data.get("count") or 0),
        }
    print(f"[User] 成就上报失败: {result.get('error') or '云端无响应'}")
    return {"ok": False, "error": str(result.get("error") or "")}


def push_achievements_to_cloud() -> dict:
    """把本地全部内置成就推送到云端；优先并集接口，失败后覆写。"""
    ids = completed_achievements()
    result = user_api.push_achievements(ids)
    if result.get("ok"):
        return {**result, "method": "me", "count": len(ids)}
    uid = str(_value(load_user(), "user_id", "") or "").strip()
    fallback = user_api.overwrite_achievements(ids, uid)
    return {
        **fallback,
        "method": "overwrite",
        "count": len(ids),
        "first_error": result.get("error"),
    }


def sync_achievements(pull: bool = True, mode: str = "union") -> dict:
    """双向同步内置成就：先拉云端并集，再推回全量列表。"""
    pulled: dict = {"ok": False, "skipped": True}
    if pull:
        pulled = pull_achievements_from_cloud(mode=mode)
        if not pulled.get("ok"):
            return {
                "ok": False,
                "pull": pulled,
                "push": {"ok": False, "skipped": True},
                "local_count": len(completed_achievements()),
            }
    pushed = push_achievements_to_cloud()
    return {
        "ok": bool(pushed.get("ok")),
        "pull": pulled,
        "push": pushed,
        "local_count": len(completed_achievements()),
    }


def sync_playtime(overwrite: bool = True) -> dict:
    """上报本机 Steam 游玩时长，并附带当前累计启动次数。

    启动次数只在游玩时长成功读取后随 ``/api/me/playtime`` 一起上报；
    只有云端返回成功才清除 ``launch_upload_pending``。
    """
    try:
        from functions.base.player_core import steam_playtime
        info = steam_playtime.read_playtime()
    except Exception as exc:
        print(f"[User] 读取游玩时长失败: {exc}")
        return {"ok": False, "error": str(exc)}

    if not info.get("ok"):
        print(f"[User] 游玩时长未上报: {info.get('error') or '读取失败'}")
        return {
            "ok": False,
            "skipped": True,
            "error": str(info.get("error") or ""),
        }

    launches = game_launches()
    result = user_api.report_playtime(
        int(info["seconds"]), overwrite=overwrite, game_launches=launches)
    ok = bool(result.get("ok"))
    if ok:
        mark_launches_uploaded(launches)
    print("[User] 游玩时长已同步" if ok else
          f"[User] 游玩时长同步失败: {result.get('error') or '云端无响应'}")
    return {
        "ok": ok,
        "seconds": int(info["seconds"]),
        "hours": info["hours"],
        "minutes": int(info["minutes"]),
        "game_launches": launches,
        "error": str(result.get("error") or ""),
    }


def _build_player_payload() -> dict | None:
    """整理当前内存玩家快照，只保留服务器公开展示所需字段。"""
    try:
        from functions.base.player_core import player_view
        overview = player_view.get_player_overview()
    except Exception as exc:
        print(f"[User] 读取玩家快照失败: {exc}")
        return None
    if not isinstance(overview, dict) or not overview.get("available"):
        return None

    profile_src = overview.get("profile")
    if not isinstance(profile_src, dict):
        profile_src = {}
    profile = {
        "level": profile_src.get("level"),
        "exp": profile_src.get("exp"),
        "friend_code": profile_src.get("friend_code"),
        "steam_seconds": profile_src.get("steam_seconds"),
        "achievements": profile_src.get("achievements"),
        "game_launches": profile_src.get("game_launches"),
    }

    items = []
    for row in overview.get("items") or []:
        if not isinstance(row, dict):
            continue
        items.append({
            "id": row.get("id"),
            "name": row.get("name") or "",
            "count": row.get("count"),
            "desc": row.get("desc") or "",
            "flavor": row.get("flavor") or "",
        })

    resources = overview.get("core_resources")
    return {
        "available": True,
        "enabled": True,
        "has_game_data": bool(overview.get("has_game_data")),
        "profile": profile,
        "identities": overview.get("identities"),
        "egos": overview.get("egos"),
        "core_resources": resources if isinstance(resources, list) else [],
        "items": items,
        "current_story_node": overview.get("current_story_node"),
        "story_progress": overview.get("story_progress"),
        "stamina_recover_at": overview.get("stamina_recover_at"),
        "stamina_as_of": overview.get("stamina_as_of"),
        "stamina_max": overview.get("stamina_max"),
        "mail_count": overview.get("mail_count"),
        "captured_at": overview.get("captured_at"),
        "game_updated_at": overview.get("game_updated_at"),
    }


def sync_player_snapshot() -> dict:
    """把本地官方玩家快照上传到服务器，供用户主页公开展示。"""
    payload = _build_player_payload()
    if payload is None:
        print("[User] 玩家快照未就绪，跳过上传")
        return {"ok": False, "skipped": True}
    result = user_api.push_player(payload)
    if result.get("ok"):
        print("[User] 玩家快照已同步")
    else:
        print(f"[User] 玩家快照同步失败: "
              f"{result.get('error') or '云端无响应'}")
    return result


def sync_user(settings_manager=None) -> dict:
    """执行完整的账号云同步：身份、皮肤、成就、游玩时长/启动次数、玩家快照、昵称。"""
    drop_legacy_user_cache()
    with _USER_LOCK:
        local = load_user()
        uid = str(_value(local, "user_id", "") or "").strip()
        if not uid:
            return {"ok": False, "user": local, "error": "本地没有用户 ID"}

        local_name = ""
        if settings_manager is not None:
            local_name = str(
                settings_manager.get_setting("user_name") or "").strip()
        local_skins = list(_value(local, "unlocked_skins", []))

        # 1. 确认云端身份（必要时注册或登录）。
        data, err = _server_identity(uid, {
            "user_name": local_name,
            "skins": local_skins,
        })
        if data is None:
            err = err or {}
            message = err.get("error") or "云端读取失败"
            print(f"[User] 账号同步失败: {message}")
            return {
                "ok": False,
                "offline": bool(err.get("offline")),
                "user": local,
                "error": message,
            }
        # 服务器可能按 Steam 身份找回了旧账号：本地身份跟随切换。
        remote_id = str(data.get("id") or "").strip()
        if remote_id and remote_id != uid:
            print(f"[User] 云端身份与本地不同，切换到: {remote_id}")
            uid = remote_id
            local["user_id"] = uid

        # 2. 合并皮肤；仅当合并结果与云端不同时写回。
        remote_skins = [str(s).strip() for s in (data.get("skins") or [])
                        if str(s).strip()]
        merged = _merge_skins(local_skins, remote_skins)
        _remember_server_profile(uid, data)

        # 2.5 上报 Steam 身份：服务器只在尚未绑定时写入，不覆盖已有绑定。
        try:
            steam_id = _local_steam_id()
            if steam_id:
                user_api.push_steam_id(steam_id)
        except Exception as exc:  # noqa: BLE001 - 失败不影响后续同步
            print(f"[User] Steam 身份上报失败，已跳过: {exc}")

        pushed, push_error = True, ""
        if sorted(merged) != sorted(remote_skins):
            push = user_api.push_skins(merged)
            pushed = bool(push.get("ok"))
            if not pushed:
                push_error = push.get("error") or "云端写入失败"
                print(f"[User] 皮肤同步失败: {push_error}")
            else:
                print("[User] 皮肤已同步")

        local["unlocked_skins"] = merged
        local = _normalize(local)
        save_user(local)

        # 3. 成就；失败只记录，不阻断后续步骤。
        try:
            ach = sync_achievements(pull=True)
            if ach.get("ok"):
                print("[User] 成就已同步")
            else:
                error = (ach.get("push") or {}).get("error") or "云端读取失败"
                print(f"[User] 成就同步失败: {error}")
        except Exception as exc:
            print(f"[User] 成就同步失败，已跳过: {exc}")

        # 4. 游玩时长与启动次数。
        try:
            sync_playtime(overwrite=True)
        except Exception as exc:
            print(f"[User] 游玩时长同步失败，已跳过: {exc}")

        # 5. 玩家官方快照（总览 / 背包 / 成就等），供官网用户主页展示。
        try:
            sync_player_snapshot()
        except Exception as exc:
            print(f"[User] 玩家快照同步失败，已跳过: {exc}")

        # 6. 以云端昵称回写本地设置（云端有值时）。
        remote_name = str(data.get("user_name") or "").strip()
        if remote_name:
            _apply_user_name(settings_manager, remote_name)

        print("[User] 账号同步完成")
        return {
            "ok": True,
            "user": local,
            "cloud": data,
            "pushed": pushed,
            "push_error": push_error,
        }


def push_skins(settings_manager=None) -> dict:
    """推送皮肤列表：先确认身份，合并云端后仅在发生变化时写回。"""
    with _USER_LOCK:
        local = load_user()
        uid = str(_value(local, "user_id", "") or "").strip()
        if not uid:
            return {"ok": False, "user": local, "error": "本地没有用户 ID"}

        local_skins = list(_value(local, "unlocked_skins", []))
        data, err = _server_identity(uid, {"skins": local_skins})
        if data is None:
            err = err or {}
            message = err.get("error") or "云端读取失败"
            print(f"[User] 皮肤同步失败: {message}")
            return {
                "ok": False,
                "offline": bool(err.get("offline")),
                "user": local,
                "error": message,
            }

        remote_id = str(data.get("id") or "").strip()
        if remote_id and remote_id != uid:
            # 服务器按 Steam 身份找回了旧账号：本地身份跟随切换。
            uid = remote_id
            local["user_id"] = uid

        remote = [str(s).strip() for s in (data.get("skins") or [])
                  if str(s).strip()]
        merged = _merge_skins(local_skins, remote)
        local["unlocked_skins"] = merged
        save_user(local)

        if sorted(merged) == sorted(remote):
            return {
                "ok": True,
                "user": load_user(),
                "cloud": data,
                "skipped": True,
            }

        result = user_api.push_skins(merged)
        if not result.get("ok"):
            print(f"[User] 皮肤同步失败: {result.get('error') or '云端无响应'}")
            return {
                "ok": False,
                "offline": bool(result.get("offline")),
                "user": load_user(),
                "error": result.get("error") or "云端写入失败",
            }
        print("[User] 皮肤已同步")
        _refresh_profile_from(result.get("data") or {})
        return {
            "ok": True,
            "user": load_user(),
            "cloud": result.get("data") or {},
        }


def push_name(name: str, settings_manager=None) -> dict:
    """推送修改后的昵称到云端。"""
    clean = str(name or "").strip()
    if not clean:
        return {"ok": False, "error": "昵称不能为空"}
    with _USER_LOCK:
        uid = str(_value(load_user(), "user_id", "") or "").strip()
        if not uid:
            return {"ok": False, "error": "本地没有用户 ID"}

        data, err = _server_identity(uid, {"user_name": clean})
        if data is None:
            err = err or {}
            message = err.get("error") or "云端读取失败"
            print(f"[User] 昵称同步失败: {message}")
            return {
                "ok": False,
                "offline": bool(err.get("offline")),
                "error": message,
            }

        result = user_api.push_name(clean)
        if not result.get("ok"):
            print(f"[User] 昵称同步失败: {result.get('error') or '云端无响应'}")
            return {
                "ok": False,
                "offline": bool(result.get("offline")),
                "error": result.get("error") or "云端写入失败",
            }
        print("[User] 昵称已同步")
        _refresh_profile_from(result.get("data") or {})
        return {"ok": True, "cloud": result.get("data") or {}}


def login_user(user_id: str, settings_manager=None) -> dict:
    """切换到另一个启动器用户 ID（不再限制客户端登录频率）。"""
    uid = str(user_id or "").strip()
    if not uid:
        return {"ok": False, "error": "用户 ID 不能为空"}
    with _USER_LOCK:
        old_id = str(_value(load_user(), "user_id", "") or "").strip()
        if old_id and old_id == uid:
            return {"ok": False, "error": "当前已经是该账号"}

        result = user_api.login(uid)
        if not result.get("ok"):
            message = result.get("error") or "登录失败"
            print(f"[User] 登录失败: {message}")
            return {
                "ok": False,
                "offline": bool(result.get("offline")),
                "error": message,
            }

        data = result.get("data") or {}
        local = _new_user(uid)
        _remember_server_profile(uid, data)
        local["unlocked_skins"] = [
            str(s) for s in (data.get("skins") or []) if str(s).strip()
        ]
        local = _normalize(local)
        if not save_user(local):
            return {"ok": False, "error": "本地用户信息保存失败"}

        remote_name = str(data.get("user_name") or "").strip()
        if remote_name:
            _apply_user_name(settings_manager, remote_name)

        print("[User] 登录成功" + ("（管理员）" if data.get("is_admin") else ""))
        get_player_manager().trigger("account")
        return {"ok": True, "user": local, "cloud": data}


def playtime_text(seconds: int) -> str:
    """把游玩秒数格式化为中文时长文本。"""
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
    """汇总用户页需要的本地资料、内存云端资料与游玩时长。"""
    data = load_user()
    uid = str(_value(data, "user_id", "") or "").strip()
    user_name = "Player"
    if settings_manager is not None:
        user_name = str(settings_manager.get_setting("user_name") or "Player")
    profile = _cached_server_profile(uid)

    base = ""
    try:
        base = str(user_api.api_base() or "").rstrip("/")
    except Exception:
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
    except Exception as exc:
        play = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    seconds = int(play.get("seconds") or 0)

    return {
        "user": data,
        "user_name": user_name,
        "user_path": user_file(),
        "logged_in": user_api.has_session(),
        "profile": profile,
        "avatar": avatar,
        "profile_url": f"{base}/user/{token}" if base and token else "",
        "leaderboard_url": f"{base}/leaderboard" if base else "",
        "playtime": {
            "ok": bool(play.get("ok")),
            "seconds": seconds,
            "hours": float(play.get("hours") or 0),
            "text": (f"{float(play.get('hours') or 0):.1f} 小时"
                     if play.get("ok") else ""),
            "detail": playtime_text(seconds) if play.get("ok") else "",
            "error": str(play.get("error") or ""),
        },
    }


def completed_achievements() -> list[str]:
    """读取本地已完成的内置成就 ID 列表。"""
    done = _value(load_user(), "completed_achievements", [])
    return [str(x) for x in done] if isinstance(done, list) else []


def _game_launches_in(data: dict) -> int:
    """从用户数据字典安全读取累计启动次数。"""
    try:
        return max(0, int(_value(data, "game_launches", 0) or 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def game_launches() -> int:
    """读取启动器按日志累计的游戏启动次数。"""
    return _game_launches_in(load_user())


def launches_upload_pending() -> bool:
    """是否存在尚未成功上传的启动次数记录。"""
    data = load_user()
    if not isinstance(data, dict):
        return False
    return bool(_value(data, "launch_upload_pending", False))


def _ensure_launch_fields(data: dict) -> dict:
    """补齐启动次数相关字段（兼容精简/旧版调用方传入的字典）。"""
    if not isinstance(data, dict):
        data = {}
    data.setdefault("game_launches", 0)
    data.setdefault("launch_log_mark", 0.0)
    data.setdefault("launch_upload_pending", False)
    return data


def record_game_launches_from_logs(game_dir: str | None = None) -> dict:
    """从本地游戏日志统计新增启动次数并写入扁平用户记录。

    首次没有任何日志标记时只建立基准，不把历史日志算作新启动；
    之后 ``Player.log`` / ``Player-prev.log`` 中活动时间晚于基准的会话计数。
    """
    from functions.base.game.game_log import launches_since_mark

    with _USER_LOCK:
        data = _ensure_launch_fields(load_user())
        mark = _value(data, "launch_log_mark", 0.0)
        added, latest = launches_since_mark(mark, game_dir)
        count = _game_launches_in(data)

        # 没有日志时也写入当前时间，作为后续启动的基准。
        target_mark = (latest if latest is not None
                       else max(time.time(), float(mark or 0)))
        changed = False
        if added > 0:
            count += int(added)
            data["game_launches"] = count
            data["launch_upload_pending"] = True
            changed = True
        if target_mark != mark:
            data["launch_log_mark"] = target_mark
            changed = True
        if changed:
            save_user(data)
        return {"added": int(added), "count": count, "mark": target_mark}


def mark_launches_uploaded(uploaded_count: int | None = None) -> None:
    """云端成功接收启动次数后清除待上传标记。

    如果上传期间本地又记录了新的启动（``uploaded_count < current``），
    不能用旧的上传结果清掉新的待上传状态。
    """
    with _USER_LOCK:
        data = _ensure_launch_fields(load_user())
        current = _game_launches_in(data)
        if uploaded_count is not None and int(uploaded_count) < current:
            return
        if bool(_value(data, "launch_upload_pending", False)):
            data["launch_upload_pending"] = False
            save_user(data)


_CLOUD_SYNC_MARKER = "cloud_sync.marker"


def cloud_sync_marker_file() -> str:
    """记录「当前账号已成功完整上传过」的标记文件。"""
    return os.path.join(user_dir(), _CLOUD_SYNC_MARKER)


def _local_has_upload_data() -> bool:
    """本地是否有值得上传的数据（成就 / 启动次数 / 官方玩家快照）。"""
    local = load_user()
    if _value(local, "completed_achievements", []):
        return True
    try:
        if int(_value(local, "game_launches", 0) or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    try:
        from functions.base.player_core.user_player import read_cached_snapshot
        snapshot = read_cached_snapshot()
    except Exception:
        snapshot = None
    return snapshot is not None and snapshot.profile.level is not None


def cloud_sync_pending() -> bool:
    """当前账号是否还没有成功完整上传过。

    旧版本升级上来时本地已有成就 / 时长 / 玩家快照，却没有任何「已上传」
    记录；返回 True 让启动流程补一次完整同步。只有本地确实有数据才触发，
    避免新装用户凭空注册空账号。
    """
    uid = str(_value(load_user(), "user_id", "") or "").strip()
    if not uid:
        return False
    try:
        with open(cloud_sync_marker_file(), encoding="utf-8") as fh:
            if fh.read().strip() == uid:
                return False
    except OSError:
        pass
    return _local_has_upload_data()


def mark_cloud_synced() -> None:
    """完整上传成功后写入标记（按账号 ID 区分，切换账号会重新触发）。"""
    uid = str(_value(load_user(), "user_id", "") or "").strip()
    if not uid:
        return
    try:
        os.makedirs(user_dir(), exist_ok=True)
        with open(cloud_sync_marker_file(), "w", encoding="utf-8") as fh:
            fh.write(uid)
    except OSError:
        pass


def get_player_manager():
    """返回本地玩家快照管理器（延迟导入避免循环依赖）。"""
    from functions.base.player_core.user_player import manager
    return manager


_PLUGIN_ACH_FILE_NAME = "plugin_achievements.json"


def plugin_achievements_file() -> str:
    return os.path.join(user_dir(), _PLUGIN_ACH_FILE_NAME)


def _load_plugin_achievements() -> dict:
    path = plugin_achievements_file()
    if not os.path.isfile(path):
        return {"version": 1, "completed": [], "by_addon": {}}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {"version": 1, "completed": [], "by_addon": {}}
    if not isinstance(data, dict):
        return {"version": 1, "completed": [], "by_addon": {}}
    data.setdefault("version", 1)
    data.setdefault("completed", [])
    data.setdefault("by_addon", {})
    return data


def completed_plugin_achievements() -> list[str]:
    """读取本地插件成就 ID 列表。"""
    done = _load_plugin_achievements().get("completed", [])
    if not isinstance(done, list):
        return []
    return [str(x).strip() for x in done if str(x).strip()]


def record_plugin_achievements(achievement_ids, addon: str = "") -> list[str]:
    """记录插件成就（仅本地保存，不上传云端）。"""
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
        merged = ([str(x).strip() for x in current if str(x).strip()]
                  if isinstance(current, list) else [])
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
        except Exception as exc:
            print(f"[User] 插件成就记录保存失败: {exc}")
            return merged
        return merged


def record_achievements(achievement_ids) -> list[str]:
    """记录内置成就解锁到本地列表。"""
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
        merged = ([str(x).strip() for x in current]
                  if isinstance(current, list) else [])
        merged = [x for x in merged if x]
        added = [aid for aid in wanted if aid not in merged]
        if not added:
            return merged
        merged.extend(added)
        data["completed_achievements"] = merged
        save_user(data)
        return merged


def unlock_skin(skin_id: str, settings_manager=None) -> dict:
    """本地解锁皮肤并尝试同步到云端；云端失败保留本地解锁结果。"""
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
        data["unlocked_skins"] = skins
        save_user(data)
        pushed = push_skins(settings_manager)
        if not pushed.get("ok"):
            print(f"[User] 皮肤上报未完成，本地已保留: "
                  f"{pushed.get('error') or '云端无响应'}")
    return {"ok": True, "user": load_user(), "sync": pushed}


def _edge_title_contains(keyword: str) -> tuple[bool, str]:
    """检查当前桌面是否存在标题匹配关键字的 Edge 窗口。"""
    keyword = str(keyword or "DeepSeek").lower()
    found = []
    if os.name != "nt":
        return False, ""
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return False, ""
    try:
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                            wintypes.LPARAM)

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if (keyword in title.lower()
                    and ("edge" in title.lower() or "deepseek" in title.lower())):
                found.append(title)
                return False
            return True

        user32.EnumWindows(callback_type(callback), 0)
    except Exception:
        return False, ""
    return bool(found), (found[0] if found else "")


def verify_skin(skin_id: str) -> dict:
    """校验皮肤解锁条件（仅本地检查，不联网）。"""
    sid = str(skin_id or "").strip()
    meta = skin_metadata().get(sid)
    if not meta:
        return {"ok": False, "unlocked": False, "error": "皮肤不存在"}
    unlock = (meta.get("unlock") if isinstance(meta.get("unlock"), dict)
              else {"type": "free"})
    assert unlock is not None
    kind = str(unlock.get("type") or "free").lower()
    if kind == "free":
        return {"ok": True, "unlocked": True, "condition": unlock}
    if kind == "edge_window_title":
        passed, title = _edge_title_contains(
            unlock.get("title_keyword") or "DeepSeek")
        return {
            "ok": True,
            "unlocked": passed,
            "title": title,
            "condition": unlock,
        }
    return {
        "ok": False,
        "unlocked": False,
        "condition": unlock,
        "error": "未知解锁条件",
    }
