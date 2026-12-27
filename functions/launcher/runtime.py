"""桌面服务与旧游戏流水线、扩展宿主之间的兼容适配层。

只有用户主动发起的任务才会构造扩展宿主；桌面服务本身不会初始化 WebView、
不会转发窗口消息，也不会执行页面脚本。进度统一通过事件回调发送。
"""

from __future__ import annotations

from threading import Event, Lock
from types import SimpleNamespace
from urllib.parse import urlsplit

from .library import KINDS, profile
from .preferences import game_folder


def checked(result, fallback="操作失败。"):
    """把旧接口的 ``ok/error`` 返回值转换为异常或原样返回。"""
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("error"):
            raise ValueError(
                result.get("error")
                or result.get("msg")
                or result.get("message")
                or fallback
            )
    elif result is False:
        raise ValueError(fallback)
    return result


class Runtime:
    """管理兼容 API、插件宿主以及可取消的长任务状态。"""

    def __init__(self, emit, manager, icons):
        self.icons = icons
        self.emit = emit
        self.manager = manager
        self._api = None
        self._catalog = {}

        # 下载任务通过 (download_kind, task, download_id) 三元组与进度事件匹配。
        self._download = None
        self._download_done = Event()
        self._result = ""
        self._error = ""
        self._cancelled = Event()

        # 流水线取消请求需要拿到当前 page_loader 模块，用锁保护引用切换。
        self._pipeline_lock = Lock()
        self._pipeline = None

    def api(self):
        """延迟创建兼容 API；只有真正执行任务时才加载完整运行环境。"""
        if self._api is None:
            from functions.base.startup import headless_ui
            from functions.pages.app.app_core import FaustLauncherCore
            from functions.pages.app.app_web import AppApi
            from functions.web_update import zeroasso_download

            owner = self

            class NativeApi(AppApi):
                """把兼容 API 的推送事件转发给桌面服务。"""

                def _push_event(self, event, data=None):
                    owner.progress(event, data or {})
                    return True

            headless_ui.install()
            zeroasso_download._web_progress = self.progress
            core = FaustLauncherCore()
            core.settings_manager = self.manager
            self._api = NativeApi(core, {}, start_services=False)
        return self._api

    def with_plugins(self):
        """确保插件管理器已初始化并加载全部插件。"""
        api = self.api()
        core = api.core
        if core.addon_manager is None:
            from functions.extension.addon.addon_utils import AddonManager
            from functions.extension.mod.mod_utils import ModManager

            core.mod_manager = ModManager()
            core.addon_manager = AddonManager([], app=SimpleNamespace(core=core))
            core.addon_manager.required_installer = api.install_required_addon
            try:
                core.addon_manager.run_all_addon()
            except BaseException:
                # 初始化失败时卸载已加载插件，避免留下半初始化状态。
                core.addon_manager.unload_all_addons()
                core.addon_manager = None
                raise
        return api

    def close(self):
        """释放图标队列并卸载已加载的插件。"""
        self.icons.close()
        if self._api and self._api.core.addon_manager:
            self._api.core.addon_manager.unload_all_addons()

    def progress(self, name, data):
        """接收兼容模块的进度事件，更新任务状态并转发给桌面端。"""
        if not isinstance(data, dict):
            return

        signature = (
            data.get("download_kind"),
            data.get("task"),
            data.get("download_id"),
        )
        if name in ("completed", "failed", "cancelled") and signature == self._download:
            self._result = name
            self._download_done.set()

        if name == "pipeline_error":
            self._error = data.get("message") or "处理失败"
        if name == "pipeline_aborted":
            self._cancelled.set()

        if name in {"step", "status", "progress", "dialog"}:
            percent = data.get("percent")
            self.emit(
                "progress",
                {
                    "step": str(data.get("step") or ""),
                    "text": str(data.get("text") or data.get("message") or "")[:180],
                    "progress": percent if isinstance(percent, (int, float)) else None,
                },
            )

    def reset(self):
        """开始新请求前清除上一次任务的错误和取消标记。"""
        self._error = ""
        self._cancelled.clear()

    def cancel(self):
        """请求取消当前下载或启动/汉化流水线。"""
        self._cancelled.set()
        download = self._download
        if download is not None:
            self._api.cancel_download(*download)
        else:
            with self._pipeline_lock:
                if self._pipeline is not None:
                    self._pipeline.request_cancel()

    def pipeline(self, launch):
        """执行启动游戏或汉化检查流水线，返回面向用户的结果消息。"""
        from functions.base.game.load_mod import _game_is_running
        from functions.pages.app import page_loader

        raw = self.manager.get_setting("game_path")
        resolved = game_folder(raw)
        if resolved != raw and not self.manager.commit_changes({"game_path": resolved}):
            raise OSError("游戏目录保存失败。")
        if _game_is_running():
            raise ValueError("游戏正在运行。请先退出，再修改游戏文件。")

        self.emit(
            "progress",
            {"text": "正在准备启动环境" if launch else "正在检查汉化版本"},
        )
        api = self.with_plugins() if launch else self.api()
        obj = (
            SimpleNamespace(root=None, core=api.core, resource_api=api)
            if launch
            else None
        )

        with self._pipeline_lock:
            if self._cancelled.is_set():
                raise ValueError("已取消。")
            self._pipeline = page_loader

        try:
            done = page_loader.download_and_launch(
                obj=obj,
                need_run_game=launch,
                manual=not launch,
            )
        finally:
            # 取消请求可能晚于旧流水线的 finally 才到达，
            # 必须在这里清掉引用，避免误伤下一次请求。
            with self._pipeline_lock:
                self._pipeline = None
                page_loader.clear_cancel()

        if self._cancelled.is_set() and not done:
            raise ValueError("已取消。")
        if not done:
            raise RuntimeError(self._error or "流程未完成，请检查游戏路径和下载源。")
        return "已提交游戏启动请求" if launch else "汉化检查完成"

    def catalog(self, kind, refresh=False):
        """读取指定类型的云端目录；刷新时先拉取最新目录数据。"""
        if kind not in KINDS:
            raise ValueError("未知资源类型。")

        from functions.base.config.web_config import get_webnote

        if not get_webnote(kind + "_info")[0]:
            raise ValueError("缺少云端配置。请补齐 config/web_config.json 后重启，本地资源仍可使用。")

        api = self.api()
        if refresh:
            checked(api.refresh_cloud_list(kind))
        result = checked(
            api.get_addon_list() if kind == "addon" else api.get_mod_list()
        )

        catalog, rows = {}, []
        for item in api._iter_cloud_addons(result["pages"]):
            name = str(item.get("name") or "").strip()
            url = item.get("dowload_url") or item.get("download_url") or item.get("url")
            if (
                item.get("disabled")
                or not name
                or name in catalog
                or name in {".", ".."}
                or any(c in name for c in "/\\:\0")
            ):
                continue
            if not isinstance(url, str) or urlsplit(url).scheme not in {"https", "http"}:
                continue

            try:
                row = profile(kind, name, item)
            except (ValueError, TypeError):
                continue
            self.icons.describe(row, item.get("icon_url"))
            catalog[name] = url
            rows.append(row)

        self._catalog[kind] = catalog
        return rows

    def download(self, kind, key, request_id):
        """安装指定资源并等待下载任务给出完成、失败或取消结果。"""
        url = self._catalog.get(kind, {}).get(key)
        if not url:
            raise ValueError("资源已失效，请刷新下载中心。")

        api = self.with_plugins()
        start = api.download_addon if kind == "addon" else api.download_mod

        self._result = ""
        self._download_done.clear()
        self._download = (kind, key, str(request_id))
        try:
            if self._cancelled.is_set():
                raise ValueError("已取消。")
            if not start(key, url, download_id=str(request_id)):
                raise ValueError("该资源正在下载。")
            if self._cancelled.is_set():
                # 启动请求可能在等待期间收到取消，补发一次取消。
                api.cancel_download(*self._download)
            self._download_done.wait()
            if self._result == "cancelled":
                raise ValueError("下载已取消。")
            if self._result != "completed":
                raise ValueError("安装失败，请检查依赖和网络后重试。")
        finally:
            self._download = None
