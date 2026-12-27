# -*- coding: utf-8 -*-
"""warp.game 的门面：把「包装好的一次调用」摆到插件面前。

新手不该认识这些东西：类名、方法名、argc、对象槽、字段偏移、共享内存。
他应该只写::

    game.popup('你好')
    for u in game.units():
        print(u.id, u.hp, [b.key for b in u.buffs()])

    game.on_round_start(lambda battle: print(battle.count, battle.units))

底层能力（钩子、读链、对象槽、共享内存）全在这里被吃掉了，插件碰不到。
**但底层不会被删**：``warp.game`` 上的这些函数都是 ``Live`` 的转发，
想做更细的事仍然可以直接拿 ``warp.plugin.Host`` 自己写。

一个 ``Live`` 实例按插件名懒创建，负责：

- 起一个 ``Service``（等游戏、注入、心跳、状态播报）
- 维护一条「回合开始」钩子和场景缓存
- 把命中的瞬间翻译成回调参数（``Battle`` / ``Unit`` / ``Buff``）
"""

import struct
import threading
import time

from . import audio, env, fields, objects
from .base import log, debug_log
from .host import Host, _owner_of_caller, command_quiet
from .service import Service

# 场景编号 -> 名字（与 objects.SCENES 同源，这里只做转发，方便插件少记一个名字）
SCENES = objects.SCENES

_LIVES = {}


def _live_registry():
    manager = env.ADDON_MANAGER
    if manager is None:
        return _LIVES
    registry = getattr(manager, '_warphook_lives', None)
    if registry is None:
        registry = {}
        try:
            setattr(manager, '_warphook_lives', registry)
        except Exception:  # noqa: BLE001
            return _LIVES
    return registry


def _now():
    return time.time()


#: ``GenerationData`` 的 IL2CPP 布局大小（正好一块命令缓冲）。
_GENERATION_DATA_SIZE = 64
#: ``UNIT_FACTION.ENEMY``。
_FACTION_ENEMY = 1
#: ``UNIT_POSITION`` 名字 → 数值（ERROR=0 / MAIN=1 / SUB=2 / ASSISTANCE=3）。
_UNIT_POSITIONS = {'error': 0, 'main': 1, 'sub': 2, 'assistance': 3}
#: 同步命令临时占用的对象槽（27 是项目预留的 scratch，调用后归还）。
_SLOT_TEMP = objects.SLOT_SCRATCH
_SLOT_SPAWN = _SLOT_TEMP
_SLOT_LIST = _SLOT_TEMP
#: 敌人生成改写的常量槽（31 是 battle_snark 保留位；观察/改写期间占用）。
_SLOT_ENEMY_ID = 31
#: 克隆出来的 StageStaticData 临时槽。
_SLOT_STAGE = 30
#: 关卡表 List 与源元素临时槽；29 是场景槽（钩子每帧写），绝不能用。
_SLOT_STAGE_LIST = _SLOT_TEMP       # 27
_SLOT_STAGE_SOURCE = 26
#: 敌人生成观察事件号（与回合钩子的 30 区分开）。
_SPAWN_EVENT_UNIT = 31
_SPAWN_EVENT_STAGE = 32
_SPAWN_EVENT_PART = 33
#: 受伤观察事件号（避开生成钩子的 31/32/33 与回合钩子的 30）。
_TAKE_HP_DAMAGE_EVENT = 34


def _pack_generation_data(enemy_id, level=-1, sync_level=-1, wave_index=0,
                          first_turn_speed=0, faction=_FACTION_ENEMY,
                          position=1):
    """把 ``Battle.GenerationData`` 打成 64 字节。

    字段偏移（dump.cs:915468）：id 0x00 / level 0x04 / syncLevel 0x08 /
    waveIndex 0x0C / firstTurnSpeed 0x10 / faction 0x14 / position 0x18 /
    startPoint(Nullable<Vector3>) 0x1C / onCreatedUnit 0x30 / isValid 0x38。
    ``startPoint`` 与 ``onCreatedUnit`` 留空（全 0 = null），让游戏的创建
    流程按站位自己摆位。
    """
    data = bytearray(_GENERATION_DATA_SIZE)
    struct.pack_into('<7i', data, 0, int(enemy_id), int(level),
                     int(sync_level), int(wave_index),
                     int(first_turn_speed), int(faction), int(position))
    data[0x38] = 1
    return bytes(data)


def _create_enemy_on(host, enemy_id, level=-1, sync_level=-1, wave_index=0,
                     first_turn_speed=0, position='main', immediate=False,
                     main=True, timeout=3.0):
    """``create_enemy`` 的宿主侧实现（Live 和调试脚本共用）。

    ``main=True``（默认）走 ``CMD_CALL_MAIN``，由游戏主线程命令泵执行：
    默认 ``EnqueueCreateUnit`` + ``ForceCreateUnitsInQueue(ON_START_WAVE)``，
    让游戏按正常 wave 流程创建并跑 ``PickSkills``；``immediate=True`` 则
    主线程直接 ``CreateEnemyInStage`` 并补一次 ``PickSkills``。

    ``main=False`` 保留旧的 worker 队列路径：只入队，等下一回合，不能保证
    ``PickSkills`` 会执行（Abnormality 会变成不出招的空壳）。
    """
    if objects.access(host).manager() is None:
        return {'ok': False,
                'reason': '还没拿到 BattleObjectManager，等一次回合开始后再试'}
    pos = _UNIT_POSITIONS.get(str(position).strip().lower())
    if pos is None:
        return {'ok': False, 'reason': f'未知站位：{position}'}
    data = _pack_generation_data(enemy_id, level=level,
                                 sync_level=sync_level,
                                 wave_index=wave_index,
                                 first_turn_speed=first_turn_speed,
                                 faction=_FACTION_ENEMY, position=pos)
    if not host.write_buf(0, data):
        return {'ok': False, 'reason': '命令缓冲不可用'}
    if main:
        if immediate:
            result = host.call('BattleObjectManager::CreateEnemyInStage',
                               slot=objects.SLOT_MANAGER,
                               args=(('buf', 0),), ret='ref',
                               out_slot=_SLOT_SPAWN, via='invoke',
                               main=True, timeout=timeout)
            if isinstance(result, str):
                return {'ok': False, 'reason': result}
            if not host.object_ptr(_SLOT_SPAWN):
                return {'ok': False, 'reason': '游戏没有返回敌人模型'}
            instance_id = host.read(
                _SLOT_SPAWN, [{'off': 0x68, 'deref': False}],
                kind='int', default=None, timeout=timeout)
            pick = host.call('BattleUnitModel_Abnormality::PickSkills',
                             slot=_SLOT_SPAWN, ret='void', via='invoke',
                             main=True, timeout=timeout)
            return {'ok': True, 'mode': 'main-immediate',
                    'slot': _SLOT_SPAWN, 'instance_id': instance_id,
                    'enemy_id': int(enemy_id), 'position': pos,
                    'pick': pick}
        result = host.call('BattleObjectManager::EnqueueCreateUnit',
                           slot=objects.SLOT_MANAGER,
                           args=(('buf', 0),), ret='void', via='invoke',
                           main=True, timeout=timeout)
        if result != '已执行':
            return {'ok': False, 'reason': result}
        result = host.call('BattleObjectManager::ForceCreateUnitsInQueue',
                           slot=objects.SLOT_MANAGER, args=(0,), ret='void',
                           via='direct', main=True, timeout=timeout)
        if result != '已执行':
            return {'ok': False, 'reason': result}
        queued = host.call('BattleObjectManager::GetWaitingCreateUnitCount',
                           slot=objects.SLOT_MANAGER, ret='int32',
                           via='direct', main=True, timeout=timeout)
        if isinstance(queued, str):
            queued = None
        return {'ok': True, 'mode': 'main-wave', 'queued': queued,
                'enemy_id': int(enemy_id), 'position': pos}
    if not immediate:
        result = host.call('BattleObjectManager::EnqueueCreateUnit',
                           slot=objects.SLOT_MANAGER,
                           args=(('buf', 0),), ret='void', via='invoke',
                           timeout=timeout)
        if result != '已执行':
            return {'ok': False, 'reason': result}
        queued = host.call('BattleObjectManager::GetWaitingCreateUnitCount',
                           slot=objects.SLOT_MANAGER, ret='int32',
                           timeout=timeout)
        if isinstance(queued, str):
            queued = None
        return {'ok': True, 'mode': 'enqueue', 'queued': queued,
                'enemy_id': int(enemy_id), 'position': pos}
    result = host.call('BattleObjectManager::CreateEnemyInStage',
                       slot=objects.SLOT_MANAGER,
                       args=(('buf', 0),), ret='ref',
                       out_slot=_SLOT_SPAWN, via='invoke',
                       timeout=timeout)
    if isinstance(result, str):
        return {'ok': False, 'reason': result}
    if not host.object_ptr(_SLOT_SPAWN):
        return {'ok': False, 'reason': '游戏没有返回敌人模型'}
    instance_id = host.read(_SLOT_SPAWN, [{'off': 0x68, 'deref': False}],
                            kind='int', default=None, timeout=timeout)
    return {'ok': True, 'mode': 'immediate', 'slot': _SLOT_SPAWN,
            'instance_id': instance_id, 'enemy_id': int(enemy_id),
            'position': pos}


def _enemy_spawn_hooks(enemy_id=None):
    """观察游戏自己的敌人生成入口；给了 ``enemy_id`` 就顺手改写。"""
    unit = {
        'klass': 'BattleObjectManager',
        'method': 'CreateEnemyUnit',
        'argc': 9,
        'actions': 0,
        'event': _SPAWN_EVENT_UNIT,
        'reads': [
            {'arg': 1, 'kind': 'int', 'out': 0},
            {'arg': 2, 'kind': 'int', 'out': 1},
            {'arg': 3, 'kind': 'int', 'out': 2},
        ],
    }
    if enemy_id is not None:
        unit['rewrite'] = (1, _SLOT_ENEMY_ID)
    stage = {
        'klass': 'BattleObjectManager',
        'method': 'CreateEnemyInStage',
        'argc': 1,
        'actions': 0,
        'event': _SPAWN_EVENT_STAGE,
        'reads': [
            {'arg': 1, 'off': [0x0], 'deref': [False], 'kind': 'int', 'out': 0},
            {'arg': 1, 'off': [0x4], 'deref': [False], 'kind': 'int', 'out': 1},
            {'arg': 1, 'off': [0x8], 'deref': [False], 'kind': 'int', 'out': 2},
            {'arg': 1, 'off': [0x14], 'deref': [False], 'kind': 'int', 'out': 3},
        ],
    }
    part = {
        'klass': 'AbnormalityPartStaticDataList',
        'method': 'GetData',
        'argc': 1,
        'actions': 0,
        'event': _SPAWN_EVENT_PART,
        'reads': [{'arg': 1, 'kind': 'int', 'out': 0}],
    }
    return [unit, stage, part]


def _take_hp_damage_hooks():
    """只读观察 ``BattleUnitModel.OnTryTakeHpDamage``（6 参版本）。

    dump.cs 里这个方法紧跟在 ``TakeAbsHpDamage`` 后面（RVA 0x1866F00），
    是「即将扣 HP」的统一通知点。先用它做最小验证：如果绝对 HP 伤害也走这里，
    就不用扩 13 参 thunk（现有 thunk 最多 9 参）。

    事件字段：a=受伤单位 instance id / b=finalDamage / c=hpDamage /
    d=dmgSrcType / e=actionOrNull 指针 / f=attackerOrNull 指针 / g=timing。
    """
    unit_id = fields.read_chain('BattleUnitModel', '_instanceID')
    return [{
        'klass': 'BattleUnitModel',
        'method': 'OnTryTakeHpDamage',
        'argc': 6,
        'actions': 0,
        'event': _TAKE_HP_DAMAGE_EVENT,
        'reads': [
            dict(unit_id, arg=0, out=0),
            {'arg': 1, 'kind': 'int', 'out': 1},
            {'arg': 2, 'kind': 'int', 'out': 2},
            {'arg': 3, 'kind': 'int', 'out': 3},
            {'arg': 4, 'kind': 'int', 'out': 4},
            {'arg': 5, 'kind': 'int', 'out': 5},
            {'arg': 6, 'kind': 'int', 'out': 6},
        ],
    }]


_STAGE_LIST_GETTERS = ('get_storyBattleStageList',
                       'get_dungeonBattleStageList',
                       'get_abBattleStageList')


