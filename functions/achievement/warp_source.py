# -*- coding: utf-8 -*-
"""用 WarpHook 取代老链路 battle_watch.dll（P5 已下线），给成就系统供事件。

## 为什么要有这一层

老链路 `battle_watch.dll` 里四十个钩子槽 × 十六种读法 = 六百多个手写 thunk，
每种读法还各自 `_snprintf` 出一种文本行（`VAL tag=... hp=...`），再由
`BattleWatch.handle_line()` 解析回 Python 对象。规则引擎（2756 行）只认这些行。

WarpHook 把「挂钩子 + 按路径读内存」变成了配置，于是这一层要做的只剩翻译：
**把 WarpHook 的十二格事件，还原成老 DLL 会发的那种文本行**。规则引擎一行
都不用改。

## 分工

* `battle_watch.py` 仍然是成就规则的唯一实现（什么时候算过、写哪条成就）；
* `warp_reads.py` 负责「一种读法对应哪几条读取链」；
* 本文件负责「挂哪些钩子、事件怎么变成行」。三者的边界不重叠。

## 接入进度

v0.7 接了 unit 系与回合边界；v0.8 起返回值、值类型容器、字符串取数三个
原语进了宿主，老链路**全部事件钩子都已接入**（buff 链的 BUF 行除外 ——
buff 类成就走采样器路径，与 v0.7 行为一致）。
"""
from __future__ import annotations

import os
import threading
import time

from functions.achievement import battle_watch as BW
from functions.achievement import warp_reads as WR

#: 第一批挂的钩子：名字取自 `battle_watch.FALLBACK_HOOKS`。
#: unit 系发 SPD + VAL，plain 系发 RND。
FIRST_BATCH = (
    'unit_refresh_speed',
    'unit_set_random_speed',
    'unit_set_speed',
    'unit_get_origin_speed',
    'unit_round_start',
    'manager_init',
    'manager_on_round_start_before',
    'action_on_end_turn',
    # action_done_with_action：当前游戏版本 BattleActionModel 已无此方法，
    # SkillAbility::DoneWithAction 是被 6 个子类 override 的虚方法（钩基类
    # 拦不到），没有等价单点 —— v0.9.4 下线，开组逻辑改由 Skill_End 行驱动。
    'skv_start',
    'skv_complete',
    'skv_end',
    'node_cleared',
    'node_clear_state',
    # node_cleared_short（IsNodeCleared 只缓存）下线：与 node_cleared 同
    # target，MinHook 一个方法只能挂一个 detour（真机 slot23 冲突实证）。
    # 缓存能力并进 node_cleared/node_clear_state 两个事件钩本身
    # （KIND_NODE_STATE 现在带 cache=(0,0)，self 落对象槽 0）。
    # ---- v0.8：老链路剩下的五种信号源，读取链 + 返回值 + 容器聚合到位后
    # 全部能以纯配置表达，一次接完（老链路至此没有未迁移的事件钩子）。
    'railway_total',
    'railway_node',
    'railway_hist',
    'stage_node_id',
    'railway_ui_text',
    'take_attack_dmg_multiplier',
    # 下面这些老链路里只缓存对象指针、不当场发事件（cache_self / cache_arg1）。
    # 挂上来是为了让对象槽里有值 —— 采样侧要用时能按偏移读存档结构，
    # 而不是留个「钩子根本没装」的空洞。
    'stage_clear_info',
    'stage_clear_query',
    'stage_clear_last',
    'stage_progress',
)

