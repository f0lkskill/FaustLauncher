"""warp 命名空间注册：把能力按名字挂到启动器的命名空间容器上。

插件通过 ``env.ADDON_ARG['Namespaces'].space('warp')`` 取到这里导出的全部东西。
"""

import traceback

from . import env, fields, objects
from . import audio
from .base import (
    ensure_exports,
    export_mapped,
    find_game_pid,
    has_gameassembly,
    inject_dll,
    log,
    debug_log,
    plugin_log,
    is_debug_enabled,
    names_table,
    resolve_exports,
    shm_open,
    SharedMap,
    wait_for_game,
    wait_for_gameassembly,
    GAME_DLL_NAME,
    GAME_PROCESS,
)
from .game import GACHA_TYPE_NAMES, Gacha, GachaBill, GachaWatcher, gacha
from . import live
from .host import (
    ACT_KILL,
    ACT_PANEL,
    ACT_POPUP,
    CMD_KILL,
    CMD_NONE,
    CMD_POPUP,
    HF_BLOCK,
    HF_DEDUPE,
    HF_ONCE,
    HOST_ACT_EVENT,
    HOST_CMD_TEXT_LEN,
    HOST_EVENT_COUNT,
    HOST_EVENT_SIZE,
    HOST_EVENT_SLOTS,
    HOST_DLL_NAME,
    HOST_ERROR_TEXT,
    HOST_EVENTS_OFFSET,
    HOST_EV_CTRL_OFFSET,
    HOST_EXPORTS_OFFSET,
    HOST_HEADER_SIZE,
    HOST_HOOK_OFFSET,
    HOST_HOOK_SIZE,
    HOST_HOOKS_PRIMARY,
    HOST_READS_PRIMARY,
    HOST_TEXTS_PRIMARY,
    HOST_MAP_BYTES,
    HOST_CMD_BUF_COUNT,
    HOST_CMD_BUF_OFFSET,
    HOST_CMD_BUF_SIZE,
    HOST_REWRITE_COUNT,
    HOST_REWRITE_OFFSET,
    HOST_REWRITE_SIZE,
    HOST_OBJECT_COUNT,
    HOST_OBJECT_SIZE,
    HOST_OBJECTS_OFFSET,
    HOST_OBJ_ARG_BASE,
    HOST_MAX_HOOKS,
    HOST_MAX_TEXTS,
    HOST_STATUS_TEXT,
    HOST_TEXTS_OFFSET,
    HOST_TEXT_SIZE,
    HOST_VAR_COUNT,
    Host,
    HostHeader,
    HostEvent,
    HostRead,
    HOST_STEP_ARRAY,
    HOST_STEP_LIST,
    HOST_STEP_NAMES,
    HOST_READ_MAX,
    HOST_READ_OFFSET,
    HOST_READ_SIZE,
    HOST_READ_BOOL,
    HOST_READ_FLOAT,
    HOST_READ_INT,
    HOST_READ_OBSCURED,
    HOST_READ_NAMES,
    HOST_READ_PTR,
    HOST_READ_STEPS,
    HostHook,
    host_alive,
)
from .service import COMMON_FIELDS, Runtime, Service

