"""pywebview 前端与后端业务之间的 API 桥（AppApi）。

前端 JS 通过 ``window.pywebview.api.<方法>`` 调用这里的公开方法：设置读写、
资源卡片数据、下载/重装、插件启停与运行入口、公告、用户/皮肤等。所有耗时
操作丢后台线程，结果通过 ``evaluate_js`` 推回页面；这里不负责渲染，DOM
结构在 ``web/app/``。

文件里的辅助层：窗口/Skin/图片 URI、下载任务登记与取消、进程查询与结束、
插件重载合并队列。改动公开方法时保持返回值是可 JSON 序列化的字典/基本
类型，并尽量让失败返回 ``{'error': ...}`` 而不是抛异常到 JS 桥。
"""

import base64
import json
import os
import sys
import tempfile
import threading
import time
from io import BytesIO
from functions.base.common.json_io import read_json, write_json
from functions.base.common.cloud_tags import normalize_tags, normalize_tags_style

if getattr(sys, "frozen", False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

def _resolve_html_path():
    """内部解析HTML路径。"""
    from functions.base.common.path_utils import get_web_root
    return get_web_root("app", "index.html")

def _feature_image_uri(image_name):
    """内部feature图片uri相关处理。"""
    if not image_name:
        return ""
    p = _launcher_asset_file(_active_skin_id(), "features", image_name)
    if not p:
        for root in (
            os.path.join(_PROJECT_ROOT, "assets", "images", "features"),
            os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "features"),
        ):
            cand = os.path.join(root, image_name)
            if os.path.isfile(cand):
                p = cand
                break
    if not p:
        return ""
    try:
        from PIL import Image
        from io import BytesIO as _Bio
        img = Image.open(p)
        img.thumbnail((720, 720), Image.Resampling.LANCZOS)
        if img.mode in ("RGBA", "LA", "P"):
            buf = _Bio()
            img.convert("RGBA").save(buf, "PNG")
        else:
            buf = _Bio()
            img.convert("RGB").save(buf, "JPEG", quality=80)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""

def _tool_image_uri(image_name):
    """内部tool图片uri相关处理。"""
    if not image_name:
        return ""
    p = _launcher_asset_file(_active_skin_id(), "tools", image_name)
    if not p:
        for root in (
            os.path.join(_PROJECT_ROOT, "assets", "images", "tools"),
            os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "tools"),
        ):
            cand = os.path.join(root, image_name)
            if os.path.isfile(cand):
                p = cand
                break
    if not p:
        return ""
    try:
        from PIL import Image
        from io import BytesIO as _Bio
        img = Image.open(p)
        img.thumbnail((720, 720), Image.Resampling.LANCZOS)
        if img.mode in ("RGBA", "LA", "P"):
            buf = _Bio()
            img.convert("RGBA").save(buf, "PNG")
        else:
            buf = _Bio()
            img.convert("RGB").save(buf, "JPEG", quality=80)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""

HTML_PATH = _resolve_html_path()

_log_lock = threading.Lock()
_log_lines: list[str] = []

# 仓库物品图片从项目根 assets/images/items 读取并转为 data URI：
# pywebview 本地页面由临时 HTTP 服务以 web/app 为根目录提供，浏览器里的
# ../../assets/... 会被归一化成站点根 /assets/... 从而 404；data URI 不依赖
# 页面 URL 与 HTTP 根目录，开发版和打包版都能直接显示。
_item_icon_uri_cache: dict[str, tuple[float, int, str]] = {}

def _item_icon_data_uri(path: str) -> str:
    """读取项目根物品图片并返回 data URI；文件不存在时返回空串。"""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    if not os.path.isfile(path):
        return ""
    key = os.path.normcase(os.path.abspath(path))
    with _log_lock:
        cached = _item_icon_uri_cache.get(key)
        if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
            return cached[2]
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    ext = os.path.splitext(path)[1].lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "image/png")
    uri = "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
    with _log_lock:
        _item_icon_uri_cache[key] = (stat.st_mtime, stat.st_size, uri)
    return uri