#: 钩子的真实参数个数（**不含 this**）。
#: `KIND_SIGNATURES` 里那个数是「老 thunk 从寄存器里取几个格子」，和
#: `class_get_method_from_name` 要的参数个数不是一回事 —— 对不上就
#: `method not found`，一个钩子都装不上。这里按 dump.cs 的实际签名写死。
ARGC_OVERRIDE = {
    # ↓ 全部对照 cache/hook/dump/E6312D92/out/dump.cs 的**类内真实签名**。
    #   KIND_SIGNATURES 里的数是「老 thunk 取几格」，不是参数个数——
    #   直接当 argc 用会在 class_get_method_from_name 的精确匹配上
    #   全军覆没（v0.9.2 真机实锤：OnEndTurn 配 3 报 method not found，
    #   真实是 1 参 OnEndTurn(BATTLE_EVENT_TIMING)）。
    'action_on_end_turn': 1,        # BattleActionModel::OnEndTurn(BATTLE_EVENT_TIMING)
    'action_done_with_action': 1,   # BattleActionModel::DoneWithAction(BATTLE_EVENT_TIMING)
    'skv_start': 0,                 # Skill_Start()
    'skv_complete': 0,              # Skill_Complete()
    'skv_end': 0,                   # Skill_End()
    'node_cleared': 3,              # IsNodeCleared(mainchapter, subchapter, node)
    'node_clear_state': 3,          # GetClearNodeState(mainchapter, subchapter, node)
    # 只缓存钩子的 argc 同样按真实签名（不是「取格数-1」）：
    'stage_clear_info': 1,          # UserStageClearInfoData::UpdateData(JSONNode)
    'stage_clear_query': 1,         # UserStageClearInfoData::GetData(int id)
    'stage_clear_last': 0,          # UserStageClearInfoData::GetLastClearData()
    'stage_progress': 1,            # UserStageNodeStateData::UpdateData(...)
}

#: 行动类钩子读 action 对象，发 ACT 行。
ACTION_KINDS = (WR.KIND_ACTION_INT,)

#: 这些读法用八格 + 两行就能还原成老链路的语义。
UNIT_KINDS = (WR.KIND_UNIT, WR.KIND_UNIT_INT_BOOL, WR.KIND_UNIT_GET_INT)
#: SKV 读法发的是 `RND tag=... iid=...`（技能动画在演哪个单位），
#: 与 plain 同一行格式，所以并进一组。
PLAIN_KINDS = (WR.KIND_PLAIN, WR.KIND_SKV)

#: 节点通关查询：三个值类型参数直接当结果，发 `NCL main=.. sub=.. node=..`。
NODE_KINDS = (WR.KIND_NODE_STATE,)

#: damage 钩子一条事件同时还原 ACT + VAL 两行（十二格刚好装下）。
DAMAGE_KINDS = (WR.KIND_DAMAGE_ACTION,)

#: railway 系：每种一行格式，见 railway_lines()。
RAILWAY_KINDS = (
    WR.KIND_RAILWAY_TOTAL, WR.KIND_RAILWAY_NODE, WR.KIND_RAILWAY_HIST,
    WR.KIND_STAGE_NODE_ID, WR.KIND_RAILWAY_UI_TEXT,
)

#: 事件号从 1 开始（0 会被 DLL 当成「没填」而退回钩子下标）。
EVENT_ID_BASE = 1


def default_offsets():
    """老链路的默认偏移表 —— 键名比 `BWConfig` 少了 `off_` 前缀。"""
    return dict(BW.FALLBACK_FIELDS)