_NAMESPACES = {
    'il2cpp': {
        'resolve': resolve_exports,
        'names_table': names_table,
        'export_mapped': export_mapped,
        'version': env.WARP_HOOK_VERSION,
    },
    'inject': {
        'find_pid': find_game_pid,
        'has_gameassembly': has_gameassembly,
        'wait_for_game': wait_for_game,
        'wait_for_gameassembly': wait_for_gameassembly,
        'inject': inject_dll,
        'game_process': GAME_PROCESS,
        'game_module': GAME_DLL_NAME,
    },
    'shm': {
        'open': shm_open,
        'SharedMap': SharedMap,
        'ensure_exports': ensure_exports,
    },
    'game': {
        'gacha': gacha,
        'Gacha': Gacha,
        'GachaBill': GachaBill,
        'GachaWatcher': GachaWatcher,
        'GACHA_TYPE_NAMES': GACHA_TYPE_NAMES,
        # ---- 门面：插件只用这几行，不用认识类名/偏移/对象槽 ----
        'Live': live.Live,
        'Battle': live.Battle,
        'live': live.live,
        'start': live.start,
        'wait_ready': live.wait_ready,
        'status': live.status,
        'describe': live.describe,
        'popup': live.popup,
        'scene': live.scene,
        'battle': live.battle,
        'units': live.units,
        'count': live.count,
        'unit': live.unit,
        'player': live.player,
        # ---- 阵营（v15）：判定层把单位当成敌方/友方 ----
        'set_unit_faction': live.set_unit_faction,
        'clear_unit_faction': live.clear_unit_faction,
        # ---- 生成 / 移除敌人：只改游戏原生队列，不碰 Unity View ----
        'create_enemy': live.create_enemy,
        'watch_enemy_spawn': live.watch_enemy_spawn,
        'hook_enemy_spawn': live.hook_enemy_spawn,
        'clear_enemy_spawn': live.clear_enemy_spawn,
        # ---- 受伤观察（最小验证：OnTryTakeHpDamage）----
        'watch_take_hp_damage': live.watch_take_hp_damage,
        'clear_take_hp_damage': live.clear_take_hp_damage,
        'replace_abnormality_part': live.replace_abnormality_part,
        'set_abnormality_personality': live.set_abnormality_personality,
        'stage_clone': live.stage_clone,
        'stage_add': live.stage_add,
        'stage_bind': live.stage_bind,
        'stage_use': live.stage_use,
        'chapter_add_top': live.chapter_add_top,
        'stage_link_node': live.stage_link_node,
        'custom_stage_server_guard': live.custom_stage_server_guard,
        'custom_stage_exit_settle': live.custom_stage_exit_settle,
        'stage_strip_story': live.stage_strip_story,
        'clear_abnormality_personality': live.clear_abnormality_personality,
        'remove_enemy': live.remove_enemy,
        'remove_enemies': live.remove_enemies,
        'clear_enemies': live.clear_enemies,
        'on_round_start': live.on_round_start,
        'on_scene_changed': live.on_scene_changed,
        'on_battle_start': live.on_battle_start,
        'on_battle_end': live.on_battle_end,
        'close': live.close,
        'SCENES': live.SCENES,
        # ---- 声音（0.9.10）：game.bgm('Battle_Cp9_Boss_10') ----
        'bgm': live.bgm,
        'bgm_stop': live.bgm_stop,
        'bgm_playing': live.bgm_playing,
        'bgm_index': live.bgm_index,
        'bgm_hook': live.bgm_hook,
        'bgm_unhook': live.bgm_unhook,
        # ---- 换曲锁（0.9.27）：拦住游戏回合结束的「盖回默认曲」----
        'bgm_lock_install': live.bgm_lock_install,
        'bgm_lock': live.bgm_lock,
        'bgm_lock_status': live.bgm_lock_status,
        'inject': live.inject,
    },
    # 声音的底层原语：想自己拼序列时用（play/stop/is_playing/current_index）
    'audio': {
        'play': audio.play,
        'stop': audio.stop,
        'pause': audio.pause,
        'is_playing': audio.is_playing,
        'current_index': audio.current_index,
        'full_path': audio.full_path,
        'short_name': audio.short_name,
        'BGM_PREFIX': audio.BGM_PREFIX,
        'STOP_MODE_IMMEDIATE': audio.STOP_MODE_IMMEDIATE,
        'STOP_MODE_FADE': audio.STOP_MODE_FADE,
        'SLOT_SCRATCH': audio.SLOT_SCRATCH,
        'SLOT_BATTLE_BGM': audio.SLOT_BATTLE_BGM,
        'hook_battle_bgm': audio.hook_battle_bgm,
        'unhook_battle_bgm': audio.unhook_battle_bgm,
    },
    # 对象/字段的门面（Unit / Buff / Access）单独一个子分区，和 game 分开取
    'object': {
        'Unit': objects.Unit,
        'Buff': objects.Buff,
        'Access': objects.Access,
        'access': objects.access,
        'units': objects.units,
        'unit': objects.unit,
        'count': objects.count,
        'snapshot': objects.snapshot,
        'scene': objects.scene,
        'scene_full': objects.scene_full,
        'scene_name': objects.scene_name,
        'scan_class': objects.scan_class,
        'scan_object': objects.scan_object,
        'bind_manager': objects.bind_manager,
        'bind_scene': objects.bind_scene,
        'SCENES': objects.SCENES,
        'SLOT_MANAGER': objects.SLOT_MANAGER,
        'SLOT_SCENE': objects.SLOT_SCENE,
        'SLOT_SCRATCH': objects.SLOT_SCRATCH,
    },
    # 字段表：查偏移、看某条链是怎么拼的
    'field': {
        'field': fields.field,
        'has': fields.has,
        'kind_of': fields.kind_of,
        'read_chain': fields.read_chain,
        'unit_path': fields.unit_path,
        'units_chain': fields.units_chain,
        'units_iter': fields.units_iter,
        'verified_names': fields.verified_names,
        'unverified_names': fields.unverified_names,
        'FIELD_TABLE': fields.FIELD_TABLE,
    },
    'plugin': {
        'Runtime': Runtime,
        'Service': Service,
        'host_alive': host_alive,
        'Host': Host,
        'HostHeader': HostHeader,
        'HostHook': HostHook,
        'HOST_MAX_HOOKS': HOST_MAX_HOOKS,
        'HOST_MAX_TEXTS': HOST_MAX_TEXTS,
        'HOST_DLL_NAME': HOST_DLL_NAME,
        'COMMON_FIELDS': COMMON_FIELDS,
        'ensure_exports': ensure_exports,
        'ACT_POPUP': ACT_POPUP,
        'ACT_PANEL': ACT_PANEL,
        'ACT_KILL': ACT_KILL,
        'HF_BLOCK': HF_BLOCK,
        'HF_ONCE': HF_ONCE,
        'HF_DEDUPE': HF_DEDUPE,
        'HOST_STATUS_TEXT': HOST_STATUS_TEXT,
        'HOST_MAP_BYTES': HOST_MAP_BYTES,
        'HOST_CMD_BUF_OFFSET': HOST_CMD_BUF_OFFSET,
        'HOST_CMD_BUF_SIZE': HOST_CMD_BUF_SIZE,
        'HOST_CMD_BUF_COUNT': HOST_CMD_BUF_COUNT,
        'HOST_REWRITE_OFFSET': HOST_REWRITE_OFFSET,
        'HOST_REWRITE_SIZE': HOST_REWRITE_SIZE,
        'HOST_REWRITE_COUNT': HOST_REWRITE_COUNT,
        'HOST_OBJECT_COUNT': HOST_OBJECT_COUNT,
        'HOST_OBJECT_SIZE': HOST_OBJECT_SIZE,
        'HOST_OBJECTS_OFFSET': HOST_OBJECTS_OFFSET,
        'HOST_OBJ_ARG_BASE': HOST_OBJ_ARG_BASE,
        'HOST_HEADER_SIZE': HOST_HEADER_SIZE,
        'HOST_HOOK_SIZE': HOST_HOOK_SIZE,
        'HOST_TEXT_SIZE': HOST_TEXT_SIZE,
        'HOST_HOOK_OFFSET': HOST_HOOK_OFFSET,
        'HOST_TEXTS_OFFSET': HOST_TEXTS_OFFSET,
        'HOST_HOOKS_PRIMARY': HOST_HOOKS_PRIMARY,
        'HOST_READS_PRIMARY': HOST_READS_PRIMARY,
        'HOST_TEXTS_PRIMARY': HOST_TEXTS_PRIMARY,
        'HOST_EXPORTS_OFFSET': HOST_EXPORTS_OFFSET,
        'HOST_VAR_COUNT': HOST_VAR_COUNT,
        'HOST_CMD_TEXT_LEN': HOST_CMD_TEXT_LEN,
        'HOST_ACT_EVENT': HOST_ACT_EVENT,
        'HOST_EVENT_COUNT': HOST_EVENT_COUNT,
        'HOST_EVENT_SIZE': HOST_EVENT_SIZE,
        'HOST_EVENT_SLOTS': HOST_EVENT_SLOTS,
        'HostEvent': HostEvent,
        'HostRead': HostRead,
        'HOST_STEP_PLAIN': 0,
        'HOST_STEP_DEREF': 1,
        'HOST_STEP_LIST': HOST_STEP_LIST,
        'HOST_STEP_ARRAY': HOST_STEP_ARRAY,
        'HOST_STEP_NAMES': HOST_STEP_NAMES,
        'HOST_READ_MAX': HOST_READ_MAX,
        'HOST_READ_SIZE': HOST_READ_SIZE,
        'HOST_READ_OFFSET': HOST_READ_OFFSET,
        'HOST_EV_CTRL_OFFSET': HOST_EV_CTRL_OFFSET,
        'HOST_EVENTS_OFFSET': HOST_EVENTS_OFFSET,
        'HOST_READ_INT': HOST_READ_INT,
        'HOST_READ_FLOAT': HOST_READ_FLOAT,
        'HOST_READ_BOOL': HOST_READ_BOOL,
        'HOST_READ_PTR': HOST_READ_PTR,
        'HOST_READ_OBSCURED': HOST_READ_OBSCURED,
        'HOST_READ_NAMES': HOST_READ_NAMES,
        'HOST_READ_STEPS': HOST_READ_STEPS,
        'CMD_NONE': CMD_NONE,
        'CMD_POPUP': CMD_POPUP,
        'CMD_KILL': CMD_KILL,
    },
    'log': {
        'write': plugin_log,
        'debug': debug_log,
        'is_debug_enabled': is_debug_enabled,
    },
}


