# -*- coding: utf-8 -*-
"""运行时 UI 本地化热重载。

游戏把主界面 / 设置界面的文本表 ``TextDataSet._uiList`` 只在启动时按当时
语言加载一次。游戏自己的 ``LoadLocal`` 只重载登录、下载、战斗提示四张表，
运行时切换语言不会重建 ``_uiList``，所以设置界面会一直停在旧语言。

这里的做法：

1. 从游戏目录读取目标语言的明文文本表（官方 ``Localize/<lang>``，或
   ``Lang/<自定义汉化包>``）；
2. 写成 ``uilang.bin``，让宿主把每条 ``TextData_UI.content`` 写回游戏内存；
3. 让所有 ``UITextDataLoader`` 重跑自己的 ``SetText()``，旧界面立即刷新，
   新打开的面板也会读到新文本。

不直接改 TMP 字段、不直接调 ``TMP_Text.set_text``，全部走游戏自己的
初始化路径，避免破坏 TMP/UI 内部状态。
"""
from __future__ import annotations

import json
import ast
import re
import struct
import threading
import time
from pathlib import Path

from . import audio

#: ``uilang.bin`` 头部魔数；和 C 侧 WARP_UILANG_MAGIC 一致。
MAGIC = 0x4C495557

#: ``textmap.bin`` 头部魔数；和 C 侧 WARP_TEXTMAP_MAGIC 一致。
TEXTMAP_MAGIC = 0x504D5457
DATA_MAGIC = 0x54414457

#: 官方语言枚举 LOCALIZE_LANGUAGE 到资源目录的映射。
LANG_DIRS = {0: 'kr', 1: 'en', 2: 'jp'}

#: 参与映射构建的文件名关键字（小写匹配）。覆盖 UI、技能、人格、敌人等
#: 会显示在界面上的文本；剧情正文等不做逐句替换，避免误伤动态文本。
MAP_FILE_HINTS = (
    'skill', 'personality', 'character', 'introduction', 'mainuitext',
    'settings', 'ego', 'enemy', 'item', 'buf', 'keyword', 'tutorial',
    'battleuitext', 'uit', 'passive', 'name', 'stage', 'quest', 'announcer',
    'lobby', 'theater', 'battlepass', 'gacha', 'errorcode', 'loginstory',
)

_LEAF_CACHE: dict[str, dict] = {}
_LEAF_LOCK = threading.Lock()

#: 参与 UI 文本重载的文件名关键字（小写匹配）。只挑 UI 相关文件，
#: 避免每次切语言都读近千个剧情 JSON。
UI_FILE_HINTS = ('mainuitext', 'settings', 'loginui', 'uitext')

_log = print


def _filelog(text: str) -> None:
    """写独立日志：启动器里 start() 失败时 print 可能看不到。"""
    try:
        path = _addon_dir().parents[1] / 'logs' / 'lang_reload.log'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as fh:
            fh.write(time.strftime('%H:%M:%S ') + str(text) + '\n')
    except Exception:
        pass


def _addon_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _data_dir(game_dir: str | Path) -> Path:
    return Path(game_dir) / 'LimbusCompany_Data'


def _read_custom_pack(data_dir: Path) -> str:
    """读 ``Lang/config.json`` 的 ``lang``：空串代表使用官方语言。"""
    try:
        cfg = data_dir / 'Lang' / 'config.json'
        if cfg.is_file():
            raw = json.loads(cfg.read_text(encoding='utf-8-sig'))
            return str(raw.get('lang') or '').strip()
    except Exception:
        pass
    return ''


def _target_dir(data_dir: Path, lang: int, pack: str) -> Path | None:
    """目标语言文本目录。自定义汉化包优先于官方语言。"""
    if pack:
        candidate = data_dir / 'Lang' / pack
        if candidate.is_dir():
            return candidate
    code = LANG_DIRS.get(int(lang)) if isinstance(lang, int) else None
    if code:
        candidate = data_dir / 'Assets' / 'Resources_moved' / 'Localize' / code
        if candidate.is_dir():
            return candidate
    return None


