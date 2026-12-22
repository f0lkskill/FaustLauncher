"""WarpHook 的类型桩：只给 IDE 与静态检查看，运行时一行都不会执行。

依赖库把自己全部能力挂在命名空间 ``warp`` 里（``warp.game`` / ``warp.plugin``
/ ``warp.il2cpp`` / ``warp.inject`` / ``warp.shm`` / ``warp.log``），那些成员是
插件运行时才挂上去的，静态分析器看不到 —— 于是 ``_W.game.gacha.on_buy(...)``
在 IDE 里既没有补全也没有参数提示，还得吃一句「Any 的成员不存在」。

这里用 :class:`typing.Protocol` 把「某个命名空间里应该有什么」写清楚，插件
只要在 ``TYPE_CHECKING`` 分支里 import 一下就能拿到真实的补全与类型检查：

    from typing import TYPE_CHECKING, cast

    if TYPE_CHECKING:
        from addons.WarpHook.warp_stub import WarpNamespace

    _NS = ADDON_ARG.get('Namespaces')
    _W = cast("WarpNamespace", _NS.space('warp') if _NS is not None else None)

要点：

* ``TYPE_CHECKING`` 在运行时恒为 ``False``，所以这份文件**永远不会被真正
  import** —— 依赖库没装、插件照样能载入。
* 这里只写类型，不写实现，也不 import 任何依赖库自己的模块，所以不会把
  WarpHook 的运行时对象拖进插件的导入链。
* 插件侧用 ``cast`` 而不是 ``assert``：``cast`` 只影响静态分析，运行时如果
  依赖库真的没装，``_W`` 就是 ``None``，错误会出现在真正调用那一行，位置更准。
"""

from __future__ import annotations

from typing import (Any, Callable, Dict, Iterator, List, Optional, Protocol,
                    Sequence, Tuple, Type)


class GachaBill(Protocol):
    """一次抽卡请求的账单 —— ``warp.game.gacha.bill(host)`` 的返回值。"""

    type_id: int
    """``GachaPayment::get_GachaType()`` 的原值：0 普通 / 1 付费单抽 / 2 不能用狂气 / 3 免费。"""

    type_name: str
    """``type_id`` 的中文名，例如 ``'付费单抽'``。"""

    is_paid: bool
    """是不是付费单抽（``type_id == 1``）。"""

    is_free: bool
    """是不是免费抽（``type_id == 3``）。"""

    gacha_id: int
    payment_id: int


class GachaWatcher(Protocol):
    """``warp.game.gacha.on_buy()`` 返回的观察者，代表一条正在跑的抽卡循环。"""

    @property
    def running(self) -> bool:
        """线程还活着吗。"""
        ...

    def stop(self) -> None:
        """停掉这条循环（幂等）。"""
        ...


class Gacha(Protocol):
    """``warp.game.gacha``：抽卡事件的开箱即用封装。"""

    def hooks(self, allow_paid: bool = True,
              native_popup: bool = False) -> List[Dict[str, Any]]:
        """要登记的钩子表；``allow_paid=True`` 时付费单抽直接放行。

        ``native_popup=True`` 让拦截钩子自带 ``ACT_POPUP``，命中即弹。
        """
        ...

    def bill(self, host: "Host") -> GachaBill:
        """按宿主里探针写下的 ``vars[0]`` 造一张账单。"""
        ...

    def blocked(self, host: "Host") -> int:
        """这个插件的拦截钩子已经真正拦下多少单。"""
        ...

    def on_buy(
        self,
        handler: Callable[[GachaBill], Any],
        allow_paid: bool = True,
        interval: float = 0.25,
        host: Optional["Host"] = None,
    ) -> GachaWatcher:
        """登记钩子、起线程、把「有人下单」回调给 ``handler``。

        宿主只负责钩子 / 线程 / 心跳；弹不弹、弹什么由 ``handler`` 自己用
        ``host.popup()`` 决定。同一个插件重复调用会自动替换旧循环。
        """

        ...

    def watch_native(
        self,
        host: Optional["Host"] = None,
        allow_paid: bool = True,
    ) -> Optional[str]:
        """把「拦 + 弹」整单交给宿主 DLL，不需要 Python 参与。

        台词先用 ``host.configure(texts=[...])`` 预载；启动器退出后 DLL
        仍然照弹。返回推送结果说明，共享内存不可用时为 None。
        """

        ...

    def stop(self, owner: Optional[str] = None) -> None:
        """停掉指定插件的抽卡循环（``owner=None`` 时按当前调用方判断）。"""
        ...

    def stop_all(self) -> None:
        """停掉所有插件的抽卡循环。"""
        ...


