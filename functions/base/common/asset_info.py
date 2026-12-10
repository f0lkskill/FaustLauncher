"""清理 Unity 资源缓存元数据文件（``__info`` / ``*_info``）。

Mod 包里的 ``Assets`` 目录会带有 Unity 编辑器/缓存生成的 ``__info``、
``bundle_info`` 等旁车文件。这些文件不属于 Mod 内容，随包发布或在安装前
残留会被复制进游戏缓存，覆盖 Unity 自己的缓存索引，造成“资源未更新/被误导
覆盖”的假象，因此发布、加载 Mod 前都要统一清理。
"""

import os


def is_asset_info_file(name: str) -> bool:
    """判断文件名是否是 Unity 资源缓存元数据。

    Args:
        name: 文件名（不含目录）。

    Returns:
        bool: ``__info`` 或以 ``_info`` 结尾时为 True，大小写不敏感。
    """
    lower = (name or "").lower()
    return lower == "__info" or lower.endswith("_info")


def asset_info_root(root) -> str:
    """返回需要清理的 ``Assets`` 目录。

    调用方通常传 Mod 包根目录；如果传进来的本身就是 ``Assets`` 目录也兼容。

    Args:
        root: Mod 包根目录或 ``Assets`` 目录。

    Returns:
        str: 实际要遍历的 ``Assets`` 目录绝对路径。
    """
    path = os.path.abspath(os.fspath(root))
    if os.path.basename(path).lower() == "assets":
        return path
    return os.path.join(path, "Assets")


def clean_asset_info_files(root) -> int:
    """递归删除 ``Assets`` 下所有 ``__info`` / ``*_info`` 文件。

    Args:
        root: Mod 包根目录或 ``Assets`` 目录。

    Returns:
        int: 成功删除的文件数量。删除失败的文件会保留，不抛异常。
    """
    assets = asset_info_root(root)
    if not os.path.isdir(assets):
        return 0

    removed = 0
    for dirpath, _dirs, files in os.walk(assets):
        for name in files:
            if not is_asset_info_file(name):
                continue
            try:
                os.remove(os.path.join(dirpath, name))
                removed += 1
            except OSError:
                pass
    return removed