def build_hooks(names=None, offsets=None, buffs=None):
    """把选中的老钩子翻译成 `Host.hook()` / 钩子 dict 能吃的形状。

    Args:
        names: 钩子名序列，默认 :data:`FIRST_BATCH`。
        offsets: 字段偏移表，默认 :func:`default_offsets`。
        buffs: buff 关注名单（buff 名序列）。``None`` = 自动问规则引擎
            （:func:`battle_watch.watched_buff_names`，有 buff 类成就盯着
            就非空）；显式传 ``()`` 可强制关掉。非空时 unit 一帧的读法
            追加 BUF 行的 mask/count 两格（v0.9.6：BUF 事件转发）。

    Returns:
        钩子 dict 列表，每项含 `klass/method/argc/event/reads/dedupe` 与
        `name`（老钩子名，翻译行时用它当 `tag`）。
    """
    names = tuple(names or FIRST_BATCH)
    offsets = offsets if offsets is not None else default_offsets()
    if buffs is None:
        try:
            buffs = tuple(BW.watched_buff_names())
        except Exception:
            buffs = ()
    buffs = tuple(buffs or ())
    hooks = []
    event_no = 0
    for name in names:
        entry = BW.FALLBACK_HOOKS.get(name)
        if entry is None:
            raise KeyError('老链路里没有这个钩子：%s' % name)
        target, _rva, kind = entry
        klass, _, method = target.partition('::')
        if not method:
            raise ValueError('钩子名不是 类::方法 的形状：%s' % target)
        spec = WR.hook_spec(kind, klass, method, offsets=offsets,
                            unit_buffs=bool(buffs))
        cache = spec.get('cache')
        # 纯缓存钩（不发事件）与「事件钩自带缓存」要分开：node_state 这类
        # 带缓存的读法照样占事件号、照样投递（v0.9.4 起 node_cleared /
        # node_clear_state 自带 self 缓存，替代下线的 node_cleared_short）。
        pure_cache = kind in (WR.KIND_CACHE_SELF, WR.KIND_CACHE_ARG1)
        hook = {
            'name': name,
            'klass': spec['klass'],
            'method': spec['method'],
            'argc': ARGC_OVERRIDE.get(name, spec['argc']),
            'reads': spec['reads'],
            'kind': kind,
            # 只缓存对象的钩子不发事件（老链路里它们也不发）；事件号只发给
            # 真正要投递的钩子，免得号段里一堆空号。
            'event': None if pure_cache else EVENT_ID_BASE + event_no,
            # unit 钩子在 RefreshSpeed/SetSpeed 这类方法上会被频繁调用，
            # 值没变就没必要让规则引擎重算一遍（血量不动时一轮能省几百条）
            'dedupe': bool(spec['reads']) and not pure_cache,
        }
        # 「调用之后才有值」与「要读返回值」的钩子：when/ret_* 三件套
        # 透传给宿主（dict 配置路径与 hook() 关键字路径同一个默认表）。
        if spec.get('when'):
            hook['when'] = int(spec['when'])
        if spec.get('ret_kind'):
            hook['ret_kind'] = spec['ret_kind']
            hook['ret_slot'] = int(spec.get('ret_slot', -1))
        if cache:
            hook['cache'] = cache
        if not pure_cache:
            event_no += 1
        hooks.append(hook)
    return hooks


def action_lines(tag, ev):
    """一个 action 事件还原成 ACT 行。

    老 DLL 里这一行有七个字段，我们能从 action → skill → data 摸到其中四个：
    出手者、指令者、技能 id、层级。`slot` / `tf` / `aoid` 要先读 coin 与 attacker，
    读取链够不着，先给 -1 —— 规则引擎对缺字段本来就是按 -1 处理的。
    """
    return [
        'ACT tag=%s actor=%d cmd=%d skid=%d slot=-1 tier=%d tf=-1 aoid=%d'
        % (tag, int(ev.get('e', -1)), int(ev.get('f', -1)),
           int(ev.get('a', -1)), int(ev.get('b', -1)), int(ev.get('e', -1))),
    ]


def _speed_int(raw):
    """速度定点数 → 整数速度。与 `battle_watch.speed_int` 同一套规矩。"""
    raw = int(raw)
    if raw < 0:
        return -1
    return raw // BW.SPEED_SCALE


