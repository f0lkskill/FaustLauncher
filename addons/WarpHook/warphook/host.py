"""warp.plugin.Host：一块共享映射的配置端。

插件用它登记「哪个类的哪个方法要被钩住」以及「钩住之后可能说什么」，
全部写进 warp_host.dll 认得的那块内存；DLL 侧只负责按表装配。
"""

import ctypes
import functools
import struct
import threading
import os, sys, time

# Every Host facade writes the same single-slot mailbox. Protect the entire
# transaction, including read-chain preparation and result decoding, not only
# sequence publication. RLock permits call/read -> _command nesting.
_COMMAND_LOCK = threading.RLock()
# 外绘声明区由多个插件线程共享，读改写合并与事件确认必须串行化。
_OVERLAY_LOCK = threading.RLock()


def _command_transaction(fn):
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with _COMMAND_LOCK:
            return fn(*args, **kwargs)
    return locked


from . import env
from .base import (
    SharedMap,
    read_chain,
    _valid_snapshot,
    ensure_exports,
    export_mapped,
    find_game_pid,
    has_gameassembly,
    inject_dll,
    loaded_modules,
    log,
    debug_log,
    names_table,
    resolve_exports,
    shm_open,
    wait_for_game,
    wait_for_gameassembly,
    wait_for_injection_delay,
    _tick32,
    GAME_PROCESS,
    GAME_DLL_NAME,
    WAIT_GAME_TIMEOUT,
    WAIT_DLL_TIMEOUT,
    FILE_MAP_ALL_ACCESS,
)

HOST_MAGIC = 0x54534857           # "WHST"
HOST_VERSION = 30                  # v30：外绘声明区追加 owner/local_id 归属表，
                                   # 支持多插件增量注册与按面板路由事件。
                                   # v29：移除 standalone/心跳判定；host_pid 写入原 reserved0 槽。
                                   # v28：通用实例字段按类名+字段名解析。
                                   # v23：文案池 256→384 槽，主/辅段各 192 槽。
                                   # v22：钩子支持 self 字段条件改写和 arg2/3/4
                                   # 整数参数改写。
                                   # v18：新增 WRITE_INT（13），写对象字段 int。
                                   # v17：新增 WRITE_LIST（12），写 List<int> 元素。
                                   # v16：新增主线程 CALL_MAIN（11）。
                                   # v15：hook+284 pad→ret_const，flags 加 GUARD_NEG。
                                   # v14：尾部追加 thread_detach 导出名，旧偏移不变。
                                   # v13：文案槽 128→512 字节。128 字节按 UTF-8 硬切会
                                   # 切在汉字中间，还会把 <color=…> 这类富文本标签切
                                   # 成半截 —— 游戏用 TMP 渲染，半个标签会把后面整段
                                   # 吞掉，表现为「弹窗出来了但一个字都没有」；
                                   # v12：钩子表 32→128（辅段只剩 5 槽，换曲锁自己
                                   # 就占 4 条，后面的插件整条被丢弃）；
                                   # v11：导出表 22→24（静态字段读）+ CMD_STATIC；
                                   # v10：LIST 诊断命令；v9：CALL 的 out 参数缓冲
                                  # （v8：钩子参数改写；v7：代读读链；v6：字典容器步）
# v5：尾部追加 buff 关注哈希表段（BUF 行）。
# v4：钩子表 16→32（成就 25 条 + NoGacha 2 条装不下 16 槽）
HOST_MAP_DEFAULT = "Local\\WarpHost_Default"
HOST_MAP_ENV = "WARP_HOST_MAP"
HOST_DLL_NAME = "warp_host.dll"
#: 版本化 DLL 前缀。发布包里的文件名是 ``WarpHost_<addon_info.version>.dll``，
#: 每次更新换一个新文件名：游戏里已加载的旧 DLL 仍然锁着旧文件，但新版本
#: 可以正常落盘，下次启动游戏时注入新文件。旧文件在注入前清理。
#: ``WarpHook_V`` 是 1.0.1 之前的过渡命名，只用于识别仍在游戏里的旧版。
HOST_DLL_PREFIX = "WarpHost_"
HOST_DLL_LEGACY_PREFIXES = ("WarpHook_V",)
HOST_DLL_SUFFIX = ".dll"
# 整个 WarpHook 只有一个日志文件（DLL 与 Python 共用），见 warphook/diag.py。
LOG_FILE_NAME = "warp.log"

HOST_MAX_HOOKS = 128
HOST_MAX_TEXTS = 384
HOST_TEXT_LEN = 512
HOST_KLASS_LEN = 48
HOST_METHOD_LEN = 48
HOST_LOG_LEN = 48
HOST_EXPORT_COUNT = 34
HOST_NAME_MAX = 64
HOST_VAR_COUNT = 8
HOST_CMD_TEXT_LEN = 256

# 「让路」窗口：弹窗这类必须成功的命令在等通道时，把窗口抬高几秒，
# 让 live 轮询这类高频读命令先别抢。整个进程共用一份（多个 Host 对象
# 连的是同一块映射，所以不能用实例字段）。
_QUIET = {"until": 0.0}


def command_quiet():
    """现在是否该把命令通道让出来（有弹窗在等）。"""
    return time.monotonic() < _QUIET["until"]


def request_quiet(seconds):
    """公告「接下来 N 秒别抢命令通道」。"""
    _QUIET["until"] = max(_QUIET["until"], time.monotonic() + float(seconds))


# 命令类型：py 一行调用 → 游戏主线程执行
CMD_NONE = 0
CMD_POPUP = 1     # 弹原版系统弹窗
CMD_KILL = 2      # 结束游戏进程
CMD_MAKE = 3      # 构造对象（object_new + .ctor）→ 对象槽
CMD_CALL = 4      # 调方法（runtime_invoke），槽内对象当 this（无槽 = 静态）
CMD_STR = 5       # 造 il2cpp 字符串 → 对象槽
CMD_RELEASE = 6   # 解掉槽上 GC 句柄并清槽
CMD_READ = 7      # 代读：按 HOST_CMD_READ_OFFSET 处那条链读对象槽，结果 vars[6]/[7]
CMD_LIST = 8      # 诊断：列某类同名方法的全部重载签名（纯元数据，不 invoke）
CMD_STATIC = 9    # 读静态字段："类名::字段名" → 值落对象槽（引用类型）
CMD_CALL_MAIN = 11  # 主线程直接执行 CALL（CreateEnemyInStage 等 Unity 调用）
CMD_WRITE_LIST = 12  # 写 List<int> 元素（vars[0]=index, vars[1]=value）
CMD_WRITE_INT = 13
CMD_LIST_ITEM = 14   # load List<T> element pointer into out slot
CMD_SET_ITEM = 15    # store source slot pointer into List<T> element
CMD_LIST_INSERT = 16 # insert source slot pointer into List<T> at index
CMD_LIST_APPEND = 17 # append reference element, growing List<T> when needed
CMD_STATIC_SET = 18
CMD_STATIC_SET_INT = 20
CMD_STATIC_SET_REF = 21  # 写静态 bool 字段：vars[0]=0/1
CMD_SET_TEXT = 22        # 主线程设置 TMP 文本（C 侧 il2cpp_string_new + set_text）
CMD_APPLY_UI_LANG = 23   # 主线程：把 uilang.bin 写回 TextDataSet._uiList
CMD_REFRESH_UI = 24      # 主线程：所有 UITextDataLoader.SetText()
CMD_LOAD_TEXTMAP = 25    # 主线程：加载 textmap.bin（旧文本→目标文本）
CMD_APPLY_DATA = 26      # 主线程：按 datatext.bin 改写本地化数据字段
CMD_FIELD_OFFSET = 27    # 按 "类名::字段名" 解析实例字段偏移
CMD_FIELD_GET = 28       # 按名读实例字段原始 64 位值
CMD_FIELD_SET = 29       # 按名写实例字段原始 64 位值
CMD_FIELD_SET_REF = 30   # 按名写引用字段（值为对象指针）
CMD_CONTAINER_LEN = 31   # List/Array/Dictionary 长度
CMD_CONTAINER_GET = 32   # List/Array 下标取引用
CMD_DICT_GET = 33        # Dictionary 字符串键取值
CMD_BATCH = 34           # 主线程批量执行通用对象操作
CMD_MAKE_ARRAY = 35      # 按元素类名+长度创建托管数组
CMD_ARRAY_SET_REF = 36   # 写数组引用元素（带 GC 写屏障）
CMD_OBJECT_VALID = 37    # 校验对象槽有效且类名匹配
CMD_OBJECT_CLASS = 38    # 读对象运行时类名
CMD_SAFE_FIELD_GET = 39  # 原子：校验对象+读字段
CMD_SAFE_CONTAINER_LEN = 40
CMD_SAFE_CONTAINER_GET = 41
CMD_SAFE_DICT_GET = 42
CMD_SAFE_CALL_REF = 43   # 校验对象后主线程调用 0 参方法
CMD_RUN_ARENA = 44       # 本地句柄 Arena

ARENA_STATIC = 1
ARENA_FIELD_GET = 2
ARENA_CONTAINER_LEN = 3
ARENA_CONTAINER_GET = 4
ARENA_DICT_GET = 5
ARENA_CALL_REF = 6
ARENA_OBJECT_VALID = 7
ARENA_LOAD_OFFSET = 8
ARENA_CALL_INT = 9
ARENA_DICT_ITER = 10
ARENA_INVOKE = 11

BATCH_OP_STRING = 1
BATCH_OP_FIELD_GET = 2
BATCH_OP_FIELD_SET_REF = 3
BATCH_OP_FIELD_SET_RAW = 4
BATCH_OP_CONTAINER_LEN = 5
BATCH_OP_CONTAINER_GET = 6
BATCH_OP_DICT_GET = 7
BATCH_OP_LOAD_OFFSET = 8
CMD_LOAD_FIELD = 19  # 沿逗号分隔的对象字段偏移链加载引用到 out_slot

# CALL 的返回值形状（retkind 打进 cmd_type 12-15 位）
CMD_RET_INT32 = 0   # box 返回，真值在 +0x10，位模式写回 vars[6]
CMD_RET_FLOAT = 1   # box 返回 float，位模式写回 vars[6]
CMD_RET_REF = 2     # 引用返回，落 vars[7] 指定的槽（挂 GC 句柄）
CMD_RET_NAMES = {"int32": CMD_RET_INT32, "int": CMD_RET_INT32,
                 "void": CMD_RET_INT32,
                 "float": CMD_RET_FLOAT, "ref": CMD_RET_REF,
                 "ptr": CMD_RET_REF}

# 命令执行结果码（DLL 写 cmd_result）
CMD_RES_BUSY = -2  # 与 C 侧 WARP_CMD_RES_BUSY 一致：已取走、还在执行

CMD_RES_NAMES = {
    0: "已执行",
    1: "失败",
    2: "未知命令",
    3: "方法抛了异常",
    4: "类没找到",
    5: "方法没找到",
    6: "对象槽越界",
    7: "参数太多（vars 最多 6 个）",
    8: "字段没找到",
}

HOST_HEADER_SIZE = 432   # 160 状态头 + 命令槽（4 个 int + 256 字节文本）
HOST_HOOK_OFFSET = HOST_HEADER_SIZE
#: 一条读取链最多走几跳（v7：4 → 8，容器遍历 + 深字段不再顶格）。
HOST_READ_STEPS = 8
# 读取链每一步的动作。deref 位存的既是「要不要解引用」也是「做什么」：
# 0 加偏移 / 1 解引用 / 2 List 取下标 / 3 Array 取下标 /
# 4 List 取下标（值类型，元素 4B）/ 5 Array 取下标（值类型，元素 4B）/
# 6 Dictionary 取活跃 entry 的 value（引用）/ 7 同 6，value 是 4B 值类型
HOST_STEP_PLAIN = 0
HOST_STEP_DEREF = 1
HOST_STEP_LIST = 2
HOST_STEP_ARRAY = 3
HOST_STEP_LIST_VAL = 4     # List<int> 这类值类型容器：元素是值不是指针
HOST_STEP_ARRAY_VAL = 5
HOST_STEP_DICT_VALUE = 6     # Dictionary<K,V>：跳过 Remove 空坑取第 k 个活跃 V
HOST_STEP_DICT_VALUE32 = 7   # V 是 int 值类型（int→int 字典）：读出来是值
HOST_STEP_NAMES = {
    "plain": HOST_STEP_PLAIN,
    "deref": HOST_STEP_DEREF,
    "list": HOST_STEP_LIST,
    "array": HOST_STEP_ARRAY,
    "list_val": HOST_STEP_LIST_VAL,
    "array_val": HOST_STEP_ARRAY_VAL,
    "dict": HOST_STEP_DICT_VALUE,
    "dict_val": HOST_STEP_DICT_VALUE32,
}       # 落点是 ObscuredInt（混淆 int），值 = hidden ^ key
# Dictionary 步的配置（写在步 dict 里，与 'list': i 并列）：
#   'dict': k 或 'dict_val': k —— k 是要取的活跃 entry 下标；写 'iter'
#   （或配 iter=True）表示遍历链：一次命中对每个活跃 value 各发一个事件。
#   步里还可以带 'value_off' / 'stride'：entry 内 value 字段偏移（默认 16）
#   和 entry 尺寸（默认 24），从 dump.cs 的 TKey/TValue 形状算出来 ——
#   int→引用 / 引用→引用 是 24/16，int→int 是 16/12，引用→引用且 key 在前
#   则 value_off 要自己数。C 侧没有类型信息，这两个数只能配置方给。
# 落盘时可以写数字，也可以写名字（插件侧更愿意写 'obscured' 而不是 4）
HOST_READ_INT = 0
HOST_READ_FLOAT = 1
HOST_READ_BOOL = 2
HOST_READ_PTR = 3
HOST_READ_OBSCURED = 4
HOST_READ_SUM = 5          # 落点是 List<int>：求和（值类型元素）
HOST_READ_COUNT = 6        # 落点是容器：只取元素个数
HOST_READ_TEXT = 7         # 落点是 il2cpp 字符串：取开头的数字（"86" → 86）
HOST_READ_BUFF_MASK = 8    # 落点是战斗单位：遍历 buff 链按关注表置位（BUF 行 m=）
HOST_READ_COUNT_DICT = 9   # 落点是 Dictionary：活跃 entry 数 = count-freeCount
                           # （注意 List/Array 的 count kind=6 读 +0x18，
                           #  字典活跃数读 +0x20 与 +0x28，两个 kind 别混用；
                           #  il2cpp 字段序是 count/freeList/freeCount/version，
                           #  +0x2C 是 version 不是 freeCount）
HOST_READ_NAMES = {
    'int': HOST_READ_INT,
    'float': HOST_READ_FLOAT,
    'bool': HOST_READ_BOOL,
    'ptr': HOST_READ_PTR,
    'obscured': HOST_READ_OBSCURED,
    'sum': HOST_READ_SUM,
    'count': HOST_READ_COUNT,
    'text': HOST_READ_TEXT,
    'buff_mask': HOST_READ_BUFF_MASK,
    'dict_count': HOST_READ_COUNT_DICT,
}
# 返回值类型：thunk 调完原函数后按什么形状取返回值（int 在 RAX、float 在 XMM0）
HOST_RET_VOID = 0
HOST_RET_INT32 = 1
HOST_RET_FLOAT = 2
HOST_RET_NAMES = {
    "void": HOST_RET_VOID,
    "int32": HOST_RET_INT32,
    "int": HOST_RET_INT32,
    "float": HOST_RET_FLOAT,
}
# 事件时机：PRE=原函数调用前发（老默认），POST=调用后发（要读「调用之后才有」
# 的字段，或者带返回值时自动转 POST）
HOST_WHEN_PRE = 0
HOST_WHEN_POST = 1
#: 全进程共用的读取链条数。
HOST_READ_MAX = 128
HOST_READ_SIZE = 80


HOST_HOOK_SIZE = 344
HOST_TEXTS_OFFSET = HOST_HOOK_OFFSET + HOST_MAX_HOOKS * HOST_HOOK_SIZE
HOST_TEXT_SIZE = HOST_TEXT_LEN
HOST_EXPORTS_OFFSET = HOST_TEXTS_OFFSET + HOST_MAX_TEXTS * HOST_TEXT_SIZE
HOST_EV_CTRL_OFFSET = HOST_EXPORTS_OFFSET + HOST_EXPORT_COUNT * HOST_NAME_MAX
HOST_EV_CTRL_SIZE = 16
HOST_EVENTS_OFFSET = HOST_EV_CTRL_OFFSET + HOST_EV_CTRL_SIZE
HOST_EVENT_COUNT = 2048
HOST_EVENT_SIZE = 60
HOST_EVENT_SLOTS = 12   # 读链的 out 能写到 0..11
HOST_READ_OFFSET = HOST_EVENTS_OFFSET + HOST_EVENT_COUNT * HOST_EVENT_SIZE
HOST_OBJECT_COUNT = 32      # 对象槽个数（与 C 侧 WARP_OBJECT_COUNT 一致）
HOST_OBJECT_SIZE = 8        # 一个 void*
HOST_OBJECTS_OFFSET = HOST_READ_OFFSET + HOST_READ_MAX * HOST_READ_SIZE
HOST_OBJ_ARG_BASE = 0x100   # 读取链的 arg 写 0x100+n = 从第 n 个对象槽出发
# buff 关注哈希表（v5）：成就规则里的 buff 名 fnv1a64 之后写在这，0 是哨兵。
# C 侧 buff_mask 读法按表置位 —— BUF 行的 m= 掩码就从这来（与 battle_watch
# 的 watched_buff_names() 名单顺序一一对应）。
HOST_BUFF_WATCH_COUNT = 32
HOST_BUFF_WATCH_SIZE = 8    # fnv1a64
HOST_BUFF_WATCH_OFFSET = HOST_OBJECTS_OFFSET + HOST_OBJECT_COUNT * HOST_OBJECT_SIZE
# v7：命令通道的「代读」读链（一条 WARP_READ，MAP 尾部追加）。
HOST_CMD_READ_OFFSET = HOST_BUFF_WATCH_OFFSET + HOST_BUFF_WATCH_COUNT * HOST_BUFF_WATCH_SIZE
# v8：钩子参数改写。每条钩子一对 (arg, slot)：命中时把第 arg 个参数换成
# 对象槽 slot 里的指针（通常是 make_str 放进去的 il2cpp String）。同在
# MAP 尾部追加，前面所有偏移不动；arg=0 或 slot<0 表示不改写。
HOST_REWRITE_COUNT = HOST_MAX_HOOKS
HOST_REWRITE_SIZE = 8
HOST_REWRITE_OFFSET = HOST_CMD_READ_OFFSET + HOST_READ_SIZE
# v9：命令的 out 参数缓冲。有些游戏方法要一个可写的值类型落点
# （``SoundManager.TryCreateInstance(string, out EventInstance)``），il2cpp 的
# runtime_invoke 要求参数直接指向那块内存。共享内存在游戏进程里就是可读写的，
# 把 MAP 尾部缓冲的地址当参数传进去：游戏写、Python 读同一块。
HOST_CMD_BUF_COUNT = 4
HOST_CMD_BUF_SIZE = 64
HOST_CMD_BUF_OFFSET = HOST_REWRITE_OFFSET + HOST_REWRITE_COUNT * HOST_REWRITE_SIZE
HOST_THREAD_EXPORT_OFFSET = HOST_CMD_BUF_OFFSET + HOST_CMD_BUF_COUNT * HOST_CMD_BUF_SIZE

