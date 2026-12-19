"""插件自定义字体源与启动流程字体转移。

内置字体源是启动器根目录的 ``assets/Font``。插件通过
``ADDON_ARG['ExtendFontSource']`` 列表追加 :class:`CustomFontSource`，
启动游戏时在复制内置字体之后按注册顺序应用这些字体源，后注册的覆盖先注册的。

字体源支持两种形式：

- 单个字体文件（``.ttf`` / ``.otf`` / ``.ttc``）：按 ``kind``（默认
  ``context``，可选 ``title`` / ``both``）复制为对应目录下的
  ``ChineseFont.ttf``；
- 字体目录：目录内是 ``context/`` / ``title/`` 字体树，或直接包含字体文件，
  按相对结构覆盖到游戏的 ``Font`` 目录。
"""

from __future__ import annotations

import os
import shutil

FONT_KINDS = ("context", "title")
FONT_FILENAME = "ChineseFont.ttf"
FONT_EXTENSIONS = (".ttf", ".otf", ".ttc")

extend_font_source: list[CustomFontSource] = []


class CustomFontSource:
    """插件注册的自定义字体源：来源路径 + 显示名 + 字体用途。"""

    def __init__(self, source: str, name: str = "", kind: str = "context"):
        """保存字体来源；``kind`` 仅对单个字体文件生效。"""
        self.source = str(source or "")
        self.name = str(name or "")
        normalized = str(kind or "context").strip().lower()
        self.kind = normalized if normalized in (*FONT_KINDS, "both") else "context"

    def __str__(self):
        """自定义字体源的文本表示。"""
        label = self.name or os.path.basename(self.source) or self.source
        return f"{label} ({self.source})"


def set_extend_font_source(sources=None) -> list:
    """原地更新插件注册的自定义字体源列表，返回该列表。"""
    try:
        extend_font_source[:] = list(sources or [])
    except Exception:
        pass
    return extend_font_source


def _resolve_source(source: str) -> str:
    """相对路径优先按启动器根目录解析，找不到时再按当前工作目录解析。"""
    raw = str(source or "").strip()
    if not raw or os.path.isabs(raw):
        return raw
    candidates = []
    try:
        from functions.base.common.path_utils import get_app_root
        candidates.append(os.path.join(get_app_root(create=False), raw))
    except Exception:
        pass
    candidates.append(raw)
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return candidates[0]


def _is_font_file(path: str) -> bool:
    return (os.path.isfile(path)
            and path.lower().endswith(FONT_EXTENSIONS))


def _has_font_tree(path: str) -> bool:
    """目录下是否存在 context/title 字体子目录。"""
    try:
        return any(
            os.path.isdir(os.path.join(path, entry))
            and entry.lower() in FONT_KINDS
            for entry in os.listdir(path))
    except OSError:
        return False


def _copy_font_file(path: str, target_dir: str, kind: str) -> int:
    """把单个字体文件复制为游戏约定的 ``<kind>/ChineseFont.ttf``。"""
    normalized = str(kind or "context").strip().lower()
    if normalized == "both":
        kinds = FONT_KINDS
    elif normalized in FONT_KINDS:
        kinds = (normalized,)
    else:
        kinds = ("context",)
    count = 0
    for item in kinds:
        dest_dir = os.path.join(target_dir, item)
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copy2(path, os.path.join(dest_dir, FONT_FILENAME))
        count += 1
    return count


def _merge_font_tree(source_dir: str, target_dir: str) -> int:
    """按相对结构把字体树合并到目标 ``Font`` 目录，返回复制文件数。"""
    count = 0
    for root, _dirs, files in os.walk(source_dir):
        rel = os.path.relpath(root, source_dir)
        parts = [] if rel == "." else rel.split(os.sep)
        if parts and parts[0].lower() in FONT_KINDS:
            parts[0] = parts[0].lower()
        dest_dir = os.path.join(target_dir, *parts) if parts else target_dir
        for filename in files:
            if filename.startswith("."):
                continue
            source_file = os.path.join(root, filename)
            if not _is_font_file(source_file):
                continue
            os.makedirs(dest_dir, exist_ok=True)
            shutil.copy2(source_file, os.path.join(dest_dir, filename))
            count += 1
    return count


def _apply_directory(source_dir: str, target_dir: str, kind: str) -> int:
    """应用目录型字体源：优先识别字体树，退化为目录内散装字体文件。"""
    tree = source_dir
    nested = os.path.join(source_dir, "Font")
    if not _has_font_tree(tree) and os.path.isdir(nested) and _has_font_tree(nested):
        tree = nested
    if _has_font_tree(tree):
        return _merge_font_tree(tree, target_dir)
    count = 0
    try:
        names = sorted(os.listdir(tree))
    except OSError:
        return 0
    for filename in names:
        source_file = os.path.join(tree, filename)
        if not _is_font_file(source_file):
            continue
        file_kind = kind
        lower = filename.lower()
        if "title" in lower:
            file_kind = "title"
        elif "context" in lower:
            file_kind = "context"
        count += _copy_font_file(source_file, target_dir, file_kind)
    return count


def apply_custom_font_sources(target_font_dir: str, sources=None) -> int:
    """把插件注册的自定义字体源转移到目标 ``Font`` 目录。

    单个来源失败只打印日志并继续，不影响其它来源与游戏启动流程。

    Args:
        target_font_dir: 游戏语言目录下的 ``Font`` 目标目录。
        sources: 可选字体源列表；缺省使用全局 ``extend_font_source``。

    Returns:
        int: 实际复制的字体文件份数。
    """
    items = extend_font_source if sources is None else list(sources or [])
    if not items:
        return 0
    applied = 0
    for source in items:
        raw = str(getattr(source, "source", source) or "").strip()
        name = str(getattr(source, "name", "") or raw or "?")
        kind = str(getattr(source, "kind", "context") or "context")
        path = _resolve_source(raw)
        if not path or not os.path.exists(path):
            print(f"[Font] 跳过自定义字体源 {name}: 路径不存在 ({raw})")
            continue
        try:
            if os.path.isdir(path):
                done = _apply_directory(path, target_font_dir, kind)
            elif _is_font_file(path):
                done = _copy_font_file(path, target_font_dir, kind)
            else:
                print(f"[Font] 跳过自定义字体源 {name}: 不是字体文件或目录 ({raw})")
                continue
        except Exception as exc:  # noqa: BLE001 - 字体源异常不能阻断启动
            print(f"[Font] 应用自定义字体源 {name} 失败: {exc}")
            continue
        if done > 0:
            applied += done
            print(f"[Font] 自定义字体源 {name} 已转移 {done} 份 -> {target_font_dir}")
    return applied