def _msgbox(title, text, is_error=True):
    """内部msgbox相关处理。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, text, title, 0x10 if is_error else 0x40)
    except Exception:
        pass

MAIN_WINDOW_TITLE = "Faust Launcher"

def _find_main_hwnd():
    """查找主窗口句柄；包含隐藏到托盘 / headless 状态的不可见顶层窗口。"""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        # FindWindowW 只查可见窗口，headless / 托盘隐藏时找不到，必须枚举顶层窗口。
        found = []
        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int

        def _visit(hwnd, _lparam):
            try:
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value == MAIN_WINDOW_TITLE:
                    visible = bool(user32.IsWindowVisible(hwnd))
                    found.append((visible, int(hwnd)))
            except Exception:
                pass
            return True

        callback = enum_proc_type(_visit)
        user32.EnumWindows(callback, 0)
        for visible, hwnd in found:
            if visible:
                return hwnd
        return found[0][1] if found else 0
    except Exception:
        try:
            import ctypes
            return int(ctypes.windll.user32.FindWindowW(None, MAIN_WINDOW_TITLE) or 0)
        except Exception:
            return 0

def _window_is_responsive(hwnd, timeout_ms=1000):
    """判断窗口消息循环是否仍能响应；已挂起/超时返回 False。"""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        try:
            user32.IsHungAppWindow.argtypes = [wintypes.HWND]
            user32.IsHungAppWindow.restype = wintypes.BOOL
            if bool(user32.IsHungAppWindow(hwnd)):
                return False
        except Exception:
            pass
        try:
            result = ctypes.c_size_t()
            user32.SendMessageTimeoutW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
            user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
            ok = user32.SendMessageTimeoutW(
                hwnd, 0, 0, 0, 0x0002 | 0x0001, int(timeout_ms),
                ctypes.byref(result))
            return bool(ok)
        except Exception:
            return True
    except Exception:
        return True


def _webview_host_child(hwnd):
    """找到承载 WebView2 的直接子窗口（WinForms 宿主控件）。"""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
        user32.GetWindow.restype = wintypes.HWND
        user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                         wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowExW.restype = wintypes.HWND
        child = user32.GetWindow(hwnd, 5)  # GW_CHILD
        while child:
            if user32.FindWindowExW(child, None, "Chrome_WidgetWin_0", None):
                return int(child)
            child = user32.GetWindow(child, 2)  # GW_HWNDNEXT
    except Exception:
        pass
    return 0


def _repair_webview_layout(hwnd):
    """把被 WinForms 布局错位的 WebView2 宿主拉回主窗口客户区。

    在部分多显示器/DPI 组合下，主窗口最小化再恢复后，WebView2 的
    WinForms 宿主会保留相对最小化坐标的偏移（实测整块被移到屏幕外），
    主窗口只剩 #0b0e14 背景色，而 WebView2 进程仍然存活。这里按客户区
    重新摆放宿主窗口，不依赖 WinForms 是否重新触发布局。
    """
    try:
        import ctypes
        from ctypes import wintypes
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        host = _webview_host_child(hwnd)
        if not host:
            return
        rc = wintypes.RECT()
        user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClientRect.restype = wintypes.BOOL
        if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
            return
        cw, ch = int(rc.right), int(rc.bottom)
        if cw <= 0 or ch <= 0:
            return
        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user32.ClientToScreen.restype = wintypes.BOOL
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        hr = wintypes.RECT()
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        if not user32.GetWindowRect(host, ctypes.byref(hr)):
            return
        if (hr.left, hr.top, hr.right - hr.left, hr.bottom - hr.top) == (
                int(pt.x), int(pt.y), cw, ch):
            return
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        user32.SetWindowPos.restype = wintypes.BOOL
        SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW, SWP_ASYNCWINDOWPOS = (
            0x0004, 0x0010, 0x0040, 0x4000)
        user32.SetWindowPos(host, None, 0, 0, cw, ch,
                            SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW |
                            SWP_ASYNCWINDOWPOS)
    except Exception:
        pass


def activate_existing_window(hwnd):
    """尝试显示/聚焦已有主窗口；窗口已挂起或激活失败时返回 False。"""
    if not hwnd:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        if not _window_is_responsive(hwnd):
            return False
        SW_SHOWNORMAL, SW_RESTORE = 1, 9
        HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
        SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW = 0x0002, 0x0001, 0x0040
        _no_move_size = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW

        if not user32.IsWindowVisible(hwnd):
            # 隐藏到托盘时窗口会被淡到 alpha=0；直接 ShowWindow 会“显示”成
            # 一个全透明窗口。重新打开启动器（单实例唤回）时先把 alpha 复位。
            try:
                _set_window_alpha(hwnd, 255)
                _clear_layered(hwnd)
            except Exception:
                pass
            user32.ShowWindow(hwnd, SW_SHOWNORMAL)
        elif user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, _no_move_size)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, _no_move_size)

        brought = False
        try:
            brought = bool(user32.SetForegroundWindow(hwnd))
        except Exception:
            brought = False
        if not brought:
            try:
                user32.FlashWindow(hwnd, True)
            except Exception:
                pass
        _repair_webview_layout(hwnd)
        return True
    except Exception:
        return False

def check_single_instance():
    """已有可响应的主窗口时请求它恢复托盘/窗口并退出本进程；挂起窗口返回 False。"""
    hwnd = _find_main_hwnd()
    if hwnd:
        _request_show_existing()
        return bool(activate_existing_window(hwnd))
    return False

def _win32_hwnd(window):
    """内部win32hwnd相关处理。"""
    try:
        import ctypes
        native = getattr(window, "native", None)
        handle = getattr(native, "Handle", None)
        if handle is not None:
            try:
                return int(handle.ToInt64())
            except Exception:
                return int(handle.ToInt32())
        return int(_find_main_hwnd())
    except Exception:
        return 0

_faust_wndproc = None
_faust_enum_proc = None
_faust_subclass_hwnds = set()
_system_shutdown_requested = False

# 拖动窗口时用的 SetWindowPos 标志:
#   SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE 保持尺寸/层级/焦点不变;
#   SWP_ASYNCWINDOWPOS 让请求直接投递给窗口线程就返回 —— 拖动期间每帧都会
#   调一次 move_window, 不带它的话每次都要等 UI 线程把当前帧渲染完, 窗口就
#   会跟不上鼠标(停顿/回跳)。
_DRAG_SWP_FLAGS = 0x0001 | 0x0004 | 0x0010 | 0x4000

def _disable_system_drag(window):
    """内部禁用systemdrag。"""
    global _faust_wndproc, _faust_enum_proc, _faust_subclass_hwnds
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = _win32_hwnd(window)
        if not hwnd:
            return
        GWL_STYLE = -16
        WS_CAPTION = 0x00C00000
        WS_THICKFRAME = 0x00040000
        WS_MINIMIZEBOX = 0x00020000
        WS_MAXIMIZEBOX = 0x00010000
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_STYLE)
        style &= ~(WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX)
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_STYLE, style)
        SWP_FRAMECHANGED = 0x0020
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOZORDER = 0x0004
        ctypes.windll.user32.SetWindowPos(
            hwnd, None, 0, 0, 0, 0,
            SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER)
        WM_NCHITTEST = 0x0084
        WM_NCLBUTTONDOWN = 0x00A1
        WM_NCLBUTTONDBLCLK = 0x00A3
        WM_SYSCOMMAND = 0x0112
        WM_QUERYENDSESSION = 0x0011
        WM_ENDSESSION = 0x0016
        SC_MOVE = 0xF010
        HTCLIENT = 1
        SUBCLASSID = 0xFA01
        SUBCLASSPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, ctypes.c_uint,
            wintypes.WPARAM, wintypes.LPARAM,
            ctypes.c_size_t, ctypes.c_size_t)

        subclass_proc = ctypes.windll.comctl32.DefSubclassProc
        subclass_proc.argtypes = [wintypes.HWND, ctypes.c_uint,
                                   wintypes.WPARAM, wintypes.LPARAM]
        subclass_proc.restype = ctypes.c_ssize_t

        def _proc(hwnd, msg, wParam, lParam, uIdSubclass, dwRefData):
            """内部proc相关处理。"""
            global _system_shutdown_requested
            if msg == WM_QUERYENDSESSION:
                _system_shutdown_requested = True
                return 1
            if msg == WM_ENDSESSION and wParam:
                _system_shutdown_requested = True
                threading.Thread(target=_terminate_now, daemon=True).start()
                return 0
            if msg == WM_NCHITTEST:
                return HTCLIENT
            if msg in (WM_NCLBUTTONDOWN, WM_NCLBUTTONDBLCLK):
                return 0
            if msg == WM_SYSCOMMAND and (int(wParam) & 0xFFF0) == SC_MOVE:
                return 0
            result = subclass_proc(hwnd, msg, wParam, lParam)
            # 最小化再恢复后 WinForms 可能把 WebView2 宿主留在屏幕外，导致整窗
            # 只剩 #0b0e14 背景。每次恢复正常尺寸（非最小化）后兜底校正一次。
            if msg == 0x0005 and int(wParam) != 1:  # WM_SIZE, SIZE_MINIMIZED=1
                _repair_webview_layout(hwnd)
            return result

        _faust_wndproc = SUBCLASSPROC(_proc)
        set_subclass = ctypes.windll.comctl32.SetWindowSubclass
        set_subclass.argtypes = [wintypes.HWND, SUBCLASSPROC,
                                  ctypes.c_size_t, ctypes.c_size_t]
        set_subclass.restype = wintypes.BOOL
        set_subclass(hwnd, _faust_wndproc, SUBCLASSID, 0)
        _faust_subclass_hwnds.add(hwnd)
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_child(child_hwnd, _lparam):
            """内部enumchild相关处理。"""
            try:
                set_subclass(child_hwnd, _faust_wndproc, SUBCLASSID, 0)
                _faust_subclass_hwnds.add(child_hwnd)
            except Exception:
                pass
            return True

        _faust_enum_proc = enum_proc(_enum_child)
        ctypes.windll.user32.EnumChildWindows(hwnd, _faust_enum_proc, 0)
    except Exception:
        pass

_layered_ready = set()

def _ensure_layered(hwnd):
    """内部确保layered。"""
    if hwnd in _layered_ready:
        return True
    try:
        import ctypes
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x80000
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
        _layered_ready.add(hwnd)
        return True
    except Exception:
        return False

def _clear_layered(hwnd):
    """内部清空layered。"""
    try:
        import ctypes
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x80000
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if style & WS_EX_LAYERED:
            ctypes.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE, style & ~WS_EX_LAYERED)
            _layered_ready.discard(hwnd)
            SWP_FRAMECHANGED, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER = 0x20, 2, 1, 4
            ctypes.windll.user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0,
                SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER)
    except Exception:
        pass

def _set_window_alpha(hwnd, alpha):
    """内部设置窗口透明度。"""
    try:
        import ctypes
        LWA_ALPHA = 0x2
        ctypes.windll.user32.SetLayeredWindowAttributes(
            hwnd, 0, max(0, min(255, int(alpha))), LWA_ALPHA)
    except Exception:
        pass

def _win32_show_window_impl(window, show=True):
    """内部win32show窗口impl相关处理。"""
    try:
        import ctypes
        hwnd = _win32_hwnd(window)
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 1 if show else 0)
            if show:
                _repair_webview_layout(hwnd)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False

def _plain_show_window(window, show: bool = True) -> None:
    """显示/隐藏主窗口：只 ShowWindow，不触碰 WS_EX_LAYERED / alpha 淡入淡出。

    WebView2 的顶层窗口不支持可靠的分层窗口与 alpha 淡入：部分显卡/显存状态
    下会出现整窗黑屏，停在 alpha=0 时则表现为「卡死但无响应」。因此主窗口
    一律直接 show/hide，背景色 (#0b0e14) 已能遮住加载白闪。
    """

    try:
        hwnd = _win32_hwnd(window)
        if hwnd:
            _clear_layered(hwnd)
    except Exception:
        pass
    _win32_show_window_impl(window, show)

def _patch_network_timeouts():
    """内部patchnetworktimeouts相关处理。"""
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass
    try:
        import requests
        if getattr(requests, "_faust_web_patched", False):
            return
        _orig_get = requests.get
        _orig_post = requests.post

        def _get(url, *args, **kwargs):
            """内部获取相关操作。"""
            kwargs.setdefault("timeout", (5, 15))
            return _orig_get(url, *args, **kwargs)

        def _post(url, *args, **kwargs):
            """内部投递相关操作。"""
            kwargs.setdefault("timeout", (5, 15))
            return _orig_post(url, *args, **kwargs)

        requests.get = _get
        requests.post = _post
        requests._faust_web_patched = True # type: ignore
    except Exception:
        pass

def _patch_tk_dialogs(push_event):
    """内部patchtkdialogs相关处理。"""
    try:
        import tkinter.messagebox as mb
    except Exception:
        return

    _DEFAULTS = {
        "showinfo": True, "showwarning": True, "showerror": True,
        "askyesno": False, "askokcancel": False, "askretrycancel": False,
        "askquestion": "no", "askyesnocancel": "no",
    }
    for _kind, _default in _DEFAULTS.items():
        def _make_handler(kind, default):
            """内部生成handler。"""
            def _handler(*args, **kwargs):
                """内部handler相关处理。"""
                title = args[0] if len(args) > 0 else kwargs.get("title", "提示")
                message = args[1] if len(args) > 1 else kwargs.get("message", "")
                try:
                    push_event("dialog", {
                        "kind": kind, "title": str(title), "message": str(message),
                    })
                except Exception:
                    pass
                return default
            return _handler
        setattr(mb, _kind, _make_handler(_kind, _default))

    try:
        import tkinter.simpledialog as sd
        sd.askstring = lambda *a, **k: None
        sd.askinteger = lambda *a, **k: None
        sd.askfloat = lambda *a, **k: None
    except Exception:
        pass

from functions.pages.download.headless_gui import (
    _VarHook, _RootShim, HeadlessDownloadGUI,
)


SKIN_SETTING_KEY = "skin"
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

_BG_POOL_MAX = 12
_BG_POOL_MAX_SIDE = 1600
_BG_POOL_JPEG_Q = 78

_LAST_BG_PATH: dict = {}

def _skins_root():
    """内置皮肤目录 (打包后是 ``exe/_internal/web/app_skins``)。"""
    try:
        from functions.base.ui.skin_store import builtin_root
        return builtin_root()
    except Exception:
        from functions.base.common.path_utils import get_web_root
        return get_web_root("app_skins")

def _skin_dir(skin_id):
    """皮肤目录: 内置目录与"下载皮肤"目录合并查找 (后者优先)。"""
    sid = str(skin_id or "").strip()
    if not sid or sid in (".", "..") or os.path.basename(sid) != sid:
        return ""
    try:
        from functions.base.ui.skin_store import local_skin_dir
        return local_skin_dir(sid)
    except Exception:
        pass
    d = os.path.join(_skins_root(), sid)
    return d if os.path.isdir(d) else ""

def _active_skin_id():
    """内部active皮肤id相关处理。"""
    try:
        from functions.base.config.settings_manager import get_settings_manager
        sid = str(get_settings_manager().get_setting(SKIN_SETTING_KEY) or "").strip()
    except Exception:
        return ""
    if not sid:
        return ""
    try:
        from functions.base.player_core.user_system import load_user, _value as _user_value
        meta = _skin_meta(sid)
        unlock = meta.get("unlock") if isinstance(meta.get("unlock"), dict) else {"type": "free"}
        assert unlock is not None
        if str(unlock.get("type") or "free").lower() == "free":
            return sid
        if sid in set(_user_value(load_user(), "unlocked_skins", [])): # type: ignore
            return sid
        print(f"[Skin] {sid} 尚未解锁, 本次回退默认皮肤")
        return ""
    except Exception:
        return sid

def _file_uri(path, max_side=1600, quality=82):
    """内部文件uri相关处理。"""
    try:
        from PIL import Image
        if not path or not os.path.isfile(path):
            return ""
        if os.path.splitext(path)[1].lower() == ".gif":
            with open(path, "rb") as f:
                return "data:image/gif;base64," + base64.b64encode(f.read()).decode("ascii")
        img = Image.open(path)
        if max_side and max(img.size) > max_side:
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = BytesIO()
        if img.mode in ("RGBA", "LA", "P"):
            img.convert("RGBA").save(buf, "PNG")
            mime = "image/png"
        else:
            img.convert("RGB").save(buf, "JPEG", quality=quality)
            mime = "image/jpeg"
        return "data:" + mime + ";base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""

def _bg_blur_setting():
    """内部bgblursetting相关处理。"""
    try:
        from functions.base.config.settings_manager import get_settings_manager
        return float(get_settings_manager().get_setting("bg_gaussian_blur_factor") or 0.0)
    except Exception:
        return 0.0

def _bg_encode(path, blur=0.0):
    """内部bgencode相关处理。"""
    try:
        from PIL import Image, ImageFilter
        img = Image.open(path).convert("RGB")
        img.thumbnail((_BG_POOL_MAX_SIDE, _BG_POOL_MAX_SIDE), Image.Resampling.LANCZOS)
        if blur > 0:
            img = img.filter(ImageFilter.GaussianBlur(radius=blur))
        buf = BytesIO()
        img.save(buf, "JPEG", quality=_BG_POOL_JPEG_Q)
        return "data:image/jpeg;base64," + base64.b64encode(
            buf.getvalue()).decode("ascii")
    except Exception:
        return ""

def _image_files_in(d):
    """内部图片文件in相关处理。"""
    if not d or not os.path.isdir(d):
        return []
    return [os.path.join(d, n) for n in sorted(os.listdir(d))
            if n.lower().endswith(_IMAGE_EXTS) and os.path.isfile(os.path.join(d, n))]

def _skin_background_dir(skin_id):
    """内部皮肤background目录相关处理。"""
    sd = _skin_dir(skin_id)
    if not sd:
        return ""
    for prefix in (("assets", "launcher"), ("assets", "launcher", "images")):
        d = os.path.join(sd, *prefix, "background")
        if os.path.isdir(d) and _image_files_in(d):
            return d
    return ""

def _default_background_dir():
    """内部defaultbackground目录相关处理。"""
    return os.path.join(_PROJECT_ROOT, "assets", "images", "background")

def _background_files(skin_id=""):
    """内部background文件相关处理。"""
    import random
    d = _skin_background_dir(skin_id)
    files = _image_files_in(d) if d else _image_files_in(_default_background_dir())
    random.shuffle(files)
    return files

def _launcher_asset_file(skin_id, *rel):
    """内部launcherasset文件相关处理。"""
    sd = _skin_dir(skin_id)
    if not sd:
        return ""
    for prefix in (("assets", "launcher"), ("assets", "launcher", "images")):
        p = os.path.join(sd, *prefix, *rel)
        if os.path.isfile(p):
            return p
    return ""

def _web_asset_file(skin_id, *rel):
    """内部Webasset文件相关处理。"""
    sd = _skin_dir(skin_id)
    if sd:
        p = os.path.join(sd, "assets", "web", *rel)
        if os.path.isfile(p):
            return p
    from functions.base.common.path_utils import get_web_root
    cand = get_web_root("app", "assets", *rel)
    if os.path.isfile(cand):
        return cand
    return ""

def _skin_meta(skin_id):
    """皮肤 config.json 内容 (走 skin_store 的扫描缓存, 一次渲染只读一次盘)。"""
    sid = str(skin_id or "").strip()
    try:
        from functions.base.ui.skin_store import local_skin_meta
        meta = local_skin_meta(sid)
        if meta:
            return meta
    except Exception:
        pass
    sd = _skin_dir(sid)
    if not sd:
        return {}
    try:
        p = os.path.join(sd, "config.json")
        if os.path.isfile(p):
            return read_json(p) or {}
    except Exception:
        pass
    return {}

def _skin_profile_file(skin_id):
    """内部皮肤profile文件相关处理。"""
    sd = _skin_dir(skin_id)
    if not sd:
        return ""
    for n in ("profile.png", "profile.jpg", "profile.jpeg", "profile.webp"):
        p = os.path.join(sd, n)
        if os.path.isfile(p):
            return p
    return ""

def _skin_background_dirs(entries):
    """批量统计每个已安装皮肤的背景图数量 ``{皮肤 id: 张数}``。

    玻璃窗列表只显示张数, 没必要把图片列表真的洗牌取出 (``_background_files``
    会随机排序, 每张卡都做一遍纯属浪费)。结果按"目录 + mtime"缓存:
    皮肤包没变动时双击进玻璃窗就是纯内存读取。
    """
    out = {}
    for item in entries or ():
        sid = str(item.get("id") or "")
        if not sid or not item.get("installed"):
            continue
        out[sid] = _skin_bg_count(sid)
    return out

def _skin_bg_count(skin_id):
    """数一个皮肤有几张背景图 (带缓存, 见 :func:`_skin_background_dirs`)。"""
    # 默认皮肤没有皮肤目录, 背景图取自启动器自己的 assets/images/background
    folder = _skin_background_dir(skin_id) if skin_id else _default_background_dir()
    if not folder:
        return 0
    try:
        stamp = os.path.getmtime(folder)
    except OSError:
        return 0
    key = (folder, stamp)
    with _SKIN_BG_LOCK:
        hit = _SKIN_BG_COUNT.get(key)
    if hit is not None:
        return hit
    count = len(_image_files_in(folder))
    with _SKIN_BG_LOCK:
        _SKIN_BG_COUNT[key] = count
    return count

#: 皮肤背景图张数缓存: {(背景目录, mtime): 张数}
_SKIN_BG_COUNT = {}
_SKIN_BG_LOCK = threading.Lock()

def _skin_local_profile_uris(entries):
    """已安装皮肤的封面图 ``{皮肤 id: data-uri}``, 只读本地 ``profile.*``。

    首屏用: PIL 缩一张本地小图是毫秒级, 不进线程池也不会拖慢列表。
    """
    out = {}
    for item in entries or ():
        sid = str(item.get("id") or "")
        if not sid or not item.get("installed"):
            continue
        profile = _skin_profile_file(sid)
        if profile:
            out[sid] = _file_uri(profile, max_side=640, quality=85) or ""
    return out

def _skin_profile_uris(entries, cloud):
    """完整版封面图 ``{皮肤 id: data-uri}``, 并发跑。

    已安装的读本地 ``profile.*``; 其余用云端 ``icon_url`` 现取 (成功后落在
    ``cache/theme_icons``, 下次直接命中磁盘)。远程拉图是秒级操作, 串行时
    光取图就能卡住好几秒, 所以统一扔进线程池, 且只在首屏渲染完之后调用
    (:meth:`AppApi.get_skin_icons`)。
    """
    from functions.base.ui import skin_store
    from concurrent.futures import ThreadPoolExecutor

    out = _skin_local_profile_uris(entries)
    jobs = []
    for item in entries or ():
        sid = str(item.get("id") or "")
        if not sid or out.get(sid):
            continue
        icon_url = str((cloud or {}).get(sid, {}).get("icon_url") or "")
        if not icon_url and item.get("installed"):
            icon_url = str(item.get("icon_url") or "")
        if icon_url:
            jobs.append((sid, icon_url))
    if not jobs:
        return out

    def _one(job):
        """内部单个相关处理。"""
        sid, icon_url = job
        return sid, skin_store.theme_icon_uri(sid, icon_url)

    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        for sid, uri in pool.map(_one, jobs):
            out[sid] = uri or ""
    return out

#: 本地插件/Mod 图标的内存缓存：{(路径, mtime, 大小): data-uri}。
#: 图标按页按需取，缓存命中时不再重复读盘 + 缩放 + base64。
_RES_ICON_CACHE = {}
_RES_ICON_CACHE_LOCK = threading.Lock()

#: 云端资源名 -> 条目 的索引缓存：{kind: ((列表id, 长度), {名字: 条目})}
_CLOUD_RES_INDEX = {}
_CLOUD_RES_INDEX_LOCK = threading.Lock()

#: 云端目录标签样式缓存：{kind: (样式字典, 时间戳)}。
#: 本地资源页首屏只读内存/磁盘缓存，不在扫描本地目录时同步等待网络。
_CATALOG_TAGS_STYLE_CACHE = {}
_CATALOG_TAGS_STYLE_LOCK = threading.Lock()
_CATALOG_TAGS_STYLE_PREFETCH = set()
_CATALOG_TAGS_STYLE_EVENTS = {}
_CATALOG_TAGS_STYLE_TTL = 30.0

#: 卡片图标显示 58px、详情图标 72px；128px 缩略图在 2 倍屏下也够清晰，
#: 而 192px 的 base64 比它大一半以上（48 张图 3.7MB vs 1.9MB）。
_RES_ICON_EDGE = 128
_RES_ICON_DISK_DIR = os.path.join(_PROJECT_ROOT, 'cache', 'res_icons')


def _res_icon_disk_path(src_path, st):
    """缩略图的磁盘缓存路径（含 mtime/size，源图一改就换新文件）。"""
    import hashlib
    tag = hashlib.md5(
        ('%s|%d|%d' % (os.path.abspath(src_path), st.st_mtime_ns, st.st_size)).encode('utf-8', 'replace')
    ).hexdigest()
    return os.path.join(_RES_ICON_DISK_DIR, tag + '.png')


def _resource_icon_path(base_dir, name):
    """解析资源图标路径：Mod 优先 manifest 配置图标，否则根目录 icon.png。"""
    folder = os.path.join(base_dir, name)
    if os.path.basename(os.path.normpath(str(base_dir))) == 'mods':
        try:
            from functions.extension.mod import load_mod_info
            info = load_mod_info(folder)
            if info is not None and info.icon_path is not None:
                return str(info.icon_path)
        except Exception:
            pass
    p = os.path.join(folder, 'icon.png')
    return p if os.path.isfile(p) else None


def _res_icon_uri(base_dir, name):
    """把资源 PNG 图标读成 data-uri（缩略 + 内存缓存 + 磁盘缓存）。

    插件图标常见 474×296 / 512×512 的 PNG，而界面上只显示几十像素；这里统一
    缩到 128px 再 base64。缩略结果按「源图路径+mtime+size」落到 cache/res_icons，
    这样下次启动不必再用 PIL 重新缩放（冷启动从 ~1.4s 降到读小文件）。
    """
    try:
        from functions.base.common import icon_fetch
        for p in [_resource_icon_path(base_dir, name)]:
            if not p or not os.path.isfile(p):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            key = (p, st.st_mtime_ns, st.st_size)
            with _RES_ICON_CACHE_LOCK:
                cached = _RES_ICON_CACHE.get(key)
            if cached is not None:
                return cached

            payload = None
            disk = _res_icon_disk_path(p, st)
            try:
                if os.path.isfile(disk):
                    with open(disk, 'rb') as f:
                        payload = f.read()
            except OSError:
                payload = None

            if not payload:
                with open(p, 'rb') as f:
                    raw = f.read()
                payload = icon_fetch.shrink_image(raw, max_edge=_RES_ICON_EDGE)
                tmp = disk + '.tmp'
                try:
                    os.makedirs(_RES_ICON_DISK_DIR, exist_ok=True)
                    with open(tmp, 'wb') as f:
                        f.write(payload)
                    os.replace(tmp, disk)
                except OSError:
                    pass
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass

            uri = 'data:image/png;base64,' + base64.b64encode(payload).decode('ascii')
            with _RES_ICON_CACHE_LOCK:
                if len(_RES_ICON_CACHE) > 256:
                    _RES_ICON_CACHE.clear()
                _RES_ICON_CACHE[key] = uri
            return uri
    except Exception:
        pass
    return ''


#: 插件重载的任务状态（连续点开关时合并成一轮，避免并发 reload）
_ADDON_RELOAD_STATE = {'running': False, 'pending': False, 'notify': False}
_ADDON_RELOAD_LOCK = threading.Lock()

#: 单插件重载的任务状态：把连续开关合并成一批，逐个只重载受影响的插件。
_ADDON_ONE_RELOAD_STATE = {'running': False, 'names': set(), 'notify': False}
_ADDON_ONE_RELOAD_LOCK = threading.Lock()


def _res_icon_exists(base_dir, name):
    """是否有可用的 PNG 图标文件（只看存在性，不读盘、不缩放）。"""
    p = _resource_icon_path(base_dir, name)
    return bool(p and os.path.isfile(p))


#: 图标预热线程只跑一次
_RES_ICON_PREWARMED = False
_RES_ICON_PREWARM_LOCK = threading.Lock()


def _res_icon_prewarm_async(pairs=None):
    """后台把全部插件/Mod 图标缩略一次并落盘（首次进资源页后触发，只跑一次）。

    这样冷启动只需等当前页那几张图，其余的在后台慢慢备好；下一次启动
    cache/res_icons 全部命中，进资源页不再有缩放开销。``pairs`` 可由
    本次本地扫描直接传入，避免后台再解析一遍 Mod 清单。
    """
    global _RES_ICON_PREWARMED
    with _RES_ICON_PREWARM_LOCK:
        if _RES_ICON_PREWARMED:
            return False
        _RES_ICON_PREWARMED = True
    known_pairs = list(pairs) if pairs is not None else None

    def _work():
        """内部work相关处理。"""
        try:
            # 稍后启动，让当前页按需取图先完成，避免抢占首屏磁盘/CPU。
            time.sleep(0.8)
            icon_pairs = list(known_pairs) if known_pairs is not None else []
            if known_pairs is None:
                for base, kind in (('addons', 'addon'), ('mods', 'mod')):
                    try:
                        names = sorted(os.listdir(base))
                    except OSError:
                        continue
                    for name in names:
                        if _res_icon_exists(base, name):
                            icon_pairs.append((kind, name))
            for i in range(0, len(icon_pairs), 4):
                _res_icon_uris(icon_pairs[i:i + 4])
        except Exception as exc:  # noqa: BLE001 - 预热失败不影响功能
            print("[ResIcon] 图标预热失败: %s" % exc)

    threading.Thread(target=_work, name="faust-res-icon-prewarm", daemon=True).start()
    return True


def _res_icon_uris(pairs):
    """批量取图标：``pairs`` 是 ``[(kind, dir), ...]``，返回 ``{'kind|dir': data-uri}``。

    PIL 缩放是纯 CPU 且会释放 GIL，用线程池并行能把冷启动的图标耗时压到 1/N；
    磁盘缓存命中时更是纯 I/O，并行同样有收益。
    """
    wanted = []
    seen = set()
    for kind, name in pairs or []:
        kind = 'mod' if str(kind) == 'mod' else 'addon'
        name = str(name or '')
        if not name:
            continue
        key = kind + '|' + name
        if key in seen:
            continue
        seen.add(key)
        wanted.append((key, 'addons' if kind == 'addon' else 'mods', name))
    if not wanted:
        return {}

    out = {}

    def _one(entry):
        """内部单个相关处理。"""
        key, base, name = entry
        return key, _res_icon_uri(base, name)

    if len(wanted) == 1:
        key, uri = _one(wanted[0])
        out[key] = uri
        return out

    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(wanted))) as pool:
            for key, uri in pool.map(_one, wanted):
                out[key] = uri
    except Exception:
        for entry in wanted:
            key, uri = _one(entry)
            out[key] = uri
    return out

def _get_project_icon_uri():
    """内部获取project图标uri。"""
    p = _web_asset_file(_active_skin_id(), "icon", "icon.png")
    if p:
        try:
            with open(p, "rb") as f:
                return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
        except Exception:
            pass
    for cand in (
        os.path.join(_PROJECT_ROOT, "assets", "images", "icon", "icon.png"),
        os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "icon", "icon.png"),
    ):
        if os.path.isfile(cand):
            try:
                with open(cand, "rb") as f:
                    return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
            except Exception:
                pass
    return ""


def _default_project_icon_uri():
    """默认皮肤卡片用的**项目原始**图标（独立路线, 不受当前生效皮肤覆盖）。

    皮肤可以在 ``assets/web/icon/icon.png`` 替换启动器图标, 那是「当前生效
    皮肤」的语义; 而皮肤列表里的「默认皮肤」表示"不加载任何皮肤、使用原始
    外观与资源", 所以这里只读项目自己的资源, 不经过 :func:`_web_asset_file`
    的皮肤优先查找 —— 否则当前生效的其他皮肤会把默认皮肤的图标顶掉。
    """
    from functions.base.common.path_utils import get_web_root
    for cand in (
        get_web_root("app", "assets", "icon", "icon.png"),
        os.path.join(_PROJECT_ROOT, "assets", "images", "icon", "icon.png"),
        os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "icon", "icon.png"),
    ):
        if cand and os.path.isfile(cand):
            try:
                with open(cand, "rb") as f:
                    return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
            except Exception:
                pass
    return ""

def _goodbye_to_console():
    """退出时输出 GoodBye 横幅：控制台与日志文件分别在独立 try 中处理，互不拖累。"""
    try:
        from functions.base.logging_tools.terminal_banner import get_banner_with_random_style
        banner = get_banner_with_random_style('GoodBye')
    except Exception:
        banner = 'GoodBye'

    # 先写日志文件：异常或后续进程终止都不能让横幅从日志里丢失。
    try:
        from functions.base.logging_tools import log_manager
        for line in banner.split('\n'):
            log_manager.write_line(line)
        log_manager.flush()
    except Exception:
        pass

    # 控制台那份只写原始流（打包为无控制台 exe 时 sys.__stdout__ 为 None，
    # 退回被加固过的底层输出流），绝不走 console_log 包装，避免重复镜像日志。
    try:
        out = sys.__stdout__
        if out is None:
            stream = sys.stdout
            out = getattr(stream, "_raw", stream)
        if out is not None:
            out.write('\n\n' + banner + '\n')
            out.flush()
    except Exception:
        pass

_ADDON_HANDOFF = {"manager": None}
"""真正退出时要交接给独立宿主进程的插件管理器（由 run_web_ui 塞进来）。"""

_RUNTIME = {
    "window": None,
    "core": None,
    "tray": None,
    "win32_show": None,
    "headless": False,
    # 用户明确选择「关闭程序」时置位：即使游戏在跑，_terminate_now 也不再转无头。
    "force_exit": False,
    # 退出流程只允许跑一次，避免托盘/关闭事件重复触发时互相踩。
    "terminating": False,
    # webview 的消息循环结束（webview.start 返回）后置位：此后剩余窗口
    # 即使还可见也不会再处理消息，必须当成僵尸窗口处理。
    "gui_stopped": False,
}
"""启动器运行期对象。无头模式要靠它重新找回窗口/托盘，而不是重建进程。"""

_UI_THREAD = {"ident": None}
"""pywebview 窗口消息循环所在线程的 ``threading.get_ident()``。

winforms 后端的 ``closing`` 事件是同步执行的，回调就跑在这个线程上；在
这里调用 ``evaluate_js`` 或长时间 ``sleep`` 会把全部窗口一起卡死，所以
凡是可能落到这个线程上的操作都要先转到后台线程。
"""

_HEADLESS_POLL = 2.0
"""无头模式下检查游戏进程的间隔（秒）。"""


def _remember_ui_thread(*_unused, **_kwargs):
    """记录 pywebview 的 UI 线程（由 ``before_show`` 在窗口创建时回调）。"""

    _UI_THREAD["ident"] = threading.get_ident() # type: ignore


def _is_ui_thread() -> bool:
    """当前线程是不是 pywebview 的窗口消息循环线程。

    Returns:
        bool: True 表示正跑在 UI 线程上，任何阻塞调用都必须先转后台。
    """

    ident = _UI_THREAD.get("ident")
    return ident is not None and threading.get_ident() == ident


def _show_request_path() -> str:
    """「请把已有启动器唤回前台」的请求文件路径。"""

    folder = os.path.join(_PROJECT_ROOT, "cache")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "launcher.show")


def _request_show_existing() -> bool:
    """给已经在跑的启动器留一个唤回请求（无头模式下它靠这个恢复托盘/窗口）。"""

    try:
        with open(_show_request_path(), "w", encoding="utf-8") as handle:
            handle.write(str(int(time.time())))
        return True
    except OSError:
        return False


def _hide_main_window() -> None:
    """把主窗口隐藏；窗口对象保留，后续可以直接 Show。"""

    window = _RUNTIME.get("window")
    if window is None:
        return
    try:
        _plain_show_window(window, False)
    except Exception:
        pass


def _show_main_window() -> None:
    """把主窗口重新显示出来（直接 show，复位分层状态）。"""

    window = _RUNTIME.get("window")
    if window is None:
        return
    try:
        _plain_show_window(window, True)
    except Exception:
        pass


def _hide_process_windows() -> None:
    """把本进程所有顶层窗口异步隐藏，用于消息循环已经结束的收尾阶段。

    消息循环结束后 ``ShowWindow`` 会因为等不到窗口线程而阻塞，所以这里只用
    投递消息就返回的 ``ShowWindowAsync``。留着不隐藏的窗口既不能重绘也不会
    响应鼠标，Windows 会把它标成「未响应」——正是工作台窗口看起来卡死的样子。
    """

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        SW_HIDE = 0
        pid = os.getpid()
        keep = 0
        try:
            keep = int(_win32_hwnd(_RUNTIME.get("window")))
        except Exception:
            keep = 0
        found = []

        enum_proc_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindowAsync.restype = wintypes.BOOL
        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL

        def _visit(hwnd, _lparam):
            """收集属于当前进程的顶层窗口。"""
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and int(hwnd) != keep:
                found.append(hwnd)
            return True

        callback = enum_proc_type(_visit)
        user32.EnumWindows(callback, 0)
        for hwnd in found:
            user32.ShowWindowAsync(hwnd, SW_HIDE)
    except Exception:
        pass


_JS_QUEUE = {"queue": None}
_JS_QUEUE_LOCK = threading.Lock()
_JS_QUEUE_MAX = 512
#: 单条 evaluate_js 最长等待 (秒)。超时则丢弃该任务、继续下一条，
#: 避免单个卡死的脚本把整条推送队列冻住。
_JS_TASK_TIMEOUT = 12.0
#: 评估 JS 泵超时日志的节流，避免持续卡死时刷屏。
_JS_LAST_TIMEOUT_TS = {"value": 0.0}


def _js_queue():
    """取得（必要时创建）单线程 JS 推送队列。"""

    with _JS_QUEUE_LOCK:
        queue_obj = _JS_QUEUE["queue"]
        if queue_obj is None:
            import queue as _queue
            queue_obj = _queue.Queue(maxsize=_JS_QUEUE_MAX)
            _JS_QUEUE["queue"] = queue_obj # type: ignore
            threading.Thread(target=_js_pump, args=(queue_obj,),
                             name="faust-js-push", daemon=True).start()
        return queue_obj


def _js_pump(queue_obj) -> None:
    """在唯一一个后台线程里执行排队中的 JS 推送。

    每个任务都在独立线程里跑，泵等它完成最多 ``_JS_TASK_TIMEOUT`` 秒：
    正常任务完成后立即取下一个（保持严格串行与顺序）；卡死的任务超时后
    被放弃（其线程作为守护线程留在后台），泵继续处理后续任务，不会让
    整条推送队列冻住，也不会让主界面因 WebView2 卡死而整体卡死。
    """

    import time as _time

    while True:
        task = queue_obj.get()
        done = threading.Event()

        def _run(task=task, done=done) -> None:
            try:
                task()
            except BaseException:  # noqa: BLE001 - 推送失败不应中断泵线程
                pass
            finally:
                done.set()

        runner = threading.Thread(target=_run, name="faust-js-task", daemon=True)
        runner.start()

        if not done.wait(_JS_TASK_TIMEOUT):
            now = _time.time()
            if now - _JS_LAST_TIMEOUT_TS["value"] > 60.0:
                _JS_LAST_TIMEOUT_TS["value"] = now
                try:
                    if sys.__stderr__ is not None:
                        sys.__stderr__.write(
                            "[JS] 推送任务超时，已继续执行下一个任务\n")
                except Exception:
                    pass


def _defer_js(task) -> None:
    """把一次 JS 推送排到后台线程；队列满时直接丢弃。

    Args:
        task: 无参可调用对象；通常是一次 ``window.evaluate_js``。
    """

    try:
        _js_queue().put_nowait(task)
    except Exception:
        pass


def _push_js_to(win, code, quiet: bool = True) -> None:
    """把一段脚本排进 JS 队列，在独立线程里推给指定窗口。

    Args:
        win: pywebview 窗口；None 时静默跳过。
        code: 要执行的 JavaScript。
        quiet: 失败时是否写 stderr（不能用 print，会触发日志钩子递归）。
    """

    if win is None:
        return

    def _run() -> None:
        """真正的推送动作。"""
        try:
            win.evaluate_js(code)
        except Exception as exc:  # noqa: BLE001 - 页面未就绪属于正常情况
            if not quiet:
                try:
                    if sys.__stderr__ is not None:
                        sys.__stderr__.write(f"执行JS代码失败: {exc}\n")
                except Exception:
                    pass

    _defer_js(_run)


def _stop_tray() -> None:
    """移除托盘图标（无头模式要求“看起来就是没了”）。"""

    tray = _RUNTIME.get("tray")
    _RUNTIME["tray"] = None
    if tray is not None:
        try:
            tray.stop()
        except Exception:
            pass


def _start_tray_for_runtime():
    """按当前运行期对象重新创建托盘（无头唤回时用）。"""

    if _RUNTIME.get("tray") is not None:
        return _RUNTIME.get("tray")
    core = _RUNTIME.get("core")
    window = _RUNTIME.get("window")
    if core is None or window is None:
        return None
    show = _RUNTIME.get("win32_show")
    if show is None:
        show = lambda value=True: _win32_show_window_impl(window, value)
    try:
        tray = _start_tray(core, window, show)
    except Exception as exc:  # noqa: BLE001
        print(f"[Headless] 恢复托盘失败: {type(exc).__name__}: {exc}")
        return None
    _RUNTIME["tray"] = tray
    return tray


def _should_headless() -> bool:
    """当前这次退出是否应该转成无头：只由「游戏是否在跑」决定。

    关机/注销不算：那种情况必须真的退出，否则会卡住系统关机流程。
    """

    if _is_system_shutting_down():
        return False
    try:
        from functions.extension.addon import addon_host

        return bool(addon_host.game_running())
    except Exception:
        return False


def _enter_headless() -> bool:
    """进入无头：隐藏窗口、移除托盘、进程与插件原样保留。

    调用方在判断阶段之后、真正隐藏窗口之前可能隔了一小段时间，游戏完全可能
    在这期间退出。这里再确认一次：游戏已经不在运行就不要进无头，返回 False
    让调用方继续正常退出，避免留下一个没有游戏可等的无头进程。

    Returns:
        bool: True 表示已经进入无头；False 表示游戏已退出，无需保活。
    """

    if _RUNTIME.get("headless"):
        return True
    if not _should_headless():
        return False
    _RUNTIME["headless"] = True
    _hide_main_window()
    if _RUNTIME.get("gui_stopped"):
        # 消息循环已经结束：剩下的工作台等窗口再也收不到消息，留着只会
        # 变成一块「未响应」的僵尸窗口。异步隐藏，绝不阻塞。
        _hide_process_windows()
    _stop_tray()
    print("[Headless] 游戏运行中，启动器进入无头模式。")
    alive = any(
        thread.name == "faust-headless-watch" and thread.is_alive()
        for thread in threading.enumerate())
    if not alive:
        threading.Thread(target=_watch_game_headless, daemon=True,
                         name="faust-headless-watch").start()
    return True



def _main_window_visible() -> bool:
    """主窗口当前是否可见（用于判断无头期间用户是否已经重新打开了界面）。"""

    try:
        import ctypes

        hwnd = _find_main_hwnd()
        return bool(hwnd and ctypes.windll.user32.IsWindowVisible(hwnd))
    except Exception:
        return False


def _watch_game_headless() -> None:
    """无头期间盯游戏进程：游戏退出且仍是无头，就安全结束进程。"""

    try:
        from functions.extension.addon import addon_host
    except Exception:
        return
    while True:
        if not _RUNTIME.get("headless"):
            return
        # 先检查再等待：进入无头的那一刻游戏可能刚好退出，没必要多等一个轮询周期。
        if not addon_host.game_running():
            # 用户可能刚好在这个空档重开了启动器（窗口已被单实例逻辑显示出来）：
            # 那就别退出，恢复托盘继续用。
            if _main_window_visible():
                _restore_from_headless()
                return
            _exit_headless()
            return
        time.sleep(_HEADLESS_POLL)


def _unload_addons_for_exit(timeout: float = 6.0) -> None:
    """退出前尽力让插件走一遍 ``on_unload``，但绝不允许它拖住退出。

    Args:
        timeout: 等待插件收尾的最长秒数；超时后照常结束进程。
    """

    manager = _ADDON_HANDOFF.get("manager")
    _ADDON_HANDOFF["manager"] = None
    if manager is None:
        return

    # 先直接释放一次软锁：此时所有插件的钩子配置都还在，不依赖
    # unload_all_addons 的卸载顺序；WarpHook.on_unload 里还会再兜一次。
    soft_host = getattr(manager, "_warphook_host", None)
    if soft_host is not None and hasattr(soft_host, "release_soft_locks"):
        try:
            soft_host.release_soft_locks()
        except Exception:
            pass

    def _unload():
        """在后台线程里执行插件卸载。"""
        try:
            manager.unload_all_addons()
        except Exception as exc:  # noqa: BLE001
            print(f"[Exit] 卸载插件时出错: {type(exc).__name__}: {exc}")

    worker = threading.Thread(target=_unload, name="faust-exit-unload", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        # 典型场景：插件在 on_unload 里对已经结束的 webview 调 hide()/evaluate_js，
        # 那些 Invoke 永远不会被消息循环处理。放弃等待，直接退出。
        print(f"[Exit] 插件卸载超过 {timeout:.0f}s 未完成，跳过收尾直接退出")


def _exit_headless() -> None:
    """游戏已退出、仍处于无头：回收插件并结束进程。"""

    print("[Headless] 游戏已退出，无头进程安全退出")
    try:
        from functions.base.game.game_launcher import GameLauncher
        GameLauncher.cleanup_stale_hook_child(wait_seconds=3.0)
    except Exception as exc:  # noqa: BLE001
        print(f"[Headless] 退出前清理成就子进程失败: {exc}")
    _unload_addons_for_exit()
    _goodbye_to_console()
    os._exit(0)


def _restore_from_headless() -> None:
    """从无头唤回：恢复托盘、显示窗口。"""

    headless = bool(_RUNTIME.get("headless"))
    _RUNTIME["headless"] = False
    if _RUNTIME.get("tray") is None:
        _start_tray_for_runtime()
    _show_main_window()
    if headless:
        print("[Headless] 已唤回界面，托盘已恢复")


def _watch_show_requests() -> None:
    """轮询唤回请求：另一个 exe 实例发现本进程后写文件，这里恢复界面。"""

    path = _show_request_path()
    while True:
        time.sleep(0.4)
        try:
            if not os.path.exists(path):
                continue
            os.remove(path)
        except OSError:
            continue
        # 只有无头模式才需要靠这个请求恢复托盘；普通重复打开由
        # activate_existing_window 直接显示窗口即可。
        if not _RUNTIME.get("headless"):
            continue
        try:
            _restore_from_headless()
        except Exception:
            pass


def _request_exit_or_headless() -> bool:
    """退出前的统一判断：游戏在跑就转无头，否则返回 False 让调用方继续退出。

    Returns:
        bool: True 表示已经转成无头，调用方不要再结束进程。
    """

    # 系统关机/注销必须真的退出，无头进程不能拦着关机流程。
    if _is_system_shutting_down():
        return False
    if _RUNTIME.get("headless"):
        return True
    if not _should_headless():
        return False
    return _enter_headless()


def _handoff_addons():
    """已废弃：插件生命周期跟随无头启动器进程，不再交接给独立宿主。

    保留函数名只是为了兼容旧调用点；真正的续命逻辑是
    :func:`_request_exit_or_headless` 进入的无头模式。
    """
    _ADDON_HANDOFF["manager"] = None


def _should_headless_on_exit() -> bool:
    """结束进程前是否转入无头。

    无头只用于用户没有明确选择退出时保住插件线程；窗口关闭事件里选择
    「关闭程序」会先置位 ``_RUNTIME['force_exit']``，这里消费掉该标记并
    返回 False，让调用方继续真正的退出流程。

    Returns:
        bool: True 表示已经进入无头，调用方不要再结束进程。
    """

    if bool(_RUNTIME.pop("force_exit", False)):
        return False
    return _request_exit_or_headless()


def _terminate_now():
    """结束进程：游戏在跑时默认转无头保活，用户明确关闭时强制退出。

    无头模式是为了留住插件线程，但不能覆盖「退出后操作」设置。用户在
    窗口关闭时选择「关闭程序」后，:data:`_RUNTIME` 里的 ``force_exit``
    会让本函数跳过无头判断，直接走完整退出流程。

    注意：本函数会长时间等待，绝不能在 pywebview 的 UI 线程上跑——那样
    窗口消息循环停摆，主窗口和镜像幻化工作台会一起变成「未响应」。
    """

    if _is_ui_thread():
        threading.Thread(target=_terminate_now, name="faust-terminate",
                         daemon=True).start()
        return
    if _RUNTIME.get("terminating"):
        return
    _RUNTIME["terminating"] = True

    if _should_headless_on_exit():
        # 无头状态下可能从 webview 结束路径走到这里；主线程不能直接返回，
        # 否则进程会自然退出。停在这里等游戏结束或界面被唤回。
        while _RUNTIME.get("headless"):
            if not _should_headless():
                # 游戏已经退出了却没人叫醒无头进程：这里兜底真正退出，
                # 否则会留下一个既没有窗口也不结束的僵尸进程。
                _RUNTIME["headless"] = False
                break
            time.sleep(1.0)
        else:
            _RUNTIME["terminating"] = False
            return
    # 强制退出前先让插件走一遍正常卸载：否则 TerminateProcess 会跳过
    # on_unload，WarpHook 的软锁 guard（主菜单/战斗 BGM）会留在游戏进程里，
    # 直到游戏重启才恢复。卸载带超时，插件卡住也必须让进程退掉。
    _unload_addons_for_exit()
    _handoff_addons()
    _goodbye_to_console()
    try:
        import ctypes
        # 显式声明参数类型：64 位下伪句柄 -1 若按 ctypes 默认的 c_int 传递会
        # 被截断为 0xFFFFFFFF，TerminateProcess 失败后落入 os._exit(0) 的正常
        # 退出路径（DLL detach 实测额外耗时约 2 秒）。
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.TerminateProcess.restype = ctypes.c_int
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), 0)
    except Exception:
        pass
    os._exit(0)


def _is_system_shutting_down():
    """内部判断systemshuttingdown。"""
    if _system_shutdown_requested:
        return True
    try:
        import ctypes
        SM_SHUTTINGDOWN = 0x2000
        return bool(ctypes.windll.user32.GetSystemMetrics(SM_SHUTTINGDOWN))
    except Exception:
        return False

def _fmt_author_links(authors):
    """内部fmtauthorlinks相关处理。"""
    if isinstance(authors, dict):
        return [{'name': str(k), 'url': str(v)} for k, v in authors.items()]
    return []

def _fmt_authors(authors):
    """内部fmtauthors相关处理。"""
    if isinstance(authors, dict):
        return ', '.join(str(k) for k in authors.keys())
    if isinstance(authors, list):
        return ', '.join(str(a) for a in authors)
    if authors is None:
        return ''
    return str(authors)

def _normalize_requires(raw):
    """把清单里的 requires 统一成非空字符串列表（兼容字符串/数组两种写法）。"""
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def _replace_with_retry(src, dst, attempts=6, delay=0.25):
    """在 Windows 上重试目录替换，给插件线程/杀软释放句柄留一点时间。"""
    last = None
    for index in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last = exc
            if getattr(exc, 'winerror', None) not in (5, 32) \
                    and getattr(exc, 'errno', None) not in (13, 32):
                raise
            if index + 1 < attempts:
                time.sleep(delay)
    if last is not None:
        raise last


def _copy_tree_with_retry(src, dst, attempts=8, delay=0.35):
    """把暂存目录复制到安装位置，遇到共享冲突时退避重试。

    安装时直接 ``os.replace`` 目录需要源目录里的每个文件都能被删除/重命名；
    只要杀毒软件、游戏进程或资源管理器短暂持有其中一个句柄，就会抛
    ``WinError 5 拒绝访问``。复制只需要读权限，配合重试能避开绝大多数
    瞬时的占用。失败时由调用方清理半成品目录。

    Args:
        src: 暂存目录（cache 下的解包结果）。
        dst: 安装目录；可以已经存在，会按文件覆盖。
        attempts: 最多尝试次数。
        delay: 每次重试间隔秒数。

    Returns:
        None；失败时抛出最后一次 ``OSError``。
    """

    import shutil

    last = None
    for index in range(max(1, attempts)):
        try:
            shutil.copytree(src, dst, dirs_exist_ok=True)
            return
        except OSError as exc:
            last = exc
            if not _is_sharing_violation(exc):
                raise
            if index + 1 < attempts:
                time.sleep(delay)
    if last is not None:
        raise last


def _is_sharing_violation(exc):
    """Windows 文件被占用/拒绝访问（目录里有打开的文件）。

    Args:
        exc: 捕获到的 ``OSError``。

    Returns:
        True 表示属于“文件正在使用”类错误。
    """
    if getattr(exc, 'winerror', None) in (5, 32):
        return True
    return getattr(exc, 'errno', None) in (13, 32)


def _safe_resource_dir_name(name, kind):
    """校验资源目录名：只挡路径穿越/绝对路径，Mod 不套插件的命名规则。"""
    name = str(name or '')
    if not name or name in ('.', '..') or os.path.isabs(name):
        return False
    if '/' in name or '\\' in name or ':' in name:
        return False
    if kind == 'addon':
        from functions.extension.addon.addon_utils import is_valid_addon_dir_name
        return is_valid_addon_dir_name(name)
    return True


def _find_local_dep(name, kind=None):
    """按清单里的 name（或目录名）找本地已安装的插件/Mod。

    Args:
        name: 依赖项名字。
        kind: 只查 ``'addon'`` / ``'mod'``；None 表示两边都查。

    Returns:
        dict|None: ``{'kind', 'dir', 'info'}``；找不到返回 None。
    """
    want = str(name or '').strip()
    if not want:
        return None
    bases = [('addons', 'addon_info.json', 'addon'),
             ('mods', 'mod_info.json', 'mod')]
    if kind in ('addon', 'mod'):
        bases = [b for b in bases if b[2] == kind]
    for base, info_name, dep_kind in bases:
        root = os.path.abspath(base)
        if not os.path.isdir(root):
            continue
        for folder in sorted(os.listdir(root)):
            folder_path = os.path.join(root, folder)
            if dep_kind == 'mod':
                from functions.extension.mod import load_mod_info
                normalized = load_mod_info(folder_path)
                if normalized is None:
                    continue
                info = normalized.as_dict()
            else:
                info_path = os.path.join(folder_path, info_name)
                if not os.path.isfile(info_path):
                    continue
                try:
                    info = read_json(info_path)
                except Exception:
                    continue
                if not isinstance(info, dict):
                    continue
            if str(info.get('name') or folder).strip() == want or folder == want:
                return {'kind': dep_kind, 'dir': folder, 'info': info}
    return None


class AppApi:

    """AppApi类。"""
    def __init__(self, core, window_ref, *, start_services=True):
        """初始化对象状态。"""
        self.core = core
        self.window_ref = window_ref
        self.ready_callback = None
        self._pipeline_kind = None
        self._window_drag_lock = threading.Lock()
        self._window_drag_origin = None
        self._window_drag_hwnd = 0
        self._notice_lock = threading.Lock()
        self._notice_manager = None
        self._user_sync_started = False
        # 下载抽屉运行中的任务及其下载器，含尚未开始传输的任务。
        self._dl_lock = threading.Lock()
        self._dl_guis = {}
        self._dl_cancelled = set()
        # 依赖详情（含图标 data URI）的内存缓存：详情弹窗反复打开时不必每次
        # 重扫本地清单 / 遍历云端目录 / 读取图标文件。资源变更或云端刷新时清空。
        self._dep_cache = {}
        self._dep_cache_lock = threading.Lock()
        if start_services:
            self._start_user_sync()
            self._bind_skin_events()

    def _bind_skin_events(self):
        """绑定皮肤的后台任务: 云端清单预取 + 当前皮肤的版本补齐。"""
        try:
            from functions.base.ui import skin_store
        except Exception:
            return

        def _changed():
            """内部changed相关处理。"""
            try:
                self._push_event("skin_themes_changed", {})
            except Exception:
                pass

        def _sync_active():
            """预取完清单再核对当前皮肤, 避免重复联网。"""
            try:
                skin_store.prefetch(wait=True)
                self.sync_active_skin()
            except Exception as exc:  # noqa: BLE001 - 后台同步失败不影响启动
                print("[Skin] 当前皮肤同步失败: %s" % exc)

        skin_store.set_change_hook(_changed)
        # 启动时预取一次云端皮肤清单, 之后 get_skins 只读内存 (与插件/Mod 云端资源
        # 缓存同策略, 不会每点一次皮肤就访问一次云端笔记)
        threading.Thread(target=_sync_active, name="faust-skin-sync", daemon=True).start()

    def _start_user_sync(self):
        """后台等待初始化日志检查完成；仅在检测到启动变化时统一上传。"""
        if self._user_sync_started:
            return
        self._user_sync_started = True

        def worker():
            """工作线程相关处理。"""
            try:
                from functions.base.player_core.user_system import (
                    cloud_sync_pending, get_player_manager, mark_cloud_synced,
                    refresh_server_profile, sync_user)
                # 先补拉云端资料（头像/昵称/角色）：server_profile 只在内存里，
                # 重启后为空，不先刷新用户页就只能显示首字母占位头像。
                try:
                    refresh_server_profile()
                except Exception as exc:  # noqa: BLE001 - 资料刷新失败不影响同步
                    print(f"[User] 启动刷新云端资料失败: {type(exc).__name__}")
                manager = get_player_manager()
                # 旧版本升级上来时没有「已上传」标记：本地已有成就/时长/快照
                # 就补一次完整同步，否则这些字段永远留在本地。
                pending_upload = cloud_sync_pending()
                if not manager.wait_startup() and not pending_upload:
                    print("[User] 初始化未发现本地数据变化，不进行上传")
                    return
                if pending_upload:
                    print("[User] 尚未完整上传过，需要上传用户数据")
                else:
                    print("[User] 启动器初始化检测到启动变化，开始统一上传")
                result = sync_user(self.core.settings_manager)
                if result.get("ok"):
                    mark_cloud_synced()
                else:
                    print(f"[User] 启动同步未完成: {result.get('error', '云端不可用')}")
            except Exception as exc:
                print(f"[User] 启动同步失败: {type(exc).__name__}: {exc}")
        threading.Thread(target=worker, name="faust-user-sync", daemon=True).start()

    def set_window_opacity(self, alpha):
        """设置窗口opacity。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is not None:
                hwnd = _win32_hwnd(win)
                if hwnd:
                    _ensure_layered(hwnd)
                    _set_window_alpha(hwnd, alpha)
        except Exception:
            pass
        return True

    def ui_ready(self):
        """界面ready相关处理。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is not None:
                if self.ready_callback is not None:
                    self.ready_callback()
                def _later():
                    """内部later相关处理。"""
                    try:
                        time.sleep(0.5)
                        _disable_system_drag(win)
                    except Exception:
                        pass
                threading.Thread(target=_later, daemon=True).start()
        except Exception:
            pass
        return True

    def minimize_window(self):
        """minimize窗口相关处理。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is not None:
                import ctypes
                hwnd = _win32_hwnd(win)
                if hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 6)
        except Exception:
            pass
        return True

    def begin_move_window(self, mouse_x, mouse_y):
        """记下拖动起点: 鼠标屏幕坐标 + 窗口左上角。

        顺带把 hwnd 缓存到 ``_window_drag_hwnd``: 拖动期间 JS 每帧都会调
        `move_window`, 而 ``_win32_hwnd`` 在拿不到 ``window.native`` 时会退化成
        ``FindWindowW`` 全窗口搜索, 每帧搜一次就是白烧时间。
        """
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is not None:
                import ctypes
                import ctypes.wintypes as _wt
                hwnd = _win32_hwnd(win)
                if hwnd:
                    r = _wt.RECT()
                    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
                    with self._window_drag_lock:
                        self._window_drag_hwnd = hwnd
                        self._window_drag_origin = (
                            float(mouse_x), float(mouse_y), r.left, r.top)
        except Exception:
            pass
        return True

    def move_window(self, mouse_x, mouse_y):
        """把窗口移到「拖动起点 + 鼠标位移」的位置。

        这是拖动期间调用频率最高的接口 (每一帧一次), 而 pywebview 每收到
        一次 JS 调用都会新起一个线程执行 (``webview/util.py`` 的
        ``Thread(target=_call)``), 所以这里只做两件事: 算坐标、投递请求。
        标志位里带 ``SWP_ASYNCWINDOWPOS`` (见 :data:`_DRAG_SWP_FLAGS`),
        保证不会被 UI 线程的渲染阻塞。
        """
        try:
            with self._window_drag_lock:
                origin = self._window_drag_origin
                hwnd = self._window_drag_hwnd
            if hwnd and origin is not None:
                import ctypes
                start_x, start_y, window_x, window_y = origin
                x = window_x + round(float(mouse_x) - start_x)
                y = window_y + round(float(mouse_y) - start_y)
                ctypes.windll.user32.SetWindowPos(
                    hwnd, None, x, y, 0, 0, _DRAG_SWP_FLAGS)
        except Exception:
            pass
        return True

    def end_move_window(self):
        """endmove窗口相关处理。"""
        with self._window_drag_lock:
            self._window_drag_origin = None
            self._window_drag_hwnd = 0
        return True

    def close_window(self):
        """关闭窗口。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is not None:
                import ctypes
                hwnd = _win32_hwnd(win)
                if hwnd:
                    ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
        except Exception:
            pass
        return True

    def get_bootstrap(self):
        """获取bootstrap。"""
        from functions.base.config.settings_manager import get_settings_manager
        sm = get_settings_manager()
        features = [
            {"name": "📁 游戏目录", "desc": "打开边狱巴士安装目录", "image": "game_directory.png"},
            {"name": "🔄 零协会", "desc": "前往零协会汉化组主页", "image": "zeroasso.png"},
            {"name": "📝 维基", "desc": "边狱巴士灰机 Wiki", "image": "wiki.png"},
            {"name": "📖 N网", "desc": "下载边狱巴士 Mod", "image": "nexus.png"},
            {"name": "📦 GitHub", "desc": "查看本项目源码", "image": "github.png"},
        ]
        for f in features:
            f["image_uri"] = _feature_image_uri(f.get("image", ""))
        tools = [
            { "id": 'custom_translation', "name": '🔧 自定义汉化', "desc": '可视化编辑 lang 下任意 JSON 文本\n一键编辑替换汉化文本\n自动记录差异性文本，汉化更新也不丢失修改内容！', "image": "custom_translation.png" },
            {"id": "font", "name": "📝 字体修改", "desc": "选择字体替换汉化包字体", "image": "font.png"},
            { "id": 'gradient', "name": '💻 渐变文本处理器', "desc": '生成 Unity 富文本渐变色代码', "image": "gradient.png" },
            { "id": 'folder_link', "name": '📂 文件夹超链接', "desc": '创建符号链接, 转移C盘资源文件', "image": "folder_link.png" },
            { "id": 'nyos', "name": '📖 今日指令', "desc": '获取食指的最新指令\n仅供娱乐，请勿上升到指令成瘾。', "image": "nyos.png" },
            { "id": 'yisang_workflow', "name": '🧩 创意工坊', "desc": '打包 carra2 / rebank\n包装与发布 Mod / 插件', "image": "extension_tools.png" },
            { "id": 'cdn', "name": '🚀 零协会CDN优选', "desc": '自动选择最优质的CDN\n优化游戏资源下载和服务器连接', "image": "cdn.png" },
        ]
        for t in tools:
            t["image_uri"] = _tool_image_uri(t.get("image", ""))
        icon_uri = _get_project_icon_uri()
        try:
            from functions.base.steam.steam_locator import resolve_game_dir as _rgd
            _boot_game_path_ok = bool(_rgd(str(sm.get_setting("game_path") or "")))
        except Exception as _e:
            print(f"[Settings] 启动时校验游戏路径失败(按有效处理, 不锁界面): {_e}")
            _boot_game_path_ok = True
        return {
            "version": str(sm.get_setting("version_info")),
            "game_path": str(sm.get_setting("game_path") or ""),
            "game_path_ok": _boot_game_path_ok,
            "bg_color": str(sm.get_setting("bg_color") or "#181818"),
            "features": features,
            "tools": tools,
            "settings_schema": sm.get_all_settings(),
            "is_frozen": bool(getattr(sys, "frozen", False)),
            "project_root": _PROJECT_ROOT,
            "icon_uri": icon_uri,
            "active_skin": _active_skin_id(),
        }

    def get_user_info(self):
        """获取用户信息。"""
        from functions.base.player_core.user_system import get_user_info
        return get_user_info(self.core.settings_manager)

    def get_player_overview(self):
        """读取当前账号的官方玩家数据快照（只读，不触发联网）。"""
        try:
            from functions.base.player_core.player_view import (
                attach_item_icons, get_player_overview as read_player_overview)
            
            data = read_player_overview()
            # 物品图片随资源包放在项目根 assets/images/items，不入代码仓库。
            candidates = (
                os.path.join(_PROJECT_ROOT, "assets", "images", "items"),
                os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "items"),
            )
            art_dir = next((p for p in candidates if os.path.isdir(p)),
                           candidates[0])
            
            # 打包后 index.html 在 _internal/web/app，而资源在 exe 同级的
            # assets/；按页面到资源目录的真实相对路径生成 URL，开发/打包通用。
            prefix = "../../assets/images/items/"

            try:
                html_dir = os.path.dirname(_resolve_html_path())
                rel = os.path.relpath(art_dir, html_dir).replace("\\", "/")
                prefix = rel.rstrip("/") + "/"
            except Exception:  # noqa: BLE001
                pass
            result = attach_item_icons(data, art_dir, prefix)

            if isinstance(result, dict):
                result = dict(result)
                items = []
                for item in result.get("items") or []: # type: ignore
                    if not isinstance(item, dict):
                        continue
                    row = dict(item)
                    rel = str(row.get("icon") or "").replace("\\", "/")
                    name = os.path.basename(rel)
                    uri = (_item_icon_data_uri(os.path.join(art_dir, name))
                           if name else "")
                    
                    if not uri:
                        continue
                    
                    row["icon"] = uri
                    items.append(row)
                    
                result["items"] = items # type: ignore
                result["resource_icons"] = { # type: ignore
                    "lunacy": _item_icon_data_uri(os.path.join(art_dir, "3.png")),
                    "modules": _item_icon_data_uri(os.path.join(art_dir, "11.png")),
                }
            return result
        
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "available": False, "enabled": True,
                    "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _avatar_data_uri(got):
        """内部avatar数据uri相关处理。"""
        if not got:
            return ""
        raw, mime = got
        return "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")

    def get_user_avatar(self, url):
        """只读取 AppData 里的本地头像；首次无缓存时立即返回空串。"""
        from functions.base.player_core import user_api
        return self._avatar_data_uri(user_api.load_avatar_local(str(url or "").strip()))

    def refresh_user_avatar(self, url):
        """后台条件检查远端更新并落盘，返回更新后或保留的本地 data-uri。"""
        from functions.base.player_core import user_api
        return self._avatar_data_uri(user_api.check_avatar_update(str(url or "").strip()))

    def sync_user(self):
        """先强制刷新本地玩家数据，再执行云端上传同步。"""
        from functions.base.player_core.user_system import (
            get_player_manager, sync_user)
        try:
            get_player_manager().refresh_now()
        except Exception as exc:  # noqa: BLE001 - 刷新失败不阻断云端同步
            print(f"[User] 同步前刷新玩家数据失败，已跳过: {type(exc).__name__}")
        return sync_user(self.core.settings_manager)

    def login_user(self, user_id):
        """login用户相关处理。"""
        from functions.base.player_core.user_system import login_user
        return login_user(user_id, self.core.settings_manager)

    def verify_skin_unlock(self, skin_id):
        """verify皮肤unlock相关处理。"""
        from functions.base.player_core.user_system import verify_skin
        return verify_skin(skin_id)

    def unlock_skin(self, skin_id):
        """unlock皮肤相关处理。"""
        from functions.base.player_core.user_system import unlock_skin
        return unlock_skin(skin_id, self.core.settings_manager)

    def cloud_sync_achievements(self):
        """cloud（同步）achievements相关处理。"""
        try:
            from functions.base.player_core.user_system import sync_achievements, sync_playtime
            result = sync_achievements(pull=True)
            play = {}
            try:
                play = sync_playtime(overwrite=True)
            except Exception as exc:  # noqa: BLE001
                play = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            pull = result.get("pull") or {}
            push = result.get("push") or {}
            return {
                "ok": bool(result.get("ok")),
                "pull_ok": bool(pull.get("ok")),
                "pull_count": int(pull.get("count") or 0),
                "local_before": int(pull.get("local_before") or 0),
                "local_added": int(pull.get("added") or 0),
                "push_ok": bool(push.get("ok")),
                "push_method": str(push.get("method") or ""),
                "push_count": int(push.get("count") or 0),
                "local_count": int(result.get("local_count") or 0),
                "playtime_ok": bool(play.get("ok")),
                "playtime_hours": float(play.get("hours") or 0),
                "error": str(push.get("error") or pull.get("error") or ""),
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def get_achievements(self):
        from functions.launcher.achievements import get_achievements
        return get_achievements()

    def get_backgrounds(self):
        """随机返回一张背景图。

        2026-11-28 修正: 旧实现先 append 上一张再 shuffle，会把它重新打乱到
        首位，等于"避免重复"失效；现在直接从打乱后的列表里剔除上一张。
        """
        uris = []
        try:
            blur = _bg_blur_setting()
            paths = _background_files(_active_skin_id())
            last = _LAST_BG_PATH.get("path")
            if last and len(paths) > 1:
                paths = [p for p in paths if p != last]
            for path in paths:
                u = _bg_encode(path, blur)
                if u:
                    uris.append(u)
                    _LAST_BG_PATH["path"] = path
                    break
        except Exception:
            pass
        return uris

    def get_background_pool(self):
        """获取backgroundpool。"""
        out = []
        total = 0
        try:
            blur = _bg_blur_setting()
            paths = _background_files(_active_skin_id())
            total = len(paths)
            for path in paths[:_BG_POOL_MAX]:
                u = _bg_encode(path, blur)
                if u:
                    out.append(u)
        except Exception:
            pass
        return {"backgrounds": out, "total": total, "truncated": total > _BG_POOL_MAX}

    def get_skins(self):
        """皮肤列表: 本地已安装的 + 云端清单里尚未下载的。

        展示字段 (名字/简介/作者/主题色/解锁条件) 全部来自云端清单;
        未安装的条目只有云端封面图和简介, 点选时才去下载 (见 :meth:`prepare_skin`)。

        首屏要快: 只算本地小图 (已有缓存), 云端封面图先给空, 由前端随后调
        :meth:`_push_skin_icons` —— 远程拉图是秒级的, 混进来整个列表就卡住。
        """
        from functions.base.ui import skin_store
        from functions.base.player_core.user_system import load_user, _value as _user_value

        user_data = load_user()
        unlocked = set(_user_value(user_data, "unlocked_skins", [])) # type: ignore
        entries = skin_store.entry_list()
        bg_files = _skin_background_dirs(entries)
        icons = _skin_local_profile_uris(entries)
        skins = [{
            "id": "",
            "name": "默认皮肤",
            "builtin": True,
            "description": "不加载任何皮肤, 使用启动器原始外观与资源",
            "authors": {},
            "theme_color": "",
            "unlock": {"type": "free", "description": "默认皮肤永久可用"},
            "unlocked": True,
            "installed": True,
            "profile_uri": _default_project_icon_uri(),
            "background_count": _skin_bg_count(""),
        }]

        for item in entries:
            sid = str(item.get("id") or "")
            if not sid:
                continue
            unlock = item.get("unlock") if isinstance(item.get("unlock"), dict) else {"type": "free"}
            is_free = str(unlock.get("type") or "free").lower() == "free"
            installed = bool(item.get("installed"))
            skins.append({
                "id": sid,
                "name": str(item.get("name") or sid),
                "builtin": False,
                "description": str(item.get("description") or ""),
                "authors": item.get("authors") or {},
                "theme_color": str(item.get("theme_color") or ""),
                "unlock": unlock,
                "unlocked": bool(is_free or sid in unlocked),
                "installed": installed,
                "cloud": bool(item.get("cloud")),
                "publishable": bool(item.get("publishable")),
                "version": str(item.get("version") or ""),
                "cloud_version": str(item.get("cloud_version") or ""),
                "needs_install": bool(item.get("needs_install")),
                "needs_update": bool(item.get("needs_update")),
                "profile_uri": icons.get(sid, ""),
                "icon_url": str(item.get("icon_url") or ""),
                "background_count": bg_files.get(sid, 0) if installed else 0,
            })
        themes = skin_store.cloud_themes()
        return {
            "skins": skins,
            "active": _active_skin_id(),
            "cloud_error": str(themes.get("error") or ""),
        }

    def get_skin_icons(self):
        """补齐皮肤卡片的封面图: ``{皮肤 id: data-uri}``, 并发取云端 ``icon_url``。

        列表先用本地图撑住首屏, 这个桥调用在页面渲染之后才发起, 取完由前端
        原地换图 —— 用户看到的是"卡片先出现、封面稍后到", 而不是整页空等。
        """
        from functions.base.ui import skin_store

        entries = skin_store.entry_list()
        cloud = skin_store.cloud_theme_map()
        return _skin_profile_uris(entries, cloud)

    def _skin_pusher(self, skin_id, download_id=''):
        """给手动皮肤下载的进度事件附上皮肤 ID 和本次请求 ID。"""
        def _push(payload):
            self._push_event(str(payload.get('event') or 'progress'), {
                **payload, 'download_kind': 'skin', 'skin_id': skin_id,
                'download_id': str(download_id or ''),
            })
        return _push

    def prepare_skin(self, skin_id="", download_id=""):
        """确保皮肤已在本地: 版本不一致或未安装时下载并解压。

        下载动作会阻塞当前桥调用, 进度按下载抽屉的事件格式推给前端。
        """
        from functions.base.ui import skin_store

        sid = str(skin_id or "").strip()
        if not sid:
            return {"ok": True, "active": "", "installed": True, "downloaded": False}
        result = skin_store.ensure_skin_installed(sid, progress=self._skin_pusher(sid, download_id))
        if result.get("ok"):
            _LAST_BG_PATH.pop("path", None)
        return result

    def install_skin(self, skin_id="", download_id=""):
        """强制重新下载并覆盖安装皮肤 (``needs_update`` 的手动入口)。"""
        from functions.base.ui import skin_store

        sid = str(skin_id or "").strip()
        if not sid:
            return {"ok": False, "error": "缺少皮肤 id"}
        theme = skin_store.cloud_theme(sid, wait=True)
        if not theme:
            return {"ok": False, "error": "云端没有该皮肤的信息"}
        if not theme.get("url"):
            return {"ok": False, "error": "云端没有该皮肤的下载地址"}
        result = skin_store._install_from_cloud(sid, theme, self._skin_pusher(sid, download_id))
        if result.get("ok"):
            _LAST_BG_PATH.pop("path", None)
        return result

    def sync_active_skin(self):
        """启动时把"当前启用的皮肤"补齐到云端版本, 结果推给前端。

        以前只有在玻璃窗里点卡片才会检查, 于是设置里留着某款皮肤、本地包
        却被删掉或版本落后时, 启动器会一直用着旧外观或裸奔。这里在后台线程
        里跑 (联网 + 下载不挡启动), 需要下载时走下载抽屉那套事件。

        解锁与否在这里不判: 用户当初能切过去就已经验过了。

        设置里没有皮肤 = 用户就想用默认外观 (不套第三方皮肤), 这里什么都不做,
        直接放行。
        """
        from functions.base.ui import skin_store

        sid = str(_active_skin_id() or "").strip()
        if not sid:
            return {"ok": True, "skin_id": "", "downloaded": False}
        theme = skin_store.cloud_theme(sid) or {}
        if not theme:
            return {"ok": False, "skin_id": sid, "error": "云端没有该皮肤的信息"}
        if not theme.get("url"):
            return {"ok": False, "skin_id": sid, "error": "云端没有该皮肤的下载地址"}
        item = skin_store.local_skins().get(sid) or {}
        needs_work = not item or not skin_store.same_version(
            item.get("version"), theme.get("version"))
        if needs_work:
            print("[Skin] %s 需要补齐: 本地 %s -> 云端 %s" % (
                sid, item.get("version") or "未安装", theme.get("version") or "未知"))
        result = skin_store.ensure_skin_installed(sid, progress=self._skin_pusher(sid))
        if result.get("ok"):
            _LAST_BG_PATH.pop("path", None)
            self._push_event("skin_assets_changed", {"skin_id": sid})
        return result

    def get_skin_backgrounds(self, skin_id=""):
        """获取皮肤backgrounds。"""
        sid = str(skin_id or "").strip()
        if sid and not _skin_dir(sid):
            return {"error": "皮肤不存在: " + sid, "backgrounds": []}
        out = []
        for p in _background_files(sid):
            u = _file_uri(p, max_side=1600, quality=82)
            if u:
                out.append({"name": os.path.basename(p), "uri": u})
        return {"backgrounds": out}

    def get_skin_css(self, skin_id=""):
        """获取皮肤样式。"""
        sd = _skin_dir(str(skin_id or "").strip())
        if not sd:
            return ""
        for rel in (("css", "style.css"), ("css", "skin.css")):
            p = os.path.join(sd, *rel)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        return f.read()
                except Exception:
                    return ""
        return ""

    def get_active_skin_css(self):
        """获取active皮肤样式。"""
        try:
            return self.get_skin_css(_active_skin_id())
        except Exception:
            return ""

    def set_active_skin(self, skin_id=""):
        """切换皮肤: 先确认已安装 (必要时走云端下载), 再查解锁并落盘。"""
        sid = str(skin_id or "").strip()
        if sid:
            prepared = self.prepare_skin(sid)
            if not prepared.get("ok"):
                return {
                    "error": str(prepared.get("error") or "皮肤准备失败"),
                    "skin_id": sid,
                    "need_download": True,
                }
        if sid:
            from functions.base.player_core.user_system import load_user, _value as _user_value
            meta = _skin_meta(sid)
            unlock = meta.get("unlock") if isinstance(meta.get("unlock"), dict) else {"type": "free"}
            unlocked = sid in set(_user_value(load_user(), "unlocked_skins", [])) # type: ignore
            assert unlock is not None
            if str(unlock.get("type") or "free").lower() != "free" and not unlocked:
                return {"error": "该皮肤尚未解锁", "locked": True, "skin_id": sid}
        try:
            sm = self.core.settings_manager
            if SKIN_SETTING_KEY not in sm.settings:
                sm.settings[SKIN_SETTING_KEY] = {
                    "name": "启动器皮肤",
                    "type": "string",
                    "default": "",
                    "value": "",
                    "description": "当前启用的启动器皮肤, 只能在\"玻璃窗\"页面切换",
                }
            if not sm.set_setting(SKIN_SETTING_KEY, sid):
                sm.settings[SKIN_SETTING_KEY]["value"] = sid
            sm.save_settings()
        except Exception as e:
            return {"error": str(e)}
        return {"ok": True, "active": sid}

    def get_characters(self):
        """获取characters。"""
        items = []
        try:
            from PIL import Image
            for root in (
                os.path.join(_PROJECT_ROOT, "assets", "images", "character"),
                os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "character"),
            ):
                if not os.path.isdir(root):
                    continue
                for name in sorted(os.listdir(root)):
                    if not name.lower().endswith((".png", ".jpg", ".jpeg")):
                        continue
                    try:
                        img = Image.open(os.path.join(root, name))
                        img.thumbnail((800, 800), Image.Resampling.LANCZOS)
                        img = img.convert("RGBA")
                        try:
                            bbox = img.split()[3].getbbox()
                            if bbox and bbox != (0, 0, img.width, img.height):
                                img = img.crop(bbox)
                        except Exception:
                            pass
                        buf = BytesIO()
                        img.save(buf, "PNG")
                        items.append({
                            "name": name,
                            "uri": "data:image/png;base64," + base64.b64encode(
                                buf.getvalue()).decode("ascii"),
                        })
                    except Exception:
                        continue
                break
        except Exception:
            pass
        return items

    def get_character_greetings(self):
        """获取charactergreetings。"""
        try:
            for root in (
                os.path.join(_PROJECT_ROOT, "config"),
                os.path.join(_PROJECT_ROOT, "_internal", "config"),
            ):
                p = os.path.join(root, "character_greetings.json")
                if os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        return json.load(f)
        except Exception as e:
            print(f"读取角色问候语失败: {e}")
        return {}

    def get_loading_texts(self):
        """获取主页随机提示文本 (config/loadingText.json)。"""
        try:
            for root in (
                os.path.join(_PROJECT_ROOT, "config"),
                os.path.join(_PROJECT_ROOT, "_internal", "config"),
            ):
                p = os.path.join(root, "loadingText.json")
                if os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    texts = data.get("loadingTexts") if isinstance(data, dict) else None
                    if isinstance(texts, list):
                        return [t for t in texts if isinstance(t, str) and t.strip()]
                    return []
        except Exception as e:
            print(f"读取主页提示文本失败: {e}")
        return []

    def get_terminal(self):
        """获取terminal。"""
        with _log_lock:
            return list(_log_lines)

    def clear_terminal(self):
        """清空terminal。"""
        with _log_lock:
            _log_lines.clear()
        return True

    def report_js_error(self, tag='', message='', source=''):
        """记录前端 JS 错误 (bootstrap 通过 error/unhandledrejection 上报)。"""
        try:
            text = (f"[JS error] tag={str(tag)!r} source={str(source)!r}\n"
                    f"    msg={str(message)!r}")
            print(text)
        except Exception:
            pass
        return True

    def get_setting(self, key):
        """获取setting。"""
        return self.core.settings_manager.get_setting(key)

    def _notify_path_synced(self):
        """内部通知路径synced。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is not None:
                # 走队列: 直接 evaluate_js 可能在 UI 线程上执行后永久等信号量
                # (pywebview 没有超时), 导致整个进程卡死。
                _push_js_to(win, "window.__onPathSynced()")
        except Exception as e:
            print(f"通知前端同步游戏路径失败: {e}")

    def get_pending_steam_path(self):
        """获取pendingSteam路径。"""
        from functions.base.steam.steam_locator import GAME_EXE, resolve_game_dir
        path = str(getattr(self.core, "pending_steam_path", "") or "")
        return {
            "checked": bool(getattr(self.core, "_steam_path_checked", False)),
            "path": path,
            "path_ok": bool(resolve_game_dir(path)),
            "game_exe": GAME_EXE,
        }

    def confirm_steam_game_path(self, accept):
        """confirmSteam游戏路径相关处理。"""
        path = str(getattr(self.core, "pending_steam_path", "") or "").strip()
        if not accept:
            self.core.pending_steam_path = ""
            print("[Settings] 用户否认了自动检测到的游戏路径, 等待手动选择")
            return {"ok": True, "accepted": False, "path": ""}
        if not path:
            return {"ok": False, "error": "empty", "path": ""}
        result = self.apply_game_path(path)
        if result.get("ok"):
            return result
        from functions.base.steam.steam_locator import find_steam_game_path, normalize_game_path
        fresh = find_steam_game_path() or ""
        if fresh and os.path.normcase(normalize_game_path(fresh)) != os.path.normcase(
                normalize_game_path(path)):
            print(f"[Settings] 确认 {path} 失败({result.get('error')}), 现场检测到 {fresh}, 再试一次")
            retry = self.apply_game_path(fresh)
            if retry.get("ok"):
                return retry
        print(f"[Settings] 确认自动检测到的路径失败: error={result.get('error')} "
              f"path={result.get('path')!r} reason={result.get('reason')}")
        return result

    def apply_game_path(self, path):
        """应用游戏路径。"""
        from functions.base.steam.steam_locator import (
            GAME_EXE, normalize_game_path, resolve_game_dir_ex,
        )
        raw = str(path or "").strip()
        if not raw:
            print("[Settings] 游戏路径为空, 拒绝写入")
            return {"ok": False, "error": "empty", "path": ""}
        norm = normalize_game_path(raw)
        picked, reason = resolve_game_dir_ex(norm)
        if not picked:
            exe_file = os.path.join(norm, GAME_EXE)
            print(f"[Settings] 路径校验失败: path={norm!r} 是目录={os.path.isdir(norm)} "
                  f"exe存在={os.path.isfile(exe_file)} reason={reason}")
            if reason == "not_dir":
                print(f"[Settings] 游戏路径不存在: {norm}")
                return {"ok": False, "error": "not_found", "path": norm, "reason": reason}
        if not picked:
            print(f"[Settings] 目录下没有 {GAME_EXE}, 拒绝写入: {norm} (reason={reason})")
            return {"ok": False, "error": reason or "no_exe", "path": norm,
                    "game_exe": GAME_EXE, "reason": reason}
        auto_fixed = os.path.normcase(picked) != os.path.normcase(norm)
        game_path = picked
        if not self.core.settings_manager.commit_changes({"game_path": game_path}):
            return {"ok": False, "error": "save_failed", "path": game_path}
        self.core.pending_steam_path = ""
        try:
            page = self.core.page_loader.get_page("settings")
            if page:
                page.refresh_all_displays()
        except Exception:
            pass
        self._notify_path_synced()
        print(f"[Settings] 游戏路径已写入: {game_path} (LimbusCompany.exe: 有)"
              + (f" [自动下探一层: {norm} -> {game_path}]" if auto_fixed else ""))
        return {"ok": True, "path": game_path, "has_exe": True,
                "auto_fixed": auto_fixed}

    def get_translate_source_name(self):
        """获取翻译来源名称。"""
        try:
            from functions.web_update.translation_source import get_translate_source_name
            return get_translate_source_name()
        except Exception as e:
            print(f"读取汉化源名称失败: {e}")
            return ""

    def _apply_steam_binding(self, enabled):
        """设置项变化时同步 Steam 启动项：开启 -> 关 Steam / 写入 / 开 Steam；
        关闭 -> 还原成绑定前的启动项。会强杀 Steam，所以丢到后台线程做。"""

        def worker():
            """工作线程相关处理。"""
            try:
                from functions.base.steam import steam_binding
                result = steam_binding.apply(bool(enabled))
                if result.get("ok"):
                    print(f"[SteamBinding] {result.get('message') or '已同步 Steam 启动项'}")
                else:
                    print(f"[SteamBinding] 同步失败: {result.get('error')}")
            except Exception as exc:  # noqa: BLE001
                print(f"[SteamBinding] 同步异常: {exc}")

        threading.Thread(target=worker, daemon=True, name="steam-binding").start()

    def _sync_steam_binding_setting(self, key, value):
        """设置变更后的 Steam 绑定副作用；只处理该键。

        使用设置总入口的生效值而不是调用方传入的值：该设置项已下线，
        旧接口即使再传 True，也只会按 False 同步（清除绑定）。
        """
        try:
            from functions.base.startup.launcher_mode import STEAM_BINDING_KEY
        except Exception:
            return False
        if str(key) != str(STEAM_BINDING_KEY):
            return False
        # 用设置总入口的“生效值”而不是调用方传进来的值：该设置项已下线，
        # 旧界面/老接口即使再传 True，也只会按 False 同步（即清除绑定）。
        effective = self.core.settings_manager.get_setting(STEAM_BINDING_KEY)
        self._apply_steam_binding(bool(effective))
        return True

    def set_setting(self, key, value):
        """写一个设置项并处理昵称同步、Steam 绑定等副作用。"""
        if not self.core.settings_manager.commit_changes({key: value}):
            return {"ok": False, "error": "设置保存失败，请检查配置文件是否可写。"}
        if str(key) == "user_name":
            self._push_user_name()
        self._sync_steam_binding_setting(key, value)
        return True

    def save_settings(self, changes: dict):
        """批量写设置并落盘，同时处理昵称同步、Steam 绑定等副作用。"""
        changes = changes or {}
        if changes and not self.core.settings_manager.commit_changes(changes):
            return {"ok": False, "error": "设置保存失败，请检查配置文件是否可写。"}
        if "user_name" in changes:
            self._push_user_name()
        for key, value in changes.items():
            self._sync_steam_binding_setting(key, value)
        return True

    def sync_steam_launch_options(self):
        """把「高级启动项」设置写进 Steam 的 LaunchOptions。

        前端在开关或参数变化后调用。真正写入走 Steam 的完整流程（关 Steam →
        写 localconfig.vdf → 重启 Steam），所以本方法可能耗时十几秒；pywebview
        的 API 调用本身跑在后台线程，不会卡住界面。

        Returns:
            dict: ``ok`` / ``changed`` / ``value`` / ``message`` / ``error``。
        """

        try:
            from functions.base.steam import steam_game_args
            result = steam_game_args.sync_from_settings(self.core.settings_manager)
            if result.get("ok"):
                print(f"[SteamOptions] {result.get('message') or '已同步 Steam 高级启动项'}")
            else:
                print(f"[SteamOptions] 同步失败: {result.get('error')}")
            return result
        except Exception as exc:  # noqa: BLE001
            print(f"[SteamOptions] 同步异常: {type(exc).__name__}: {exc}")
            return {"ok": False, "error": str(exc)}

    def _push_user_name(self):
        """内部推送用户名称。"""
        name = str(self.core.settings_manager.get_setting("user_name") or "").strip()
        print(f"[User] 设置项昵称已更新, 后台同步到服务端: {name}")
        def worker():
            """工作线程相关处理。"""
            try:
                from functions.base.player_core.user_system import push_name
                result = push_name(name, self.core.settings_manager)
                if not result.get("ok"):
                    print(f"[User] 昵称上传未完成: {result.get('error', '云端不可用')}")
            except Exception as exc:
                print(f"[User] 昵称上传失败: {exc}")
        threading.Thread(target=worker, name="faust-user-name", daemon=True).start()

    def pick_folder(self):
        """pickfolder相关处理。"""
        import tkinter as tk
        from tkinter import filedialog
        try:
            root = tk.Tk()
            root.withdraw()
            path = filedialog.askdirectory(title="选择文件夹", parent=root)
            root.destroy()
            return path or ""
        except Exception as e:
            print(f"选择文件夹失败: {e}")
            return ""

    def open_url(self, url):
        """打开链接。"""
        import webbrowser
        try:
            webbrowser.open(url)
        except Exception as e:
            print(f"打开链接失败: {e}")
        return True

    def _require_game_path(self):
        """内部require游戏路径相关处理。"""
        from functions.base.steam.steam_locator import resolve_game_dir, find_steam_game_path
        try:
            cur = self.core.settings_manager.get_setting("game_path") or ""
        except Exception:
            cur = ""
        if resolve_game_dir(cur):
            return None
        print(f"[Settings] 游戏路径无效, 拒绝执行该功能: {cur or '(未设置)'}")
        try:
            fresh = find_steam_game_path() or ""
            print(f"[Settings] 重新检测 Steam 路径: {fresh or '(没找到)'}")
            self.core._ask_web_game_path(fresh, force=True)
        except Exception as e:
            print(f"[Settings] 重新推送游戏路径确认窗口失败: {e}")
        return {"ok": False, "error": "no_game_path", "path": cur}

    def _prepare_pipeline(self):
        """内部准备pipeline。"""
        blocked = self._require_game_path()
        if blocked:
            return blocked
        from functions.pages.app import page_loader as _pl
        if getattr(_pl, "downloading", False):
            print("[Startup] 已有流程在进行, 拒绝新的流程请求")
            return {"ok": False, "error": "busy",
                    "message": "已有更新流程正在进行, 请稍候或先中止它"}
        _pl.clear_cancel()
        return None

    def launch_game(self):
        """启动游戏。"""
        blocked = self._prepare_pipeline()
        if blocked:
            return blocked
        self._pipeline_kind = 'launch'
        def _run():
            """内部执行相关操作。"""
            from functions.pages.app.page_loader import download_and_launch
            obj = type("WebAppShim", (), {"root": None, "core": self.core, "resource_api": self})()
            try:
                download_and_launch(obj=obj, need_run_game=True)
                _monitor_game_process(self.window_ref)
            except Exception as e:
                print(f"启动游戏失败: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def update_translation(self):
        """更新翻译。"""
        blocked = self._prepare_pipeline()
        if blocked:
            return blocked
        self._pipeline_kind = 'translate'
        from threading import Event as _Event
        done = _Event()
        def _run():
            """内部执行相关操作。"""
            from functions.pages.app.page_loader import download_and_launch
            try:
                download_and_launch(obj=None, need_run_game=False, manual=True)
            except Exception as e:
                print(f"更新汉化失败: {e}")
            finally:
                done.set()
        threading.Thread(target=_run, daemon=True).start()
        done.wait()
        return {"ok": True}

    def abort_pipeline(self):
        """abortpipeline相关处理。"""
        try:
            from functions.pages.app import page_loader as _pl
            _pl.request_cancel()
            running = bool(getattr(_pl, "downloading", False))
            print(f"[Startup] 收到中止请求 (后端流程运行中={running})")
            return {"ok": True, "running": running}
        except Exception as e:
            print(f"[Startup] 中止请求失败: {e}")
            return {"ok": False, "error": str(e)}

    def kill_game(self):
        """kill游戏相关处理。"""
        try:
            pids = _game_process_pids()
            if not pids:
                _update_game_state(False, _any_game_process_running())
                return {"ok": True, "game_alive": False, "already_exited": True}

            print(f"[Game] 正在关闭 LimbusCompany.exe (PID: {pids})")
            for pid in pids:
                _terminate_pid(pid)

            deadline = time.time() + 5.0
            while time.time() < deadline:
                if not _game_process_pids():
                    break
                time.sleep(0.25)

            if _game_process_pids():
                print("[Game] 关闭失败: LimbusCompany.exe 仍在运行 (可能以管理员权限启动)")
                _update_game_state(True, True)
                return {"ok": False, "game_alive": True,
                        "error": "无法关闭游戏 (进程可能以管理员权限运行, 请手动关闭)"}

            print("[Game] 已关闭 LimbusCompany.exe")
            _update_game_state(False, _any_game_process_running())
            return {"ok": True, "game_alive": False}
        except Exception as e:
            print(f"[Game] 关闭游戏失败: {e}")
            alive = _game_process_running()
            _update_game_state(alive, _any_game_process_running())
            return {"ok": False, "game_alive": alive, "error": str(e)}

    def get_launch_state(self):
        """获取launch状态。"""
        try:
            from functions.pages.app import page_loader as _pl
            return {
                "running": bool(getattr(_pl, "downloading", False)),
                "cancelling": bool(_pl.is_cancel_requested()),
                "game_alive": bool(_game_state["alive"]),
                "game_busy": bool(_game_state["busy"]),
                "kind": getattr(self, "_pipeline_kind", None),
            }
        except Exception as e:
            return {"running": False, "cancelling": False,
                    "game_alive": bool(_game_state["alive"]),
                    "game_busy": bool(_game_state["busy"]),
                    "kind": None, "error": str(e)}

    def open_feature(self, name):
        """打开feature。"""
        self.core.open_feature({"name": name})
        return True

    def open_website(self):
        """打开website。"""
        self.core.open_website()
        return True

    def open_tool(self, tool_id):
        """打开tool。"""
        if tool_id == "nyos":
            from functions.pages.tools.nyos_prescript import open_prescript_window
            open_prescript_window()
        elif tool_id == "mod_manager":
            self.core.open_mod_manager()
        elif tool_id == "custom_translation":
            self.core.open_custom_translation_tool()
        elif tool_id == "folder_link":
            self._open_folder_link()
        elif tool_id == "yisang_workflow":
            self.core.open_yisang_workflow()
        elif tool_id == "font":
            print("字体修改工具将在后续版本接入 Web UI")
        elif tool_id == "auto_translate":
            print("自动汉化工具将在后续版本接入 Web UI")
        elif tool_id == "gradient":
            print("渐变文本处理器将在后续版本接入 Web UI")
        elif tool_id == "cdn":
            from functions.pages.tools.cdn_optimizer_window import open_cdn_optimizer_window

            open_cdn_optimizer_window()
        else:
            print(f"未知工具: {tool_id}")
        return True

    def _bind_cdn_optimizer(self):
        """把 CDN 优选服务事件转发到前端 window.__onEvent。"""
        from functions.web_tool.cdn_optimizer import set_cdn_event_listener

        set_cdn_event_listener(self._on_cdn_optimizer_event)

    def _on_cdn_optimizer_event(self, event, payload):
        """统一把 CDN 优选状态、进度与日志推送给前端。"""
        self._push_event(event, payload)

    def get_cdn_config(self):
        """前端接口：获取 CDN 优选配置与 cfst 就绪状态。"""
        from functions.web_tool.cdn_optimizer import get_cdn_config

        return get_cdn_config()

    def get_cdn_status(self):
        """前端接口：获取 CDN 优选任务状态、结果、日志与 hosts 信息。"""
        self._bind_cdn_optimizer()
        from functions.web_tool.cdn_optimizer import get_cdn_status

        return get_cdn_status()

    def get_cdn_logs(self):
        """前端接口：获取当前 CDN 优选日志列表。"""
        from functions.web_tool.cdn_optimizer import get_cdn_logs

        return get_cdn_logs()

    def start_cdn_optimization(self, mode="full"):
        """前端接口：后台启动 CDN 优选（full/quick/cf/cfront）。"""
        self._bind_cdn_optimizer()
        from functions.web_tool.cdn_optimizer import start_cdn_optimization

        return start_cdn_optimization(mode)

    def cancel_cdn_optimization(self):
        """前端接口：取消正在运行的 CDN 优选任务。"""
        from functions.web_tool.cdn_optimizer import cancel_cdn_optimization

        return cancel_cdn_optimization()

    def apply_cdn_hosts(self, cf_ip=None, cloudfront_results=None):
        """前端接口：把最近一次或显式传入的优选结果写入 hosts。"""
        from functions.web_tool.cdn_optimizer import apply_cdn_hosts

        return apply_cdn_hosts(cf_ip, cloudfront_results)

    def restore_cdn_hosts(self):
        """前端接口：从备份还原 hosts 文件。"""
        from functions.web_tool.cdn_optimizer import restore_cdn_hosts

        return restore_cdn_hosts()

    def get_cdn_hosts(self):
        """前端接口：查看当前 hosts 受管条目与备份状态。"""
        from functions.web_tool.cdn_optimizer import get_cdn_hosts

        return get_cdn_hosts()

    def get_contributors(self):
        """获取contributors。"""
        import os
        data = {'program': {'title': '关于 Faust Launcher', 'version': '', 'description': ''}, 'contributors': []}
        try:
            for root in (
                os.path.join(_PROJECT_ROOT, "config", "contributors.json"),
                os.path.join(_PROJECT_ROOT, "_internal", "config", "contributors.json"),
            ):
                if os.path.isfile(root):
                    data = read_json(root)
                    break
        except Exception as e:
            print(f"读取贡献者配置失败: {e}")
        try:
            from functions.base.config.settings_manager import get_settings_manager
            data.setdefault('program', {})
            data['program']['version'] = str(get_settings_manager().get_setting('version_info') or '')
        except Exception:
            pass
        for c in data.get('contributors', []):
            icon = c.get('icon', '')
            if icon:
                for base in (
                    os.path.join(_PROJECT_ROOT, "assets", "images", "contributor"),
                    os.path.join(_PROJECT_ROOT, "_internal", "assets", "images", "contributor"),
                ):
                    p = os.path.join(base, icon)
                    if os.path.isfile(p):
                        try:
                            with open(p, 'rb') as f:
                                b64 = base64.b64encode(f.read()).decode('ascii')
                            ext = os.path.splitext(p)[1].lower()
                            mime = 'image/png' if ext == '.png' else 'image/jpeg'
                            c['icon_uri'] = 'data:' + mime + ';base64,' + b64
                        except Exception:
                            pass
                        break
            c.pop('icon', None)
        return data

    def get_sound(self, kind):
        """获取音效。"""
        try:
            if kind == 'welcome':
                from functions.base.config.settings_manager import get_settings_manager
                p = str(get_settings_manager().get_setting("welcome_sound") or '')
            else:
                p = 'assets/voices/click.wav'
            if not p or not os.path.isfile(p):
                return ''
            with open(p, 'rb') as f:
                b64 = base64.b64encode(f.read()).decode('ascii')
            ext = os.path.splitext(p)[1].lower()
            mime = 'audio/wav' if ext == '.wav' else ('audio/mpeg' if ext in ('.mp3',) else 'audio/ogg')
            return 'data:' + mime + ';base64,' + b64
        except Exception:
            return ''

    def open_mod_item_dir(self, kind, name):
        """打开Mod条目目录。"""
        import os
        try:
            base = 'addons' if kind == 'addon' else 'mods'
            d = os.path.abspath(os.path.join(base, str(name)))
            if not os.path.isdir(d):
                return {'error': f'目录不存在: {d}'}
            os.startfile(d)
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def run_addon_entry(self, name):
        """执行插件注册的独立运行入口（资源页卡片上的 ▶ 按钮）。

        只有插件在 ``scr.py`` 里调用过 ``register_run_func`` 才能命中；
        具体执行放在后台线程，点击后立即返回，避免打开 Tk 面板时卡住界面。

        Args:
            name: 插件目录名。

        Returns:
            dict: ``{'ok': bool, 'error'?: str}``。
        """
        try:
            am = getattr(self.core, 'addon_manager', None)
            if am is None or not hasattr(am, 'run_addon_entry'):
                return {'ok': False, 'error': '插件管理器尚未就绪'}
            return am.run_addon_entry(str(name))
        except Exception as e:
            return {'ok': False, 'error': f'{type(e).__name__}: {e}'}

    @staticmethod
    def _cloud_cache_stamp():
        """云端目录缓存指纹，云端刷新后让本地列表缓存自动失效。"""
        try:
            from functions.pages.app import page_loader as _pl
            cache = _pl._cloud_sync_cache
            items_stamp = []
            for kind in ('addon', 'mod'):
                value = cache.get(kind)
                if isinstance(value, (list, tuple)):
                    items_stamp.append((kind, id(value), len(value)))
                else:
                    items_stamp.append((kind, None, 0))
            return (cache.get('ts'), tuple(items_stamp))
        except Exception:
            return None

    @staticmethod
    def _local_res_signature(addon_base, mod_base):
        """已安装资源目录签名：目录或清单文件变化时才重新扫描。"""
        parts = []
        for root, manifest_names in (
            (addon_base, ('addon_info.json',)),
            (mod_base, ('pack.json', 'mod_info.json')),
        ):
            try:
                entries = sorted(os.scandir(root), key=lambda e: e.name.casefold())
            except OSError:
                parts.append((root, None))
                continue
            items = []
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                try:
                    folder_mtime = entry.stat().st_mtime_ns
                except OSError:
                    folder_mtime = 0
                manifest_sig = []
                for manifest_name in manifest_names:
                    try:
                        st = os.stat(os.path.join(entry.path, manifest_name))
                    except OSError:
                        continue
                    manifest_sig.append((manifest_name, st.st_mtime_ns, st.st_size))
                extra_sig = None
                if 'pack.json' in manifest_names:
                    # pack 皮肤清单增删会改变 has_skin_manifest，一并纳入签名。
                    skins_dir = os.path.join(entry.path, 'skins')
                    try:
                        skins_mtime = os.stat(skins_dir).st_mtime_ns
                        skin_entries = []
                        with os.scandir(skins_dir) as skin_iter:
                            for skin_entry in skin_iter:
                                try:
                                    if skin_entry.is_dir():
                                        skin_entries.append((skin_entry.name,
                                                             skin_entry.stat().st_mtime_ns))
                                except OSError:
                                    continue
                        skin_entries.sort()
                        extra_sig = (skins_mtime, tuple(skin_entries))
                    except OSError:
                        extra_sig = None
                items.append((entry.name, folder_mtime, tuple(manifest_sig), extra_sig))
            parts.append((root, tuple(items)))
        return tuple(parts)

    def _scan_local_resources(self):
        """扫描本地已安装插件与 Mod，返回列表数据和图标预热项。"""
        addons = []
        dir_mods = []
        prewarm_pairs = []
        local_dep_names = set()

        try:
            base = os.path.abspath('addons')
            # 运行入口由插件载入时注册；没注册的插件卡片不会出现 ▶ 按钮
            addon_manager = getattr(self.core, 'addon_manager', None)
            if os.path.isdir(base):
                for name in sorted(os.listdir(base)):
                    info_path = os.path.join(base, name, 'addon_info.json')
                    if not os.path.isfile(info_path):
                        continue
                    try:
                        info = read_json(info_path)
                    except Exception:
                        info = {}
                    local_name = str(info.get('name') or name)
                    local_dep_names.add(local_name.strip())
                    local_dep_names.add(name)
                    # 依赖声明：requires 允许写成字符串或数组；没有依赖就不该有这个键
                    requires = info.get('requires')
                    if isinstance(requires, str):
                        requires = [requires]
                    requires = [str(x).strip() for x in (requires or []) if str(x).strip()]
                    permanent = bool(info.get('permanent', False))
                    is_enabled = True if permanent else bool(
                        (info.get('settings') or {}).get('enable', True))
                    # 依赖是否已安装：目标目录下有 addon_info.json 才算装了
                    missing = [r for r in requires
                               if not os.path.isfile(os.path.join(base, r, 'addon_info.json'))]
                    cloud_item = self._cached_resource(kind='addon', name=local_name)
                    cloud_tags = normalize_tags((cloud_item or {}).get('tags'))
                    local_tags = normalize_tags(info.get('tags'))
                    has_icon = _res_icon_exists('addons', name)
                    if has_icon:
                        prewarm_pairs.append(('addon', name))
                    addons.append({
                        'kind': 'addon',
                        'dir': name,
                        'name': str(info.get('name') or name),
                        'version': str(info.get('version', '')),
                        'author': _fmt_authors(info.get('authors')),
                        'author_links': _fmt_author_links(info.get('authors')),
                        'description': str(info.get('desc') or info.get('description', '')),
                        # 依赖库自身不产生行为，界面上一律显示为已启用且不可关闭
                        'enabled': is_enabled,
                        'permanent': permanent,
                        # 只有载入时注册过运行入口的插件才显示 ▶ 按钮
                        'runnable': bool(addon_manager is not None
                                         and addon_manager.has_run_func(name)),
                        'requires': requires,
                        'missing_requires': missing,
                        'provides': [str(x) for x in (info.get('provides') or [])],
                        'has_icon': has_icon,
                        'settings': info.get('settings', {}),
                        'tags': cloud_tags or local_tags,
                        'reinstall_available': cloud_item is not None,
                        # 只有载入流程实际报错才提示；没有 scr.py 不算配置错误。
                        'load_error': (
                            addon_manager.dep_skipped.get(name)
                            if addon_manager is not None and is_enabled else ''
                        ),
                    })
        except Exception as e:
            print(f"读取插件失败: {e}")

        try:
            base = os.path.abspath('mods')
            if os.path.isdir(base):
                from functions.extension.mod import discover_mods
                # 一次扫描直接复用 ModInfo，避免先取路径再逐目录二次读清单。
                mod_infos = discover_mods(base)
                parsed_mods = []
                for mod_info in mod_infos:
                    name = mod_info.source_dir.name
                    info = mod_info.as_dict()
                    local_name = str(info.get('name') or name)
                    local_dep_names.add(local_name.strip())
                    local_dep_names.add(name)
                    cloud_item = self._cached_resource(kind='mod', name=local_name)
                    cloud_tags = normalize_tags((cloud_item or {}).get('tags'))
                    local_tags = normalize_tags(info.get('tags'))
                    requires = _normalize_requires(info.get('requires'))
                    has_icon = bool(mod_info.icon_path)
                    if has_icon:
                        prewarm_pairs.append(('mod', name))
                    parsed_mods.append({
                        'kind': 'mod',
                        'dir': name,
                        'name': str(info.get('name') or name),
                        'version': str(info.get('version', '')),
                        'author': _fmt_authors(info.get('authors')),
                        'author_links': _fmt_author_links(info.get('authors')),
                        'description': str(info.get('desc') or info.get('description', '')),
                        'files': list(info.get('file_names', [])),
                        'requires': requires,
                        'missing_requires': None,
                        'has_installer': bool(mod_info.installer or os.path.exists(
                            os.path.join(base, name, 'Installer.bat'))),
                        'enabled': bool(mod_info.enabled),
                        'has_pack': mod_info.has_pack_manifest,
                        'has_skin_manifest': mod_info.has_skin_manifest,
                        'has_icon': has_icon,
                        'settings': dict(mod_info.settings),
                        'tags': cloud_tags or local_tags,
                        'reinstall_available': cloud_item is not None,
                    })
                # 所有 Mod 名称收齐后再判断缺失依赖，避免逐个 Mod 全量扫描目录。
                for item in parsed_mods:
                    item['missing_requires'] = [
                        r for r in item['requires'] if r not in local_dep_names
                    ]
                dir_mods.extend(parsed_mods)
        except Exception as e:
            print(f"读取目录 Mod 失败: {e}")

        return {
            'addons': addons,
            'dir_mods': dir_mods,
            'single_files': [],
            'single_dir': '',
        }, prewarm_pairs

    def get_mods_data(self):
        """本地插件/Mod 列表（轻量元数据，**不含图标**，也不等待云端网络）。

        列表只扫描本地目录并读取本地清单；云端标签样式只读内存/磁盘缓存，
        缓存缺失时后台预取，不在首屏同步发网络请求。目录、清单未变化时
        直接复用上次扫描结果，避免每次切回资源页都重新解析全部资源。

        Returns:
            dict: 每项含 name/dir/enabled/runnable/has_icon 等字段。
        """
        # 首次进入资源页顺手把历史遗留的 MB 级图标缓存瘦身（后台线程，只跑一次）
        try:
            from functions.base.common import icon_cache
            icon_cache.ensure_icons_shrunk(os.path.join(_PROJECT_ROOT, 'cache', 'icons'),
                                           log=print)
        except Exception:
            pass

        addon_tags_style = self._cached_catalog_tags_style('addon')
        mod_tags_style = self._cached_catalog_tags_style('mod')
        addon_base = os.path.abspath('addons')
        mod_base = os.path.abspath('mods')

        signature = None
        try:
            signature = (self._local_res_signature(addon_base, mod_base),
                         self._cloud_cache_stamp())
        except Exception:
            signature = None

        cache = getattr(self, '_local_res_cache', None)
        if not isinstance(cache, dict):
            cache = None
        hit = (
            cache is not None
            and signature is not None
            and cache.get('signature') == signature
        )
        if hit:
            data = cache.get('data') or {}
        else:
            data, prewarm_pairs = self._scan_local_resources()
            self._local_res_cache = {
                'signature': signature,
                'data': data,
            }
            # 后台预热图标，延迟启动避免抢占当前页的按需图标请求。
            _res_icon_prewarm_async(prewarm_pairs)

        return {
            'addons': [dict(item) for item in data.get('addons', [])],
            'dir_mods': [dict(item) for item in data.get('dir_mods', [])],
            'single_files': list(data.get('single_files', [])),
            'single_dir': data.get('single_dir', ''),
            'addon_tags_style': addon_tags_style,
            'mod_tags_style': mod_tags_style,
        }

    def get_res_icons(self, pairs):
        """按需批量取图标：``pairs`` = ``[{'kind','dir'}, ...]``。

        前端只对当前页可见的卡片调用它，返回 ``{'kind|dir': data-uri}``。
        多张图并行生成（线程池），单次典型 5 张，耗时在几十毫秒级。
        """
        try:
            items = []
            for p in (pairs or []):
                if isinstance(p, dict):
                    items.append((p.get('kind'), p.get('dir')))
                elif isinstance(p, (list, tuple)) and len(p) >= 2:
                    items.append((p[0], p[1]))
            return _res_icon_uris(items)
        except Exception as e:
            print(f"读取图标失败: {e}")
            return {}

    def force_uninstall_all_mods(self):
        """把所有 Mod 对游戏资源的改写还原成原版（强卸载）。"""
        try:
            from functions.base.game import mod_force_uninstall as mfu
            result = mfu.force_uninstall_all(log=print)
            if result.get('ok'):
                if result.get('total'):
                    result['message'] = (f"已还原 {len(result['uninstalled'])} 处资源改写"
                                         f"（共扫描 {result['total']} 个 Mod）")
                else:
                    orphans = result.get('orphans_cleaned') or 0
                    result['message'] = ('当前没有可卸载的 Mod'
                                         + (f"，已清理 {orphans} 处孤儿残留" if orphans else ''))
            else:
                result['message'] = (f"已还原 {len(result['uninstalled'])} 处，"
                                     f"{len(result['errors'])} 处失败")
            print(f"[ModForceUninstall] {result['message']}")
            return result
        except Exception as exc:
            print(f"[ModForceUninstall] 卸载失败: {exc}")
            return {'ok': False, 'error': str(exc)}

    def force_uninstall_mod(self, name):
        """只还原指定 Mod 对游戏资源的改写，不影响其它 Mod（单 Mod 强卸载）。"""
        mod_name = str(name or '').strip()
        if not mod_name:
            return {'ok': False, 'error': '缺少 Mod 名称'}
        try:
            from functions.base.game import mod_force_uninstall as mfu
            plan = mfu.scan_mod(mod_name)
            if not plan:
                return {'ok': True, 'total': 0, 'uninstalled': [], 'missing': [],
                        'errors': [], 'mod_name': mod_name,
                        'message': f'{mod_name} 没有可卸载的资源改写'}
            result = mfu.force_uninstall_mod(mod_name, log=print)
            restored = len(result.get('uninstalled') or [])
            if result.get('ok'):
                result['message'] = f"已还原 {restored} 处资源改写（{mod_name}）"
            else:
                result['message'] = (f"已还原 {restored} 处，"
                                     f"{len(result.get('errors') or [])} 处失败")
            print(f"[ModForceUninstall] {result['message']}")
            return result
        except Exception as exc:
            print(f"[ModForceUninstall] 卸载 {mod_name} 失败: {exc}")
            return {'ok': False, 'error': str(exc), 'mod_name': mod_name}

    def _cloud_res_index(self, kind):
        """把云端缓存列表建成 ``{名字: 条目}`` 索引（按列表对象 id + 长度失效）。

        原先每个本地资源都要在整张云端列表里线性扫一遍（O(本地数 × 云端数)），
        资源一多就是几万次字符串比较；改成一次建索引后按名字直接查。
        """
        global _CLOUD_RES_INDEX
        try:
            from functions.pages.app import page_loader as _pl
            items = _pl._cloud_sync_cache.get(kind) or []
            try:
                stamp = (id(items), len(items))
            except TypeError:
                stamp = (id(items), -1)
            with _CLOUD_RES_INDEX_LOCK:
                hit = _CLOUD_RES_INDEX.get(kind)
                if hit is not None and hit[0] == stamp:
                    return hit[1]

            index = {}
            pending = list(items) if isinstance(items, list) else [items]
            while pending:
                item = pending.pop(0)
                if isinstance(item, list):
                    pending.extend(item)
                    continue
                if not isinstance(item, dict):
                    continue
                name = str(item.get('name') or '').strip()
                if not name or name in index:
                    continue
                url = self._resource_download_url(item)
                if url:
                    index[name] = item

            with _CLOUD_RES_INDEX_LOCK:
                _CLOUD_RES_INDEX[kind] = (stamp, index)
            return index
        except Exception:
            return {}

    def _cached_resource(self, kind, name):
        """内部cachedresource相关处理。"""
        index = self._cloud_res_index(kind)
        if not index:
            return None
        return index.get(str(name).strip())

    def _reinstall_local(self, kind, local_dir):
        """通过常规安装流程重装，使用现有资源的目录名。"""
        prepared = self.prepare_reinstall(kind, local_dir)
        if not prepared['ok']:
            return prepared
        item = prepared['item']
        local_dir = prepared['local_dir']
        name = str(item['name']).strip()
        url = self._resource_download_url(item)
        errors = []

        def log(message):
            errors.append(message)
            print(message)

        try:
            addon_pages = self._get_cached_list('addon')
            if kind == 'addon':
                ok = self._install_addon_sync(
                    name, url, addon_pages, log=log, local_dir=local_dir)
            else:
                mod_pages = self._get_cached_list('mod')
                ok = self._install_mod_sync(
                    name, url, addon_pages, mod_pages, log=log, local_dir=local_dir)
            if not ok:
                return {'ok': False, 'error': errors[-1] if errors else f'重装失败: {name}'}
            self._notify_res_changed(kind)
            return {'ok': True, 'error': None}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    def reinstall_resource(self, kind, local_dir):
        """在后台线程执行 :meth:`_reinstall_local`，失败时通知前端弹错。"""
        def _run():
            """内部执行相关操作。"""
            result = self._reinstall_local(kind, local_dir)
            if not result.get('ok'):
                self._notify_res_changed(kind, error=result.get('error'))
        threading.Thread(target=_run, daemon=True).start()
        return {'ok': True, 'error': None}

    @staticmethod
    def _resource_download_url(item):
        for key in ('dowload_url', 'download_url', 'url'):
            url = str((item or {}).get(key) or '').strip()
            if url:
                return url
        return ''

    def prepare_reinstall(self, kind, local_dir):
        """查询重装所需的云端信息并返回原目录名。"""
        local_dir = str(local_dir or '')
        if kind not in ('addon', 'mod') or not _safe_resource_dir_name(local_dir, kind):
            return {'ok': False, 'error': '资源类型或目录名称无效'}
        root = 'addons' if kind == 'addon' else 'mods'
        folder_path = os.path.join(root, local_dir)
        try:
            if kind == 'mod':
                from functions.extension.mod import load_mod_info
                normalized = load_mod_info(folder_path)
                if normalized is None:
                    return {'ok': False, 'error': f'资源信息不存在: {local_dir}'}
                info = normalized.as_dict()
            else:
                info_path = os.path.join(folder_path, 'addon_info.json')
                if not os.path.isfile(info_path):
                    return {'ok': False, 'error': f'资源信息不存在: {local_dir}'}
                info = read_json(info_path)
            name = str(info.get('name') or local_dir).strip()
            cloud = self._cached_resource(kind, name)
            if cloud is None and name != local_dir:
                cloud = self._cached_resource(kind, local_dir)
            url = self._resource_download_url(cloud)
            if not url:
                return {'ok': False, 'error': f'缓存中没有与 {name} 匹配的云端下载地址'}
            return {'ok': True, 'error': None,
                    'item': {**cloud, 'dowload_url': url}, 'local_dir': local_dir} # type: ignore
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    def reinstall_resources(self, kind, local_dirs):
        """批量后台重装：逐个走 :meth:`_reinstall_local`，失败只打印日志。"""
        dirs = [str(x) for x in (local_dirs or [])]
        def _run():
            """内部执行相关操作。"""
            for local_dir in dirs:
                result = self._reinstall_local(kind, local_dir)
                if not result.get('ok'):
                    print(f'重装 {kind} {local_dir} 失败: {result.get("error")}')
        threading.Thread(target=_run, daemon=True).start()
        return {'ok': True, 'error': None}

    @staticmethod
    def _archive_stage_name(archive):
        """压缩包文件名（去掉扩展名）→ 可安全用作暂存目录名的片段。

        解压目录直接沿用压缩包名，而不是 ``faust_inst_*`` 随机串；这里只做
        最基本的非法字符替换，真正的插件目录名仍以清单里的 ``name`` 为准。

        Args:
            archive: 压缩包路径。

        Returns:
            str: 可作为目录名的文件名片段（去掉扩展名）。
        """
        stem = os.path.splitext(os.path.basename(str(archive or '')))[0]
        cleaned = ''.join(
            '_' if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in stem
        ).strip().rstrip('.')
        return cleaned or 'faust_inst'

    @staticmethod
    def _extract_archive(archive, dest):
        """把 zip/7z 解压到 ``dest``，返回错误说明（成功时为空串）。

        Args:
            archive: 压缩包路径。
            dest: 已存在的目标目录。

        Returns:
            str: 空串表示成功，否则是可直接展示给用户的失败原因。
        """
        lower = str(archive or '').lower()
        if lower.endswith('.zip'):
            try:
                import zipfile
                with zipfile.ZipFile(archive) as zf:
                    zf.extractall(dest)
                return ''
            except Exception as e:
                return f'zip 解压失败: {e}'
        if lower.endswith('.7z'):
            from functions.web_update.zeroasso_download import extract_with_7zip
            return '' if extract_with_7zip(archive, dest) else '7z 解压失败'
        return '仅支持 zip/7z 压缩包'

    @staticmethod
    def _find_manifest_dir(base, manifest, preferred_name=None):
        """找包含 ``manifest`` 的最浅目录，没有则返回 ``None``。

        压缩包可能把插件放在根目录，也可能多套一层包装目录；取最浅的一层
        可以避免把嵌套的依赖/备份目录误当成插件本体。

        Args:
            base: 解压根目录。
            manifest: 要找的清单文件名；可为多个候选名的元组/列表。
            preferred_name: 同层有多个清单时优先匹配的资源名。

        Returns:
            str|None: 命中的目录路径；没找到返回 None。
        """
        manifests = (manifest,) if isinstance(manifest, str) else tuple(manifest)
        label = ' / '.join(manifests)
        found, found_depth = [], None
        for root, _dirs, files in os.walk(base):
            if not any(item in files for item in manifests):
                continue
            depth = 0 if root == base else os.path.relpath(root, base).count(os.sep) + 1
            if found_depth is None or depth < found_depth:
                found, found_depth = [root], depth
            elif depth == found_depth:
                found.append(root)
        if len(found) <= 1:
            return found[0] if found else None
        matching = []
        for directory in found:
            if os.path.basename(directory) == preferred_name:
                matching.append(directory)
                continue
            if preferred_name:
                info = None
                for name in manifests:
                    info_path = os.path.join(directory, name)
                    if not os.path.isfile(info_path):
                        continue
                    try:
                        info = read_json(info_path)
                    except (OSError, ValueError):
                        continue
                    if isinstance(info, dict):
                        break
                if isinstance(info, dict) and str(info.get('name') or '').strip() == preferred_name:
                    matching.append(directory)
        if matching:
            if len(matching) > 1 or len(found) > 1:
                print(f'压缩包中有多个 {label}，选用 {matching[0]}')
            return matching[0]
        # 没有唯一匹配时也别拒绝整个包：取最浅的第一个，并明确告知用户。
        print(f'压缩包中有多个 {label}，无法按名字匹配，选用 {found[0]}')
        return found[0]

    @staticmethod
    def _resource_package(directory, kind):
        """验证资源清单和载入时依赖的本地文件。"""
        import stat

        for parent, folders, files in os.walk(directory):
            for name in folders + files:
                path = os.path.join(parent, name)
                info = os.lstat(path)
                if (stat.S_ISLNK(info.st_mode)
                        or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise ValueError(f'压缩包内包含链接: {name}')
        if kind == 'addon':
            from functions.extension.addon.addon_utils import validate_addon_dir
            name, error = validate_addon_dir(directory)
            if error:
                raise ValueError(f'插件格式不合格: {error}')
            return name

        from functions.extension.mod import load_mod_info
        try:
            info = load_mod_info(directory, strict=True)
        except Exception as exc:
            raise ValueError(f'Mod 清单解析失败: {exc}') from exc
        if info is None:
            raise ValueError('压缩包中未找到 pack.json 或 mod_info.json')

        return os.path.basename(directory)

    @staticmethod
    def _copy_user_resource_files(old, staged, replace=False, excluded=(), prefix=''):
        """保留旧包独有的文件，并优先保留用户的外观库内容。"""
        import shutil
        import stat

        with os.scandir(old) as entries:
            for entry in entries:
                relative = os.path.join(prefix, entry.name)
                if os.path.normcase(relative) in excluded or entry.name == '__pycache__':
                    continue
                dest = os.path.join(staged, entry.name)
                attributes = getattr(entry.stat(follow_symlinks=False), 'st_file_attributes', 0)
                if entry.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError(f'资源目录包含链接，无法安全重装: {entry.path}')
                user_data = replace or entry.name in ('外来外观', '外观资源缓存')
                if entry.is_dir(follow_symlinks=False):
                    os.makedirs(dest, exist_ok=True)
                    AppApi._copy_user_resource_files(
                        entry.path, dest, replace=user_data, excluded=excluded, prefix=relative)
                elif user_data or not os.path.lexists(dest):
                    if os.path.isdir(dest):
                        raise ValueError(f'新包目录与本地文件重名: {entry.path}')
                    shutil.copy2(entry.path, dest)

    _resource_install_lock = threading.Lock()

    @staticmethod
    def _cleanup_asset_info(directory):
        """删除 Mod 根 ``Assets/`` 下各子目录里的 ``__info`` / ``*_info``。

        这些是 Unity 资源缓存元数据，留在 Mod 目录里没有用途。失败静默，
        不影响安装结果。
        """
        from functions.base.common.asset_info import clean_asset_info_files
        clean_asset_info_files(directory)

    @staticmethod
    def _cache_temp_dir(name):
        """返回 cache 下的专用临时目录，并顺手清理一天前的残留。

        下载/解包被取消或外部程序短暂占用文件时，Windows 可能删不掉临时
        目录；这里只清理明显过期的目录，避免误删正在进行的任务。
        """
        path = os.path.abspath(os.path.join('cache', name))
        os.makedirs(path, exist_ok=True)
        import shutil
        now = time.time()
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir():
                            continue
                        if now - entry.stat().st_mtime > 24 * 3600:
                            shutil.rmtree(entry.path, ignore_errors=True)
                    except OSError:
                        pass
        except OSError:
            pass
        return path

    def _is_live_permanent_addon(self, name):
        """判断插件是否是当前进程里仍在运行的永久依赖插件。

        WarpHook 这类 permanent 插件给其它插件提供进程内共享内存和命名空间；
        运行中把它 unload 会解除所有插件共用的共享映射，其它插件的后台线程
        下一次通过 ctypes 访问字段就会直接触发进程级访问冲突。更新这类插件
        只落盘新文件，保留当前运行实例，等下次启动启动器再加载新版本。
        """
        try:
            manager = getattr(getattr(self, 'core', None), 'addon_manager', None)
            if manager is None:
                return False
            key = str(name or '').strip()
            if not key:
                return False
            loaded = getattr(manager, 'loaded_modules', {}) or {}
            if key not in loaded:
                canonical = getattr(manager, '_canonical_addon_name', None)
                if callable(canonical):
                    key = str(canonical(key) or key)
                if key not in loaded:
                    return False
            info = manager.get_addon_info(key) or {}
            return bool(info.get('permanent'))
        except Exception:
            return False

    def _install_staged_resource(self, kind, target, local_dir, *, replace=True, cancelled=None):
        """切换已验证的目录。如果提交失败，把原目录移回原处。"""
        import shutil
        import stat

        if not _safe_resource_dir_name(local_dir, kind):
            raise ValueError(f'资源目录名称无效: {local_dir}')
        root = os.path.abspath('addons' if kind == 'addon' else 'mods')
        dest = os.path.join(root, local_dir)
        os.makedirs(root, exist_ok=True)

        # 备份与资源目录位于同一文件系统。恢复失败时把原目录留在此处。
        with self._resource_install_lock:
            if cancelled and cancelled():
                return False
            if not os.path.lexists(dest):
                # 不要直接 os.replace 目录：源目录里任一文件被扫描/占用都会
                # 让整个安装报 WinError 5。复制 + 退避重试更稳，也避免把
                # cache 暂存目录跨目录移动后留下悬空句柄。
                try:
                    _copy_tree_with_retry(target, dest)
                except OSError as exc:
                    shutil.rmtree(dest, ignore_errors=True)
                    if _is_sharing_violation(exc):
                        raise OSError(
                            f'安装目录被其它进程占用（可能是杀毒软件正在扫描，'
                            f'或游戏/资源管理器打开着文件），已重试仍失败，'
                            f'请关闭游戏后重试: {exc}') from exc
                    raise
                if kind == 'mod':
                    self._cleanup_asset_info(dest)
                return True
            if not replace:
                raise FileExistsError(f'插件 {local_dir} 已安装')
            info = os.lstat(dest)
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError(f'现有资源路径不是普通目录: {dest}')

            backup_root = tempfile.mkdtemp(
                prefix='resource_backup_',
                dir=self._cache_temp_dir('resource_backup'))
            backup = os.path.join(backup_root, local_dir)
            addon_stopped = False
            defer_reload = (kind == 'addon'
                            and self._is_live_permanent_addon(local_dir))
            try:
                if kind == 'addon':
                    if defer_reload:
                        print(f'插件 {local_dir} 是运行中的永久依赖，'
                              f'保留当前运行实例，更新将在重启启动器后生效')
                    else:
                        addon_stopped = True
                        manager = getattr(self.core, 'addon_manager', None)
                        if manager is not None and hasattr(manager, 'unload_addon'):
                            manager.unload_addon(local_dir)
                            # 插件 on_unload 里可能还有线程在收尾；先等它退出，
                            # 再停宿主/子进程，避免目录刚被替换又被旧实例重建。
                            for _ in range(10):
                                loaded = getattr(manager, 'loaded_modules', {}) or {}
                                if local_dir not in loaded:
                                    break
                                time.sleep(0.1)
                            if local_dir in (getattr(manager, 'loaded_modules', {}) or {}):
                                manager.unload_addon(local_dir)
                        self._release_addon_dir(local_dir)
                if kind == 'mod':
                    # 卸载脚本必须在原目录里跑：它可能用 %~dp0/.. 或相对路径
                    # 定位游戏资源，挪到随机备份目录后这些路径会失效。
                    # 失败就中止替换，旧资源保持原样，不带着错误继续安装。
                    from functions.extension.mod.mod_utils import ModManager
                    ModManager().unload_mod(local_dir, run_bat=True)
                self._merge_resource_settings(kind, dest, target)
                if cancelled and cancelled():
                    if addon_stopped:
                        reload_one = getattr(self, '_reload_addon_async', None)
                        if reload_one is not None:
                            reload_one(local_dir, notify=False)
                        else:
                            self._reload_addons_async(notify=False)
                    return False
                merged = False
                if defer_reload:
                    # 运行中的永久依赖不能热替换目录：旧实例的日志/线程仍
                    # 持有目录内文件。逐文件覆盖新版本，下次启动时加载。
                    self._merge_staged_into_existing(dest, target)
                    merged = True
                else:
                    try:
                        _replace_with_retry(dest, backup)
                    except OSError as exc:
                        if kind == 'addon' and _is_sharing_violation(exc):
                            # 旧目录里的 DLL 正被游戏加载，整目录换不掉。新版本
                            # DLL 使用新文件名，可以逐文件落盘；旧 DLL 保留到
                            # 游戏退出后的下一次注入前清理。
                            print(f'插件 {local_dir} 的目录被占用，改为增量更新'
                                  f'（重启游戏后生效）')
                            self._merge_staged_into_existing(dest, target)
                            merged = True
                        else:
                            raise
                if not merged:
                    try:
                        _replace_with_retry(target, dest)
                    except OSError:
                        try:
                            _replace_with_retry(backup, dest)
                        except OSError as restore_error:
                            # 回滚也失败时保留备份目录，不要删掉用户唯一的原资源副本。
                            raise OSError(
                                f'替换新资源失败且回滚失败，原文件仍保存在 {backup}: '
                                f'{restore_error}') from restore_error
                        raise
            except Exception:
                if addon_stopped:
                    reload_one = getattr(self, '_reload_addon_async', None)
                    if reload_one is not None:
                        reload_one(local_dir, notify=False)
                    else:
                        self._reload_addons_async(notify=False)
                raise
            finally:
                if not os.path.lexists(backup):
                    os.rmdir(backup_root)

            shutil.rmtree(backup_root, ignore_errors=True)
            if kind == 'mod':
                self._cleanup_asset_info(dest)
            return True

    @staticmethod
    def _merge_staged_into_existing(dest, staged):
        """整目录替换被占用时，逐文件覆盖；锁住的文件保留旧版本。

        典型场景是 WarpHook 的旧 DLL 正在游戏进程里运行：目录不能重命名，
        但新版本 DLL 换用了新文件名，可以正常复制进去。Python 文件与
        ``addon_info.json`` 也会更新；旧 DLL 留到游戏退出后的注入前清理。
        """
        import shutil

        failed = []
        for root, _dirs, files in os.walk(staged):
            rel = os.path.relpath(root, staged)
            dst_root = dest if rel == '.' else os.path.join(dest, rel)
            os.makedirs(dst_root, exist_ok=True)
            for name in files:
                src = os.path.join(root, name)
                dst = os.path.join(dst_root, name)
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    failed.append(os.path.relpath(dst, dest))
        if any(os.path.basename(item) == 'addon_info.json' for item in failed):
            raise OSError(f'增量更新失败，插件清单无法写入：{failed}')
        if failed:
            print(f'插件增量更新：{len(failed)} 个被占用文件保留旧版本'
                  f'（{", ".join(failed[:3])}）')

    def _merge_resource_settings(self, kind, existing, staged):
        """只保留旧包里的用户独有文件，不重写新包的清单。

        新资源的 ``addon_info.json`` / ``mod_info.json`` 必须原样使用包内
        内容；把旧配置合并进去会让新版本声明的默认值、设置项被旧数据污染。
        """
        if kind == 'mod':
            from functions.extension.mod import load_mod_info
            try:
                normalized = load_mod_info(existing)
                old_info = normalized.as_dict() if normalized is not None else {}
            except (OSError, ValueError):
                old_info = {}
        else:
            try:
                old_info = read_json(os.path.join(existing, 'addon_info.json'))
            except (OSError, ValueError):
                old_info = {}
        old_info = old_info if isinstance(old_info, dict) else {}
        excluded = ()
        if kind == 'mod':
            old_files = old_info.get('file_names')
            if isinstance(old_files, list):
                excluded = tuple(name for name in old_files if isinstance(name, str))
            excluded += ('Installer.bat', 'Uninstaller.bat')
        excluded = {os.path.normcase(os.path.normpath(path)) for path in excluded}
        self._copy_user_resource_files(existing, staged, excluded=excluded)

    def _install_from_archive(self, archive, kind):
        """验证本地 ZIP/7z，再将资源移入安装目录。"""
        try:
            with tempfile.TemporaryDirectory(
                    prefix='install_',
                    dir=self._cache_temp_dir('install_tmp'),
                    ignore_cleanup_errors=True) as staging:
                extract_dir = os.path.join(staging, self._archive_stage_name(archive))
                os.mkdir(extract_dir)
                error = self._extract_archive(archive, extract_dir)
                if error:
                    return {'ok': False, 'error': error}
                info_names = (('mod_info.json', 'pack.json') if kind == 'mod'
                              else (f'{kind}_info.json',))
                target = self._find_manifest_dir(extract_dir, info_names)
                if target is None:
                    return {'ok': False,
                            'error': f"压缩包中未找到 {' / '.join(info_names)}"}
                name = self._resource_package(target, kind)
                self._install_staged_resource(kind, target, name, replace=kind == 'mod')
            if kind == 'addon' and not self._is_live_permanent_addon(name):
                reload_one = getattr(self, '_reload_addon_async', None)
                if reload_one is not None:
                    reload_one(name, notify=False)
                else:
                    self._reload_addons_async(notify=False)
            return {'ok': True, 'error': None, 'name': name}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    def install_addon_dialog(self):
        """安装插件dialog。"""
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            path = filedialog.askopenfilename(
                title='选择插件压缩包 (zip/7z)',
                filetypes=[('压缩包', '*.zip *.7z'), ('所有文件', '*.*')])
            root.destroy()
            if not path:
                return {'ok': False, 'error': None}
            if path.lower().endswith(('.zip', '.7z')):
                return self._install_from_archive(path, 'addon')
            from functions.extension.addon.addon_utils import validate_addon_dir
            name, error = validate_addon_dir(path)
            if error:
                return {'ok': False, 'error': error}
            manager = getattr(self.core, 'addon_manager', None)
            if manager is None or not hasattr(manager, 'add_addon'):
                return {'ok': False, 'error': '插件管理器不可用'}
            ok = manager.add_addon(path, name)
            if ok:
                self._reload_addon_async(name, notify=False)
            return {'ok': bool(ok), 'error': None}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def install_mod_dialog(self):
        """安装Moddialog。"""
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            path = filedialog.askopenfilename(
                title='选择 Mod 压缩包 (zip/7z)',
                filetypes=[('压缩包', '*.zip *.7z'), ('所有文件', '*.*')])
            root.destroy()
            if not path:
                return {'ok': False, 'error': None}
            return self._install_from_archive(path, 'mod')
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def set_mod_settings(self, name, settings):
        """设置Mod设置。"""
        import os
        path = os.path.join('mods', str(name))
        try:
            from functions.extension.mod import load_mod_info, update_mod_settings
            if load_mod_info(path) is None:
                return {'error': f"Mod 信息文件不存在: {path}"}
            # 详情面板不再渲染 enable，保存时保留原有启用状态。
            update_mod_settings(path, dict(settings or {}))
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def _reload_addons_async(self, notify=True):
        """后台重载全部插件。

        ``notify=False`` 时不向前端推 ``__onResChanged``：卡片上点启用/禁用
        时前端已经就地更新了那张卡（applyCardEnabledState），这里只需要让
        后端真正把插件卸载/重新加载起来；再推一次刷新会让整个列表重建、
        已禁用的卡片当场跳到最后 —— 那正是用户抱怨的"点一下东西飞走"。

        连续快速点若干次开关时不会并发重载：内部合并成"排队再跑一轮"。

        Args:
            notify: 重载完成后是否向前端推 ``__onResChanged`` 刷新列表。
        """
        with _ADDON_RELOAD_LOCK:
            _ADDON_RELOAD_STATE['notify'] = bool(_ADDON_RELOAD_STATE['notify'] or notify)
            if _ADDON_RELOAD_STATE['running']:
                _ADDON_RELOAD_STATE['pending'] = True
                return
            _ADDON_RELOAD_STATE['running'] = True

        def _run():
            """内部执行相关操作。"""
            try:
                while True:
                    with _ADDON_RELOAD_LOCK:
                        _ADDON_RELOAD_STATE['pending'] = False
                        want_notify = _ADDON_RELOAD_STATE['notify']
                        _ADDON_RELOAD_STATE['notify'] = False
                    try:
                        self.core._on_reload_addons()
                    except Exception as e:
                        print(f"重载插件失败: {e}")
                    notify_translate_source_changed()
                    if want_notify:
                        try:
                            self._notify_res_changed('addon')
                        except Exception as e:
                            print(f"重载插件后通知前端失败: {e}")
                    with _ADDON_RELOAD_LOCK:
                        if not _ADDON_RELOAD_STATE['pending']:
                            _ADDON_RELOAD_STATE['running'] = False
                            return
            except BaseException:
                with _ADDON_RELOAD_LOCK:
                    _ADDON_RELOAD_STATE['running'] = False
                raise

        threading.Thread(target=_run, name="faust-addon-reload", daemon=True).start()

    def _reload_addon_async(self, name, notify=True):
        """后台只重载指定插件（及其依赖者），不打断无关插件。

        连续快速切换多个插件时把名字合并进同一批，后台逐个调用
        :meth:`AppCore._on_reload_addon`；不会像全量重载那样卸载所有插件。

        Args:
            name: 插件目录名。
            notify: 完成后是否向前端推 ``__onResChanged`` 刷新列表。
        """
        name = str(name or '').strip()
        if not name:
            return
        if self._is_live_permanent_addon(name):
            # 运行中的底层依赖（WarpHook）不能热卸载/重载：其它插件的线程
            # 仍在使用其共享映射与命名空间，设置改动留到下次启动生效。
            print(f'插件 {name} 是运行中的永久依赖，不热重载；改动将在重启启动器后生效')
            return
        with _ADDON_ONE_RELOAD_LOCK:
            _ADDON_ONE_RELOAD_STATE['names'].add(name)
            _ADDON_ONE_RELOAD_STATE['notify'] = bool(
                _ADDON_ONE_RELOAD_STATE['notify'] or notify)
            if _ADDON_ONE_RELOAD_STATE['running']:
                return
            _ADDON_ONE_RELOAD_STATE['running'] = True

        def _run():
            """内部执行相关操作。"""
            try:
                while True:
                    with _ADDON_ONE_RELOAD_LOCK:
                        names = sorted(_ADDON_ONE_RELOAD_STATE['names'])
                        _ADDON_ONE_RELOAD_STATE['names'] = set()
                        want_notify = _ADDON_ONE_RELOAD_STATE['notify']
                        _ADDON_ONE_RELOAD_STATE['notify'] = False
                    for item in names:
                        try:
                            self.core._on_reload_addon(item)
                        except Exception as e:
                            print(f"重载插件 {item} 失败: {e}")
                    # 汉化源可能随插件重载变化；即使不刷新资源列表也要更新芯片。
                    notify_translate_source_changed()
                    if want_notify:
                        try:
                            self._notify_res_changed('addon')
                        except Exception as e:
                            print(f"重载插件后通知前端失败: {e}")
                    with _ADDON_ONE_RELOAD_LOCK:
                        if not _ADDON_ONE_RELOAD_STATE['names']:
                            _ADDON_ONE_RELOAD_STATE['running'] = False
                            return
            except BaseException:
                with _ADDON_ONE_RELOAD_LOCK:
                    _ADDON_ONE_RELOAD_STATE['running'] = False
                raise

        threading.Thread(target=_run, name="faust-addon-reload-one", daemon=True).start()

    def _fire_addon_disabled(self, name):
        """内部fire插件disabled相关处理。"""
        try:
            am = getattr(self.core, 'addon_manager', None)
            if am is not None and hasattr(am, 'when_addon_disabled'):
                am.when_addon_disabled(str(name))
        except Exception as e:
            print(f"触发插件 {name} 的禁用回调失败: {e}")

    def _disable_dependent_addons(self, name, unload=False):
        """依赖被禁用/删除时，按默认禁用流程逐个关闭依赖它的插件。"""
        am = getattr(self.core, 'addon_manager', None)
        if am is None or not hasattr(am, 'get_dependent_addons'):
            return
        import os
        for dep in am.get_dependent_addons(name):
            path = os.path.join('addons', str(dep), 'addon_info.json')
            if not os.path.exists(path):
                continue
            try:
                info = read_json(path)
                if info.get('permanent'):
                    continue
                settings = info.setdefault('settings', {})
                if not bool(settings.get('enable', True)):
                    continue
                settings['enable'] = False
                write_json(path, info, indent=4)
                self._fire_addon_disabled(dep)
                if unload and hasattr(am, 'unload_addon'):
                    am.unload_addon(dep)
            except Exception as exc:
                print(f'禁用依赖插件 {dep} 失败: {exc}')

    def set_addon_settings(self, name, settings):
        """设置插件设置。"""
        import json, os
        path = os.path.join('addons', str(name), 'addon_info.json')
        if not os.path.exists(path):
            return {'error': f"插件信息文件不存在: {path}"}
        try:
            info = read_json(path)
            was_enabled = bool(info.get('settings', {}).get('enable', True))
            # 详情面板不再渲染 enable，保存时保留原有启用状态。
            merged = dict(info.get('settings') or {})
            merged.update(dict(settings or {}))
            info['settings'] = merged
            write_json(path, info, indent=4)
            if was_enabled and not bool(info['settings'].get('enable', True)):
                self._fire_addon_disabled(name)
                self._disable_dependent_addons(name)
            # 只重载这个插件；改设置没有必要把所有插件都卸载重跑。
            self._reload_addon_async(name)
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def set_mod_enabled(self, name, enabled):
        """改 Mod 的 enable 标记；Mod 不需要重载，前端自己刷新卡片。"""
        import os
        path = os.path.join('mods', str(name))
        try:
            from functions.extension.mod import load_mod_info, update_mod_settings
            if load_mod_info(path) is None:
                return {'error': f"Mod 信息文件不存在: {path}"}
            update_mod_settings(path, enabled=bool(enabled))
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def set_addon_enabled(self, name, enabled):
        """改插件 enable 标记并真正卸载/重载；依赖库禁止关闭。"""
        import json, os
        path = os.path.join('addons', str(name), 'addon_info.json')
        if not os.path.exists(path):
            return {'error': f"插件信息文件不存在: {path}"}
        try:
            info = read_json(path)
            # 依赖库（permanent）不产生行为，被关掉只会让依赖它的插件静默失效，一律拒绝
            if info.get('permanent') and not bool(enabled):
                return {'error': f'"{name}" 是其它插件的依赖库，不能关闭'}
            was_enabled = bool(info.get('settings', {}).get('enable', True))
            info.setdefault('settings', {})['enable'] = bool(enabled)
            write_json(path, info, indent=4)
            if was_enabled and not bool(enabled):
                self._fire_addon_disabled(name)
                self._disable_dependent_addons(name)
            # 后端要真正卸载/重新加载插件（否则开关只是改了个 JSON 字段）。
            # notify=False: 前端那张卡片已经就地更新过，不再让列表整体重建。
            # 只重载这个插件及其依赖者，其他插件保持运行。
            self._reload_addon_async(name, notify=False)
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def _rmtree_robust(self, path, max_tries=5, delay=1.5):
        """内部rmtreerobust相关处理。"""
        import time, shutil
        for attempt in range(max_tries):
            try:
                shutil.rmtree(path)
                return None
            except Exception as e:
                print(f"删除 {path} 失败 (第{attempt+1}/{max_tries}次): {type(e).__name__}: {e}", flush=True)
                time.sleep(delay)
        errors = []
        try:
            shutil.rmtree(path, onerror=lambda fn, p, exc: errors.append((p, exc)))
        except Exception:
            pass
        for p, exc in errors:
            msg = str(exc[1]) if exc and len(exc) > 1 else str(exc)
            print(f"  被占用无法删除: {p} ({msg})")
        return errors

    def _notify_res_changed(self, kind, error=None):
        """内部通知reschanged。"""
        cache = getattr(self, '_dep_cache', None)
        if cache is not None:
            with self._dep_cache_lock:
                cache.clear()
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is None:
                return
            if error:
                import json as _json
                code = ("window.__onResError(" +
                        _json.dumps(str(error), ensure_ascii=False) + ")")
            else:
                code = "window.__onResChanged('%s')" % kind
            # 与其它推送统一走队列, 避免直接 evaluate_js 造成卡死
            _push_js_to(win, code)
        except Exception:
            pass

    def _release_addon_dir(self, name):
        """删除/重装插件前释放它的目录。

        插件可能已经拉起自己的工作台/窗口子进程，并且这些进程把插件目录当作
        工作目录。Windows 下这会阻止删除目录（文件删得掉、目录却一直"被占用"）。
        这里先停独立宿主，再结束仍引用该目录的插件子进程，之后才能安全删除。

        Args:
            name: 插件目录名。

        Returns:
            list[int]: 被结束的进程号；没有则为空列表。
        """
        path = os.path.abspath(os.path.join('addons', str(name)))
        try:
            from functions.extension.addon import addon_host
            addon_host.stop_host(timeout=3.0, force=True)
        except Exception:
            pass
        try:
            from functions.extension.addon.addon_processes import release_addon_dir
            killed = release_addon_dir(path)
            if killed:
                print(f"[Addon] 已结束占用插件 {name} 的进程: "
                      f"{', '.join(str(pid) for pid in killed)}")
            return killed
        except Exception as e:
            print(f'[Addon] 清理插件 {name} 的子进程失败(忽略): {type(e).__name__}: {e}')
            return []

    def delete_addon(self, name):
        """删除插件：先释放目录占用、执行卸载，再删目录。

        删除只影响这一个插件，不再触发全量重载；前端删除后会自己刷新
        资源列表，其他插件保持运行。

        Returns:
            dict: ``{'error': str|None}``；目录仍被占用时给出明确错误。
        """
        try:
            name = str(name)
            # 先结束插件子进程，再让插件自己收尾并删除目录；否则子进程把插件
            # 目录当工作目录时，文件能删掉但目录会一直提示被占用。
            self._release_addon_dir(name)
            am = getattr(self.core, 'addon_manager', None)
            # 删除依赖提供方时，依赖它的插件也走默认禁用流程，避免留下坏引用。
            self._disable_dependent_addons(name, unload=True)
            ok = False
            if am is not None and hasattr(am, 'delete_addon'):
                ok = bool(am.delete_addon(str(name)))
            elif am is not None and hasattr(am, 'remove_addon'):
                # 兼容旧管理器：至少还是只删目录，不再重载全部插件。
                ok = bool(am.remove_addon(str(name)))
            else:
                import os, shutil
                path = os.path.join('addons', str(name))
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=False)
                    ok = True
            if not ok:
                # 外部进程可能刚好在删除瞬间才退出：用带重试的删除再兜一次。
                path = os.path.abspath(os.path.join('addons', str(name)))
                if os.path.isdir(path):
                    errs = self._rmtree_robust(path)
                    ok = not errs and not os.path.isdir(path)
                else:
                    ok = True
            if not ok:
                return {'error': f'插件 {name} 删除失败，目录仍被占用'}
            # 删除后插件注册的自定义汉化源/字体源要同步从全局列表移除，并刷新首页芯片。
            try:
                if am is not None and hasattr(am, '_sync_extend_translate_source'):
                    am._sync_extend_translate_source()
                if am is not None and hasattr(am, '_sync_extend_font_source'):
                    am._sync_extend_font_source()
            except Exception:
                pass
            notify_translate_source_changed()
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def delete_mod(self, name):
        """删除Mod。"""
        def _run():
            """内部执行相关操作。"""
            try:
                import os
                path = os.path.join('mods', str(name))
                if not os.path.isdir(path):
                    print(f"删除 Mod {name} 失败: 目录不存在 {path}", flush=True)
                    return
                print(f"开始删除 Mod: {name} (目录 {path})", flush=True)

                # 先把该 Mod 对游戏资源（carra2 / bank）的改写还原，并清掉
                # 它的投放包；任何一步失败都不删除源目录，保留重试依据。
                try:
                    from functions.base.game import mod_force_uninstall as mfu
                    restored = mfu.force_uninstall_mod(str(name), log=print)
                except Exception as e:
                    print(f"还原 Mod {name} 游戏资源异常: {e}", flush=True)
                    self._notify_res_changed(
                        'mod',
                        error=f"删除失败: 还原游戏资源时出错，未删除 Mod\n{e}")
                    return

                if not restored.get('ok'):
                    errors = restored.get('errors') or []
                    detail = (errors[0].get('error') if errors
                              else restored.get('error') or '未知错误')
                    print(f"Mod {name} 资源还原未完成: {detail}", flush=True)
                    self._notify_res_changed(
                        'mod',
                        error=f"删除失败: 游戏资源或投放文件仍被占用，未删除 Mod\n{detail}")
                    return

                print(f"Mod {name} 资源还原与投放包清理完成: "
                      f"{len(restored.get('uninstalled') or [])} 处", flush=True)

                # 资源和投放包都已还原，此时才删 Mod 源目录。
                errs = self._rmtree_robust(path)
                if errs:
                    print(f"删除 Mod {name} 失败: 部分文件被占用无法删除", flush=True)
                    self._notify_res_changed('mod', error=f"删除失败: 有文件被其他程序占用 (可能是游戏或资源管理器) \n{errs[0][0]}")
                else:
                    print(f"已删除 Mod 目录: {path}", flush=True)
                    self._notify_res_changed('mod')
            except Exception as e:
                import traceback
                print(f"删除 Mod {name} 失败: {e}", flush=True)
                print(traceback.format_exc(), flush=True)
                self._notify_res_changed('mod', error=f"删除失败: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return {'error': None}

    def apply_mods(self):
        """应用Mod。"""
        def _run():
            """内部执行相关操作。"""
            from functions.extension.mod.mod_utils import ModManager
            try:
                loaded = ModManager().load_all_mods()
                print(f"Mod 应用完成, 已加载 {len(loaded)} 个")
            except Exception as e:
                print(f"应用 Mod 失败: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return True

    def toggle_single_file(self, raw_name):
        """togglesingle文件相关处理。"""
        from functions.pages.tools.mod_manager_window import _toggle_file
        return _toggle_file(raw_name)

    def delete_single_file(self, raw_name):
        """删除single文件。"""
        from functions.pages.tools.mod_manager_window import _delete_file
        return _delete_file(raw_name)

    def open_mods_dir(self, which):
        """打开Mod目录。"""
        import os
        try:
            if which == "single":
                from functions.pages.tools.mod_manager_window import _get_mod_dir
                d = _get_mod_dir()
            elif which == "addon":
                d = os.path.abspath("addons")
            else:
                d = os.path.abspath("mods")
            if os.path.exists(d):
                os.startfile(d)
                return {'error': None}
            return {'error': f"目录不存在: {d}"}
        except Exception as e:
            return {'error': str(e)}

    def open_mod_manager_window(self):
        """打开Modmanager窗口。"""
        try:
            from functions.pages.tools.mod_manager_window import open_mod_manager_window as _open
            return bool(_open(self.core))
        except Exception as e:
            print(f"打开独立 Mod 管理器失败: {e}")
            return False

    def _open_folder_link(self):
        """内部打开folderlink。"""
        import tkinter as tk
        from tkinter import filedialog, messagebox
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo("选择源文件夹", "请选择要创建链接的源文件夹", parent=root)
            source = filedialog.askdirectory(title="选择源文件夹", parent=root)
            if not source:
                root.destroy()
                return
            messagebox.showinfo("选择目标位置", "请选择链接要放置的目标文件夹", parent=root)
            target = filedialog.askdirectory(title="选择目标文件夹", parent=root)
            if not target:
                root.destroy()
                return
            root.destroy()
            self._create_junction(source, target)
        except Exception as e:
            print(f"创建文件夹链接失败: {e}")

    @staticmethod
    def _create_junction(source_path, target_path):
        """内部创建junction。"""
        import subprocess
        from tkinter import messagebox, Tk
        source_name = os.path.basename(source_path)
        link_path = os.path.join(target_path, source_name)
        if os.path.exists(link_path):
            root = Tk()
            root.withdraw()
            overwrite = messagebox.askyesno(
                "确认覆盖", f"目标位置已存在同名文件夹 '{source_name}', 是否覆盖？", parent=root)
            root.destroy()
            if not overwrite:
                return
        batch_content = f'''@echo off
echo 正在创建文件夹链接...
mklink /J "{link_path}" "{source_path}"
if %errorlevel% equ 0 (
    echo 文件夹链接创建成功！
    echo 源文件夹: {source_path}
    echo 链接位置: {link_path}
    pause
) else (
    echo 创建文件夹链接失败, 请检查权限或路径是否正确
)
'''
        batch_file = os.path.join(_PROJECT_ROOT, "create_link.bat")
        with open(batch_file, "w", encoding="gbk") as f:
            f.write(batch_content)
        subprocess.Popen(
            f'powershell Start-Process "{batch_file}" -Verb runAs', shell=True)

    def quit_app(self):
        """quitapp相关处理。"""
        import os
        try:
            self.window_ref.destroy()
        except Exception:
            pass
        os._exit(0)
        return True

    def _get_web_trigger(self):
        """内部获取Webtrigger。"""
        if not getattr(self, '_web_trigger', None):
            from functions.web_update.web_trigger import WebTrigger
            self._web_trigger = WebTrigger()
        return self._web_trigger

    def _check_dc_config(self):
        """内部检查dc配置。"""
        try:
            from functions.base.config.web_config import get_webnote
            addon_addr = get_webnote('addon_info')[0]
            mod_addr = get_webnote('mod_info')[0]
            if not addon_addr or not mod_addr:
                return '下载中心未配置: 请在 config/web_config.json 中填写 webnote.addon_info.address 和 webnote.mod_info.address'
        except Exception as e:
            return f'读取配置失败: {e}'
        return None

    def _get_cached_list(self, kind):
        """内部获取cached列表。"""
        from functions.pages.app import page_loader as _pl
        if _pl._cloud_sync_cache.get(kind):
            # 命中内存缓存是常态，不要每次打开详情都刷一行日志。
            return _pl._cloud_sync_cache[kind]
        wt = self._get_web_trigger()
        print(f"初始化云端 {kind} 资源...")
        data = (wt.fetch_all_addon_info() if kind == 'addon'
                else wt.fetch_all_mod_info())
        data = data if data else []
        _pl._cloud_sync_cache[kind] = data
        print(f'初始化云端 {kind} 资源完成。')
        return data

    def _get_catalog_tags_style(self, kind):
        """同步获取云端 catalog 标签样式，成功后写入内存缓存。"""
        kind = 'addon' if kind == 'addon' else 'mod'
        try:
            wt = self._get_web_trigger()
            catalog = (wt.fetch_addon_catalog() if kind == 'addon'
                       else wt.fetch_mod_catalog())
            header = catalog.get('header') if isinstance(catalog, dict) else {}
            style = normalize_tags_style((header or {}).get('tags_style'))
            with _CATALOG_TAGS_STYLE_LOCK:
                if len(_CATALOG_TAGS_STYLE_CACHE) > 8:
                    _CATALOG_TAGS_STYLE_CACHE.clear()
                _CATALOG_TAGS_STYLE_CACHE[kind] = (dict(style), time.time())
            return style
        except Exception as e:
            print(f'读取云端 {kind} 标签样式失败: {e}')
            return {}

    def _cached_catalog_tags_style(self, kind):
        """读取标签样式缓存：只读内存/磁盘缓存，缺失时后台预取，不阻塞本地列表。"""
        kind = 'addon' if kind == 'addon' else 'mod'
        now = time.time()
        with _CATALOG_TAGS_STYLE_LOCK:
            hit = _CATALOG_TAGS_STYLE_CACHE.get(kind)
        if hit is not None and now - hit[1] < _CATALOG_TAGS_STYLE_TTL:
            return dict(hit[0])

        style = None
        try:
            wt = self._get_web_trigger()
            note = wt.addon_info if kind == 'addon' else wt.mod_info
            cached = note.read_cached_note_info()
            text = str((cached or {}).get('note_content') or '').strip()
            if text:
                data = json.loads(text)
                header = (
                    data[0]
                    if isinstance(data, list) and data and isinstance(data[0], dict)
                    else {}
                )
                style = normalize_tags_style(header.get('tags_style'))
        except Exception:
            style = None

        stale = hit is None or now - hit[1] >= _CATALOG_TAGS_STYLE_TTL
        if style:
            with _CATALOG_TAGS_STYLE_LOCK:
                _CATALOG_TAGS_STYLE_CACHE[kind] = (dict(style), now)
            if stale:
                # 磁盘缓存先保证首屏可用，过期时再后台拉取最新样式。
                self._prefetch_catalog_tags_style_async(kind)
            return dict(style)
        if hit is not None:
            return dict(hit[0])
        self._prefetch_catalog_tags_style_async(kind)
        return {}

    def _prefetch_catalog_tags_style_async(self, kind):
        """后台更新云端标签样式缓存，让后续进入资源页直接命中。"""
        event = threading.Event()
        with _CATALOG_TAGS_STYLE_LOCK:
            if kind in _CATALOG_TAGS_STYLE_PREFETCH:
                return
            _CATALOG_TAGS_STYLE_PREFETCH.add(kind)
            _CATALOG_TAGS_STYLE_EVENTS[kind] = event

        def _work():
            try:
                self._get_catalog_tags_style(kind)
            except Exception:
                pass
            finally:
                with _CATALOG_TAGS_STYLE_LOCK:
                    _CATALOG_TAGS_STYLE_PREFETCH.discard(kind)
                    _CATALOG_TAGS_STYLE_EVENTS.pop(kind, None)
                event.set()

        threading.Thread(
            target=_work, name=f"faust-tags-style-{kind}", daemon=True
        ).start()

    def get_res_tags_style(self):
        """前端异步补齐资源标签样式：优先等待后台预取，避免重复网络请求。"""
        result = {}
        for kind in ('addon', 'mod'):
            with _CATALOG_TAGS_STYLE_LOCK:
                hit = _CATALOG_TAGS_STYLE_CACHE.get(kind)
                in_flight = kind in _CATALOG_TAGS_STYLE_PREFETCH
                event = _CATALOG_TAGS_STYLE_EVENTS.get(kind)
            if hit is not None and time.time() - hit[1] < _CATALOG_TAGS_STYLE_TTL:
                result[kind] = dict(hit[0])
                continue
            if in_flight:
                if event is not None:
                    event.wait(timeout=15.0)
                with _CATALOG_TAGS_STYLE_LOCK:
                    hit = _CATALOG_TAGS_STYLE_CACHE.get(kind)
                result[kind] = dict(hit[0]) if hit is not None else {}
                continue
            result[kind] = self._get_catalog_tags_style(kind)
        return result

    def get_addon_dep(self, name, kind='addon'):
        """取一个依赖项的基本信息（图标 / 简介 / 版本 / 作者 / 是否已安装）。

        插件和 Mod 共用这一份逻辑：本地同时查 ``addons/`` 与 ``mods/``，因为
        Mod 可以依赖插件（例如 Mod 依赖一个面板插件），反之亦然。名字和目录名
        都可能不一致，按清单里的 ``name`` 反查。云端也同时查两份目录，取不到
        （没网、刚清过缓存、条目还没更新）时降级用本地信息，离线也能看清
        依赖是什么。结果按依赖名做内存缓存（含图标 data URI），资源变更或
        云端目录刷新后整体失效；反复打开详情不会重复扫描文件或访问网络。

        Args:
            name: 依赖项名字（清单里的 name 或目录名）。
            kind: 仅作为兼容参数保留；依赖查询始终跨插件/Mod 两边。

        Returns:
            dict: ``{'ok', 'name', 'dir', 'desc', 'version', 'author',
            'author_links', 'icon', 'source', 'installed', 'permanent',
            'provides'}``。
        """
        import os
        want = str(name or '').strip()
        if not want:
            return {'ok': False, 'error': '缺少依赖名'}
        cache = getattr(self, '_dep_cache', None)
        if cache is not None:
            with self._dep_cache_lock:
                cached = cache.get(want)
            if cached is not None:
                return dict(cached)
        result = {
            'ok': True, 'name': want, 'dir': want, 'desc': '', 'version': '',
            'author': '', 'author_links': [], 'icon': '', 'source': 'none',
            'installed': False, 'permanent': False, 'provides': [],
        }

        # 本地：清单里的 name 和目录名不一定相同，按 name 反查
        try:
            found = _find_local_dep(want)
        except Exception as e:
            found = None
            print(f"查找依赖 {want} 的本地目录失败: {e}")
        if found:
            local_dir, local_info, found_kind = found['dir'], found['info'], found['kind']
            result['installed'] = True
            result['dir'] = local_dir
            result['desc'] = str(local_info.get('desc') or local_info.get('description') or '')
            result['version'] = str(local_info.get('version') or '')
            result['author'] = _fmt_authors(local_info.get('authors'))
            result['author_links'] = _fmt_author_links(local_info.get('authors'))
            result['permanent'] = bool(local_info.get('permanent', False))
            result['provides'] = [str(x) for x in (local_info.get('provides') or [])]
            result['source'] = 'local'
            try:
                result['icon'] = _res_icon_uri(
                    'addons' if found_kind == 'addon' else 'mods', local_dir)
            except Exception:
                pass

        # 云端：两份目录都查（依赖可能跨类型），覆盖简介与版本，图标优先云端
        try:
            cloud_items = list(self._iter_cloud_addons(
                self._get_cached_list('addon'))) + list(self._iter_cloud_addons(
                    self._get_cached_list('mod')))
            for it in cloud_items:
                if str(it.get('name', '')).strip() != want:
                    continue
                if (it.get('desc') or '').strip():
                    result['desc'] = str(it['desc']).strip()
                if (it.get('version') or '').strip():
                    result['version'] = str(it['version']).strip()
                if it.get('authors'):
                    result['author'] = _fmt_authors(it.get('authors'))
                    result['author_links'] = _fmt_author_links(it.get('authors'))
                icon_url = str(it.get('icon_url') or '').strip()
                if icon_url:
                    try:
                        uri = self.get_icon(icon_url, want)
                        if uri:
                            result['icon'] = uri
                    except Exception as e:
                        print(f"取依赖 {want} 的云端图标失败: {e}")
                result['source'] = 'cloud'
                break
        except Exception as e:
            print(f"读取云端依赖目录失败（依赖 {want} 降级用本地信息）: {e}")

        if cache is not None:
            with self._dep_cache_lock:
                cache[want] = dict(result)
        return result

    def get_mod_dep(self, name):
        """取一个 Mod 依赖项的信息；与插件版共用读取逻辑。"""
        return self.get_addon_dep(name, kind='mod')

    def check_item_downloaded(self, kind, name):
        """检查条目downloaded。"""
        import os
        try:
            root = 'addons' if kind == 'addon' else 'mods'
            if not os.path.isdir(root):
                return {'downloaded': False}
            name = str(name)
            for folder in os.listdir(root):
                path = os.path.join(root, folder)
                if not os.path.isdir(path):
                    continue
                if folder == name:
                    return {'downloaded': True}
                try:
                    if kind == 'mod':
                        from functions.extension.mod import load_mod_info
                        normalized = load_mod_info(path)
                        if normalized is None:
                            continue
                        info = normalized.as_dict()
                    else:
                        info_file = os.path.join(path, 'addon_info.json')
                        if not os.path.isfile(info_file):
                            continue
                        info = read_json(info_file)
                    local_name = str(info.get('name', '')).strip()
                    if local_name == name:
                        return {'downloaded': True}
                except Exception:
                    continue
            return {'downloaded': False}
        except Exception as e:
            return {'downloaded': False, 'error': str(e)}

    def get_addon_list(self):
        """获取插件列表。"""
        try:
            return {
                'pages': self._get_cached_list('addon'),
                'tags_style': self._get_catalog_tags_style('addon'),
                'error': None,
            }
        except Exception as e:
            return {'pages': [], 'tags_style': {}, 'error': str(e)}

    def get_mod_list(self):
        """获取Mod列表。"""
        try:
            return {
                'pages': self._get_cached_list('mod'),
                'tags_style': self._get_catalog_tags_style('mod'),
                'error': None,
            }
        except Exception as e:
            return {'pages': [], 'tags_style': {}, 'error': str(e)}

    def increase_download_count(self, kind, name):
        """increase下载计数相关处理。"""
        try:
            wt = self._get_web_trigger()

            if kind == 'addon':
                wt.add_download_number_addon(name)
            else:
                wt.add_download_number_mod(name)
            return True
        except Exception as e:
            print(f"上传下载计数失败: {e}")
            return False

    @staticmethod
    def _iter_cloud_addons(pages):
        """遍历云端插件列表里的所有条目。

        云端 note 的原始结构是分页数组：第 0 页是元信息
        （``{"total_page": 3, "total_addons": 12}``），后面每一页直接是条目数组。
        这里同时兼容「页是列表」和「页是带 items 的字典」两种写法，
        免得以后再改一次云端格式就在这里炸 ``'list' object has no attribute 'get'``。
        """
        for page in (pages or []):
            if isinstance(page, dict):
                items = page.get('items')
                if not isinstance(items, list):
                    continue
            elif isinstance(page, list):
                items = page
            else:
                continue
            for item in items:
                if isinstance(item, dict):
                    yield item

    @staticmethod
    def _cloud_addon_item(pages, name):
        """在云端插件列表里按名字找一条条目。"""
        want = str(name).strip()
        for item in AppApi._iter_cloud_addons(pages):
            if str(item.get('name', '')).strip() == want:
                return item
        return None

    def _install_cloud_archive(self, kind, name, url, local_dir, download_task, log,
                               *, reload_addons=True, cancel=None, gui=None):
        """下载并解包到临时位置，再验证和提交安装。"""
        from functions.web_update.zeroasso_download import download_and_extract_mod

        def cancelled():
            return ((gui is not None and not gui.is_downloading)
                    or self._dl_was_cancelled(download_task)
                    or (cancel is not None and cancel()))

        if cancelled():
            return False
        with tempfile.TemporaryDirectory(
                prefix='download_',
                dir=self._cache_temp_dir('download_tmp'),
                ignore_cleanup_errors=True) as staging:
            unpacked = os.path.join(staging, 'package')
            os.mkdir(unpacked)
            if gui is None:
                gui = HeadlessDownloadGUI(unpacked, auto_start=False, task=name,
                                          download_task=download_task)
            self._dl_register(gui)
            try:
                ok = download_and_extract_mod(gui, unpacked, [
                    {'url': url, 'name': name, 'temp_filename': 'download.7z'},
                ])
                if not ok or cancelled():
                    log(f'{name} 下载或解压失败，或已取消')
                    return False
                info_names = (('mod_info.json', 'pack.json') if kind == 'mod'
                              else (f'{kind}_info.json',))
                target = self._find_manifest_dir(unpacked, info_names, preferred_name=name)
                if target is None:
                    raise ValueError(f"压缩包中未找到 {' / '.join(info_names)}")
                package_name = self._resource_package(target, kind)
                if local_dir is None:
                    existing = _find_local_dep(name, kind)
                    if existing is None and target != unpacked:
                        existing = _find_local_dep(package_name, kind)
                    local_dir = existing['dir'] if existing else (
                        name if kind == 'mod' and target == unpacked else package_name)
                if not self._install_staged_resource(
                        kind, target, local_dir, cancelled=cancelled):
                    return False
            except (OSError, ValueError) as exc:
                log(f'{name} 安装失败: {exc}')
                return False
            finally:
                self._dl_release(gui)
        deferred = (kind == 'addon'
                    and self._is_live_permanent_addon(local_dir or name))
        if kind == 'addon' and reload_addons and not deferred:
            # 只重载新插件，并连带重载依赖它的插件；不再全量卸载重跑。
            reload_one = getattr(self, '_reload_addon_async', None)
            if reload_one is not None:
                # 实际落盘目录可能和云端显示名不同（重装时尤其明显）。
                reload_one(local_dir or name, notify=False)
            else:
                self._reload_addons_async(notify=False)
        elif deferred:
            log(f'{name} 是运行中的底层依赖插件，更新已落盘，重启启动器后生效')
        log(f'{name} 安装完成')
        return True

    def _install_addon_sync(self, name, url, pages, chain=(), log=print,
                            local_dir=None, download_task=None, gui=None):
        """同步安装插件，先补齐云端声明的依赖。"""
        if self._dl_was_cancelled(download_task):
            return False
        chain = (*chain, name)
        item = self._cloud_addon_item(pages, name)
        for dep in _normalize_requires(item.get('requires') if item else None):
            if dep in chain:
                log(f'插件 {name} 的依赖出现环: {" -> ".join([*chain, dep])}，跳过 {dep}')
                continue
            if self.check_item_downloaded('addon', dep).get('downloaded'):
                log(f'依赖 {dep} 已安装')
                continue
            dep_url = self._resource_download_url(self._cloud_addon_item(pages, dep))
            if not dep_url:
                log(f'依赖 {dep} 在云端找不到下载地址，放弃安装 {name}')
                return False
            log(f'先安装 {name} 的依赖 {dep}')
            if not self._install_addon_sync(
                    dep, dep_url, pages, chain, log, download_task=download_task):
                log(f'依赖 {dep} 安装失败，放弃安装 {name}')
                return False
        return self._install_cloud_archive('addon', name, url, local_dir, download_task, log, gui=gui)

    def _install_mod_sync(self, name, url, addon_pages, mod_pages,
                          chain=(), log=print, local_dir=None, download_task=None, gui=None):
        """同步安装 Mod，兼容 Mod 和插件依赖。"""
        if self._dl_was_cancelled(download_task):
            return False
        chain = (*chain, name)
        item = self._cloud_addon_item(mod_pages, name)
        for dep in _normalize_requires(item.get('requires') if item else None):
            if dep in chain:
                log(f'Mod {name} 的依赖出现环: {" -> ".join([*chain, dep])}，跳过 {dep}')
                continue
            if _find_local_dep(dep) is not None:
                log(f'依赖 {dep} 已安装')
                continue

            dep_item = self._cloud_addon_item(mod_pages, dep)
            dep_kind = 'mod'
            if dep_item is None:
                dep_item = self._cloud_addon_item(addon_pages, dep)
                dep_kind = 'addon'
            dep_url = self._resource_download_url(dep_item)
            if not dep_url:
                log(f'依赖 {dep} 在云端找不到下载地址，放弃安装 {name}')
                return False
            log(f'先安装 {name} 的依赖 {dep}（{dep_kind}）')
            if dep_kind == 'addon':
                ok = self._install_addon_sync(
                    dep, dep_url, addon_pages, chain, log, download_task=download_task)
            else:
                ok = self._install_mod_sync(
                    dep, dep_url, addon_pages, mod_pages, chain, log, download_task=download_task)
            if not ok:
                log(f'依赖 {dep} 安装失败，放弃安装 {name}')
                return False
        return self._install_cloud_archive('mod', name, url, local_dir, download_task, log, gui=gui)

    def install_required_addon(self, name):
        """给「必需插件」检查用的下载器：从云端条目装一个插件。

        和用户在资源页点安装走同一条链路（``_install_addon_sync``），
        所以它自己声明的依赖也会一并补齐。云端暂时没有条目就返回 False，
        由调用方记日志、让对应功能降级，不阻塞启动。
        """
        want = str(name or '').strip()
        if not want:
            return False
        try:
            pages = self._get_cached_list('addon')
        except Exception as exc:
            print(f'读取云端插件列表失败（{want}）: {exc}')
            return False
        item = self._cloud_addon_item(pages, want)
        url = self._resource_download_url(item)
        if not url:
            print(f'云端没有插件 {want} 的下载地址，跳过自动安装')
            return False
        ok = bool(self._install_addon_sync(want, url, pages))
        if ok:
            # 必需插件自动补齐不经过下载抽屉，成功后同样记一次下载。
            try:
                self._get_web_trigger().add_download_number_addon(want)
            except Exception as exc:
                print(f'必需插件 {want} 下载次数上报失败: {exc}')
        return ok

    # ---- 下载抽屉 ----
    def _dl_register(self, gui):
        task = gui.download_task
        if task is None:
            return
        with self._dl_lock:
            self._dl_guis[task].append(gui)
            if task in self._dl_cancelled:
                gui.is_downloading = False

    def _dl_release(self, gui):
        task = gui.download_task
        if task is None:
            return
        with self._dl_lock:
            self._dl_guis[task].remove(gui)

    def _dl_was_cancelled(self, task):
        with self._dl_lock:
            return task in self._dl_cancelled

    def cancel_download(self, kind, name, download_id):
        """取消一次下载。任务可能仍在读取目录或安装依赖。"""
        task = (kind, name, str(download_id or ''))
        with self._dl_lock:
            guis = self._dl_guis.get(task)
            if guis is None:
                return False
            self._dl_cancelled.add(task)
            for gui in guis:
                gui.is_downloading = False
        return True

    def _queue_resource_download(self, kind, name, url, local_dir, download_id):
        task = (kind, name, str(download_id or ''))
        with self._dl_lock:
            if any(active[:2] == task[:2] for active in self._dl_guis):
                return False
            self._dl_guis[task] = []

        def _run():
            ok = False
            text = f'{name} 安装失败'

            def report(message):
                nonlocal text
                text = str(message)
                print(text)

            try:
                addon_pages = mod_pages = None
                try:
                    addon_pages = self._get_cached_list('addon')
                    if kind == 'mod':
                        mod_pages = self._get_cached_list('mod')
                except Exception as exc:
                    print(f'读取云端目录失败（将跳过相应的依赖解析）: {exc}')
                if kind == 'addon':
                    ok = self._install_addon_sync(
                        name, url, addon_pages, log=report, local_dir=local_dir, download_task=task)
                else:
                    ok = self._install_mod_sync(
                        name, url, addon_pages, mod_pages, log=report, local_dir=local_dir,
                        download_task=task)
                if ok:
                    self._notify_res_changed(kind)
            except Exception as exc:
                text = f'{name} 安装失败: {exc}'
            finally:
                with self._dl_lock:
                    cancelled = task in self._dl_cancelled
                    self._dl_cancelled.discard(task)
                    self._dl_guis.pop(task, None)
                if ok:
                    event, text = 'completed', f'{name} 安装完成'
                elif cancelled:
                    event, text = 'cancelled', f'{name} 已取消下载'
                else:
                    event = 'failed'
                self._push_event(event, {
                    'task': name, 'download_kind': kind,
                    'download_id': task[2], 'text': text,
                })

        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception:
            with self._dl_lock:
                self._dl_guis.pop(task, None)
                self._dl_cancelled.discard(task)
            raise
        return True

    def download_api_version(self):
        """下载 API 版本，供前端判断是否支持任务 ID / 依赖预下载。

        旧版后端只有 ``download_addon(name, url)``，新版接受
        ``local_dir`` 与 ``download_id``。前端先问版本，旧版就退回两参数
        调用，避免直接抛 ``TypeError: takes 3 positional arguments``。
        """
        return 2

    def download_addon(self, name, url, local_dir=None, download_id=''):
        """从下载中心安装插件及其依赖。"""
        return self._queue_resource_download('addon', name, url, local_dir, download_id)

    def download_mod(self, name, url, local_dir=None, download_id=''):
        """从下载中心安装 Mod 及其依赖。"""
        return self._queue_resource_download('mod', name, url, local_dir, download_id)

    def get_icon(self, icon_url, item_name):
        """取一个 addon / mod 的图标，返回 ``data:image/png;base64,...``。

        下载走 :mod:`functions.base.common.icon_fetch`：直连（图标 URL 被第三方
        解析器包过一层，本身就会 302 到文件）+ Range 多连接并发 + 落盘前缩略。
        只有直连拿到的不是图片时（例如传入的是裸的蓝奏分享页），才回退到
        ``lanzou_utils.GetWithDirectLink`` 的完整解析链路。

        落盘的都是 ≤160px 的缩略图，老缓存里 1 MB 级的原图会在命中时顺手缩小，
        所以前端拿到的 base64 从 1.4 MB 级别降到几十 KB。
        """
        if not icon_url:
            # 没有图标下载链接
            return ''
        
        from functions.base.common import icon_cache, icon_fetch

        # 将存放的缓存图标的位置
        cache_dir = os.path.join(_PROJECT_ROOT, 'cache', 'icons')
        os.makedirs(cache_dir, exist_ok=True)

        # 根据缓存找图片（如果有就会返回真实地址）
        icon_path = icon_cache.find_cached_icon(icon_url, item_name, cache_dir)

        if icon_path and os.path.exists(icon_path):
            # 老缓存是原图，顺手瘦身一次；之后固定走小图
            icon_fetch.shrink_file(icon_path)
        else:
            if icon_cache.icon_failed_recently(icon_url):
                # 这个链接并不成功。
                return ''

            # 核心下载
            data = icon_fetch.download_image(icon_url, timeout=15)
            
            if not (data and icon_cache.looks_like_image(data)):
                # 下载失败，兜底。
                data = self._icon_via_lanzou(icon_url)

            if data and icon_cache.looks_like_image(data):
                # 同一个 item 只保留一份缓存: url 变了也不会再多存一个文件
                icon_path = icon_cache.save_icon(data, icon_url, item_name, cache_dir)
                if not icon_path:
                    # 保存失败，可能是图标在缓存已有完全相同的内容
                    icon_cache.note_icon_failure(icon_url)
                    return ''
                icon_cache.note_icon_success(icon_url)
                # 成功！
            else:
                icon_cache.note_icon_failure(icon_url)
                return ''
        # 这里供前端直接读用。
        return icon_fetch.data_uri(icon_path)

    def _icon_via_lanzou(self, icon_url):
        """兜底：走蓝奏分享页解析链路下载图标（慢，只在直连失败时用）。"""
        from functions.base.common import icon_cache
        try:
            from functions.web_update.lanzou_utils import GetWithDirectLink
            r = GetWithDirectLink(
                icon_url,
                accept=lambda resp: resp.status_code == 200
                and icon_cache.looks_like_image(resp.content),
                timeout=15, verify=False)
        except Exception:
            return None
        if r is not None and r.status_code == 200 and icon_cache.looks_like_image(r.content):
            return r.content
        return None

    def start_auto_translate(self, source, target, blacklist):
        """启动auto翻译。"""
        def _run():
            """内部执行相关操作。"""
            try:
                from functions.translate.auto_translate import auto_translate
                def progress_cb(percent, msg):
                    """进度cb相关处理。"""
                    try:
                        # self.window_ref 在某些路径是 dict, 直接 .evaluate_js 会
                        # AttributeError 并被吞掉; 统一取 win 并走 JS 队列
                        win = self.window_ref.get("win") if self.window_ref else None
                        _push_js_to(
                            win,
                            "window.__onEvent('translate_progress', {percent:" +
                            str(percent) + ",message:" + json.dumps(msg) + "})")
                    except Exception:
                        pass
                auto_translate(source, target, blacklist, progress_callback=progress_cb)
            except Exception as e:
                print(f"自动汉化失败: {e}")
        threading.Thread(target=_run, daemon=True).start()
        return True

    def get_changelog(self):
        """获取changelog（等待最新 version_info，失败时回退本地 CHANGELOG）。"""
        try:
            from functions.pages.notice.version_notify import load_version_info_text
            from json import loads
            text, _used_cache = load_version_info_text()
            if text.strip():
                info = loads(text)
                versions = info.get('versions', {})
                if versions:
                    def _ver_key(v):
                        """内部ver键相关处理。"""
                        nums = []
                        for seg in str(v).lstrip('vV').split('.'):
                            n = ''
                            for ch in seg:
                                if ch.isdigit():
                                    n += ch
                                else:
                                    break
                            nums.append(int(n) if n else 0)
                        return tuple(nums)
                    ordered = sorted(versions.keys(), key=_ver_key, reverse=True)
                    blocks = []
                    for ver in ordered:
                        entry = versions.get(ver, {}) or {}
                        desc = (entry.get('description') or '').strip()
                        if not desc:
                            continue
                        date = entry.get('date') or entry.get('data') or ''
                        time = ((' (' + str(date) + ')') if date else '')
                        lines = desc.split('\n')
                        lines[0] = lines[0] + ' ' + time # type: ignore
                        blocks.append('\n'.join(lines))
                    if blocks:
                        return ('\n'+60*'-'+'\n').join(blocks)
        except Exception as e:
            print(f"云端更新内容获取失败, 使用本地 CHANGELOG: {e}")
        for candidate in (
            os.path.join(_PROJECT_ROOT, "CHANGELOG.md"),
            os.path.join(_PROJECT_ROOT, "_internal", "CHANGELOG.md"),
        ):
            if os.path.isfile(candidate):
                try:
                    with open(candidate, encoding="utf-8") as f:
                        return f.read()
                except Exception:
                    return ""
        return ""

    def get_random_recommend(self):
        """获取randomrecommend。"""
        import random
        items = []
        try:
            for page in self._get_cached_list('addon'): # type: ignore
                for it in page:
                    if not it.get("disabled"):
                        items.append((it, "addon"))
            for page in self._get_cached_list('mod'): # type: ignore
                for it in page:
                    if not it.get("disabled"):
                        items.append((it, "mod"))
        except Exception as e:
            print(f"获取推荐失败: {e}")
        if not items:
            return {"kind": None, "item": None, "error": "暂无可用推荐"}
        kind, item = random.choice(items)
        return {
            "kind": kind,
            "item": {
                "name": item.get("name", "未知"),
                "desc": item.get("desc", ""),
                "icon_url": item.get("icon_url", ""),
                "version": item.get("version", ""),
                "download_count": item.get("download_count", 0),
                "authors": item.get("authors", {}),
                "url": item.get("dowload_url") or item.get("download_url", ""),
            },
            "error": None,
        }

    def refresh_cloud_list(self, kind='both'):
        """刷新cloud列表。"""
        try:
            from functions.pages.app import page_loader as _pl
            from functions.webFunc.Webnote import memo_clear
            kinds = ['addon', 'mod'] if kind in ('both', None, '') else [str(kind)]
            for k in kinds:
                _pl._cloud_sync_cache[k] = None
            cache = getattr(self, '_dep_cache', None)
            if cache is not None:
                with self._dep_cache_lock:
                    cache.clear()
            memo_clear()
            wt = self._get_web_trigger()
            counts = {}
            for k in kinds:
                data = (wt.fetch_all_addon_info(allow_refresh=True) if k == 'addon'
                        else wt.fetch_all_mod_info(allow_refresh=True))
                data = data or []
                _pl._cloud_sync_cache[k] = data
                counts[k] = sum(len(p) for p in data)
            print(f"[DownloadCenter] 已从云端刷新: {counts}")
            return {'ok': True, 'counts': counts, 'error': None}
        except Exception as e:
            print(f"[DownloadCenter] 云端刷新失败: {e}")
            return {'ok': False, 'counts': {}, 'error': str(e)}

    def check_update(self):
        """检查更新。"""
        try:
            from json import loads
            from functions.base.config.settings_manager import get_settings_manager
            from functions.pages.notice.version_notify import load_version_info_text
            sm = get_settings_manager()
            current = str(sm.get_setting('version_info') or '')
            text, _used_cache = load_version_info_text(allow_refresh=True)
            if not text.strip():
                return {'current': current, 'has_update': False, 'error': '未配置版本信息'}
            info = loads(text)
            latest = str(info.get('latest_release_version') or '').strip()
            from functions.base.config.version_compare import (
                is_newer_version, lookup_version_entry,
            )
            entry = lookup_version_entry(info.get('versions'), latest) if latest else {}
            return {
                'current': current,
                'latest': latest,
                'has_update': bool(latest and is_newer_version(latest, current)),
                'description': entry.get('description', ''),
                'date': entry.get('data') or entry.get('date', ''),
                'bilibili_url': entry.get('url', ''),
                'error': None,
            }
        except Exception as e:
            return {'error': str(e)}

    def _push_event(self, event, data=None):
        """内部推送事件。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is None:
                return False
            payload = json.dumps(data if data is not None else {}, ensure_ascii=False)
            # 统一走队列 + 任务超时: 直接 evaluate_js 无超时, 一旦 WebView2
            # 卡死会让调用方线程永远挂起 (通常还是 UI/桥接线程)。
            _push_js_to(win, "window.__onEvent(%s, %s)" % (json.dumps(str(event)), payload))
            return True
        except Exception as e:
            print(f"[PushEvent] {event} 失败: {e}")
            return False

    def push_version_modal(self, payload):
        """推送版本modal。"""
        try:
            win = self.window_ref.get("win") if self.window_ref else None
            if win is None:
                return False
            self._version_payload = dict(payload or {})
            _push_js_to(
                win,
                "window.__onVersionModal(%s)" % json.dumps(payload, ensure_ascii=False))
            return True
        except Exception as e:
            print(f"[Update] 推送应用内模态窗口失败: {e}")
            return False

    def get_version_modal(self):
        """获取版本modal（手动打开时等待最新 version_info，失败回退本地缓存）。"""
        try:
            from functions.pages.notice.version_notify import manual_payload
            payload = manual_payload()
            self._version_payload = dict(payload)
            return payload
        except Exception as e:
            print(f"[Update] 读取版本信息失败: {e}")
            return {'error': str(e), 'has_update': False, 'can_update': False, 'forced': False}

    def _get_notice_manager(self):
        """获取公告管理器实例。"""
        with self._notice_lock:
            if self._notice_manager is None:
                from functions.pages.notice.notice import AppNoticeManager
                self._notice_manager = AppNoticeManager()
            return self._notice_manager

    def get_notices(self, allow_refresh=False):
        """返回云端公告和本地已读状态。

        Args:
            allow_refresh: True 时强制跳过笔记缓存重新拉云端。

        Returns:
            dict: ``{'ok', 'notices', 'unread_count', 'error'}``。
        """
        try:
            manager = self._get_notice_manager()
            if allow_refresh:
                manager.load_data(allow_refresh=True)
            notices = manager.get_notices()
            return {
                'ok': True,
                'notices': notices,
                'unread_count': sum(
                    1 for item in notices if not item.get('is_read')),
                'error': manager.last_load_error or None,
            }
        except Exception as e:
            print(f"[Notice] 读取公告失败: {e}")
            return {
                'ok': False,
                'notices': [],
                'unread_count': 0,
                'error': str(e),
            }

    def mark_notice_read(self, notice_id):
        """持久化一个已展示公告的已读状态。

        Returns:
            dict: ``{'ok': bool, 'id': str, 'error': str|None}``。
        """
        try:
            manager = self._get_notice_manager()
            ok = manager.mark_read(notice_id)
            return {
                'ok': ok,
                'id': str(notice_id or '').strip(),
                'error': None if ok else '公告不存在或已读状态写入失败',
            }
        except Exception as e:
            print(f"[Notice] 写入公告已读状态失败: {e}")
            return {'ok': False, 'id': str(notice_id or ''), 'error': str(e)}

    def start_version_update(self):
        """启动版本更新。"""
        try:
            from functions.pages.notice.version_notify import (
                collect_version_info, start_version_download,
            )
            payload = dict(getattr(self, '_version_payload', None) or {})
            url = str(payload.get('url') or '').strip()
            version = str(payload.get('latest') or '').strip()
            if not url:
                # 没有可信 URL（首次启动未拿到或上次下载失败已清空缓存）时，
                # 必须重新拉云端最新版本条目，不能反复重试旧地址。
                info = collect_version_info(allow_refresh=True)
                entry = info.get('entry') or {}
                url = str(entry.get('url') or entry.get('bilibili_url') or '').strip()
                version = str(info.get('latest') or version).strip()
                if not url:
                    return {'ok': False, 'error': '获取最新下载地址失败, 请检查网络后重试'}
                payload['url'] = url
                payload['latest'] = version
                self._version_payload = payload

            def _push(data):
                """内部推送相关操作。"""
                if isinstance(data, dict) and data.get('stage') == 'error':
                    # 下载失败后清空缓存，下一次点击“重新下载”会重新获取云端地址。
                    self._version_payload = None
                self._push_event('version_update', data)

            ok = start_version_download(version, url, _push)
            if not ok:
                return {'ok': False, 'error': '更新包正在下载中, 请稍候'}
            return {'ok': True, 'error': None}
        except Exception as e:
            print(f"[Update] 启动下载失败: {e}")
            return {'ok': False, 'error': str(e)}

    def get_translation_status(self):
        """获取翻译状态。"""
        import os
        game_path = ''
        try:
            from functions.base.config.settings_manager import get_settings_manager
            game_path = str(get_settings_manager().get_setting('game_path') or '')
        except Exception:
            pass
        if not game_path or not os.path.isdir(game_path):
            return {'status': 'no_game', 'label': '游戏未配置'}
        from functions.web_update.translation_source import get_translation_dir_name
        lang_dir = os.path.join(game_path, 'LimbusCompany_Data', 'lang', get_translation_dir_name())
        if not os.path.isdir(lang_dir):
            return {'status': 'not_installed', 'label': '未安装'}
        try:
            count = len([f for f in os.listdir(lang_dir) if not f.startswith('.')])
            if count == 0:
                return {'status': 'empty', 'label': '空目录'}
            return {'status': 'installed', 'label': f'已安装 ({count} 项)'}
        except Exception:
            return {'status': 'error', 'label': '无法读取'}

    def get_font_info(self):
        """获取字体信息。"""
        import os
        result = {}
        for kind in ('context', 'title'):
            path = os.path.join('assets', 'Font', kind, 'ChineseFont.ttf')
            exists = os.path.exists(path)
            result[kind] = {
                'exists': exists,
                'size': os.path.getsize(path) if exists else 0,
                'path': path,
            }
        return result

    def get_font_data(self, kind):
        """获取字体数据。"""
        import os
        try:
            if kind not in ('context', 'title'):
                return {'uri': ''}
            path = os.path.join('assets', 'Font', kind, 'ChineseFont.ttf')
            if not os.path.exists(path) or os.path.getsize(path) == 0:
                return {'uri': ''}
            if os.path.getsize(path) > 20 * 1024 * 1024:
                return {'uri': '', 'error': '字体文件过大, 无法预览'}
            with open(path, 'rb') as f:
                b64 = base64.b64encode(f.read()).decode('ascii')
            return {'uri': 'data:font/ttf;base64,' + b64}
        except Exception as e:
            return {'uri': '', 'error': str(e)}

    def upload_font(self, kind, file_data_b64):
        """upload字体相关处理。"""
        import base64 as _b64
        try:
            if kind not in ('context', 'title'):
                return {'error': '无效的字体类型'}
            dest = os.path.join('assets', 'Font', kind, 'ChineseFont.ttf')
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            data = _b64.b64decode(file_data_b64)
            with open(dest, 'wb') as f:
                f.write(data)
            return {'error': None, 'size': len(data)}
        except Exception as e:
            return {'error': str(e)}

    def delete_font(self, kind):
        """删除字体。"""
        import os
        try:
            if kind not in ('context', 'title'):
                return {'error': '无效的字体类型'}
            dest = os.path.join('assets', 'Font', kind, 'ChineseFont.ttf')
            if os.path.exists(dest):
                os.remove(dest)
            return {'error': None}
        except Exception as e:
            return {'error': str(e)}

    def generate_gradient_text(self, text, start_color, end_color, gradient_rate=2.0):
        """generategradient文本相关处理。"""
        try:
            from functions.fancy.dialog_colorful import apply_color_gradient_custom
            result = apply_color_gradient_custom(text, start_color, end_color, float(gradient_rate))
            return {'result': result, 'error': None}
        except Exception as e:
            return {'result': '', 'error': str(e)}

_k32 = None
_PROCESSENTRY32W = None
_MODULEENTRY32W = None

def _init_win32_proc():
    """内部初始化win32proc。"""
    global _k32, _PROCESSENTRY32W, _MODULEENTRY32W
    if _k32 is not None:
        return _k32
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        """PROCESSENTRY32W类。"""
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    class MODULEENTRY32W(ctypes.Structure):
        """MODULEENTRY32W类。"""
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("th32ModuleID", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("GlblcntUsage", wintypes.DWORD),
            ("ProccntUsage", wintypes.DWORD),
            ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)),
            ("modBaseSize", wintypes.DWORD),
            ("hModule", wintypes.HMODULE),
            ("szModule", ctypes.c_wchar * 256),
            ("szExePath", ctypes.c_wchar * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                               wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    k32.ProcessIdToSessionId.restype = wintypes.BOOL
    k32.Module32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MODULEENTRY32W)]
    k32.Module32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MODULEENTRY32W)]
    _PROCESSENTRY32W = PROCESSENTRY32W
    _MODULEENTRY32W = MODULEENTRY32W
    _k32 = k32
    return k32

def _find_process_pids(image_name):
    """内部查找进程pids。"""
    try:
        k32 = _init_win32_proc()
        import ctypes
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap:
            return []
        pids = []
        try:
            assert _PROCESSENTRY32W is not None
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            target = str(image_name).lower()
            while ok:
                if entry.szExeFile.lower() == target:
                    pids.append(int(entry.th32ProcessID))
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        return pids
    except Exception:
        return []

def _terminate_pid(pid):
    """内部结束pid。"""
    try:
        k32 = _init_win32_proc()
        h = k32.OpenProcess(0x0001, False, int(pid))
        if h:
            ok = bool(k32.TerminateProcess(h, 1))
            k32.CloseHandle(h)
            if ok:
                return True
    except Exception:
        pass
    try:
        import subprocess
        r = subprocess.run(['taskkill', '/F', '/T', '/PID', str(int(pid))],
                           capture_output=True, creationflags=0x08000000)
        return r.returncode == 0
    except Exception:
        return False

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

def _process_image_path(pid):
    """内部进程图片路径相关处理。"""
    try:
        k32 = _init_win32_proc()
        import ctypes
        h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            size = ctypes.c_ulong(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value or ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""

def _process_session_id(pid):
    """内部进程sessionid相关处理。"""
    try:
        k32 = _init_win32_proc()
        import ctypes
        sid = ctypes.c_ulong(0)
        if k32.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return None

def _same_path(a, b):
    """内部same路径相关处理。"""
    if not a or not b:
        return False
    try:
        if os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b)):
            return True
    except Exception:
        pass
    try:
        sa, sb = os.stat(a), os.stat(b)
        return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)
    except Exception:
        return False

def _expected_game_exe():
    """内部expected游戏程序相关处理。"""
    try:
        from functions.hook.paths import get_game_path
        root = str(get_game_path() or "")
        if root:
            return os.path.join(root, "LimbusCompany.exe")
    except Exception:
        pass
    return ""

_game_pid_log = {"kept": None, "rejected": None}

def _game_process_pids():
    """内部游戏进程pids相关处理。"""
    pids = _find_process_pids("LimbusCompany.exe")
    if not pids:
        if _game_pid_log["kept"]:
            print("[Game] LimbusCompany.exe 已不在运行")
        _game_pid_log.update(kept=None, rejected=None) # type: ignore
        return []

    own_pid = os.getpid()
    expected = _expected_game_exe()
    own_session = _process_session_id(own_pid)
    kept, detail, rejected = [], [], []
    for pid in pids:
        if pid == own_pid:
            rejected.append(f"[Game] 跳过 PID {pid}: 这是启动器自己, 不是游戏")
            continue
        sid = _process_session_id(pid)
        if own_session is not None and sid is not None and sid != own_session:
            rejected.append(f"[Game] 跳过 PID {pid}: 位于其它 Windows 会话 "
                            f"(会话 {sid}, 本会话 {own_session}) —— 本会话关不掉它")
            continue
        image = _process_image_path(pid)
        if expected and image and not _same_path(image, expected):
            rejected.append(f"[Game] 跳过 PID {pid}: 映像是 {image}, 与配置的游戏 "
                            f"({expected}) 不一致 —— 同名残留进程/别的副本")
            continue
        kept.append(pid)
        detail.append(f"{pid} ({image or '路径未知'})")

    if kept != _game_pid_log["kept"] or rejected != _game_pid_log["rejected"]:
        for line in rejected:
            print(line)
        if kept:
            print(f"[Game] 认定本机游戏正在运行: PID {', '.join(detail)}")
        elif _game_pid_log["kept"]:
            print("[Game] 本机游戏已退出 (可能只剩同名残留进程)")
        _game_pid_log.update(kept=kept, rejected=rejected) # type: ignore
    return kept

def _any_game_process_running():
    """内部any游戏进程running相关处理。"""
    own_pid = os.getpid()
    return any(pid != own_pid for pid in _find_process_pids("LimbusCompany.exe"))

def _game_process_running():
    """内部游戏进程running相关处理。"""
    return bool(_game_process_pids())


def _process_module_names(pid):
    """列出目标进程已加载的模块名（含扩展名，失败返回空列表）。"""
    try:
        k32 = _init_win32_proc()
        import ctypes
        snap = k32.CreateToolhelp32Snapshot(0x00000008 | 0x00000010, int(pid))
        if not snap:
            return []
        names = []
        try:
            assert _MODULEENTRY32W is not None
            entry = _MODULEENTRY32W()
            entry.dwSize = ctypes.sizeof(_MODULEENTRY32W)
            if not k32.Module32FirstW(snap, ctypes.byref(entry)):
                return []
            while True:
                names.append(str(entry.szModule))
                if not k32.Module32NextW(snap, ctypes.byref(entry)):
                    break
        finally:
            k32.CloseHandle(snap)
        return names
    except Exception:
        return []


def _game_loaded_module_names():
    """本机游戏进程已加载的模块名（小写去重）。

    这里不经过游戏路径校验：自动更新只需要知道“某个 LimbusCompany.exe 正
    加载着插件 DLL”，即使设置里的游戏路径和实际运行副本不一致，也不能
    误判成没占用、然后把目录换掉。
    """
    names = set()
    own_pid = os.getpid()
    for pid in _find_process_pids("LimbusCompany.exe"):
        if pid == own_pid:
            continue
        names.update(str(name).lower() for name in _process_module_names(pid))
    return names

_game_state = {"alive": False, "busy": False, "observed": None}

def _update_game_state(alive, busy, seed=False):
    """内部更新游戏状态。"""
    snapshot = (bool(alive), bool(busy))
    previous = _game_state["observed"]
    _game_state["observed"] = snapshot
    if seed or previous == snapshot:
        return False
    _game_state["alive"], _game_state["busy"] = snapshot
    return True

_EXIT_SEEN = {}
"""pid -> 连续几次看到「窗口没了、进程还在」, 用来抓退出阶段的卡死。"""

_WINDOW_SEEN = set()
"""见过的「出过窗口」的 pid: 只有它们消失后才可能是退出卡死。"""

_HANG_SEEN = {}
"""pid -> 连续几次看到「窗口还在但没响应」, 够久就替用户结束进程。"""

_HANG_KILLED = set()
"""已经因为持续无响应被结束掉的 pid。"""

_IDLE_SEEN = {}
"""pid -> 连续几次轮询「窗口没响应且 CPU 时间一格没涨」。"""

_IDLE_PREV = {}
"""pid -> 上一次读到的进程 CPU 秒数。"""

_IDLE_CPU_STEP = 0.05
"""两次轮询之间 CPU 至少该涨这么多秒; 低于它就算「停住了」。"""


def _idle_count(pid):
    """窗口没响应的前提下, 看 CPU 时间还在不在动, 返回连续「不动」的次数。

    光看 ``IsHungAppWindow`` 会把「加载场景 / 编译着色器」也算成卡死 —— 那时候
    窗口同样不回消息, 但 CPU 是满的。真卡死正好相反: 消息停了, CPU 也不动。
    这只是诊断信号，不能据此证明死锁或存档已完成。
    """

    try:
        from functions.base.game import hang_probe

        now = hang_probe.cpu_seconds(pid)
    except Exception:
        return 0
    prev = _IDLE_PREV.get(pid)
    _IDLE_PREV[pid] = now
    if now < 0 or prev is None or prev < 0:
        return 0
    if now - prev < _IDLE_CPU_STEP:
        _IDLE_SEEN[pid] = _IDLE_SEEN.get(pid, 0) + 1
    else:
        _IDLE_SEEN[pid] = 0
    return _IDLE_SEEN[pid]


def _monitor_game_process(window_ref):
    """内部monitor游戏进程相关处理。"""
    def _push(event, data=None):
        """内部推送相关操作。"""
        try:
            win = window_ref.get("win")
            if win is None:
                return
            payload = json.dumps(data or {}, ensure_ascii=False)
            _push_js_to(win, f"window.__onEvent({json.dumps(event)}, {payload})")
        except Exception:
            pass

    def _check_hang():
        """只报告持续无响应；窗口消失或低 CPU 都不能证明可安全强杀。"""
        from functions.base.game import hang_probe
        for pid in _game_process_pids():
            try:
                if hang_probe.find_hung_windows(pid):
                    if _idle_count(pid) >= 15 and pid not in _HANG_KILLED:
                        _HANG_KILLED.add(pid)
                        print(f"[Hang] 游戏持续无响应 PID={pid}；保留进程供诊断")
                    break
                _HANG_SEEN.pop(pid, None)
                _IDLE_SEEN.pop(pid, None)
                _IDLE_PREV.pop(pid, None)
                if hang_probe.has_window(pid):
                    # 只有「先见过窗口」的进程才可能是退出卡死, 否则会把
                    # 刚启动还没出画面的那十几秒误判成卡死。
                    _WINDOW_SEEN.add(pid)
                    _EXIT_SEEN.pop(pid, None)
                    continue
                if pid not in _WINDOW_SEEN:
                    continue
                _EXIT_SEEN[pid] = _EXIT_SEEN.get(pid, 0) + 1
                if _EXIT_SEEN[pid] == 15:
                    print(f"[Hang] 游戏窗口关闭后进程仍在 PID={pid}；等待正常退出，保留现场")
            except Exception:
                continue

    def _run():
        """内部执行相关操作。"""
        started = False
        exited_at = None
        waited = 0.0
        while True:
            running = _game_process_running()
            if running:
                _check_hang()
            if running and not started:
                started = True
                exited_at = None
                print("检测到游戏进程已启动")
                _update_game_state(True, True)
                _push("game_started")
                _push("game_state", {"game_alive": True, "game_busy": True})
            elif not running and started:
                if exited_at is None:
                    exited_at = time.time()
                elif time.time() - exited_at > 2:
                    print("游戏进程已退出")
                    busy = _any_game_process_running()
                    _update_game_state(False, busy)
                    _push("game_state", {"game_alive": False, "game_busy": bool(busy)})
                    _push("game_exited")
                    return
            elif not running and not started:
                waited += 2
                if waited > 480:
                    print("等待游戏启动超时 (8 分钟)")
                    _push("game_state", {"game_alive": False})
                    _push("game_timeout")
                    return
            time.sleep(2)

    threading.Thread(target=_run, daemon=True).start()

def _report_game_launch():
    """游戏启动时向服务器 +1 启动次数（后台线程，失败不影响游戏）。"""
    try:
        from functions.base.player_core.user_system import report_game_launch
        report_game_launch()
    except Exception as exc:  # noqa: BLE001
        print(f"[User] 启动次数上报失败: {type(exc).__name__}: {exc}")


def _start_game_state_watcher(window_ref):
    """内部启动游戏状态watcher。"""
    def _push(win):
        """内部推送相关操作。"""
        try:
            _push_js_to(win, "window.__onEvent('game_state', %s)"
                        % json.dumps({"game_alive": bool(_game_state["alive"]),
                                      "game_busy": bool(_game_state["busy"])}))
            return True
        except Exception:
            return False

    def _run():
        """内部执行相关操作。"""
        seeded = False
        last_push = 0.0
        gone = 0
        previous_alive = None
        while True:
            win = window_ref.get("win") if window_ref else None
            if win is None:
                gone += 1
                if gone > 5:
                    return
            else:
                gone = 0
                alive = _game_process_running()
                busy = _any_game_process_running()
                if not seeded:
                    seeded = True
                    _update_game_state(alive, busy, seed=True)
                    print("[Game] 已建立进程状态基线")
                else:
                    changed = _update_game_state(alive, busy)
                    if previous_alive is not None and alive != previous_alive:
                        from functions.base.player_core.user_system import get_player_manager
                        get_player_manager().trigger("game_start" if alive else "game_exit")
                        if alive:
                            # 启动游戏时立即给服务器启动次数 +1（独立路由，
                            # 带登录会话与设备令牌；失败只打印，不影响游戏）。
                            threading.Thread(
                                target=_report_game_launch,
                                name="faust-launch-report", daemon=True).start()
                        if previous_alive and not alive:
                            try:
                                from functions.base.game.game_launcher import GameLauncher
                                threading.Thread(
                                    target=GameLauncher.cleanup_stale_hook_child,
                                    kwargs={"wait_seconds": 5.0},
                                    name="hook-exit-cleanup", daemon=True).start()
                            except Exception as exc:  # noqa: BLE001
                                print(f"[Achievement] 游戏退出后清理子进程失败: {exc}")
                    if changed:
                        print(f"[Game] 状态跳变: game_alive={bool(alive)} "
                              f"game_busy={bool(busy)}")
                    if (changed or time.time() - last_push > 10) and _push(win):
                        last_push = time.time()
                previous_alive = alive
            time.sleep(2)

    threading.Thread(target=_run, daemon=True).start()

def _start_tray(core, window, win32_show):
    """内部启动tray。"""
    import pystray
    from PIL import Image

    ico_path = os.path.join(_PROJECT_ROOT, "assets", "images", "icon", "icon.ico")
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FaustLauncher")
    except Exception:
        pass
    try:
        import winreg
        _aumid_key = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                      r"Software\Classes\AppUserModelId\FaustLauncher")
        _ico_abs = os.path.abspath(ico_path)
        winreg.SetValueEx(_aumid_key, "DisplayIcon", 0, winreg.REG_SZ, _ico_abs)
        winreg.SetValueEx(_aumid_key, "DisplayName", 0, winreg.REG_SZ, "FaustLauncher")
        winreg.CloseKey(_aumid_key)
    except Exception:
        pass

    try:
        ico = Image.open(ico_path)
    except Exception:
        ico = Image.new("RGBA", (64, 64), (99, 102, 241, 255))

    def _tray_window_op(show):
        """内部tray窗口op相关处理。"""
        def _do():
            """内部do相关处理。"""
            try:
                # 主窗口一律直接 show/hide：不使用分层窗口/alpha 淡入淡出
                # （WebView2 顶层窗口不支持可靠的 layered 渲染，易黑屏）
                win32_show(show)
            except Exception:
                pass
        threading.Thread(target=_do, daemon=True).start()

    def show_win(icon=None, item=None):
        """显示win。"""
        _tray_window_op(True)

    def hide_win(icon=None, item=None):
        """隐藏win。"""
        _tray_window_op(False)

    def when_exit(icon=None, item=None):
        """托盘退出：游戏在跑就进入无头，否则真正退出。"""
        def _quit():
            """内部quit相关处理。"""
            try:
                _plain_show_window(window, False)
            except Exception:
                pass
            _terminate_now()
        threading.Thread(target=_quit, daemon=True).start()

    menu = pystray.Menu(
        pystray.MenuItem("显示窗口", show_win, default=True),
        pystray.MenuItem("隐藏", hide_win),
        pystray.MenuItem("插件", pystray.Menu(
            lambda: core.addon_manager.build_tray_menu_items())),
        pystray.MenuItem("重载插件", lambda icon=None, item=None: core._on_reload_addons()),
        pystray.MenuItem("退出", when_exit),
    )
    tray = pystray.Icon("FaustLauncher", ico, "浮士德启动器", menu)
    core.addon_manager.app.tray = tray
    tray.on_activate = show_win   # type: ignore # 单击/双击托盘图标时显示窗口
    threading.Thread(target=tray.run, daemon=True).start()
    # 无头模式要靠这些对象把窗口/托盘找回来，进程内不重建。
    _RUNTIME["core"] = core
    _RUNTIME["window"] = window
    _RUNTIME["tray"] = tray
    _RUNTIME["win32_show"] = win32_show
    return tray

#: 由 run_web_ui 注入的前端推送器；页面还没起来时保持 None。
_translate_source_pusher = None


def notify_translate_source_changed():
    """通知前端重新读取当前汉化源名称（插件注册/移除自定义源后调用）。"""
    try:
        if _translate_source_pusher is not None:
            _translate_source_pusher()
    except Exception:
        pass


def run_web_ui(debug: bool = False):
    """执行Web界面。"""
    try:
        import webview
    except BaseException as e:
        _msgbox("FaustLauncher", f"未安装 pywebview 依赖:\n{type(e).__name__}: {e}")
        raise SystemExit(1)

    if not os.path.exists(HTML_PATH):
        _msgbox("FaustLauncher",
                f"找不到页面文件:\n{HTML_PATH}\n\n"
                "请重新下载完整的安装包。")
        raise SystemExit(1)

    from functions.base.logging_tools.log_manager import init_logger
    init_logger()

    if os.path.exists(os.path.join(_PROJECT_ROOT, "updater.vbs")):
        try:
            os.remove(os.path.join(_PROJECT_ROOT, "updater.vbs"))
        except Exception:
            pass

    from functions.base.common.stdio import harden_stdio
    harden_stdio()

    window_holder = {}
    # 页面里的 window.__onLog 由前端脚本定义，加载完成前一定不存在。
    # 这个标志用来挡住「页面还没准备好就往前端推日志」的行为。
    page_ready = {"value": False}

    def _evaluate_js(code, quiet=True):
        """把脚本推给主窗口执行。

        ``evaluate_js`` 内部是「同步 Invoke + 无超时等信号量」。如果在
        pywebview 自己的 UI 线程上调用（例如在某次 ``print`` 的日志钩子里），
        Invoke 会原地执行、随后永久等一个只能由该线程自己完成的回调——
        整个界面就此卡死。统一排队到唯一的后台线程执行，既避开这个死锁，
        也保证推送顺序。
        """
        _push_js_to(window_holder.get("win"), code, quiet=quiet)

    global _translate_source_pusher
    _translate_source_pusher = lambda: _evaluate_js(
        "window.__onTranslateSourceChanged && window.__onTranslateSourceChanged()")

    def _push_log(text):
        """内部推送日志。"""
        if not page_ready["value"]:
            return
        try:
            payload = json.dumps(text, ensure_ascii=False)
            _evaluate_js(f"window.__onLog && window.__onLog({payload})")
        except Exception:
            pass

    def _push_terminal_line(line):
        """内部推送terminal行。"""
        from functions.base.logging_tools.log_format import short_stamp
        line = short_stamp(line)
        with _log_lock:
            _log_lines.append(line)
        _push_log(line)

    from functions.base.logging_tools.console_log import add_line_hook
    add_line_hook(_push_terminal_line)

    from functions.pages.app.app_core import FaustLauncherCore
    from functions.extension.addon.addon_utils import AddonManager
    from functions.extension.mod.mod_utils import ModManager

    core = FaustLauncherCore()

    _patch_network_timeouts()

    import functions.web_update.zeroasso_download as zd
    zd.main_gui = lambda parent, config_path="": HeadlessDownloadGUI(
        config_path, download_func=zd.download_and_extract_gui)
    zd.DownloadGUI = lambda parent=None, config_path="", auto_start=True, download_func=None, task=None: HeadlessDownloadGUI(
        config_path, auto_start=auto_start, download_func=download_func, task=task) # type: ignore

    def _web_progress(event, data):
        """内部Web进度相关处理。"""
        try:
            payload = json.dumps(data, ensure_ascii=False)
            _evaluate_js(f"window.__onEvent({json.dumps(event)}, {payload})")
        except Exception:
            pass

    zd._web_progress = _web_progress # type: ignore

    _patch_tk_dialogs(_web_progress)

    try:
        import functions.update.version_utils as vu
        vu.DownloadGUI = zd.DownloadGUI # type: ignore
    except Exception:
        pass

    try:
        from functions.extension.addon import addon_host

        addon_host.stop_host(5.0)
        addon_host.take_over()
    except Exception:  # noqa: BLE001
        pass

    from functions.base.player_core.user_system import get_player_manager
    get_player_manager().trigger("startup")
    core.addon_manager = AddonManager([], app=type("WebAppShim", (), {"core": core})())
    _ADDON_HANDOFF["manager"] = core.addon_manager # type: ignore
    try:
        core.addon_manager.run_all_addon()
    except Exception as e:
        print(f"插件初始化失败: {e}")
    core.mod_manager = ModManager()

    api = AppApi(core, window_holder)
    # 插件载入早于 AppApi，那时还拿不到云端下载器；这里补一次必需插件检查，
    # 缺 WarpHook 会就地下载并重载全部插件（ensure_required 内部幂等）。
    try:
        core.addon_manager.required_installer = api.install_required_addon
        core.addon_manager.ensure_required()
    except Exception as e:
        print(f"必需插件检查失败: {e}")
    # 永久依赖插件（清单里的 permanent: true，例如 WarpHook）由启动器统一
    # 维护：启动时强制刷新一次云端目录，把缺失或落后的版本补上。放到后台，
    # 网络慢时不阻塞主窗口；失败只记日志，已有版本继续可用。
    try:
        from functions.pages.app.page_loader import sync_cloud_resources
        threading.Thread(
            target=sync_cloud_resources,
            kwargs={'obj': api, 'force_refresh': True, 'permanent_only': True},
            name='faust-permanent-sync', daemon=True).start()
    except Exception as e:
        print(f"永久依赖插件检查启动失败: {e}")
    try:
        from functions.pages.notice.version_notify import register_web_pusher
        register_web_pusher(api.push_version_modal)
    except Exception as e:
        print(f"[Update] 注册应用内模态窗口失败: {e}")
    _win_x = _win_y = None
    try:
        import ctypes
        _sw = ctypes.windll.user32.GetSystemMetrics(0)
        _sh = ctypes.windll.user32.GetSystemMetrics(1)
        _win_x = max(0, (_sw - 1000) // 2)
        _win_y = max(0, (_sh - 760) // 2)
    except Exception:
        pass
    window = webview.create_window(
        "Faust Launcher",
        HTML_PATH,
        js_api=api,
        width=1000,
        height=760,
        x=_win_x,
        y=_win_y,
        min_size=(860, 740),
        background_color="#0b0e14",
        frameless=True,
        easy_drag=False,
        shadow=False,
        hidden=True,
    )
    window_holder["win"] = window
    try:
        # before_show 是同步事件，回调必定跑在 pywebview 的 UI 线程上，
        # 正好用来记住那个线程的 ident。
        assert window is not None
        window.events.before_show += _remember_ui_thread
    except Exception:
        pass
    startup_state = {"shown": False}
    startup_lock = threading.Lock()
    _start_game_state_watcher(window_holder)

    def _show_after_load():
        """内部显示afterload。"""
        with startup_lock:
            if startup_state["shown"]:
                return
            startup_state["shown"] = True
        # 前端脚本已跑完（window.__onLog 可用），此后才允许推日志。
        page_ready["value"] = True
        hwnd = _win32_hwnd(window)
        if not hwnd:
            _win32_show_window(True)
            return
        _disable_system_drag(window)
        # 直接显示：不对承载 WebView2 的顶层窗口加 WS_EX_LAYERED / alpha
        # （分层窗口在部分显卡状态下会整窗黑屏），背景色已遮白闪。
        _plain_show_window(window, True)

    try:
        api.ready_callback = _show_after_load # type: ignore
    except Exception:
        pass

    try:
        assert window is not None
        window.events.loaded += lambda: threading.Timer(
            0.15, _show_after_load).start()
    except Exception:
        pass

    def _force_show():
        """内部forceshow相关处理。"""
        time.sleep(12)
        try:
            _show_after_load()
        except Exception:
            pass
    threading.Thread(target=_force_show, daemon=True).start()

    def _win32_show_window(show=True):
        """内部win32show窗口相关处理。"""
        return _win32_show_window_impl(window, show)

    try:
        tray = _start_tray(core, window, _win32_show_window)
    except Exception as e:
        print(f"托盘初始化失败: {e}")
        tray = None

    # 无头期间由另一个 exe 实例写请求文件唤回；这里常驻轮询。
    threading.Thread(target=_watch_show_requests, daemon=True,
                     name="faust-show-requests").start()

    def _on_closing():
        """响应窗口关闭：按「退出后操作」设置决定驻留托盘还是真正退出。

        无头模式只负责在用户没有明确选择退出时保住插件线程；它不能反过来
        覆盖设置。之前只要游戏在跑就无条件转无头，导致选「最小化到系统
        托盘」时托盘也一起消失，用户无法再把界面叫回来。
        """
        _remember_ui_thread()
        try:
            if _is_system_shutting_down():
                threading.Thread(target=_terminate_now, daemon=True).start()
                return True
            try:
                hide_to_tray = int(core.settings_manager.get_setting("after_gui_exit") or 0) == 0
            except Exception:
                hide_to_tray = True
            if hide_to_tray:
                # 设置 = 最小化到系统托盘：只隐藏窗口，托盘留在原地。
                def _hide():
                    """内部隐藏相关操作。"""
                    try:
                        _plain_show_window(window, False)
                    except Exception:
                        pass
                threading.Thread(target=_hide, daemon=True).start()
                try:
                    _mems = core.settings_manager.get_setting("mems")
                    if isinstance(_mems, dict) and not _mems.get("tray_hint"):
                        _mems["tray_hint"] = True
                        core.settings_manager.set_setting("mems", _mems)
                        core.settings_manager.save_settings()
                        if tray is not None:
                            try:
                                tray.notify("程序已最小化到系统托盘, 右键托盘图标可退出", "浮士德启动器")
                            except Exception:
                                pass
                except Exception:
                    pass
                return False
            # 设置 = 关闭程序：X 就是退出。哪怕游戏在跑也不转无头，
            # 交给 webview 关闭后的 _terminate_now 走完整退出流程。
            _RUNTIME["force_exit"] = True
        except Exception:
            pass
        try:
            # 退出路径：直接隐藏，不在 UI 线程做任何 sleep/淡出（原实现会
            # 在 UI 线程阻塞数秒，表现为卡死）
            _plain_show_window(window, False)
        except Exception:
            pass
        return True

    try:
        if window is not None:
            window.events.closing += _on_closing
    except Exception as e:
        print(f"注册关闭事件失败: {e}")

    def _delayed_check():
        """内部delayedcheck相关处理。"""
        try:
            time.sleep(1)
            core.ensure_game_path(interactive=False)
        except Exception as e:
            print(f"游戏路径检查失败: {e}")
        time.sleep(5)
        try:
            core.check_settings(skip_auto_download=True, interactive=False)

            _evaluate_js("window.__onPathSynced()")
        except Exception as e:
            print(f"设置检查失败: {e}")
        finally:
            try:
                _evaluate_js("window.__onStartupChecksDone()")
            except Exception:
                pass

    threading.Thread(target=_delayed_check, daemon=True).start()

    try:
        if not bool(core.settings_manager.get_setting("hw_accel")):
            import os as _os
            _args = _os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
            if "--disable-gpu" not in _args:
                _os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (_args + " --disable-gpu").strip()
            print("硬件加速已关闭 (WebView GPU 渲染禁用)")
    except Exception:
        pass

    try:
        webview.start(debug=debug, gui='edgechromium')
    except BaseException as e:
        import traceback
        try:
            with open(os.path.join(_PROJECT_ROOT, "web_ui_error.log"), "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except Exception:
            pass
        _msgbox("FaustLauncher", f"无法启动窗口:\n{type(e).__name__}: {e}")
        raise SystemExit(1)
    finally:
        # 消息循环已经结束。此后任何 pywebview 窗口都不会再处理消息，
        # 无头保活时必须把它们藏起来，否则会留下一块「未响应」的僵尸窗口。
        _RUNTIME["gui_stopped"] = True
        _UI_THREAD["ident"] = None

    _terminate_now()
