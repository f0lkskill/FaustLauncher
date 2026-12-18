"""日志文件写入与轮转。"""

import os
import re
import datetime
import logging

LOG_DIR = "logs"
MAX_KEEP_DAYS = 3
MAX_KEEP_PER_DAY = 7

_logger = None

def _ensure_dir():
    """内部确保目录。"""
    os.makedirs(LOG_DIR, exist_ok=True)

def _cleanup_logs():
    """内部清理logs。"""
    try:
        today = datetime.date.today()
        cutoff = today - datetime.timedelta(days=MAX_KEEP_DAYS - 1)
        if os.path.isdir(LOG_DIR):
            _cleanup_folder(LOG_DIR, cutoff)
    except Exception:
        pass

def _cleanup_folder(folder: str, cutoff: datetime.date) -> None:
    """内部清理folder。"""
    by_day = {}
    for fname in os.listdir(folder):
        path = os.path.join(folder, fname)
        if not fname.endswith(".log") or not os.path.isfile(path):
            continue
        m = re.match(r"(\d{4}-\d{2}-\d{2})_", fname)
        if not m:
            continue
        try:
            day = datetime.datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < cutoff:
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        by_day.setdefault(day, []).append(fname)
    for day, files in by_day.items():
        if len(files) > MAX_KEEP_PER_DAY:
            files.sort()
            for fname in files[: len(files) - MAX_KEEP_PER_DAY]:
                try:
                    os.remove(os.path.join(folder, fname))
                except OSError:
                    pass

def init_logger():
    """初始化logger（同一进程内重复调用只初始化一次）。"""
    global _logger

    if _logger is not None:
        return _logger

    # 成就监测子进程不落主日志：它的输出由主进程泵进 achievement_hook.log，
    # 自己再建一份按时间戳命名的 logs/*.log 只会让人误以为开了两次程序。
    # 该开关同时拦住 get_logger() 的懒加载 —— 任何模块在子进程里第一次
    # 写主日志时不会再凭空冒出第三个文件。
    if os.environ.get("FAUST_NO_FILE_LOG") == "1":
        if _logger is None:
            _logger = logging.getLogger("FaustLauncher")
            _logger.setLevel(logging.INFO)
            _logger.addHandler(logging.NullHandler())
        return _logger

    _ensure_dir()
    fname = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".log"
    path = os.path.join(LOG_DIR, fname)

    _logger = logging.getLogger("FaustLauncher")
    _logger.setLevel(logging.INFO)
    for h in list(_logger.handlers):
        _logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(handler)

    _cleanup_logs()

    from functions.base.logging_tools.terminal_banner import get_banner, get_random_font, get_random_color
    font = get_random_font()
    color = get_random_color()
    print(get_banner("FaustLauncher", font=font, colors=color))

    _announce(f"Faust Launcher 开始运行... ({fname})")
    return _logger

def _announce(message: str) -> None:
    """内部announce相关处理。"""
    try:
        from functions.base.logging_tools import log_format
        write_line(log_format.build_line(message, site=("log_manager.py", 0, "logs")))
    except Exception:
        pass

def get_logger():
    """获取logger。"""
    global _logger
    if _logger is None:
        init_logger()
    return _logger

def write_line(line: str) -> None:
    """写入行。"""
    try:
        text = re.sub(r"\x1b\[[0-9;]*m", "", line).rstrip("\r\n")
        if not text:
            return
        get_logger().info("%s", text)  # type: ignore
    except Exception:
        pass

def flush() -> None:
    """flush相关处理。"""
    if _logger is None:
        return
    for handler in list(_logger.handlers):
        try:
            handler.flush()
        except Exception:
            pass

def log_message(message) -> None:
    """日志message相关处理。"""
    try:
        from functions.base.logging_tools import log_format
        write_line(log_format.format_message(str(message)))
    except Exception:
        pass