def register():
    """把上面的子分区挂到一个顶级 space ``warp`` 下，返回是否成功。

    注册结果（``env.ADDON_ARG['Namespaces'].spaces()``）：::

        warp            顶级 space，提供方是本插件
        warp.il2cpp     导出名解析
        warp.inject     找进程 / 等引擎 / 远程线程注入
        warp.shm        共享内存
        warp.plugin     共享宿主（Runtime / Host）
        warp.game       门面：popup / bgm / units / scene / on_round_start（新手用这个）
        warp.object     对象门面：Unit / Buff / Access（要更细的时候用）
        warp.field      字段表：查偏移、看读链怎么拼
        warp.audio      声音原语：play / stop / is_playing（自己拼序列时用）
        warp.log        日志

    子分区既可以从根上扁平取（``NS['warp.il2cpp']``），也可以从 warp 里
    嵌套取（``NS['warp'].il2cpp``）。根上只出现 ``warp`` 一个名字，
    别的插件可以放心注册自己的 ``il2cpp`` 之类而不会互相覆盖。
    """
    registry = env.ADDON_ARG.get('Namespaces')     # type: ignore[name-defined]
    if registry is None:
        log("当前启动器没有插件命名空间容器（env.ADDON_ARG 里没有 'Namespaces'）。"
            "本插件不生效；请更新启动器，或让依赖它的插件给出明确提示。")
        return False

    warp = registry.provide(
        'warp',
        name=env.ADDON_NAME,
        version=env.WARP_HOOK_VERSION,
        description='插件底层能力：il2cpp 导出 / 注入 / 共享内存 / 共享宿主 / 日志',
    )
    for space, items in _NAMESPACES.items():
        sub = registry.provide(f'warp.{space}', **items)
        warp.expose(space, sub)

    names = ', '.join(registry.spaces())



