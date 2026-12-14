"""无头退出判定回归测试。

只验证「游戏在跑 → 转无头、游戏没跑 → 真退出、关机 → 强制退出」这几个分支，
以及重复打开 exe 时会写唤回请求，不启动真实的 webview / 游戏进程。
"""
import os
import sys
import tempfile
import threading
import time

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, root)

from functions.pages.app import app_web  # noqa: E402
from functions.extension.addon import addon_host  # noqa: E402


class FakeManager:
    def __init__(self, loaded=True):
        self.loaded_modules = {"demo": object()} if loaded else {}


def main():
    old = {
        "should_headless": app_web._should_headless,
        "enter_headless": app_web._enter_headless,
        "shutting_down": app_web._is_system_shutting_down,
        "find_hwnd": app_web._find_main_hwnd,
        "activate": app_web.activate_existing_window,
        "show_path": app_web._show_request_path,
        "game_running": addon_host.game_running,
    }
    old_handoff = app_web._ADDON_HANDOFF["manager"]
    old_headless = app_web._RUNTIME["headless"]
    old_force_exit = app_web._RUNTIME.get("force_exit", False)

    game = {"running": True}
    entered = {"count": 0}

    try:
        addon_host.game_running = lambda: game["running"]
        app_web._is_system_shutting_down = lambda: False
        app_web._enter_headless = lambda: entered.__setitem__("count", entered["count"] + 1) or True

        # 游戏在跑就进无头，与插件是否载入无关（退出判断只看游戏进程）。
        app_web._ADDON_HANDOFF["manager"] = FakeManager(loaded=False)
        game["running"] = True
        assert app_web._should_headless() is True

        # 没游戏：正常退出（即使插件已载入）。
        app_web._ADDON_HANDOFF["manager"] = FakeManager()
        game["running"] = False
        app_web._RUNTIME["headless"] = False
        assert app_web._should_headless() is False
        assert app_web._request_exit_or_headless() is False

        # 有游戏：转无头，且只触发一次。
        game["running"] = True
        assert app_web._should_headless() is True
        assert app_web._request_exit_or_headless() is True
        assert entered["count"] == 1

        # 已经在无头：继续拦着退出。
        app_web._RUNTIME["headless"] = True
        assert app_web._request_exit_or_headless() is True

        # 系统关机：即使无头也必须放行退出。
        app_web._is_system_shutting_down = lambda: True
        assert app_web._request_exit_or_headless() is False

        # 用户明确选择「关闭程序」：游戏在跑也直接退出，不能再转无头。
        app_web._is_system_shutting_down = lambda: False
        game["running"] = True
        app_web._RUNTIME["force_exit"] = True
        before = entered["count"]
        assert app_web._should_headless_on_exit() is False
        assert entered["count"] == before, "force_exit 不应触发无头"
        assert app_web._RUNTIME.get("force_exit") is not True, "force_exit 应被消费"

        # 真正进入无头前再确认一次游戏：判断阶段结束后游戏退出，就不能进无头，
        # 否则会留下一个没有游戏可等的无头进程。
        game["running"] = False
        app_web._RUNTIME["headless"] = False
        assert old["enter_headless"]() is False, "游戏已退出时不应进入无头"
        assert app_web._RUNTIME["headless"] is False, "未进入无头就不能置位"

        # 重复打开 exe：写唤回请求 + 激活已有窗口。
        folder = tempfile.mkdtemp(prefix="faust-show-")
        show_file = os.path.join(folder, "launcher.show")
        app_web._show_request_path = lambda: show_file
        app_web._find_main_hwnd = lambda: 1234
        activated = {"hwnd": 0}
        app_web.activate_existing_window = lambda hwnd: activated.__setitem__("hwnd", hwnd) or True
        assert app_web.check_single_instance() is True
        assert os.path.exists(show_file), "应写出唤回请求"
        assert activated["hwnd"] == 1234

        # 没有已有窗口：不认为是单实例。
        app_web._find_main_hwnd = lambda: 0
        assert app_web.check_single_instance() is False

        # UI 线程判断：只认记录下来的那个线程，避免在消息循环线程上阻塞。
        saved_ident = app_web._UI_THREAD["ident"]
        app_web._UI_THREAD["ident"] = threading.get_ident()
        assert app_web._is_ui_thread() is True
        app_web._UI_THREAD["ident"] = None
        assert app_web._is_ui_thread() is False
        app_web._UI_THREAD["ident"] = saved_ident

        # 插件卸载卡死也必须按时返回：退出流程不能挂在插件的 hide()/Invoke
        # 上，否则进程会留在后台既不退也不响应。
        class StuckManager:
            def unload_all_addons(self):
                time.sleep(30)

        app_web._ADDON_HANDOFF["manager"] = StuckManager()
        started = time.time()
        app_web._unload_addons_for_exit(timeout=0.2)
        waited = time.time() - started
        assert waited < 3, f"插件卸载卡死时退出流程应立即放弃等待（实际 {waited:.1f}s）"

        print("Passed headless exit: game keeps process, shutdown still exits, "
              "relaunch requests restore, stuck unload never blocks exit")
    finally:
        app_web._should_headless = old["should_headless"]
        app_web._enter_headless = old["enter_headless"]
        app_web._is_system_shutting_down = old["shutting_down"]
        app_web._find_main_hwnd = old["find_hwnd"]
        app_web.activate_existing_window = old["activate"]
        app_web._show_request_path = old["show_path"]
        addon_host.game_running = old["game_running"]
        app_web._ADDON_HANDOFF["manager"] = old_handoff
        app_web._RUNTIME["headless"] = old_headless
        app_web._RUNTIME["force_exit"] = old_force_exit


if __name__ == "__main__":
    main()
