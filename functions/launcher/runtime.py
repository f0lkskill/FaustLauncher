"""Compatibility adapter for the existing game pipeline and extension host.

Only user-initiated tasks construct a host. The desktop service never initializes a
WebView, redirects window messages or executes JS. Progress goes to the event sink.
"""

from __future__ import annotations

from threading import Event, Lock
from types import SimpleNamespace
from urllib.parse import urlsplit

from .library import KINDS, profile
from .preferences import game_folder


def checked(result, fallback="操作失败。"):
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("error"):
            raise ValueError(
                result.get("error") or result.get("msg") or result.get("message") or fallback
            )
    elif result is False:
        raise ValueError(fallback)
    return result


class Runtime:
    def __init__(self, emit, manager, icons):
        self.icons = icons
        self.emit = emit
        self.manager = manager
        self._api = None
        self._catalog = {}
        self._download = None
        self._download_done = Event()
        self._result = ""
        self._error = ""
        self._cancelled = Event()
        self._pipeline_lock = Lock()
        self._pipeline = None

    def api(self):
        if self._api is None:
            from functions.base.startup import headless_ui
            from functions.pages.app.app_core import FaustLauncherCore
            from functions.pages.app.app_web import AppApi
            from functions.web_update import zeroasso_download

            owner = self

            class NativeApi(AppApi):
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
            except Exception:
                core.addon_manager.unload_all_addons()
                core.addon_manager = None
                raise
        return api

    def close(self):
        self.icons.close()
        if self._api and self._api.core.addon_manager:
            self._api.core.addon_manager.unload_all_addons()

    def progress(self, name, data):
        if not isinstance(data, dict):
            return
        signature = (data.get("download_kind"), data.get("task"), data.get("download_id"))
        if name in ("completed", "failed", "cancelled") and signature == self._download:
            self._result = name
            self._download_done.set()
        if name == "pipeline_error":
            self._error = data.get("message") or "处理失败"
        if name == "pipeline_aborted":
            self._cancelled.set()
        if name in {"step", "status", "progress", "dialog"}:
            self.emit(
                "progress",
                {
                    "step": str(data.get("step") or ""),
                    "text": str(data.get("text") or data.get("message") or "")[:180],
                    "progress": data.get("percent")
                    if isinstance(data.get("percent"), (int, float))
                    else None,
                },
            )

    def reset(self):
        self._error = ""
        self._cancelled.clear()

    def cancel(self):
        self._cancelled.set()
        download = self._download
        if download is not None:
            self._api.cancel_download(*download)
        else:
            with self._pipeline_lock:
                if self._pipeline is not None:
                    self._pipeline.request_cancel()

    def pipeline(self, launch):
        from functions.base.game.load_mod import _game_is_running
        from functions.pages.app import page_loader

        raw = self.manager.get_setting("game_path")
        resolved = game_folder(raw)
        if resolved != raw and not self.manager.commit_changes({"game_path": resolved}):
            raise OSError("游戏目录保存失败。")
        if _game_is_running():
            raise ValueError("游戏正在运行。请先退出，再修改游戏文件。")
        self.emit("progress", {"text": "正在准备启动环境" if launch else "正在检查汉化版本"})
        api = self.with_plugins() if launch else self.api()
        obj = SimpleNamespace(root=None, core=api.core, resource_api=api) if launch else None
        with self._pipeline_lock:
            if self._cancelled.is_set():
                raise ValueError("已取消。")
            self._pipeline = page_loader
        try:
            done = page_loader.download_and_launch(obj=obj, need_run_game=launch, manual=not launch)
        finally:
            # A late cancel can arrive after the legacy pipeline's finally
            # block. Do not let it abort the next request.
            with self._pipeline_lock:
                self._pipeline = None
                page_loader.clear_cancel()
        if self._cancelled.is_set() and not done:
            raise ValueError("已取消。")
        if not done:
            raise RuntimeError(self._error or "流程未完成，请检查游戏路径和下载源。")
        return "已提交游戏启动请求" if launch else "汉化检查完成"

    def catalog(self, kind, refresh=False):
        if kind not in KINDS:
            raise ValueError("未知资源类型。")
        from functions.base.config.web_config import get_webnote

        if not get_webnote(kind + "_info")[0]:
            raise ValueError("缺少云端配置。请补齐 config/web_config.json 后重启，本地资源仍可使用。")
        api = self.api()
        if refresh:
            checked(api.refresh_cloud_list(kind))
        result = checked(api.get_addon_list() if kind == "addon" else api.get_mod_list())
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
                api.cancel_download(*self._download)
            self._download_done.wait()
            if self._result == "cancelled":
                raise ValueError("下载已取消。")
            if self._result != "completed":
                raise ValueError("安装失败，请检查依赖和网络后重试。")
        finally:
            self._download = None
