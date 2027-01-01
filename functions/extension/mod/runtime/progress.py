"""loader 实时状态文件读写: 启动器的进度窗口通过该文件获取加载进度

统一状态文件 loader_state.json:
    {
      "progress": "3|准备资源" / "LAUNCH" / "RESTORE|..." / "ERROR|...",
      "threads": {thread_name: {...}},
      "updated": "2026-12-07T12:00:00"
    }
"""
import os
import json
import threading
from datetime import datetime
from collections import OrderedDict

if __package__:
    from .modfolder import get_mod_folder
else:
    from modfolder import get_mod_folder


STATE_NAME = "loader_state.json"


def state_file() -> str:
    """返回 loader 实时状态文件的完整路径。"""
    return os.path.join(get_mod_folder(), STATE_NAME)


# 线程安全的锁（进度与线程状态共用同一份 JSON，必须一起保护）
_state_lock = threading.RLock()
_active_threads = OrderedDict()  # {thread_name: {"status": str, "started": timestamp, "stage": str}}


def _read_state() -> dict:
    """读取状态文件；缺失或损坏时返回空字典。"""
    try:
        with open(state_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(data: dict) -> None:
    """原子写回状态文件。"""
    try:
        tmp = state_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, state_file())
    except OSError:
        pass


def _write(content: str) -> None:
    """写入阶段进度，保留已有的线程状态。"""
    with _state_lock:
        data = _read_state()
        data["progress"] = content + "\n"
        data["updated"] = datetime.now().isoformat(timespec="seconds")
        _write_state(data)


def _write_threads_json() -> None:
    """写入线程状态，保留已有的阶段进度。"""
    with _state_lock:
        data = _read_state()
        data["threads"] = _active_threads
        data["updated"] = datetime.now().isoformat(timespec="seconds")
        _write_state(data)


def stage(n: int, text: str) -> None:
    """阶段性进度提示 (n 从 1 开始)"""
    _write("%d|%s" % (n, text))


def reset() -> None:
    """清空上一次运行留下的进度状态。

    上一次加载结束时状态文件通常停在 ``LAUNCH``；新的进度窗口如果先读到
    这个旧值，会误以为游戏已经启动而立刻隐藏。loader 启动时先重置一次，
    确保新窗口拿到的是本次运行的空状态。
    """
    global _active_threads
    with _state_lock:
        _active_threads = OrderedDict()
        _write_state({
            "progress": "",
            "threads": {},
            "updated": datetime.now().isoformat(timespec="seconds"),
        })


def launch() -> None:
    """游戏启动标记: 提示窗口收到后自动关闭"""
    _write("LAUNCH")


def restore() -> None:
    """游戏退出、开始恢复原版文件标记: 提示窗口收到后弹出恢复提示"""
    _write("RESTORE|正在恢复原版文件…")


def error(text: str) -> None:
    """错误标记"""
    _write("ERROR|%s" % text)


def thread_start(thread_name: str, description: str = "") -> None:
    """标记线程开始"""
    with _state_lock:
        _active_threads[thread_name] = {
            "status": "running",
            "started": datetime.now().isoformat(),
            "description": description,
            "stage": "初始化"
        }
        _write_threads_json()


def thread_update(thread_name: str, stage: str, description: str = "") -> None:
    """更新线程状态"""
    with _state_lock:
        if thread_name in _active_threads:
            _active_threads[thread_name]["stage"] = stage
            if description:
                _active_threads[thread_name]["description"] = description
        else:
            # 如果线程不存在，创建它
            _active_threads[thread_name] = {
                "status": "running",
                "started": datetime.now().isoformat(),
                "description": description,
                "stage": stage
            }
        _write_threads_json()


def thread_complete(thread_name: str, description: str = "已完成") -> None:
    """标记线程完成 - 完成后自动从列表中移除"""
    with _state_lock:
        if thread_name in _active_threads:
            _active_threads[thread_name]["status"] = "completed"
            _active_threads[thread_name]["completed"] = datetime.now().isoformat()
            _active_threads[thread_name]["stage"] = "已完成"
            if description:
                _active_threads[thread_name]["description"] = description
            # 完成后自动移除
            del _active_threads[thread_name]
        _write_threads_json()


def thread_error(thread_name: str, error_msg: str) -> None:
    """标记线程错误 - 完成后自动从列表中移除"""
    with _state_lock:
        if thread_name in _active_threads:
            _active_threads[thread_name]["status"] = "error"
            _active_threads[thread_name]["error"] = error_msg
            _active_threads[thread_name]["stage"] = "错误"
            # 错误后也移除
            del _active_threads[thread_name]
        _write_threads_json()


def thread_remove(thread_name: str) -> None:
    """移除线程记录"""
    with _state_lock:
        if thread_name in _active_threads:
            del _active_threads[thread_name]
        _write_threads_json()


def get_active_threads() -> dict:
    """获取所有活跃线程"""
    with _state_lock:
        return dict(_active_threads)


def clear_all_threads() -> None:
    """清除所有线程记录"""
    with _state_lock:
        _active_threads.clear()
        _write_threads_json()
