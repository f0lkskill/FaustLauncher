"""把新目录完整复制到目标同级的暂存目录后再替换，避免复制失败清空原目录。"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def replace_tree(source, destination, *, prepare=None):
    """用 ``source`` 目录原子替换 ``destination``。

    Args:
        source: 已经准备好的新目录。
        destination: 要替换的目标目录；允许尚不存在。
        prepare: 可选预处理回调，在替换前对完整副本执行。

    Raises:
        ValueError: 路径无效、源目录为空、包含链接或源目标重叠。
        OSError: 替换或回滚失败；回滚失败时会保留备份目录。
    """
    source = Path(source)
    destination = Path(destination).absolute()

    # 安装源本身不能是指向别处的链接，解析后必须是真实目录。
    if source.is_symlink() or getattr(source, "is_junction", lambda: False)():
        raise ValueError("安装源不能是链接。")
    source = source.resolve(strict=True)

    if (
        not source.is_dir()
        or not destination.name
        or destination.is_symlink()
        or getattr(destination, "is_junction", lambda: False)()
        or (destination.exists() and not destination.is_dir())
    ):
        raise ValueError("无法替换该目录。")

    resolved = destination.resolve()
    if resolved == source or source in resolved.parents or resolved in source.parents:
        raise ValueError("源目录和目标目录不能重叠。")
    if not any(source.iterdir()):
        raise ValueError("下载目录为空，已保留原文件。")

    destination.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".faust-stage-", dir=destination.parent))
    new, old = work / "new", work / "old"
    committed = False

    try:
        def reject_links(path, entries):
            """复制时拒绝任何符号链接或目录联接，防止越界写入。"""
            for name in entries:
                item = Path(path) / name
                if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
                    raise ValueError(f"安装源包含链接，已停止安装。{name}")
            return ()

        # 先把完整副本和预处理结果准备好，再触碰原目标。
        shutil.copytree(source, new, ignore=reject_links)
        if prepare is not None:
            prepare(new)
        if not any(new.iterdir()):
            raise ValueError("安装目录为空，已保留原文件。")

        # 先把旧目录挪到备份位置，再换入新目录；换入失败时立即尝试恢复。
        if destination.exists():
            os.replace(destination, old)
        try:
            os.replace(new, destination)
            committed = True
        except BaseException:
            if old.exists():
                try:
                    os.replace(old, destination)
                except OSError as error:
                    raise OSError(f"无法恢复原目录，已保留备份。{old}") from error
            raise
    finally:
        # 回滚本身也被占用/权限挡住时，保留备份目录供用户手动恢复；
        # 其余情况下整个暂存目录都可以安全删除。
        if old.exists() and not committed:
            print(f"[Deploy] 备份保留在 {old}")
        else:
            shutil.rmtree(work, ignore_errors=True)