def unit_lines(tag, ev, with_buffs=False):
    """一个 unit 事件还原成 SPD + VAL 两行（顺序与老 DLL 一致：先速度后血量）。

    ``with_buffs=True`` 追加 BUF 行（v0.9.6）：i=关注 buff 位掩码、
    j=buff 总数（-1=链没走到，解析侧当「读不到」而非「没 buff」）。
    字段名与老链路 `battle_watch._apply_buffs` 的解析一一对应。
    """
    iid = int(ev.get('a', 0))
    oid = int(ev.get('b', 0))
    hp = int(ev.get('c', 0))
    max_hp = int(ev.get('d', 0))
    mp = int(ev.get('e', 0))
    os_raw = int(ev.get('f', 0))
    ow_raw = int(ev.get('g', 0))
    its = int(ev.get('h', 0))
    lines = [
        'SPD tag=%s iid=%d oid=%d os=%d osi=%d ow=%d owi=%d its=%d'
        % (tag, iid, oid, os_raw, _speed_int(os_raw), ow_raw, _speed_int(ow_raw), its),
        'VAL tag=%s iid=%d oid=%d hp=%d mhp=%d mp=%d'
        % (tag, iid, oid, hp, max_hp, mp),
    ]
    if with_buffs:
        lines.append('BUF tag=%s iid=%d oid=%d m=%d n=%d'
                     % (tag, iid, oid, int(ev.get('i', 0)), int(ev.get('j', -1))))
    return lines


def node_lines(tag, ev):
    """关卡节点状态查询还原成 NCL 行。

    老链路是 `int (self, int main, int sub, int node, mi)`，三个参数原样打印，
    `cleared=1` 表示「被问过一次」而不是「通关了」—— 是否通关要看游戏给的返回值，
    那个值在寄存器里，钩子读不到。所以只报「问过哪些节点」。
    """
    return [
        'NCL main=%d sub=%d node=%d cleared=1'
        % (int(ev.get('a', 0)), int(ev.get('b', 0)), int(ev.get('c', 0)))
    ]


def plain_lines(tag, ev):
    """plain 钩子（管理器的回合开始/初始化）发一行回合边界。"""
    iid = int(ev.get('a', 0))
    if iid > 0:
        return ['RND tag=%s iid=%d' % (tag, iid)]
    return ['RND tag=%s' % tag]


def damage_lines(tag, ev):
    """damage 钩子还原成老 DLL 同一次命中发的两行：先 ACT 后 VAL。

    十二格布局见 `warp_reads.damage_frame`：a..c=受击者 hp/mhp/mp、
    d=出手方 origin id、e/f=action 的 actor/cmd、g/h=技能 id/tier、
    i/j=受击者 iid/oid。`slot`/`tf` 老链路从 coin/crit 挤出来，读取链
    取不到，保持 -1（规则引擎按缺字段处理）。
    """
    return [
        'ACT tag=%s actor=%d cmd=%d skid=%d slot=-1 tier=%d tf=-1 aoid=%d'
        % (tag, int(ev.get('e', -1)), int(ev.get('f', -1)),
           int(ev.get('g', -1)), int(ev.get('h', -1)), int(ev.get('d', -1))),
        'VAL tag=%s iid=%d oid=%d hp=%d mhp=%d mp=%d'
        % (tag, int(ev.get('i', 0)), int(ev.get('j', 0)),
           int(ev.get('a', 0)), int(ev.get('b', 0)), int(ev.get('c', 0))),
    ]


def railway_lines(kind, tag, ev):
    """railway 系五种读法 → 老 DLL 的四种文本行。

    * ``RWT line=.. total=..``：GetTotalClearTurn 的返回值直出格 0（a），
      self._collectionId 读链进格 1（b）；
    * ``RWT node=.. turn=..``：FormerSaveData::.ctor 之后读两个新字段；
    * ``RWT line=.. total=.. nodes=..``：HistoryDataByCollection::.ctor 的
      a1=线路号、a4=List<int> 求和/计数（老行尾的 vals=.. 明细这里不发，
      解析侧只认 line/total/nodes）；
    * ``SNI part=.. chapter=.. node=.. stage=.. state=..``：SetData 五个
      int 参数原样出；
    * ``RUT text=..``：UI 文本取开头数字（"86" → 86）。
    """
    if kind == WR.KIND_RAILWAY_TOTAL:
        return ['RWT line=%d total=%d' % (int(ev.get('b', -1)), int(ev.get('a', -1)))]
    if kind == WR.KIND_RAILWAY_NODE:
        return ['RWT node=%d turn=%d' % (int(ev.get('a', -1)), int(ev.get('b', -1)))]
    if kind == WR.KIND_RAILWAY_HIST:
        return ['RWT line=%d total=%d nodes=%d'
                % (int(ev.get('a', -1)), int(ev.get('b', -1)), int(ev.get('c', 0)))]
    if kind == WR.KIND_STAGE_NODE_ID:
        return ['SNI part=%d chapter=%d node=%d stage=%d state=%d'
                % (int(ev.get('a', 0)), int(ev.get('b', 0)), int(ev.get('c', 0)),
                   int(ev.get('d', 0)), int(ev.get('e', 0)))]
    if kind == WR.KIND_RAILWAY_UI_TEXT:
        return ['RUT text=%d' % int(ev.get('a', -1))]
    return []


