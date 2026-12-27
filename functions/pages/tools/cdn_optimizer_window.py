"""零协会 CDN 优选独立 pywebview 窗口。

页面资源使用 ``web/cdn_optimizer``，视觉与交互沿用 Mod 加载器 / 自定义汉化
面板的共享主题与自绘标题栏。窗口只做桥接：业务全部委托给
``functions.web_tool.cdn_optimizer``，后台事件通过 ``window.__cdnOnEvent``
推回页面，同时页面仍会低频轮询 ``get_status`` 兜底。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

# 作为独立脚本由 pythonw 启动时 sys.path[0] 是本文件目录，需要先补上仓库根，
# 否则下面的 functions.* 导入在隐藏控制台的子进程里会直接失败（表现为点击无反应）。
if getattr(sys, "frozen", False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
    )
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_ELEVATED_CLI_FLAGS = ("--cdn-elevated-hosts", "--cdn-optimizer-elevated-hosts")


def _run_elevated_cli_early() -> int:
    """提权 helper 入口：在加载窗口/UI 依赖前直接执行 hosts 操作。"""

    args = list(sys.argv[1:])
    flag = next((name for name in _ELEVATED_CLI_FLAGS if name in args), "")
    index = args.index(flag) if flag else -1
    if index < 0 or index + 2 >= len(args):
        return 2

    request_path = args[index + 1]
    result_path = args[index + 2]
    try:
        from functions.web_tool.cdn_optimizer.elevation import (
            run_elevated_hosts_operation,
        )

        return run_elevated_hosts_operation(request_path, result_path)
    except Exception as exc:
        try:
            Path(result_path).write_text(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"提权操作启动失败: {type(exc).__name__}: {exc}",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
        return 2


if __name__ == "__main__" and any(flag in sys.argv[1:] for flag in _ELEVATED_CLI_FLAGS):
    raise SystemExit(_run_elevated_cli_early())

from functions.base.common.path_utils import get_app_root, get_web_root
from functions.base.ui.skin_theme import window_background
from functions.base.ui.window_chrome import (
    WindowChromeBridge,
    apply_window_chrome,
    child_window_size,
    window_icon_path,
)

HTML_PATH = get_web_root("cdn_optimizer", "index.html")


def _center_xy(width: int, height: int) -> tuple[int | None, int | None]:
    """计算主屏居中坐标；取不到屏幕尺寸时返回 ``(None, None)``。"""

    try:
        import ctypes

        user32 = ctypes.windll.user32
        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        return max((screen_w - width) // 2, 0), max((screen_h - height) // 2, 0)
    except Exception:
        return None, None


class CdnOptimizerWindowApi(WindowChromeBridge):
    """独立 CDN 优选窗口的 pywebview API。

    事件在后台线程进入 JS 队列串行推送，避免日志/进度回调阻塞优选线程；
    队列满时丢弃最旧任务，保证最终状态与最新日志仍能送达。
    """

    def __init__(self) -> None:
        self._window = None
        self._bound = False
        self._js_lock = threading.Lock()
        self._js_queue: list[str] = []
        self._js_wakeup = threading.Event()
        self._js_worker: threading.Thread | None = None
        self._js_closed = False

    def attach_window(self, window):
        """绑定窗口并启动后台 JS 推送线程。"""

        self._window = window
        with self._js_lock:
            if self._js_worker is None or not self._js_worker.is_alive():
                self._js_closed = False
                self._js_worker = threading.Thread(
                    target=self._js_pump,
                    name="faust-cdn-window-js",
                    daemon=True,
                )
                self._js_worker.start()
        return super().attach_window(window)

    def _ensure_bound(self) -> None:
        """首次调用业务接口时把服务事件绑定到本窗口。"""

        if self._bound:
            return
        from functions.web_tool.cdn_optimizer import set_cdn_event_listener

        set_cdn_event_listener(self._on_service_event)
        self._bound = True

    def _on_service_event(self, event: str, payload: Any) -> None:
        """把后台服务的状态、进度与日志转成前端回调。"""

        try:
            code = "window.__cdnOnEvent && window.__cdnOnEvent(%s, %s)" % (
                json.dumps(str(event)),
                json.dumps(payload if payload is not None else {}, ensure_ascii=False),
            )
        except (TypeError, ValueError):
            return
        self._enqueue_js(code)

    def _enqueue_js(self, code: str) -> None:
        """把一段脚本放入推送队列，队列满时丢弃最旧一条。"""

        with self._js_lock:
            if self._js_closed:
                return
            self._js_queue.append(code)
            if len(self._js_queue) > 256:
                del self._js_queue[:-256]
        self._js_wakeup.set()

    def _js_pump(self) -> None:
        """后台线程：串行执行队列中的 evaluate_js。"""

        while True:
            self._js_wakeup.wait()
            with self._js_lock:
                if self._js_closed:
                    return
                if not self._js_queue:
                    self._js_wakeup.clear()
                    continue
                code = self._js_queue.pop(0)
            window = self._window
            if window is None:
                continue
            try:
                window.evaluate_js(code)
            except Exception as exc:
                # 页面关闭或尚未加载完成时 evaluate_js 会抛错，不能影响任务线程。
                print(f"[CDN窗口] 推送事件失败: {type(exc).__name__}: {exc}")

    def close(self):
        """关闭窗口前停止 JS 推送线程。"""

        with self._js_lock:
            self._js_closed = True
            self._js_queue.clear()
        self._js_wakeup.set()
        return super().close_window()

    # ============================================================
    # 前端接口
    # ============================================================

    def get_bootstrap(self) -> dict[str, Any]:
        """首屏一次性获取配置与状态，避免页面加载时事件丢失。"""

        from functions.web_tool.cdn_optimizer import get_cdn_config, get_cdn_status

        self._ensure_bound()
        return {
            "ok": True,
            "config": get_cdn_config(),
            "status": get_cdn_status(),
        }

    def get_config(self) -> dict[str, Any]:
        """获取域名、测速地址、DoH 来源与 cfst 就绪状态。"""

        from functions.web_tool.cdn_optimizer import get_cdn_config

        return get_cdn_config()

    def get_status(self) -> dict[str, Any]:
        """轮询兜底：返回任务状态、结果、日志与 hosts 信息。"""

        from functions.web_tool.cdn_optimizer import get_cdn_status

        self._ensure_bound()
        return get_cdn_status()

    def get_logs(self) -> dict[str, Any]:
        """返回当前任务日志列表。"""

        from functions.web_tool.cdn_optimizer import get_cdn_logs

        return get_cdn_logs()

    def start_optimization(self, mode: str = "full") -> dict[str, Any]:
        """按模式启动后台优选：full / quick / cf / cfront。"""

        from functions.web_tool.cdn_optimizer import start_cdn_optimization

        self._ensure_bound()
        return start_cdn_optimization(str(mode or "full"))

    def cancel_optimization(self) -> dict[str, Any]:
        """请求取消当前优选任务。"""

        from functions.web_tool.cdn_optimizer import cancel_cdn_optimization

        return cancel_cdn_optimization()

    def apply_hosts(self) -> dict[str, Any]:
        """把最近一次优选结果写入系统 hosts；非管理员时自动 UAC 提权。"""

        from functions.web_tool.cdn_optimizer import apply_cdn_hosts, get_cdn_status
        from functions.web_tool.cdn_optimizer.elevation import run_hosts_operation_elevated
        from functions.web_tool.cdn_optimizer.hosts import is_admin

        if is_admin():
            return apply_cdn_hosts()

        status = get_cdn_status()
        cf_result = status.get("cf_result")
        cf_ip = cf_result.get("ip") if isinstance(cf_result, dict) else None
        cloudfront_results = status.get("cloudfront_results") or {}
        if not cf_ip and not cloudfront_results:
            return {"ok": False, "error": "没有可应用的优选结果"}
        hosts = status.get("hosts") if isinstance(status.get("hosts"), dict) else {}
        return run_hosts_operation_elevated(
            "apply",
            cf_ip=cf_ip,
            cloudfront_results=cloudfront_results,
            hosts_path=hosts.get("hosts_path"),
        )

    def restore_hosts(self) -> dict[str, Any]:
        """从首次备份还原系统 hosts；非管理员时自动 UAC 提权。"""

        from functions.web_tool.cdn_optimizer import get_cdn_status, restore_cdn_hosts
        from functions.web_tool.cdn_optimizer.elevation import run_hosts_operation_elevated
        from functions.web_tool.cdn_optimizer.hosts import is_admin

        if is_admin():
            return restore_cdn_hosts()

        status = get_cdn_status()
        hosts = status.get("hosts") if isinstance(status.get("hosts"), dict) else {}
        if not hosts.get("backup_exists"):
            return {"ok": False, "error": "备份文件不存在"}
        return run_hosts_operation_elevated(
            "restore",
            hosts_path=hosts.get("hosts_path"),
        )

    def get_hosts(self) -> dict[str, Any]:
        """读取当前受管 hosts 条目与备份状态。"""

        from functions.web_tool.cdn_optimizer import get_cdn_hosts

        return get_cdn_hosts()


def run_cdn_elevated_hosts(debug: bool = False) -> int:
    """提权子进程 CLI 入口：执行 hosts 操作并写结果，不创建窗口。"""

    from functions.web_tool.cdn_optimizer.elevation import (
        DEV_SCRIPT_FLAG,
        ELEVATED_FLAG,
        run_elevated_hosts_operation,
    )

    args = list(sys.argv[1:])
    for flag in (ELEVATED_FLAG, DEV_SCRIPT_FLAG):
        if flag not in args:
            continue
        index = args.index(flag)
        if index + 2 >= len(args):
            return 2
        return run_elevated_hosts_operation(args[index + 1], args[index + 2])
    return 2


def run_cdn_optimizer_window(debug: bool = False) -> bool:
    """创建并运行独立 CDN 优选窗口；pywebview 不可用时返回 False。"""

    try:
        import webview
    except Exception as exc:
        print(f"[CDN窗口] 未安装 pywebview: {type(exc).__name__}: {exc}")
        return False

    if not os.path.isfile(HTML_PATH):
        print(f"[CDN窗口] 找不到页面文件: {HTML_PATH}")
        return False

    win_w, win_h = child_window_size(1180, 760)
    min_w, min_h = child_window_size(900, 620)
    window_kwargs: dict[str, Any] = dict(
        title="零协会 CDN 优选",
        url=HTML_PATH,
        js_api=CdnOptimizerWindowApi(),
        width=win_w,
        height=win_h,
        min_size=(min_w, min_h),
        background_color=window_background("#0b0e14"),
        frameless=True,
        easy_drag=False,
        shadow=False,
        resizable=True,
        hidden=True,
    )
    x, y = _center_xy(win_w, win_h)
    if x is not None and y is not None:
        window_kwargs["x"] = x
        window_kwargs["y"] = y

    try:
        window = webview.create_window(**window_kwargs)
        api = window_kwargs["js_api"]
        api.attach_window(window)
        apply_window_chrome(
            window,
            title="零协会 CDN 优选",
            show_when_ready=True,
            fallback_ms=1500,
            resizable=True,
        )
        webview.start(debug=debug, icon=window_icon_path())
    except Exception as exc:
        print(f"[CDN窗口] 启动失败: {type(exc).__name__}: {exc}")
        return False

    return True


def open_cdn_optimizer_window(root: str | None = None) -> bool | None:
    """以独立进程打开 CDN 优选窗口，避免阻塞主界面。

    开发版直接启动同目录的 Python 脚本；打包版给启动器 exe 传
    ``--cdn-optimizer-window``，由 ``app_initializer`` 路由到本模块。
    """

    workdir = str(root or get_app_root(create=False))

    if getattr(sys, "frozen", False):
        cmd = [os.path.abspath(sys.executable), "--cdn-optimizer-window"]
    else:
        script = os.path.abspath(__file__)
        if not os.path.isfile(script):
            print("[CDN窗口] 找不到窗口脚本, 已跳过")
            return None
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.isfile(pythonw):
            pythonw = sys.executable
        cmd = [pythonw, script]

    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(cmd, cwd=workdir, creationflags=flags)
    except OSError as exc:
        print(f"[CDN窗口] 无法启动窗口进程: {exc}")
        return None
    return True


if __name__ == "__main__":
    if "--cdn-elevated-hosts" in sys.argv or "--cdn-optimizer-elevated-hosts" in sys.argv:
        raise SystemExit(run_cdn_elevated_hosts())
    if "--check" in sys.argv:
        # 供回归测试验证独立脚本能正确补全 sys.path 并完成模块导入。
        print("cdn_optimizer_window ready")
        raise SystemExit(0)
    run_cdn_optimizer_window(debug="--debug" in sys.argv)
