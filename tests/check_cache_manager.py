"""缓存管理器注册、调用记录与废弃清理回归检查。"""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check_cache_manager_registration():
    from functions.base.common.cache_manager import CacheManager

    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "cache"
        (root / "icons").mkdir(parents=True)
        (root / "hook").mkdir()
        (root / "abandoned").mkdir()
        (root / "abandoned" / "old.txt").write_text("old", encoding="utf-8")
        (root / "stray.txt").write_text("stray", encoding="utf-8")

        manager = CacheManager(str(root), auto_register=True)

        assert manager.is_registered("builtin.cache.icons")
        assert manager.is_registered("builtin.cache.hook")
        # 自动注册不得把模块的 __pycache__ 文件误当作缓存目录。
        assert not any("__pycache__" in reg.cache_dir
                       for reg in manager.registrations.values())

        def load_icon(url: str) -> str:
            return f"icon:{url}"

        recorded = manager.register(
            "test_icon", load_icon, cache_dir="icons", description="测试图标缓存")
        assert recorded is not None
        assert recorded("abc") == "icon:abc"
        assert manager.call_count("test_icon") == 1
        assert manager.invoke("test_icon", "def") == "icon:def"
        assert manager.call_count("test_icon") == 2
        assert manager.call_records("test_icon")[-1].args == ("def",)

        report = manager.cleanup()
        assert report.deleted
        assert any("abandoned" in path for path in report.deleted)
        assert any("stray.txt" in path for path in report.deleted)
        assert (root / "icons").is_dir()
        assert (root / "hook").is_dir()
        assert not (root / "abandoned").exists()
        assert not (root / "stray.txt").exists()


if __name__ == "__main__":
    check_cache_manager_registration()
    print("check_cache_manager OK")
