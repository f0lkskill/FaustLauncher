# -*- coding: utf-8 -*-
"""把 SmartP 的 buff 枚举表生成成 C++ 头文件。

``buff_keywords.py`` 是 dump.cs 生成的 ``BUFF_UNIQUE_KEYWORD -> 名称`` 表，
native 快照需要同一份映射；两边各写一份迟早会漂移，所以构建前从 Python
生成 ``native/generated/buff_keywords.inc``。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SMARTP = ROOT / 'addons' / 'SmartP'
OUT = SMARTP / 'native' / 'generated' / 'buff_keywords.inc'

sys.path.insert(0, str(SMARTP))
import buff_keywords  # noqa: E402


def c_string(value: str) -> str:
    out = []
    for ch in value:
        code = ord(ch)
        if ch == '\\':
            out.append('\\\\')
        elif ch == '"':
            out.append('\\"')
        elif 0x20 <= code < 0x7F:
            out.append(ch)
        else:
            # 名称目前都是 ASCII；非 ASCII 按 UTF-8 转义，保证源文件编码无关。
            for byte in ch.encode('utf-8'):
                out.append(f'\\x{byte:02X}')
    return ''.join(out)


def main() -> None:
    table = buff_keywords.BUFF_KEYWORDS
    OUT.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        '/* 由 tools/dev/gen_smartp_buff_table.py 生成，勿手改。 */',
        'static const SmartPBuffKeyword kSmartPBuffKeywords[] = {',
    ]
    for key in sorted(table):
        lines.append(f'    {{{int(key)}u, "{c_string(str(table[key]))}"}},')
    lines.append('};')
    lines.append('static const unsigned kSmartPBuffKeywordCount =')
    lines.append('    sizeof(kSmartPBuffKeywords) / sizeof(kSmartPBuffKeywords[0]);')
    OUT.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f'wrote {OUT} ({len(table)} entries)')


if __name__ == '__main__':
    main()