def event_lines(kind, tag, ev, with_buffs=False):
    """按读法把事件翻成文本行。认不出的读法返回空列表（第一批不接）。

    ``with_buffs`` 只影响 unit 一帧：开了才有 BUF 行（v0.9.6）。
    """
    if kind in UNIT_KINDS:
        return unit_lines(tag, ev, with_buffs)
    if kind in ACTION_KINDS:
        return action_lines(tag, ev)
    if kind in PLAIN_KINDS:
        return plain_lines(tag, ev)
    if kind in NODE_KINDS:
        return node_lines(tag, ev)
    if kind in DAMAGE_KINDS:
        return damage_lines(tag, ev)
    if kind in RAILWAY_KINDS:
        return railway_lines(kind, tag, ev)
    return []


#: 关闭成就观测时保活用的最小钩子表。
#:
#: 与 WarpHook 的 ``game.live()`` 基线保持一致：一条 ``StartRound`` 钩子
#: 就足以让宿主 DLL 把 ``hooked`` 置为 1。依赖 ``warp`` 的插件（例如
#: SmartP）会先等 ``hooked`` 为真再登记自己的钩子；如果一条钩子都没有，
#: 宿主虽然注入了，插件仍会一直停在「等待游戏」。
KEEPALIVE_HOOKS = (
    {
        'klass': 'StageController',
        'method': 'StartRound',
        'argc': 0,
        'actions': 0,
        'event': 34,
        'when': 1,
    },
)

#: 游戏进程消失后继续写心跳的宽限秒数（防止进程重启瞬间误判）。
#: 必须明显小于启动器回收子进程时的等待上限（无头退出等 3s、常规退出等
#: 5s），否则子进程常在父进程退出/强杀的同时才打印收尾日志。
KEEPALIVE_GAME_GONE_GRACE = 1.5


