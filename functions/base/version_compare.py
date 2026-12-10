"""base 子模块：<version_compare>（具体职责见函数文档）。"""

# -*- coding: utf-8 -*-

import re

_RANK_PRERELEASE = 0
_RANK_RELEASE = 1
_RANK_FIX = 2

_PRERELEASE_NAMES = ('alpha', 'beta', 'rc', 'pre', 'dev', 'test')

def parse_version_key(version):
    """解析版本键。

    版本号允许带 ``fix.N`` 和 ``hN`` / ``hotfixN`` 热修复后缀，例如::

        V0.9.9-release.fix.1      -> ((0, 9, 9), 2, 1, 0)
        V0.9.9-release.fix.1.h1   -> ((0, 9, 9), 2, 1, 1)
        V0.9.9-release.fix.2      -> ((0, 9, 9), 2, 2, 0)

    旧版解析只取到 ``fix.N``，会把 ``fix.1.h1`` 和 ``fix.1`` 判成同一个
    版本；这里把 hotfix 序号补进第四段，保证热修复能继续递增，同时
    ``fix.2`` 仍然高于 ``fix.1.h1``（下一轮修复从新的 fix 序号继续）。

    Args:
        version: 版本字符串，允许带前导 ``v``/``V``。

    Returns:
        可比较的元组 ``(nums, rank, fix, hotfix)``。
    """
    text = str(version or '').strip().lstrip('vV')
    match = re.match(r'(\d+(?:\.\d+)*)', text)
    nums = tuple(int(x) for x in match.group(1).split('.')) if match else (0,)
    rest = (text[match.end():] if match else text).lower()

    hotfix = re.search(r'(?:^|[._\-])h(?:otfix)?[._\-]?(\d+)', rest)
    hotfix_no = int(hotfix.group(1)) if hotfix else 0

    if 'fix' in rest:
        fix = re.search(r'fix[._\-]?(\d+)', rest)
        return (nums, _RANK_FIX, int(fix.group(1)) if fix else 1, hotfix_no)
    for name in _PRERELEASE_NAMES:
        if name in rest:
            pre = re.search(rf'{name}[._\-\s]*(\d+)', rest)
            return (nums, _RANK_PRERELEASE,
                    int(pre.group(1)) if pre else 0, hotfix_no)
    return (nums, _RANK_RELEASE, 0, hotfix_no)

def is_newer_version(candidate, current):
    """判断newer版本。"""
    if not str(candidate or '').strip():
        return False
    return parse_version_key(candidate) > parse_version_key(current)
