"""Mod 加载器的 Web 界面辅助。"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime

from functions.base.common.path_utils import get_mod_root_dir, get_web_root
from functions.base.skin_theme import window_background
from functions.base.window_chrome import (
    WindowChromeBridge,
    apply_window_chrome,
    child_window_size,
    fade_in_window,
    fade_out_window,
    titlebar_icon_path,
    window_icon_path,
)

STATE_FILE = os.path.join(get_mod_root_dir(create=False), "loader_state.json")
LOG_FILE = os.path.join(get_mod_root_dir(create=False), "log.txt")

ICON_FILE = titlebar_icon_path("yisang")

TOTAL_STAGES = 6
STAGE_TITLES = {
    1: "恢复原版音效",
    2: "检测模组",
    3: "准备资源",
    4: "备份并修补游戏资源",
    5: "处理音效差分",
    6: "启动游戏",
}

LOG_MAX_LINES = 200
NO_PID_IDLE_TIMEOUT = 90.0

def _pid_alive(pid):
    """内部pidalive相关处理。"""
    if not pid:
        return True
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259:
                return True
            return False
        finally:
            k32.CloseHandle(h)
    except Exception:
        return True

def _read_state():
    """内部读取 loader 实时状态。"""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _read_progress_raw():
    """内部读取进度raw。"""
    return str(_read_state().get("progress") or "").strip()

def _parse_progress(raw: str):
    """内部解析进度。"""
    if not raw:
        return "", 0, ""
    if raw == "LAUNCH":
        return "launch", TOTAL_STAGES, "游戏已启动"
    if raw.startswith("RESTORE"):
        return "restore", TOTAL_STAGES, (raw.split("|", 1)[1].strip() if "|" in raw else "正在恢复原版文件…")
    if raw.startswith("ERROR"):
        return "error", 0, (raw.split("|", 1)[1].strip() if "|" in raw else "加载失败")
    if "|" in raw:
        head, _sep, tail = raw.partition("|")
        if head.strip().isdigit():
            return "stage", int(head.strip()), tail.strip()
    return "unknown", 0, raw

def _threads_from_state(data):
    """从已读取的 loader_state.json 数据里构建线程列表。"""
    threads = data.get("threads") if isinstance(data, dict) else None
    if not isinstance(threads, dict):
        return []
    out = []
    for name, info in threads.items():
        info = info if isinstance(info, dict) else {}
        out.append({
            "name": str(name),
            "status": str(info.get("status") or "running"),
            "stage": str(info.get("stage") or ""),
            "description": str(info.get("description") or ""),
        })
    return out


def _state_is_stale(state, started_at):
    """判断状态文件是否是上一次加载留下的旧内容。

    ``loader_state.json`` 在上一次加载完成后可能停在 ``LAUNCH``。新进度窗口
    打开时 loader 往往还没写入第一帧，如果直接读旧状态，会把窗口当成
    “游戏已启动”立刻隐藏，表现就是进度窗口完全不出现。
    """
    updated = str(state.get("updated") or "").strip()
    if not updated:
        return False
    try:
        stamp = datetime.fromisoformat(updated).timestamp()
    except (TypeError, ValueError):
        return False
    return stamp < float(started_at) - 2.0


def _read_threads():
    """内部读取threads。"""
    return _threads_from_state(_read_state())

def _log_level(line: str) -> str:
    """内部日志level相关处理。"""
    low = line.lower()
    if "错误" in line or "失败" in line or "error" in low or "traceback" in low:
        return "error"
    if "警告" in line or "warn" in low:
        return "warning"
    for kw in ("* 修补完成", "* 完成", "* 备份", "已恢复", "已完成", "已应用", "已生成", "已删除", "已清理", "成功"):
        if kw in line:
            return "success"
    return "info"

def _read_log_tail(max_lines=LOG_MAX_LINES, max_bytes=200000):
    """内部读取日志tail。"""
    try:
        size = os.path.getsize(LOG_FILE)
        with open(LOG_FILE, "rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("gbk", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return lines[-max_lines:]
    except OSError:
        return []

def _icon_data_uri():
    """内部图标数据uri相关处理。"""
    try:
        import base64
        if os.path.isfile(ICON_FILE):
            with open(ICON_FILE, "rb") as f:
                return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
    except Exception:
        pass
    return ""

class ModLoaderApi(WindowChromeBridge):

    """ModLoaderApi类。"""
    def __init__(self, loader_pid=0):
        """初始化对象状态。"""
        self._pid = int(loader_pid or 0)
        self._window = None
        self._t0 = time.time()
        self._last_change = time.time()
        self._last_raw = None
        self._hidden = False
        self._finished = False
        self._icon = ""
        self._eval_ok = True
        # 状态/日志文件轮询缓存：loader 日志由多个线程高频写入，
        # 前端每 200ms 拉一次时不能每次都整段读取、重新解析。
        self._state_key = None
        self._state_data = {}
        self._log_key = None
        self._log_items = []
        self._log_read_at = 0.0

    def attach(self, window):
        """attach相关处理。"""
        self._window = window
        try:
            self._icon = _icon_data_uri()
        except Exception:
            self._icon = ""

    def _call_window(self, fn, *args):
        """内部call窗口相关处理。"""
        if not self._window or not self._eval_ok:
            return False
        try:
            getattr(self._window, fn)(*args)
            return True
        except Exception as e:
            self._eval_ok = False
            print(f"[Mod加载器] 窗口操作 {fn} 失败: {e}")
            return False

    def _finish(self):
        """内部finish相关处理。"""
        if self._finished:
            return
        self._finished = True
        if not self._hidden:
            self._call_window("show")
        if self._window is not None:
            fade_out_window(self._window, then_close=True)
        else:
            self._call_window("destroy")

    def _state_cached(self):
        """按文件大小/修改时间缓存 loader_state.json，避免每次轮询重复解析。"""
        try:
            stat = os.stat(STATE_FILE)
            key = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._state_key = None
            self._state_data = {}
            return {}

        if key != self._state_key:
            self._state_key = key
            self._state_data = _read_state()
        return self._state_data

    def _log_cached(self):
        """按文件变化缓存日志尾部的解析结果。

        loader 的日志由多个线程高频写入，但前端只需要最近 200 行。这里用
        mtime/size 判断是否真的变化；未变化时直接复用上一帧结果，避免
        200ms 一次重复读取并重新切分整段日志。
        """
        now = time.time()
        try:
            stat = os.stat(LOG_FILE)
            key = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._log_key = None
            self._log_items = []
            return []

        if key == self._log_key or now - self._log_read_at < 0.35:
            return self._log_items

        self._log_key = key
        self._log_read_at = now
        self._log_items = [
            {"text": line, "level": _log_level(line)}
            for line in _read_log_tail()
        ]
        return self._log_items

    def get_state(self):
        """获取状态。"""
        state = self._state_cached()
        stale = _state_is_stale(state, self._t0)
        raw = "" if stale else str(state.get("progress") or "").strip()
        threads = [] if stale else _threads_from_state(state)
        if raw != self._last_raw:
            self._last_raw = raw
            self._last_change = time.time()
        kind, stage_no, stage_text = _parse_progress(raw)
        alive = _pid_alive(self._pid)

        done_upto = 0
        if kind in ("launch", "restore"):
            done_upto = TOTAL_STAGES
        elif kind == "stage":
            done_upto = max(0, stage_no - 1)

        stages = []
        for i in range(1, TOTAL_STAGES + 1):
            if i <= done_upto:
                st = "done"
            elif kind == "stage" and i == stage_no:
                st = "active"
            elif kind == "error" and i == max(1, stage_no):
                st = "error"
            else:
                st = "pending"
            stages.append({"n": i, "title": STAGE_TITLES.get(i, "阶段 %d" % i), "state": st})

        pct = 100.0 if kind in ("launch", "restore") else (max(0.0, (done_upto + (0.5 if kind == "stage" else 0)) / TOTAL_STAGES * 100.0))

        if not alive:
            self._finish()
        elif kind == "launch" and not self._hidden:
            self._hidden = True
            self._call_window("hide")
        elif kind == "restore" and self._hidden:
            self._hidden = False
            if self._window is not None:
                fade_in_window(self._window)
            else:
                self._call_window("show")
        elif self._pid <= 0:
            if time.time() - self._last_change > NO_PID_IDLE_TIMEOUT and kind in ("", "launch", "unknown"):
                self._finish()

        return {
            "pid": self._pid,
            "alive": alive,
            "kind": kind,
            "stage_no": stage_no,
            "stage_text": stage_text,
            "stages": stages,
            "pct": round(pct, 1),
            "threads": threads,
            "log": self._log_cached(),
            "elapsed_ms": int((time.time() - self._t0) * 1000),
            "icon": self._icon,
            "done": kind in ("launch", "restore"),
            "error": stage_text if kind == "error" else "",
        }

    def close(self):
        """关闭相关操作。"""
        if self._window is not None:
            fade_out_window(self._window, then_close=True)
        else:
            self._call_window("destroy")
        return True

def run_mod_loader_web(loader_pid=0, debug=False):
    """执行ModloaderWeb。"""
    try:
        import webview
    except Exception as e:
        print(f"[Mod加载器] 未安装 pywebview, 回退 tkinter 版: {e}")
        return False

    html = get_web_root("mod_loader", "index.html")
    if not os.path.isfile(html):
        print(f"[Mod加载器] 找不到加载页 {html}, 回退 tkinter 版")
        return False

    api = ModLoaderApi(loader_pid)
    win_w, win_h = child_window_size(440, 540)
    min_w, min_h = child_window_size(440, 480)
    try:
        window = webview.create_window(
            "Mod 加载器",
            html,
            js_api=api,
            width=win_w,
            height=win_h,
            min_size=(min_w, min_h),
            resizable=False,
            frameless=True,
            easy_drag=False,
            shadow=False,
            background_color=window_background("#0b0e14"),
            on_top=True,
            hidden=False,
        )
    except Exception as e:
        print(f"[Mod加载器] 创建窗口失败, 回退 tkinter 版: {e}")
        return False

    api.attach(window)
    apply_window_chrome(window, title="Mod 加载器", kind="yisang",
                        show_when_ready=False, fallback_ms=1500,
                        resizable=False)
    try:
        webview.start(debug=debug, icon=window_icon_path("yisang"))
    except Exception as e:
        print(f"[Mod加载器] pywebview 启动失败: {e}")
        return False
    return True

if __name__ == "__main__":
    import sys
    pid = 0
    if "--pid" in sys.argv:
        idx = sys.argv.index("--pid")
        if idx + 1 < len(sys.argv):
            try:
                pid = int(sys.argv[idx + 1])
            except ValueError:
                pid = 0
    if not run_mod_loader_web(pid, debug="--debug" in sys.argv):
        from functions.pages.tools.mod_loader_progress import run_mod_loader_progress
        run_mod_loader_progress(pid, debug="--debug" in sys.argv)