# v26：游戏内外绘声明区（单覆盖窗口内多个 ImGui 子面板）。
# v30：面板槽追加 owner/local_id 归属记录，Python 侧负责按插件合并。
HOST_OVERLAY_VERSION = 2
HOST_OVERLAY_MAX_PANELS = 8
HOST_OVERLAY_MAX_ROWS = 128
HOST_OVERLAY_TITLE_LEN = 64
HOST_OVERLAY_TEXT_LEN = 160
HOST_OVERLAY_OWNER_LEN = 48
HOST_OVERLAY_ROW_TEXT = 0
HOST_OVERLAY_ROW_SEP = 1
HOST_OVERLAY_ROW_CHECK = 2
HOST_OVERLAY_ROW_BUTTON = 3
HOST_OVERLAY_ROW_LABEL = 4
HOST_OVERLAY_ROW_SIZE = 12 + HOST_OVERLAY_TEXT_LEN
HOST_OVERLAY_PANEL_SIZE = 32 + HOST_OVERLAY_TITLE_LEN
HOST_OVERLAY_PANEL_OWNER_SIZE = 8 + HOST_OVERLAY_OWNER_LEN
HOST_OVERLAY_OFFSET = HOST_THREAD_EXPORT_OFFSET + HOST_NAME_MAX
HOST_OVERLAY_SIZE = (10 * 4
                     + HOST_OVERLAY_MAX_PANELS * HOST_OVERLAY_PANEL_SIZE
                     + HOST_OVERLAY_MAX_ROWS * HOST_OVERLAY_ROW_SIZE
                     + HOST_OVERLAY_MAX_PANELS * HOST_OVERLAY_PANEL_OWNER_SIZE)
HOST_MAP_BYTES = HOST_OVERLAY_OFFSET + HOST_OVERLAY_SIZE

# ---- 多作者分段（v0.9.2）------------------------------------------------
# 成就观测跑在独立子进程，它有自己的一份 Host；NoGacha 等插件在启动器主进程
# 也有一份。两个进程写的是同一块共享内存——v0.9.1 及之前 _write_config 每次都
# 把整张表清空重写，谁后 push 谁说了算：成就 push 完 25 条，NoGacha 一 push，
# 表里就只剩 NoGacha 的 2 条，C 只装 2 条，「成就钩子全死」（v0.9.1 真机实锤）。
# 现在改成按 owner 名分段、各写各的段，互不覆盖：
HOST_PRIMARY_MARKS = ('成就', 'achievement')   # owner 名含这些 → 主段作者
HOST_HOOKS_PRIMARY = 27    # 钩子槽：主段 0..26 / 辅段 27..127（成就 25 条 + 余量）
HOST_READS_PRIMARY = 96    # 读链条目：主段 0..95 / 辅段 96..127
HOST_TEXTS_PRIMARY = 192   # 文案段：主段 0..191 / 辅段 192..383


def _is_primary_owner(owner):
    """主段作者判定 —— 必须是纯名字运算：子进程和主进程对同一个
    owner 名要算出同一个答案，不能依赖任何运行时状态。"""
    name = str(owner).lower()
    return any(m in name for m in HOST_PRIMARY_MARKS)


#: 钩子动作位：把这次命中装进事件队列（见 :meth:`Host.events`）。
HOST_ACT_EVENT = 0x08


class HostEvent(ctypes.Structure):
    """环形队列里的一个事件。字段含义与 C 侧 ``WARP_EVENT`` 一一对应。"""

    _fields_ = [
        ("id", ctypes.c_int32),      # 事件号（钩子没填就用钩子下标）
        ("hook", ctypes.c_int32),    # 哪个钩子产生的
        ("tick", ctypes.c_int32),    # GetTickCount 低 32 位
        ("a", ctypes.c_int32),       # 第 1 个参数
        ("b", ctypes.c_int32),       # 第 2 个参数
        ("c", ctypes.c_int32),       # 第 3 个参数
        ("d", ctypes.c_int32),       # vars[0] 快照
        ("e", ctypes.c_int32),       # 第 5 格（读链 out=4）
        ("f", ctypes.c_int32),       # 第 6 格（读链 out=5）
        ("g", ctypes.c_int32),       # 第 7 格（读链 out=6）
        ("h", ctypes.c_int32),       # 第 8 格（读链 out=7）
        ("i", ctypes.c_int32),       # 第 9 格（读链 out=8）
        ("j", ctypes.c_int32),       # 第 10 格（读链 out=9）
        ("k", ctypes.c_int32),       # 第 11 格（读链 out=10）
        ("l", ctypes.c_int32),       # 第 12 格（读链 out=11）
    ]

# 动作位（与 warp_host.c 的 WARP_ACT_* 一致）
ACT_POPUP = 0x01     # 弹游戏原版系统弹窗
ACT_PANEL = 0x02     # 弹自建面板（宿主内置，后续版本）
ACT_KILL = 0x04      # 结束游戏进程

# 钩子标志（与 WARP_HF_* 一致）
HF_BLOCK = 0x01      # 跳过原方法（用于「拦截」类插件）
HF_ONCE = 0x02       # 只触发一次
HF_DEDUPE = 0x04     # 读链的值没变就不投递事件（配了 reads 才有意义）
# 保留位：v29 起宿主不再在启动器断开时自动解锁。需要放行的锁由插件
# 在卸载/停用时自己写回 vars；拦截类不要加。
HF_SOFT_LOCK = 0x08
# v15：参数门反向 —— 默认「命中值 == guard_value 就放行」，置位后变成
# 「相等才继续拦」。配合 probe 读 self（probe_index=-1）就只对某个实例生效。
HF_GUARD_NEG = 0x10
# v24a：把 XMM0（第一个 float 形参）位模式写进 vars[probe_slot]；配合 BLOCK 使用。
HF_READ_FLOAT_ARG = 0x20
# v24a：BLOCK 时把对象槽 ret_const 里的指针写回 RAX（替换字符串/对象返回值）。
HF_RET_OBJ_SLOT = 0x40
# v24a：BLOCK 时把 vars[float_arg_slot] 的 float 格式化成 "XX.X%" 并返回新建字符串。
HF_RET_FMT_PERCENT = 0x80
# v24b：POST 阶段改写 int 返回值：ret = ret * scale / 100 + delta。
HF_RET_TRANSFORM = 0x200
# v24c：调用原方法前改写 XMM0 里的第一个 float 形参：v = v * scale/100 + delta。
HF_FLOAT_ARG_TRANSFORM = 0x400
# v24d：按 reads[0] 读 float，乘 ret_slot%，再按同链写回（改序列化字段）。
HF_PATH_SCALE = 0x800
# v27：命中时按 textmap.bin 改写第一个字符串参数（旧文本→目标语言文本）。
HF_TEXT_MAP = 0x1000

# 兼容曾导入此名称的插件；Host.call 不再按方法名阻断调用。
SAFE_CALLS = frozenset()

HOST_STATUS_TEXT = {
    0: "等待游戏",
    1: "引擎加载中",
    2: "装配钩子",
    3: "已挂钩",
    4: "出错",
}

HOST_ERROR_TEXT = {
    0: "",
    1: "没有读到宿主配置",
    2: "等待游戏超时",
    3: "取不到 il2cpp 接口",
    4: "找不到要钩的方法",
    5: "MinHook 初始化失败",
    6: "MinHook 创建钩子失败",
    7: "MinHook 启用钩子失败",
    8: "原版弹窗方法不可用",
}

HOST_EXPORT_ORDER = [
    "il2cpp_domain_get",
    "il2cpp_domain_get_assemblies",
    "il2cpp_assembly_get_image",
    "il2cpp_class_from_name",
    "il2cpp_class_get_method_from_name",
    "il2cpp_string_new",
    "il2cpp_runtime_invoke",
    "il2cpp_thread_attach",
    "il2cpp_object_new",
    "il2cpp_class_get_type",
    "il2cpp_type_get_object",
    "il2cpp_array_new",
    "il2cpp_class_get_parent",
    "il2cpp_gchandle_new",
    "il2cpp_gchandle_free",
    # v10：按参数类型选重载（重载区分）+ 读静态字段要用的元数据接口
    "il2cpp_class_get_methods",
    "il2cpp_method_get_name",
    "il2cpp_method_get_param_count",
    "il2cpp_method_get_param",
    "il2cpp_method_get_return_type",
    "il2cpp_type_get_name",
    "il2cpp_free",
    # v0.9.24b：静态字段读（旧插件的单例姿势，如 SingletonBehavior._instance）
    "il2cpp_class_get_field_from_name",
    "il2cpp_field_static_get_value",
    # v28：通用实例字段解析（按类名 + 字段名，插件不写死偏移）
    "il2cpp_field_get_offset",
    "il2cpp_field_get_name",
    "il2cpp_field_get_type",
    "il2cpp_field_get_value",
    "il2cpp_field_set_value",
    "il2cpp_class_get_fields",
    "il2cpp_object_get_class",
    "il2cpp_class_get_name",
    # v34：嵌套类短名解析（图像枚举），同样必须走混淆导出映射
    "il2cpp_image_get_class_count",
    "il2cpp_image_get_class",
]

class HostHeader(ctypes.Structure):
    """宿主状态头，160 字节。字段顺序与 warp_host.c 的 WARP_HEADER 一一对应。"""

    _fields_ = [
        ("magic", ctypes.c_uint32),
        ("version", ctypes.c_int32),
        ("enabled", ctypes.c_int32),
        ("hooked", ctypes.c_int32),
        ("status", ctypes.c_int32),
        ("last_error", ctypes.c_int32),
        ("heartbeat", ctypes.c_int32),
        ("standalone", ctypes.c_int32),
        ("evt_count", ctypes.c_int32),
        ("hook_installed", ctypes.c_int32),
        ("hook_total", ctypes.c_int32),
        ("panel_step", ctypes.c_int32),
        ("last_event", ctypes.c_int32),
        ("fired", ctypes.c_int32),
        ("ga_found", ctypes.c_int32),
        ("popup_ok", ctypes.c_int32),
        ("boot_at", ctypes.c_uint64),
        ("dedupe_ms", ctypes.c_int32),
        ("host_pid", ctypes.c_uint32),
        ("log_tail", ctypes.c_char * HOST_LOG_LEN),
        ("vars", ctypes.c_int32 * HOST_VAR_COUNT),
        # ---- 命令槽：不是「配置」，而是「我让你现在做这件事」 ----
        ("cmd_seq", ctypes.c_int32),
        ("cmd_ack", ctypes.c_int32),
        ("cmd_type", ctypes.c_int32),
        ("cmd_result", ctypes.c_int32),
        ("cmd_text", ctypes.c_char * HOST_CMD_TEXT_LEN),
    ]


class HostHook(ctypes.Structure):
    """钩子表的一项，344 字节。"""

    _fields_ = [
        ("klass", ctypes.c_char * HOST_KLASS_LEN),
        ("method", ctypes.c_char * HOST_METHOD_LEN),
        ("argc", ctypes.c_int32),
        ("event_id", ctypes.c_int32),
        ("every", ctypes.c_int32),
        ("chance", ctypes.c_int32),
        ("actions", ctypes.c_int32),
        ("flags", ctypes.c_int32),
        ("hold_ms", ctypes.c_int32),
        ("delay_ms", ctypes.c_int32),
        ("guard_index", ctypes.c_int32),
        ("guard_value", ctypes.c_int32),
        ("probe_class", ctypes.c_char * HOST_KLASS_LEN),
        ("probe_method", ctypes.c_char * HOST_METHOD_LEN),
        ("probe_index", ctypes.c_int32),
        ("probe_slot", ctypes.c_int32),
        ("guard_var", ctypes.c_int32),
        ("text_base", ctypes.c_int32),
        ("read_base", ctypes.c_int32),
        ("read_count", ctypes.c_int32),
        ("cache_arg", ctypes.c_int32),
        ("cache_slot", ctypes.c_int32),
        ("hits", ctypes.c_int32),        # 命中数（运行时）
        ("blocked", ctypes.c_int32),     # 真正拦下原方法的次数（运行时）
        ("when", ctypes.c_int32),        # HOST_WHEN_PRE / HOST_WHEN_POST
        ("ret_kind", ctypes.c_int32),    # HOST_RET_*：thunk 按什么形状取返回值
        ("ret_slot", ctypes.c_int32),    # 返回值直出的事件格（-1 不用）
        # v15：BLOCK 时写回 RAX 的常量（默认 0，沿用旧语义「拦成 0」）。
        ("ret_const", ctypes.c_int32),
        # v21：POST 阶段按 self 字段条件写入另一个 self 字段。
        ("guard_self_off", ctypes.c_int32),
        ("guard_self_value", ctypes.c_int32),
        ("write_self_off", ctypes.c_int32),
        ("write_self_value", ctypes.c_int32),
        ("arg2_old", ctypes.c_int32),
        ("arg2_new", ctypes.c_int32),
        ("arg3_old", ctypes.c_int32),
        ("arg3_new", ctypes.c_int32),
        ("arg4_old", ctypes.c_int32),
        ("arg4_new", ctypes.c_int32),
        ("path_read_ok", ctypes.c_int32),   # path_scale 读链成功数
        ("path_read_fail", ctypes.c_int32), # path_scale 读链失败数
        ("path_write_ok", ctypes.c_int32),  # path_scale 写链成功数
        ("path_write_fail", ctypes.c_int32),# 非有限值或写链失败数
    ]


class HostOverlayRow(ctypes.Structure):
    """外绘面板的一行：文本 / 分隔 / 复选 / 按钮 / 标签。"""

    _fields_ = [
        ("kind", ctypes.c_int32),
        ("id", ctypes.c_int32),
        ("ival", ctypes.c_int32),
        ("text", ctypes.c_char * HOST_OVERLAY_TEXT_LEN),
    ]


class HostOverlayPanel(ctypes.Structure):
    """一个外绘面板（ImGui 子窗口）。"""

    _fields_ = [
        ("id", ctypes.c_int32),
        ("visible", ctypes.c_int32),
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("w", ctypes.c_int32),
        ("h", ctypes.c_int32),
        ("row_first", ctypes.c_int32),
        ("row_count", ctypes.c_int32),
        ("title", ctypes.c_char * HOST_OVERLAY_TITLE_LEN),
    ]


class HostOverlayPanelOwner(ctypes.Structure):
    """外绘面板槽的插件归属：插件名与插件内原始 panel id。"""

    _fields_ = [
        ("used", ctypes.c_int32),
        ("local_id", ctypes.c_int32),
        ("owner", ctypes.c_char * HOST_OVERLAY_OWNER_LEN),
    ]


class HostOverlay(ctypes.Structure):
    """外绘声明区整体结构。"""

    _fields_ = [
        ("version", ctypes.c_int32),
        ("request_seq", ctypes.c_int32),
        ("applied_seq", ctypes.c_int32),
        ("panel_count", ctypes.c_int32),
        ("event_seq", ctypes.c_int32),
        ("event_ack", ctypes.c_int32),
        ("event_panel", ctypes.c_int32),
        ("event_row", ctypes.c_int32),
        ("event_kind", ctypes.c_int32),
        ("event_value", ctypes.c_int32),
        ("panels", HostOverlayPanel * HOST_OVERLAY_MAX_PANELS),
        ("rows", HostOverlayRow * HOST_OVERLAY_MAX_ROWS),
        ("owners", HostOverlayPanelOwner * HOST_OVERLAY_MAX_PANELS),
    ]


if ctypes.sizeof(HostOverlayPanelOwner) != HOST_OVERLAY_PANEL_OWNER_SIZE:
    raise RuntimeError(
        f"HostOverlayPanelOwner 尺寸 {ctypes.sizeof(HostOverlayPanelOwner)} "
        f"与协议不符（应为 {HOST_OVERLAY_PANEL_OWNER_SIZE}）")
if ctypes.sizeof(HostOverlay) != HOST_OVERLAY_SIZE:
    raise RuntimeError(
        f"HostOverlay 尺寸 {ctypes.sizeof(HostOverlay)} 与协议不符（应为 {HOST_OVERLAY_SIZE}）")


_OVERLAY_KIND_MAP = {
    "text": HOST_OVERLAY_ROW_TEXT,
    "sep": HOST_OVERLAY_ROW_SEP,
    "check": HOST_OVERLAY_ROW_CHECK,
    "button": HOST_OVERLAY_ROW_BUTTON,
    "label": HOST_OVERLAY_ROW_LABEL,
}


def _overlay_text(raw):
    """把 ctypes 字符数组/字节串解码为 Python 字符串。

    Args:
        raw: 共享内存字段读出的 bytes 或普通字符串。

    Returns:
        str: 截断到首个 NUL 的 UTF-8 文本；非法字节以替换符保留。
    """
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).split(b"\0", 1)[0].decode("utf-8", "replace")
    return str(raw or "")


def _normalize_overlay_panel(panel, index=0):
    """把插件传入的面板描述整理成统一字段，供合并与写入共用。

    Args:
        panel: 单个面板 dict，可含 ``id/title/visible/x/y/w/h/rows``。
        index: 缺省 id 时使用的从 0 开始的序号。

    Returns:
        dict: 规范化后的面板描述，rows 内 kind 已转换为整数常量。
    """
    panel = dict(panel or {})
    pid = int(panel.get("id") or (index + 1))
    rows = []
    for row in list(panel.get("rows") or []):
        kind = row.get("kind", HOST_OVERLAY_ROW_TEXT)
        if isinstance(kind, str):
            kind = _OVERLAY_KIND_MAP.get(kind, HOST_OVERLAY_ROW_TEXT)
        rows.append({
            "kind": int(kind),
            "id": int(row.get("id", 0)),
            "ival": int(row.get("ival", 0)),
            "text": str(row.get("text") or ""),
        })
    return {
        "id": pid,
        "visible": bool(panel.get("visible", True)),
        "x": int(panel.get("x", 40)),
        "y": int(panel.get("y", 40)),
        "w": int(panel.get("w", 360)),
        "h": int(panel.get("h", 480)),
        "title": str(panel.get("title") or "面板"),
        "rows": rows,
    }


def _read_overlay_panels(ov):
    """读取声明区内的全部分页，并按 owners[] 还原插件归属。

    Args:
        ov: 指向共享内存外绘声明区的 :class:`HostOverlay` 视图。

    Returns:
        list[dict]: 每项含 ``owner/id/visible/x/y/w/h/title/rows``；
        没有归属记录的旧面板 owner 为空串，id 保留原始 panel id。
    """
    out = []
    count = max(0, min(int(ov.panel_count), HOST_OVERLAY_MAX_PANELS))
    for slot in range(count):
        op = ov.panels[slot]
        gid = int(op.id)
        if not gid:
            continue
        meta = ov.owners[slot]
        if int(meta.used):
            owner = _overlay_text(meta.owner)
            local_id = int(meta.local_id)
        else:
            owner = ""
            local_id = gid
        rows = []
        first = int(op.row_first)
        nrows = max(0, min(int(op.row_count), HOST_OVERLAY_MAX_ROWS))
        for j in range(nrows):
            idx = first + j
            if idx < 0 or idx >= HOST_OVERLAY_MAX_ROWS:
                break
            orow = ov.rows[idx]
            rows.append({
                "kind": int(orow.kind),
                "id": int(orow.id),
                "ival": int(orow.ival),
                "text": _overlay_text(orow.text),
            })
        out.append({
            "owner": owner,
            "id": local_id,
            "visible": bool(int(op.visible)),
            "x": int(op.x),
            "y": int(op.y),
            "w": int(op.w),
            "h": int(op.h),
            "title": _overlay_text(op.title),
            "rows": rows,
        })
    return out