def on_unload():
    """插件卸载：停掉所有插件的后台流程、门面实例与抽卡循环，关掉共享内存映射。"""
    # v29 起软锁不再由 DLL 心跳兜底：卸载前先把 HF_SOFT_LOCK 的 guard
    # 写回放行，避免主菜单/战斗 BGM 锁留在仍运行的游戏进程里。
    manager = env.ADDON_MANAGER
    soft_host = getattr(manager, '_warphook_host', None) if manager is not None else None
    if soft_host is not None:
        try:
            released = soft_host.release_soft_locks()
            if released:
                log(f'已释放软锁 {released} 条')
        except Exception as exc:  # noqa: BLE001
            log(f'释放软锁失败: {type(exc).__name__}: {exc}')
    safe_to_unmap = True
    for label, cleanup in (
            ('live', live.close_all), ('gacha', gacha.stop_all),
            ('service', Service.stop_all)):
        try:
            if cleanup() is False:
                safe_to_unmap = False
                log(f'卸载清理未完成: {label} 返回失败；共享映射将保留')
        except Exception:  # noqa: BLE001
            safe_to_unmap = False
            log(f'卸载清理异常: {label}\n{traceback.format_exc()}')
    if not safe_to_unmap:
        log('卸载尚有在途线程：保留共享映射，避免释放后访问；请完整退出启动器后更新')
        return False
    manager = env.ADDON_MANAGER
    host = getattr(manager, '_warphook_host', None) if manager is not None else None
    if host is not None:
        try:
            host.close()
        except Exception:  # noqa: BLE001
            log(f'关闭共享 Host 失败\n{traceback.format_exc()}')
            return False
    # 其它插件还在运行时不直接 UnmapViewOfFile：PaneLib 外绘、子插件状态
    # 线程等可能持有旧映射引用，正在跑的 ctypes 字段访问落到已解除映射的
    # 地址会直接 0xc0000005 结束启动器（更新 WarpHook 时实测）。映射留在
    # manager._warphook_maps 里给新一代码复用，进程退出时由系统回收。
    loaded = getattr(manager, 'loaded_modules', None) if manager is not None else None
    others = ([name for name in loaded if name != env.ADDON_NAME]
              if loaded else [])
    if others:
        log(f'仍有 {len(others)} 个插件在用共享映射，保留映射不解除'
            f'（避免在途 ctypes 访问失效）')
        return False
    from .base import _maps
    close_ok = True
    for name, block in list(_maps.items()):
        try:
            block.close()
            if not block._view and not block._handle:
                _maps.pop(name, None)
        except Exception:  # noqa: BLE001
            log(f'关闭共享映射失败 name={name}；保留映射供重试\n{traceback.format_exc()}')
            close_ok = False
    return close_ok and not _maps
