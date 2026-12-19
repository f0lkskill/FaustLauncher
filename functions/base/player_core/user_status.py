"""本地用户状态的唯一文件：``user/user_status.json``。

一个安装只有这一份本地状态，按分区保存：

- ``user``：账号身份与本地进度（原 ``settings.json``）
- ``session``：登录签名（原 ``session.json``；用户 ID 只保存在 ``user`` 分区，不重复记录）
- ``device_token``：设备令牌（原 ``device_token.json``）
- ``cloud_sync``：完整上传标记（原 ``cloud_sync.marker``，全项目只有这一处含义）

旧版本分散的 ``settings.json`` / ``session.json`` / ``device_token.json`` 会在
首次加载时由 :func:`migrate_legacy` 迁移进本文件，保留旧账号 ID、皮肤、成就、
启动次数等进度；迁移后记录待补登录标记 ``legacy_login_pending``，由用户系统
调用原账号 ID 向服务器重新请求登录态并继续完整同步（含 Steam 身份绑定）。
旧 ``cloud_sync.marker`` 不沿用为已同步：升级后主动补一次完整同步，
确保本地数据与云端身份重新对齐。
"""


import json
import os
import threading

_LOCK = threading.RLock()
_FILE_NAME = "user_status.json"
LEGACY_LOGIN_PENDING_KEY = "legacy_login_pending"

#: 旧版本分散的状态文件：迁移后删除，迁移失败时保留。
LEGACY_FILES = ("settings.json", "session.json", "device_token.json",
                "cloud_sync.marker")


def status_dir() -> str:
    """状态文件所在目录（与设置、头像缓存共用启动器用户目录）。"""
    from functions.base.common import get_launcher_user_dir
    return get_launcher_user_dir()


def status_file() -> str:
    """统一状态文件路径。"""
    return os.path.join(status_dir(), _FILE_NAME)


def load_status() -> dict:
    """读取整个状态文件；不存在或损坏时返回空字典。"""
    with _LOCK:
        try:
            with open(status_file(), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


def save_status(data: dict) -> bool:
    """原子写回整个状态文件。"""
    if not isinstance(data, dict):
        return False
    with _LOCK:
        try:
            from functions.base.common.json_io import write_json
            os.makedirs(status_dir(), exist_ok=True)
            write_json(status_file(), data, indent=4, fsync=True)
            return True
        except Exception:
            return False


def get_section(name: str, default=None):
    """读取一个分区；不存在时返回默认值。"""
    value = load_status().get(name)
    return default if value is None else value


def set_section(name: str, value) -> bool:
    """覆盖一个分区；``value`` 为 None 时删除该分区。

    先重新读一遍最新文件再只改这一个分区，避免把其它分区的并发写入覆盖掉。
    """
    with _LOCK:
        data = load_status()
        if value is None:
            if name not in data:
                return True
            data.pop(name, None)
        else:
            data[name] = value
        return save_status(data)


def _read_legacy_json(path: str):
    """读取旧版本 JSON 文件；不存在或损坏时返回 None。"""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _legacy_value(data, key: str, default=None):
    """读取旧记录字段，兼容早期 ``{value: ...}`` 包装结构。"""
    if not isinstance(data, dict) or key not in data:
        return default
    raw = data.get(key)
    if isinstance(raw, dict) and "value" in raw:
        return raw.get("value", default)
    return raw


def _user_has_progress(data) -> bool:
    """判断用户记录是否已有真实进度（成就或游戏启动次数）。"""
    if not isinstance(data, dict):
        return False
    done = _legacy_value(data, "completed_achievements", [])
    if isinstance(done, list) and any(str(item).strip() for item in done):
        return True
    try:
        return int(_legacy_value(data, "game_launches", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def migrate_legacy() -> dict:
    """把旧版本分散的用户状态迁移进统一文件，并删除迁移完成的旧文件。

    迁移保留旧账号 ``user_id``、皮肤、成就、启动次数、登录签名与设备令牌；
    旧 ``cloud_sync.marker`` 不视为已完整同步，升级后补一次完整同步。
    若统一文件里已有真实进度，则保留现有账号，不用旧文件覆盖。

    Returns:
        dict: ``migrated``（是否写入新状态）、``removed``（已删除旧文件名）、
        ``user_id``（需要补登录的旧账号 ID）、``had_legacy_user``。
    """
    result = {"migrated": False, "removed": [], "user_id": "",
              "had_legacy_user": False}
    directory = status_dir()
    readable: list[str] = []
    legacy: dict = {}
    for name in LEGACY_FILES:
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        if name == "cloud_sync.marker":
            readable.append(name)
            continue
        doc = _read_legacy_json(path)
        if doc is None:
            continue
        readable.append(name)
        legacy[name] = doc
    if not readable:
        return result

    settings_doc = legacy.get("settings.json")
    session_doc = legacy.get("session.json")
    device_doc = legacy.get("device_token.json")

    login_user = ""
    login_sig = ""
    if isinstance(session_doc, dict):
        cookies = session_doc.get("cookies")
        if not isinstance(cookies, dict):
            cookies = session_doc
        login_user = str(cookies.get("login_user") or "").strip()
        login_sig = str(cookies.get("login_sig") or "").strip()

    device_token = ""
    if isinstance(device_doc, dict):
        device_token = str(
            device_doc.get("token") or device_doc.get("value") or "").strip()

    with _LOCK:
        status = load_status()
        changed = False
        existing_user = status.get("user")
        legacy_user = dict(settings_doc) if isinstance(settings_doc, dict) else {}
        if legacy_user:
            legacy_user.pop("server_profile", None)
            if not str(_legacy_value(legacy_user, "user_id", "") or "").strip() \
                    and login_user:
                legacy_user["user_id"] = login_user
        if legacy_user:
            if not isinstance(existing_user, dict) or not _user_has_progress(existing_user):
                status["user"] = legacy_user
                changed = True
                result["had_legacy_user"] = True
        elif login_user and not isinstance(existing_user, dict):
            # 极端情况下旧 settings.json 缺失/损坏，至少用旧登录态里的用户 ID 保底
            status["user"] = {"user_id": login_user}
            changed = True
            result["had_legacy_user"] = True

        chosen_uid = ""
        if isinstance(status.get("user"), dict):
            chosen_uid = str(
                _legacy_value(status.get("user"), "user_id", "") or "").strip()

        if login_sig and not isinstance(status.get("session"), dict):
            if not login_user or not chosen_uid or login_user == chosen_uid:
                status["session"] = {"login_sig": login_sig}
                changed = True

        if len(device_token) >= 16:
            existing_token = str(status.get("device_token") or "").strip()
            if len(existing_token) < 16:
                status["device_token"] = device_token
                changed = True

        if result["had_legacy_user"] and chosen_uid:
            status[LEGACY_LOGIN_PENDING_KEY] = chosen_uid
            result["user_id"] = chosen_uid
            changed = True

        if changed and not save_status(status):
            return result
        if changed:
            result["migrated"] = True

        for name in readable:
            try:
                os.remove(os.path.join(directory, name))
                result["removed"].append(name)
            except OSError:
                pass
    return result


def cleanup_legacy() -> list[str]:
    """兼容旧调用：等价于迁移旧状态并返回已清理的旧文件名。"""
    return list(migrate_legacy().get("removed") or [])