def _load_ui_texts(folder: Path) -> dict[str, str]:
    """把目录下所有 UI 相关 JSON 合并成 ``key -> content``。"""
    merged: dict[str, str] = {}
    for path in folder.glob('*.json'):
        if not any(hint in path.name.lower() for hint in UI_FILE_HINTS):
            continue
        try:
            raw = json.loads(path.read_text(encoding='utf-8-sig'))
        except Exception:
            continue
        rows = raw.get('dataList') if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or 'id' not in row:
                continue
            key = str(row.get('id') or '')
            value = str(row.get('content', ''))
            if not key:
                continue
            # 带 {} 占位符的 UI 文本由调用方传参格式化；不同语言占位符数量
            # 可能不一致，硬换会抛 FormatException，这类条目保持原样。
            if '{' in value or '}' in value:
                continue
            merged[key] = value
    return merged


def _write_uilang(path: Path, texts: dict[str, str]) -> int:
    """写 C 侧读取的二进制表；返回条目数。"""
    items = []
    for key, value in texts.items():
        if key is None or value is None:
            continue
        kb = key.encode('utf-8') + b'\0'
        vb = str(value).encode('utf-8') + b'\0'
        # C 侧命令文本区 256 字节，但 uilang.bin 是独立文件，没有该限制。
        if len(kb) > 4096 or len(vb) > 65536:
            continue
        items.append((kb, vb))
    with path.open('wb') as fh:
        fh.write(struct.pack('<II', MAGIC, len(items)))
        for kb, vb in items:
            fh.write(struct.pack('<II', len(kb), len(vb)))
            fh.write(kb)
            fh.write(vb)
    return len(items)


def _flatten(value, prefix, out):
    """把一行 JSON 递归摊平成 ``(文件, id, 路径...) -> 字符串``。

    ``Skills.json`` 里的 ``levelList`` 是 Python 字面量字符串，先
    ``literal_eval`` 再继续，技能名/描述才能按同一路径和英文对齐。
    """
    if isinstance(value, str):
        s = value.strip()
        if len(s) >= 2 and s[0] in '[{' and s[-1] in ']}':
            try:
                parsed = ast.literal_eval(s)
            except Exception:
                out[prefix] = value
                return
            if isinstance(parsed, (list, dict)):
                _flatten(parsed, prefix, out)
                return
        out[prefix] = value
    elif isinstance(value, dict):
        for k, v in value.items():
            _flatten(v, prefix + (str(k),), out)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _flatten(v, prefix + (i,), out)


def _load_language(folder: Path) -> dict:
    """读一个语言目录里所有相关 JSON，返回摊平后的叶子表（带缓存）。"""
    key = str(folder.resolve())
    cached = _LEAF_CACHE.get(key)
    if cached is not None:
        return cached
    out: dict = {}
    for path in folder.rglob('*.json'):
        low = path.name.lower()
        if not any(hint in low for hint in MAP_FILE_HINTS):
            continue
        try:
            raw = json.loads(path.read_text(encoding='utf-8-sig'))
        except Exception:
            continue
        rows = raw.get('dataList') if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            continue
        name = re.sub(r'^(EN|JP|KR)_', '', path.name, flags=re.I).lower()
        for row in rows:
            if not isinstance(row, dict) or 'id' not in row:
                continue
            _flatten(row, (name, str(row['id'])), out)
    with _LEAF_LOCK:
        _LEAF_CACHE[key] = out
    return out


def _language_dirs(data_dir: Path) -> list[Path]:
    """所有可用的语言文本目录：官方三语言 + Lang 下的自定义汉化包。"""
    dirs: list[Path] = []
    for code in LANG_DIRS.values():
        d = data_dir / 'Assets' / 'Resources_moved' / 'Localize' / code
        if d.is_dir():
            dirs.append(d)
    lang_root = data_dir / 'Lang'
    if lang_root.is_dir():
        for d in sorted(lang_root.iterdir()):
            if d.is_dir() and any(d.glob('*.json')):
                dirs.append(d)
    return dirs


