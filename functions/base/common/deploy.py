"""Prepare a replacement next to its destination so a failed copy never empties it."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def replace_tree(source, destination, *, prepare=None):
    source, destination = Path(source), Path(destination).absolute()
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
            for name in entries:
                item = Path(path) / name
                if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
                    raise ValueError(f"安装源包含链接，已停止安装。{name}")
            return ()

        shutil.copytree(source, new, ignore=reject_links)
        if prepare is not None:
            prepare(new)
        if not any(new.iterdir()):
            raise ValueError("安装目录为空，已保留原文件。")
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
        # If rollback itself was blocked (e.g. a locked file), preserve the backup.
        if old.exists() and not committed:
            print(f"[Deploy] 备份保留在 {old}")
        else:
            shutil.rmtree(work, ignore_errors=True)
