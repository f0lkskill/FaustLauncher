"""验证图标缓存不会因 URL 签名变化反复下载/重复链接。"""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from functions.base.common import icon_cache


class IconCacheTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name)

    def _save(self, name, url, data=b"\x89PNG\r\n\x1a\nfake"):
        path = icon_cache.save_icon(data, url, name, str(self.cache))
        self.assertTrue(path)
        return path

    def test_same_resource_reuses_cache_when_url_changes(self):
        old_url = "https://example.com/icon?token=old"
        new_url = "https://example.com/icon?token=new"
        first = self._save("Demo", old_url)
        self.assertEqual(icon_cache.find_cached_icon(new_url, "Demo", str(self.cache)), first)
        self.assertEqual(len(list(self.cache.glob("*_icon.png"))), 1)

    def test_dedupe_content_does_not_relink_twice(self):
        first = self._save("A", "https://example.com/a", b"same-bytes")
        second = self._save("B", "https://example.com/b", b"same-bytes")
        linked, groups = icon_cache.dedupe_content(str(self.cache))
        self.assertEqual((linked, groups), (1, 1))
        self.assertTrue(os.path.samefile(first, second))
        linked_again, _ = icon_cache.dedupe_content(str(self.cache))
        self.assertEqual(linked_again, 0)

    def test_prune_keeps_old_url_cache_for_known_resource(self):
        old_url = "https://example.com/icon?token=old"
        saved = self._save("Demo", old_url)
        cloud = [[{"name": "Demo", "icon_url": "https://example.com/icon?token=new"}]]
        removed, _kept = icon_cache.prune_icon_cache(cloud, str(self.cache))
        self.assertEqual(removed, 0)
        self.assertTrue(Path(saved).exists())


if __name__ == "__main__":
    unittest.main()