def _write_overlay_panels(ov, panels):
    """把合并后的面板列表写回声明区，并生成全局唯一 panel id。

    Args:
        ov: 指向共享内存外绘声明区的 :class:`HostOverlay` 视图。
        panels: 已按最终分页顺序排好的面板描述列表。

    Returns:
        int: 实际写入的分页数。
    """
    total = 0
    count = 0
    for idx, item in enumerate(list(panels or [])[:HOST_OVERLAY_MAX_PANELS]):
        op = ov.panels[idx]
        meta = ov.owners[idx]
        local_id = int(item.get("id") or (idx + 1))
        op.id = idx + 1
        op.visible = 1 if item.get("visible", True) else 0
        op.x = int(item.get("x", 40))
        op.y = int(item.get("y", 40))
        op.w = int(item.get("w", 360))
        op.h = int(item.get("h", 480))
        op.title = str(item.get("title") or "面板").encode("utf-8")[
            :HOST_OVERLAY_TITLE_LEN - 1]
        op.row_first = total
        written = 0
        for row in list(item.get("rows") or []):
            if total >= HOST_OVERLAY_MAX_ROWS:
                break
            orow = ov.rows[total]
            kind = row.get("kind", HOST_OVERLAY_ROW_TEXT)
            if isinstance(kind, str):
                kind = _OVERLAY_KIND_MAP.get(kind, HOST_OVERLAY_ROW_TEXT)
            orow.kind = int(kind)
            orow.id = int(row.get("id", 0))
            orow.ival = int(row.get("ival", 0))
            orow.text = str(row.get("text") or "").encode("utf-8")[
                :HOST_OVERLAY_TEXT_LEN - 1]
            total += 1
            written += 1
        op.row_count = written
        owner = str(item.get("owner") or "")
        meta.used = 1 if owner else 0
        meta.local_id = local_id
        meta.owner = owner.encode("utf-8")[:HOST_OVERLAY_OWNER_LEN - 1]
        count += 1
    for idx in range(count, HOST_OVERLAY_MAX_PANELS):
        ov.panels[idx].id = 0
        ov.owners[idx].used = 0
        ov.owners[idx].local_id = 0
        ov.owners[idx].owner = b""
    ov.panel_count = count
    ov.version = HOST_OVERLAY_VERSION
    return count


class HostRead(ctypes.Structure):
    """一条读取链：从某个参数出发，按偏移跳几跳，把落点读成一个值。"""

    _fields_ = [
        ("arg", ctypes.c_int32),                        # 0=self 1..3=第几个参数
        ("nsteps", ctypes.c_int32),                     # 走几跳
        ("kind", ctypes.c_int32),                       # HOST_READ_*
        ("out", ctypes.c_int32),                        # 写进事件槽 0..3
        ("off", ctypes.c_int32 * HOST_READ_STEPS),      # 每跳偏移
        ("deref", ctypes.c_int32 * HOST_READ_STEPS),    # 每跳是否解引用
    ]


if ctypes.sizeof(HostHeader) != HOST_HEADER_SIZE:
    raise RuntimeError(
        f"HostHeader 尺寸 {ctypes.sizeof(HostHeader)} 与协议不符（应为 {HOST_HEADER_SIZE}）")
if ctypes.sizeof(HostHeader) != HOST_HEADER_SIZE:
    raise RuntimeError(
        f"HostHeader 尺寸 {ctypes.sizeof(HostHeader)} 与协议不符（应为 {HOST_HEADER_SIZE}）："
        "C 侧 WARP_HEADER 改了结构就必须同步这里")

if ctypes.sizeof(HostHook) != HOST_HOOK_SIZE:
    raise RuntimeError(
        f"HostHook 尺寸 {ctypes.sizeof(HostHook)} 与协议不符（应为 {HOST_HOOK_SIZE}）")


def _write_fixed(addr, text, size):
    """把一段 UTF-8 文本写进定长槽位（超长按字符边界截断，尾部补零）。

    按**字符**而不是按字节截断：直接切字节会把汉字劈成半个，DLL 那边
    ``il2cpp_string_new`` 收到非法 UTF-8，轻则乱码，重则整段渲染不出来。
    先把超长部分切开，再用 ``decode(..., 'ignore')`` 丢掉尾部那个不完整的
    字符，最后重新编码。
    """

    raw = str(text or "").encode("utf-8")
    if len(raw) > size - 1:
        raw = raw[: size - 1].decode("utf-8", "ignore").encode("utf-8")
    ctypes.memset(addr, 0, size)
    if raw:
        ctypes.memmove(addr, raw, len(raw))


def _warp_dir():
    """WarpHook 自己的目录 —— 宿主 DLL 就放在这里。

    不能用 ``_caller_dir()``：那个函数是给插件侧 :class:`Runtime` 推断「插件目录」
    用的，宿主 DLL 永远属于 WarpHook 自己。

    注意本文件住在 ``WarpHook/warphook/`` 里，DLL 在上一级 —— 拆包时这里踩过一次。
    """
    path = globals().get("__file__") or ""
    if path and os.path.isfile(path):
        pkg = os.path.dirname(os.path.abspath(path))
        parent = os.path.dirname(pkg)
        if os.path.isfile(os.path.join(parent, "addon_info.json")):
            return parent
        return pkg
    return os.getcwd()


def _read_fixed(addr, size):
    """从定长槽位读回文本。"""
    buf = ctypes.string_at(addr, size)
    return buf.split(b"\x00", 1)[0].decode("utf-8", "ignore")


_HOST_SINGLETON = None


# 注入是全进程一次性的事：多个插件可能同时起 _auto_worker，两边都在
# wait_for_gameassembly 里等到同一时刻，然后各注入一份 warp_host.dll。
# 一份宿主对应一套 detour，重复注入就会出现「钩子触发两次、弹窗弹两遍」。
_INJECT_LOCK = threading.Lock()


def _step_code(value):
    """把 deref 位的各种写法归一成步类型。"""
    if isinstance(value, str):
        return HOST_STEP_NAMES.get(value.strip().lower(), HOST_STEP_DEREF)
    if isinstance(value, bool):
        return HOST_STEP_DEREF if value else HOST_STEP_PLAIN
    try:
        return int(value) & 0x7
    except (TypeError, ValueError):
        return HOST_STEP_DEREF


def _encode_read(at, spec, default_arg=1):
    """把一条 Python 侧读法写进 ``at`` 处的 HostRead 结构，返回落点格号。

    ``spec`` 的写法与 ``hook(reads=[...])`` 里的元素完全一致::

        {'arg': 0, 'kind': 'int', 'out': 0,
         'off': [0x90, {'dict': 'iter'}, {'off': 0x10, 'deref': True}]}

    **钩子表与命令代读共用这一份编码。** 同一件事的两条配置路径各写一份代码，
    迟早有一边漏改（dict 步的缺省 value_off/stride 就这么漏过一次，落盘成 0，
    真机上读到一堆垃圾值）。所以 :meth:`Host._write_config` 与 :meth:`Host.read`
    都走这里，不要各自实现。
    """
    arg = int(spec.get("arg", default_arg))
    chain = list(spec.get("off") or spec.get("chain") or ())[:HOST_READ_STEPS]
    # 两种写法都收：元素级 {'off':..,'deref':..}，或者顶层并列写
    # off=[...] / deref=[True, False]（跟 C 那张表一样）。
    flags = list(spec.get("deref") or ())
    kind = spec.get("kind", HOST_READ_INT)
    if isinstance(kind, str):
        kind = HOST_READ_NAMES.get(kind.lower(), HOST_READ_INT)
    # out 是事件里的第几格：0..11（十二格）。不是 2 的幂，用钳制不用掩码。
    out = max(0, min(int(spec.get("out", 0)), HOST_EVENT_SLOTS - 1))

    ctypes.c_int32.from_address(at + HostRead.arg.offset).value = arg
    ctypes.c_int32.from_address(at + HostRead.nsteps.offset).value = len(chain)
    ctypes.c_int32.from_address(at + HostRead.kind.offset).value = int(kind)
    ctypes.c_int32.from_address(at + HostRead.out.offset).value = out

    for k, step in enumerate(chain):
        if isinstance(step, dict):
            if "list" in step:
                off, code = int(step["list"]), HOST_STEP_LIST
            elif "array" in step:
                off, code = int(step["array"]), HOST_STEP_ARRAY
            elif "list_val" in step:
                off, code = int(step["list_val"]), HOST_STEP_LIST_VAL
            elif "array_val" in step:
                off, code = int(step["array_val"]), HOST_STEP_ARRAY_VAL
            elif "dict" in step or "dict_val" in step:
                # Dictionary 步（v6）：'dict': 下标 / 'dict_val': 下标（值类型
                # value）。'iter': True 或下标写 'iter' 表示遍历链 —— 一次命中
                # 对每个活跃 value 各发一个事件。off 是打包位域不是普通偏移。
                if "dict" in step:
                    code, key = HOST_STEP_DICT_VALUE, step["dict"]
                else:
                    code, key = HOST_STEP_DICT_VALUE32, step["dict_val"]
                is_iter = (key == "iter") or bool(step.get("iter"))
                if isinstance(key, int) and not isinstance(key, bool):
                    idx = key
                else:
                    idx = int(step.get("index", 0))
                # 缺省值必须与 il2cpp 标准布局一致：entry =
                # {hashCode(4), next(4), key(4/8), value}，stride=24、
                # value_off=16。写 0 会退化成「永远取 entry[0] 的 hashCode
                # 当 value」——真机实测过一次，out 全是垃圾值。
                off = (((int(step.get("value_off", 16)) & 0xFF))
                       | ((int(step.get("stride", 24)) & 0xFF) << 8)
                       | ((idx & 0x7FFF) << 16))
                if is_iter:
                    off |= 0x80000000
            else:
                code = _step_code(step.get("deref", True))
                off = int(step.get("index", 0)) if code in (
                    HOST_STEP_LIST, HOST_STEP_ARRAY) else int(
                    step.get("off", 0))
        else:
            off = int(step)
            # 顶层 deref 没写到这一位，就按「解引用」处理：绝大多数跳到 next
            # 是对象引用，内嵌 struct 才显式写 False。
            code = _step_code(flags[k]) if k < len(flags) else 1
        off, code = int(off), int(code)
        if not (0 <= code <= HOST_STEP_DICT_VALUE32):
            code = HOST_STEP_DEREF
        if code >= HOST_STEP_DICT_VALUE:
            # 打包位域带 bit31 ITER 位：补码成 32 位有符号再落盘
            # （c_int32 收不下 0x80000000 的正数），不走钳制。
            if off >= 0x80000000:
                off -= 0x100000000
        else:
            off = max(-0x7FFFFF, min(0x7FFFFF, off))
        ctypes.c_int32.from_address(at + HostRead.off.offset + k * 4).value = off
        ctypes.c_int32.from_address(at + HostRead.deref.offset + k * 4).value = code
    return out


def host_alive(block):
    """宿主 DLL 是否在**当前**游戏进程里跑。

    v29 起不再看 heartbeat/standalone：由 DLL 在映射里写 ``host_pid``，
    这里只比较它和当前游戏进程 PID。游戏重启后旧 PID 对不上，会正确判死，
    不会出现“共享内存还在，就以为宿主还活着”。
    """
    if block is None:
        return False
    try:
        if int(block.cfg.magic) != HOST_MAGIC:
            return False
        # 版本协商（A3）：DLL 比这份 Python 老 → 它不认识新协议段/新读链步，
        # 配置写进去会全错，按没活处理。反之 DLL 更新则放行。
        if int(block.cfg.version) < HOST_VERSION:
            return False
        if not int(block.cfg.ga_found):
            return False
        host_pid = int(block.cfg.host_pid)
        if host_pid <= 0:
            return False
        game_pid = find_game_pid()
        return game_pid is not None and int(game_pid) == host_pid
    except Exception:  # noqa: BLE001
        return False


def _dll_version_key(text):
    """把 ``1.0.0`` 这类版本片段转成可比较的元组。"""
    import re as _re
    parts = [int(x) for x in _re.findall(r'\d+', str(text) or '')[:4]]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def _local_versioned_dlls():
    """列出插件目录里的版本化 DLL，按版本从新到旧。"""
    try:
        names = os.listdir(_warp_dir())
    except OSError:
        return []
    found = []
    prefix = HOST_DLL_PREFIX.lower()
    legacy = tuple(item.lower() for item in HOST_DLL_LEGACY_PREFIXES)
    suffix = HOST_DLL_SUFFIX.lower()
    for name in names:
        lower = name.lower()
        if not lower.endswith(suffix):
            continue
        for item in (prefix, *legacy):
            if not lower.startswith(item):
                continue
            stem = name[len(item):-len(HOST_DLL_SUFFIX)]
            found.append((_dll_version_key(stem), name))
            break
    found.sort(reverse=True)
    return [name for _, name in found]


def _is_warp_host_module(name):
    """模块名是不是 WarpHook 宿主（含历史固定名 ``warp_host.dll``）。"""
    lower = str(name or '').lower()
    if lower == HOST_DLL_NAME.lower():
        return True
    suffix = HOST_DLL_SUFFIX.lower()
    prefixes = (HOST_DLL_PREFIX.lower(),) + tuple(
        item.lower() for item in HOST_DLL_LEGACY_PREFIXES)
    return any(lower.startswith(item) and lower.endswith(suffix)
               for item in prefixes)


def host_build(log_path=None):
    """读宿主 DLL 自己打的那行构建戳，返回 `'Oct 31 2026 13:48:12'` 之类的字符串。

    DLL 启动时往统一日志 ``warp.log`` 写一行 ``build <__DATE__> <__TIME__> proto vN``
    （行首带 ``[host]``）。用途：确认游戏里跑的到底是哪一版 —— 只比
    ``hdr.version`` 没用，同一个协议号的两次构建看不出新旧。真机上踩过：源码
    改完、编到 test/ 忘了拷，游戏里仍是上一版，读链新语义全落进旧分支，输出
    一堆垃圾值，从现象反推源码完全推不出来。
    """
    if log_path is None:
        log_path = os.path.join(_warp_dir(), LOG_FILE_NAME)
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-400:]
    except OSError:
        return None
    for line in reversed(lines):
        if "[host]" in line and " build " in line:
            return line.split(" build ", 1)[1].strip()
    return None


def _owner_of_caller():
    """反查调用栈里那个插件的 env.ADDON_NAME。

    插件是 exec 进来的模块，它们各自有全局 ``env.ADDON_NAME``；
    共用宿主时要靠它区分「这次 configure 是谁改的」，否则后注册的插件
    会把先注册的插件那几行钩子覆盖掉。
    """
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_globals is not globals():
            name = frame.f_globals.get("ADDON_NAME")
            if name:
                return str(name)
        frame = frame.f_back
    return None