def run_host_keepalive(log=None):
    """只保活 WarpHook 宿主注入，不解析日志、不跑成就判定。

    关闭「成就监测与战斗观测」后，启动器仍然需要有人把 ``warp_host.dll``
    送进游戏：插件自己的 ``Service`` 并不一定存在（PaneLib、SmartP 默认
    都不主动注入），一旦没人注入，所有依赖 ``warp`` 的能力都会失效。
    这里复用成就子进程，但只做三件事：

    1. 登记一条基线钩子，让宿主状态里的 ``hooked`` 变成 1；
    2. 等待游戏进程并注入当前版本的 ``warp_host.dll``；
    3. 持续写心跳，游戏退出后返回，交给启动器回收子进程。

    Args:
        log: 文本日志回调；省略时丢弃日志。

    Returns:
        int: 退出码，0 表示正常结束，1 表示 WarpHook 不可用或初始化失败。
    """
    raw_log = log or (lambda _message: None)

    def log(message):
        """写日志失败不能拖垮保活流程（启动器退出后 stdout 管道可能已断开）。"""
        try:
            raw_log(message)
        except Exception:  # noqa: BLE001
            pass

    factory = WarpSource._host_direct()
    if factory is None:
        log('[成就] 没找到 WarpHook，无法保活宿主注入')
        return 1
    try:
        host = factory(addon_name='成就钩子',
                       hooks=[dict(item) for item in KEEPALIVE_HOOKS],
                       texts=[])
    except Exception as exc:              # noqa: BLE001 —— 插件侧异常不能炸启动器
        log('[成就] 创建 WarpHook 宿主失败：%s' % exc)
        return 1
    try:
        host.push(True)
    except Exception as exc:              # noqa: BLE001
        log('[成就] 写入 WarpHook 配置失败：%s' % exc)
        return 1

    log('[成就] 成就观测已关闭：仅保活 WarpHook 宿主注入')
    injected = {'ok': False}

    def _inject():
        """后台等待游戏并注入宿主 DLL。"""
        try:
            injected['ok'] = bool(host.inject_now(wait=True))
        except Exception as exc:          # noqa: BLE001
            log('[成就] WarpHook 注入异常：%s' % exc)

    inject_thread = threading.Thread(
        target=_inject, name='warphook-keepalive-inject', daemon=True)
    inject_thread.start()

    import warphook                        # factory 成功后一定可导入
    seen_game = False
    gone_since = None
    while True:
        try:
            pid = warphook.find_game_pid()
        except Exception:                  # noqa: BLE001
            pid = None
        if pid:
            seen_game = True
            gone_since = None
        elif seen_game:
            if gone_since is None:
                gone_since = time.time()
            elif time.time() - gone_since >= KEEPALIVE_GAME_GONE_GRACE:
                break
        if not inject_thread.is_alive() and not injected['ok']:
            break
        try:
            host.beat()
        except Exception:                  # noqa: BLE001
            pass
        time.sleep(0.5)

    log('[成就] WarpHook 保活结束')
    return 0


class _NullDiag:
    """诊断日志的空壳：warphook.diag 导入不了时顶上，接口全空操作。"""

    def config_snapshot(self, _source):
        """配置snapshot相关处理。"""
        pass

    def event(self, _source, _ev, _hook, _lines):
        """事件相关处理。"""
        pass

    def dropped(self, _source, _delta):
        """dropped相关处理。"""
        pass

    def state(self, _source, force=False):
        """状态相关处理。"""
        pass

    def reset(self):
        """重置相关操作。"""
        pass


