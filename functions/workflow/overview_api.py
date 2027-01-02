"""总览页：包列表、游戏路径、文件管理、启动打包 worker。

合并前端后，同一个窗口分两页：打包工作流 + 扩展工具。
扩展工具的 js_api 方法由 :class:`extension_api.ExtensionToolsMixin` 提供，
这里通过多继承把它和窗口 API 合并到同一个 OverviewApi 实例上。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from functions.workflow import core

# 扩展工具后端（包装 Mod / 生成插件 / 发布）。依赖缺失时降级为只提供打包工作流。
try:
    from functions.workflow.extension_api import ExtensionToolsMixin  # type: ignore
except Exception as _ext_err:  # pragma: no cover
    print(f"[workflow] 扩展工具后端未加载: {_ext_err}")

    class ExtensionToolsMixin:  # type: ignore
        pass

try:
    from functions.base.ui.window_chrome import WindowChromeBridge # type: ignore
except Exception:  # pragma: no cover - 启动器模块缺失时仍允许打开页面
    class WindowChromeBridge:  # type: ignore
        pass


def _icon_data_uri() -> str:
    """和 Mod 加载器使用同一份 Yisang 图标。"""
    try:
        import base64
        from functions.base.ui.window_chrome import icon_data_uri, titlebar_icon_path
        return icon_data_uri(titlebar_icon_path("yisang"))
    except Exception:
        pass
    try:
        import base64
        path = core.PROJECT_ROOT / "resources" / "mod_loader" / "_internal" / "assets" / "icon.png"
        if path.is_file():
            return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    except Exception:
        pass
    return ""


class OverviewApi(ExtensionToolsMixin, WindowChromeBridge):
    """总览 + 扩展工具的统一 js_api。

    MRO 里 ExtensionToolsMixin 在前，提供 assets/list_mods/wrap_mod/publish_* 等；
    WindowChromeBridge 在后，提供窗口拖拽/最大化/主题热更新等能力。
    """

    def __init__(self):
        self._window = None
        self._project_root = str(core.PROJECT_ROOT)
        if self._project_root not in sys.path:
            sys.path.insert(0, self._project_root)

    def attach(self, window) -> None:
        self._window = window

    def _win(self):
        if self._window is not None:
            return self._window
        try:
            import webview
            return webview.windows[0] if webview.windows else None
        except Exception:
            return None

    def get_brand_icon(self):
        """轻量返回品牌图标（不等包列表/资源加载）。"""
        try:
            return {"ok": True, "icon": _icon_data_uri()}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_state(self):
        try:
            state = core.overview_state()
            state["icon"] = _icon_data_uri()
            return state
        except Exception as exc:
            return {"ok": False, "error": str(exc), "packages": [], "game": {}, "threads": 5, "icon": ""}

    def refresh(self):
        return self.get_state()

    def create_package(self, name="", kind="mod"):
        try:
            result = core.create_package(name, kind)
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def import_package(self, mode="folder"):
        """导入已包装好的包：mode=folder 选文件夹，mode=archive 选压缩包。

        自动识别 Mod / 插件并完整复制到 cache/workshop 工作区下。
        """
        try:
            import webview
            window = self._win()
            if window is None:
                return {"ok": False, "error": "窗口未就绪"}
            default_dir = ""
            try:
                default_dir = self._default_pick_dir() or ""
            except Exception:
                default_dir = ""
            if str(mode) == "archive":
                paths = window.create_file_dialog(
                    webview.FileDialog.OPEN,
                    directory=default_dir,
                    file_types=("压缩包 (*.zip;*.7z;*.rar)", "所有文件 (*.*)"),
                )
            else:
                paths = window.create_file_dialog(
                    webview.FileDialog.FOLDER, directory=default_dir)
            if not paths:
                return {"ok": False, "canceled": True, "error": ""}
            result = core.import_package(paths[0])
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def toggle_zip_mark(self, name="", filename=""):
        """标记/取消标记 zip：x.zip ↔ x.zip.back（.back 不参与 carra2 打包）。"""
        try:
            result = core.toggle_zip_mark(name, filename)
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def add_files(self, name):
        try:
            import webview
            window = self._win()
            if window is None:
                return {"ok": False, "error": "窗口未就绪"}
            paths = window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=True,
                file_types=(
                    "打包文件 (*.zip;*.7z;*.rar;*.bank;*.carra2;*.rebank)",
                    "所有文件 (*.*)",
                ),
            )
            if not paths:
                return {"ok": False, "canceled": True, "error": ""}
            result = core.add_files(name, list(paths))
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_file(self, name, filename):
        try:
            result = core.remove_file(name, filename)
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def unpack_zips(self, name):
        try:
            result = core.unpack_zips(name)
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_package(self, name):
        try:
            result = core.delete_package(name)
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def start_package(self, name):
        try:
            result = core.start_package(name)
            result["state"] = self.get_state()
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_package(self, name):
        return core.open_package(name)

    def open_mods_dir(self):
        return core.open_mods_dir()

    def pick_game_dir(self):
        try:
            import webview
            window = self._win()
            if window is None:
                return {"ok": False, "error": "窗口未就绪"}
            paths = window.create_file_dialog(webview.FileDialog.FOLDER)
            if not paths:
                return {"ok": False, "canceled": True, "error": ""}
            path = core.normalize_game_path(paths[0])
            if os.path.basename(path).lower() == "limbuscompany_data":
                path = os.path.dirname(path)
            core.set_game_path(path)
            return {"ok": True, "game": core.game_info(), "state": self.get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_game_path(self, path):
        try:
            core.set_game_path(path)
            return {"ok": True, "game": core.game_info(), "state": self.get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_threads(self, value):
        try:
            result = core.set_threads(value)
            result["ok"] = True
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


def _center_xy(width: int, height: int):
    try:
        import ctypes
        user32 = ctypes.windll.user32
        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        return max((screen_w - width) // 2, 0), max((screen_h - height) // 2, 0)
    except Exception:
        return None, None


def run_overview(debug: bool = False) -> int:
    try:
        import webview
    except Exception as exc:
        print("[workflow] 未安装 pywebview: %s" % exc)
        return 1

    try:
        from functions.base.common.path_utils import get_web_root
        from functions.base.ui.skin_theme import window_background
        from functions.base.ui.window_chrome import (
            apply_window_chrome, child_window_size, window_icon_path,
        )
        html = get_web_root("mod_workflow", "index.html")
    except Exception:
        html = str(core.PROJECT_ROOT / "web" / "mod_workflow" / "index.html")
        from functions.base.ui.skin_theme import window_background  # type: ignore
        from functions.base.ui.window_chrome import (  # type: ignore
            apply_window_chrome, child_window_size, window_icon_path,
        )

    if not os.path.isfile(html):
        print("[workflow] 找不到总览页: %s" % html)
        return 1

    api = OverviewApi()
    win_w, win_h = child_window_size(720, 640)
    min_w, min_h = child_window_size(600, 500)
    kwargs = dict(
        title="YisangMirrorFlow",
        url=html,
        js_api=api,
        width=win_w,
        height=win_h,
        min_size=(min_w, min_h),
        resizable=True,
        frameless=True,
        easy_drag=False,
        shadow=False,
        background_color=window_background("#0b0e14"),
        hidden=True,
    )
    x, y = _center_xy(win_w, win_h)
    if x is not None and y is not None:
        kwargs["x"] = x
        kwargs["y"] = y

    try:
        window = webview.create_window(**kwargs) # type: ignore
        api.attach(window)
        apply_window_chrome(window, title="YisangMirrorFlow", kind="yisang",
                            show_when_ready=True,
                            resizable=True)
        webview.start(debug=debug, icon=window_icon_path("yisang"))
        return 0
    except Exception as exc:
        print("[workflow] 启动总览页失败: %s" % exc)
        return 1
