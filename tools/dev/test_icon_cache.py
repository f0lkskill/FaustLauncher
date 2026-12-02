"""验证图标缓存不会重复合并已链接的文件。"""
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

    def test_dedupe_content_does_not_relink_twice(self):
        first = self._save("A", "https://example.com/a", b"same-bytes")
        second = self._save("B", "https://example.com/b", b"same-bytes")
        linked, groups = icon_cache.dedupe_content(str(self.cache))
        self.assertEqual((linked, groups), (1, 1))
        self.assertTrue(os.path.samefile(first, second))
        linked_again, _ = icon_cache.dedupe_content(str(self.cache))
        self.assertEqual(linked_again, 0)


if __name__ == "__main__":
    unittest.main()
