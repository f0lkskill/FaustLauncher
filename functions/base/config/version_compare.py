"""版本号解析与比较。

支持项目现有的版本命名格式，例如::

    V1.0.0
    V1.0.0-pre.3
    V1.0.0-pre.3.fix.2
    V0.9.9-release.fix.1.h2

比较顺序为：主数字版本 > 发布阶段（预发布 < 正式版）> 预发布序号 >
fix 序号 > hotfix 序号。同一主版本下，``pre.4`` 高于 ``pre.3.fix.2``，
正式版高于任何预发布版本。
"""

import re

#: 预发布阶段顺序；数字越大越新。正式版高于全部预发布阶段。
_PRE_RELEASE_RANKS = {
    "dev": 0,
    "alpha": 1,
    "beta": 2,
    "test": 3,
    "rc": 4,
    "pre": 5,
}
_RELEASE_RANK = 6

_CORE_RE = re.compile(r"(\d+(?:\.\d+)*)")
_HOTFIX_RE = re.compile(r"(?:^|[._\-\s])h(?:otfix)?[._\-]?\s*(\d+)")
_FIX_RE = re.compile(r"(?:^|[._\-\s])fix(?:[._\-]?\s*(\d+))?")
_PRE_RE = re.compile(
    r"(?:^|[._\-\s])(dev|alpha|beta|test|rc|pre)(?:[._\-\s]*(\d+))?"
)


def parse_version_key(version):
    """解析版本号为可比较的元组。

    Returns:
        tuple: ``(数字版本段, 阶段序号, 预发布序号, fix 序号, hotfix 序号)``。
        例如 ``V0.9.9-release.fix.1.h3`` ->
        ``((0, 9, 9), 6, 0, 1, 3)``。
    """
    text = str(version or "").strip().lstrip("vV")
    match = _CORE_RE.match(text)
    if match:
        nums = tuple(int(x) for x in match.group(1).split("."))
        rest = text[match.end():].lower()
    else:
        nums = (0,)
        rest = text.lower()

    hotfix_match = _HOTFIX_RE.search(rest)
    hotfix_no = int(hotfix_match.group(1)) if hotfix_match else 0

    fix_match = _FIX_RE.search(rest)
    fix_no = (int(fix_match.group(1)) if fix_match and fix_match.group(1)
              else (1 if fix_match else 0))

    stage_rank = _RELEASE_RANK
    stage_no = 0
    pre_match = _PRE_RE.search(rest)
    if pre_match:
        stage_rank = _PRE_RELEASE_RANKS.get(pre_match.group(1), 0)
        stage_no = int(pre_match.group(2)) if pre_match.group(2) else 0

    return (nums, stage_rank, stage_no, fix_no, hotfix_no)


def is_newer_version(candidate, current):
    """判断 ``candidate`` 是否严格新于 ``current``。"""
    if not str(candidate or "").strip():
        return False
    return parse_version_key(candidate) > parse_version_key(current)


def _normalize_version_token(version):
    """归一化版本条目键：去空白、忽略大小写与前导 V 前缀。"""
    text = str(version or "").strip().lower()
    if text.startswith("v"):
        text = text[1:].strip()
    return text


def lookup_version_entry(versions, version):
    """在云端 ``versions`` 字典里取条目，兼容有无 ``V`` 前缀或大小写差异。

    云端历史上所有键都带 ``V`` 前缀；若 ``latest_release_version`` 写成
    ``1.0.1-release`` 而键为 ``V1.0.1-release``，直接用 ``dict.get`` 会取不到
    下载地址，导致比较判定有新版本却无法弹窗/下载。
    """
    if not isinstance(versions, dict) or not str(version or "").strip():
        return {}
    entry = versions.get(version)
    if isinstance(entry, dict):
        return entry
    want = _normalize_version_token(version)
    for key, value in versions.items():
        if _normalize_version_token(key) == want:
            return value if isinstance(value, dict) else {}
    return {}