class Host(Protocol):
    """``warp.plugin.Host``：一块共享内存 + 一组钩子，代表「本插件在游戏里的宿主」。"""

    def __init__(
        self,
        addon_name: Optional[str] = None,
        hooks: Optional[Sequence[Dict[str, Any]]] = None,
        texts: Optional[Sequence[str]] = None,
        map_name: Optional[str] = None,
        skip_env: Optional[str] = None,
    ) -> None:
        """``addon_name`` 用来区分插件；``map_name``/``skip_env`` 一般不用传
        （映射名由宿主统一管理，传了也会被忽略）。"""
        ...

    def configure(
        self,
        hooks: Optional[Sequence[Dict[str, Any]]] = None,
        texts: Optional[Sequence[str]] = None,
        **kwargs: Any,
    ) -> None:
        """改配置（只在内存里改，``push()`` 之后才生效）。"""
        ...

    def push(self, enabled: bool = True) -> str:
        """把当前配置写进共享内存，返回一句人能看懂的结果，例如 ``'已生效'``。"""
        ...

    def hook(
        self,
        klass: str,
        method: str,
        argc: int = 0,
        block: bool = False,
        actions: Optional[int] = None,
        probe: Optional[Tuple[str, str, int, int]] = None,
        guard: Optional[Tuple[int, int]] = None,
        rewrite: Optional[Tuple[int, int]] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """登记一条钩子（``probe``/``guard`` 用来读参数、按参数放行）。

        ``rewrite=(参数序号, 槽号)``：命中时把第 N 个参数换成对象槽里的指针，
        再照常调原函数 —— 让游戏自己用我们准备的曲名 / 目标，插件不必去调
        游戏方法。
        """
        ...

    def clear_hooks(self) -> None:
        """清空本插件登记的钩子。"""
        ...

    def hooks(self) -> List[Dict[str, Any]]:
        """本插件当前登记的钩子副本。"""
        ...

    def bind_owner(self, owner: str) -> None:
        """把当前线程标记为指定插件，供后台线程区分归属。"""
        ...

    def overlay_apply(
        self,
        panels: Sequence[Dict[str, Any]],
        owner: Optional[str] = None,
    ) -> bool:
        """按 owner 合并写入本插件的全部分页，保留其他插件的分页。"""
        ...

    def overlay_register(
        self,
        panel: Dict[str, Any],
        owner: Optional[str] = None,
    ) -> bool:
        """增量注册或替换本插件的一个分页，保留本插件其他分页。"""
        ...

    def overlay_update(
        self,
        panel_id: int,
        rows: Optional[Sequence[Dict[str, Any]]] = None,
        owner: Optional[str] = None,
        **changes: Any,
    ) -> bool:
        """更新本插件某个分页的行或几何字段。"""
        ...

    def overlay_unregister(
        self,
        panel_id: int,
        owner: Optional[str] = None,
    ) -> bool:
        """移除本插件的一个分页。"""
        ...

    def overlay_find_panels(
        self,
        owner: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """读取声明区的分页列表，可按 owner 过滤。"""
        ...

    def overlay_clear(self, owner: Optional[str] = None) -> bool:
        """只清理本插件的分页，不影响其他插件。"""
        ...

    def overlay_poll_event(
        self,
        owner: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """读取并确认归属本插件的控件事件；panel 为插件内原始 id。"""
        ...

    def hits(self, method: Optional[str] = None, blocked: bool = False,
             owner: Optional[str] = None) -> int:
        """本插件钩子被调用的次数；``blocked=True`` 只数「真的拦下来」的次数。"""
        ...

    def events(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """读取最近钩子事件。

        每条事件包含 ``id/a/b/c/d/...``；``limit`` 只截取最近 N 条。
        事件由钩子配置的 ``event=`` 产生，不会自动清空游戏状态。
        """
        ...

    def call(
        self,
        method: str,
        slot: Optional[int] = None,
        args: Sequence[Any] = (),
        ret: str = "int32",
        out_slot: int = -1,
        *,
        via: str = "direct",
        main: bool = False,
        timeout: float = 2.0,
        **kwargs: Any,
    ) -> Any:
        """调用 il2cpp 方法；``slot`` 是 this 对象槽，``('slot', n)`` 可传对象参数。

        ``ret='ref'`` 时返回 out_slot；``main=True`` 投递到游戏主线程。
        普通调用在 worker 线程执行，避免卡 Unity UI。
        """
        ...

    def read(
        self,
        slot: int,
        chain: Sequence[Dict[str, Any]],
        kind: str = "int",
        timeout: float = 2.0,
        default: Any = None,
        detail: bool = False,
    ) -> Any:
        """从对象槽出发按链读一个值；跨进程安全，走 DLL 代读。"""
        ...

    def write_int(self, slot: int, offset: int, value: int,
                  timeout: float = 2.0) -> str:
        """写对象 int 字段。"""
        ...

    def write_list_int(self, slot: int, index: int, value: int,
                       timeout: float = 2.0) -> str:
        """写 ``List<int>`` 元素。"""
        ...

    def static_get(self, name: str, out_slot: int,
                   timeout: float = 2.0) -> str:
        """读取静态引用字段，把值放进 ``out_slot``。

        ``name`` 的格式为 ``"类名::字段名"``；字段可以声明在基类。
        """
        ...

    def static_set(self, name: str, value: bool,
                   timeout: float = 2.0) -> str:
        """写入静态 ``bool`` 字段。

        ``name`` 的格式为 ``"类名::字段名"``；宿主会先初始化字段声明类。
        """
        ...

    def static_set_int(self, name: str, value: int,
                       timeout: float = 2.0) -> str:
        """写入静态 ``int32`` 字段。

        ``name`` 形如 ``"LimtoEntranceDials::UnlockCode"``；DLL 会找声明类、
        初始化后写 4 字节整数。不要拿 ``static_set`` 代替，它只写 bool。
        """
        ...

    def static_set_ref(self, name: str, value_slot: int,
                       timeout: float = 2.0) -> str:
        """把一个对象槽里的引用写入静态字段。"""
        ...

    def load_field(self, slot: int, offsets: Sequence[Any], out_slot: int,
                   timeout: float = 2.0) -> str:
        """沿对象引用字段链读取最终对象并写入 ``out_slot``。

        ``offsets`` 是 1..16 个整数或十六进制字符串偏移，每一步都读取对象
        引用字段。最终对象会挂强 GC 句柄。
        """
        ...

    def list_item(self, slot: int, index: int, out_slot: int,
                  timeout: float = 2.0) -> str:
        """读取 ``List<T>`` 的引用元素并放进 ``out_slot``。"""
        ...

    def set_list_item(self, list_slot: int, index: int, value_slot: int,
                      timeout: float = 2.0) -> str:
        """把 ``value_slot`` 的对象引用写到 ``List<T>`` 指定下标。"""
        ...

    def list_insert(self, list_slot: int, index: int, value_slot: int,
                    timeout: float = 2.0) -> str:
        """在 ``List<T>`` 指定下标插入引用；要求底层数组已有空容量。"""
        ...

    def list_append(self, list_slot: int, value_slot: int,
                    timeout: float = 2.0) -> str:
        """把引用追加到 ``List<T>``；容量不足时自动分配同类型托管数组。"""
        ...

    def beat(self) -> bool:
        """保留接口；v29 起不再写心跳。"""
        ...

    def poll(self) -> Dict[str, Any]:
        """读一次完整状态。"""
        ...

    def status(self, owner: Optional[str] = None) -> Dict[str, Any]:
        """状态字典（``ready``/``hooked``/``status_text``/``last_error`` 等）。"""
        ...

    def popup(self, text: str, timeout: float = 2.0) -> str:
        """让游戏弹一个原版系统弹窗，正文是 ``text``。返回 ``'已执行'`` 之类的结果。"""
        ...

    def kill_game(self, timeout: float = 2.0) -> str:
        """让游戏进程立即退出。"""
        ...

    def set_enabled(self, enabled: bool = True) -> bool:
        """开 / 关这组钩子（关掉后钩子还在，只是不动作）。"""
        ...

    def block(self) -> Any:
        """共享内存视图（``cfg`` / ``vars`` / ``hooks`` / ``texts``）。"""
        ...

    def read_mapped(self) -> int:
        """宿主已经绑定好的 il2cpp 导出名数量（排错用）。"""
        ...

    def inject_now(self, wait: bool = False, stop_event: Any = None) -> bool:
        """等待 GameAssembly 后，按 WarpHook 全局注入延时注入当前游戏。"""
        ...

    def close(self) -> None:
        """关掉映射视图，不碰线程。"""
        ...


class Service(Protocol):
    """``warp.plugin.Service``：插件的运行骨架（等游戏 / 注入 / 心跳 / 播报 / 托盘 / 卸载）。"""

    def __init__(
        self,
        *,
        addon_name: Optional[str] = None,
        name: Optional[str] = None,
        sync: Optional[Callable[[], Any]] = None,
        auto: Optional[Callable[[], bool]] = None,
        menu: Sequence[Tuple[str, Callable[[], Any]]] = (),
        interval: float = 0.25,
        host: Any = None,
        shared: bool = True,
    ) -> None:
        """``addon_name`` 用来区分不同插件；``sync`` 负责把设置推给游戏；
        ``auto()`` 决定游戏启动时要不要自动注入；``menu`` 是要挂到托盘上的项；
        ``host`` 可以是共享宿主 ``Host``，也可以是自带 DLL 的 ``Runtime``；
        ``shared=False`` 时按 ``runtime`` 自己的 ``hooked`` 判断是否已注入。"""
        ...

    def host(self) -> Host:
        """本插件的宿主（惰性创建）。"""
        ...

    def sync(self) -> Any:
        """调插件的 ``sync`` 回调，把最新设置推给游戏。"""
        ...

    def start(self) -> None:
        """起后台线程：等游戏 → 注入 → 心跳 → 状态播报。"""
        ...

    def stop(self) -> None:
        """停掉后台线程、抽卡循环、映射视图。"""
        ...

    def inject_now(self, wait: bool = False) -> bool:
        """提交后台注入请求；实际注入前会应用 WarpHook 全局延时。"""
        ...

    def on_hit(
        self,
        callback: Callable[[Host], Any],
        *,
        method: Optional[str] = None,
        once: bool = False,
        delay: float = 0.0,
        thread: bool = True,
    ) -> "Service":
        """钩子命中时调 ``callback(host)``。

        宿主只记命中次数，做什么由回调自己写（``host.popup(...)`` /
        ``host.kill_game()``）；``delay`` 是命中后再等多久（秒），
        ``thread=True`` 时回调跑在独立线程里，``time.sleep`` 不影响心跳。
        """
        ...

    def set_enabled(self, enabled: bool = True) -> bool:
        """开 / 关本插件在游戏里的钩子。"""
        ...

    def status(self) -> Dict[str, Any]:
        """读一次状态。"""
        ...

    @classmethod
    def stop_all(cls) -> None:
        """停掉所有已注册的 Service。"""
        ...


class Plugin(Protocol):
    """``warp.plugin``：宿主与运行骨架。"""

    Host: Type[Host]
    Service: Type[Service]
    Runtime: Any
    """``warp.plugin.Runtime``：老式「一个插件一个 Runtime」封装（新插件用 Service）。"""
    host_alive: Callable[[Any], bool]

    # 钩子动作位（``extern``/``guard`` 参数）与宿主容量常量
    ACT_POPUP: int
    ACT_PANEL: int
    ACT_KILL: int
    HF_BLOCK: int
    HF_ONCE: int

    HOST_MAX_HOOKS: int
    HOST_MAX_TEXTS: int
    HOST_DLL_NAME: str
    HOST_STATUS_TEXT: Dict[int, str]
    HOST_MAP_BYTES: int
    HOST_HEADER_SIZE: int
    HOST_HOOK_SIZE: int
    HOST_TEXT_SIZE: int
    HOST_HOOK_OFFSET: int
    HOST_TEXTS_OFFSET: int
    HOST_EXPORTS_OFFSET: int
    HOST_VAR_COUNT: int

    # 命令通道
    HOST_CMD_TEXT_LEN: int
    CMD_NONE: int
    CMD_POPUP: int
    CMD_KILL: int


class IL2Cpp(Protocol):
    """``warp.il2cpp``：il2cpp 导出名解析。"""

    def resolve(self, refresh: bool = False) -> Dict[str, str]:
        """``{'domain_get': '混淆后的导出名', ...}``。"""
        ...

    def names_table(self) -> List[str]:
        """内置的基准导出名清单。"""
        ...


class Inject(Protocol):
    """``warp.inject``：找进程、等模块、注入 DLL。"""

    def find_pid(self, process: str = ...) -> Optional[int]: ...

    def has_gameassembly(self, pid: int, module: str = ...) -> bool: ...

    def wait_for_game(self, timeout: float = ..., stop_event: Any = ...) -> Optional[int]: ...

    def wait_for_gameassembly(self, pid: int, timeout: float = ..., stop_event: Any = ...) -> bool: ...

    def inject(self, pid: int, dll_path: str) -> bool: ...


class Shm(Protocol):
    """``warp.shm``：共享内存。"""

    def open(self, name: str, size: int, struct_cls: Any, **kwargs: Any) -> Any: ...


class Log(Protocol):
    """``warp.log``：写日志。"""

    def write(self, message: str, prefix: str = ...) -> None: ...
    def debug(self, message: str, prefix: str = ..., tag: str = ...) -> None: ...
    def is_debug_enabled(self) -> bool: ...


class WarpNamespace(Protocol):
    """``warp`` 这个顶级命名空间的全部成员。

    插件里这样拿到它::

        _W = cast("WarpNamespace", _NS.space('warp') if _NS is not None else None)
        _W.game.gacha.on_buy(handle_gacha, allow_paid=True)
    """

    name: str
    game: Game
    """``warp.game``：游戏概念层（目前有 ``gacha``）。"""

    plugin: Plugin
    il2cpp: IL2Cpp
    inject: Inject
    shm: Shm
    log: Log


class Buff(Protocol):
    """``Unit.buffs[i]``：一个 buff 的门面。

    层数/次数走命令通道代读；``name`` 是 UTF-16 原文，走一次跨进程读
    （拿不到读句柄时为 ``None``）。
    """

    index: int
    key: str | None
    """**英文 ID**（插件判断用），如 ``"Breath"``/``"Combustion"``。"""

    name: str | None
    """buff 名字原文（给人看），如 ``"呼吸法"``。"""

    icon: str | None
    """图标资源 ID，如 ``"UnlockBuff_3"``。"""

    type_id: int | None
    """``BUFF_UNIQUE_KEYWORD`` 枚举值。"""

    stack: int | None
    """强度/层数（界面上那个大数字）。"""

    turn: int | None
    """剩余次数/回合。"""

    max_stack: int | None
    max_turn: int | None
    stack_ratio: float | None

    def has(self, key) -> bool:
        """按英文 ID 或中文名判断是不是这个 buff。"""
        ...

    def raw(self) -> dict:
        """``{'index','key','name','icon','type_id','stack','turn','max_stack','max_turn'}``。"""
        ...


class Unit(Protocol):
    """``warp.game.access(host).get_obj(id=1)``：一个战场单位。

    每个属性访问都是一次 DLL 代读往返（约 20–40 ms），循环里别读太多次；
    要「变化的一瞬间」请用钩子，不要轮询。
    """

    index: int
    """在这本字典里的序号（不是战斗编号）。"""

    id: int
    """战斗内编号（1/2/3…）。"""

    identity: int
    """人格 ID（角色静态 id，浮士德 = 101xx）。原字段 ``_originID``。"""

    hp: int
    max_hp: int
    sp: int
    """理智（SP），负数表示恐慌计数。"""

    speed: float
    alive: bool
    is_dead: bool
    is_panic: bool
    """恐慌（理智归零后的失控）。"""
    is_break: bool
    """混乱/崩溃。"""
    is_low_morale: bool
    hp_ratio: float

    buffs: list[Buff]
    """身上全部 buff。"""

    def buff(self, key, default=None) -> Buff | None:
        """按序号（``0``）、英文 ID（``"Breath"``）或中文名（``"呼吸法"``）找一个 buff。"""
        ...

    def has_buff(self, key) -> bool:
        """身上有没有某个 buff。"""
        ...

    def get_pro(self, key: str, default=None):
        """通用取值：``"origin_id"`` / ``"_hp"`` / ``"CharacterState._maxHp"``。"""
        ...

    def props(self, timeout: float = 1.0) -> dict:
        """全部字段（62 个，摸底用，慢）。"""
        ...

    def read(self, *chain, kind: str = "int", default=None, timeout: float = 2.0):
        """底层：从这个对象出发自己拼读链。"""
        ...


class Access(Protocol):
    """``warp.game.access(host)``：场景访问器。"""

    def manager(self, timeout: float = 3.0, force: bool = False) -> int | None:
        """返回 ``BattleObjectManager`` 指针。

        对象槽为空时经 ``SingletonBehaviorCollector`` 的静态访问器获取。
        ``force=True`` 会忽略缓存并重新获取。
        """
        ...

    def units(self, limit: int | None = None) -> list[Unit]:
        """按战斗内字典顺序返回全部单位。

        ``limit`` 只截断数量，不改变 index；每个属性访问仍是一次 DLL
        代读往返，循环里不要反复读。
        """
        ...

    def get_obj(self, id: int | None = None,
                index: int | None = None) -> Unit | None:
        """按战斗内编号 ``id`` 或字典序号 ``index`` 取单位。

        两者都给时优先 ``index``；找不到返回 ``None``。``id`` 是
        ``BattleUnit_M_instanceID``，不是人格/敌人静态 id。
        """
        ...

    def count(self) -> int:
        """当前战斗对象字典里的单位数量。"""
        ...

    def scene(self) -> dict:
        """读取场景信息。

        返回 ``{'scene','time_scale','scene_entries'}``；``scene`` 是
        ``SCENE_STATE`` 枚举值，等待/主界面时不保证有战斗单位。
        """
        ...

    def close(self) -> None:
        """关闭跨进程读句柄；``units``/``get_obj`` 内部会按需重建。"""
        ...


class Live(Protocol):
    """``game.live()`` 返回的插件侧实时门面。"""

    owner: str
    """当前插件/调用者名字，用于隔离回调和钩子归属。"""

    def host(self) -> "Host":
        """返回当前 Live 使用的 ``Host`` 通信通道。"""
        ...

    def start(self, *args, **kwargs) -> "Live":
        """启动后台回合/场景观察线程，返回自身。"""
        ...

    def close(self) -> None:
        """停止后台线程并释放回调。"""
        ...

    def battle(self, timeout: float = 3.0) -> "Battle | None":
        """返回当前战斗快照；未开战为 ``None``。"""
        ...


class Battle(Protocol):
    """``game.battle()`` / ``game.on_round_start(...)`` 传入的战斗快照。

    ``units`` 是实时 ``Unit`` 列表；属性读取仍会走 DLL 代读。遍历可以直接
    写 ``for unit in battle.units``，``battle`` 本身也支持迭代和 ``len``。
    """

    scene: int
    """当前 ``SCENE_STATE`` 枚举值。"""

    scene_name: str
    """场景枚举对应的可读名称。"""

    units: List[Unit]
    """战场全部单位（玩家、敌人、支援按游戏顺序）。"""

    count: int
    """``len(units)``。"""

    alive: List[Unit]
    """当前未死亡的单位。"""

    def by_identity(self, identity: int) -> Unit | None:
        """按人格/角色 ID（如浮士德 ``10115``）找单位。"""
        ...

    def ally(self, identity: int) -> Unit | None:
        """``by_identity`` 的别名。"""
        ...

    def by_id(self, instance_id: int) -> Unit | None:
        """按战斗内实例编号（``1``/``2``…）找单位。"""
        ...

    def __len__(self) -> int:
        """返回单位数量。"""
        ...

    def __iter__(self) -> Iterator[Unit]:
        """遍历 ``units``。"""
        ...


class Game(Protocol):
    """``warp.game``：游戏概念层。"""

    gacha: Gacha
    Live: Type[Live]
    Battle: Type[Battle]
    GACHA_TYPE_NAMES: Dict[int, str]

    def live(self, owner=None, host=None) -> Live:
        """返回当前插件的 ``Live`` 门面。

        ``owner`` 用于隔离不同插件的回调/钩子归属，``host`` 可复用已有
        Host；不传时会按调用者自动创建。返回对象提供 ``host()``、回合/
        场景回调、敌人队列等实时接口，具体成员见 ``warphook.live.Live``。
        """
        ...

    def access(self, host=None, slot=None) -> Access:
        """场景对象访问器（0.9.9 起）。"""
        ...

    def wait_ready(self, wait_timeout: float = 120.0) -> bool:
        """等游戏/宿主就绪；返回是否就绪（v0.9.63 起）。"""
        ...

    def set_unit_faction(self, unit=None, faction: str = "enemy", push: bool = True) -> dict:
        """在判定层把某个单位当成敌方（0.9.56 起）。

        ``unit`` 可为 ``Unit`` / 战斗编号 / ``None``（场上第二个单位）；
        只影响 IsOpponent、可攻击目标列表，单位自身的行动逻辑不变。
        """
        ...

    def clear_unit_faction(self, push: bool = True) -> dict:
        """撤掉 ``set_unit_faction`` 装的钩子。"""
        ...

    def create_enemy(self, enemy_id: int, level: int = -1, sync_level: int = -1,
                     wave_index: int = 0, first_turn_speed: int = 0,
                     position: str = "main", immediate: bool = False,
                     main: bool = True, timeout: float = 3.0) -> dict:
        """在游戏主线程构造敌人/异想体（v0.9.58 起）。

        ``enemy_id`` 是 ``EnemyStaticData`` / ``AbnormalityStaticData`` 的编号；
        默认 ``main=True`` 走 ``EnqueueCreateUnit`` +
        ``ForceCreateUnitsInQueue(ON_START_WAVE)``，创建时跑 ``PickSkills``。
        ``immediate=True`` 主线程直接 ``CreateEnemyInStage`` 并补 ``PickSkills``。
        ``main=False`` 回退到旧的 worker 队列路径（不保证 PickSkills）。

        ``level`` / ``sync_level`` 不要留 -1：Abnormality 会缺技能。用当前
        关卡正常敌人的等级（例如 ``level=47, sync_level=4``）。
        """
        ...

    def watch_enemy_spawn(self, push: bool = True) -> dict:
        """只读观察 ``CreateEnemyUnit`` / ``CreateEnemyInStage``。

        事件号为 31/32，用 ``host.events()`` 读；unit 事件 a/b/c =
        id/level/syncLevel，stage 事件 a/b/c/d =
        GenerationData.id/level/syncLevel/faction。
        """
        ...

    def hook_enemy_spawn(self, enemy_id: int, push: bool = True) -> dict:
        """观察并改写普通敌人生成 id（``CreateEnemyUnit`` 的第 1 个参数）。

        Abnormality 若走 ``CreateEnemyInStage``，这个改写不会生效，先用
        ``watch_enemy_spawn`` 看事件再决定。
        """
        ...

    def clear_enemy_spawn(self, push: bool = True) -> dict:
        """撤掉敌人生成观察/改写钩子。"""
        ...

    def watch_take_hp_damage(self, push: bool = True) -> dict:
        """只读观察 ``BattleUnitModel::OnTryTakeHpDamage``（最小验证）。

        事件号 34，用 ``host.events()`` 读：a=受伤单位 instance id /
        b=finalDamage / c=hpDamage / d=dmgSrcType / e=actionOrNull /
        f=attackerOrNull / g=timing。用来确认绝对 HP 伤害是否经过这个通知点；
        若没命中，再考虑扩 13 参 thunk 挂 ``TakeAbsHpDamage`` 本体。
        """
        ...

    def clear_take_hp_damage(self, push: bool = True) -> dict:
        """撤掉 ``watch_take_hp_damage`` 装的观察钩。"""
        ...

    def replace_abnormality_part(self, target_part_id: int, source_ids=None,
                                 timeout: float = 3.0) -> dict:
        """把目标 Abnormality 的 part 静态数据换成 ``target_part_id``。

        直接改 ``AbnormalityStaticData.abnormalityPartList`` 的 List 元素，
        下一次游戏正常生成敌人时生效。``source_ids`` 默认嫉妒罪种
        1110..1115。
        """
        ...

    def set_abnormality_personality(self, personality_id: int,
                                    source_ids=None, push: bool = True,
                                    timeout: float = 3.0) -> dict:
        """把目标 Abnormality 的 ``overridePersonalityId`` 设成人格 id。

        直接写 ``AbnormalityStaticData.overridePersonalityId``（0x1B0），
        下一次游戏正常生成敌人时按这个人格加载技能/内容。同时装
        ``BattleUnitModel_Abnormality.IsSinSlotLogicSameAsPlayer`` 钩子
        （BLOCK + ret_const=0），禁止 override 后每回合加槽。
        返回 ``changed/failed/hook/pushed`` 调试信息。
        """
        ...

    def start(self, *args, **kwargs) -> Any:
        """启动 Live 后台线程（回合/场景观察等）；返回 Live 或状态。"""
        ...

    def status(self, *args, **kwargs) -> Any:
        """读取 Live/宿主运行状态。"""
        ...

    def describe(self, *args, **kwargs) -> Any:
        """返回当前场景与战斗的可读摘要。"""
        ...

    def popup(self, *args, **kwargs) -> Any:
        """调用游戏原生弹窗。"""
        ...

    def scene(self, *args, **kwargs) -> Any:
        """返回当前场景信息；等价于 ``live().scene()``。"""
        ...

    def battle(self, timeout: float = 3.0) -> Battle | None:
        """返回当前战斗快照；未开战或 manager 未就绪时返回 ``None``。"""
        ...

    def units(self, limit: int | None = None) -> List[Unit]:
        """返回当前战场单位列表。"""
        ...

    def count(self) -> int:
        """返回当前战场单位数量。"""
        ...

    def unit(self, *args, **kwargs) -> Unit | None:
        """按编号/序号取当前战场单位。"""
        ...

    def player(self, *args, **kwargs) -> Any:
        """返回玩家侧队伍/单位信息。"""
        ...

    def on_round_start(self, callback, *args, **kwargs) -> Any:
        """注册回合开始回调；返回可取消句柄。"""
        ...

    def on_scene_changed(self, callback, *args, **kwargs) -> Any:
        """注册场景切换回调。"""
        ...

    def on_battle_start(self, callback, *args, **kwargs) -> Any:
        """注册战斗开始回调。"""
        ...

    def on_battle_end(self, callback, *args, **kwargs) -> Any:
        """注册战斗结束回调。"""
        ...

    def close(self) -> None:
        """关闭当前 Live 后台线程/回调。"""
        ...

    SCENES: Dict[str, int]
    """``SCENE_STATE`` 名字到枚举值的映射。"""

    def bgm(self, name, bank=None, stop_current=True, wait=True,
            *args, **kwargs) -> Any:
        """播放 BGM；``name`` 可带 bank 或使用 ``bank=``。"""
        ...

    def bgm_stop(self, restore=True, timeout: float = 2.0) -> Any:
        """停止当前 BGM，必要时恢复游戏默认曲。"""
        ...

    def bgm_playing(self, timeout: float = 2.0) -> Any:
        """查询当前是否有 BGM 在播放。"""
        ...

    def bgm_index(self, timeout: float = 2.0) -> Any:
        """查询当前 BGM 索引。"""
        ...

    def bgm_hook(self, name, method: str = "StartAddBGM",
                 push: bool = True) -> Any:
        """监听游戏自己的 BGM 起播，并替换成 ``name``。"""
        ...

    def bgm_unhook(self, push: bool = True) -> Any:
        """撤掉 ``bgm_hook``。"""
        ...

    def bgm_lock_install(self) -> Any:
        """安装 BGM 守卫钩子，避免回合切换把 BGM 抢回去。"""
        ...

    def bgm_lock(self, allow) -> Any:
        """``allow=True`` 允许游戏换 BGM，``False`` 锁住当前 BGM。"""
        ...

    def bgm_lock_status(self) -> Any:
        """返回 BGM 守卫安装/锁定状态。"""
        ...

    def inject(self, *args, **kwargs) -> Any:
        """启动/注入游戏进程（由 Live 封装）。"""
        ...

    def stage_clone(self, source_id: int, strip_story: bool = True,
                    timeout: float = 3.0) -> dict:
        """克隆一个可直接进战斗的 ``StageStaticData``（对象槽 30）。

        浅拷贝；``strip_story=True`` 时把 ``story`` / ``eventScriptName``
        置空。``waveList`` 等引用仍与源关卡共享。
        """
        ...

    def stage_add(self, source_id: int, new_id: int, enemy_ids=None,
                  level: int = -1, sync_level: int = 1, count: int = -1,
                  stage_level: int = -1, recommended_level: int = -1,
                  strip_story: bool = True, clear_scripts: bool = True,
                  replace: bool = False, deep: bool = True,
                  timeout: float = 3.0) -> dict:
        """克隆源关卡并用新 id 追加/替换到关卡表。

        ``deep=True`` 时复制 ``waveList``、每个 ``Wave``、四类敌人列表、
        每个 ``EnemyData``、脚本列表和 ``story``，不会污染源关卡。
        ``replace=True`` 会替换已经存在的 ``new_id`` 元素而不是追加；
        ``enemy_ids`` 可传单个 id 或列表，``sync_level`` 会影响技能强度。
        返回 ``ok/slot/list_slot/list_index/added|replaced/wave``。
        """
        ...

    def chapter_add_top(self, source_node_id: int = 910803,
                        new_node_id: int = 910804,
                        stage_id: int = 990001,
                        new_subchapter_id: int = 9910,
                        timeout: float = 3.0) -> dict:
        """在章节 UI 表新增一个 ``STAGE_NODE`` 条目。

        从 ``source_node_id`` 复制 ``SubchapterUIDataInPart``、relatedData、
        uiConfig 和 Walpu3 的 ``StageNodeInfo``；使用临时 subchapter id
        绕过 UI 去重。返回 ``node_id/target_subchapter_id`` 等实际值。
        """
        ...

    def stage_link_node(self, source_node_id: int = 910803,
                        stage_id: int = 990001,
                        timeout: float = 3.0) -> dict:
        """复用原节点：把它的 ``stageId`` 指向自定义关卡。

        不新增节点、不改 UI 列表，章节位置和服务器语义都沿用原节点。
        """
        ...

    def custom_stage_exit_settle(self, custom_stage_id: int,
                                 source_stage_id: int,
                                 timeout: float = 3.0) -> dict:
        """block ``ExitStoryBattleCommand.Request``，伪造成功响应包并调 callback。"""
        ...

    def custom_stage_server_guard(self, custom_stage_id: int,
                                  source_stage_id: int,
                                  custom_node_id: int | None = None,
                                  source_node_id: int | None = None,
                                  custom_subchapter_id: int | None = None,
                                  source_subchapter_id: int | None = None,
                                  push: bool = True,
                                  timeout: float = 3.0) -> dict:
        """把自定义入口/退出的服务器字段改写成素材值。

        覆盖 ``ReqPacket_EnterStageBattle`` / ``ReqPacket_ExitStageBattle``
        构造和 ``HttpEnter/ExitStageBattleCommand`` 参数；只在字段/参数等于
        自定义值时才改，其他关卡不受影响。
        """
        ...

    def stage_bind(self, source_id: int, slot: int = 30,
                   timeout: float = 3.0) -> dict:
        """把槽内 ``StageStaticData`` 绑定回关卡表同 id 元素。"""
        ...

    def stage_use(self, source_id: int, strip_story: bool = True,
                  timeout: float = 3.0) -> dict:
        """克隆并绑定源关卡，供现有章节/关卡 UI 点击进入。"""
        ...

    def stage_strip_story(self, slot: int = 30,
                          timeout: float = 3.0) -> dict:
        """清空槽内 ``StageStaticData`` 的剧情/事件脚本字段。"""
        ...

    def clear_abnormality_personality(self, source_ids=None,
                                      push: bool = True,
                                      timeout: float = 3.0) -> dict:
        """恢复 ``overridePersonalityId=0`` 并撤掉强制槽逻辑钩子。"""
        ...

    def remove_enemy(self, instance_id: int, faction: str = "enemy",
                     wave_index: int = 0, timeout: float = 3.0) -> dict:
        """把一个单位放进游戏原生的移除队列（下一回合/生成时机生效）。

        ``instance_id`` 就是 ``Unit.id``；只改队列、不销毁 View，worker 安全。
        """
        ...

    def remove_enemies(self, instance_ids, faction: str = "enemy",
                       wave_index: int = 0, timeout: float = 3.0) -> dict:
        """批量单位放进移除队列。返回 ``{'ok','queued','failed','faction'}``。"""
        ...

    def clear_enemies(self, keep=(), faction: str = "enemy",
                      wave_index: int = 0, include_assistance: bool = False,
                      timeout: float = 3.0) -> dict:
        """清空指定阵营，保留 ``keep`` 里的 InstanceID / ``Unit``。

        先用 ``GetModelList`` 拿阵营列表，再逐个 ``EnqueueRemoveUnitInstanceID``；
        不会直接销毁 View。返回 ``{'ok','queued','kept','failed','faction'}``。
        """
        ...