class WarpSource:
    """把 WarpHook 的事件流翻译成 `BattleWatch.handle_line()` 认的行。

    用法::

        source = WarpSource(watch)
        if source.attach():          # 挂上钩子、注入、开始轮询
            source.join()

    对象内部只有一个线程：读事件、翻行、喂给规则引擎。规则引擎自己的锁负责
    串行化，所以这里不必再包一层。
    """

    def __init__(self, watch, names=None, offsets=None, poll_interval=0.1,
                 log=None):
        """初始化对象状态。"""
        self.watch = watch
        self.names = tuple(names or FIRST_BATCH)
        self.offsets = offsets if offsets is not None else default_offsets()
        self.poll_interval = max(0.02, float(poll_interval))
        self._log = log or (lambda _m: None)
        self._host = None
        self._hooks = []
        self._by_event = {}
        self._diag = _NullDiag()               # attach 成功后换成真诊断器
        self._thread = None
        self._stop = threading.Event()
        self.lines_in = 0
        self.events_out = 0
        # BUF 行（v0.9.6）：关注名单与哈希段的热同步状态。
        self._buff_names = ()
        self._unit_buffs = False
        self._buff_synced = 0.0

    # ---- 装配 ----------------------------------------------------------
    def host(self):
        """取 WarpHook 的 Host 工厂（插件没装也能直连 warphook 包）。

        两条路径：
        * 启动器主进程：用实际在用的 ``AddonManager`` 实例 —— ``namespaces``
          是实例属性，随手 new 一个拿到的是空注册表；
        * 成就监测子进程：插件系统不在这个进程里跑，直接把 addons/WarpHook
          加进 ``sys.path`` import warphook。共享内存本身是跨进程的，
          warp_host.dll 由谁注入都一样，钩子表本来就只有成就这一个作者。
        """
        from functions.extension.addon.addon_utils import current_manager
        manager = current_manager()
        namespaces = getattr(manager, 'namespaces', None) if manager else None
        if namespaces is not None:
            try:
                return namespaces['warp'].plugin.Host
            except KeyError:
                pass
        return self._host_direct()

    @staticmethod
    def _host_direct():
        """绕过插件系统直连 warphook（子进程路径）。失败返回 None。"""
        import sys as _sys
        try:
            import warphook  # 已可导入（sys.path 里已有）就直接用
        except ImportError:
            try:
                from functions.base.common.path_utils import get_app_root
                root = get_app_root()
            except Exception:  # noqa: BLE001
                root = os.path.dirname(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__)
                )))
            addon_dir = os.path.join(str(root), 'addons', 'WarpHook')
            if not os.path.isdir(addon_dir):
                return None
            if addon_dir not in _sys.path:
                _sys.path.insert(0, addon_dir)
            try:
                import warphook
            except ImportError:
                return None
        return getattr(warphook, 'Host', None)

    def attach(self):
        """挂钩子并把宿主 DLL 注进去。成功返回 True。"""
        factory = self.host()
        if factory is None:
            self._log('[成就] 没找到 WarpHook，成就钩子无处可挂')
            return False
        # buff 关注名单：有 buff 类成就（如"心脏，心脏！"的 eyebuff 条件）
        # 盯着时非空 —— unit 一帧的读法带上 BUF 行的 mask/count 两格。
        try:
            buffs = tuple(BW.watched_buff_names())
        except Exception:                     # noqa: BLE001 —— 规则没加载就当没有
            buffs = ()
        self._buff_names = buffs
        self._unit_buffs = bool(buffs)
        try:
            self._hooks = build_hooks(self.names, self.offsets, buffs=buffs)
        except (KeyError, ValueError) as exc:
            self._log('[成就] 钩子配置有问题：%s' % exc)
            return False
        # 只缓存钩子（event=None，只为读链缓存对象槽）不占事件号，跳过——
        # v0.9.0 真机上 int(None) 把整条成就观测线炸成了「仅日志成就生效」。
        self._by_event = {int(h['event']): h for h in self._hooks
                          if h.get('event') is not None}
        payload = [dict(h) for h in self._hooks]
        for hook in payload:
            hook.pop('name', None)
            hook.pop('kind', None)
            hook['actions'] = 0x08          # HOST_ACT_EVENT：只要事件，不弹窗
        try:
            self._host = factory(addon_name='成就钩子', hooks=payload, texts=[])
        except Exception as exc:              # noqa: BLE001 —— 插件侧任何异常都别炸启动器
            self._log('[成就] 建 Host 失败：%s' % exc)
            return False
        try:
            self._host.push(True)
            # 不能再用共享内存里的 hooked 判断是否已注入：启动器进程可能一直
            # 持有上一局游戏的映射，hooked=1 只是残留状态。上一局关闭后新游戏
            # 启动时会被误判成「已挂钩」而跳过注入，游戏里实际没有 WarpHook。
            # 这里始终起后台线程，由 inject_now 按目标进程真实加载的模块判重。
            threading.Thread(
                target=self._host.inject_now, kwargs={'wait': True},
                daemon=True, name='warphook-inject').start()
        except Exception as exc:              # noqa: BLE001
            self._log('[成就] 注入失败：%s' % exc)
            return False
        self._buff_sync_write()
        self._log('[成就] 已挂 %d 个钩子（WarpHook 引擎）' % len(self._hooks))
        try:
            from warphook import diag          # host() 成功后 warphook 必可导入
            self._diag = diag
            diag.reset()
            diag.config_snapshot(self)
        except ImportError:
            self._diag = _NullDiag()
        return True

    # ---- buff 关注名单的热同步（v0.9.6）--------------------------------
    def _buff_sync_write(self):
        """把当前名单的 fnv1a64 哈希写进共享内存的关注段（0 哨兵收尾）。"""
        host = self._host
        if host is None:
            return
        try:
            hashes = [BW.fnv1a64(name) for name in self._buff_names]
            host.write_buff_watch(hashes)
            if self._buff_names:
                self._log('[成就] buff 关注名单 %d 项已同步：%s'
                          % (len(self._buff_names), '、'.join(self._buff_names)))
        except Exception as exc:              # noqa: BLE001
            self._log('[成就] buff 哈希段写不进去：%s' % exc)

    def _buff_sync(self, force=False):
        """名单变了 → 重写哈希段；开/关状态翻转 → 重挂钩子（读链条数变了）。

        规则引擎可以中途加成就（热加载），C 侧 buff_mask 读法按段里的哈希
        置位 —— 名单一变，掩码位序就变，必须整体重写。每 5 秒查一次，
        查询本身是纯 Python 的排序遍历，成本可忽略。
        只在轮询线程里干活（``running``）：外部手动 pump 的场景（测试、
        一次性排水）不做热同步，免得把调用方装配好的 Host 悄悄换掉。
        """
        if not self.running:
            return
        now = time.time()
        if not force and now - self._buff_synced < 5.0:
            return
        self._buff_synced = now
        try:
            names = tuple(BW.watched_buff_names())
        except Exception:                     # noqa: BLE001
            return
        if names == self._buff_names:
            return
        was = self._unit_buffs
        self._buff_names = names
        self._unit_buffs = bool(names)
        self._buff_sync_write()
        if was != self._unit_buffs and self._host is not None:
            # BUF 两格的有无会改变钩子表指纹，直接重走装配（注入幂等）。
            self._log('[成就] buff 关注名单%s，重挂钩子'
                      % ('启用' if self._unit_buffs else '清空'))
            self.attach()

    # ---- 轮询 ----------------------------------------------------------
    def pump(self):
        """读一批事件，翻译成行喂给规则引擎。返回这轮喂了几行。"""
        if self._host is None:
            return 0
        self._buff_sync()
        try:
            lost_before = self._host.events_lost
            events = self._host.events()
            lost_after = self._host.events_lost
        except Exception as exc:              # noqa: BLE001
            self._log('[成就] 读事件失败：%s' % exc)
            return 0
        if lost_after > lost_before:
            self._diag.dropped(self, lost_after - lost_before)
        fed = 0
        for ev in events:
            hook = self._by_event.get(int(ev.get('id', -1)))
            if hook is None:
                self._diag.event(self, ev, {'method': '?未登记'}, [])
                continue
            self.events_out += 1
            lines = event_lines(hook['kind'], hook['name'], ev,
                                with_buffs=self._unit_buffs)
            self._diag.event(self, ev, hook, lines)
            for line in lines:
                try:
                    self.watch.handle_line(line)
                except Exception as exc:      # noqa: BLE001
                    self._log('[成就] 规则引擎吃不下这一行：%s（%s）' % (line, exc))
                    continue
                fed += 1
                self.lines_in += 1
        self._diag.state(self)
        return fed

    def run(self, duration=None):
        """轮询直到 :meth:`stop`（或 `duration` 秒到）。"""
        deadline = None if duration is None else time.time() + float(duration)
        while not self._stop.is_set():
            self.pump()
            if deadline is not None and time.time() >= deadline:
                break
            self._stop.wait(self.poll_interval)

    def start(self):
        """启动相关操作。"""
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name='warp-source', daemon=True)
        self._thread.start()
        return True

    def stop(self):
        """停止相关操作。"""
        self._stop.set()

    def join(self, timeout=None):
        """join相关处理。"""
        if self._thread:
            self._thread.join(timeout)

    @property
    def running(self):
        """running相关处理。"""
        return bool(self._thread and self._thread.is_alive())

    def stats(self):
        """stats相关处理。"""
        return {
            'hooks': len(self._hooks),
            'events': self.events_out,
            'lines': self.lines_in,
            'lost': int(getattr(self._host, 'events_lost', 0)) if self._host else 0,
            'running': self.running,
        }