def _build_textmap(target_dir: Path, source_dirs: list[Path]) -> dict[str, str]:
    """按 ``(文件,id,嵌套路径)`` 对齐，生成 旧文本→目标文本。"""
    target = _load_language(target_dir)
    pairs: dict[str, str] = {}
    for src in source_dirs:
        try:
            if src.resolve() == target_dir.resolve():
                continue
            leaves = _load_language(src)
        except Exception:
            continue
        for key, old in leaves.items():
            new = target.get(key)
            if isinstance(old, str) and isinstance(new, str) and old and new \
                    and old != new:
                pairs.setdefault(old, new)
    return pairs


def _fnv1a32(data: bytes) -> int:
    h = 2166136261
    for b in data:
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def _write_textmap(path: Path, pairs: dict[str, str]) -> int:
    items = []
    for old, new in pairs.items():
        ob = old.encode('utf-16-le')
        nb = new.encode('utf-16-le')
        if not ob or not nb or len(ob) > 131072 or len(nb) > 131072:
            continue
        items.append((_fnv1a32(ob), len(ob) // 2, len(nb) // 2, ob, nb))
    items.sort(key=lambda item: (item[0], item[3]))
    with path.open('wb') as fh:
        fh.write(struct.pack('<III', TEXTMAP_MAGIC, 1, len(items)))
        for h, ou, nu, ob, nb in items:
            fh.write(struct.pack('<III', h, ou, nu))
            fh.write(ob)
            fh.write(nb)
    return len(items)


_HOOKS_OWNER = 'WarpHookLang'
_HOOKS_READY = False

# ---- 数据字段批量改写 -------------------------------------------------
# 文件前缀 -> (TextDataSet 字段偏移, 类型)
DATA_TABLES = {
    'skills': (0x58, 'skill'),
    'bufs': (0x68, 'buf'),
    'battlekeywords': (0x30, 'keyword'),
    'skilltag': (0x38, 'skilltag'),
    'buffabilities': (0x70, 'buffability'),
    'passives': (0x60, 'passive'),
}
# 普通字段（无嵌套列表）的字符串偏移
DATA_FLAT_FIELDS = {
    'buf': {'name': 0x18, 'desc': 0x20, 'summary': 0x28, 'flavor': 0x30},
    'keyword': {'name': 0x18, 'desc': 0x20, 'flavor': 0x28},
    'skilltag': {'name': 0x18},
    'buffability': {'desc': 0x18, 'variation': 0x20, 'variation2': 0x28},
    'passive': {'name': 0x18, 'desc': 0x20, 'summary': 0x28, 'flavor': 0x30},
}
# 技能等级对象字段
DATA_SKILL_FIELDS = {
    'name': 0x28, 'desc': 0x20, 'flavor': 0x30,
    'rawDesc': 0x38, 'abName': 0x40,
}
DATA_COIN_FIELDS = {'desc': 0x10, 'summary': 0x18}


def _data_records(leaves: dict) -> list:
    """把目标语言叶子表转成 (表偏移, id, 路径, 字段偏移, 文本)。"""
    records = []
    builders = set()
    for key, text in leaves.items():
        if not isinstance(text, str) or not text:
            continue
        try:
            fname, sid, *path = key
        except Exception:
            continue
        spec = None
        for prefix, item in DATA_TABLES.items():
            if fname.startswith(prefix):
                spec = item
                break
        if spec is None:
            continue
        table_off, kind = spec
        steps = []
        field_off = None
        if kind == 'skill':
            # levelList[i].name / levelList[i].coinlist[c].coindescs[d].desc
            if len(path) >= 3 and path[0] == 'levelList':
                try:
                    li = int(path[1])
                except Exception:
                    continue
                steps.append((0x18, li))
                rest = path[2:]
            else:
                continue
            if rest and rest[0] == 'coinlist':
                if len(rest) >= 4 and rest[2] == 'coindescs':
                    try:
                        ci = int(rest[1])
                        di = int(rest[3])
                    except Exception:
                        continue
                    steps.append((0x48, ci))
                    steps.append((0x10, di))
                    if len(rest) >= 5:
                        field_off = DATA_COIN_FIELDS.get(rest[4])
            elif len(rest) >= 1:
                field_off = DATA_SKILL_FIELDS.get(rest[0])
        else:
            if len(path) != 1:
                # 其他表当前没有嵌套文本字段
                continue
            field_off = DATA_FLAT_FIELDS.get(kind, {}).get(path[0])
        if not field_off:
            continue
        records.append((table_off, str(sid), steps, field_off, text))
        if (kind == 'skill' and steps
                and steps[0][0] == 0x18):
            builders.add((str(sid), steps[0][1]))
    # 清空技能等级的描述拼接缓存，否则 GetDesc 会继续返回切语言前的旧串。
    for sid, level_index in builders:
        records.append((0x58, sid, [(0x18, level_index)], 0x10, ''))
    return records


def _write_datatext(path: Path, records: list) -> int:
    items = []
    for table_off, sid, steps, field_off, text in records:
        ib = sid.encode('utf-8') + b'\0'
        tb = text.encode('utf-8') + b'\0' if text else b''
        if len(ib) > 256 or len(tb) > 65536 or len(steps) > 8:
            continue
        items.append((table_off, steps, field_off, ib, tb))
    with path.open('wb') as fh:
        fh.write(struct.pack('<III', DATA_MAGIC, 1, len(items)))
        for table_off, steps, field_off, ib, tb in items:
            fh.write(struct.pack('<IIIII', table_off, len(ib), len(tb),
                                 len(steps), field_off))
            for list_off, index in steps:
                fh.write(struct.pack('<II', list_off, index))
            fh.write(ib)
            fh.write(tb)
    return len(items)


def _ensure_hooks(host, force=False) -> None:
    """注册持续改写钩子：TMP set_text / SetText 命中时按文本映射替换。

    ``force=True`` 时无论如何都重写一次共享表。游戏启动后必须再来一次：
    启动器启动时的早期 push 可能被之后加载的插件覆盖，表现为钩子“注册成功”
    但游戏里根本没有那两行。
    """
    global _HOOKS_READY
    from .host import HF_TEXT_MAP, _tick32
    try:
        host.bind_owner(_HOOKS_OWNER)
        # 上一局残留的 standalone 会让 push 只读；启动器还活着，这里复位。
        try:
            block = host.block()
            if block is not None:
                block.cfg.heartbeat = int(_tick32())
                block.cfg.standalone = 0
                host._standalone_readonly = False
        except Exception:
            pass
        current = host.hooks() or []
        has = any(int(h.get('flags', 0)) & int(HF_TEXT_MAP) for h in current)
        _filelog(f'ensure_hooks: owner={host._current_owner()!r} '
                 f'owners={list(getattr(host, "_owners", {}))!r} '
                 f'hooks={len(current)} has={has}')
        if not has:
            host.clear_hooks()
            host.hook('TMPro.TMP_Text', 'set_text', argc=1, text_map=True)
            host.hook('TMPro.TMP_Text', 'SetText', argc=1, text_map=True)
        if not has or force:
            result = host.push(enabled=True)
            try:
                from .host import (HostHook, HOST_HOOK_OFFSET,
                                   HOST_HOOK_SIZE, HOST_MAX_HOOKS)
                block = host.block()
                base = block.address + HOST_HOOK_OFFSET
                rows = []
                for i in range(HOST_MAX_HOOKS):
                    hk = HostHook.from_address(base + i * HOST_HOOK_SIZE)
                    meth = bytes(hk.method).split(b'\0')[0].decode(
                        'utf-8', 'replace')
                    if meth in ('set_text', 'SetText'):
                        rows.append((i, meth, hex(int(hk.flags) & 0xFFFFFFFF)))
                _filelog(f'ensure_hooks: push -> {result} rows={rows!r}')
            except Exception as exc:  # noqa: BLE001
                _filelog(f'ensure_hooks: push -> {result} 校验失败 {exc!r}')
        _HOOKS_READY = True
    except Exception as exc:  # noqa: BLE001
        import traceback
        _filelog(f'ensure_hooks: 失败 {exc!r}\n{traceback.format_exc()}')


def _read_il2cpp_string(rr, ptr) -> str:
    if not ptr:
        return ''
    units = rr.i32(ptr + 0x10)
    if not units or units <= 0 or units > 8192:
        return ''
    raw = rr.read(ptr + 0x14, units * 2)
    return raw.decode('utf-16-le', 'ignore') if raw else ''


def _refresh_displayed(host, mapping: dict[str, str]) -> int:
    """把当前已显示、但不会再触发 set_text 的文本立即替换掉。"""
    if not mapping:
        return 0
    from .base import find_game_pid
    from .remote import RemoteReader
    try:
        host.make_str('TMPro.TMP_Text', 28)
        host.call('System.Type::GetType', args=(('slot', 28),), sig='S',
                  ret='ref', out_slot=25, via='invoke', main=True)
        host.call('UnityEngine.Object::FindObjectsOfType', args=(('slot', 25),),
                  sig=None, ret='ref', out_slot=26, via='invoke', main=True)
        arr = host.object_ptr(26)
        pid = find_game_pid()
        if not arr or not pid:
            return 0
        rr = RemoteReader(pid)
        try:
            count = rr.i32(arr + 0x18) or 0
            targets = []
            for i in range(min(count, 6000)):
                obj = rr.u64(arr + 0x20 + i * 8)
                if not obj:
                    continue
                text = _read_il2cpp_string(rr, rr.u64(obj + 0xE0))
                new = mapping.get(text)
                if new:
                    targets.append((obj, new))
        finally:
            rr.close()
        applied = 0
        for obj, new in targets[:800]:
            host.put_slot(20, obj)
            if host.make_str(new, 21) != '已执行':
                continue
            if host.call('TMPro.TMP_Text::SetText', slot=20,
                         args=(('slot', 21),), sig='S', ret='void',
                         via='invoke', main=True) == '已执行':
                applied += 1
        return applied
    except Exception as exc:  # noqa: BLE001
        _log(f'[WarpHook] 刷新已显示文本失败：{exc}')
        return 0


def reload_ui(host=None, lang=None, pack=None, log=None) -> str:
    """按当前游戏语言重载 UI 文本，返回一行中文结果。"""
    global _log
    if log is not None:
        _log = log
    if host is None:
        from . import live
        host = live.live('WarpHook').host()
    game_dir = audio.game_dir()
    if not game_dir:
        return '找不到游戏目录'
    data_dir = _data_dir(game_dir)
    if lang is None:
        try:
            lang = host.call('GlobalGameManager::get_Lang', ret='int32',
                             via='invoke', main=True)
        except Exception:
            lang = None
    if not isinstance(lang, int):
        return f'取不到当前语言（{lang!r}）'
    if pack is None:
        pack = _read_custom_pack(data_dir)
    folder = _target_dir(data_dir, lang, pack)
    if folder is None:
        return f'找不到语言文本目录（lang={lang} pack={pack!r}）'

    _ensure_hooks(host, force=True)

    texts = _load_ui_texts(folder)
    if not texts:
        return f'语言目录里没有 UI 文本：{folder}'
    count = _write_uilang(_addon_dir() / 'uilang.bin', texts)
    _log(f'[WarpHook] 准备 UI 文本：{folder.name} / {count} 条')
    apply_ret = host.apply_ui_lang()
    refresh_ret = host.refresh_ui()

    sources = [d for d in _language_dirs(data_dir)
               if d.resolve() != folder.resolve()]
    pairs = _build_textmap(folder, sources)
    map_count = _write_textmap(_addon_dir() / 'textmap.bin', pairs)
    map_ret = host.load_textmap()

    data_records = _data_records(_load_language(folder))
    data_count = _write_datatext(_addon_dir() / 'datatext.bin', data_records)
    data_ret = host.apply_data()

    shown = _refresh_displayed(host, pairs)
    _log(f'[WarpHook] 文本映射：{map_count} 条（{map_ret}）；'
         f'数据字段：{data_count} 条（{data_ret}）；立即替换 {shown} 处')
    _log(f'[WarpHook] UI 文本写回：{apply_ret}；刷新：{refresh_ret}')
    return (f'{folder.name}: UI {apply_ret} / {refresh_ret}，'
            f'映射 {map_count} 条 / 数据 {data_count} 条 / '
            f'立即替换 {shown} 处')


def signature(host):
    """当前语言签名 ``(lang, 自定义包名)``；游戏未就绪时返回 ``None``。"""
    if host is None:
        return None
    try:
        st = host.status() or {}
        if not st.get('hooked'):
            return None
        lang = host.call('GlobalGameManager::get_Lang', ret='int32',
                         via='invoke', main=True)
    except Exception:
        return None
    if not isinstance(lang, int):
        return None
    game_dir = audio.game_dir()
    pack = _read_custom_pack(_data_dir(game_dir)) if game_dir else ''
    return (lang, pack)


def watch(host, stop_event, interval=1.5, settle=1.2, log=None):
    """后台监听语言签名；变化时自动重载 UI 文本。

    ``settle`` 是检测到变化后的等待时间：游戏切语言会先写配置、再走
    ``LoadRemote``，等它做完再覆盖文本表，避免两边互相踩。
    """
    global _log
    if log is not None:
        _log = log
    last = None
    _filelog('watch: started')
    while not stop_event.is_set():
        current = signature(host)
        if current is not None:
            if last is None:
                last = current
                _ensure_hooks(host, force=True)
                _filelog(f'watch: initial sig {current}')
            elif current != last:
                _filelog(f'watch: sig change {last} -> {current}')
                last = current
                if stop_event.wait(settle):
                    break
                try:
                    result = reload_ui(host, lang=current[0], pack=current[1],
                                       log=_log)
                    _filelog(f'watch: reload -> {result}')
                except Exception as exc:  # noqa: BLE001
                    import traceback
                    _log(f'[WarpHook] UI 文本热重载失败：{exc}')
                    _filelog(f'watch: reload failed {exc!r}\n'
                             f'{traceback.format_exc()}')
        if stop_event.wait(interval):
            break


_WATCH_LOCK = threading.Lock()
_WATCH_THREAD = None
_WATCH_STOP = None


def start(host=None, log=None) -> bool:
    """启动后台监听（幂等）。宿主不可用时返回 ``False``。"""
    global _WATCH_THREAD, _WATCH_STOP
    _filelog(f'start called host={"yes" if host is not None else "no"}')
    if host is None:
        from . import live
        try:
            host = live.live('WarpHook').host()
        except Exception as exc:  # noqa: BLE001
            _filelog(f'start: 取宿主失败 {exc!r}')
            return False
    with _WATCH_LOCK:
        if _WATCH_THREAD is not None and _WATCH_THREAD.is_alive():
            return True
        # 钩子必须在启动器进程里注册：独立诊断进程推的钩子会被启动器后续
        # 的 push 覆盖掉。这里先把 TMP 文本改写钩子登记进共享宿主。
        try:
            _ensure_hooks(host)
            _filelog('start: 钩子注册完成')
        except Exception as exc:  # noqa: BLE001
            import traceback
            _filelog(f'start: 钩子注册失败 {exc!r}\n{traceback.format_exc()}')
        _WATCH_STOP = threading.Event()
        _WATCH_THREAD = threading.Thread(
            target=watch, args=(host, _WATCH_STOP),
            kwargs={'log': log}, name='WarpHook-lang-reload', daemon=True)
        _WATCH_THREAD.start()
        _filelog('start: 监听线程已启动')
        return True


def stop() -> None:
    global _WATCH_THREAD, _WATCH_STOP
    with _WATCH_LOCK:
        if _WATCH_STOP is not None:
            _WATCH_STOP.set()
        _WATCH_THREAD = None
        _WATCH_STOP = None
