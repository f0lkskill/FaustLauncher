"""web_update 子模块：<download_utils>（具体职责见函数文档）。"""

import os

from functions.web_update.translation_source import (
    check_need_up_translate,
    get_local_version,
    get_translation_dir,
    get_translation_dir_name,
)


def get_download_temp_root() -> str:
    """返回下载暂存根目录 ``cache/download_tmp``（按启动器工作目录解析并确保存在）。"""
    root = os.path.abspath(os.path.join("cache", "download_tmp"))
    os.makedirs(root, exist_ok=True)
    return root


__all__ = [
    "check_need_up_translate",
    "get_download_temp_root",
    "get_local_version",
    "get_translation_dir",
    "get_translation_dir_name",
]
