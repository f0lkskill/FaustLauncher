"""Mod 加载进度窗口（webview 版）显示状态回归测试。

只验证窗口显示/隐藏/关闭的判定逻辑，不创建真实窗口、不启动 loader：
  · 上一次运行留下的 LAUNCH 不能把新窗口立刻隐藏；
  · 本次运行在窗口启动前写下的 LAUNCH 必须照常隐藏（不能按窗口时间误判过期）；
  · LAUNCH 后 loader 退出要关掉窗口；
  · RESTORE 要把隐藏的窗口重新显示；
  · 前端停止轮询时，看护线程仍会完成隐藏/关闭。
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, root)

from functions.pages.tools import mod_loader_web as mw  # noqa: E402


class FakeWindow:
    def __init__(self):
        self.calls = []

    def hide(self):
        self.calls.append("hide")

    def show(self):
        self.calls.append("show")

    def destroy(self):
        self.calls.append("destroy")


def write_state(progress, updated):
    with open(mw.STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"progress": progress, "threads": {},
                   "updated": updated.isoformat(timespec="seconds")}, f)


def wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def main():
    tmp = tempfile.mkdtemp(prefix="faust-loader-win-")
    old = {
        "STATE_FILE": mw.STATE_FILE,
        "LOG_FILE": mw.LOG_FILE,
        "pid_alive": mw._pid_alive,
        "process_start": mw._process_start_time,
        "fade_in": mw.fade_in_window,
        "fade_out": mw.fade_out_window,
    }
    mw.STATE_FILE = os.path.join(tmp, "loader_state.json")
    mw.LOG_FILE = os.path.join(tmp, "log.txt")
    open(mw.LOG_FILE, "w", encoding="utf-8").close()

    alive = {"v": True}
    start = {"v": time.time() - 10}
    faded = {"in": 0, "out": 0}
    mw._pid_alive = lambda pid: alive["v"]
    mw._process_start_time = lambda pid: start["v"]
    mw.fade_in_window = lambda window, **kw: faded.__setitem__(
        "in", faded["in"] + 1) or True
    mw.fade_out_window = lambda window, **kw: faded.__setitem__(
        "out", faded["out"] + 1) or True

    try:
        # 1. 上一次运行的 LAUNCH（早于本次 loader 进程创建）必须当作旧状态。
        api = mw.ModLoaderApi(1234)
        api._window = FakeWindow()
        write_state("LAUNCH", datetime.fromtimestamp(start["v"] - 30))
        api.get_state()
        assert "hide" not in api._window.calls, "旧 LAUNCH 不能隐藏新窗口"

        # 2. 本次 loader 在窗口启动前写下的 LAUNCH：按进程时间不算旧，必须隐藏。
        api = mw.ModLoaderApi(1234)
        api._window = FakeWindow()
        write_state("LAUNCH", datetime.fromtimestamp(start["v"] + 1))
        api.get_state()
        assert "hide" in api._window.calls, "本次 LAUNCH 必须隐藏窗口"

        # 3. 隐藏后 loader 退出：直接关闭，不再淡出。
        alive["v"] = False
        api.get_state()
        assert "destroy" in api._window.calls, "loader 退出后应关闭窗口"
        assert faded["out"] == 0, "已隐藏的窗口不应再做淡出"

        # 4. RESTORE 把隐藏的窗口重新显示。
        alive["v"] = True
        api = mw.ModLoaderApi(1234)
        api._window = FakeWindow()
        write_state("LAUNCH", datetime.fromtimestamp(start["v"] + 1))
        api.get_state()
        assert "hide" in api._window.calls
        write_state("RESTORE|正在恢复原版文件…",
                    datetime.fromtimestamp(start["v"] + 2))
        api.get_state()
        assert faded["in"] == 1, "RESTORE 应重新显示窗口"

        # 5. 以隐藏状态启动：LAUNCH 快速路径不显示窗口，loader 退出直接销毁。
        alive["v"] = True
        shown_before = faded["in"]
        api = mw.ModLoaderApi(1234, start_hidden=True)
        api._window = FakeWindow()
        write_state("LAUNCH", datetime.fromtimestamp(start["v"] + 1))
        api.get_state()
        assert faded["in"] == shown_before, "快速路径不应显示窗口"
        alive["v"] = False
        api.get_state()
        assert "destroy" in api._window.calls, "从未显示的窗口应直接销毁"

        # 6. 以隐藏状态启动：出现阶段进度时必须显示窗口。
        alive["v"] = True
        api = mw.ModLoaderApi(1234, start_hidden=True)
        api._window = FakeWindow()
        write_state("2|检测模组", datetime.fromtimestamp(start["v"] + 1))
        api.get_state()
        assert faded["in"] == shown_before + 1, "有加载进度时应显示窗口"

        # 7. 前端不再轮询（不调 get_state）：看护线程自己完成隐藏与关闭。
        alive["v"] = True
        api = mw.ModLoaderApi(1234)
        write_state("LAUNCH", datetime.fromtimestamp(start["v"] + 1))
        api.attach(FakeWindow())
        assert wait_for(lambda: "hide" in api._window.calls), "看护线程应隐藏窗口"
        alive["v"] = False
        assert wait_for(lambda: "destroy" in api._window.calls), "看护线程应关闭窗口"

        print("Passed mod loader window: stale LAUNCH ignored, current LAUNCH hides, "
              "exit closes, RESTORE shows, watchdog independent of frontend polling")
    finally:
        mw.STATE_FILE = old["STATE_FILE"]
        mw.LOG_FILE = old["LOG_FILE"]
        mw._pid_alive = old["pid_alive"]
        mw._process_start_time = old["process_start"]
        mw.fade_in_window = old["fade_in"]
        mw.fade_out_window = old["fade_out"]


if __name__ == "__main__":
    main()