class Host:
    """warp_host.dll 的配置端：写钩子表、注入宿主、读回状态。

    这个类的实例是全进程单例 —— 宿主 DLL 只认一块共享映射，
    多个插件都通过它登记自己的钩子与台词，互不覆盖。

    用法::

        PLUGIN = WARP.plugin.Host(
            addon_name=env.ADDON_NAME,
            hooks=[{"klass": "BattleActionModelManager",
                    "method": "OnRoundStart_Before",
                    "argc": 0, "actions": WARP.plugin.ACT_POPUP}],
            texts=["要说的话", ...],
        )
        PLUGIN.inject_now()      # 找游戏、注入 warp_host.dll
        print(PLUGIN.status_line())

    宿主 DLL 由 WarpHook 自带（同目录 ``warp_host.dll``），插件不需要提供任何
    C 代码；想自定义行为就改 ``hooks`` 与 ``texts``，想加业务字段就直接读写
    ``PLUGIN.block()`` 的那块共享内存。
    """

    def __new__(cls, *args, **kwargs):
        """单例，且**跨插件重载共享**。

        插件被重载时启动器会重新 exec WarpHook 的 scr.py，模块级
        ``_HOST_SINGLETON`` 会跟着重置；如果只靠它，重载前后两个插件就各拿一个
        Host，各写一次共享内存，后写的把先写的钩子槽覆盖掉（AutoBoom 装配两次、
        NoGacha 被顶掉就是这么来的）。所以真正的宿主挂在启动器的 AddonManager
        对象上 —— 它活多久，宿主就活多久。
        """
        global _HOST_SINGLETON

        holder = None
        arg = env.ADDON_ARG
        if isinstance(arg, dict):
            holder = arg.get("AddonManager")

        inst = getattr(holder, "_warphook_host", None) if holder is not None else None
        if inst is None:
            inst = super().__new__(cls)
            inst._inited = False
            if holder is not None:
                setattr(holder, "_warphook_host", inst)
        elif type(inst) is not cls:
            # AddonManager 跨模块重载保存实例；必须升级类的方法表，不能只
            # 返回旧类对象，否则新 audio.py 看不到新增的 audio_score 等能力。
            # 两代 Host 均为无 __slots__ 的 Python 类；保留实例、锁、映射和
            # owner 状态，避免创建第二个宿主并覆盖仍在使用的共享内存。
            inst.__class__ = cls
        _HOST_SINGLETON = inst
        return inst

    def __init__(self, addon_name, hooks=None, texts=(), enabled=True,
                 dedupe_ms=800, map_name=None, log_prefix=None,
                 skip_env=None, menu_labels=("注入", "解除", "应用设置")):
        owner = str(addon_name)

        if not getattr(self, "_inited", False):
            self.addon_name = owner
            self.log_prefix = log_prefix or f"[{owner}]"
            # 映射名必须和 warp_host.dll 的默认值完全一致。插件传进来的
            # map_name 一律忽略 —— Host 是进程内单例，谁传谁生效的结果就是
            # DLL 打开了一块没人写过的空映射（bind exports failed (0)）。
            # 只有测试用环境变量 WARP_HOST_MAP 才可以换一块独立的映射。
            self.map_name = os.environ.get(HOST_MAP_ENV) or HOST_MAP_DEFAULT
            self.enabled = bool(enabled)
            self.dedupe_ms = int(dedupe_ms)
            self.skip_env = skip_env
            self.menu_labels = tuple(menu_labels)
            self._view_hooks = []
            self.texts = []
            self._owners = {}
            self._owner_context = threading.local()
            self._block = None
            self._closed = False
            # 引擎侧丢了多少条事件（读侧太慢、环形队列被覆盖）。累计值，
            # 只增不减；events() 每读一次就把增量并进来。
            self.events_lost = 0
            self._dropped_seen = 0
            self._inited = True

        if getattr(self, "_closed", False):
            # 复用单例但上一任已 close（插件重载的常规路径）：必须复活，
            # 否则 block() 永远返回 None，新实例永远「等待游戏加载」。
            self._closed = False
            self._block = None

        self._owners[owner] = {
            "hooks": [dict(h or {}) for h in (hooks or [])],
            "texts": [str(t) for t in (texts or [])],
            "on": bool(enabled),
            "menu_labels": tuple(menu_labels),
        }
        self._sync_view(owner)

    def _current_owner(self):
        """这次操作属于哪个插件。

        直接从插件代码调用时靠调用栈里的 env.ADDON_NAME 认；
        从托盘菜单或后台回调调用时，用 ``_act`` 设置的线程本地 owner。
        """
        local = getattr(self, "_owner_context", None)
        return (getattr(local, "owner", None) or _owner_of_caller() or self.addon_name)

    def bind_owner(self, owner):
        """把当前线程标记成某个插件，插件自己的后台线程开头调一次。

        没有这一步，线程里既没有 ``scr.py`` 的栈帧、也没有线程本地 owner，
        ``_current_owner()`` 只能回落到单例第一次构造时那个插件名 —— 于是
        「读到的命中数」和「push 出去的钩子归属」全都会算到别人头上。
        """
        if owner:
            self._owner_context.owner = str(owner)

    def _act(self, owner, fn):
        """以指定插件身份执行；线程之间不能共享临时 owner。"""
        # Host 的首次构造发生在插件载入线程，后续所有后台线程复用此对象。
        local = self._owner_context
        prev = getattr(local, "owner", None)
        local.owner = owner
        try:
            return fn()
        finally:
            local.owner = prev

    def _sync_view(self, owner=None):
        """把「本插件」的配置与开关同步到 self._view_hooks/self.texts/self.enabled。

        这几个属性是插件侧读的（比如 status() 里报钩子总数），
        必须反映调用者自己的那一份，而不是整块宿主的总表。
        """
        owner = owner or self._current_owner()
        entry = self._owners.get(owner)
        if entry is None:
            return
        self._view_hooks = entry["hooks"]
        self.texts = entry["texts"]
        self.enabled = entry["on"]

    def _layout(self):
        """把各插件登记的钩子与文案排成一张总表。

        v0.9.2 起按 owner 分段：主段作者（成就观测，名字含「成就」/
        achievement）占钩子槽 0..26、读链 0..95、文案 0..191；其余作者
        合占钩子槽 27..127、读链 96..127、文案 192..383。成就观测在子进程
        有一份独立的 Host，两边各自 push 同一块共享内存——只有分段各写各的，
        才不会互相把对方清掉（v0.9.1 真机事故：NoGacha 后 push，成就 25 条
        全被清掉，C 只装上 NoGacha 的 2 条）。

        返回的 hooks 列表按**最终槽号**排列（空洞为 None，由 _write_config
        跳过）；texts 同理按最终段号。超容量的钩子会被丢掉并打日志。
        """
        active = [(name, e) for name, e in self._owners.items() if e["on"]]
        primaries = [(n, e) for n, e in active if _is_primary_owner(n)]
        secondaries = [(n, e) for n, e in active if not _is_primary_owner(n)]

        hook_cap = (HOST_HOOKS_PRIMARY, HOST_MAX_HOOKS - HOST_HOOKS_PRIMARY)
        text_cap = (HOST_TEXTS_PRIMARY, HOST_MAX_TEXTS - HOST_TEXTS_PRIMARY)
        groups = []
        dropped = []
        text_dropped = 0
        for gi, members in enumerate((primaries, secondaries)):
            hooks = []
            texts = []
            # 文案段是绝对下标：辅段的文案落在 HOST_TEXTS_PRIMARY 之后，
            # text_base 必须跟着加偏移，否则 C 会去主段里一个空格子取词 ——
            # 表现就是「拦住了、命中数在涨，但 popup: empty text」。
            text_off = 0 if gi == 0 else HOST_TEXTS_PRIMARY
            for owner_name, entry in members:
                base = text_off + len(texts)
                for hook in entry["hooks"]:
                    if len(hooks) >= hook_cap[gi]:
                        dropped.append((owner_name, hook.get("method") or "?"))
                        continue
                    item = dict(hook)
                    item["text_base"] = base
                    item["owner"] = owner_name
                    hooks.append(item)
                # 先到先得，但不截断：每个插件能装多少装多少，只受**自己段**
                # 剩余容量约束（留一格给段尾空串当界标）。
                room = text_cap[gi] - len(texts) - 1
                if room <= 0:
                    text_dropped += len(entry["texts"])
                    continue
                take = entry["texts"][:room]
                text_dropped += len(entry["texts"]) - len(take)
                texts.extend(take)
                texts.append("")
            groups.append((hooks, texts))

        # 槽号拼装：主段从 0、辅段从 HOST_HOOKS_PRIMARY 起，中间的空洞留 None
        out_hooks = [None] * HOST_MAX_HOOKS
        out_texts = [None] * HOST_MAX_TEXTS
        primary_hooks, primary_texts = groups[0]
        secondary_hooks, secondary_texts = groups[1]
        for i, hook in enumerate(primary_hooks):
            out_hooks[i] = hook
        for i, hook in enumerate(secondary_hooks):
            out_hooks[HOST_HOOKS_PRIMARY + i] = hook
        for i, text in enumerate(primary_texts):
            out_texts[i] = text
        for i, text in enumerate(secondary_texts):
            out_texts[HOST_TEXTS_PRIMARY + i] = text
        if dropped:
            names = ", ".join(f"{o}.{m}" for o, m in dropped[:6])
            # _layout 会被只读接口（hits / hook_status）反复调用，同一批丢弃
            # 每帧都打一遍会把日志刷爆。只在"丢的这批变了"时打一次。
            sig = tuple(dropped)
            if sig != getattr(self, "_dropped_sig", None):
                self._dropped_sig = sig
                more = f" 等 {len(dropped)} 条" if len(dropped) > 6 else ""
                self.debug(f"钩子分段容量不够，装不下的钩子被丢弃："
                           f"{names}{more} —— 检查各插件钩子总数", "warp")
        else:
            self._dropped_sig = None
        bands = tuple(
            gi for gi, group in enumerate(
                ([(n, e) for n, e in self._owners.items()
                  if _is_primary_owner(n)],
                 [(n, e) for n, e in self._owners.items()
                  if not _is_primary_owner(n)]))
            if group)   # 关掉的 owner 也要管段：全关 push 时才轮得到清自己的槽
        return out_hooks, out_texts, bands

    # ---------- 日志 ----------

    def log(self, message, owner=None):
        """按「这条日志属于哪个插件」加前缀。

        宿主是单例，``self.log_prefix`` 只反映第一个创建它的插件。一直用它，
        第二个插件的日志就全顶着第一个插件的名字（用户看到的是「NoGacha 显示成
        AutoBoom 格式」）。所以这里按当前 owner 现算前缀。
        """
        owner = owner or self._current_owner()
        log(message, f"[{owner}]", important=True)

    def debug(self, message, owner=None):
        """宿主内部调试日志：只有「调试模式」开启时输出。"""
        owner = owner or self._current_owner()
        debug_log(message, f"[{owner}]")

    # ---------- 共享内存 ----------

    def block(self):
        """打开（必要时创建）宿主共享内存，返回 SharedMap；已关闭则返回 None。"""
        if getattr(self, "_closed", False):
            return None
        if self._block is not None:
            if self._block._view and self._block._handle:
                return self._block
            self.debug('发现已关闭的共享映射缓存，重新打开')
            self._block = None

        def _init(cfg):
            cfg.magic = HOST_MAGIC
            cfg.version = HOST_VERSION
            cfg.enabled = 1 if self.enabled else 0
            cfg.dedupe_ms = self.dedupe_ms

        self._block = shm_open(
            self.map_name, HOST_MAP_BYTES, HostHeader,
            magic_field="magic", magic_value=HOST_MAGIC, init=_init,
        )
        if self._block is None:
            return None
        # 版本协商的响亮版：宿主 DLL 比这份 Python 老时（协议升过级、游戏里
        # 还是上个进程的 DLL），写进去的偏移全错，这里直接说明白。
        dll_version = int(self._block.cfg.version)
        if dll_version < HOST_VERSION:
            self._protocol_mismatch = True
            if not getattr(self, "_version_warned", False):
                self._version_warned = True
                self.log(f"宿主 DLL 协议 v{dll_version} 低于插件要求的 v{HOST_VERSION}，"
                         f"本次不挂钩子 —— 关掉游戏重启（旧进程里跑的还是旧 DLL）")
        else:
            self._protocol_mismatch = False
        self._write_config(self._block)
        return self._block

    def _write_config(self, block):
        """把钩子表、文案池、导出名表写进共享内存。

        v0.9.2 分段协议：只碰本实例 _owners 涉及的段（主段/辅段），别人的段
        一个字节都不动——成就观测子进程与主进程插件各自 push 互不覆盖。
        """
        base = block.address
        hdr = block.cfg
        if getattr(self, '_protocol_mismatch', False):
            # 旧 DLL 不认识新 flags。这里不能“什么都不写”——共享内存里可能还
            # 留着上一次配置的 block 钩子，旧 DLL 会继续拦原方法并返回 0，
            # 游戏文本就变成空白。先把本进程管理的钩子全部清空再按段写回。
            for entry in self._owners.values():
                if isinstance(entry, dict):
                    entry['hooks'] = []
        # 只要还有任何一个插件是开着的，宿主就继续工作。全关时**不写 0**：
        # 别的进程（另一个 Host 实例）可能还开着——写 0 会把人家一起停掉。
        # 关掉的插件自己的钩子段会被清空，行为上已经「停」了。
        if any(e["on"] for e in self._owners.values()):
            hdr.enabled = 1
        hdr.dedupe_ms = self.dedupe_ms

        hooks, texts, bands = self._layout()

        # 读取链按段各自重建：主段 0..95、辅段 96..127，游标各走各的
        read_base_slot = (0, HOST_READS_PRIMARY)
        read_used = [0, 0]
        read_addr = base + HOST_READ_OFFSET
        for gi, cap in enumerate((HOST_READS_PRIMARY,
                                  HOST_READ_MAX - HOST_READS_PRIMARY)):
            if gi in bands:
                ctypes.memset(
                    read_addr + read_base_slot[gi] * HOST_READ_SIZE,
                    0, cap * HOST_READ_SIZE)

        # 钩子表：只清只写自己段的槽
        for i in range(HOST_MAX_HOOKS):
            gi = 0 if i < HOST_HOOKS_PRIMARY else 1
            if gi not in bands:
                continue
            slot = base + HOST_HOOK_OFFSET + i * HOST_HOOK_SIZE
            # 先记下旧槽位：DLL 会把「一次性钩子已经触发过」的标记写回 flags
            # 的最高位。反复 push 配置时若把这个标记清掉，同一个一次性钩子
            # （例如 AutoBoom）会被重新武装、再触发一次。
            old_flags = ctypes.c_int32.from_address(
                slot + HostHook.flags.offset).value
            old_klass = _read_fixed(slot + HostHook.klass.offset, HOST_KLASS_LEN)
            old_method = _read_fixed(slot + HostHook.method.offset, HOST_METHOD_LEN)
            hook = hooks[i]
            old_argc = ctypes.c_int32.from_address(slot + HostHook.argc.offset).value
            same_entry = (hook is not None and not hook.get('_reset')
                          and old_klass == hook.get('klass', '')
                          and old_method == hook.get('method', '')
                          and old_argc == int(hook.get('argc', -1)))
            if same_entry:
                # 配置重推不能把原生线程递增的运行时计数清零；不要读回再写回，
                # 否则会覆盖读写间的新命中。保留 hits/blocked/path_scale 统计。
                ctypes.memset(slot, 0, HostHook.hits.offset)
                after = HostHook.blocked.offset + ctypes.sizeof(ctypes.c_int32)
                ctypes.memset(slot + after, 0,
                              HostHook.path_read_ok.offset - after)
            else:
                ctypes.memset(slot, 0, HOST_HOOK_SIZE)
            # v8：改写规则一并归零（同一段语义：这格钩子被清掉了，改写也得清）
            ctypes.memset(base + HOST_REWRITE_OFFSET + i * HOST_REWRITE_SIZE,
                          0, HOST_REWRITE_SIZE)
            hook = hooks[i]
            if hook is None:
                continue
            hook = dict(hook)
            # 声明式配置必须与 hook(block=..., guard=...) 使用相同协议编码。
            if hook.get('block'):
                hook['flags'] = int(hook.get('flags', 0)) | int(HF_BLOCK)
            if hook.get('guard') is not None:
                guard_slot, guard_value = list(hook['guard'])[:2]
                hook['guard_var'] = int(guard_slot)
                hook['guard_value'] = int(guard_value)
            if hook.get('guard_neg'):
                hook['flags'] = int(hook.get('flags', 0)) | int(HF_GUARD_NEG)
            # 声明式 dict 也能写 cache=(arg, 槽)，与 Host.hook(cache=...) 同一套
            # 语义（arg 0=self / 1..3=第几个参数）。原来 dict 路径只认
            # cache_arg/cache_slot 两个平铺键，传 cache= 元组会被静默丢掉 ——
            # 真机踩过：钩子装上了、事件也有了，对象槽永远空。
            if hook.get("cache") is not None:
                c_arg, c_slot = list(hook["cache"])[:2]
                hook.setdefault("cache_arg", int(c_arg))
                hook.setdefault("cache_slot", int(c_slot))
            # 声明式 dict 也能直接写 event=事件号，效果等同 Host.hook(event=...)：
            # 少了这一位，DLL 只数命中次数、不往事件队列里塞东西。
            if hook.get("event") is not None:
                hook["event_id"] = int(hook["event"])
                hook["actions"] = int(hook.get("actions", 0)) | HOST_ACT_EVENT
            _write_fixed(slot + HostHook.klass.offset,
                         hook.get("klass", ""), HOST_KLASS_LEN)
            _write_fixed(slot + HostHook.method.offset,
                         hook.get("method", ""), HOST_METHOD_LEN)
            _write_fixed(slot + HostHook.probe_class.offset,
                         hook.get("probe_class", ""), HOST_KLASS_LEN)
            _write_fixed(slot + HostHook.probe_method.offset,
                         hook.get("probe_method", ""), HOST_METHOD_LEN)
            for name, default in (("argc", 0), ("event_id", i), ("every", 1),
                                  ("chance", 100), ("actions", 0),
                                  ("flags", 0), ("hold_ms", 0), ("delay_ms", 0),
                                  ("guard_index", -1), ("guard_value", 0),
                                  ("probe_index", 0), ("probe_slot", -1),
                                  ("guard_var", -1), ("text_base", 0),
                                  ("cache_arg", -1), ("cache_slot", -1),
                                  ("when", HOST_WHEN_PRE),
                                  ("ret_kind", HOST_RET_VOID),
                                  ("ret_slot", -1), ("ret_const", 0),
                                  ("guard_self_off", -1),
                                  ("guard_self_value", 0),
                                  ("write_self_off", -1),
                                  ("write_self_value", 0),
                                  ("arg2_old", 0), ("arg2_new", 0),
                                  ("arg3_old", 0), ("arg3_new", 0),
                                  ("arg4_old", 0), ("arg4_new", 0)):
                value = hook.get(name, default)
                if name == "ret_kind" and isinstance(value, str):
                    # dict 配置路径与 hook() 关键字路径同一套叫法：
                    # 'int32' / 'float' 按名翻译，认不出按 VOID。
                    value = HOST_RET_NAMES.get(value.strip().lower(),
                                               HOST_RET_VOID)
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    value = default
                ctypes.c_int32.from_address(slot + getattr(HostHook, name).offset).value = value

            # 读取链：一条钩子最多占掉自己段里剩余的位置，写不下就少写几条
            reads = hook.get("reads") or ()
            if reads:
                rbase = read_base_slot[gi]
                room = (HOST_READ_MAX if gi == 0 else HOST_READ_MAX) - rbase \
                    - read_used[gi]
                take = min(len(reads), room)
                ctypes.c_int32.from_address(
                    slot + HostHook.read_base.offset).value = rbase + read_used[gi]
                ctypes.c_int32.from_address(
                    slot + HostHook.read_count.offset).value = take
                for j in range(take):
                    spec = dict(reads[j])
                    spec.setdefault("out", j)
                    at = read_addr + (rbase + read_used[gi] + j) * HOST_READ_SIZE
                    _encode_read(at, spec)
                read_used[gi] += take
            # v8：参数改写 —— (第几个参数, 从哪个对象槽取值)。
            # 声明式 dict 也能写 rewrite=(arg, slot)，和 hook(rewrite=...) 同义。
            rw = hook.get("rewrite")
            if rw:
                rw_arg, rw_slot = (list(rw) + [0, -1])[:2]
                try:
                    rw_arg, rw_slot = int(rw_arg), int(rw_slot)
                except (TypeError, ValueError):
                    rw_arg, rw_slot = 0, -1
                if rw_arg > 0 and rw_slot >= 0:
                    rw_at = base + HOST_REWRITE_OFFSET + i * HOST_REWRITE_SIZE
                    ctypes.c_int32.from_address(rw_at).value = rw_arg
                    ctypes.c_int32.from_address(rw_at + 4).value = rw_slot
            # 同一个钩子（类名与方法都没变）如果 DLL 已经标记过「触发过」，
            # 把标记补回去，一次性钩子才不会重复触发。
            if (old_flags & 0x100) and not hook.get("_reset"):
                same = (old_klass == hook.get("klass", "")
                        and old_method == hook.get("method", ""))
                if same:
                    addr = slot + HostHook.flags.offset
                    ctypes.c_int32.from_address(addr).value |= 0x100

        # 文案池：只写自己段的区间，别人的段不动
        text_base_slot = (0, HOST_TEXTS_PRIMARY)
        text_cap = (HOST_TEXTS_PRIMARY, HOST_MAX_TEXTS - HOST_TEXTS_PRIMARY)
        for gi in bands:
            for k in range(text_cap[gi]):
                i = text_base_slot[gi] + k
                slot = base + HOST_TEXTS_OFFSET + i * HOST_TEXT_SIZE
                value = texts[i]
                if value is None:
                    ctypes.memset(slot, 0, HOST_TEXT_SIZE)
                else:
                    _write_fixed(slot, value, HOST_TEXT_SIZE)

        # 导出名表：顺序错了会拿到别人的函数指针，所以统一走 ensure_exports，
        # 它内部负责把标准名映射成混淆名（这里必须传标准名，别再自己映射一遍）
        ensure_exports(block, HOST_EXPORT_ORDER, HOST_EXPORTS_OFFSET, HOST_NAME_MAX)
        ensure_exports(block, ["il2cpp_thread_detach"], HOST_THREAD_EXPORT_OFFSET, HOST_NAME_MAX)

    def hook(self, klass, method, argc=0, block=False, actions=None,
             probe=None, guard=None, event=None, reads=None, dedupe=False,
                 cache=None, rewrite=None, when=None, ret_kind=None,
                 ret_slot=None, ret_const=None, guard_neg=False,
                 field_guard=None, field_write=None,
                 arg_rewrites=None, float_arg_slot=None, ret_obj_slot=None,
                 ret_percent=False, ret_transform=None,
                 float_arg_transform=None, path_scale=None, text_map=False,
                 **extra):
        """登记一条钩子 —— 用法就是一次普通调用，不是填表格。

        ``klass`` / ``method`` 是要挂的方法（``argc`` 按「不含 this」数），
        ``block=True`` 表示拦下原方法，``probe=(类, 方法, 参数序号, 写到哪个槽)``
        表示顺手把某个参数对象的属性读进 ``vars[]``，
        ``guard=(槽号, 值)`` 表示那个槽等于该值时彻底放行，
        ``event=事件号`` 表示每次命中都往事件队列塞一条（见 :meth:`events`）。
        ``reads=[...]`` 是读取链列表，每项 ``(参数序号, 偏移链, 落点, 类型)``，
        引擎在命中时按链把值读出来写进事件的 a/b/c/d —— 见 :meth:`reads`。
        ``dedupe=True`` 加 ``reads=`` 表示「读出来的值跟上次一样就别投递」，
        挂在 ``FixedUpdate`` 这类每帧调用的方法上时必开，否则事件队列会被刷爆。
        ``cache=(参数序号, 槽号)`` 表示命中时把那个参数的指针留在对象槽里，
        之后可以用 ``arg=0x100+槽号`` 的读链从它出发，或者 :meth:`object_ptr`
        直接把地址拿出来 —— 这是老链路 `cache_self` 那类读法的通用版。
        ``rewrite=(参数序号, 槽号)`` 是 v8 的**改写**：命中时把第 N 个参数换成
        对象槽里的指针再调原函数（通常是先 ``make_str`` 好放进去的字符串）。
        它和 ``cache`` 方向相反 —— 一个把游戏的值取出来，一个把我们的值塞进去。
        ``when=1``（POST）表示事件在原函数调用**之后**发——构造函数里要读
        的字段是调用之后才填好的，必须配这个；带 ``ret_kind`` 时自动转 POST。
        ``ret_kind='int32'/'float'`` 让 thunk 按类型取返回值（int 在 RAX、
        float 在 XMM0），``ret_slot=格号`` 把返回值直出进事件的那一格；
        返回值是 Python 侧传名字，落盘前翻成 HOST_RET_* 常量。

        返回登记进去的那条 dict，方便调用方就地改。
        默认 ``actions=0``：只拦、只看，不弹窗 —— 要弹什么由 Python 自己调
        :meth:`popup`。
        """
        owner = self._current_owner()
        entry = self._owners.get(owner)
        if entry is None:
            entry = {"hooks": [], "texts": [], "on": True,
                     "menu_labels": self.menu_labels}
            self._owners[owner] = entry
        item = {"klass": klass, "method": method, "argc": int(argc),
                "actions": 0 if actions is None else int(actions)}
        if block:
            item["flags"] = int(extra.pop("flags", 0)) | int(HF_BLOCK)
        if dedupe:
            item["flags"] = int(extra.pop("flags", item.get("flags", 0))) | int(HF_DEDUPE)
        if text_map:
            item["flags"] = int(extra.pop("flags", item.get("flags", 0))) | int(HF_TEXT_MAP)
        if probe is not None:
            p_class, p_method, p_index, p_slot = (list(probe) + [0, 0])[:4]
            if int(p_slot) in (6, 7):
                # vars[6]/vars[7] 是命令通道的返回值/输出槽，探针写进去会在
                # 命令执行的窗口里互相踩 —— 探针换一格。
                log(f"probe_slot={p_slot} 与命令通道冲突（6/7 保留），忽略该探针",
                    "[WarpHook.host]")
            else:
                item.update({"probe_class": p_class, "probe_method": p_method,
                             "probe_index": int(p_index), "probe_slot": int(p_slot)})
        if guard is not None:
            g_slot, g_value = list(guard)[:2]
            item.update({"guard_var": int(g_slot), "guard_value": int(g_value)})
        if event is not None:
            item["event_id"] = int(event)
            item["actions"] = int(item.get("actions", 0)) | HOST_ACT_EVENT
        if cache is not None:
            c_arg, c_slot = list(cache)[:2]
            item.update({"cache_arg": int(c_arg), "cache_slot": int(c_slot)})
        if rewrite is not None:
            # v8：(第几个参数, 从哪个对象槽取值)。槽里通常是 make_str 放好的
            # il2cpp String —— 命中时宿主把那个形参换成它，游戏拿到的就是
            # 我们想要的值，不用自己再去调游戏方法。
            r_arg, r_slot = (list(rewrite) + [0, -1])[:2]
            item["rewrite"] = (int(r_arg), int(r_slot))
        if when is not None:
            item["when"] = int(when)
        if ret_kind is not None:
            if isinstance(ret_kind, str):
                ret_kind = HOST_RET_NAMES.get(ret_kind.strip().lower(),
                                              HOST_RET_VOID)
            item["ret_kind"] = int(ret_kind)
            if int(ret_kind) != HOST_RET_VOID:
                item.setdefault("when", HOST_WHEN_POST)
        if ret_slot is not None:
            item["ret_slot"] = int(ret_slot)
        if ret_const is not None:
            # v15：BLOCK 时写回 RAX 的常量（默认 0，沿用旧语义「拦成 0」）。
            item["ret_const"] = int(ret_const)
        if field_guard is not None:
            g_off, g_value = (list(field_guard) + [0, 0])[:2]
            item["guard_self_off"] = int(g_off)
            item["guard_self_value"] = int(g_value)
        if field_write is not None:
            w_off, w_value = (list(field_write) + [0, 0])[:2]
            item["write_self_off"] = int(w_off)
            item["write_self_value"] = int(w_value)
        if arg_rewrites:
            for arg_rw in arg_rewrites:
                idx, old, new = list(arg_rw)[:3]
                idx = int(idx)
                if idx not in (2, 3, 4):
                    continue
                item[f"arg{idx}_old"] = int(old)
                item[f"arg{idx}_new"] = int(new)
        if float_arg_slot is not None:
            # 把 XMM0 的第一个 float 形参位模式写进 vars[slot]
            slot = int(float_arg_slot)
            if 0 <= slot < HOST_VAR_COUNT:
                item["flags"] = int(item.get("flags", 0)) | int(HF_READ_FLOAT_ARG)
                item["probe_slot"] = slot
        if ret_obj_slot is not None:
            # BLOCK 时把对象槽里的指针写回 RAX（字符串/对象返回值）
            slot = int(ret_obj_slot)
            if 0 <= slot < HOST_OBJECT_COUNT:
                item["flags"] = int(item.get("flags", 0)) | int(HF_RET_OBJ_SLOT)
                item["ret_const"] = slot
        if ret_percent:
            # BLOCK 时把 float_arg_slot 里的比率格式化成 "XX.X%" 字符串返回
            item["flags"] = int(item.get("flags", 0)) | int(HF_RET_FMT_PERCENT)
        if ret_transform is not None:
            # POST 改写 int 返回值：(delta, scale)，ret = ret * scale/100 + delta。
            delta, scale = list(ret_transform)[:2]
            item["flags"] = int(item.get("flags", 0)) | int(HF_RET_TRANSFORM)
            item["ret_const"] = int(delta)
            item["ret_slot"] = int(scale)
        if float_arg_transform is not None:
            # 放行前改写 XMM0 的第一个 float 形参：(delta, scale)。
            delta, scale = list(float_arg_transform)[:2]
            item["flags"] = int(item.get("flags", 0)) | int(HF_FLOAT_ARG_TRANSFORM)
            item["ret_const"] = int(delta)
            item["ret_slot"] = int(scale)
        if path_scale is not None:
            # 按 reads[0] 读 float、乘百分比、按同链写回；倍率放 ret_slot。
            item["flags"] = int(item.get("flags", 0)) | int(HF_PATH_SCALE)
            item["ret_slot"] = int(path_scale)
        if guard_neg:
            item["flags"] = int(item.get("flags", 0)) | int(HF_GUARD_NEG)
        if reads:
            item["reads"] = list(reads)
        item.update(extra)
        entry["hooks"].append(item)
        self._sync_view(owner)
        return item

    def clear_hooks(self):
        """清空本插件登记的钩子（重新声明前调一次）。"""
        owner = self._current_owner()
        entry = self._owners.get(owner)
        if entry is not None:
            entry["hooks"] = []
        return self

    def hooks(self):
        """本插件当前登记的钩子（副本，改它不会影响宿主配置）。"""
        owner = self._current_owner()
        entry = self._owners.get(owner) or {}
        return [dict(h) for h in entry.get("hooks", [])]

    def configure(self, hooks=None, texts=None, dedupe_ms=None):
        """改钩子表 / 文案池，下次 :meth:`push` 生效。

        插件在设置面板里改完参数后调 ``configure(...)`` + ``push()`` 即可，
        不用重建 Host —— 重建会丢掉已注入的状态与心跳线程。
        """
        owner = self._current_owner()
        entry = self._owners.get(owner)
        if entry is None:
            entry = {"hooks": [], "texts": [], "on": True}
            self._owners[owner] = entry
        if hooks is not None:
            entry["hooks"] = [dict(h) for h in hooks]
        if texts is not None:
            entry["texts"] = [str(t) for t in texts]
        if dedupe_ms is not None:
            self.dedupe_ms = int(dedupe_ms)
        self._sync_view(owner)
        return self

    def push(self, enabled=None):
        """把当前配置刷进共享内存（改完设置调一次即可，宿主立刻生效）。"""
        block = self.block()
        if block is None:
            return "共享内存不可用"
        if enabled is not None:
            owner = self._current_owner()
            entry = self._owners.get(owner)
            if entry is not None:
                entry["on"] = bool(enabled)
            self.enabled = bool(enabled)
        self._write_config(block)
        if getattr(self, '_protocol_mismatch', False):
            return "宿主 DLL 协议过旧，请关闭游戏后更新 WarpHook 并重启"
        return "已生效" if self.enabled else "已停用"

    def mapped_texts(self):
        """读回共享内存里已装填的文案池（非空项）。"""
        block = self.block()
        if block is None:
            return []
        base = block.address + HOST_TEXTS_OFFSET
        result = []
        for i in range(HOST_MAX_TEXTS):
            item = _read_fixed(base + i * HOST_TEXT_SIZE, HOST_TEXT_SIZE)
            if item:
                result.append(item)
        return result

    def read_mapped(self):
        """宿主已填好的 il2cpp 导出名数量（排错用）。"""
        block = self.block()
        if block is None:
            return 0
        base = block.address + HOST_EXPORTS_OFFSET
        return sum(1 for i in range(HOST_EXPORT_COUNT)
                   if _read_fixed(base + i * HOST_NAME_MAX, HOST_NAME_MAX))

    # ---------- 注入 ----------

    def dll_path(self):
        """当前版本宿主 DLL 的绝对路径。

        发布包里的文件名是 ``WarpHost_<version>.dll``。这里优先按
        ``addon_info.json`` 的版本拼名；找不到时退回目录里版本最高的
        版本化 DLL，最后兼容旧安装的固定名 ``warp_host.dll``。
        """
        root = _warp_dir()
        version = str(getattr(env, 'WARP_HOOK_VERSION', '') or '').strip()
        if version:
            named = os.path.join(
                root, f"{HOST_DLL_PREFIX}{version}{HOST_DLL_SUFFIX}")
            if os.path.isfile(named):
                return named
        candidates = _local_versioned_dlls()
        if candidates:
            return os.path.join(root, candidates[0])
        return os.path.join(root, HOST_DLL_NAME)

    def _cleanup_old_dlls(self, current_name):
        """删除目录里不再使用的旧版本 DLL；被游戏占用就留到下次。"""
        root = _warp_dir()
        keep = os.path.basename(str(current_name)).lower()
        for name in _local_versioned_dlls():
            if name.lower() == keep:
                continue
            try:
                os.remove(os.path.join(root, name))
                self.debug(f"已清理旧版宿主 DLL {name}")
            except OSError:
                pass
        legacy = os.path.join(root, HOST_DLL_NAME)
        if keep != HOST_DLL_NAME.lower() and os.path.isfile(legacy):
            try:
                os.remove(legacy)
                self.debug(f"已清理旧版宿主 DLL {HOST_DLL_NAME}")
            except OSError:
                pass

    def inject_now(self, wait=False, stop_event=None):
        """找到游戏、把当前版本的宿主 DLL 注进去。"""
        dll = self.dll_path()
        if not os.path.isfile(dll):
            self.log(f"注入失败：找不到宿主 DLL {dll}")
            return False

        stop = stop_event or threading.Event()
        pid = find_game_pid()
        if pid is None:
            if not wait:
                self.log("注入中止：没有找到运行中的游戏")
                return False
            self.debug("等待游戏启动…")
            pid = wait_for_game(stop_event=stop)
            if pid is None:
                self.log("注入中止：等待游戏超时")
                return False

        if not wait_for_gameassembly(pid, stop_event=stop):
            self.log("注入中止：等待 GameAssembly.dll 超时")
            return False

        if not wait_for_injection_delay(
                stop,
                on_wait=lambda seconds: self.debug(f"注入延时 {seconds:g} 秒")):
            self.debug("注入中止：延时等待已取消")
            return False

        self.push()

        # 宿主是进程内唯一的 DLL：一个插件注入过就够了。两个插件可能同时
        # 走完 wait_for_gameassembly，所以判定 + 注入要在同一把锁里做。
        # 同名 LoadLibrary 只会增加引用计数、不会重读文件，所以必须按模块名
        # 判断进程里实际跑的是哪一版；发现旧版就拒绝再注入第二份，避免两个
        # 宿主同时写同一块共享内存。
        owner = self._current_owner()
        current = os.path.basename(dll)
        with _INJECT_LOCK:
            modules = [name for name in loaded_modules(pid)
                       if _is_warp_host_module(name)]
            if any(name.lower() == current.lower() for name in modules):
                self.debug("宿主已在运行，跳过重复注入", owner=owner)
                return True
            if modules:
                self.log(
                    f"游戏里已加载旧版 WarpHook（{', '.join(modules)}），"
                    f"不重复注入 {current}；关闭游戏后启动器会自动使用新版本",
                    owner=owner)
                return False
            self._cleanup_old_dlls(current)
            ok, message = inject_dll(pid, dll)
        if not ok:
            self.log(f"注入失败：{message}")
            return False

        self.log(f"注入成功：{message}")
        return True

    # ---------- 状态 ----------

    def _own_hits(self, cfg, owner=None, method=None, blocked=False):
        """本插件自己的钩子被命中多少次。

        header 上的 evt_count 是全局的，被每帧调用的钩子（AutoBoom 的
        FixedUpdate）一刷就是几千，放进插件状态行只会让人误会。

        ``method`` 只看某一个方法对应的钩子；``blocked`` 为真时读
        ``blocked`` 计数（真的把原方法拦下来的次数，参数门放行那次不算）。
        """
        owner = owner or self._current_owner()
        off = HostHook.blocked.offset if blocked else HostHook.hits.offset
        total = 0
        base = ctypes.addressof(cfg) + HOST_HOOK_OFFSET
        hooks, _, _ = self._layout()
        for i, hook in enumerate(hooks):
            if hook is None:
                continue
            if hook.get("owner") != owner:
                continue
            if method is not None and hook.get("method") != method:
                continue
            slot = base + i * HOST_HOOK_SIZE
            total += ctypes.c_int32.from_address(slot + off).value
        return total

    def events(self, limit=None):
        """把事件队列里攒下的条目读走，读的同时推进 tail。

        钩子登记时写 ``event=事件号``（或手动 ``actions |= HOST_ACT_EVENT``），
        引擎每命中一次就往环形队列塞一条，DLL 侧不关心谁在读、读多快；
        队列满了丢最旧的，所以这里读到的是「最近的一批」。

        返回 ``[{'id', 'hook', 'tick', 'a', 'b', 'c', 'd'}, ...]``，
        ``a/b/c`` 是这次命中的第 1~3 个参数（截成 32 位），``d`` 是 ``vars[0]``。
        """
        block = self.block()
        if block is None:
            return []
        base = block.address
        ctrl = ctypes.cast(base + HOST_EV_CTRL_OFFSET,
                           ctypes.POINTER(ctypes.c_int32 * 4)).contents
        head = int(ctrl[0])
        tail = int(ctrl[1])
        # ctrl[2] 是引擎侧累计丢弃数：环形队列被读侧追不上时会覆盖最旧的。
        # 差值累到 self.events_lost 上，成就那边才分得清「没发生」与「漏了」。
        dropped = int(ctrl[2])
        if dropped > self._dropped_seen:
            self.events_lost += dropped - self._dropped_seen
            self._dropped_seen = dropped
        if head <= tail:
            return []
        take = head - tail
        if limit is not None:
            take = min(take, max(0, int(limit)))
        if take <= 0:
            return []
        out = []
        for i in range(take):
            index = (tail + i) % HOST_EVENT_COUNT
            slot = ctypes.cast(base + HOST_EVENTS_OFFSET + index * HOST_EVENT_SIZE,
                               ctypes.POINTER(HostEvent)).contents
            out.append({
                "id": int(slot.id), "hook": int(slot.hook), "tick": int(slot.tick),
                "a": int(slot.a), "b": int(slot.b), "c": int(slot.c),
                "d": int(slot.d), "e": int(slot.e), "f": int(slot.f),
                "g": int(slot.g), "h": int(slot.h), "i": int(slot.i),
                "j": int(slot.j), "k": int(slot.k), "l": int(slot.l),
            })
        ctrl[1] = tail + take
        return out

    def hits(self, method=None, blocked=False, owner=None):
        """本插件钩子的命中次数。

        ``hits()`` 是所有钩子；``hits(method='OnGachaSelected', blocked=True)``
        是「这个钩子真的拦下来几次」——插件拿它当事件计数，看到数字变大就知道
        刚刚发生了一件事，然后用自己的代码决定接下来干什么。这里只读已打开的
        共享映射；状态查询不能隐式重写整张配置表或触发 hook 重装。
        """
        block = getattr(self, "_block", None)
        if (block is None or not getattr(block, "_view", None)
                or not getattr(block, "_handle", None)):
            return 0
        return self._own_hits(block.cfg, owner, method, blocked)

    def _overlay_block(self):
        """取得可用的共享映射，并拦住协议版本不匹配的旧 DLL。

        Returns:
            SharedMap | None: 映射可用且协议版本一致时返回映射，否则返回 None。
        """
        block = getattr(self, "_block", None)
        if (block is None or not getattr(block, "_view", None)
                or not getattr(block, "_handle", None)):
            block = self.block()
        if block is None or getattr(self, "_protocol_mismatch", False):
            return None
        return block

    def _overlay_owner(self, owner=None):
        """解析外绘操作使用的插件归属名。

        Args:
            owner: 显式传入的 owner；为 None 时按当前线程/调用栈识别。

        Returns:
            str: 非空的插件归属名。
        """
        if owner is None:
            return str(self._current_owner())
        return str(owner)

    def _overlay_merge(self, ov, existing, owner_name, panels):
        """把当前插件的面板合并进现有声明区，保留其他插件的面板。

        Args:
            ov: 外绘声明区视图。
            existing: 合并前从声明区读出的全部面板。
            owner_name: 当前插件归属名。
            panels: 当前插件新的完整面板列表（已规范化）。
        """
        others = [p for p in existing if p.get("owner") != owner_name]
        old_positions = [i for i, p in enumerate(existing)
                         if p.get("owner") == owner_name]
        insert_at = old_positions[0] if old_positions else len(others)
        if insert_at > len(others):
            insert_at = len(others)
        for item in panels:
            item["owner"] = owner_name
        merged = others[:insert_at] + list(panels) + others[insert_at:]
        if len(merged) > HOST_OVERLAY_MAX_PANELS:
            dropped = len(merged) - HOST_OVERLAY_MAX_PANELS
            merged = merged[:HOST_OVERLAY_MAX_PANELS]
            self.debug(f"外绘面板超过 {HOST_OVERLAY_MAX_PANELS} 个，"
                       f"已丢弃 {dropped} 个", f"[{owner_name}]")
        _write_overlay_panels(ov, merged)
        ov.request_seq = int(ov.request_seq) + 1

    def _overlay_modify(self, block, owner_name, transform):
        """在锁内读改写当前插件的面板集合，并保留其他插件面板。

        Args:
            block: 可用的共享映射。
            owner_name: 当前插件归属名。
            transform: 接收当前插件面板列表并返回新列表；返回 None 表示放弃写入。

        Returns:
            bool: 实际写入返回 True；映射失败或放弃写入返回 False。
        """
        with _OVERLAY_LOCK:
            ov = HostOverlay.from_address(block.address + HOST_OVERLAY_OFFSET)
            existing = _read_overlay_panels(ov)
            owner_panels = [dict(p) for p in existing
                            if p.get("owner") == owner_name]
            new_panels = transform(owner_panels)
            if new_panels is None:
                return False
            self._overlay_merge(ov, existing, owner_name,
                                [_normalize_overlay_panel(p, i)
                                 for i, p in enumerate(new_panels)])
            return True

    def overlay_apply(self, panels, owner=None):
        """用本插件的新面板集合替换声明区里属于本插件的分页。

        其他插件的分页（及其行内容、控件状态）保持不动。

        Args:
            panels: list[dict]，每项 ``{id,title,x,y,w,h,visible,rows:[...]}``；
                row: ``{kind,id,text,ival}``，kind 可用 int 或
                text/sep/check/button/label。
            owner: 可选插件归属名；默认按当前线程/调用栈识别。

        Returns:
            bool: 共享映射可用且协议匹配时返回 True。
        """
        block = self._overlay_block()
        if block is None:
            return False
        owner_name = self._overlay_owner(owner)
        normalized = [_normalize_overlay_panel(p, i)
                      for i, p in enumerate(list(panels or []))]
        return self._overlay_modify(block, owner_name,
                                    lambda _current: normalized)

    def overlay_register(self, panel, owner=None):
        """增量注册或替换本插件的一个分页，保留本插件其他分页。

        Args:
            panel: 单个面板 dict，格式同 :meth:`overlay_apply` 的每项。
            owner: 可选插件归属名；默认按当前线程/调用栈识别。

        Returns:
            bool: 写入成功返回 True。
        """
        block = self._overlay_block()
        if block is None:
            return False
        owner_name = self._overlay_owner(owner)
        item = _normalize_overlay_panel(panel, 0)

        def transform(owner_panels):
            out = []
            replaced = False
            for old in owner_panels:
                if int(old.get("id") or 0) == int(item["id"]):
                    out.append(dict(item))
                    replaced = True
                else:
                    out.append(old)
            if not replaced:
                out.append(dict(item))
            return out

        return self._overlay_modify(block, owner_name, transform)

    def overlay_update(self, panel_id, rows=None, owner=None, **changes):
        """更新本插件某个分页的行或几何字段，保留其他分页与插件。

        Args:
            panel_id: 插件内原始 panel id。
            rows: 可选的新行列表；为 None 时保持原行不变。
            owner: 可选插件归属名；默认按当前线程/调用栈识别。
            **changes: 可选的 ``title/x/y/w/h/visible`` 字段更新。

        Returns:
            bool: 找到并更新成功返回 True。
        """
        block = self._overlay_block()
        if block is None:
            return False
        owner_name = self._overlay_owner(owner)

        def transform(owner_panels):
            out = []
            found = False
            for old in owner_panels:
                if int(old.get("id") or 0) != int(panel_id):
                    out.append(old)
                    continue
                merged = dict(old)
                for key in ("title", "visible", "x", "y", "w", "h"):
                    if key in changes:
                        merged[key] = changes[key]
                if rows is not None:
                    merged["rows"] = rows
                out.append(_normalize_overlay_panel(merged, 0))
                found = True
            if not found:
                return None
            return out

        return self._overlay_modify(block, owner_name, transform)

    def overlay_unregister(self, panel_id, owner=None):
        """移除本插件的一个分页，保留本插件其他分页与其他插件分页。

        Args:
            panel_id: 插件内原始 panel id。
            owner: 可选插件归属名；默认按当前线程/调用栈识别。

        Returns:
            bool: 找到并移除成功返回 True。
        """
        block = self._overlay_block()
        if block is None:
            return False
        owner_name = self._overlay_owner(owner)

        def transform(owner_panels):
            out = [p for p in owner_panels
                   if int(p.get("id") or 0) != int(panel_id)]
            if len(out) == len(owner_panels):
                return None
            return out

        return self._overlay_modify(block, owner_name, transform)

    def overlay_find_panels(self, owner=None):
        """读取当前声明区的分页列表，可按插件归属过滤。

        Args:
            owner: 可选插件归属名；为 None 时返回全部插件分页。

        Returns:
            list[dict]: 每项含 ``owner/id/visible/x/y/w/h/title/rows``；
            映射不可用时返回空列表。
        """
        block = self._overlay_block()
        if block is None:
            return []
        with _OVERLAY_LOCK:
            ov = HostOverlay.from_address(block.address + HOST_OVERLAY_OFFSET)
            items = _read_overlay_panels(ov)
        if owner is not None:
            owner_name = str(owner)
            items = [p for p in items if p.get("owner") == owner_name]
        return items

    def overlay_clear(self, owner=None):
        """清空本插件登记的声明分页，不影响其他插件的分页。

        Args:
            owner: 可选插件归属名；默认按当前线程/调用栈识别。

        Returns:
            bool: 写入成功返回 True。
        """
        return self.overlay_apply([], owner=owner)

    def overlay_poll_event(self, owner=None):
        """读取宿主回传给本插件的外绘控件事件。

        先核对事件面板的归属：属于其他插件或已不存在的面板时返回 None
        且不写 event_ack，让对应插件仍能取走事件。

        Args:
            owner: 可选插件归属名；默认按当前线程/调用栈识别。

        Returns:
            dict | None: 新事件 ``{panel,row,kind,value,seq}``，其中 panel
            已还原为插件内原始 id；没有本插件的新事件返回 None。
        """
        block = self._overlay_block()
        if block is None:
            return None
        owner_name = self._overlay_owner(owner)
        with _OVERLAY_LOCK:
            ov = HostOverlay.from_address(block.address + HOST_OVERLAY_OFFSET)
            seq = int(ov.event_seq)
            if seq == int(ov.event_ack):
                return None
            gid = int(ov.event_panel)
            target = None
            if gid:
                count = max(0, min(int(ov.panel_count),
                                   HOST_OVERLAY_MAX_PANELS))
                for slot in range(count):
                    if int(ov.panels[slot].id) != gid:
                        continue
                    meta = ov.owners[slot]
                    if int(meta.used):
                        target = (_overlay_text(meta.owner),
                                  int(meta.local_id))
                    break
            if target is None or target[0] != owner_name:
                return None
            ov.event_ack = seq
            return {"panel": target[1], "row": int(ov.event_row),
                    "kind": int(ov.event_kind), "value": int(ov.event_value),
                    "seq": seq}

    def hook_status(self, owner=None):
        """只读已打开的映射，返回本 owner 每条入口的真实安装与拦截计数。

        不打开映射、不推配置、不解析导出，适合诊断而不触发初始化。
        """
        block = getattr(self, '_block', None)
        if block is None:
            return []
        owner = owner or self._current_owner()
        hooks, _, _ = self._layout()
        rows = []
        for index, hook in enumerate(hooks):
            if not hook or hook.get('owner') != owner:
                continue
            row = HostHook.from_address(block.address + HOST_HOOK_OFFSET
                                        + index * HOST_HOOK_SIZE)
            guard = int(row.guard_var)
            rows.append({'klass': hook['klass'], 'method': hook['method'],
                         # 协议没有逐入口 installed/error，不以配置存在冒充安装成功。
                         'installed': None,
                         'flags': int(row.flags), 'hits': int(row.hits),
                         'blocked': int(row.blocked), 'guard_var': guard,
                         'path_read_ok': int(row.path_read_ok),
                         'path_read_fail': int(row.path_read_fail),
                         'path_write_ok': int(row.path_write_ok),
                         'path_write_fail': int(row.path_write_fail),
                         'guard_value': int(row.guard_value),
                         'guard_current': int(block.cfg.vars[guard])
                         if 0 <= guard < HOST_VAR_COUNT else None})
        return rows

    def status(self, owner=None):
        """读宿主状态，返回 dict。"""
        owner = owner or self._current_owner()
        block = self.block()
        result = {
            "ready": block is not None,
            "enabled": self.enabled,
            "hooked": False,
            "status": 0,
            "status_text": "未连接",
            "last_error": 0,
            "last_error_text": "",
            "evt_count": 0,
            "fired": 0,
            "hook_installed": 0,
            "hook_total": len(self._view_hooks),
            "ga_found": 0,
            "popup_ok": False,
            "host_pid": 0,
            "log_tail": "",
        }
        entry = self._owners.get(owner)
        if entry is not None:
            result["enabled"] = bool(entry["on"])
            result["hook_total"] = len(entry["hooks"])
        if block is None:
            return result
        cfg = block.cfg
        result.update({
            "hooked": bool(cfg.hooked),
            "status": int(cfg.status),
            "status_text": HOST_STATUS_TEXT.get(int(cfg.status), "未知"),
            "last_error": int(cfg.last_error),
            "last_error_text": HOST_ERROR_TEXT.get(int(cfg.last_error), ""),
            "evt_count": self._own_hits(cfg, owner),
            "fired": int(cfg.fired),
            "hook_installed": int(cfg.hook_installed),
            "hook_total": int(cfg.hook_total) or len(self._view_hooks),
            "ga_found": int(cfg.ga_found),
            "popup_ok": bool(cfg.popup_ok),
            "host_pid": int(cfg.host_pid),
            "log_tail": _read_fixed(ctypes.addressof(cfg) + HostHeader.log_tail.offset,
                                    HOST_LOG_LEN),
        })
        # hook_total / enabled 必须按「问的人」算：上面的 update 用的是
        # cfg.hook_total（整块宿主的总数）和最近一次 _sync_view 的结果。
        entry = self._owners.get(owner)
        if entry is not None:
            result["enabled"] = bool(entry["on"])
            result["hook_total"] = len(entry["hooks"])
        return result

    def status_line(self, st=None):
        """一行中文状态，给菜单与日志用。"""
        st = st or self.status()
        if not st.get("ready"):
            return "宿主未连接"
        if st.get("last_error_text"):
            return f"出错：{st['last_error_text']}"
        if st.get("hooked"):
            return (f"{st['status_text']}（{st['hook_installed']}/{st['hook_total']}），"
                    f"命中 {st['evt_count']} 次，触发 {st['fired']} 次")
        return st.get("status_text") or "未知状态"

    # ---------- 监视 ----------

    # ---------- 单步原语（插件自己决定什么时候调）----------

    def close(self):
        """关掉映射视图并标记这个 Host 已关闭。不碰任何线程 —— 线程归插件自己管。

        ``_closed`` 是必需的：``block()`` 是惰性打开的，只把 ``_block`` 置空的话，
        一个还在跑的后台线程下一次 ``beat()`` 就会把映射重新建起来；而卸载流程紧接
        着已经把 ``base._maps`` 里那块解除映射了 —— 线程随后读到释放的内存，就是
        进程级 AV（没有 traceback，启动器直接消失）。关掉之后 ``block()`` 一律返回
        ``None``，调用方只会拿到 ``False`` 或异常，不会再碰已释放的地址。
        """
        self._closed = True
        self._block = None

    def release_soft_locks(self):
        """把所有 `HF_SOFT_LOCK` 钩子的 guard 写回「放行」。

        v29 起 DLL 不再因启动器断开自动释放软锁，所以启动器退出前由这里
        统一收尾：正常卸载、无头退出、强制关闭程序都会先走一遍插件
        `on_unload`，避免主菜单/战斗 BGM 锁留在游戏进程里。
        """
        block = self.block()
        if block is None:
            return 0
        released = 0
        for entry in self._owners.values():
            if not isinstance(entry, dict):
                continue
            for hook in entry.get("hooks", []) or []:
                if not isinstance(hook, dict):
                    continue
                if not (int(hook.get("flags", 0)) & int(HF_SOFT_LOCK)):
                    continue
                guard = hook.get("guard")
                if not guard:
                    continue
                try:
                    slot, value = list(guard)[:2]
                    slot = int(slot)
                    value = int(value)
                except (TypeError, ValueError):
                    continue
                if 0 <= slot < HOST_VAR_COUNT:
                    block.cfg.vars[slot] = value
                    released += 1
        return released

    def beat(self):
        """保留接口：v29 起心跳不再参与存活判定，也不写共享内存。"""
        return True

    def poll(self, owner=None):
        """读一次宿主状态。调不调、多久调一次、怎么播报，都由插件决定。

        ``owner`` 不传时按调用栈反查；后台线程里没有插件的栈帧，务必自己传
        —— 否则命中数会读到别的插件那一份（恒为 0）。
        """
        return self.status(owner=owner)

    # ---- 主动命令：一行调用就让游戏做事 ---------------------------------
    def set_var(self, index, value):
        """写共享内存 ``vars[index]`` —— guard 钩子的开关就用这个。

        guard 钩子（``hook(..., guard=(槽号, 值))``）在宿主侧比对这个槽：
        相等就放行原调用，不等才执行 block/rewrite。于是「锁的开/关」只是
        一次内存写入，不用每回合重推钩子表。
        """
        block = self.block()
        if block is None:
            return False
        block.cfg.vars[int(index)] = int(value)
        return True

    def object_ptr(self, slot):
        """读对象槽里缓存的指针（钩子配了 ``cache=(arg, slot)`` 才会有值）。

        对象槽是「先记住对象在哪儿，回头再摸」的通用版：老链路里
        ``cache_self`` / ``cache_arg1`` 那几种读法就是靠它工作的 ——
        钩子命中时把 self 或某个参数存进槽里，采样线程隔一会儿再来读。

        槽里只有裸指针，不带引用计数：两次读取之间对象可能已经销毁，所以
        拿到的地址随时可能失效。要读内容请用读取链（``arg=0x100+槽号``），
        那条路上每一步都有 ``warp_can_read`` 校验；直接按地址读要自己当心。
        """
        slot = int(slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        block = self.block()
        if block is None:
            return 0
        addr = block.address + HOST_OBJECTS_OFFSET + slot * HOST_OBJECT_SIZE
        return int(ctypes.c_uint64.from_address(addr).value)

    def put_slot(self, slot, ptr):
        """把裸指针直接写进对象槽（调试用，不挂 GC 句柄）。

        对象必须由游戏自己持有，否则下一次 GC 就可能把它收走。只用于
        「已经有一个有效模型指针，想临时塞进槽里调方法」这种场合。
        """
        slot = int(slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        block = self.block()
        if block is None:
            return False
        addr = block.address + HOST_OBJECTS_OFFSET + slot * HOST_OBJECT_SIZE
        ctypes.c_uint64.from_address(addr).value = int(ptr) & 0xFFFFFFFFFFFFFFFF
        return True

    @_command_transaction
    def read(self, slot, chain, kind="int", timeout=2.0, default=None,
             detail=False):
        """让游戏主线程代读：从第 slot 个对象槽出发，按链读一个值。

        **v7 起，插件读游戏对象一律走这里。** ``read_object`` 是在启动器进程里
        对本进程地址空间裸读，游戏对象的指针在别的进程里，裸读轻则读到垃圾、
        重则直接段错误（0.9.8 真机实测 exit 139）。这条命令把读链写进 MAP 尾部
        那一条 ``WARP_READ``，由 DLL 在游戏主线程上跑 ``warp_read_chain``，
        结果经 ``vars[6]`` 回来 —— 全程在游戏进程里，不会崩。

        链的写法与 ``reads=`` 完全一致（可以写 ``{'dict': 'iter'}``：遍历链在
        代读里只回报活跃数，不展开）；``detail=True`` 时返回
        ``{"value":..., "total":..., "ok":...}``，``total`` 是遍历链的活跃数。
        读不到（槽空 / 对象已销毁 / 链走岔）返回 ``default``。
        """
        slot = int(slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        block = self.block()
        if block is None:
            return default if not detail else {"value": default,
                                               "total": 0, "ok": False}
        # 通道被读命令挤满时，插进去只会一起排队两秒再超时，顺带把弹窗
        # 这种必须成功的命令挡在门外。这一拍直接返回默认值，下一拍再来。
        if command_quiet() or self.channel_busy():
            reason = "有弹窗在等" if command_quiet() else "通道忙"
            return (default if not detail
                    else {"value": default, "total": 0, "ok": False,
                          "reason": reason})
        spec = {"arg": 0, "kind": kind, "out": 0, "off": list(chain or ())}
        _encode_read(block.address + HOST_CMD_READ_OFFSET, spec)
        msg = self._command(CMD_READ, slot=slot, timeout=timeout)
        ok = (msg == CMD_RES_NAMES.get(0, "已执行"))
        bits = int(block.cfg.vars[6]) & 0xFFFFFFFF
        total = int(block.cfg.vars[7])
        if isinstance(kind, str) and kind.strip().lower() == "float":
            value = struct.unpack("<f", struct.pack("<I", bits))[0]
        elif isinstance(kind, str) and kind.strip().lower() in ("int", "obscured"):
            # int 落点在 C 侧是有符号的，按 32 位补码还原，别把 -1 读成 42 亿。
            value = ctypes.c_int32(bits).value
        else:
            value = bits
        if not ok:
            value = default
        if detail:
            return {"value": value, "total": total, "ok": ok, "reason": msg}
        return value

    def read_local(self, slot, chain, kind="int"):
        """在**本进程**里裸读（只对同进程地址有效，跨进程必崩）。

        留给诊断和单测用；插件要读游戏对象请用 :meth:`read`。
        """
        ptr = self.object_ptr(slot)
        if not ptr:
            return None
        return read_chain(ptr, chain, kind)

    def read_object(self, slot, chain, kind="int", timeout=2.0, default=None):
        """从第 slot 个对象槽出发读一个值（走 DLL 代读，跨进程安全）。

        旧版是 ``read_local`` 那种本进程裸读，跨进程会崩，v7 起改为代读。
        """
        return self.read(slot, chain, kind=kind, timeout=timeout,
                         default=default)

    def object_slot(self, slot, out=0, kind="int"):
        """把「从第 slot 个对象槽出发」写成一条读链，配合 ``reads=`` 使用。

        例：``host.object_slot(3, out=0)`` 得到一条从槽 3 的对象里读第一个
        int 的链；要跳偏移就自己拼 ``{'arg': 0x100 + 3, ...}``。
        """
        slot = int(slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        return {"arg": HOST_OBJ_ARG_BASE + slot, "off": [], "deref": [],
                "out": int(out), "kind": kind}

    def write_buff_watch(self, hashes):
        """重写 buff 关注哈希表（BUF 行的开关名单）。

        ``hashes`` 是 fnv1a64 之后的 64 位哈希序列，顺序即 BUF 行 m= 掩码的
        位序；表内写 0 做哨兵（C 侧遇到 0 停止扫描）。表为空 = 没有成就
        在看 buff，C 侧读法直接放弃，连链都不走。
        """
        values = [int(h) & 0xFFFFFFFFFFFFFFFF for h in (hashes or ())]
        if len(values) > HOST_BUFF_WATCH_COUNT:
            values = values[:HOST_BUFF_WATCH_COUNT]
        block = self.block()
        if block is None:
            return 0
        addr = block.address + HOST_BUFF_WATCH_OFFSET
        for i in range(HOST_BUFF_WATCH_COUNT):
            v = values[i] if i < len(values) else 0
            ctypes.c_uint64.from_address(addr + i * HOST_BUFF_WATCH_SIZE).value = v
        return len(values)

    @_command_transaction
    def list_methods(self, name, timeout=2.0):
        """列出某个类里同名方法的全部重载签名（纯元数据，**绝不调用游戏代码**）。

        在拿不准「这个方法到底有几个重载、该传什么类型」的时候先跑它 ——
        它只读 il2cpp 的类型信息，所以不会崩游戏，而 invoke 会。

        Args:
            name: ``"类名::方法名"``，例如 ``"SoundManager::IsLoadedBank"``。
            timeout: 等宿主执行的秒数。

        Returns:
            签名字符串列表（如 ``["IsLoadedBank(System.String)->System.Boolean"]``）；
            宿主不在或查不到时返回空列表，命令本身失败时返回错误字符串。
        """
        msg = self._command(CMD_LIST, text=name, timeout=timeout)
        if msg != "已执行" and msg != "成功":
            # 宿主用 CMD_RES_NAMES 里的说法；只有真的跑完才读缓冲。
            if isinstance(msg, str) and not msg.startswith("成功"):
                return msg
        raw = self.read_buf_all()
        if not raw:
            return []
        return [part.decode("utf-8", "replace") for part in raw.split(bytes([0])) if part]

    @_command_transaction
    def static_get(self, name, out_slot, timeout=2.0):
        """读一个类的静态字段（引用类型），值落对象槽。

        这是旧插件 BattleBGMExtend 拿单例的姿势 —— 它从不调 ``get_Instance``
        （泛型基类方法，直调验证不过），而是读 ``SingletonBehavior<T>`` 的静态
        字段 ``_instance``。字段可以声明在基类，DLL 侧会沿基类最多 32 层去找。

        Args:
            name: ``"类名::字段名"``，如 ``"SoundManager::_instance"``。
            out_slot: 对象槽号，读到的引用写这里（挂 GC 句柄）。
            timeout: 等宿主执行的秒数。

        Returns:
            成功返回 ``"已执行"``；失败返回宿主的错误文本（``"字段没找到"``
            / ``"类没找到"`` / ``"失败"``——后者通常是单例还没初始化）。
        """
        if not 0 <= int(out_slot) < HOST_OBJECT_COUNT:
            return "对象槽越界"
        return self._command(CMD_STATIC, text=name, timeout=timeout,
                             out_slot=int(out_slot))

    @_command_transaction
    def static_set(self, name, value, timeout=2.0):
        """写一个类的静态 ``bool`` 字段。

        字段可以声明在基类。DLL 会沿基类找到声明类，先调用
        ``il2cpp_runtime_class_init`` 完成该类初始化，再用
        ``il2cpp_field_static_set_value`` 写入一字节布尔值。``value`` 按真值
        折算，非零都写 ``true``。

        Args:
            name: ``"类名::字段名"``，如
                ``"LimtoEntranceDials::RequireUnlock"``。
            value: 要写入的布尔状态。
            timeout: 等宿主执行的秒数。

        Returns:
            成功返回 ``"已执行"``；失败返回宿主的错误文本。
        """
        text_name = str(name)
        if "::" not in text_name or "|" in text_name:
            return "字段名格式错误"
        mapping = resolve_exports()
        keys = ("il2cpp_runtime_class_init",
                "il2cpp_field_static_set_value")
        names = [mapping.get(key, "") for key in keys]
        if any(not isinstance(export, str) or not export or
               any(not (c.isascii() and (c.isalnum() or c == "_"))
                   for c in export)
               for export in names):
            return "静态字段写入缺少 il2cpp 导出映射"
        payload = "|".join((text_name, *names))
        if len(payload.encode("utf-8")) >= HOST_CMD_TEXT_LEN:
            return "静态字段写入参数超长"
        return self._command(CMD_STATIC_SET, payload, timeout,
                             args=(1 if value else 0,))

    @_command_transaction
    def static_set_int(self, name, value, timeout=2.0):
        """写一个静态 ``int32`` 字段。

        ``name`` 形如 ``"LimtoEntranceDials::UnlockCode"``；DLL 会沿基类
        找到声明类并调用 ``il2cpp_runtime_class_init``，再用
        ``il2cpp_field_static_set_value`` 写入 4 字节整数。
        """
        text_name = str(name)
        if "::" not in text_name or "|" in text_name:
            return "字段名格式错误"
        mapping = resolve_exports()
        keys = ("il2cpp_runtime_class_init",
                "il2cpp_field_static_set_value")
        names = [mapping.get(key, "") for key in keys]
        if any(not isinstance(export, str) or not export or
               any(not (c.isascii() and (c.isalnum() or c == "_"))
                   for c in export)
               for export in names):
            return "静态字段写入缺少 il2cpp 导出映射"
        payload = "|".join((text_name, *names))
        if len(payload.encode("utf-8")) >= HOST_CMD_TEXT_LEN:
            return "静态字段写入命令文本超长"
        return self._command(CMD_STATIC_SET_INT, payload, timeout,
                             args=(int(value),))

    @_command_transaction
    def static_set_ref(self, name, value_slot, timeout=2.0):
        """把一个对象槽里的引用写入静态字段。

        ``name`` 形如 ``"Limtochess.LimtoEntryScreen::_instance"``；
        用于把已创建的组件挂回静态单例。
        """
        text_name = str(name)
        value_slot = int(value_slot)
        if "::" not in text_name or "|" in text_name:
            return "字段名格式错误"
        if not 0 <= value_slot < HOST_OBJECT_COUNT:
            return "来源对象槽越界"
        mapping = resolve_exports()
        keys = ("il2cpp_runtime_class_init",
                "il2cpp_field_static_set_value")
        names = [mapping.get(key, "") for key in keys]
        if any(not isinstance(export, str) or not export or
               any(not (c.isascii() and (c.isalnum() or c == "_"))
                   for c in export)
               for export in names):
            return "静态引用写入缺少 il2cpp 导出映射"
        payload = "|".join((text_name, *names))
        if len(payload.encode("utf-8")) >= HOST_CMD_TEXT_LEN:
            return "静态字段写入命令文本超长"
        return self._command(CMD_STATIC_SET_REF, payload, timeout,
                             args=(value_slot,))

    @_command_transaction
    def load_field(self, slot, offsets, out_slot, timeout=2.0):
        """沿对象字段引用链读取最终对象，并写入 ``out_slot``。

        每个偏移都读取一个对象引用字段，例如
        ``load_field(manager, (0x4A0, 0x10, 0x10), 12)`` 等价于
        ``manager = *(void **)((char *)manager + 0x4A0)``，再连续走两次
        ``+0x10``。链最多 16 跳，最终对象会挂强 GC 句柄。

        Args:
            slot: 起点对象槽。
            offsets: 偏移序列；元素可写成整数、``0x10`` 字符串或
                逗号分隔的十六进制字符串。
            out_slot: 最终引用写入的对象槽。
            timeout: 等宿主执行的秒数。

        Returns:
            成功返回 ``"已执行"``；失败返回宿主的错误文本。
        """
        slot = int(slot)
        out_slot = int(out_slot)
        if not 0 <= slot < HOST_OBJECT_COUNT:
            return "对象槽越界"
        if not 0 <= out_slot < HOST_OBJECT_COUNT:
            return "对象槽越界"

        if isinstance(offsets, str):
            raw_offsets = [part.strip() for part in offsets.split(",")]
        else:
            raw_offsets = list(offsets)
        if not raw_offsets or len(raw_offsets) > 16:
            return "字段链长度必须在 1..16"
        normalized = []
        for offset in raw_offsets:
            try:
                number = int(offset, 0) if isinstance(offset, str) else int(offset)
            except (TypeError, ValueError):
                return "字段链偏移格式错误"
            if not 0 <= number <= 0x7FFFFFFF:
                return "字段链偏移越界"
            normalized.append(f"0x{number:X}")
        payload = ",".join(normalized)
        if len(payload) >= HOST_CMD_TEXT_LEN:
            return "字段链参数超长"
        return self._command(CMD_LOAD_FIELD, payload, timeout,
                             slot=slot, out_slot=out_slot)

    def audio_score(self, path, stage='preflight', timeout=2.0):
        """固定 Cp9 Boss10 的 Ryoshu=1；旧 DLL 返回未知命令，不得继续停曲。"""
        if path != 'event:/BGM/Battle/Battle_Cp9_Boss_10':
            return '不支持的参数曲目'
        if stage not in ('preflight', 'current'):
            return '不支持的参数阶段'
        mapping = resolve_exports()
        keys = ('il2cpp_field_get_type', 'il2cpp_field_get_flags',
                'il2cpp_class_from_type', 'il2cpp_class_value_size',
                'il2cpp_method_get_flags')
        names = [mapping.get(key, '') for key in keys]
        if any(not isinstance(name, str) or not name or
               any(not (c.isascii() and (c.isalnum() or c == '_')) for c in name)
               for name in names):
            return '音频参数桥缺少元数据导出映射'
        payload = '|'.join((f'{stage}:{path}', *names))
        if len(payload.encode('ascii')) >= HOST_CMD_TEXT_LEN:
            return '音频参数桥导出映射超长'
        return self._command(10, text=payload, timeout=timeout)

    def channel_busy(self):
        """命令通道里还有没跑完的请求吗。

        高频轮询（``live`` 每 0.25s 读一次场景）看到通道忙就该让一让，
        否则后面的弹窗永远等不到空档：`_command` 是「空闲才发」的，
        抢不过每秒好几发的读命令。
        """
        block = self.block()
        if block is None:
            return True
        hdr = block.cfg
        return (int(hdr.cmd_seq) != int(hdr.cmd_ack)
                or int(hdr.cmd_result) == CMD_RES_BUSY)

    def _command_warning(self, message):
        """同一宿主的命令停顿合并报告；不改变超时结果、不取消在途请求。"""
        now = time.monotonic()
        next_at = getattr(self, '_command_warning_at', 0.0)
        if now < next_at:
            self._command_warning_suppressed = getattr(
                self, '_command_warning_suppressed', 0) + 1
            return
        suppressed = getattr(self, '_command_warning_suppressed', 0)
        self._command_warning_at = now + 30.0
        self._command_warning_suppressed = 0
        suffix = f'（期间合并 {suppressed} 条同类等待日志）' if suppressed else ''
        log(message + suffix)

    @_command_transaction
    def _command(self, cmd_type, text="", timeout=2.0, args=(), retkind=0,
                 slot=-1, out_slot=-1):
        """往命令槽里塞一条命令，等 DLL 在游戏主线程执行完。

        真实的 Unity UI 调用必须发生在游戏主线程，所以这里不自己动手，
        只写共享内存；DLL 那边每帧（或任何钩子命中时）会把命令取走执行。

        P6 起 cmd_type 是打包字：低 8 位命令号、8-11 位 argc、12-15 位返回值
        形状、16-23 位对象槽号。参数值写 vars[0..5]（引用参数在这里就解成
        对象槽里的真实指针），返回值读 vars[6]，CALL 的引用输出槽放 vars[7]。
        """
        block = self.block()
        if block is None:
            return "宿主未注入"
        hdr = block.cfg
        # 上一局/上一次崩溃可能在 seq==ack 的情况下留下 BUSY 结果；
        # 这不是在途请求，直接复位，否则所有后续命令都会被永久判忙。
        if (int(hdr.cmd_seq) == int(hdr.cmd_ack)
                and int(hdr.cmd_result) == CMD_RES_BUSY):
            hdr.cmd_result = 0
        idle_deadline = time.monotonic() + float(timeout)
        while (int(hdr.cmd_seq) != int(hdr.cmd_ack) or
               int(hdr.cmd_result) == CMD_RES_BUSY):
            if time.monotonic() >= idle_deadline:
                self._command_warning(f'命令通道仍忙 seq={int(hdr.cmd_seq)} ack={int(hdr.cmd_ack)} '
                    f'rc={int(hdr.cmd_result)}；未覆盖在途请求')
                return "命令通道忙（前一请求未完成）"
            time.sleep(0.005)
        payload = str(text).encode("utf-8")[:HOST_CMD_TEXT_LEN - 1]
        argc = len(args)
        hdr.cmd_text = payload
        hdr.cmd_type = (int(cmd_type) & 0xFF) | ((argc & 0xF) << 8) | \
                       ((int(retkind) & 0xF) << 12) | ((int(slot) & 0xFF) << 16)
        for i, value in enumerate(args[:6]):
            hdr.vars[i] = int(value) & 0xFFFFFFFF
        hdr.vars[7] = int(out_slot)
        hdr.cmd_result = -1
        seq = int(hdr.cmd_seq) + 1
        if seq <= 0:
            seq = 1
        hdr.cmd_seq = seq

        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            if int(hdr.cmd_ack) == seq:
                rc = int(hdr.cmd_result)
                if rc == CMD_RES_BUSY:
                    # DLL 已经把命令取走了，但还没跑完 —— 接着等，别把旧值当结果。
                    time.sleep(0.005)
                    continue
                return CMD_RES_NAMES.get(rc, "失败(%d)" % rc)
            time.sleep(0.02)
        self._command_warning(f'命令等待超时 seq={seq} type={int(cmd_type)} '
            f'ack={int(hdr.cmd_ack)} rc={int(hdr.cmd_result)} '
            f'tail={_read_fixed(ctypes.addressof(hdr) + HostHeader.log_tail.offset, HOST_LOG_LEN)}')
        return "超时"

    @staticmethod
    def _arg_bits(value):
        """把 py 参数折成 (vars 位模式, 类型字符)。

        int/float 直接按值折位模式；槽引用元组 ``('slot', n)`` 原样带过 ——
        指针要现场从对象槽里读（对象槽是活的），由调用方用 ``object_ptr``
        解析后再进这里。
        """
        if isinstance(value, tuple) and len(value) == 2 and value[0] == "slot":
            return None, "p"       # 占位：调用方先解析再填
        if isinstance(value, float):
            return struct.unpack("<I", struct.pack("<f", value))[0], "f"
        return int(value), "i"

    def _pack_args(self, args):
        """把参数序列折成 (位模式列表, 类型后缀字符串)；槽引用解成真实指针。"""
        bits_list = []
        kinds = []
        for value in args:
            if isinstance(value, tuple) and len(value) == 2 and value[0] == "slot":
                # v10.1：vars 是 32 位整数槽，只能传槽号；指针由宿主侧查对象表。
                idx = int(value[1])
                if not 0 <= idx < HOST_OBJECT_COUNT:
                    raise ValueError(f"对象槽 {idx} 超出 0..{HOST_OBJECT_COUNT - 1}")
                bits_list.append(idx)
                kinds.append("p")
                continue
            if isinstance(value, tuple) and len(value) == 2 and value[0] == "buf":
                # v9：out 参数，占磁盘里第 n 块缓冲（游戏往里写，我们 read_buf 读）
                bits_list.append(int(value[1]) * HOST_CMD_BUF_SIZE)
                kinds.append("m")
                continue
            bits, kind = self._arg_bits(value)
            bits_list.append(bits)
            kinds.append(kind)
        return bits_list, "".join(kinds)

    def read_buf(self, index=0, size=None):
        """读命令 out 参数缓冲的第 ``index`` 块（配合 ``args=(('buf', 0),)``）。

        调用完 ``host.call(..., args=(..., ('buf', 0)))`` 之后用这个把游戏写回来的
        值类型读出来 —— 比如 ``TryCreateInstance`` 的 ``EventInstance``。
        读不到返回 ``None``。
        """
        block = self.block()
        if block is None:
            return None
        index = int(index)
        if not 0 <= index < HOST_CMD_BUF_COUNT:
            return None
        if size is None:
            size = HOST_CMD_BUF_SIZE
        size = max(0, min(int(size), HOST_CMD_BUF_SIZE))
        base = block.address + HOST_CMD_BUF_OFFSET + index * HOST_CMD_BUF_SIZE
        return ctypes.string_at(base, size)

    def read_buf_all(self):
        """读整个命令 out 缓冲（4 块连续共 256 字节的原始字节）。

        LIST 这类结果横跨多块的命令用它 —— read_buf 的 size 被钳在单块
        64 字节里，跨块记录的第二段会被静默丢掉（真机 2026-11-01：
        IsLoadedBank(string) 那条其实一直在缓冲里，只是读不到）。"""
        block = self.block()
        if block is None:
            return None
        base = block.address + HOST_CMD_BUF_OFFSET
        return ctypes.string_at(base, HOST_CMD_BUF_COUNT * HOST_CMD_BUF_SIZE)

    def clear_buf(self, index=0):
        """把 out 缓冲第 ``index`` 块清零（调带 out 参数的方法前先调它）。"""
        block = self.block()
        if block is None:
            return False
        index = int(index)
        if not 0 <= index < HOST_CMD_BUF_COUNT:
            return False
        base = block.address + HOST_CMD_BUF_OFFSET + index * HOST_CMD_BUF_SIZE
        ctypes.memset(base, 0, HOST_CMD_BUF_SIZE)
        return True

    def write_buf(self, index=0, data=b""):
        """把字节写进命令缓冲第 ``index`` 块（值类型入参用）。

        ``host.call(..., args=(('buf', index),), via='invoke')`` 时，DLL 会把
        这块缓冲的地址当作 struct 参数的存储。先 ``write_buf`` 填好字段，
        再 ``call`` 即可传 ``GenerationData`` / ``Nullable<Vector3>`` 这类
        值类型；超出单块（``HOST_CMD_BUF_SIZE``）的写入直接拒绝。
        """
        block = self.block()
        if block is None:
            return False
        index = int(index)
        if not 0 <= index < HOST_CMD_BUF_COUNT:
            return False
        raw = bytes(data)
        if len(raw) > HOST_CMD_BUF_SIZE:
            return False
        base = block.address + HOST_CMD_BUF_OFFSET + index * HOST_CMD_BUF_SIZE
        ctypes.memset(base, 0, HOST_CMD_BUF_SIZE)
        if raw:
            ctypes.memmove(base, raw, len(raw))
        return True

    def write_list_int(self, slot, index, value, timeout=2.0):
        """写 List<int> 第 ``index`` 个元素（静态数据/普通 List）。

        ``slot`` 里放 List 对象；DLL 按 ``List._items + 0x20 + index*4``
        直接写 int。纯内存操作，worker 线程安全。
        """
        slot = int(slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        return self._command(CMD_WRITE_LIST, "", timeout,
                             args=(int(index), int(value)), slot=slot)

    def write_int(self, slot, offset, value, timeout=2.0):
        """写对象槽里对象的 int 字段：``*(int*)(obj + offset) = value``。

        用于静态数据里的普通 int 字段（例如
        ``AbnormalityStaticData.overridePersonalityId`` 0x1B0）。
        """
        slot = int(slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        return self._command(CMD_WRITE_INT, "", timeout,
                             args=(int(offset), int(value)), slot=slot)

    def list_item(self, slot, index, out_slot, timeout=2.0):
        """把 ``List<T>`` 的 ``index`` 个元素指针读进 ``out_slot``（不新建 GC 句柄）。

        适用于 ``List<StageStaticData>`` 这类引用元素；列表本身持有对象，
        后续可以对该槽调用 ``MemberwiseClone`` 或作为 ``set_list_item`` 源。
        """
        slot = int(slot)
        out_slot = int(out_slot)
        if slot < 0 or slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        if out_slot < 0 or out_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {out_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        return self._command(CMD_LIST_ITEM, "", timeout,
                             args=(int(index),), slot=slot,
                             out_slot=out_slot)

    def set_list_item(self, list_slot, index, value_slot, timeout=2.0):
        """把 ``value_slot`` 的对象指针写进 ``List<T>`` 的 ``index`` 个元素。"""
        list_slot = int(list_slot)
        value_slot = int(value_slot)
        if list_slot < 0 or list_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {list_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        if value_slot < 0 or value_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {value_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        return self._command(CMD_SET_ITEM, "", timeout,
                             args=(int(index), value_slot), slot=list_slot)

    def list_insert(self, list_slot, index, value_slot, timeout=2.0):
        """把 ``value_slot`` 的引用插入 ``List<T>`` 的 ``index`` 位置。

        要求列表的底层数组还有空余容量；不会自行扩容。返回 ``已执行`` 表示成功。
        """
        list_slot = int(list_slot)
        value_slot = int(value_slot)
        if list_slot < 0 or list_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {list_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        if value_slot < 0 or value_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {value_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        return self._command(CMD_LIST_INSERT, "", timeout,
                             args=(int(index), value_slot), slot=list_slot)

    def list_append(self, list_slot, value_slot, timeout=2.0):
        """把 ``value_slot`` 的引用追加到引用类型 ``List<T>`` 末尾。

        与 :meth:`list_insert` 不同，这个接口会在容量不足时分配同类型的
        托管数组并复制旧元素。它依赖五个 il2cpp 导出，导出名随命令文本
        传给宿主，因此不需要扩充固定协议偏移：

        * ``il2cpp_class_get_element_class``
        * ``il2cpp_array_new_specific``
        * ``il2cpp_gc_wbarrier_set_field``
        * ``il2cpp_object_get_class``
        * ``il2cpp_class_is_assignable_from``

        追加前会校验对象可赋给列表元素类型。仅支持元素步长为 8 字节的
        引用类型列表，``List<int>`` 等值类型容器不能使用此接口。
        """
        list_slot = int(list_slot)
        value_slot = int(value_slot)
        if list_slot < 0 or list_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {list_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        if value_slot < 0 or value_slot >= HOST_OBJECT_COUNT:
            raise ValueError(f"对象槽 {value_slot} 超出 0..{HOST_OBJECT_COUNT - 1}")
        mapping = resolve_exports()
        keys = (
            "il2cpp_class_get_element_class",
            "il2cpp_array_new_specific",
            "il2cpp_gc_wbarrier_set_field",
            "il2cpp_object_get_class",
            "il2cpp_class_is_assignable_from",
        )
        names = [mapping.get(key, "") for key in keys]
        if any(not isinstance(name, str) or not name or
               any(not (c.isascii() and (c.isalnum() or c == "_"))
                   for c in name)
               for name in names):
            return "列表扩容缺少 il2cpp 导出映射"
        text = "|".join(names)
        if len(text.encode("ascii")) >= HOST_CMD_TEXT_LEN:
            return "列表扩容导出映射超长"
        return self._command(CMD_LIST_APPEND, text, timeout,
                             args=(value_slot,), slot=list_slot)

    def make(self, klass, args=(), slot=24, timeout=2.0):
        """构造一个对象放进对象槽（挂 GC 强句柄）。

        ``host.make("TMPro.TextMeshProUGUI")`` —— 0 参构造；
        ``host.make("Foo", args=[1, 2.0])`` —— 带参构造（≤6 个，走 .ctor）。
        引用参数写 ``('slot', n)`` 引用别的槽里的对象。
        返回执行结果字符串（"已执行" / "类没找到" / ...）。
        """
        packed, kinds = self._pack_args(args)
        if len(packed) > 6:
            return "参数太多（vars 最多 6 个）"
        slot = int(slot)
        if not 0 <= slot < HOST_OBJECT_COUNT:
            return f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}"
        text = klass if not kinds else f"{klass}#{kinds}"
        return self._command(CMD_MAKE, text, timeout, args=packed, slot=slot)

    def make_str(self, text, slot=24, timeout=2.0):
        """造一个 il2cpp 字符串放进对象槽：``host.make_str("你好")``。"""
        slot = int(slot)
        if not 0 <= slot < HOST_OBJECT_COUNT:
            return f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}"
        return self._command(CMD_STR, text, timeout, slot=slot)

    def set_text(self, slot, text, timeout=2.0):
        """在游戏主线程把对象槽里的 TMP 文本设置为 ``text``。

        C 侧用 ``il2cpp_string_new`` 创建字符串后调用 ``TMP_Text.set_text``，
        不经过 Python 侧的跨进程 runtime_invoke，避免宿主在字符串参数上崩溃。
        """
        slot = int(slot)
        if not 0 <= slot < HOST_OBJECT_COUNT:
            return f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}"
        return self._command(CMD_SET_TEXT, str(text), timeout, slot=slot)

    def apply_ui_lang(self, timeout=15.0):
        """把 ``uilang.bin`` 里的目标语言文本写回游戏 UI 文本表。

        C 侧在主线程解析文件，逐条调用 ``JsonDataList<TextData_UI>.GetData``
        找到对应条目并替换其 ``content`` 字段；不会直接改 TMP 组件。
        """
        return self._command(CMD_APPLY_UI_LANG, "", timeout)

    def refresh_ui(self, timeout=15.0):
        """让游戏里所有 ``UITextDataLoader`` 重跑自己的 ``SetText()``。

        必须在 :meth:`apply_ui_lang` 之后调用，旧界面才会立即显示新文本。
        """
        return self._command(CMD_REFRESH_UI, "", timeout)

    def load_textmap(self, timeout=15.0):
        """加载 ``textmap.bin``：旧文本→目标语言的持续替换表。

        加载后，带 ``text_map`` 标志的钩子（``TMP_Text.set_text/SetText``）
        会在每次命中时按旧文本查表替换，页面重渲染也不会退回旧语言。
        """
        return self._command(CMD_LOAD_TEXTMAP, "", timeout)

    def apply_data(self, timeout=60.0):
        """按 ``datatext.bin`` 改写游戏本地化数据对象的文本字段。

        用于技能描述、buff 名称/描述这类“模板 + 变量”文本：只改数据模板，
        游戏自己拼出来的文本就会变成目标语言。
        """
        return self._command(CMD_APPLY_DATA, "", timeout)

    def field_offset(self, klass, field, timeout=3.0):
        """按类名 + 字段名解析实例字段偏移；失败返回 ``None``。

        通用元数据查询：沿基类链查找字段，插件只描述名字，不写死偏移。
        """
        text = f"{klass}::{field}"
        result = self._command(CMD_FIELD_OFFSET, text, timeout)
        if result != "已执行":
            return None
        block = self.block()
        if block is None:
            return None
        return int(block.cfg.vars[6])

    def field_get_raw(self, slot, klass, field, timeout=3.0):
        """按类名+字段名读实例字段原始 64 位值；失败返回 ``None``。

        引用字段得到对象指针，值类型得到低 64 位。调用方自行解释类型。
        """
        text = f"{klass}::{field}"
        result = self._command(CMD_FIELD_GET, text, timeout, slot=slot)
        if result != "已执行":
            return None
        block = self.block()
        if block is None:
            return None
        low = int(block.cfg.vars[6]) & 0xFFFFFFFF
        high = int(block.cfg.vars[7]) & 0xFFFFFFFF
        return low | (high << 32)

    def field_set_raw(self, slot, klass, field, value, timeout=3.0):
        """按类名+字段名写实例字段原始 64 位值。

        引用字段的生命周期由插件负责；这是通用字段写入，不做类型检查。
        """
        text = f"{klass}::{field}"
        value = int(value)
        return self._command(CMD_FIELD_SET, text, timeout, slot=slot,
                             args=(value & 0xFFFFFFFF,
                                   (value >> 32) & 0xFFFFFFFF))

    def field_set_ref(self, slot, klass, field, value, timeout=3.0):
        """按类名+字段名写引用字段；``value`` 是对象指针。"""
        text = f"{klass}::{field}"
        barrier = resolve_exports().get("il2cpp_gc_wbarrier_set_field", "")
        if barrier:
            text += "|" + barrier
        value = int(value)
        return self._command(CMD_FIELD_SET_REF, text, timeout, slot=slot,
                             args=(value & 0xFFFFFFFF,
                                   (value >> 32) & 0xFFFFFFFF))

    def container_len(self, slot, timeout=3.0):
        """List / Array / Dictionary 的通用长度；失败返回 ``None``。"""
        result = self._command(CMD_CONTAINER_LEN, "", timeout, slot=slot)
        if result != "已执行":
            return None
        block = self.block()
        return int(block.cfg.vars[6]) if block else None

    def container_get(self, slot, index, out_slot, timeout=3.0):
        """List / Array 按下标取元素引用到 ``out_slot``。"""
        result = self._command(CMD_CONTAINER_GET, "", timeout, slot=slot,
                               args=(int(index), int(out_slot)))
        return result == "已执行"

    def dict_get(self, slot, key, out_slot, stride=24, value_off=16,
                 timeout=3.0):
        """Dictionary<string, T> 按字符串键取值到 ``out_slot``。

        默认按 il2cpp Dictionary 的条目布局（stride 24、value 偏移 16）。
        """
        result = self._command(CMD_DICT_GET, str(key), timeout, slot=slot,
                               args=(int(stride), int(value_off),
                                     int(out_slot)))
        return result == "已执行"

    def run_batch(self, records, timeout=15.0):
        """执行一串通用对象操作。

        每条记录：``(op, a, b, c, d, text)``，op 取 ``BATCH_OP_*``。
        文件格式与 C 侧 ``WARP_BATCH_REC`` 一致（小端、固定 268 字节/条）。
        """
        chunks = []
        barrier = resolve_exports().get("il2cpp_gc_wbarrier_set_field", "")
        for rec in records:
            op, a, b, c, d, text = (list(rec) + [0, 0, 0, 0, "", ""])[:6]
            if int(op) == BATCH_OP_FIELD_SET_REF and barrier \
                    and "|" not in str(text):
                text = f"{text}|{barrier}"
            tb = str(text or "").encode("utf-8")[:247]
            tb = tb + b"\0"
            if len(tb) < 248:
                tb = tb + b"\0" * (248 - len(tb))
            chunks.append(struct.pack("<HHIIII", int(op), 0, int(a), int(b),
                                      int(c), int(d)) + tb)
        path = os.path.join(_warp_dir(), "batch.bin")
        with open(path, "wb") as fh:
            fh.write(struct.pack("<III", 0x54414257, 1, len(chunks)))
            fh.write(b"".join(chunks))
        return self._command(CMD_BATCH, "", timeout)

    def make_array(self, element_class, length, out_slot, timeout=3.0):
        """按元素类名创建托管数组；结果落 ``out_slot``（挂 GC 句柄）。"""
        return self._command(CMD_MAKE_ARRAY, str(element_class), timeout,
                             args=(int(length), int(out_slot)))

    def array_set_ref(self, array_slot, index, value_slot, timeout=3.0):
        """写数组引用元素（带 GC 写屏障）。"""
        barrier = resolve_exports().get("il2cpp_gc_wbarrier_set_field", "")
        return self._command(CMD_ARRAY_SET_REF, barrier, timeout,
                             slot=array_slot,
                             args=(int(index), int(value_slot)))

    def object_valid(self, slot, expected_class="", timeout=3.0):
        """校验对象槽指针可读且类名（含基类链）匹配；失败返回 False。"""
        result = self._command(CMD_OBJECT_VALID, str(expected_class), timeout,
                               slot=slot)
        if result != "已执行":
            return False
        block = self.block()
        return bool(block and int(block.cfg.vars[6]) == 1)

    def object_class(self, slot, timeout=3.0):
        """读取对象槽的运行时类名；失败返回 ``None``。"""
        result = self._command(CMD_OBJECT_CLASS, "", timeout, slot=slot)
        if result != "已执行":
            return None
        block = self.block()
        if block is None:
            return None
        raw = bytes(block.cfg.cmd_text).split(b"\0", 1)[0]
        return raw.decode("utf-8", "replace") or None

    def safe_field_get(self, slot, klass, field, timeout=3.0):
        """同一条主线程命令内：校验对象类名后读取字段原始 64 位值。"""
        text = f"{klass}::{field}"
        result = self._command(CMD_SAFE_FIELD_GET, text, timeout, slot=slot)
        if result != "已执行":
            return None
        block = self.block()
        if block is None:
            return None
        low = int(block.cfg.vars[6]) & 0xFFFFFFFF
        high = int(block.cfg.vars[7]) & 0xFFFFFFFF
        return low | (high << 32)

    def safe_container_len(self, slot, expected="", timeout=3.0):
        result = self._command(CMD_SAFE_CONTAINER_LEN, str(expected), timeout,
                               slot=slot)
        if result != "已执行":
            return None
        block = self.block()
        return int(block.cfg.vars[6]) if block else None

    def safe_container_get(self, slot, index, out_slot, timeout=3.0):
        result = self._command(CMD_SAFE_CONTAINER_GET, "", timeout, slot=slot,
                               args=(int(index), int(out_slot)))
        return result == "已执行"

    def safe_dict_get(self, slot, key, out_slot, stride=24, value_off=16,
                      timeout=3.0):
        result = self._command(CMD_SAFE_DICT_GET, str(key), timeout, slot=slot,
                               args=(int(stride), int(value_off),
                                     int(out_slot)))
        return result == "已执行"

    def safe_call_ref(self, method, slot, expected_class, out_slot,
                      timeout=5.0):
        """校验对象类名后，在主线程调用 0 参方法，引用返回值落 ``out_slot``。"""
        text = f"{expected_class}|{method}"
        result = self._command(CMD_SAFE_CALL_REF, text, timeout, slot=slot,
                               args=(0, 0, int(out_slot)))
        return result == "已执行"

    def run_arena(self, records, timeout=30.0):
        """执行本地句柄 Arena。

        每条记录：``(op, a, b, c, d, text)``，op 取 ``ARENA_*``。
        返回 64 个句柄值的列表；失败记录对应句柄为 0。
        """
        chunks = []
        for rec in records:
            op, a, b, c, d, text = (list(rec) + [0, 0, 0, 0, "", ""])[:6]
            tb = str(text or "").encode("utf-8")[:247]
            tb = tb + b"\0"
            if len(tb) < 248:
                tb = tb + b"\0" * (248 - len(tb))
            chunks.append(struct.pack("<HHIIII", int(op), 0, int(a), int(b),
                                      int(c), int(d)) + tb)
        path = os.path.join(_warp_dir(), "arena.bin")
        with open(path, "wb") as fh:
            fh.write(struct.pack("<III", 0x4E524157, 1, len(chunks)))
            fh.write(b"".join(chunks))
        result = self._command(CMD_RUN_ARENA, "", timeout)
        if result != "已执行":
            return None
        rpath = os.path.join(_warp_dir(), "arena_result.bin")
        try:
            raw = open(rpath, "rb").read()
        except OSError:
            return None
        if len(raw) < 8 or struct.unpack_from("<I", raw, 0)[0] != 0x53524157:
            return None
        count = struct.unpack_from("<I", raw, 4)[0]
        count = min(count, (len(raw) - 8) // 8)
        return list(struct.unpack_from("<%dQ" % count, raw, 8))

    @_command_transaction
    def call(self, method, slot=None, args=(), ret="int32", out_slot=-1,
             timeout=2.0, unsafe=False, sig=None, via="direct", main=False):
        """调一个方法：``host.call("Foo::get_value", slot=24, ret="int32")``。

        不再按方法名维护历史白名单。调用方必须提供正确的对象、参数类型和
        生命周期；方法不在旧表中不等于它必然崩溃，列在表中也不保证安全。
        参数、返回槽与签名校验仍然有效；本接口不能隔离游戏内的原生崩溃。

        Args:
            method: "Ns.Klass::Method"（不带槽 = 静态调用；带槽 = slot 里的
                对象当 this）。
            slot: this 所在的对象槽；None 表示静态调用。
            args: 参数值（int/float/槽引用元组），≤6 个。
            ret: 返回值形状 —— "int32"/"float" 解包写回（返回该值）；
                "ref" 落 out_slot 槽（返回槽号）。
            out_slot: ret="ref" 时结果落的槽。
            unsafe: 历史兼容参数；不再影响方法准入。
            via: "direct"（默认，methodPointer 直调，旧插件姿势）或
                "invoke"（runtime_invoke，泛型基类方法如
                `SingletonBehavior`1::get_Instance` 必须用它）。
            sig: 参数类型签名，用来在同名同参数个数的重载里挑对那一个。
                逗号分隔，`S`=String `B`=bool `I`=int `F`=float
                `L`=long `D`=double `V`=void，`O`/`?` 表示不校验；
                末尾 `&` 表示 byref。例：`sig="S,B,B"`、
                `sig="S,FMOD.Studio.EventInstance&"`。
            main: True 时走 ``CMD_CALL_MAIN``，由游戏主线程命令泵直接执行。
                创建 Unity View 的方法（``CreateEnemyInStage`` /
                ``ForceCreateUnitsInQueue``）必须用它；普通读/音频仍走 worker。

        Returns:
            ret 为 int32/float 时返回数值（失败返回结果字符串）；
            ret 为 ref 时返回落好的槽号（失败返回结果字符串）。
        """
        packed, kinds = self._pack_args(args)
        if len(packed) > 6:
            return "参数太多（vars 最多 6 个）"
        retkind = CMD_RET_NAMES.get(str(ret).lower())
        if retkind is None and str(ret).lower() == "bool":
            retkind = CMD_RET_NAMES["int32"]   # bool 走 int32 通道，读法在返回时区分
        if retkind is None:
            return f"未知返回值形状 {ret!r}（int32/float/ref/bool）"
        if slot is not None and not 0 <= int(slot) < HOST_OBJECT_COUNT:
            return f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}"
        if retkind == CMD_RET_REF and not 0 <= int(out_slot) < HOST_OBJECT_COUNT:
            return f"输出槽 {out_slot} 超出 0..{HOST_OBJECT_COUNT - 1}"
        if sig:
            # C 侧按 '|' 切出类型串，前提是 '#' 段存在
            text = f"{method}#{kinds or 'i' * len(packed)}|{sig}"
        else:
            text = method if not kinds else f"{method}#{kinds}"
        # v0.9.25b：via="invoke" 走 runtime_invoke（text 尾部 "~i" 标志）。
        # 泛型基类方法（SingletonBehavior`1::get_Instance 这类）直调会因
        # RGCTX 缺失 AV —— 0.9.25 探针日志定案；invoke 走 invoker_method
        # 转发器，正确处理泛型上下文。普通方法保持直调（旧插件姿势）。
        if str(via).lower() == "invoke":
            text = f"{text}~i"
        this_slot = -1 if slot is None else int(slot)
        command = CMD_CALL_MAIN if main else CMD_CALL
        result = self._command(command, text, timeout, args=packed,
                               retkind=retkind, slot=this_slot, out_slot=out_slot)
        if result != "已执行":
            return result
        if retkind == CMD_RET_REF:
            return out_slot
        if str(ret).lower() == "void":
            return "已执行"      # void 调用：不读返回值槽
        block = self.block()
        if block is None:
            return "宿主未注入"
        bits = int(block.cfg.vars[6]) & 0xFFFFFFFF
        if str(ret).lower() == "bool":
            # v0.9.26：il2cpp 的 bool 返回只写 al，rax 高位是垃圾 —— 按 &0xFF 解
            return bool(bits & 0xFF)
        if retkind == CMD_RET_FLOAT:
            return struct.unpack("<f", struct.pack("<I", bits))[0]
        return bits - (1 << 32) if bits >= (1 << 31) else bits

    def release(self, slot, timeout=2.0):
        """解掉对象槽上的 GC 句柄并清槽：用完构造对象后还回去。"""
        slot = int(slot)
        if not 0 <= slot < HOST_OBJECT_COUNT:
            return f"对象槽 {slot} 超出 0..{HOST_OBJECT_COUNT - 1}"
        return self._command(CMD_RELEASE, "", timeout, slot=slot)

    def popup(self, text, timeout=2.0):
        """让游戏弹出原版系统弹窗：`host.popup("你好")`。

        返回 DLL 的回话（``"已执行"`` 之类的中文），失败时同时写一条日志 ——
        弹窗是最容易「静默没反应」的一条路（宿主没注入 / 命令超时 / 游戏里
        找不到 OpenGlobalPopup），不落日志就只能靠猜。

        命令通道是「空闲才发」的单槽：别的插件每 0.25s 读一次场景时，
        通道几乎一直是忙的，弹窗会在门口就被挡回去。所以这里先公告一个
        让路窗口（``request_quiet``），再重试几次「通道忙」。
        """
        request_quiet(float(timeout) + 3.0)
        result = "超时"
        for attempt in range(3):
            result = self._command(CMD_POPUP, text, timeout)
            if result == CMD_RES_NAMES.get(0, "已执行"):
                return result
            if "忙" not in str(result):
                break
            time.sleep(0.15)
        self.debug(f"弹窗没有弹出来：{result}（文案：{text}）")
        return result

    def kill_game(self, timeout=2.0):
        """让游戏进程立刻结束。"""
        return self._command(CMD_KILL, "", timeout)

    def set_enabled(self, on):
        """开/关「本插件」的钩子，返回是否成功。

        共用宿主时不能直接关全局开关：关掉会把别的插件的钩子一起停掉。
        所以这里只是把自己登记的钩子从总表里摘出去 / 挂回去。
        """
        owner = self._current_owner()
        entry = self._owners.get(owner)
        if entry is None:
            entry = {"hooks": [], "texts": [], "on": True}
            self._owners[owner] = entry
        entry["on"] = bool(on)
        self._sync_view(owner)
        block = self.block()
        if block is None:
            self.debug("设置失败：共享内存不可用")
            return False
        self._write_config(block)
        self.debug("已开启" if self.enabled else "已解除")
        return True

    def arm(self):
        return self.set_enabled(True)

    def disarm(self):
        return self.set_enabled(False)
