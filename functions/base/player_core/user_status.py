"""本地用户状态的唯一文件：``user/user_status.json``。

一个安装只有这一份本地状态，按分区保存：

- ``user``：账号身份与本地进度（原 ``settings.json``）
- ``session``：登录签名（原 ``session.json``；用户 ID 只保存在 ``user`` 分区，不重复记录）
- ``device_token``：设备令牌（原 ``device_token.json``）
- ``cloud_sync``：完整上传标记（原 ``cloud_sync.marker``，全项目只有这一处含义）

旧版本分散的文件一律不再识别（内容视为全部丢失），启动时由
:func:`cleanup_legacy` 尝试删除。
"""


import json
import os
import threading

_LOCK = threading.RLock()
_FILE_NAME = "user_status.json"

#: 旧版本分散的状态文件：内容全部作废，只做残留清理。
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


def cleanup_legacy() -> list[str]:
    """删除旧版本分散的状态文件（内容不再识别，视为全部丢失）。

    Returns:
        list[str]: 实际删除的文件名。
    """
    removed = []
    directory = status_dir()
    for name in LEGACY_FILES:
        path = os.path.join(directory, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    return removed
