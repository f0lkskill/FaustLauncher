"""Load only requested catalog thumbnails. Never accept network locations from the UI."""

from __future__ import annotations

import io
from collections import OrderedDict
from pathlib import Path
from threading import Condition, Thread
from urllib.parse import urlsplit

from functions.base.common import icon_cache


class IconStore:
    """One small priority queue shared by both tabs and resource detail dialogs."""

    def __init__(self, root):
        self.folder = Path(root).resolve() / "cache" / "icons"
        self.entries = {}
        self._queue = OrderedDict()
        self._inflight = set()
        self._condition = Condition()
        self._started = False
        self._closed = False

    def describe(self, row, url):
        if not isinstance(url, str) or not url:
            return
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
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
        from PIL import Image

        from functions.base.common import icon_fetch

        cached = self._cached(url, name)
        if cached or icon_cache.icon_failed_recently(url):
            return cached
        data = icon_fetch.download_image(url, timeout=9)
        if not data:
            icon_cache.note_icon_failure(url)
            return ""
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
        if (
            not isinstance(refs, list)
            or len(refs) > 12
            or not all(isinstance(ref, str) for ref in refs)
        ):
            raise ValueError("图标请求格式有误。")
        with self._condition:
            if self._closed:
                return
            # Newer pages take precedence. Obsolete queued pages do not delay scrolling.
            self._queue.clear()
            for ref in refs:
                if ref in self.entries and ref not in self._inflight:
                    self._queue[ref] = (self.entries[ref], publish)
            if not self._started and self._queue:
                self._started = True
                for n in range(4):
                    Thread(target=self._run, name=f"faust-icon-{n}", daemon=True).start()
            self._condition.notify_all()

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._closed)
                if self._closed:
                    return
                ref, (entry, publish) = self._queue.popitem(last=False)
                self._inflight.add(ref)
            try:
                path = self.fetch(*entry)
            except Exception as exc:  # noqa: BLE001 - one bad image must not stop the queue
                print(f"[Icon] 无法加载缩略图 {type(exc).__name__}")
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
        with self._condition:
            self._closed = True
            self._queue.clear()
            self._condition.notify_all()
