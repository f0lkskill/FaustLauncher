"""按需加载目录缩略图；只接受经过校验的 HTTPS 地址，不执行界面传入的任意路径。"""

from __future__ import annotations

import io
from collections import OrderedDict
from pathlib import Path
from threading import Condition, Thread
from urllib.parse import urlsplit

from functions.base.common import icon_cache


class IconStore:
    """两个标签页和资源详情弹窗共用的轻量优先级加载队列。"""

    def __init__(self, root):
        self.folder = Path(root).resolve() / "cache" / "icons"
        self.entries = {}
        self._queue = OrderedDict()
        self._inflight = set()
        self._condition = Condition()
        self._started = False
        self._closed = False

    def describe(self, row, url):
        """校验图标地址并把可缓存的引用写入目录行。"""
        if not isinstance(url, str) or not url:
            return
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                return
        except ValueError:
            return

        name = row["name"]
        ref = Path(icon_cache.icon_cache_path(url, name, self.folder)).name
        if len(ref) > 224:
            return
        with self._condition:
            self.entries[ref] = (url, name)
        row["icon_ref"] = ref

        existing = self._cached(url, name)
        if existing:
            row["icon"] = existing

    def _cached(self, url, name):
        """读取本地已缓存缩略图，拒绝符号链接和超大文件。"""
        try:
            file = icon_cache.find_cached_icon(url, name, self.folder)
            if not file:
                return ""
            path = Path(file)
            if path.resolve() != path or path.stat().st_size > 6 * 1024 * 1024:
                return ""
            with path.open("rb") as stream:
                if icon_cache.looks_like_image(stream.read(64)):
                    return str(path)
        except (OSError, ValueError):
            pass
        return ""

    def fetch(self, url, name):
        """下载、校验并保存一张缩略图，失败时记录退避状态。"""
        from PIL import Image

        from functions.base.common import icon_fetch

        cached = self._cached(url, name)
        if cached or icon_cache.icon_failed_recently(url):
            return cached

        data = icon_fetch.download_image(url, timeout=9)
        if not data:
            icon_cache.note_icon_failure(url)
            return ""

        # 解码前先检查像素总量，并完整校验图片格式，避免损坏或超大图片。
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.width * image.height > 16_777_216:
                    raise ValueError("图标尺寸过大")
                image.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            icon_cache.note_icon_failure(url)
            return ""

        path = icon_cache.save_icon(data, url, name, self.folder)
        if path:
            icon_cache.note_icon_success(url)
        return path or ""

    def request(self, refs, publish):
        """接收最新一页的图标引用并通知后台工作线程开始加载。"""
        if (
            not isinstance(refs, list)
            or len(refs) > 12
            or not all(isinstance(ref, str) for ref in refs)
        ):
            raise ValueError("图标请求格式有误。")

        with self._condition:
            if self._closed:
                return
            # 新页面优先：清空旧队列，避免过期页面拖慢当前滚动。
            self._queue.clear()
            for ref in refs:
                if ref in self.entries and ref not in self._inflight:
                    self._queue[ref] = (self.entries[ref], publish)

            if not self._started and self._queue:
                self._started = True
                for n in range(4):
                    Thread(
                        target=self._run,
                        name=f"faust-icon-{n}",
                        daemon=True,
                    ).start()
            self._condition.notify_all()

    def _run(self):
        """后台线程循环：从队列取一项加载并回调，单张失败不影响后续任务。"""
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._closed)
                if self._closed:
                    return
                ref, (entry, publish) = self._queue.popitem(last=False)
                self._inflight.add(ref)

            try:
                path = self.fetch(*entry)
            except (ImportError, OSError, ValueError, TypeError, SyntaxError) as exc:
                print(f"[Icon] 无法加载缩略图 {type(exc).__name__}: {exc}")
                path = ""

            with self._condition:
                self._inflight.discard(ref)
                if self._closed:
                    return

            try:
                publish({"ref": ref, "path": path})
            except (ValueError, OSError):
                return

    def close(self):
        """停止接收新请求，并唤醒所有后台线程退出。"""
        with self._condition:
            self._closed = True
            self._queue.clear()
            self._condition.notify_all()
