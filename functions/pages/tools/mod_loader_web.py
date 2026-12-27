"""Mod 加载器的 Web 界面辅助。"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

from functions.base.common.path_utils import get_mod_root_dir, get_web_root
from functions.base.ui.skin_theme import window_background
from functions.base.ui.window_chrome import (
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

def _process_start_time(pid):
    """进程创建时间（epoch 秒）；拿不到返回 None。

    判断 ``loader_state.json`` 是否过期必须以 loader 进程自己的创建时间为基准。
    进度窗口是另一个进程，冷启动（导入 pywebview / 启动器模块）可能比 loader
    晚好几秒才建好；拿窗口启动时间当基准，会把本次刚写下的 ``LAUNCH`` 也当成
    上一次运行留下的旧状态，结果游戏已经起来了，进度窗口却一直不隐藏。
    """
    if not pid:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            created = wintypes.FILETIME()
            dummy = (wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME())
            if not k32.GetProcessTimes(handle, ctypes.byref(created),
                                       ctypes.byref(dummy[0]),
                                       ctypes.byref(dummy[1]),
                                       ctypes.byref(dummy[2])):
                return None
            ticks = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
            if not ticks:
                return None
            return ticks / 1e7 - 11644473600
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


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


def _state_is_stale(state, started_at, pid=0):
    """判断状态文件是否是上一次加载留下的旧内容。

    ``loader_state.json`` 在上一次加载完成后可能停在 ``LAUNCH``。新进度窗口
    打开时 loader 往往还没写入第一帧，如果直接读旧状态，会把窗口当成
    “游戏已启动”立刻隐藏，表现就是进度窗口完全不出现。

    有 loader PID 时以进程创建时间为基准（窗口可能比 loader 晚启动很多秒，
    用窗口时间会把本次的 ``LAUNCH`` 误判成旧状态）；拿不到进程时间才退回
    原来的窗口启动时间。
    """
    updated = str(state.get("updated") or "").strip()
    if not updated:
        return False
    try:
        stamp = datetime.fromisoformat(updated).timestamp()
    except (TypeError, ValueError):
        return False
    process_start = _process_start_time(pid)
    if process_start is not None:
        return stamp < float(process_start) - 1.0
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
    def __init__(self, loader_pid=0, start_hidden=False):
        """初始化对象状态。

        Args:
            loader_pid: mod loader 进程 PID，0 表示未知。
            start_hidden: 窗口是否以隐藏状态创建。为 True 时只有出现真实
                加载进度（阶段/恢复/出错）才显示；清单未变化、loader 直接
                启动游戏的快速路径不会闪一下窗口。
        """
        self._pid = int(loader_pid or 0)
        self._window = None
        self._t0 = time.time()
        self._last_change = time.time()
        self._last_raw = None
        self._hidden = bool(start_hidden)
        self._page_ready = threading.Event()
        self._page_ready.set()
        self._finished = False
        self._watch_started = False
        self._lock = threading.Lock()
        self._icon = ""
        self._call_failures = 0
        # 状态/日志文件轮询缓存：loader 日志由多个线程高频写入，
        # 前端每 200ms 拉一次时不能每次都整段读取、重新解析。
        self._state_key = None
        self._state_data = {}
        self._log_key = None
        self._log_items = []
        self._log_read_at = 0.0

    def hold_until_ready(self):
        """在页面加载并注入主题前不允许显示窗口。"""
        self._page_ready.clear()
        return True

    def mark_page_ready(self):
        """页面加载且主题注入完成：补一次窗口状态同步。"""
        self._page_ready.set()
        try:
            _state, raw, _threads, kind, _no, _text, alive = self._read_runtime()
            self._sync_window(raw, kind, alive)
        except Exception as e:
            print(f"[Mod加载器] 页面就绪同步窗口失败: {e}")
        return True

    def attach(self, window):
        """绑定窗口并启动窗口状态看护线程。"""
        self._window = window
        try:
            self._icon = _icon_data_uri()
        except Exception:
            self._icon = ""
        self._start_watchdog()

    def _call_window(self, fn, *args):
        """内部call窗口相关处理。"""
        if not self._window:
            return False
        try:
            getattr(self._window, fn)(*args)
            self._call_failures = 0
            return True
        except Exception as e:
            # 单次失败（窗口还没 shown、短暂忙）不能永久关掉后续 show/hide，
            # 否则一次 hide 失败就再也不会隐藏/恢复；这里只记录，继续允许重试。
            self._call_failures += 1
            print(f"[Mod加载器] 窗口操作 {fn} 失败({self._call_failures}): {e}")
            return False

    def _finish(self):
        """结束：收掉窗口。已经隐藏的窗口直接关闭，不再做看不见的淡出。"""
        with self._lock:
            if self._finished:
                return
            self._finished = True
            hidden = self._hidden
        if hidden or self._window is None:
            self._close_window()
        else:
            fade_out_window(self._window, then_close=True)

    def _close_window(self):
        """直接销毁窗口；destroy 不可用时至少隐藏掉。"""
        win = self._window
        if win is None:
            return
        try:
            win.destroy()
        except Exception:
            try:
                win.hide()
            except Exception:
                pass

    def _start_watchdog(self):
        """后台看护窗口显示状态。

        进度窗口的隐藏/关闭原本完全依赖前端每 200ms 的 ``get_state`` 轮询：
        窗口一旦被隐藏，WebView2 会节流页面定时器，轮到该关闭时可能根本没人
        再调用后端，窗口就永远留在那里。这里用 Python 线程自己盯状态，
        不再依赖前端是否还在轮询。
        """
        with self._lock:
            if self._watch_started:
                return
            self._watch_started = True
        threading.Thread(target=self._watch, name="mod-loader-window",
                         daemon=True).start()

    def _watch(self):
        """看护循环：状态变化时隐藏/恢复/关闭窗口。"""
        while True:
            with self._lock:
                if self._finished:
                    return
            try:
                _state, raw, _threads, kind, _no, _text, alive = self._read_runtime()
                self._sync_window(raw, kind, alive)
            except Exception as e:
                print(f"[Mod加载器] 窗口状态同步失败: {e}")
            time.sleep(0.4)

    def _read_runtime(self):
        """读取一次运行状态（状态文件、进度、进程存活）。"""
        state = self._state_cached()
        stale = _state_is_stale(state, self._t0, self._pid)
        raw = "" if stale else str(state.get("progress") or "").strip()
        threads = [] if stale else _threads_from_state(state)
        kind, stage_no, stage_text = _parse_progress(raw)
        alive = _pid_alive(self._pid)
        return state, raw, threads, kind, stage_no, stage_text, alive

    def _sync_window(self, raw, kind, alive):
        """按最新状态同步窗口：LAUNCH 隐藏、RESTORE 恢复、进程结束关闭。"""
        action = None
        with self._lock:
            if self._finished:
                return
            if raw != self._last_raw:
                self._last_raw = raw
                self._last_change = time.time()
            if not alive:
                action = "finish"
            elif kind == "launch" and not self._hidden:
                self._hidden = True
                action = "hide"
            elif kind in ("stage", "restore", "error") and self._hidden:
                # 有真实进度才把窗口显示出来。以隐藏状态启动的窗口在
                # 「清单未变化 → 跳过加载 → LAUNCH」这条快速路径上一直不显示。
                # 页面加载与主题注入完成前先保持隐藏，等 mark_page_ready 再显示，
                # 避免先露出默认 CSS 再切主题。
                if self._page_ready.is_set():
                    self._hidden = False
                    action = "show"
            elif (self._pid <= 0 and kind in ("", "launch", "unknown")
                  and time.time() - self._last_change > NO_PID_IDLE_TIMEOUT):
                action = "finish"

        if action == "finish":
            self._finish()
        elif action == "hide":
            self._call_window("hide")
        elif action == "show":
            if self._window is not None:
                fade_in_window(self._window)
            else:
                self._call_window("show")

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
        _state, raw, threads, kind, stage_no, stage_text, alive = self._read_runtime()
        # 前端轮询只负责取数据；隐藏/恢复/关闭由 _sync_window 统一判断，
        # 看护线程也走同一条逻辑，前端停轮询也不影响窗口收尾。
        self._sync_window(raw, kind, alive)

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

    # 先隐藏创建：frontend 只在出现真实加载进度时由 ModLoaderApi 显示，
    # 避免「清单未变化 → 直接启动游戏」时窗口闪一下就消失。
    api = ModLoaderApi(loader_pid, start_hidden=True)
    api.hold_until_ready()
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
            hidden=True,
        )
    except Exception as e:
        print(f"[Mod加载器] 创建窗口失败, 回退 tkinter 版: {e}")
        return False

    api.attach(window)
    apply_window_chrome(window, title="Mod 加载器", kind="yisang",
                        show_when_ready=False,
                        resizable=False, on_ready=api.mark_page_ready)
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