def _stage_locate_on(host, stage_id, timeout=3.0):
    """在 StageStaticDataList.list 里按 id 找元素，返回 (list_slot, index)。

    不能用 ``StageStaticDataList.GetStage``：当前游戏版本里它会返回一个
    字段错位的对象；直接读 ``GetList()`` 的 List 元素是稳定的。
    """
    result = host.call('StaticDataManager::get_Instance', slot=None,
                       ret='ref', out_slot=30, via='invoke', timeout=timeout)
    if isinstance(result, str):
        return None
    for getter in _STAGE_LIST_GETTERS:
        result = host.call('StaticDataManager::' + getter, slot=30,
                           ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            continue
        result = host.call('StageStaticDataList::GetList', slot=31,
                           ret='ref', out_slot=_SLOT_STAGE_LIST,
                           via='invoke', timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(_SLOT_STAGE_LIST):
            continue
        count = host.read(_SLOT_STAGE_LIST, [], kind='count', default=0,
                          timeout=timeout)
        for i in range(count or 0):
            actual = host.read(_SLOT_STAGE_LIST,
                               [{'list': i},
                                {'off': 0x10, 'deref': False}],
                               kind='int', default=None, timeout=timeout)
            if actual == int(stage_id):
                return _SLOT_STAGE_LIST, i
    return None


def _find_stage_on(host, stage_id, timeout=3.0):
    """按 id 找 StageStaticData，并把元素指针放进源对象槽。"""
    located = _stage_locate_on(host, stage_id, timeout)
    if located is None:
        return None
    list_slot, index = located
    host.put_slot(_SLOT_STAGE_SOURCE, 0)
    host.list_item(list_slot, index, _SLOT_STAGE_SOURCE, timeout=timeout)
    return (_SLOT_STAGE_SOURCE if host.object_ptr(_SLOT_STAGE_SOURCE)
            else None)


def _stage_clone_on(host, source_id, strip_story=True, slot=_SLOT_STAGE,
                    timeout=3.0):
    """克隆一个 StageStaticData，并去掉剧情/事件脚本字段。"""
    located = _stage_locate_on(host, source_id, timeout)
    if located is None:
        return {'ok': False, 'reason': f'找不到关卡 {source_id}',
                'source_id': int(source_id)}
    list_slot, index = located
    host.put_slot(_SLOT_STAGE_SOURCE, 0)
    host.list_item(list_slot, index, _SLOT_STAGE_SOURCE, timeout=timeout)
    if not host.object_ptr(_SLOT_STAGE_SOURCE):
        return {'ok': False, 'reason': '读取关卡失败',
                'source_id': int(source_id)}
    result = host.call('System.Object::MemberwiseClone',
                       slot=_SLOT_STAGE_SOURCE,
                       ret='ref', out_slot=slot, via='invoke',
                       timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(slot):
        return {'ok': False, 'reason': result or '克隆失败',
                'source_id': int(source_id)}
    cleared = []
    if strip_story:
        for name, off in (('story', 0x60), ('eventScriptName', 0xA0)):
            host.write_int(slot, off, 0, timeout=timeout)
            host.write_int(slot, off + 4, 0, timeout=timeout)
            cleared.append(name)
    stage_id = host.read(slot, [{'off': 0x10, 'deref': False}],
                         kind='int', default=None, timeout=timeout)
    return {'ok': True, 'source_id': int(source_id), 'slot': slot,
            'stage_id': stage_id, 'cleared': cleared,
            'list_slot': list_slot, 'index': index}


def _i32_at(host, slot, off, timeout=3.0):
    return host.read(slot, [{'off': int(off), 'deref': False}],
                     kind='int', default=0, timeout=timeout) or 0


def _ptr_at(host, slot, off, timeout=3.0):
    lo = _i32_at(host, slot, off, timeout) & 0xFFFFFFFF
    hi = _i32_at(host, slot, off + 4, timeout) & 0xFFFFFFFF
    return (hi << 32) | lo


def _set_ptr_at(host, slot, off, ptr, timeout=3.0):
    ptr = int(ptr) & 0xFFFFFFFFFFFFFFFF
    host.write_int(slot, off, ptr & 0xFFFFFFFF, timeout=timeout)
    host.write_int(slot, off + 4, (ptr >> 32) & 0xFFFFFFFF, timeout=timeout)


def _stage_clear_scripts_on(host, slot, timeout=3.0):
    """清掉事件脚本/关卡脚本，但保留 story 供 LeaveStageForStoryBattle。"""
    for name, off in (('eventScriptName', 0xA0),):
        host.write_int(slot, off, 0, timeout=timeout)
        host.write_int(slot, off + 4, 0, timeout=timeout)
    for name, off in (('abnormalityEventList', 0x90),
                      ('stageScriptList', 0x98)):
        # 克隆 List 对象后把克隆的 count 置 0；保留非 null 的空 List，
        # 避免 StageModel.Init 在 stageScriptList == null 时 NRE。
        list_ptr = _ptr_at(host, slot, off, timeout)
        if not list_ptr:
            continue
        host.put_slot(24, list_ptr)
        result = host.call('System.Object::MemberwiseClone', slot=24,
                           ret='ref', out_slot=23, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(23):
            continue
        host.write_int(23, 0x18, 0, timeout=timeout)
        _set_ptr_at(host, slot, off, host.object_ptr(23), timeout)


def _stage_set_wave_on(host, slot, enemy_ids, level=-1, sync_level=1,
                       count=-1, wave_index=None, timeout=3.0):
    """替换 StageStaticData.waveList 里的 EnemyData。

    ``enemy_ids`` 可以是单个 int 或列表；列表比敌人多时循环使用。
    """
    if isinstance(enemy_ids, int):
        enemy_ids = [enemy_ids]
    enemy_ids = [int(x) for x in enemy_ids]
    if not enemy_ids:
        return {'ok': False, 'reason': '没有敌人 id'}
    result = host.call('StageStaticData::get_StaticWaveList', slot=slot,
                       ret='ref', out_slot=25, via='invoke',
                       timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(25):
        return {'ok': False, 'reason': result or '取 waveList 失败'}
    waves = host.read(25, [], kind='count', default=0, timeout=timeout) or 0
    targets = (range(waves) if wave_index is None else [int(wave_index)])
    changed = []
    for wi in targets:
        if not 0 <= wi < waves:
            continue
        host.put_slot(24, 0)
        host.list_item(25, wi, 24, timeout=timeout)
        unit_list = _ptr_at(host, 24, 0x18, timeout)
        if not unit_list:
            continue
        host.put_slot(23, unit_list)
        n = host.read(23, [], kind='count', default=0, timeout=timeout) or 0
        for ei in range(n):
            host.put_slot(22, 0)
            host.list_item(23, ei, 22, timeout=timeout)
            if not host.object_ptr(22):
                continue
            enemy_id = enemy_ids[ei % len(enemy_ids)]
            host.write_int(22, 0x10, enemy_id, timeout=timeout)
            if level >= 0:
                host.write_int(22, 0x14, int(level), timeout=timeout)
            if count >= 0:
                host.write_int(22, 0x18, int(count), timeout=timeout)
            if sync_level >= 0:
                host.write_int(22, 0x1C, int(sync_level), timeout=timeout)
            changed.append({'wave': wi, 'index': ei, 'enemy_id': enemy_id})
    return {'ok': bool(changed), 'changed': changed,
            'reason': None if changed else '没有可写的 wave/敌人'}


def _list_insert_top(host, list_slot, value_slot, timeout=3.0):
    """把元素插到 List 顶部，必要时先扩容。

    ``host.list_insert`` 只在底层数组有空余容量时成功；直接 append 再
    insert 常常因为容量刚好用尽而静默失败，元素就留在了末尾。这里先按需
    append（append 会分配更大的托管数组）撑出容量，再插到 0，最后把
    count 截断回“原数量 + 1”，去掉扩容时追加的重复元素。
    """
    original = host.read(list_slot, [], kind='count', default=0,
                         timeout=timeout) or 0
    items = _ptr_at(host, list_slot, 0x10, timeout)
    if not items:
        return 'no items array'
    ok = ('\u5df2\u6267\u884c', '\u6210\u529f')
    for _ in range(8):
        count = host.read(list_slot, [], kind='count', default=0,
                          timeout=timeout) or 0
        host.put_slot(18, items)
        capacity = _i32_at(host, 18, 0x18, timeout)
        if capacity >= count + 1:
            break
        appended = host.list_append(list_slot, value_slot, timeout=timeout)
        if appended not in ok:
            return appended
        items = _ptr_at(host, list_slot, 0x10, timeout)
    inserted = host.list_insert(list_slot, 0, value_slot, timeout=timeout)
    if inserted not in ok:
        return inserted
    host.write_int(list_slot, 0x18, original + 1, timeout=timeout)
    return '\u5df2\u6267\u884c'


def _clone_list_on(host, src_slot, out_slot, clone_items=True, timeout=3.0):
    """克隆一个 List<T>：复制 List 对象、底层数组，可选逐个克隆元素。"""
    result = host.call('System.Object::MemberwiseClone', slot=src_slot,
                       ret='ref', out_slot=out_slot, via='invoke',
                       timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(out_slot):
        return False
    items = _ptr_at(host, src_slot, 0x10, timeout)
    if items:
        host.put_slot(18, items)
        result = host.call('System.Array::Clone', slot=18, ret='ref',
                           out_slot=17, via='invoke', timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(17):
            return False
        _set_ptr_at(host, out_slot, 0x10, host.object_ptr(17), timeout)
    if clone_items:
        count = host.read(src_slot, [], kind='count', default=0,
                          timeout=timeout) or 0
        for i in range(count):
            host.put_slot(16, 0)
            host.list_item(src_slot, i, 16, timeout=timeout)
            result = host.call('System.Object::MemberwiseClone', slot=16,
                               ret='ref', out_slot=15, via='invoke',
                               timeout=timeout)
            if isinstance(result, str) or not host.object_ptr(15):
                return False
            result = host.set_list_item(out_slot, i, 15, timeout=timeout)
            if result not in ('已执行', '成功'):
                return False
    return True


def _deep_clone_stage_on(host, source_id, slot=_SLOT_STAGE, timeout=3.0,
                         strip_story=False):
    """深拷贝 StageStaticData：wave/敌人/脚本列表都不再共享源关卡。"""
    located = _stage_locate_on(host, source_id, timeout)
    if located is None:
        return {'ok': False, 'reason': f'找不到关卡 {source_id}',
                'source_id': int(source_id)}
    list_slot, index = located
    host.put_slot(26, 0)
    host.list_item(list_slot, index, 26, timeout=timeout)
    if not host.object_ptr(26):
        return {'ok': False, 'reason': '读取源关卡失败',
                'source_id': int(source_id)}
    result = host.call('System.Object::MemberwiseClone', slot=26,
                       ret='ref', out_slot=slot, via='invoke',
                       timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(slot):
        return {'ok': False, 'reason': result or '克隆关卡失败',
                'source_id': int(source_id)}

    # wave 列表：先克隆 List，再克隆每个 Wave 和它的敌人列表。
    result = host.call('StageStaticData::get_StaticWaveList', slot=26,
                       ret='ref', out_slot=25, via='invoke',
                       timeout=timeout)
    if not isinstance(result, str) and host.object_ptr(25):
        if not _clone_list_on(host, 25, 24, clone_items=False,
                              timeout=timeout):
            return {'ok': False, 'reason': '克隆 waveList 失败'}
        _set_ptr_at(host, slot, 0xB0, host.object_ptr(24), timeout)
        count = host.read(25, [], kind='count', default=0,
                          timeout=timeout) or 0
        for wi in range(count):
            host.put_slot(23, 0)
            host.list_item(25, wi, 23, timeout=timeout)
            result = host.call('System.Object::MemberwiseClone', slot=23,
                               ret='ref', out_slot=22, via='invoke',
                               timeout=timeout)
            if isinstance(result, str) or not host.object_ptr(22):
                return {'ok': False, 'reason': '克隆 Wave 失败'}
            for off in (0x18, 0x20, 0x28, 0x30):
                ul = _ptr_at(host, 23, off, timeout)
                if not ul:
                    continue
                host.put_slot(21, ul)
                if not _clone_list_on(host, 21, 20, clone_items=True,
                                      timeout=timeout):
                    return {'ok': False, 'reason': f'克隆 Wave 列表 {off:#x} 失败'}
                _set_ptr_at(host, 22, off, host.object_ptr(20), timeout)
            result = host.set_list_item(24, wi, 22, timeout=timeout)
            if result not in ('已执行', '成功'):
                return {'ok': False, 'reason': '写回 Wave 失败'}

    # 脚本/事件列表：复制为独立空 List，避免 null 让 StageModel.Init NRE。
    for off in (0x90, 0x98):
        p = _ptr_at(host, 26, off, timeout)
        if not p:
            continue
        host.put_slot(21, p)
        if not _clone_list_on(host, 21, 20, clone_items=False,
                              timeout=timeout):
            return {'ok': False, 'reason': f'克隆脚本列表 {off:#x} 失败'}
        host.write_int(20, 0x18, 0, timeout=timeout)
        _set_ptr_at(host, slot, off, host.object_ptr(20), timeout)

    story = _ptr_at(host, 26, 0x60, timeout)
    if story:
        host.put_slot(21, story)
        result = host.call('System.Object::MemberwiseClone', slot=21,
                           ret='ref', out_slot=20, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(20):
            return {'ok': False, 'reason': result or 'clone story failed'}
        if strip_story:
            # Keep a StoryInfo instance so LeaveStageForStoryBattle does not
            # dereference null, but empty its enter/exit arrays and detail list.
            for off in (0x10, 0x18):
                array_ptr = _ptr_at(host, 20, off, timeout)
                if not array_ptr:
                    continue
                host.put_slot(22, array_ptr)
                array_result = host.call('System.Object::MemberwiseClone',
                                         slot=22, ret='ref', out_slot=23,
                                         via='invoke', timeout=timeout)
                if (not isinstance(array_result, str) and
                        host.object_ptr(23)):
                    host.write_int(23, 0x18, 0, timeout=timeout)
                    _set_ptr_at(host, 20, off, host.object_ptr(23), timeout)
            others_ptr = _ptr_at(host, 20, 0x20, timeout)
            if others_ptr:
                host.put_slot(22, others_ptr)
                if _clone_list_on(host, 22, 23, clone_items=False,
                                  timeout=timeout):
                    host.write_int(23, 0x18, 0, timeout=timeout)
                    _set_ptr_at(host, 20, 0x20, host.object_ptr(23), timeout)
        _set_ptr_at(host, slot, 0x60, host.object_ptr(20), timeout)
    elif strip_story:
        _set_ptr_at(host, slot, 0x60, 0, timeout)
    host.write_int(slot, 0xA0, 0, timeout=timeout)
    host.write_int(slot, 0xA4, 0, timeout=timeout)
    stage_id = host.read(slot, [{'off': 0x10, 'deref': False}],
                         kind='int', default=None, timeout=timeout)
    return {'ok': True, 'source_id': int(source_id), 'slot': slot,
            'stage_id': stage_id, 'cleared': [], 'deep': True,
            'list_slot': list_slot, 'index': index}


def _find_stage_node_list_on(host, node_id, part_list_ptr=None, timeout=3.0):
    """找到包含 ``node_id`` 的 stageNodeList，返回 (list_ptr, index)。"""
    if not part_list_ptr:
        result = host.call('StaticDataManager::get_Instance', slot=None,
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            return None
        result = host.call('StaticDataManager::get_partList', slot=30,
                           ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(31):
            return None
        part_list_ptr = _ptr_at(host, 31, 0x10, timeout)
    if not part_list_ptr:
        return None
    host.put_slot(24, part_list_ptr)
    parts = host.read(24, [], kind='count', default=0, timeout=timeout) or 0
    for pi in range(parts):
        host.put_slot(23, 0)
        host.list_item(24, pi, 23, timeout=timeout)
        subs_ptr = _ptr_at(host, 23, 0x20, timeout)
        if not subs_ptr:
            continue
        host.put_slot(22, subs_ptr)
        subs = host.read(22, [], kind='count', default=0, timeout=timeout) or 0
        for si in range(subs):
            host.put_slot(21, 0)
            host.list_item(22, si, 21, timeout=timeout)
            nodes_ptr = _ptr_at(host, 21, 0x58, timeout)
            if not nodes_ptr:
                continue
            host.put_slot(20, nodes_ptr)
            nodes = host.read(20, [], kind='count', default=0, timeout=timeout) or 0
            for ni in range(nodes):
                host.put_slot(19, 0)
                host.list_item(20, ni, 19, timeout=timeout)
                if _i32_at(host, 19, 0x10, timeout) == int(node_id):
                    return host.object_ptr(20), ni
    return None


def _find_spare_stage_node_list_on(host, part_list_ptr=None, timeout=3.0):
    """找一个还有空余容量的 stageNodeList，返回 (list_ptr, subchapter_id)。"""
    if not part_list_ptr:
        result = host.call('StaticDataManager::get_Instance', slot=None,
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            return None
        result = host.call('StaticDataManager::get_partList', slot=30,
                           ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(31):
            return None
        part_list_ptr = _ptr_at(host, 31, 0x10, timeout)
    if not part_list_ptr:
        return None
    host.put_slot(24, part_list_ptr)
    parts = host.read(24, [], kind='count', default=0, timeout=timeout) or 0
    for pi in range(parts):
        host.put_slot(23, 0)
        host.list_item(24, pi, 23, timeout=timeout)
        subs_ptr = _ptr_at(host, 23, 0x20, timeout)
        if not subs_ptr:
            continue
        host.put_slot(22, subs_ptr)
        subs = host.read(22, [], kind='count', default=0, timeout=timeout) or 0
        for si in range(subs):
            host.put_slot(21, 0)
            host.list_item(22, si, 21, timeout=timeout)
            sub_id = _i32_at(host, 21, 0x14, timeout)
            nodes_ptr = _ptr_at(host, 21, 0x58, timeout)
            if not nodes_ptr:
                continue
            host.put_slot(20, nodes_ptr)
            count = host.read(20, [], kind='count', default=0,
                              timeout=timeout) or 0
            items = _ptr_at(host, 20, 0x10, timeout)
            if not items:
                continue
            host.put_slot(19, items)
            capacity = _i32_at(host, 19, 0x18, timeout)
            if count < capacity:
                return host.object_ptr(20), sub_id
    return None


def _find_unused_stage_node_on(host, part_list_ptr, timeout=3.0):
    """找一个没有被任何 SubchapterUIList.nodeId 引用的 StageNodeInfo。

    返回 (node_ptr, node_id, subchapter_id, main_chapter_id)。
    """
    used = set()
    host.put_slot(24, part_list_ptr)
    parts = host.read(24, [], kind='count', default=0, timeout=timeout) or 0
    for pi in range(parts):
        host.put_slot(23, 0)
        host.list_item(24, pi, 23, timeout=timeout)
        ui_ptr = _ptr_at(host, 23, 0x28, timeout)
        if not ui_ptr:
            continue
        host.put_slot(22, ui_ptr)
        count = host.read(22, [], kind='count', default=0,
                          timeout=timeout) or 0
        for ui in range(count):
            host.put_slot(21, 0)
            host.list_item(22, ui, 21, timeout=timeout)
            used.add(_i32_at(host, 21, 0x18, timeout))
    for pi in range(parts):
        host.put_slot(23, 0)
        host.list_item(24, pi, 23, timeout=timeout)
        subs_ptr = _ptr_at(host, 23, 0x20, timeout)
        if not subs_ptr:
            continue
        host.put_slot(22, subs_ptr)
        subs = host.read(22, [], kind='count', default=0, timeout=timeout) or 0
        for si in range(subs):
            host.put_slot(21, 0)
            host.list_item(22, si, 21, timeout=timeout)
            sub_id = _i32_at(host, 21, 0x14, timeout)
            main_id = _i32_at(host, 21, 0x10, timeout)
            nodes_ptr = _ptr_at(host, 21, 0x58, timeout)
            if not nodes_ptr:
                continue
            host.put_slot(20, nodes_ptr)
            count = host.read(20, [], kind='count', default=0,
                              timeout=timeout) or 0
            for ni in range(count):
                host.put_slot(19, 0)
                host.list_item(20, ni, 19, timeout=timeout)
                node_id = _i32_at(host, 19, 0x10, timeout)
                flags = _i32_at(host, 19, 0x50, timeout) & 0xFFFF
                # 只复用被标记 hidden / invisible 的节点，避免替换掉真实
                # 章节地图里的可见节点（之前就是这样让原节点消失的）。
                if (node_id and node_id not in used and
                        (flags & 0x0101)):
                    return host.object_ptr(19), node_id, sub_id, main_id, host.object_ptr(20), ni
    return None


def _remove_subchapter_on(host, part_slot, sub_id, timeout=3.0):
    """从 PartStaticData.subchapters 删除一个临时 SubChapterData。"""
    subs_ptr = _ptr_at(host, part_slot, 0x20, timeout)
    if not subs_ptr:
        return False
    host.put_slot(7, subs_ptr)
    count = host.read(7, [], kind='count', default=0, timeout=timeout) or 0
    found = None
    for i in range(count):
        host.put_slot(6, 0)
        host.list_item(7, i, 6, timeout=timeout)
        if _i32_at(host, 6, 0x14, timeout) == int(sub_id):
            found = i
            break
    if found is None:
        return False
    if found < count - 1:
        host.put_slot(6, 0)
        host.list_item(7, count - 1, 6, timeout=timeout)
        host.set_list_item(7, found, 6, timeout=timeout)
    host.write_int(7, 0x18, count - 1, timeout=timeout)
    return True


def _chapter_add_node_top_on(host, source_ui, source_sub_id, source_node_id,
                             source_node_list, source_node_index, new_node_id,
                             stage_id, new_subchapter_id, timeout=3.0):
    """Add a cloned node to the existing Walpu3 subchapter without replacing it."""
    source_main_id = _i32_at(host, source_ui, 0x10, timeout)
    host.put_slot(24, source_node_list)
    host.put_slot(6, 0)
    host.list_item(24, source_node_index, 6, timeout=timeout)
    if not host.object_ptr(6):
        return {'ok': False, 'reason': 'source StageNodeInfo is null'}
    result = host.call('System.Object::MemberwiseClone', slot=6,
                       ret='ref', out_slot=5, via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(5):
        return {'ok': False, 'reason': result or 'clone StageNodeInfo failed'}
    host.write_int(5, 0x10, int(new_node_id), timeout=timeout)
    host.write_int(5, 0x1C, int(stage_id), timeout=timeout)
    host.write_int(5, 0x68, int(new_subchapter_id), timeout=timeout)
    host.write_int(5, 0x50, 0, timeout=timeout)
    host.write_int(5, 0x51, 0, timeout=timeout)
    host.write_int(5, 0x78, 0, timeout=timeout)
    # The UI is ordered by the node list, so the clone must land at index 0
    # (capacity-safe insert), not at the tail.
    inserted = _list_insert_top(host, 24, 5, timeout=timeout)
    if inserted not in ('\u5df2\u6267\u884c', '\u6210\u529f'):
        return {'ok': False, 'reason': inserted or 'insert StageNodeInfo failed'}

    result = host.call('System.Object::MemberwiseClone', slot=source_ui,
                       ret='ref', out_slot=17, via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(17):
        return {'ok': False, 'reason': result or 'clone UI failed'}
    rel_ptr = _ptr_at(host, source_ui, 0x30, timeout)
    if rel_ptr:
        host.put_slot(16, rel_ptr)
        result = host.call('System.Object::MemberwiseClone', slot=16,
                           ret='ref', out_slot=15, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(15):
            return {'ok': False, 'reason': result or 'clone relatedData failed'}
        host.write_int(15, 0x14, int(new_subchapter_id), timeout=timeout)
        host.write_int(15, 0x18, int(new_node_id), timeout=timeout)
        _set_ptr_at(host, 17, 0x30, host.object_ptr(15), timeout)
    else:
        _set_ptr_at(host, 17, 0x30, 0, timeout)
    cfg_ptr = _ptr_at(host, source_ui, 0x38, timeout)
    if cfg_ptr:
        host.put_slot(14, cfg_ptr)
        result = host.call('System.Object::MemberwiseClone', slot=14,
                           ret='ref', out_slot=13, via='invoke',
                           timeout=timeout)
        if not isinstance(result, str) and host.object_ptr(13):
            _set_ptr_at(host, 17, 0x38, host.object_ptr(13), timeout)
    host.write_int(17, 0x10, int(source_main_id), timeout=timeout)
    host.write_int(17, 0x14, int(new_subchapter_id), timeout=timeout)
    host.write_int(17, 0x18, int(new_node_id), timeout=timeout)
    host.write_int(17, 0x20, 1, timeout=timeout)
    host.write_int(17, 0x48, 3, timeout=timeout)

    inserted = _list_insert_top(host, 1, 17, timeout=timeout)
    if inserted not in ('\u5df2\u6267\u884c', '\u6210\u529f'):
        return {'ok': False, 'reason': inserted or 'insert UI failed'}
    return {'ok': True, 'source_node_id': int(source_node_id),
            'node_id': int(new_node_id), 'stage_id': int(stage_id),
            'ui_index': 0, 'node_index': 0,
            'target_subchapter_id': int(new_subchapter_id)}


def _chapter_add_top_on(host, source_node_id, new_node_id, stage_id,
                        source_subchapter_id=None, new_subchapter_id=9910,
                        timeout=3.0):
    """Copy a Walpu3 entry into a new top subchapter without replacing data.

    The old implementation borrowed an unused StageNodeInfo and overwrote its
    stageId.  That mutates an existing static-data node and can corrupt another
    chapter.  This version clones the source node list, clears only the clone,
    appends a cloned source node, and keeps the source and all existing UI
    entries intact.
    """
    result = host.call('StaticDataManager::get_Instance', slot=None,
                       ret='ref', out_slot=30, via='invoke', timeout=timeout)
    if isinstance(result, str):
        return {'ok': False, 'reason': result}
    result = host.call('StaticDataManager::get_partList', slot=30,
                       ret='ref', out_slot=31, via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(31):
        return {'ok': False, 'reason': result or 'get partList failed'}
    part_list_ptr = _ptr_at(host, 31, 0x10, timeout)
    if not part_list_ptr:
        return {'ok': False, 'reason': 'partList.list is null'}
    host.put_slot(24, part_list_ptr)
    parts = host.read(24, [], kind='count', default=0, timeout=timeout) or 0

    found = False
    ui_list_ptr = 0
    for pi in range(parts):
        host.put_slot(23, 0)
        host.list_item(24, pi, 23, timeout=timeout)
        candidate = _ptr_at(host, 23, 0x28, timeout)
        if not candidate:
            continue
        host.put_slot(22, candidate)
        ui_count = host.read(22, [], kind='count', default=0,
                             timeout=timeout) or 0
        for ui in range(ui_count):
            host.put_slot(21, 0)
            host.list_item(22, ui, 21, timeout=timeout)
            if (_i32_at(host, 21, 0x48, timeout) == 3 and
                    _i32_at(host, 21, 0x18, timeout) == int(source_node_id)):
                host.put_slot(11, host.object_ptr(23))
                host.put_slot(2, host.object_ptr(21))
                ui_list_ptr = host.object_ptr(22)
                found = True
                break
        if found:
            break
    if not found:
        return {'ok': False, 'reason': f'UI node {source_node_id} not found'}

    host.put_slot(1, ui_list_ptr)
    source_ui = 2
    source_sub_id = _i32_at(host, source_ui, 0x14, timeout)
    source_main_id = _i32_at(host, source_ui, 0x10, timeout)

    # Locate the source node list, then clone the container and its backing
    # array.  Clearing the clone's count is safe: the source list keeps all
    # its nodes and the clone gets only the new node below.
    owner = _find_stage_node_list_on(host, source_node_id, part_list_ptr,
                                     timeout=timeout)
    if owner is None:
        return {'ok': False, 'reason': f'StageNodeInfo {source_node_id} not found'}
    source_node_list, source_node_index = owner
    if int(new_subchapter_id) == int(source_sub_id):
        return _chapter_add_node_top_on(
            host, source_ui, source_sub_id, source_node_id,
            source_node_list, source_node_index, new_node_id, stage_id,
            new_subchapter_id, timeout=timeout)
    host.put_slot(24, source_node_list)
    if not _clone_list_on(host, 24, 3, clone_items=False, timeout=timeout):
        return {'ok': False, 'reason': 'clone stageNodeList failed'}
    host.write_int(3, 0x18, 0, timeout=timeout)

    host.put_slot(4, source_node_list)
    host.put_slot(6, 0)
    host.list_item(4, source_node_index, 6, timeout=timeout)
    if not host.object_ptr(6):
        return {'ok': False, 'reason': 'source StageNodeInfo is null'}
    result = host.call('System.Object::MemberwiseClone', slot=6,
                       ret='ref', out_slot=5, via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(5):
        return {'ok': False, 'reason': result or 'clone StageNodeInfo failed'}
    host.write_int(5, 0x10, int(new_node_id), timeout=timeout)
    host.write_int(5, 0x1C, int(stage_id), timeout=timeout)
    host.write_int(5, 0x68, int(new_subchapter_id), timeout=timeout)
    host.write_int(5, 0x50, 0, timeout=timeout)
    host.write_int(5, 0x51, 0, timeout=timeout)
    host.write_int(5, 0x78, 0, timeout=timeout)
    host.put_slot(4, host.object_ptr(3))
    appended = host.list_append(4, 5, timeout=timeout)
    if appended not in ('\u5df2\u6267\u884c', '\u6210\u529f'):
        return {'ok': False, 'reason': appended or 'append StageNodeInfo failed'}

    # Clone the UI wrapper and its related/config payloads.
    result = host.call('System.Object::MemberwiseClone', slot=source_ui,
                       ret='ref', out_slot=17, via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(17):
        return {'ok': False, 'reason': result or 'clone UI failed'}
    rel_ptr = _ptr_at(host, source_ui, 0x30, timeout)
    if rel_ptr:
        host.put_slot(16, rel_ptr)
        result = host.call('System.Object::MemberwiseClone', slot=16,
                           ret='ref', out_slot=15, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(15):
            return {'ok': False, 'reason': result or 'clone relatedData failed'}
        host.write_int(15, 0x14, int(new_subchapter_id), timeout=timeout)
        host.write_int(15, 0x18, int(new_node_id), timeout=timeout)
        _set_ptr_at(host, 17, 0x30, host.object_ptr(15), timeout)
    else:
        _set_ptr_at(host, 17, 0x30, 0, timeout)
    cfg_ptr = _ptr_at(host, source_ui, 0x38, timeout)
    if cfg_ptr:
        host.put_slot(14, cfg_ptr)
        result = host.call('System.Object::MemberwiseClone', slot=14,
                           ret='ref', out_slot=13, via='invoke',
                           timeout=timeout)
        if not isinstance(result, str) and host.object_ptr(13):
            _set_ptr_at(host, 17, 0x38, host.object_ptr(13), timeout)
    host.write_int(17, 0x10, int(source_main_id), timeout=timeout)
    host.write_int(17, 0x14, int(new_subchapter_id), timeout=timeout)
    host.write_int(17, 0x18, int(new_node_id), timeout=timeout)
    host.write_int(17, 0x20, 1, timeout=timeout)
    host.write_int(17, 0x48, 3, timeout=timeout)

    # Clone SubChapterData and point only the clone at the new node list.
    result = host.call('PartStaticDataList::GetChapter', slot=31,
                       args=(int(source_sub_id),), ret='ref', out_slot=9,
                       via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(9):
        return {'ok': False, 'reason': result or 'get source SubChapterData failed'}
    result = host.call('System.Object::MemberwiseClone', slot=9,
                       ret='ref', out_slot=8, via='invoke', timeout=timeout)
    if isinstance(result, str) or not host.object_ptr(8):
        return {'ok': False, 'reason': result or 'clone SubChapterData failed'}
    host.write_int(8, 0x14, int(new_subchapter_id), timeout=timeout)
    host.write_int(8, 0x68, int(new_node_id), timeout=timeout)
    _set_ptr_at(host, 8, 0x58, host.object_ptr(3), timeout)

    chapter_list = _ptr_at(host, 11, 0x20, timeout)
    host.put_slot(10, chapter_list)
    chapter_before = (host.read(10, [], kind='count', default=0,
                                timeout=timeout) or 0) if chapter_list else 0
    ui_before = host.read(1, [], kind='count', default=0,
                          timeout=timeout) or 0
    result = host.call('PartStaticData::AddSubChapter', slot=11,
                       args=(('slot', 8),), ret='void', via='invoke',
                       timeout=timeout)
    if result != '\u5df2\u6267\u884c':
        return {'ok': False, 'reason': result or 'AddSubChapter failed'}
    result = host.call('PartStaticData::AddSubChapterUI', slot=11,
                       args=(('slot', 17),), ret='void', via='invoke',
                       timeout=timeout)
    if result != '\u5df2\u6267\u884c':
        return {'ok': False, 'reason': result or 'AddSubChapterUI failed'}

    # Both Add methods append.  Insert the clone at index 0, then drop the
    # duplicate at the end by restoring the original count.  All original
    # entries remain in their original relative order.
    if chapter_list:
        chapter_inserted = host.list_insert(10, 0, 8, timeout=timeout)
        if chapter_inserted in ('\u5df2\u6267\u884c', '\u6210\u529f'):
            host.write_int(10, 0x18, chapter_before + 1, timeout=timeout)
    ui_inserted = host.list_insert(1, 0, 17, timeout=timeout)
    if ui_inserted in ('\u5df2\u6267\u884c', '\u6210\u529f'):
        host.write_int(1, 0x18, ui_before + 1, timeout=timeout)
    return {'ok': True, 'source_node_id': int(source_node_id),
            'node_id': int(new_node_id), 'stage_id': int(stage_id),
            'ui_index': 0, 'node_index': 0,
            'target_subchapter_id': int(new_subchapter_id)}


def _stage_bind_on(host, source_id, slot=_SLOT_STAGE, timeout=3.0):
    """把槽 ``slot`` 里的 StageStaticData 写回关卡表的同 id 元素。"""
    located = _stage_locate_on(host, source_id, timeout)
    if located is None:
        return {'ok': False, 'reason': f'找不到关卡 {source_id}',
                'source_id': int(source_id)}
    if not host.object_ptr(slot):
        return {'ok': False, 'reason': f'对象槽 {slot} 是空的',
                'source_id': int(source_id)}
    list_slot, index = located
    result = host.set_list_item(list_slot, index, slot, timeout=timeout)
    if result not in ('已执行', '成功'):
        return {'ok': False, 'reason': result or '写回关卡失败',
                'source_id': int(source_id), 'list_slot': list_slot,
                'index': index}
    stage_id = host.read(slot, [{'off': 0x10, 'deref': False}],
                         kind='int', default=None, timeout=timeout)
    return {'ok': True, 'source_id': int(source_id), 'stage_id': stage_id,
            'slot': slot, 'list_slot': list_slot, 'index': index}


def _model_list_ids(host, faction=1, include_assistance=False,
                    slot=_SLOT_LIST, timeout=3.0):
    """调 ``BattleObjectManager.GetModelList`` 取指定阵营的 InstanceID。"""
    host.put_slot(slot, 0)
    result = host.call('BattleObjectManager::GetModelList',
                       slot=objects.SLOT_MANAGER,
                       args=(int(faction), bool(include_assistance)),
                       ret='ref', out_slot=slot, via='invoke',
                       timeout=timeout)
    if isinstance(result, str):
        return None
    count = host.read(slot, [], kind='count', default=0, timeout=timeout)
    ids = []
    for i in range(count or 0):
        iid = host.read(slot, [{'list': i}, {'off': 0x68, 'deref': False}],
                        kind='int', default=None, timeout=timeout)
        if iid is not None:
            ids.append(int(iid))
    host.release(slot)
    return ids


def _remove_unit_on(host, instance_id, faction=1, wave_index=0, timeout=3.0):
    """把一个单位放进游戏原生的移除队列（不销毁 View，worker 安全）。"""
    args = (int(faction), int(instance_id), int(wave_index))
    result = host.call('BattleObjectManager::EnqueueRemoveUnitInstanceID',
                       slot=objects.SLOT_MANAGER, args=args,
                       ret='void', via='direct', timeout=timeout)
    if result != '已执行':
        result = host.call('BattleObjectManager::EnqueueRemoveUnitInstanceID',
                           slot=objects.SLOT_MANAGER, args=args,
                           ret='void', via='invoke', timeout=timeout)
    return result == '已执行'


def _clear_enemies_on(host, keep=(), faction=1, wave_index=0,
                      include_assistance=False, timeout=3.0):
    """按阵营取列表，把不在 ``keep`` 里的单位全部入队移除。"""
    ids = _model_list_ids(host, faction, include_assistance, timeout=timeout)
    if ids is None:
        return {'ok': False, 'reason': '拿不到敌人列表'}
    keep_set = {int(getattr(item, 'id', item)) for item in (keep or ())}
    queued, kept, failed = [], [], []
    for iid in ids:
        if iid in keep_set:
            kept.append(iid)
            continue
        if _remove_unit_on(host, iid, faction, wave_index, timeout):
            queued.append(iid)
        else:
            failed.append(iid)
    return {'ok': not failed, 'queued': queued, 'kept': kept,
            'failed': failed, 'faction': int(faction)}


class Battle:
    """一次「战斗快照」：某一刻场上所有单位的只读视图。

    由 :meth:`Live.battle` / :meth:`Live.on_round_start` 交给你。
    里面的 ``Unit`` 是活的——读它们的属性会**现读游戏内存**，不是缓存值。
    """

    __slots__ = ("_live", "scene", "scene_name", "units")

    def __init__(self, live, scene_value, units):
        self._live = live
        self.scene = int(scene_value)
        self.scene_name = SCENES.get(self.scene, f'未知({self.scene})')
        self.units = list(units)

    @property
    def count(self):
        """场上单位数。"""
        return len(self.units)

    @property
    def alive(self):
        """还活着的单位。"""
        return [u for u in self.units if u.alive]

    def by_identity(self, identity):
        """按人格 / 角色 ID 找单位（``10115`` 这种）。"""
        identity = int(identity)
        for u in self.units:
            if u.identity == identity:
                return u
        return None

    ally = by_identity

    def by_id(self, instance_id):
        """按战斗内编号找单位（界面上那个 ``1``、``2``）。"""
        instance_id = int(instance_id)
        for u in self.units:
            if u.id == instance_id:
                return u
        return None

    def __len__(self):
        return len(self.units)

    def __iter__(self):
        return iter(self.units)

    def __repr__(self):
        return f"<Battle {self.scene_name} count={self.count}>"


class Live:
    """一个插件的「游戏生活」：连接、快照、回调。

    一般情况下用模块级函数（``game.units()`` 之类）就够了，不需要自己 new。
    """

    def __init__(self, owner=None, host=None, auto=True):
        self.owner = owner or _owner_of_caller() or 'plugin'
        self._host = host
        self._service = None
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        self._auto = bool(auto)
        self._closed = False

        self._round_cbs = []
        self._scene_cbs = []
        self._extra_hooks = []
        self._last_round = None
        self._round_pending = False
        self._round_retry_at = 0.0
        self._round_backoff = 0.25
        self._last_scene = None
        self._scene = None
        self._scene_at = 0.0
        self._scene_retry_at = 0.0
        self._scene_backoff = 0.5
        self._mgr_rescue_at = 0.0
        self._hooks_on = False
        self._pushed_ok = False
        self._spawn_enemy_id = None

    # ---------- 连接 ----------

    def host(self):
        """和游戏通信的通道（惰性创建）。"""
        if self._host is None:
            self._host = Host(addon_name=self.owner, hooks=[], texts=[])
        return self._host

    def start(self, menu=()):
        """开始等游戏 / 注入 / 跟踪场景。调一次就行，重复调无副作用。"""
        if self._closed:
            return self
        self._stop.clear()
        if self._service is not None:
            return self
        service = Service(
            addon_name=self.owner,
            name=self.owner,
            host=self.host(),
            sync=self._push,
            auto=(lambda: self._auto) if self._auto else None,
            menu=tuple(menu),
        )
        if getattr(service, '_replace_failed', False):
            return self
        self._service = service
        self._service.start()
        self.host().bind_owner(self.owner)
        self._thread = threading.Thread(
            target=self._pump, daemon=True, name=f'{self.owner}-live')
        self._thread.start()
        return self

    def close(self):
        """收尾：停线程、栈掉 Service。插件卸载时自动调。

        必须 join：卸载流程紧接着就会解除共享内存映射（``registry.on_unload``
        最后那段），线程若还活着，下一轮 ``host.beat()`` 就会读到已释放的内存 ——
        那是进程级 AV，没有 traceback，整个启动器直接消失。
        """
        self._stop.set()
        self._closed = True
        # Host 是所有插件共享的，单个 Live 卸载不能 close() 全局宿主。
        # 映射只在 registry.on_unload 确认线程退出后统一释放。
        thread = self._thread
        if thread is not None and thread.is_alive():
            if thread is not threading.current_thread():
                thread.join(timeout=5.0)
        if thread is not None and thread.is_alive():
            log('停止监听超时：保留线程引用及共享映射，避免在途访问失效',
                prefix=f'[{self.owner}]')
            return False
        self._thread = None
        if self._service is not None:
            try:
                if self._service.stop() is False:
                    return False
            except Exception:  # noqa: BLE001
                import traceback
                log(f'[{self.owner}] 停止 Service 异常，保留引用和共享映射\n{traceback.format_exc()}')
                return False
            self._service = None
        # 从单例缓存里除名：插件重载后 ``live()`` 必须给全新实例。
        # 不除名的后果（0.9.27 真机教训）：重载拿到旧实例，``_stop`` 还是
        # set 状态，``_pump`` 起来第一轮就退出 —— 不补装钩子、不读命中、
        # 所有回调全哑，而注入/同步调用（battle/scene）照常工作，
        # 日志只留下「等待游戏加载」一条，看起来像装死。
        registry = _live_registry()
        self._closed = True
        if registry.get(self.owner) is self:
            registry.pop(self.owner, None)
        if _LIVES.get(self.owner) is self:
            _LIVES.pop(self.owner, None)
        return True

    def status(self):
        """宿主状态（``hooked`` / ``status_text`` / ``log_tail`` 这些）。"""
        if self._service is None:
            return self.host().status(owner=self.owner)
        return self._service.status()

    def describe(self):
        """一行中文状态，直接打日志用。"""
        st = self.status()
        if self._service is not None:
            return self._service.describe(st)
        return self.host().status_line(st)

    def inject(self, wait=False):
        """手动注入游戏（右键菜单「注入」用；游戏已在跑则直接连接）。"""
        if self._service is None:
            self.start()
        return self._service.inject_now(wait=wait)

    # ---------- 数据 ----------

    def scene(self, timeout=1.0):
        """当前场景。

        返回 ``{'value': 1, 'name': '战斗', 'time_scale': 1.0, 'entries': 1}``。
        拿不到时 ``value`` 是 ``None``。
        """
        host = self.host()
        out = {'value': None, 'name': '未知', 'time_scale': None, 'entries': None}
        # 多个调用者共用一次采样；未知/失败不拿旧场景冒充新状态。
        with self._lock:
            now = time.monotonic()
            if now < self._scene_retry_at:
                return dict(self._scene) if self._scene is not None else out
            self._scene = None
            try:
                ready = (self._service.object_read_ready(objects.SLOT_SCENE)
                         if self._service is not None else
                         Service._object_read_ready(host, objects.SLOT_SCENE))
                if not ready:
                    return out
                # scene_full 会扫描全部字段；这里只读公开接口需要的三个，
                # 任一失败立即停止，避免同一轮剩余字段不断撞 busy/timeout。
                for key, field in (('value', 'sceneState'),
                                   ('time_scale', '_currentTimeScale'),
                                   ('entries', '_mainSceneEntryCount')):
                    spec = fields.read_chain('GlobalGameManager', field)
                    result = host.read(objects.SLOT_SCENE, spec['off'],
                                       kind=spec['kind'], timeout=timeout, detail=True)
                    if not result.get('ok'):
                        return {'value': None, 'name': '未知',
                                'time_scale': None, 'entries': None}
                    out[key] = result['value']
                value = out['value']
                out['name'] = SCENES.get(value, f'未知({value})')
                self._scene = dict(out)
                self._scene_at = now
                self._scene_backoff = 0.5
                self._scene_retry_at = now + 0.5
                return out
            finally:
                if self._scene is None:
                    self._scene_retry_at = time.monotonic() + self._scene_backoff
                    self._scene_backoff = min(10.0, self._scene_backoff * 2.0)

    def battle(self, timeout=1.0):
        """当前战斗的全场快照；不在战斗里（或拿不到管理器）返回 ``None``。"""
        host = self.host()
        try:
            acc = objects.access(host)
        except Exception:  # noqa: BLE001
            return None
        try:
            if objects.ensure_manager(host, timeout=timeout) is None:
                return None
            live_count = objects.count(host, objects.SLOT_MANAGER)
            if live_count <= 0:
                # SLOT_MANAGER may still point at a manager destroyed when the
                # previous battle ended.  Re-resolve the singleton, but rate
                # limit it so polling cannot spam il2cpp invokes.
                now = time.monotonic()
                if now >= self._mgr_rescue_at:
                    self._mgr_rescue_at = now + 1.0
                    if objects.ensure_manager(host, timeout=timeout,
                                              force=True) is not None:
                        live_count = objects.count(host, objects.SLOT_MANAGER)
        except Exception:  # noqa: BLE001
            return None
        if live_count <= 0:
            return None
        try:
            units = objects.units(host, objects.SLOT_MANAGER, acc=acc)
        except Exception:  # noqa: BLE001
            return None
        if not units:
            return None
        value = self.scene(timeout=timeout).get('value')
        return Battle(self, value if value is not None else -1, units)

    def units(self, limit=None):
        """全场单位列表（不在战斗里返回空列表）。"""
        battle = self.battle()
        if battle is None:
            return []
        units = battle.units
        return units[:limit] if limit else units

    def count(self):
        """场上单位数。"""
        return len(self.units())

    def unit(self, id=None, identity=None, index=None):
        """按编号 / 人格 ID / 序号找一个单位，找不到返回 ``None``。

        ::

            game.unit(id=1)            # 界面上编号 1 的那个
            game.unit(identity=10115)  # 浮士德-魁首
            game.unit(index=0)         # 字典里第 0 个
        """
        if index is not None:
            units = self.units()
            index = int(index)
            return units[index] if 0 <= index < len(units) else None
        battle = self.battle()
        if battle is None:
            return None
        if id is not None:
            return battle.by_id(id)
        if identity is not None:
            return battle.by_identity(identity)
        return None

    def player(self):
        """我方第一个单位（通常就是主角位）。"""
        for u in self.units():
            if u.get_pro('_position', 0) == 1:
                return u
        units = self.units()
        return units[0] if units else None

    # ---------- 动作 ----------

    def wait_ready(self, wait_timeout=120.0):
        """等宿主挂上（``hooked``）。返回是否就绪；游戏没开最多等 ``wait_timeout`` 秒。"""
        st = self.status()
        if st.get('hooked'):
            return True
        deadline = time.time() + float(wait_timeout)
        while time.time() < deadline:
            if not st.get('ready'):
                try:
                    self.start()     # 没连接就先把「等游戏 + 注入」跑起来
                except Exception:    # noqa: BLE001
                    pass
            time.sleep(0.2)
            st = self.status()
            if st.get('hooked'):
                time.sleep(0.5)      # 等游戏主循环稳一下，别卡在加载画面
                return True
        return False

    def popup(self, text, timeout=2.0, wait=True, wait_timeout=120.0):
        """让游戏弹一句原版弹窗。

        ``wait=True``（默认）会先等宿主挂上再弹，所以直接写
        ``game.popup('你好')`` 就行，不用自己判断游戏起来没有。
        游戏根本没开时最多等 ``wait_timeout`` 秒，然后返回失败原因。
        """
        if wait:
            self.wait_ready(wait_timeout)
        return self.host().popup(text, timeout=timeout)

    # ---------- 声音 ----------

    def bgm(self, name, bank=None, stop_current=True, wait=True,
            wait_timeout=120.0, timeout=2.0):
        """放一首战斗 BGM：``game.bgm('Battle_Cp9_Boss_10')``。

        名字收短名（``Battle_Cp9_Boss_10``）或完整路径
        （``event:/BGM/Battle/Battle_Cp9_Boss_10``）。
        别的关卡的曲**不在当前已加载的音库里**，要传 ``bank``
        （``game.bgm('Battle_Cp9_Boss_10', bank='BGM_Default_S7_3')``），
        否则 ``StartAddBGM`` 会静默失败。
        返回 ``{'ok', 'name', 'path', 'reason'}``。
        """
        if wait:
            self.wait_ready(wait_timeout)
        return audio.play(self.host(), name, bank=bank,
                          stop_current=stop_current, timeout=timeout)

    def bgm_stop(self, restore=True, timeout=2.0):
        """停掉插件放的附加曲，``restore=True`` 时接回游戏原曲。"""
        return audio.stop(self.host(), restore=restore, timeout=timeout)

    def bgm_playing(self, timeout=2.0):
        """游戏认为战斗曲在响吗。"""
        return audio.is_playing(self.host(), timeout=timeout)

    def bgm_index(self, timeout=2.0):
        """当前战斗曲的编号（``-1`` = 没在放）。"""
        return audio.current_index(self.host(), timeout=timeout)

    def bgm_lock_install(self):
        """装换曲锁钩子（并进门面钩子表，与回合钩子一次 push 共存）。

        锁的原理见 :func:`warphook.audio.guard_hook_defs`：拦住游戏回合
        结束的「盖回默认曲」，让插件放的曲子不中断、不重播。钩子表按
        owner 分段、configure 全量重写 —— 锁钩子必须和回合钩子**合并
        push**，独立 push 会把回合钩子清掉（回调从此失联）。
        """
        defs = audio.guard_hook_defs()
        have = {(h.get('klass'), h.get('method')) for h in self._extra_hooks}
        added = 0
        for item in defs:
            key = (item['klass'], item['method'])
            if key not in have:
                self._extra_hooks.append(item)
                added += 1
        self._hooks_on = True
        ok = self._push()
        audio.lock(self.host(), True)          # 初始放行
        status = audio.guard_status(self.host(), owner=self.owner)
        # 辅段由所有插件共享；push 成功不代表四个锁入口都分到了槽。
        return {'ok': bool(ok) and not status['missing'], 'added': added,
                'missing': status['missing'], 'configured': status['configured'],
                'installed_verified': False}

    def bgm_lock_status(self):
        """只读锁入口、guard 与实际命中/拦截计数。"""
        return audio.guard_status(self.host(), owner=self.owner)

    def bgm_lock(self, allow):
        """开/关换曲锁。``True`` 放行游戏换曲；``False`` 锁死，游戏盖不回去。

        **放曲前必须先解锁**（``bgm_lock(True)``），否则放曲的两个直调
        会撞上自己的锁。
        """
        return audio.lock(self.host(), allow)

    def bgm_hook(self, name, method='StartAddBGM', push=True):
        """让游戏自己放我们的曲子：改写它起附加曲时传的曲名。

        ``game.bgm('X')`` 是插件自己发调用；这个方法反过来 —— 游戏每次起附
        加曲都会经过 ``StartAddBGM``，我们把它的曲名参数换成 ``X``，于是整条
        播放流程都由游戏自己走，插件一次 invoke 都不用发。
        **要在它被调用之前装。**
        """
        short = audio.short_name(name)
        if not short:
            return {'ok': False, 'name': '', 'reason': '名字是空的'}
        host = self.host()
        made = host.make_str(short, slot=audio.SLOT_BATTLE_BGM)
        if isinstance(made, str) and made != '已执行':
            return {'ok': False, 'name': short, 'reason': made}
        entry = {
            'klass': 'BattleSoundGenerator',
            'method': method,
            'argc': 3 if method == 'StartAddBGM' else 1,
            'rewrite': (1, audio.SLOT_BATTLE_BGM),
        }
        self._extra_hooks = [h for h in self._extra_hooks
                             if not (h.get('klass') == entry['klass']
                                     and h.get('method') == entry['method'])]
        self._extra_hooks.append(entry)
        if push:
            self._hooks_on = True
            self._push()
        return {'ok': True, 'name': short, 'reason': ''}

    def bgm_unhook(self, push=True):
        """撤掉 :meth:`bgm_hook` 装的改写钩子。"""
        kept = [h for h in self._extra_hooks
                if not h.get('rewrite')]
        removed = len(self._extra_hooks) - len(kept)
        self._extra_hooks = kept
        if push:
            self._push()
        self.host().release(audio.SLOT_BATTLE_BGM)
        return {'ok': True, 'removed': removed}

    # ---------- 阵营 ----------

    #: :meth:`set_unit_faction` 认的阵营名 → UNIT_FACTION 数值。
    FACTIONS = {'player': 0, 'ally': 0, 'friendly': 0,
                'enemy': 1, 'opponent': 1}
    #: 阵营钩子的探针槽（vars 0..7 共享，6/7 被命令通道占着）。
    _FACTION_PROBE_SLOT = 2

    def set_unit_faction(self, unit=None, faction='enemy', push=True):
        """在判定层把某个单位当成另一阵营（默认把我方改成敌方）。

        ``unit`` 可以是单位对象、实例编号，或 ``None``（场上第二个单位）。

        只改 ``get__faction`` 的返回值，不动任何字段：

        * ``IsAlly`` / ``IsOpponent``、可攻击目标列表、伤害结算都按新阵营走，
          于是我方的技能能把那个单位当成敌人选中；
        * 单位自己的行动逻辑不变 —— 它仍由玩家操作，不会像真敌人那样自己出手。

        一次只改一个单位（一条钩子只认一个 InstanceID），重复调用会覆盖。
        撤销用 :meth:`clear_unit_faction`。
        """
        host = self.host()
        target = None
        if isinstance(unit, objects.Unit):
            target = unit
        elif unit is None:
            units = self.units()
            target = units[1] if len(units) > 1 else None
        elif isinstance(unit, int):
            battle = self.battle()
            if battle is not None:
                target = battle.by_id(unit)
                if target is None and 0 <= unit < len(battle.units):
                    target = battle.units[unit]
        if target is None:
            return {'ok': False, 'reason': '没找到要改阵营的单位'}
        value = self.FACTIONS.get(str(faction).strip().lower())
        if value is None:
            return {'ok': False, 'reason': f'未知阵营：{faction}'}
        try:
            iid = int(target.id)
        except (TypeError, ValueError):
            return {'ok': False, 'reason': '读不到单位 InstanceID'}
        # 友方实现返回 0、敌方实现返回 1：要把它当成谁，就拦谁的实现。
        klass = ('BattleUnitModel_Ally' if value == 1
                 else 'BattleUnitModel_Opponent')
        slot = self._FACTION_PROBE_SLOT
        entry = {
            'klass': klass,
            'method': 'get__faction',
            'argc': 0,
            'block': True,
            'ret_const': value,
            'probe_class': 'BattleUnitModel',
            'probe_method': 'get_InstanceID',
            'probe_index': -1,      # 探针读 self
            'probe_slot': slot,
            'guard_var': slot,
            'guard_value': iid,
            'guard_neg': True,      # 只有目标实例才继续拦
        }
        self._extra_hooks = [h for h in self._extra_hooks
                             if h.get('method') != 'get__faction']
        self._extra_hooks.append(entry)
        if push:
            self._hooks_on = True
            self._push()
        return {'ok': True, 'instance_id': iid, 'faction': value,
                'klass': klass}

    def clear_unit_faction(self, push=True):
        """撤掉 :meth:`set_unit_faction` 装的阵营钩子。"""
        kept = [h for h in self._extra_hooks if h.get('method') != 'get__faction']
        removed = len(self._extra_hooks) - len(kept)
        self._extra_hooks = kept
        if push:
            self._push()
        return {'ok': True, 'removed': removed}

    # ---------- 生成敌人 ----------

    def create_enemy(self, enemy_id, level=-1, sync_level=-1, wave_index=0,
                     first_turn_speed=0, position='main', immediate=False,
                     main=True, timeout=3.0):
        """在游戏主线程构造一个敌人（默认走正常 wave 流程）。

        ``enemy_id`` 是 ``EnemyStaticData`` / ``AbnormalityStaticData`` 编号；
        ``position`` 认 ``main`` / ``sub`` / ``assistance``。

        默认 ``main=True``：由主线程命令泵执行
        ``EnqueueCreateUnit`` + ``ForceCreateUnitsInQueue(ON_START_WAVE)``，
        创建的同时跑 ``PickSkills``（Abnormality 也能出招）。``immediate=True``
        则主线程直接 ``CreateEnemyInStage`` 并补一次 ``PickSkills``。
        ``main=False`` 是旧的 worker 队列路径，只入队、不保证 PickSkills。

        需要先有一次回合开始把 ``BattleObjectManager`` 落进对象槽。返回
        ``{'ok', 'mode', 'queued'|'instance_id', 'enemy_id', 'position'}``。
        """
        return _create_enemy_on(self.host(), enemy_id, level=level,
                                sync_level=sync_level, wave_index=wave_index,
                                first_turn_speed=first_turn_speed,
                                position=position, immediate=immediate,
                                main=main, timeout=timeout)

    def watch_enemy_spawn(self, push=True):
        """只读观察游戏的 ``CreateEnemyUnit`` / ``CreateEnemyInStage``。

        命中后把参数写进事件（unit: id/level/syncLevel；stage:
        GenerationData.id/level/syncLevel/faction），用 ``host.events()`` 读。
        """
        self._spawn_enemy_id = None
        hooks = _enemy_spawn_hooks()
        self._extra_hooks = [h for h in self._extra_hooks
                             if h.get('method') not in ('CreateEnemyUnit',
                                                        'CreateEnemyInStage')]
        self._extra_hooks.extend(hooks)
        self._hooks_on = True
        self.start()
        if push:
            self._push()
        return {'ok': True,
                'events': {'CreateEnemyUnit': _SPAWN_EVENT_UNIT,
                           'CreateEnemyInStage': _SPAWN_EVENT_STAGE,
                           'AbnormalityPartGetData': _SPAWN_EVENT_PART}}

    def watch_take_hp_damage(self, push=True):
        """只读观察 ``BattleUnitModel::OnTryTakeHpDamage``（最小验证版）。

        用于确认绝对 HP 伤害是否也经过这个通知点：命中后用 ``host.events()``
        读事件 34，字段含义见 :func:`_take_hp_damage_hooks`。
        """
        hooks = _take_hp_damage_hooks()
        self._extra_hooks = [h for h in self._extra_hooks
                             if h.get('method') != 'OnTryTakeHpDamage']
        self._extra_hooks.extend(hooks)
        self._hooks_on = True
        self.start()
        if push:
            self._push()
        return {'ok': True, 'event': _TAKE_HP_DAMAGE_EVENT,
                'method': 'BattleUnitModel::OnTryTakeHpDamage', 'argc': 6}

    def clear_take_hp_damage(self, push=True):
        """撤掉 :meth:`watch_take_hp_damage` 装的观察钩。"""
        kept = [h for h in self._extra_hooks
                if h.get('method') != 'OnTryTakeHpDamage']
        removed = len(self._extra_hooks) - len(kept)
        self._extra_hooks = kept
        if push:
            self._push()
        return {'ok': True, 'removed': removed}

    def hook_enemy_spawn(self, enemy_id, push=True):
        """观察并改写 ``CreateEnemyUnit`` 的第 1 个参数（id）。

        只改普通敌人入口；Abnormality 若走 ``CreateEnemyInStage``，先用
        :meth:`watch_enemy_spawn` 看事件再决定。
        """
        host = self.host()
        self._spawn_enemy_id = int(enemy_id)
        host.put_slot(_SLOT_ENEMY_ID, int(enemy_id))
        hooks = _enemy_spawn_hooks(int(enemy_id))
        self._extra_hooks = [h for h in self._extra_hooks
                             if h.get('method') not in ('CreateEnemyUnit',
                                                        'CreateEnemyInStage')]
        self._extra_hooks.extend(hooks)
        self._hooks_on = True
        self.start()
        if push:
            self._push()
        return {'ok': True, 'enemy_id': int(enemy_id),
                'slot': _SLOT_ENEMY_ID,
                'events': {'CreateEnemyUnit': _SPAWN_EVENT_UNIT,
                           'CreateEnemyInStage': _SPAWN_EVENT_STAGE,
                           'AbnormalityPartGetData': _SPAWN_EVENT_PART}}

    def replace_abnormality_part(self, target_part_id, source_ids=None,
                                 timeout=3.0):
        """用目标 part 的静态内容覆盖目标 Abnormality 的 part。

        嫉妒罪种的本体 id 1110..1115 对应 part id 111001..111501；
        ``AbnormalityStaticData.abnormalityPartList`` 是空的，不能直接改
        列表。这里改为对每个 source part 调
        ``UnitStaticData.OverwriteData(target_part, 0, False)``：保留 part
        id，覆盖技能/属性等内容。下一次游戏正常生成敌人时生效。
        """
        host = self.host()
        ids = (list(range(1110, 1116)) if source_ids is None
               else [int(x) for x in source_ids])
        result = host.call('StaticDataManager::get_Instance', slot=None,
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            return {'ok': False, 'reason': result}
        result = host.call('StaticDataManager::get_AbnormalityPartList',
                           slot=30, ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            return {'ok': False, 'reason': result}
        result = host.call('AbnormalityPartStaticDataList::GetData',
                           slot=31, args=(int(target_part_id),),
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(30):
            return {'ok': False, 'reason': '目标 part 不存在'}
        changed, failed = [], []
        for sid in ids:
            part_id = int(sid) * 100 + 1
            result = host.call('AbnormalityPartStaticDataList::GetData',
                               slot=31, args=(part_id,), ret='ref',
                               out_slot=29, via='invoke', timeout=timeout)
            if isinstance(result, str) or not host.object_ptr(29):
                failed.append(part_id)
                continue
            result = host.call('UnitStaticData::OverwriteData',
                               slot=29,
                               args=(('slot', 30), 0, False),
                               ret='void', via='invoke', timeout=timeout)
            if result == '已执行':
                changed.append(part_id)
            else:
                failed.append(part_id)
        return {'ok': bool(changed) and not failed,
                'target_part_id': int(target_part_id),
                'changed': changed, 'failed': failed}

    def set_abnormality_personality(self, personality_id, source_ids=None,
                                    push=True, timeout=3.0):
        """把目标 Abnormality 的 ``overridePersonalityId`` 设成人格 id。

        直接写 ``AbnormalityStaticData.overridePersonalityId``（0x1B0），下一次
        游戏正常生成敌人时，``UnitDataModel_Abnormality`` 会按这个人格加载
        技能/内容。``source_ids`` 默认嫉妒罪种 1110..1115。
        """
        host = self.host()
        scene = self.scene()
        scene_value = scene.get('value') if isinstance(scene, dict) else None
        # Login=0 / Main=2：游戏还没进关卡或停在主界面，静态数据命令会失败。
        if scene_value in (None, 0, 2):
            self.log(
                f'set_abnormality_personality 跳过：场景={scene_value}'
                f'（等待/登录/主界面）')
            return {'ok': False,
                    'reason': f'当前场景 {scene_value} 不处理',
                    'scene': scene_value}
        ids = (list(range(1110, 1116)) if source_ids is None
               else [int(x) for x in source_ids])
        result = host.call('StaticDataManager::get_Instance', slot=None,
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            return {'ok': False, 'reason': result}
        result = host.call('StaticDataManager::get_AbnormalityUnitList',
                           slot=30, ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            return {'ok': False, 'reason': result}
        changed, failed = [], []
        for sid in ids:
            result = host.call('AbnormalityStaticDataList::GetData',
                               slot=31, args=(sid,), ret='ref',
                               out_slot=30, via='invoke', timeout=timeout)
            if isinstance(result, str) or not host.object_ptr(30):
                failed.append(sid)
                continue
            wrote = host.write_int(30, 0x1B0, int(personality_id),
                                   timeout=timeout)
            if wrote == '已执行':
                changed.append(sid)
            else:
                failed.append(sid)
        hook = {'klass': 'BattleUnitModel_Abnormality',
                'method': 'GetMaxActionSlotNum',
                'argc': 0, 'actions': 0, 'block': True, 'ret_const': 1}
        self._extra_hooks = [
            h for h in self._extra_hooks
            if not (h.get('klass') == hook['klass']
                    and h.get('method') == hook['method'])
        ]
        self._extra_hooks.append(hook)
        self._hooks_on = True
        pushed = bool(self._push()) if push else False
        self.log(
            f'set_abnormality_personality({personality_id}) '
            f'scene={scene_value} changed={changed} failed={failed} '
            f'hook={hook["klass"]}::{hook["method"]} ret_const=1 '
            f'pushed={pushed}')
        return {'ok': bool(changed) and not failed,
                'personality_id': int(personality_id),
                'scene': scene_value,
                'changed': changed, 'failed': failed,
                'hook': {'klass': hook['klass'], 'method': hook['method'],
                         'ret_const': 1, 'block': True},
                'pushed': pushed}

    def stage_clone(self, source_id, strip_story=True, timeout=3.0):
        """克隆一个可直接进战斗的 StageStaticData，并清掉剧情/事件脚本。

        克隆落在对象槽 30，后续可以用 :meth:`stage_strip_story` 再清一次。
        只做浅拷贝；`waveList`/`stageScriptList` 仍与源关卡共享引用。
        """
        host = self.host()
        result = _stage_clone_on(host, source_id, strip_story=strip_story,
                                 timeout=timeout)
        self.log(f'stage_clone({source_id}) -> {result}')
        return result

    def stage_add(self, source_id, new_id, enemy_ids=None, level=-1,
                  sync_level=1, count=-1, stage_level=-1,
                  recommended_level=-1, strip_story=True,
                  clear_scripts=True, replace=False, deep=True, timeout=3.0):
        """克隆源关卡并用新 id 追加到关卡表，不替换源关卡。

        ``enemy_ids`` 可传单个 id 或列表；同步等级默认 1（会参与技能强度/
        人格同步）。返回 ``added`` / ``list_index``。
        """
        host = self.host()
        if deep:
            result = _deep_clone_stage_on(host, source_id,
                                          strip_story=strip_story,
                                          timeout=timeout)
        else:
            result = _stage_clone_on(host, source_id,
                                     strip_story=strip_story,
                                     timeout=timeout)
        if not result.get('ok'):
            return result
        slot = result['slot']
        host.write_int(slot, 0x10, int(new_id), timeout=timeout)
        if stage_level >= 0:
            host.write_int(slot, 0x14, int(stage_level), timeout=timeout)
        if recommended_level >= 0:
            host.write_int(slot, 0x58, int(recommended_level), timeout=timeout)
        if enemy_ids is not None:
            wave = _stage_set_wave_on(host, slot, enemy_ids, level=level,
                                      sync_level=sync_level, count=count,
                                      timeout=timeout)
            result['wave'] = wave
        if clear_scripts:
            _stage_clear_scripts_on(host, slot, timeout)
            result['cleared_scripts'] = True
        if replace:
            located = _stage_locate_on(host, new_id, timeout)
            if located is None:
                return {'ok': False, 'reason': f'找不到要被替换的关卡 {new_id}',
                        'source_id': int(source_id), 'new_id': int(new_id)}
            list_slot, index = located
            written = host.set_list_item(list_slot, index, slot,
                                          timeout=timeout)
            result['replaced'] = written in ('已执行', '成功')
            result['list_slot'] = list_slot
            result['list_index'] = index
            if not result['replaced']:
                result['ok'] = False
                result['reason'] = written or '替换关卡失败'
        else:
            list_slot = result['list_slot']
            index = host.read(list_slot, [], kind='count', default=0,
                              timeout=timeout) or 0
            inserted = host.list_insert(list_slot, index, slot,
                                         timeout=timeout)
            result['added'] = inserted in ('已执行', '成功')
            result['list_index'] = index
            if not result['added']:
                result['ok'] = False
                result['reason'] = inserted or '追加关卡失败'
        self.log(f'stage_add({source_id} -> {new_id}) -> {result}')
        return result

    def chapter_add_top(self, source_node_id=910803, new_node_id=910804,
                        stage_id=990001, new_subchapter_id=9910,
                        timeout=3.0):
        """在章节 UI 表顶部新增一个 STAGE_NODE 条目，指向 ``stage_id``。

        原 Walpu3 等已有条目和节点保持不动；需要先用 :meth:`stage_add`
        把 ``stage_id`` 加入关卡表。
        """
        host = self.host()
        result = _chapter_add_top_on(host, source_node_id, new_node_id,
                                     stage_id,
                                     new_subchapter_id=new_subchapter_id,
                                     timeout=timeout)
        self.log(f'chapter_add_top({source_node_id} -> {new_node_id}/'
                 f'{stage_id}) -> {result}')
        return result

    def stage_link_node(self, source_node_id=910803, stage_id=990001,
                        timeout=3.0):
        """把现有 ``StageNodeInfo`` 的 stageId 指向自定义关卡（复用原节点）。

        不新增节点、不改 UI 列表：章节位置、服务器语义全部沿用原节点，
        只需要 :meth:`custom_stage_server_guard` 把 stageid 改写回源关卡。
        这是之前实机验证成功的路线（见 ``tools/dev/link_new_stage.py``）。
        """
        host = self.host()
        node_id = int(source_node_id)
        result = host.call('StaticDataManager::get_Instance', slot=None,
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(30):
            return {'ok': False, 'reason': result or 'StaticDataManager null'}
        result = host.call('StaticDataManager::get_partList', slot=30,
                           ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str) or not host.object_ptr(31):
            return {'ok': False, 'reason': result or 'partList null'}
        part_list_ptr = _ptr_at(host, 31, 0x10, timeout)
        owner = _find_stage_node_list_on(host, node_id, part_list_ptr,
                                         timeout=timeout)
        if owner is None:
            return {'ok': False, 'reason': f'node {node_id} not found'}
        node_list_ptr, node_index = owner
        host.put_slot(24, node_list_ptr)
        host.put_slot(25, 0)
        host.list_item(24, node_index, 25, timeout=timeout)
        if not host.object_ptr(25):
            return {'ok': False, 'reason': 'StageNodeInfo null'}
        host.write_int(25, 0x1C, int(stage_id), timeout=timeout)
        result = {'ok': True, 'node_id': node_id, 'stage_id': int(stage_id),
                  'node_index': node_index}
        self.log(f'stage_link_node({node_id} -> {stage_id}) -> {result}')
        return result

    def custom_stage_server_guard(self, custom_stage_id, source_stage_id,
                                  custom_node_id=None, source_node_id=None,
                                  custom_subchapter_id=None,
                                  source_subchapter_id=None,
                                  push=True, timeout=3.0):
        """把自定义 stage id 的服务器请求伪装成素材 stage id。

        只 hook ``ReqPacket_EnterStageBattle`` / ``ReqPacket_ExitStageBattle``
        的构造函数：POST 阶段检查 ``stageid``(0x1C) == 自定义 id，再把它改成
        源关卡 id；其他关卡字段不匹配，不会受影响。
        """
        host = self.host()
        custom = int(custom_stage_id)
        source = int(source_stage_id)
        pairs = [(0x1C, custom, source)]
        if custom_node_id is not None and source_node_id is not None:
            pairs.append((0x18, int(custom_node_id), int(source_node_id)))
        if (custom_subchapter_id is not None and
                source_subchapter_id is not None):
            pairs.append((0x14, int(custom_subchapter_id),
                          int(source_subchapter_id)))
        hooks = []
        for off, old, new in pairs:
            if old == new:
                continue
            hooks.append(host.hook(
                'Server.ReqPacket_EnterStageBattle', '.ctor', argc=6,
                when=1, field_guard=(off, old), field_write=(off, new)))
            hooks.append(host.hook(
                'Server.ReqPacket_ExitStageBattle', '.ctor', argc=1,
                when=1, field_guard=(off, old), field_write=(off, new)))
            # HttpEnterStageBattleCommand..ctor 的参数：
            # (main, sub, node, stage, abnormalityIds, continueVer)。
            arg_index = {0x14: 2, 0x18: 3, 0x1C: 4}.get(off)
            if arg_index is not None:
                hooks.append(host.hook(
                    'Server.HttpEnterStageBattleCommand', '.ctor', argc=6,
                    arg_rewrites=[(arg_index, old, new)]))
            cmd_off = off + 0x10
            hooks.append(host.hook(
                'Server.HttpExitStageBattleCommand', '.ctor', argc=1,
                when=1, field_guard=(cmd_off, old),
                field_write=(cmd_off, new)))
        if push:
            host.push()
        result = {'ok': True, 'custom_stage_id': custom,
                  'source_stage_id': source, 'pairs': pairs,
                  'hooks': len(hooks)}
        self.log(f'custom_stage_server_guard({custom}->{source}) -> {result}')
        return result

    def custom_stage_exit_settle(self, custom_stage_id, source_stage_id,
                                 timeout=3.0):
        """伪造退出结算：block 官方请求，合成成功包并调用原 callback。

        这是 DESIGN.md §25.4 方案 2 的实现：只拦
        ``ExitStoryBattleCommand.Request``，不动全局 ``PostWebRequest``。
        用 vars[5] 作总开关，真实结算完成后自动关闭，避免影响普通关卡。
        """
        host = self.host()
        custom = int(custom_stage_id)
        source = int(source_stage_id)
        host.set_var(5, 1)
        hook = host.hook(
            'LimbusCompany.ChapterStageLibs.ExitStoryBattleCommand',
            'Request', argc=2, block=True, when=0,
            guard=(5, 1), cache=(2, 25))
        host.push()

        def _synthesize(h):
            if not h.object_ptr(25):
                self.log('退出结算伪造失败：callback 槽为空')
                return
            created = h.call('Server.ResPacket_ExitStageBattle::.ctor',
                             slot=None, ret='ref', out_slot=20,
                             via='invoke', timeout=timeout)
            if isinstance(created, str) or not h.object_ptr(20):
                self.log(f'退出结算伪造失败：构造响应包 {created}')
                return
            h.write_int(20, 0x10, source, timeout=timeout)   # stageid
            h.write_int(20, 0x14, 1, timeout=timeout)        # iswin
            h.write_int(20, 0x18, 1, timeout=timeout)        # cleartype
            h.write_int(20, 0x1C, 0, timeout=timeout)        # addexptouser
            result = h.call(
                'System.Action`1<Server.ResPacket_ExitStageBattle>::Invoke',
                slot=25, args=(('slot', 20),), via='invoke',
                timeout=timeout)
            self.log(f'退出结算已伪造：callback -> {result}')
            h.set_var(5, 0)

        service = getattr(self, '_service', None)
        if service is not None:
            service.on_hit(_synthesize, method='Request', once=True,
                           thread=True)
        result = {'ok': True, 'custom_stage_id': custom,
                  'source_stage_id': source, 'hooks': 1}
        self.log(f'custom_stage_exit_settle({custom}->{source}) -> {result}')
        return result

    def stage_bind(self, source_id, slot=_SLOT_STAGE, timeout=3.0):
        """把槽里的 StageStaticData 绑定回关卡表的同 id 元素。

        绑定后，游戏里点原有关卡 UI（例如 ``SUBCHAPTER_TYPE.STAGE_NODE``
        的 9106/910603）会解析到槽里的克隆对象，再走原有的编队/进战斗流程。
        """
        host = self.host()
        result = _stage_bind_on(host, source_id, slot=slot,
                                timeout=timeout)
        self.log(f'stage_bind({source_id}) -> {result}')
        return result

    def stage_use(self, source_id, strip_story=True, timeout=3.0):
        """克隆源关卡并立即绑定回同一 id，供现有 UI 点击进入。"""
        clone = self.stage_clone(source_id, strip_story=strip_story,
                                 timeout=timeout)
        if not clone.get('ok'):
            return clone
        host = self.host()
        list_slot = clone.get('list_slot')
        index = clone.get('index')
        if list_slot is None or index is None:
            return {**clone, 'ok': False, 'reason': '克隆结果缺少列表位置'}
        result = host.set_list_item(list_slot, index, clone['slot'],
                                    timeout=timeout)
        bound = result in ('已执行', '成功')
        clone['bound'] = bound
        if not bound:
            clone['ok'] = False
            clone['reason'] = result or '绑定失败'
        self.log(f'stage_use({source_id}) -> {clone}')
        return clone

    def stage_strip_story(self, slot=_SLOT_STAGE, timeout=3.0):
        """把槽里的 StageStaticData 的 story / eventScriptName 置空。"""
        host = self.host()
        if not host.object_ptr(slot):
            return {'ok': False, 'reason': f'对象槽 {slot} 是空的'}
        cleared = []
        for name, off in (('story', 0x60), ('eventScriptName', 0xA0)):
            host.write_int(slot, off, 0, timeout=timeout)
            host.write_int(slot, off + 4, 0, timeout=timeout)
            cleared.append(name)
        return {'ok': True, 'slot': slot, 'cleared': cleared}

    def clear_abnormality_personality(self, source_ids=None, push=True,
                                      timeout=3.0):
        """恢复 ``overridePersonalityId=0``，并撤掉强制槽逻辑的钩子。"""
        host = self.host()
        ids = (list(range(1110, 1116)) if source_ids is None
               else [int(x) for x in source_ids])
        result = host.call('StaticDataManager::get_Instance', slot=None,
                           ret='ref', out_slot=30, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            self.log(f'clear_abnormality_personality 取 StaticDataManager 失败：{result}')
            return {'ok': False, 'reason': result}
        result = host.call('StaticDataManager::get_AbnormalityUnitList',
                           slot=30, ret='ref', out_slot=31, via='invoke',
                           timeout=timeout)
        if isinstance(result, str):
            self.log(f'clear_abnormality_personality 取 AbnormalityUnitList 失败：{result}')
            return {'ok': False, 'reason': result}
        restored, failed = [], []
        for sid in ids:
            result = host.call('AbnormalityStaticDataList::GetData',
                               slot=31, args=(sid,), ret='ref',
                               out_slot=30, via='invoke', timeout=timeout)
            if isinstance(result, str) or not host.object_ptr(30):
                failed.append(sid)
                continue
            wrote = host.write_int(30, 0x1B0, 0, timeout=timeout)
            if wrote == '已执行':
                restored.append(sid)
            else:
                failed.append(sid)
        klass = 'BattleUnitModel_Abnormality'
        method = 'GetMaxActionSlotNum'
        kept = [h for h in self._extra_hooks
                if not (h.get('klass') == klass and h.get('method') == method)]
        removed = len(self._extra_hooks) - len(kept)
        self._extra_hooks = kept
        pushed = bool(self._push()) if push else False
        self.log(
            f'clear_abnormality_personality restored={restored} '
            f'failed={failed} removed_hook={removed} pushed={pushed}')
        return {'ok': bool(restored) and not failed,
                'restored': restored, 'failed': failed,
                'removed': removed, 'pushed': pushed}

    def clear_enemy_spawn(self, push=True):
        """撤掉 :meth:`watch_enemy_spawn` / :meth:`hook_enemy_spawn`。"""
        kept = [h for h in self._extra_hooks
                if h.get('method') not in ('CreateEnemyUnit',
                                           'CreateEnemyInStage')]
        removed = len(self._extra_hooks) - len(kept)
        self._extra_hooks = kept
        self._spawn_enemy_id = None
        self.host().put_slot(_SLOT_ENEMY_ID, 0)
        if push:
            self._push()
        return {'ok': True, 'removed': removed}

    def remove_enemy(self, instance_id, faction='enemy', wave_index=0,
                     timeout=3.0):
        """把一个单位放进游戏原生的移除队列（下一回合/生成时机生效）。

        ``instance_id`` 就是 ``Unit.id``。走 ``EnqueueRemoveUnitInstanceID``，
        只改队列、不销毁 View，所以 worker 线程安全。
        """
        host = self.host()
        if objects.access(host).manager() is None:
            return {'ok': False,
                    'reason': '还没拿到 BattleObjectManager，等一次回合开始后再试'}
        value = self.FACTIONS.get(str(faction).strip().lower())
        if value is None:
            return {'ok': False, 'reason': f'未知阵营：{faction}'}
        ok = _remove_unit_on(host, instance_id, value, wave_index, timeout)
        return {'ok': ok, 'instance_id': int(instance_id), 'faction': value,
                'queued': 1 if ok else 0}

    def remove_enemies(self, instance_ids, faction='enemy', wave_index=0,
                       timeout=3.0):
        """批量把单位放进移除队列。返回 ``queued`` / ``failed`` 两个 id 表。"""
        host = self.host()
        if objects.access(host).manager() is None:
            return {'ok': False,
                    'reason': '还没拿到 BattleObjectManager，等一次回合开始后再试'}
        value = self.FACTIONS.get(str(faction).strip().lower())
        if value is None:
            return {'ok': False, 'reason': f'未知阵营：{faction}'}
        queued, failed = [], []
        for iid in instance_ids:
            if _remove_unit_on(host, iid, value, wave_index, timeout):
                queued.append(int(iid))
            else:
                failed.append(int(iid))
        return {'ok': not failed, 'queued': queued, 'failed': failed,
                'faction': value}

    def clear_enemies(self, keep=(), faction='enemy', wave_index=0,
                      include_assistance=False, timeout=3.0):
        """清空指定阵营，保留 ``keep`` 里的 InstanceID。

        先用 ``GetModelList`` 拿当前阵营列表，再逐个入队移除；不会直接
        销毁 View。``keep`` 可以放 ``Unit`` 或 int。
        """
        host = self.host()
        if objects.access(host).manager() is None:
            return {'ok': False,
                    'reason': '还没拿到 BattleObjectManager，等一次回合开始后再试'}
        value = self.FACTIONS.get(str(faction).strip().lower())
        if value is None:
            return {'ok': False, 'reason': f'未知阵营：{faction}'}
        return _clear_enemies_on(host, keep=keep, faction=value,
                                 wave_index=wave_index,
                                 include_assistance=include_assistance,
                                 timeout=timeout)

    def log(self, message):
        """插件主动发出的日志：正常模式也保留。"""
        log(message, prefix=f'[{self.owner}]', important=True)

    # ---------- 回调 ----------

    def on_round_start(self, handler):
        """每回合开始时调 ``handler(battle)``。

        新版入口是 ``StageController.StartRound``，POST 阶段命中，一回合
        一次。回调跑在独立线程上，``time.sleep`` 安全。
        """
        self._round_cbs.append(handler)
        self._ensure_hooks()
        return handler

    def on_scene_changed(self, handler):
        """场景切换时调 ``handler(scene)``，参数同 :meth:`scene`。"""
        self._scene_cbs.append(handler)
        self.start()
        return handler

    def on_battle_start(self, handler):
        """进入战斗场景时调 ``handler(battle)``（等价于过滤后的场景回调）。"""
        def _cb(scene):
            if scene.get('value') == 1:
                battle = self.battle()
                if battle is not None:
                    handler(battle)
        self.on_scene_changed(_cb)
        return handler

    def on_battle_end(self, handler):
        """离开战斗场景时调 ``handler(scene)``。"""
        def _cb(scene):
            if scene.get('value') != 1:
                handler(scene)
        self.on_scene_changed(_cb)
        return handler

    # ---------- 内部 ----------

    def _live_hooks(self):
        """门面钩子表：回合钩子 + 换曲锁钩子，**永远一体**。

        回合钩子只负责 POST 命中计数；BattleObjectManager 由
        ``SingletonBehaviorCollector`` 的静态访问器惰性落槽。这样不再依赖
        旧回合方法把实例写进 cache，也避开泛型共享 ``get_Instance``。

        锁钩子（audio.guard_hook_defs）不再等 bgm_lock_install 惰性追加：
        钩子表按 owner 分段、configure 全量重写，任何一次「只含回合钩子」
        的 push 都会把锁清掉（0.9.27 真机实证 28..31 变空）—— 干脆每次
        push 都是完整集，辅段 5 格 = 回合 1 + 锁 4（仍与其他辅助插件共享）。
        """
        hooks = [{
            'klass': 'StageController',
            'method': 'StartRound',
            'argc': 0,
            'actions': 0,
            'event': 34,
            'when': 1,
        }]
        hooks.extend(self._extra_hooks)
        known = {(h.get('klass'), h.get('method')) for h in hooks}
        for item in audio.guard_hook_defs():
            if (item['klass'], item['method']) not in known:
                hooks.append(item)
        return hooks

    def _push(self):
        host = self.host()
        if getattr(self, '_spawn_enemy_id', None) is not None:
            host.put_slot(_SLOT_ENEMY_ID, self._spawn_enemy_id)
        hooks = self._live_hooks() if self._hooks_on else []
        def push_owned():
            host.configure(hooks=hooks, texts=[])
            return host.push(True)
        message = host._act(self.owner, push_owned)
        ok = message not in ('共享内存不可用',)
        self._pushed_ok = bool(ok)
        return self._pushed_ok

    def _ensure_hooks(self):
        if self._hooks_on:
            return
        self._hooks_on = True
        self.start()
        # 注册发生在插件 scr.py 的同步 exec 中。Host.push/block 会解析导出表，
        # 绝不能在这里连接游戏或扫描 GameAssembly；Service 后台就绪时统一推送。
        self._pushed_ok = False

    def _poll_round(self):
        """只由真实命中建立待投递；多次命中合并成最新的一份战斗快照。

        计数可能因重连/重配归零，不能一直拿旧高水位比较。首次非零也代表
        已命中，而非应丢弃的 baseline。快照失败不消费事件，只有失败退避；
        正常命中立即尝试，不额外 sleep，也不按周期伪造业务回调。
        """
        if not self._round_cbs or self._stop.is_set():
            return False
        hits = self.host().hits(method='StartRound', owner=self.owner)
        previous = self._last_round
        self._last_round = hits
        if hits > (previous if previous is not None else 0) or (
                previous is not None and hits < previous and hits > 0):
            self._round_pending = True
            debug_log(f'回合命中 owner={self.owner} hits={previous}->{hits} '
                f'callbacks={len(self._round_cbs)}', prefix=f'[{self.owner}]')
        if (not self._round_pending or self._stop.is_set()
                or time.monotonic() < self._round_retry_at):
            return False
        battle = None
        try:
            battle = self.battle()
        finally:
            if battle is None:
                self._round_retry_at = time.monotonic() + self._round_backoff
                self._round_backoff = min(4.0, self._round_backoff * 2.0)
        if battle is None:
            debug_log('回合已命中但战斗快照不可用（保留待重试，未调用业务回调）',
                prefix=f'[{self.owner}]')
            return False
        if self._stop.is_set():
            return False
        for cb in list(self._round_cbs):
            if self._stop.is_set():
                return False
            self._safe(cb, battle)
        self._round_pending = False
        self._round_retry_at = 0.0
        self._round_backoff = 0.25
        return True

    def _drop_manager(self):
        """Drop the cached BattleObjectManager after leaving a battle."""
        try:
            self.host().put_slot(objects.SLOT_MANAGER, 0)
        except Exception:  # noqa: BLE001
            pass

    def _pump(self):
        """后台循环：心跳 + 回合命中 + 场景变化。"""
        host = self.host()
        last_scene = None
        next_error = 0.0
        while not self._stop.is_set():
            # beat/status/hits 都可能经 Host.block 初始化共享内存并解析导出。
            # 在 Service 确认 GameAssembly、同步并注入前不要抢跑（更不能阻塞重载）。
            if (self._service is None
                    or self._service._phase != 'monitoring'):
                if self._stop.wait(0.25):
                    break
                continue
            try:
                host.beat()
                # 后台连接完成后补装，直到成功
                if self._hooks_on and not self._pushed_ok:
                    if self._push():
                        log('回合钩子配置已写入（是否安装成功请看宿主状态）',
                            prefix=f'[{self.owner}]')
                self._poll_round()
                if self._scene_cbs and not command_quiet():
                    # 场景是高频轮询：读命令一来一回要一两秒，照着 0.25s
                    # 的节奏硬发会把命令通道占满，弹窗这类必须成功的命令
                    # 就永远等不到空档。通道忙或有弹窗在等，这一拍就跳过。
                    if host.channel_busy():
                        pass
                    else:
                        scene = self.scene()
                        if scene.get('value') is None:
                            pass  # 加载/通道忙不是离开战斗，不派发虚假的场景变化。
                        elif last_scene is None:
                            last_scene = scene.get('value')
                        elif scene.get('value') != last_scene:
                            if last_scene == 1:
                                self._drop_manager()
                            last_scene = scene.get('value')
                            for cb in list(self._scene_cbs):
                                self._safe(cb, scene)
            except Exception:  # noqa: BLE001
                import traceback
                now = time.monotonic()
                if now >= next_error:
                    next_error = now + 10.0
                    log(f'实时监听异常（继续重试）owner={self.owner}\n'
                        f'{traceback.format_exc()}', prefix=f'[{self.owner}]')
            if self._stop.wait(0.25):
                break

    def _safe(self, handler, argument):
        try:
            handler(argument)
        except Exception:  # noqa: BLE001
            import traceback
            log(f'回调出错 handler={getattr(handler, "__qualname__", repr(handler))}\n'
                f'{traceback.format_exc()}', prefix=f'[{self.owner}]')


def live(owner=None, host=None):
    """按插件名取（或建）一个 ``Live``。"""
    key = owner or _owner_of_caller() or 'plugin'
    registry = _live_registry()
    inst = registry.get(key)
    if inst is None or getattr(inst, '_closed', False):
        inst = Live(key, host=host)
        registry[key] = inst
    _LIVES[key] = inst
    return inst


def close_all():
    """停掉所有门面实例（插件卸载时由 WarpHook 调）。"""
    ok = True
    registry = _live_registry()
    for owner, inst in list(registry.items()):
        try:
            if inst.close() is False:
                ok = False
                log(f'[{owner}] 监听清理未完成；共享映射将保留')
        except Exception:  # noqa: BLE001
            import traceback
            log(f'[{owner}] 关闭实时监听失败\n{traceback.format_exc()}')
            ok = False
    return ok


# ========== 模块级转发：插件写 warp.game.units() 就够 ==========

def start(menu=()):
    """开始等游戏 / 注入。第一次真正需要连接时自动调，也可以自己先调。"""
    return live().start(menu=menu)


def wait_ready(wait_timeout=120.0):
    """等游戏/宿主就绪；返回是否就绪。"""
    return live().wait_ready(wait_timeout=wait_timeout)


def status():
    """宿主状态字典。"""
    return live().status()


def describe():
    """一行中文状态。"""
    return live().describe()


def popup(text, timeout=2.0, wait=True, wait_timeout=120.0):
    """让游戏弹一句原版弹窗（会自动等游戏起来、自动注入）。"""
    return live().popup(text, timeout=timeout, wait=wait, wait_timeout=wait_timeout)


def scene(timeout=1.0):
    """当前场景：``{'value','name','time_scale','entries'}``。"""
    return live().scene(timeout=timeout)


def battle(timeout=1.0):
    """当前战斗快照（``Battle``），不在战斗里返回 ``None``。"""
    return live().battle(timeout=timeout)


def units(limit=None):
    """全场单位列表（``Unit`` 列表）。"""
    return live().units(limit=limit)


def count():
    """场上单位数。"""
    return live().count()


def unit(id=None, identity=None, index=None):
    """找一个单位：按编号 / 人格 ID / 序号。"""
    return live().unit(id=id, identity=identity, index=index)


def player():
    """我方第一个单位。"""
    return live().player()


def set_unit_faction(unit=None, faction='enemy', push=True):
    """把某个单位在判定层当成另一阵营（默认敌方）。

    ``game.set_unit_faction(u)`` / ``game.set_unit_faction(2)`` /
    ``game.set_unit_faction(None)``（场上第二个单位）。
    """
    return live().set_unit_faction(unit, faction=faction, push=push)


def clear_unit_faction(push=True):
    """撤掉 ``game.set_unit_faction`` 装的阵营钩子。"""
    return live().clear_unit_faction(push=push)


def create_enemy(enemy_id, level=-1, sync_level=-1, wave_index=0,
                 first_turn_speed=0, position='main', immediate=False,
                 main=True, timeout=3.0):
    """在游戏主线程构造一个敌人：``game.create_enemy(1110, level=47, sync_level=4)``。

    默认 ``main=True`` 走正常 wave 流程（``EnqueueCreateUnit`` +
    ``ForceCreateUnitsInQueue(ON_START_WAVE)``），会跑 ``PickSkills``；
    ``immediate=True`` 直接 ``CreateEnemyInStage`` 并补 ``PickSkills``。
    """
    return live().create_enemy(enemy_id, level=level, sync_level=sync_level,
                               wave_index=wave_index,
                               first_turn_speed=first_turn_speed,
                               position=position, immediate=immediate,
                               main=main, timeout=timeout)


def watch_enemy_spawn(push=True):
    """只读观察敌人生成入口；事件用 ``host.events()`` 读。"""
    return live().watch_enemy_spawn(push=push)


def watch_take_hp_damage(push=True):
    """只读观察受伤通知点；事件 34 用 ``host.events()`` 读。"""
    return live().watch_take_hp_damage(push=push)


def clear_take_hp_damage(push=True):
    """撤掉受伤观察钩。"""
    return live().clear_take_hp_damage(push=push)


def hook_enemy_spawn(enemy_id, push=True):
    """观察并改写普通敌人生成 id：``game.hook_enemy_spawn(100101)``。"""
    return live().hook_enemy_spawn(enemy_id, push=push)


def replace_abnormality_part(target_part_id, source_ids=None, timeout=3.0):
    """把目标 Abnormality 的 part 静态数据换成 ``target_part_id``。"""
    return live().replace_abnormality_part(target_part_id,
                                           source_ids=source_ids,
                                           timeout=timeout)


def set_abnormality_personality(personality_id, source_ids=None, push=True,
                                timeout=3.0):
    """把目标 Abnormality 的 overridePersonalityId 设成人格 id。"""
    return live().set_abnormality_personality(personality_id,
                                              source_ids=source_ids,
                                              push=push, timeout=timeout)


def stage_clone(source_id, strip_story=True, timeout=3.0):
    """克隆一个可直接进战斗的 StageStaticData（对象槽 30）。"""
    return live().stage_clone(source_id, strip_story=strip_story,
                              timeout=timeout)


def stage_add(source_id, new_id, enemy_ids=None, level=-1, sync_level=1,
              count=-1, stage_level=-1, recommended_level=-1,
              strip_story=True, clear_scripts=True, replace=False,
              deep=True, timeout=3.0):
    """克隆源关卡并以新 id 追加/替换到关卡表。"""
    return live().stage_add(source_id, new_id, enemy_ids=enemy_ids,
                            level=level, sync_level=sync_level, count=count,
                            stage_level=stage_level,
                            recommended_level=recommended_level,
                            strip_story=strip_story,
                            clear_scripts=clear_scripts, replace=replace,
                            deep=deep, timeout=timeout)


def chapter_add_top(source_node_id=910803, new_node_id=910804,
                    stage_id=990001, new_subchapter_id=9910,
                    timeout=3.0):
    """在章节 UI 表顶部新增 STAGE_NODE 条目，指向新关卡。"""
    return live().chapter_add_top(source_node_id=source_node_id,
                                  new_node_id=new_node_id,
                                  stage_id=stage_id,
                                  new_subchapter_id=new_subchapter_id,
                                  timeout=timeout)


def stage_link_node(source_node_id=910803, stage_id=990001, timeout=3.0):
    """复用原节点：把它的 stageId 指向自定义关卡。"""
    return live().stage_link_node(source_node_id, stage_id, timeout=timeout)


def custom_stage_exit_settle(custom_stage_id, source_stage_id, timeout=3.0):
    """伪造自定义关卡的退出结算回调。"""
    return live().custom_stage_exit_settle(
        custom_stage_id, source_stage_id, timeout=timeout)


def custom_stage_server_guard(custom_stage_id, source_stage_id,
                              custom_node_id=None, source_node_id=None,
                              custom_subchapter_id=None,
                              source_subchapter_id=None,
                              push=True, timeout=3.0):
    """把自定义关卡的入口/退出服务器包伪装成素材 id。"""
    return live().custom_stage_server_guard(
        custom_stage_id, source_stage_id,
        custom_node_id=custom_node_id, source_node_id=source_node_id,
        custom_subchapter_id=custom_subchapter_id,
        source_subchapter_id=source_subchapter_id,
        push=push, timeout=timeout)


def stage_bind(source_id, slot=30, timeout=3.0):
    """把槽内 StageStaticData 绑定回关卡表同 id 元素。"""
    return live().stage_bind(source_id, slot=slot, timeout=timeout)


def stage_use(source_id, strip_story=True, timeout=3.0):
    """克隆并绑定源关卡，供现有章节/关卡 UI 点击进入。"""
    return live().stage_use(source_id, strip_story=strip_story,
                            timeout=timeout)


def stage_strip_story(slot=30, timeout=3.0):
    """清空槽内 StageStaticData 的剧情/事件脚本字段。"""
    return live().stage_strip_story(slot=slot, timeout=timeout)


def clear_abnormality_personality(source_ids=None, push=True, timeout=3.0):
    """恢复 overridePersonalityId=0 并撤掉强制槽逻辑钩子。"""
    return live().clear_abnormality_personality(source_ids=source_ids,
                                                push=push, timeout=timeout)


def clear_enemy_spawn(push=True):
    """撤掉敌人生成观察/改写钩子。"""
    return live().clear_enemy_spawn(push=push)


def remove_enemy(instance_id, faction='enemy', wave_index=0, timeout=3.0):
    """把一个单位放进移除队列：``game.remove_enemy(15)``。"""
    return live().remove_enemy(instance_id, faction=faction,
                               wave_index=wave_index, timeout=timeout)


def remove_enemies(instance_ids, faction='enemy', wave_index=0, timeout=3.0):
    """批量移除：``game.remove_enemies([15, 16])``。"""
    return live().remove_enemies(instance_ids, faction=faction,
                                 wave_index=wave_index, timeout=timeout)


def clear_enemies(keep=(), faction='enemy', wave_index=0,
                  include_assistance=False, timeout=3.0):
    """清空阵营但保留 ``keep``：``game.clear_enemies(keep=[17, 18])``。"""
    return live().clear_enemies(keep=keep, faction=faction,
                                wave_index=wave_index,
                                include_assistance=include_assistance,
                                timeout=timeout)


def bgm(name, bank=None, stop_current=True, wait=True, wait_timeout=120.0,
        timeout=2.0):
    """放一首战斗 BGM：``game.bgm('Battle_Cp9_Boss_10', bank='BGM_Default_S7_3')``。"""
    return live().bgm(name, bank=bank, stop_current=stop_current, wait=wait,
                      wait_timeout=wait_timeout, timeout=timeout)


def bgm_stop(restore=True, timeout=2.0):
    """停掉插件放的附加曲，默认接回游戏原曲。"""
    return live().bgm_stop(restore=restore, timeout=timeout)


def bgm_playing(timeout=2.0):
    """游戏认为战斗曲在响吗。"""
    return live().bgm_playing(timeout=timeout)


def bgm_index(timeout=2.0):
    """当前战斗曲编号（``-1`` = 没在放）。"""
    return live().bgm_index(timeout=timeout)


def bgm_hook(name, push=True):
    """让游戏自己放我们的曲子：``game.bgm_hook('Battle_Cp9_Boss_10')``。"""
    return live().bgm_hook(name, push=push)


def bgm_unhook(push=True):
    """撤掉 ``game.bgm_hook`` 装的改写钩子。"""
    return live().bgm_unhook(push=push)


def bgm_lock_install():
    """装换曲锁钩子（每插件一次；宿主自动 late 重试）。"""
    return live().bgm_lock_install()


def bgm_lock_status():
    """只读当前插件锁配置及命中/拦截计数。"""
    return live().bgm_lock_status()


def bgm_lock(allow):
    """开/关换曲锁：``True`` 放行游戏换曲；``False`` 锁死。"""
    return live().bgm_lock(allow)


def inject(wait=False):
    """手动注入游戏（托盘/插件菜单「注入游戏」用）。"""
    return live().inject(wait=wait)


def on_round_start(handler):
    """每回合开始调 ``handler(battle)``。"""
    return live().on_round_start(handler)


def on_scene_changed(handler):
    """场景切换调 ``handler(scene)``。"""
    return live().on_scene_changed(handler)


def on_battle_start(handler):
    """进入战斗调 ``handler(battle)``。"""
    return live().on_battle_start(handler)


def on_battle_end(handler):
    """离开战斗调 ``handler(scene)``。"""
    return live().on_battle_end(handler)


def close():
    """收尾（插件卸载时自动调，一般不用管）。"""
    return live().close()
