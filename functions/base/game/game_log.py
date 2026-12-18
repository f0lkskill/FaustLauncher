"""Limbus Company 游戏日志定位、尾部读取与本地启动痕迹。

成就观测、游戏启动器和玩家数据初始化都需要知道 ``Player.log`` 在哪里，
以及本机上一次运行游戏是什么时候。这里统一封装路径解析与日志读取，
避免各处再硬编码用户目录或重复实现 ``LogReader``。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone


GAME_USER_DIR_PARTS = ("AppData", "LocalLow", "ProjectMoon", "LimbusCompany")
LOG_FILE = "Player.log"
LOG_NAMES = (LOG_FILE, "Player-prev.log")


def game_user_dir() -> str:
    """返回游戏 ``LocalLow`` 用户数据目录；优先环境变量，便于诊断/测试。"""
    override = (os.environ.get("LIMBUS_LOG_DIR")
                or os.environ.get("LIMBUS_USER_DIR") or "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), *GAME_USER_DIR_PARTS)


def game_log_path(file_name: str = LOG_FILE, game_dir: str | None = None) -> str:
    """解析游戏日志完整路径；传入绝对路径时原样返回。"""
    name = str(file_name or LOG_FILE)
    if os.path.isabs(name):
        return name
    return os.path.join(game_dir or game_user_dir(), name)


def parse_timestamp(value) -> float | None:
    """把 ISO 字符串 / datetime / epoch 秒统一为 UTC 时间戳。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    return None


def log_file_info(path: str) -> dict | None:
    """读取单个日志文件的时间信息；不存在或不可访问时返回 None。

    Windows 上游戏覆盖写 ``Player.log`` 时可能保留旧的创建时间，所以
    这里同时给出创建时间和修改时间，并以较晚者作为本次日志活动时间。
    """
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    created = getattr(stat, "st_birthtime", None)
    if created is None:
        created = stat.st_ctime
    modified = stat.st_mtime
    return {
        "path": path,
        "created_at": float(created),
        "modified_at": float(modified),
        "activity_at": max(float(created), float(modified)),
        "size": int(stat.st_size),
    }


def latest_log_activity(game_dir: str | None = None) -> dict:
    """汇总 ``Player.log`` 与 ``Player-prev.log`` 的最新活动时间。"""
    root = game_dir or game_user_dir()
    files = []
    for name in LOG_NAMES:
        info = log_file_info(os.path.join(root, name))
        if info is not None:
            files.append(info)
    if not files:
        return {"exists": False, "path": "", "activity_at": None,
                "created_at": None, "modified_at": None, "files": []}
    latest = max(files, key=lambda item: item["activity_at"])
    return {
        "exists": True,
        "path": latest["path"],
        "activity_at": latest["activity_at"],
        "created_at": latest["created_at"],
        "modified_at": latest["modified_at"],
        "files": files,
    }


def game_launched_since(stamp, game_dir: str | None = None) -> bool:
    """判断游戏日志活动时间是否晚于给定快照时间。

    启动器关闭期间游戏自行启动时，既不一定会留下 dirty 标签，也不一定
    有退出事件；下一次初始化用日志时间晚于上次官方同步时间来判断是否
    需要补取一次官方资料。
    """
    reference = parse_timestamp(stamp)
    if reference is None:
        return False
    activity = latest_log_activity(game_dir)
    if not activity["exists"] or activity["activity_at"] is None:
        return False
    return activity["activity_at"] > reference


def log_sessions(game_dir: str | None = None) -> list[dict]:
    """列出当前留存的日志文件（Player.log / Player-prev.log）活动记录。"""
    root = game_dir or game_user_dir()
    sessions = []
    for name in LOG_NAMES:
        info = log_file_info(os.path.join(root, name))
        if info is not None and info.get("activity_at") is not None:
            info = dict(info)
            info["name"] = name
            sessions.append(info)
    return sessions


def launches_since_mark(mark, game_dir: str | None = None):
    """按日志文件活动时间估算晚于标记的游戏启动次数。

    Unity 每次启动会覆盖 Player.log，上一次运行留在 Player-prev.log，
    因此每个日志文件至多代表一次会话。返回 ``(新增次数, 最新活动时间)``；
    没有标记时只返回最新活动时间用于建立基准，不把历史日志算作新启动。
    """
    sessions = log_sessions(game_dir)
    if not sessions:
        return 0, None
    latest = max(float(item["activity_at"]) for item in sessions)
    reference = parse_timestamp(mark)
    if reference is None or reference <= 0:
        return 0, latest
    added = sum(1 for item in sessions if float(item["activity_at"]) > reference)
    return added, max(latest, reference)


class LogReader:
    """带重试的日志尾部读取器：只返回完整行，并保留未换行的尾部。"""

    def __init__(self, log_path: str, retries: int = 3):
        self.log_path = log_path
        self.retries = max(1, int(retries or 1))
        self.last_position = 0
        self.lock = threading.Lock()
        self.last_size = 0

    def _get_file_size(self) -> int:
        for _ in range(self.retries):
            try:
                return os.path.getsize(self.log_path)
            except (PermissionError, OSError):
                time.sleep(0.1)
        return self.last_size

    def read_new_lines(self) -> list[str]:
        with self.lock:
            current_size = self._get_file_size()
            if current_size == self.last_size:
                return []

            if current_size < self.last_position:
                self.last_position = 0

            try:
                with open(self.log_path, "rb") as fh:
                    fh.seek(self.last_position)
                    data = fh.read()
            except (PermissionError, OSError):
                return []

            if not data:
                self.last_size = current_size
                return []

            text = data.decode("utf-8", errors="replace")
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            lines = text.split("\n")
            last_size = current_size

            if text.endswith("\n"):
                self.last_position += len(data)
                self.last_size = last_size
                if lines and lines[-1] == "":
                    lines.pop()
                return lines

            if len(lines) > 1:
                complete = lines[:-1]
                partial_len = len(lines[-1].encode("utf-8"))
                self.last_position += len(data) - partial_len
                self.last_size = last_size
                return complete
            self.last_size = last_size
            return []

    def sync_to_end(self):
        size = self._get_file_size()
        self.last_position = size
        self.last_size = size
