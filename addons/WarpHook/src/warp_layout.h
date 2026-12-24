/* warp_layout.h —— 共享内存布局的唯一真相。
 *
 * 这里的每个数字都必须和 Python 侧 warphook/layout.py 保持一致，
 * 改任何一项都要同时改那边，否则两边看到的内存不是同一张图。
 */
#pragma once
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <stddef.h>
#include <stdint.h>

/* =====================================================================
 * warp_host.dll —— WarpHook 的宿主 DLL（唯一需要 C 的部分）
 *
 * 设计目标
 *   依赖 WarpHook 的插件不再各自维护一份 C 源码：注入、等待游戏、解析
 *   il2cpp 混淆导出名、装配 MinHook、按规则触发行为，全部由这里完成。
 *   插件只需要往共享内存里写一份「钩子表 + 文案池 + 规则」。
 *
 * 线程模型（这条是硬约束，早期版本就栽在这）
 *   控制线程只碰 Win32 与共享内存，**绝不**在自己的线程里调 il2cpp。
 *   真正需要 il2cpp 的事情分成两类：
 *     · 只读元数据查询（找类、找方法）→ 就绪门闩通过后可以在控制线程做
 *     · 创建对象 / 弹窗 → 只能在游戏主线程，也就是钩子回调里做
 *   门闩要一路等到「域指针非空 + 程序集数组成形 + 稳定窗过去」，
 *   因为 GetModuleHandleW("GameAssembly.dll") 只代表 DLL 被映射，
 *   那时候 il2cpp 运行时往往还没初始化完，碰一下就整个进程崩掉。
 *
 * 共享内存布局（Python 侧 warphook/host.py 必须一致）
 *   0      WARP_HEADER       432 字节（状态头 + 命令槽 + 弹窗文本）
 *   0      WARP_HEADER       432 字节
 *   432    WARP_HOOK[128]  128 × 328 = 41984
 *   42416  texts[384]      384 × 512 = 196608
 *   239024 exports[24]      24 × 64  = 1536
 *   240560 ev_ctrl            16 字节（head/tail/dropped/pad）
 *   240576 events[2048]   2048 × 60  = 122880
 *   363456 reads[128]      128 × 80  = 10240
 *   373696 objects[32]      32 × 8   = 256
 *   373952 buff_watch[32]   32 × 8   = 256
 *   374208 cmd_read           80 字节（一条读链副本）
 *   374288 rewrite[128]    128 × 8   = 1024
 *   375312 cmd_buf[4]        4 × 64  = 256
 *   375568 thread_export     64 字节
 *   375632 (结束)
 *
 * 钩子段之后的每个偏移都由 WARP_MAX_HOOKS 推导，改槽数时这张表和 Python
 * 侧的 HOST_* 常量必须一起变（两边都从常量算，改完用 tools/gen_thunks.py
 * 重生成 thunk 表，再重编 DLL）。
 * ===================================================================== */

#include <windows.h>
#include <stdint.h>
#include <stddef.h>
#include "MinHook.h"

#define WARP_MAGIC        0x54534857u      /* "WHST" */
/* 数值转字符串（构建戳用）：warp_log("proto v" WARP_STR(WARP_VERSION)) */
#define WARP_STR_(x)      #x
#define WARP_STR(x)       WARP_STR_(x)
#define WARP_VERSION      30                /* v30：外绘声明区尾部追加面板归属表，
                                             * 支持多插件增量注册与按面板路由事件。
                                             * v29：移除 standalone/心跳判定；
                                             * host_pid 写入原 reserved0 槽。
                                             * v28：通用实例字段按类名+字段名解析。
                                             * v27：UI 本地化热重载。
                                             * APPLY_UI_LANG(23) 把目标语言文本写回
                                             * TextDataSet._uiList，REFRESH_UI(24) 让
                                             * 所有 UITextDataLoader 重跑 SetText。
                                             * v26：新增游戏内外绘声明区（多面板）。
                                             * v25：逐钩子 path_scale 读写统计。
                                             * v24：新增静态 bool 写入与字段引用链命令。
                                             * v23：文案池 256→384 槽，主/辅段各 192 槽。
                                             * v22：钩子支持 self 字段条件改写和 arg2/3/4
                                             * 整数参数改写。
                                             * v20：新增 WRITE_INT（13），写对象字段 int。
                                             * v17：新增 WRITE_LIST（12），写 List<int> 元素。
                                             * v16：新增主线程 CALL_MAIN 命令（11），让
                                             * CreateEnemyInStage / ForceCreateUnitsInQueue
                                             * 在游戏主线程执行；结构尺寸不变。
                                             * v15：hook+284 由 pad 改为 ret_const（阻塞时写回的常量），
                                             * flags 新增 GUARD_NEG 反向参数门。结构尺寸不变。
                                             * v14：尾部追加 thread_detach 导出名，旧偏移不变。
                                             * v13：文案槽 128→512 字节。UTF-8
                                             * 硬切会切在汉字中间，还会把 <color=…>
                                             * 这类富文本标签切成半截 —— 游戏用 TMP
                                             * 渲染，半个标签会把后面整段吞掉，表现
                                             * 为「弹窗出来了但一个字都没有」。
                                             * 实测社区文案最长 167 字节，512 留足余量。
                                             * v12：钩子表 32→128（第三方插件挤在辅段
                                             * 5 个槽里，换曲锁自己就占 4 条，剩下
                                             * 的插件整条被丢弃且只在日志里说一句）。
                                             * v11：导出表 22→24（静态字段读）+ STATIC 命令。
                                             * v10：LIST 诊断命令（按参数类型选重载）+
                                             * v9：命令的 out 参数缓冲（CALL 的参数
                                             * 类型多一个 'm'，指向 MAP 尾部的可写
                                             * 块）——值类型 out 参数（FMOD 的
                                             * EventInstance&）终于能传了。
                                            * v8：钩子参数改写（MAP 尾部追加
                                            * WARP_REWRITE 段）——命中时把第 N
                                            * 个参数换成对象槽里的指针，让插件
                                            * 「改掉游戏自己要传的值」而不必自己
                                            * 去调游戏方法。
                                            * v7：读链 4→8 跳 + CMD_READ 代读
                                            * （MAP 尾部追加 WARP_CMD_READ 段）。
                                            * v6：读取链 Dictionary 容器步（deref=6/7）
                                            * 与字典计数 kind=9；
                                            * v5：尾部追加 buff 关注哈希表段（BUF 行）。
                                            * v4：钩子表 16→32（成就 25 条 + NoGacha 2 条
                                            * 已经装不下 16 槽，_layout 截断是静默的，
                                            * 真机上 NoGacha 的钩子整条消失） */

#define WARP_MAX_HOOKS    128
#define WARP_MAX_TEXTS    384
#define WARP_TEXT_LEN     512
#define WARP_KLASS_LEN    48
#define WARP_METHOD_LEN   48
#define WARP_LOG_LEN      48
/* 全 WarpHook 唯一的日志文件：Python 侧（warphook/base.py）与宿主 DLL
 * （warp_state.c）写同一个 addons/WarpHook/warp.log，靠行首 [host]/[event] 分类型。 */
#define WARP_LOG_FILE     "warp.log"
#define WARP_EXPORT_COUNT 32
#define WARP_NAME_MAX     64

#define WARP_POLL_MS      250
#define WARP_GA_TIMEOUT_MS 180000
#define WARP_MIN_ASSEMBLIES 8
#define WARP_SETTLE_MS    1500
#define WARP_INSTALL_DELAY_MS 3000
#define WARP_HOOK_REINSTALL_GRACE_MS 8000
#define WARP_HOOK_RETRY_GRACE_MS 8000
#define WARP_VAR_COUNT    8      /* 钩子之间共享的整数槽个数（WARP_HEADER.vars） */
#define WARP_CMD_SIG_MAX  96   /* 类型签名串上限 */
#define WARP_CMD_TEXT_LEN 256   /* 命令里的弹窗正文长度 */

/* 命令类型。cmd_type 是一个打包字：低 8 位命令号，8-11 位参数个数，
 * 12-15 位返回值形状，16-23 位对象槽号（MAKE/STR 的落槽、CALL 的 this、
 * RELEASE 的目标）。解析用 WARP_CMD_* 宏，打包用 WARP_CMD_PACK。 */
#define WARP_CMD_NONE     0
#define WARP_CMD_POPUP    1     /* 在游戏里弹原版系统弹窗 */
#define WARP_CMD_KILL     2     /* 结束游戏进程 */
#define WARP_CMD_MAKE     3     /* 构造对象：object_new (+ .ctor) → 对象槽 */
#define WARP_CMD_CALL     4     /* 调方法：runtime_invoke，槽内对象当 this（无槽=静态） */
#define WARP_CMD_STR      5     /* 造字符串：il2cpp_string_new(cmd_text) → 对象槽 */
#define WARP_CMD_RELEASE  6     /* 解掉槽上 GC 句柄并清槽 */
#define WARP_CMD_READ     7     /* 代读：按 MAP 尾部那条读链，从对象槽读出值写 vars[6] */
#define WARP_CMD_LIST     8     /* 诊断：列某类同名方法的全部重载签名，纯元数据不 invoke */
#define WARP_CMD_STATIC   9     /* 读静态字段：cmd_text = "类名::字段名"，值落对象槽（引用类） */

#define WARP_CMD_AUDIO_SCORE 10 /* fixed Cp9 Boss10 Ryoshu=1 preflight/current */
#define WARP_CMD_CALL_MAIN 11   /* 主线程直接执行 CALL（CreateEnemyInStage / ForceCreateUnitsInQueue） */
#define WARP_CMD_WRITE_LIST 12  /* 写 List<int> 第 N 个元素：vars[0]=index, vars[1]=value */
#define WARP_CMD_WRITE_INT  13  /* 写对象字段 int：vars[0]=offset, vars[1]=value */

#define WARP_CMD_LIST_ITEM  14  /* load List<T> element pointer into object slot */
#define WARP_CMD_SET_ITEM   15  /* store object slot pointer into List<T> element */
#define WARP_CMD_LIST_INSERT 16 /* insert object slot pointer into List<T> */
#define WARP_CMD_LIST_APPEND 17 /* append reference element; grow backing array if full */
#define WARP_CMD_STATIC_SET 18  /* 写静态 bool 字段：vars[0]=0/1 */
#define WARP_CMD_LOAD_FIELD 19  /* 沿逗号分隔的对象字段偏移链加载引用到 out_slot */

#define WARP_CMD_STATIC_SET_INT 20 /* write static int32 field, vars[0]=value */
#define WARP_CMD_STATIC_SET_REF 21 /* write static reference from object slot */
#define WARP_CMD_SET_TEXT 22       /* main thread: TMP_Text.set_text(slot, cmd_text) */
#define WARP_CMD_APPLY_UI_LANG 23  /* main thread: 读取 uilang.bin → TextDataSet._uiList */
#define WARP_CMD_REFRESH_UI 24     /* main thread: 所有 UITextDataLoader.SetText() */
#define WARP_CMD_LOAD_TEXTMAP 25   /* main thread: 读取 textmap.bin（旧文本→新文本） */
#define WARP_CMD_APPLY_DATA 26     /* main thread: 按 datatext.bin 改写本地化数据字段 */
#define WARP_CMD_FIELD_OFFSET 27   /* 按 "类名::字段名" 解析实例字段偏移 → vars[6] */
#define WARP_CMD_FIELD_GET 28      /* 按名读实例字段原始 64 位值 → vars[6]/[7] */
#define WARP_CMD_FIELD_SET 29      /* 按名写实例字段原始 64 位值（vars[0]/[1]） */
#define WARP_CMD_FIELD_SET_REF 30  /* 按名写引用字段（vars[0]/[1] 为对象指针） */
#define WARP_CMD_CONTAINER_LEN 31  /* List/Array/Dictionary 长度 → vars[6] */
#define WARP_CMD_CONTAINER_GET 32  /* List/Array 按下标取引用 → out_slot */
#define WARP_CMD_DICT_GET 33       /* Dictionary 按字符串键取值 → out_slot */
#define WARP_CMD_BATCH 34          /* 主线程批量执行通用对象操作（batch.bin） */
#define WARP_CMD_MAKE_ARRAY 35     /* 按元素类名+长度创建托管数组 */
#define WARP_CMD_ARRAY_SET_REF 36  /* 写数组引用元素（带 GC 写屏障） */
#define WARP_CMD_OBJECT_VALID 37   /* 校验对象槽指针有效且类名匹配 */
#define WARP_CMD_OBJECT_CLASS 38   /* 读对象槽的运行时类名 → cmd_text */
#define WARP_CMD_SAFE_FIELD_GET 39  /* 校验对象+读字段，同一条主线程命令 */
#define WARP_CMD_SAFE_CONTAINER_LEN 40
#define WARP_CMD_SAFE_CONTAINER_GET 41
#define WARP_CMD_SAFE_DICT_GET 42
#define WARP_CMD_SAFE_CALL_REF 43   /* 校验对象后主线程调用 0 参方法，引用返回落槽 */
#define WARP_CMD_RUN_ARENA 44       /* 本地句柄 Arena：一次执行，不碰全局对象槽 */

#define WARP_CMD_CODE(t)    ((t) & 0xFF)
#define WARP_CMD_ARGC(t)    (((t) >> 8) & 0xF)
#define WARP_CMD_RETKIND(t) (((t) >> 12) & 0xF)
#define WARP_CMD_SLOT(t)    (((t) >> 16) & 0xFF)
#define WARP_CMD_PACK(code, argc, retkind, slot) \
    (((code) & 0xFF) | (((argc) & 0xF) << 8) | (((retkind) & 0xF) << 12) | \
     (((slot) & 0xFF) << 16))

/* CALL 的返回值形状（box 解包 / 引用落槽） */
#define WARP_CMD_RET_INT32 0    /* box 返回，值在 +0x10，位模式写 vars[6] */
#define WARP_CMD_RET_FLOAT 1    /* box 返回 float，位模式写 vars[6] */
#define WARP_CMD_RET_REF   2    /* 引用返回，落对象槽 vars[7]（挂 GC 句柄） */

/* 命令参数类型（cmd_text 的 "#..." 后缀，一位一参）：参数值都在 vars[0..5] */
#define WARP_CMD_ARG_I 'i'      /* int32：vars 值就是参数 */
#define WARP_CMD_ARG_F 'f'      /* float：vars 值按位解释 */
#define WARP_CMD_ARG_P 'p'      /* 引用：vars 值就是对象指针（槽引用已在 py 侧解好） */
#define WARP_CMD_ARG_M 'm'      /* out 缓冲：vars 值 = MAP 内缓冲块内偏移 */

/* 命令结果码 */
#define WARP_CMD_RES_OK        0
#define WARP_CMD_RES_FAIL      1   /* 一般失败（对象构造返回空之类） */
#define WARP_CMD_RES_UNKNOWN   2   /* 未知命令 */
#define WARP_CMD_RES_EXCEPTION 3   /* 方法调用抛了异常 */
#define WARP_CMD_RES_NO_CLASS  4
#define WARP_CMD_RES_NO_METHOD 5
#define WARP_CMD_RES_BAD_SLOT  6   /* 槽号越界 */
#define WARP_CMD_RES_BAD_ARGC  7   /* 参数个数超出 vars 容量（>6） */
#define WARP_CMD_RES_NO_FIELD  8   /* 类里没有这个字段（含基类遍历后仍没找到） */
#define WARP_CMD_RES_BUSY     (-2) /* 已取走、还在执行（py 侧见到要接着等） */

#define WARP_HEADER_SIZE  432   /* 160 状态头 + 命令槽 4*4 + 256 字节文本 */
#define WARP_HOOK_OFFSET  WARP_HEADER_SIZE
#define WARP_HOOK_SIZE    344
#define WARP_TEXTS_OFFSET (WARP_HOOK_OFFSET + WARP_MAX_HOOKS * WARP_HOOK_SIZE)
#define WARP_TEXT_SIZE    WARP_TEXT_LEN
#define WARP_EXPORTS_OFFSET (WARP_TEXTS_OFFSET + WARP_MAX_TEXTS * WARP_TEXT_SIZE)
#define WARP_EVENT_COUNT  2048  /* 环形队列容量，满了丢最旧的（丢的时候 ctrl[2] 自增） */
#define WARP_EVENT_SIZE   60
#define WARP_EV_CTRL_OFFSET (WARP_EXPORTS_OFFSET + WARP_EXPORT_COUNT * WARP_NAME_MAX)
#define WARP_EV_CTRL_SIZE 16    /* head / tail / dropped / pad */
#define WARP_EVENTS_OFFSET (WARP_EV_CTRL_OFFSET + WARP_EV_CTRL_SIZE)
#define WARP_READ_MAX     128   /* 全进程共用的读取链条数（damage 一条钩子就要 11 条） */
#define WARP_READ_SIZE    80
#define WARP_READ_STEPS   8     /* 一条链最多走几跳（v7：4 → 8） */

/* 读取链每一步的动作。deref[i] 存的既是「要不要解引用」也是「这一步做什么」：
 * 0 加偏移；1 加偏移后解引用；2/3 把当前指针当容器取引用元素；
 * 4/5 同样取第 off[i] 个元素，但元素本身是 4 字节值类型（List<int> 之类）——
 * 元素值不追指针，直接当位模式带回来交给最后一步的 kind 解释。
 * 6/7 把当前指针当 il2cpp Dictionary<*,*>：跳过被 Remove 留下的空坑
 * （entry.hashCode < 0），取第 k 个「活跃」entry 的 value。entry 的尺寸和
 * value 字段偏移随 TKey/TValue 形状变化，配置方从 dump.cs 算好打包进
 * off[i]（见 WARP_DICT_PACK）；7 表示 value 是 4B 值类型（int→int 字典），
 * 读出来的是值不是指针，后续步骤把它当普通整数继续加偏移。
 * off[i] 带 bit31 时这条链是「遍历」链：一次命中对每个活跃 value 各发一个
 * 事件（warp_apply_reads 负责循环），而不是只取第 k 个。 */
#define WARP_STEP_PLAIN 0
#define WARP_STEP_DEREF 1
#define WARP_STEP_LIST  2   /* List<T>  : items(+0x10) / size(+0x18) */
#define WARP_STEP_ARRAY 3   /* Array<T> : length(+0x18) / 元素从 +0x20 起 */
#define WARP_STEP_LIST_VAL  4   /* List<值类型>，元素 stride 4 */
#define WARP_STEP_ARRAY_VAL 5   /* Array<值类型>，元素 stride 4 */
#define WARP_STEP_DICT_VALUE   6 /* Dictionary：取第 k 个活跃 entry 的 value 引用 */
#define WARP_STEP_DICT_VALUE32 7 /* 同 6，但 value 是 4B 值类型（读值不留指针） */

/* Dictionary 步的 off[i] 打包（warp_dict_nth_value 解包）：
 *   bit0-7   value_off —— value 字段在 entry 内的偏移，0 → 默认 16
 *   bit8-15  stride    —— entry 尺寸，0 → 默认 24（x64 下 int→引用 / 引用→引用）
 *   bit16-30 下标 k    —— 随机访问取第 k 个活跃 entry；遍历链由运行时填
 *   bit31    ITER 标记 —— 遍历链（一次命中发 N 个事件） */
#define WARP_DICT_PACK(value_off, stride, k, iter) \
    (((value_off) & 0xFF) | (((stride) & 0xFF) << 8) | \
     (((k) & 0x7FFF) << 16) | ((iter) ? 0x80000000u : 0u))
#define WARP_DICT_VALUE_OFF(packed) ((packed) & 0xFF)
#define WARP_DICT_STRIDE(packed)    (((packed) >> 8) & 0xFF)
#define WARP_DICT_INDEX(packed)     (((packed) >> 16) & 0x7FFF)
#define WARP_DICT_ITER(packed)      (((packed) >> 31) & 1u)

/* 遍历链一次命中的事件轮数上限：真用例是全场单位（≤10），给到 256 已经
 * 覆盖任何合理的字典；偏移写错时 count 可能是天文数字，别真去灌事件环。 */
#define WARP_ITER_MAX 256
#define WARP_READ_OFFSET  (WARP_EVENTS_OFFSET + WARP_EVENT_COUNT * WARP_EVENT_SIZE)

/* 对象槽：钩子命中时把某个参数的指针留在这儿，读侧（Python 或另一条读链）
 * 稍后再按需读。用途是老链路里那批 `cache_self` / `cache_arg1` 读法 ——
 * 「先记住对象在哪儿，回头再摸」跟「这一次调用里就把值读出来」是两件事。
 * 槽里只有指针，不加引用计数：对象可能在两次读取之间就被释放了，所以读的
 * 时候一律走 warp_can_read 校验，读到坏地址就当这次没读到。 */
#define WARP_OBJECT_COUNT 32
#define WARP_OBJECT_SIZE  8     /* 一个 void* */
#define WARP_OBJECTS_OFFSET (WARP_READ_OFFSET + WARP_READ_MAX * WARP_READ_SIZE)
#define WARP_OBJ_ARG_BASE 0x100 /* 读链的 arg 写 0x100+n = 从第 n 个对象槽出发 */

/* 对象槽的保留位（别写别的东西进去）：
 *   30 = 每帧回调魔法值 "SKT1"、31 = 每帧回调函数指针（warp_pump_ticks）
 *   29 = 命令泵顺手缓存的 GlobalGameManager 单例（hk_warp_pump 每帧写）
 * 想要「场景根对象」直接读 29 就行，不要自己再钩 FixedUpdate —— 那是命令
 * 泵的入口，抢了它 pump 装不上，命令通道整个失效（v0.9.9 真机实测）。 */
#define WARP_SLOT_SCENE   29
#define WARP_SLOT_TICK_MAGIC 30
#define WARP_SLOT_TICK_FN    31

/* buff 关注哈希表（v5）：Python 把成就规则里出现的 buff 名 FNV-1a 64 之后
 * 写在这里，0 是哨兵（FNV-1a 64 的结果不会是 0）。C 侧 buff_mask 读法
 * 遍历单位 buff 链、对每个 buff 名算同一个哈希、按表置位 —— 事件里带
 * 一张位掩码，Python 端按名单展开。表空（首字节 0）时读法直接放弃，
 * 没成就用 buff 的插件零开销。 */
#define WARP_BUFF_WATCH_COUNT 32
#define WARP_BUFF_WATCH_SIZE  8 /* fnv1a64 */
#define WARP_BUFF_WATCH_OFFSET (WARP_OBJECTS_OFFSET + WARP_OBJECT_COUNT * WARP_OBJECT_SIZE)
/* v7：命令通道的「代读」读链。只有一条 —— 命令是 Python 同步等 ack 的，
 * 不需要排队；结构就是一条 WARP_READ，放 MAP 末尾追加，前面所有偏移不动。 */
#define WARP_CMD_READ_OFFSET (WARP_BUFF_WATCH_OFFSET + WARP_BUFF_WATCH_COUNT * WARP_BUFF_WATCH_SIZE)

/* v8：钩子参数改写。命中时把第 arg 个参数换成对象槽 slot 里的指针 —— 通常是
 * Python 侧事先用 make_str 放进槽里的 il2cpp String。这样插件能「改掉游戏自己
 * 要传进去的值」，而不是自己调游戏方法（invoke 那条路踩过太多坑）。
 *
 * 只放指针、不在 C 侧造对象：String 的生命周期归创建它的 Python 侧管，宿主
 * 只负责在 thunk 里替换那一个寄存器/栈槽。arg=0 或 slot<0 表示这条钩子不
 * 改写（默认值，兼容 v7 配置）。和 v7 一样追加在 MAP 尾部，前面偏移不动。 */
#define WARP_REWRITE_COUNT WARP_MAX_HOOKS
#define WARP_REWRITE_SIZE  8
#define WARP_REWRITE_OFFSET (WARP_CMD_READ_OFFSET + WARP_READ_SIZE)

/* v9：命令的 out 参数缓冲。有些游戏方法要一个可写的值类型落点
 * （``SoundManager.TryCreateInstance(string, out EventInstance)`` 的第二个
 * 参数），il2cpp 的 runtime_invoke 要求 params[i] 直接指向那块内存。共享内存
 * 本身在游戏进程里就是可读写的，把 MAP 尾部一块缓冲的地址当参数传进去即可：
 * 游戏往里写，Python 侧读同一块。参数类型写 ``'m'``，vars 里存块内偏移。
 *
 * 4 块 × 64 字节足够放 FMOD 的 EventInstance（struct，含一个 IntPtr）和一般
 * 的小值类型；不够再加块数，别改前面任何偏移。 */
#define WARP_CMD_BUF_COUNT 4
#define WARP_CMD_BUF_SIZE  64
#define WARP_CMD_BUF_OFFSET (WARP_REWRITE_OFFSET + WARP_REWRITE_COUNT * WARP_REWRITE_SIZE)
/* v14: append only; all v13 offsets remain valid for the production DLL. */
#define WARP_THREAD_EXPORT_OFFSET (WARP_CMD_BUF_OFFSET + WARP_CMD_BUF_COUNT * WARP_CMD_BUF_SIZE)

/* v26：游戏内外绘声明区（追加在 MAP 尾部，前面偏移不变）。
 * WarpHook 只负责渲染，不主动创建面板；Python 写入 panels/rows 并把
 * request_seq 自增，DLL 读到新序号后重建单覆盖窗口内的多个 ImGui 子面板。
 * 控件交互由 DLL 递增 event_seq 回传，Python 读取后写 event_ack。
 *
 * v30：在结构尾部追加 owners[]，与 panels[] 一一对应记录归属插件和
 * 插件内原始 panel id。panels[].id 改由 Python 写成全局唯一槽号，DLL
 * 渲染与事件回传逻辑无需改动；Python 读取事件时再按 owners[] 还原。
 * 旧字段偏移与尺寸保持不变，新 Python 遇到旧 DLL 会按协议版本拒绝写入。 */
#define WARP_OVERLAY_VERSION     2
#define WARP_OVERLAY_OWNER_LEN   48

/* 外绘标题显示的宿主版本，必须与 addon_info.json 的 version 一致；
 * test_protocol_layout.py 会做回归校验。 */
#define WARP_HOOK_VERSION_TEXT   "1.0.28"
#define WARP_OVERLAY_MAX_PANELS  8
#define WARP_OVERLAY_MAX_ROWS    128
#define WARP_OVERLAY_TITLE_LEN   64
#define WARP_OVERLAY_TEXT_LEN    160

#define WARP_OVERLAY_ROW_TEXT 0
#define WARP_OVERLAY_ROW_SEP  1
#define WARP_OVERLAY_ROW_CHECK 2
#define WARP_OVERLAY_ROW_BUTTON 3
#define WARP_OVERLAY_ROW_LABEL 4

typedef struct _WARP_OVERLAY_ROW {
    int  kind;                              /* 0  WARP_OVERLAY_ROW_* */
    int  id;                                /* 4  控件 id，交互回传用 */
    int  ival;                              /* 8  复选状态 / 回传值 */
    char text[WARP_OVERLAY_TEXT_LEN];       /* 12 显示文本 */
} WARP_OVERLAY_ROW;                         /* 172 */

typedef struct _WARP_OVERLAY_PANEL {
    int  id;                                /* 0  0 = 空闲 */
    int  visible;                           /* 4  */
    int  x, y, w, h;                        /* 8  相对游戏客户区 */
    int  row_first, row_count;              /* 24 */
    char title[WARP_OVERLAY_TITLE_LEN];     /* 32 */
} WARP_OVERLAY_PANEL;                       /* 96 */

typedef struct _WARP_OVERLAY_PANEL_OWNER {
    int  used;                              /* 0  1=该槽有归属记录 */
    int  local_id;                          /* 4  插件内原始 panel id */
    char owner[WARP_OVERLAY_OWNER_LEN];     /* 8  插件名（UTF-8，尾部 0 结尾） */
} WARP_OVERLAY_PANEL_OWNER;                 /* 56 */

typedef struct _WARP_OVERLAY {
    int  version;                           /* 0  */
    int  request_seq;                       /* 4  Python 每次改动自增 */
    int  applied_seq;                       /* 8  DLL 回写 */
    int  panel_count;                       /* 12 */
    int  event_seq;                         /* 16 DLL 交互自增 */
    int  event_ack;                         /* 20 Python 回写 */
    int  event_panel;                       /* 24 全局 panel 槽号（panels[].id） */
    int  event_row;                         /* 28 */
    int  event_kind;                        /* 32 0=复选 1=按钮 */
    int  event_value;                       /* 36 */
    WARP_OVERLAY_PANEL panels[WARP_OVERLAY_MAX_PANELS];
    WARP_OVERLAY_ROW   rows[WARP_OVERLAY_MAX_ROWS];
    WARP_OVERLAY_PANEL_OWNER owners[WARP_OVERLAY_MAX_PANELS]; /* v30 追加 */
} WARP_OVERLAY;

#define WARP_OVERLAY_OFFSET (WARP_THREAD_EXPORT_OFFSET + WARP_NAME_MAX)
#define WARP_MAP_BYTES    (WARP_OVERLAY_OFFSET + sizeof(WARP_OVERLAY))

/* 结构尺寸与 Python ctypes 常量必须一致（host.py 的 HOST_OVERLAY_*）。
 * 任何一侧改字段都要同步，这里让编译器先报错。 */
#if defined(__cplusplus)
static_assert(sizeof(WARP_OVERLAY_ROW) == 172, "WARP_OVERLAY_ROW 尺寸与 Python 协议不一致");
static_assert(sizeof(WARP_OVERLAY_PANEL) == 96, "WARP_OVERLAY_PANEL 尺寸与 Python 协议不一致");
static_assert(sizeof(WARP_OVERLAY_PANEL_OWNER) == 56, "WARP_OVERLAY_PANEL_OWNER 尺寸与 Python 协议不一致");
static_assert(sizeof(WARP_OVERLAY) == 23272, "WARP_OVERLAY 尺寸与 Python 协议不一致");
static_assert(WARP_MAP_BYTES == 401464, "WARP_MAP_BYTES 与 Python 协议不一致");
#elif defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(WARP_OVERLAY_ROW) == 172, "WARP_OVERLAY_ROW 尺寸与 Python 协议不一致");
_Static_assert(sizeof(WARP_OVERLAY_PANEL) == 96, "WARP_OVERLAY_PANEL 尺寸与 Python 协议不一致");
_Static_assert(sizeof(WARP_OVERLAY_PANEL_OWNER) == 56, "WARP_OVERLAY_PANEL_OWNER 尺寸与 Python 协议不一致");
_Static_assert(sizeof(WARP_OVERLAY) == 23272, "WARP_OVERLAY 尺寸与 Python 协议不一致");
_Static_assert(WARP_MAP_BYTES == 401464, "WARP_MAP_BYTES 与 Python 协议不一致");
#endif

/* 一条钩子的改写规则：rewrites[钩子下标] */
typedef struct _WARP_REWRITE {
    int arg;    /* 0  改写第几个参数（1..9；0 = 不改写） */
    int slot;   /* 4  从哪个对象槽取替换值（0..WARP_OBJECT_COUNT-1；<0 = 关闭） */
} WARP_REWRITE; /* 8 */

/* 读出来的值怎么解释 */
#define WARP_READ_INT     0     /* int32 */
#define WARP_READ_FLOAT   1     /* float，按位取回来由 py 还原 */
#define WARP_READ_BOOL    2     /* 只取低 8 位当 0/1 */
#define WARP_READ_PTR     3     /* 指针，只给地址不追 */
#define WARP_READ_OBSCURED 4    /* ObscuredInt：value = hidden ^ key（血量/理智那种混淆 int） */
#define WARP_READ_SUM_LIST  5   /* 落点是 List<4B 值类型>：把所有元素求和（铁路通关回合） */
#define WARP_READ_COUNT_LIST 6  /* 落点是 List/Array：只取元素个数 */
#define WARP_READ_TEXT_NUM  7   /* 落点是 il2cpp string*：抽出 ASCII 数字串拼成 int（UI 显示文本） */
#define WARP_READ_BUFF_MASK 8   /* 落点是战斗单位：遍历 buff 链对每个 buff 名算 fnv1a64，
                                 * 命中关注表（WARP_BUFF_WATCH_OFFSET）就置位 —— out=位掩码。
                                 * off[0..3] = 单位buff详情/列表/模型数据/静态id 四个字段偏移。 */
#define WARP_READ_COUNT_DICT 9  /* 落点是 il2cpp Dictionary<*,*>：活跃 entry 数 =
                                 * count(+0x20) - freeCount(+0x28)。il2cpp 字段序是
                                 * count/freeList/freeCount/version（+0x2C 是 version，
                                 * 与 .NET reference source 不同，真机实测纠正）。
                                 * 注意 List/Array 的计数（kind=6）读的是 +0x18。 */

/* 原函数返回值怎么取（thunk 调原函数后按这个类型拿返回值） */
#define WARP_RET_VOID  0        /* 不关心返回值（原 thunk 的行为） */
#define WARP_RET_INT32 1        /* 返回值在 RAX 低 32 位（int 返回的方法） */
#define WARP_RET_FLOAT 2        /* 返回值在 XMM0（float 返回的方法），按位模式带回 */

/* 事件在原函数调用之前还是之后发 */
#define WARP_WHEN_PRE  0        /* 默认：命中瞬间就发（原 thunk 的行为） */
#define WARP_WHEN_POST 1        /* 原函数返回后再发：构造函数要把字段填完才读得到 */

/* 状态 */
#define WARP_ST_IDLE       0   /* 等游戏 */
#define WARP_ST_LOADING    1   /* 游戏在起，il2cpp 还没就绪 */
#define WARP_ST_HOOKING    2   /* 正在装配钩子 */
#define WARP_ST_HOOKED     3   /* 已挂钩 */
#define WARP_ST_ERROR      4

/* 错误码 */
#define WARP_ERR_OK        0
#define WARP_ERR_NO_CONFIG 1
#define WARP_ERR_GA_TIMEOUT 2
#define WARP_ERR_NO_IL2CPP 3
#define WARP_ERR_NO_TARGET 4
#define WARP_ERR_MH_INIT   5
#define WARP_ERR_MH_CREATE 6
#define WARP_ERR_MH_ENABLE 7
#define WARP_ERR_NO_POPUP  8

/* 动作位 */
#define WARP_ACT_POPUP  0x01
#define WARP_ACT_PANEL  0x02
#define WARP_ACT_KILL   0x04
#define WARP_ACT_EVENT  0x08   /* 把这次命中装进事件队列给 py 读 */

/* 一个钩子要么只发事件、要么顺便触发行为，两种位互不干扰 */
#define WARP_ACT_BEHAVIOR (WARP_ACT_POPUP | WARP_ACT_PANEL | WARP_ACT_KILL)

/* 钩子标志 */
#define WARP_HF_BLOCK   0x01
#define WARP_HF_ONCE    0x02   /* 只触发一次 */
#define WARP_HF_DEDUPE  0x04   /* 读链读出来的值没变就不投递事件 */
/* 软锁：保留位。v29 起宿主不再因为启动器断开而自动改写 guard；
 * 启动器正常退出时由 warphook.on_unload() 统一把 HF_SOFT_LOCK 的 guard
 * 写回放行，强杀/崩溃仍会留到游戏重启。 */
#define WARP_HF_SOFT_LOCK 0x08
/* 参数门反向（v15）：默认「命中值等于 guard_value 就放行」，置这一位后变成
 * 「等于才继续拦」。配合 self 探针（probe_index=-1）做「只对某一个实例生效」：
 * 读 InstanceID 当门，非目标全部放行，目标才被拦下改写返回值。 */
#define WARP_HF_GUARD_NEG 0x10
/* v24a：把 XMM0（第一个浮点参数）的位模式写进 vars[probe_slot]。
 * 用于 `UITextMaker::GetSuccessRateToText(float rate)` 这类只有一个 float 形参的
 * 静态方法 —— 这类方法必须配合 BLOCK 使用（thunk 的 DECL 把形参当整数寄存器传，
 * 不放行原方法就不会误传参数）。 */
#define WARP_HF_READ_FLOAT_ARG 0x20
/* v24a：BLOCK 时不再写 ret_const 常量，而是把对象槽 ret_const 里的指针写回 RAX。
 * 用 make_str 造好 il2cpp String 放进槽里，就能替换字符串返回值。 */
#define WARP_HF_RET_OBJ_SLOT   0x40
/* v24a：BLOCK 时把 vars[probe_slot] 里的 float 格式化成 "XX.X%" 并返回新建的
 * il2cpp String。给 UITextMaker::GetSuccessRateToText 这类方法用，免得 Python
 * 侧来不及为每一个不同的比率预先造字符串。 */
#define WARP_HF_RET_FMT_PERCENT 0x80
/* v24b：POST 阶段按 ret_slot(百分比)/ret_const(增量) 改写 int 返回值。
 * ret = ret * scale / 100 + delta；多个订阅者按顺序叠加。 */
#define WARP_HF_RET_TRANSFORM 0x200
/* v24c：调用原方法之前改写 XMM0 里的第一个 float 形参位模式。
 * ret_slot = 百分比倍率，ret_const = 增量；new = old * scale/100 + delta。
 * 不改对象、不 block，直接放行到原方法（用于 Unity Camera setter 这类 float 参数）。 */
#define WARP_HF_FLOAT_ARG_TRANSFORM 0x400
/* v24d：命中时按读链取一个 float，乘倍率，再按同一条链写回最后一步。
 * 用于运行时改序列化字段（如 OnBattleCamZoomClip.template.zoomInfo.size），
 * 链写在 reads[0]，倍率在 ret_slot（百分比）。不 block、不碰资源文件。 */
#define WARP_HF_PATH_SCALE 0x800
/* v27：命中时把第 1 个字符串参数按 textmap.bin（旧文本→目标文本）替换。
 * 用于让 TMP_Text.set_text/SetText 持续输出目标语言，页面重渲染也不会退回。 */
#define WARP_HF_TEXT_MAP 0x1000
#define WARP_HF_FIRED   0x0100 /* 运行时标记：已经触发过 */

typedef struct _WARP_HEADER {
    unsigned int magic;            /* 0   */
    int  version;                  /* 4   */
    int  enabled;                  /* 8   */
    int  hooked;                   /* 12  */
    int  status;                   /* 16  */
    int  last_error;               /* 20  */
    int  heartbeat;                /* 24  已废弃：v29 起不再写入/读取（保留布局） */
    int  standalone;               /* 28  已废弃，v29 起 DLL 始终写 0（保留布局） */
    int  evt_count;                /* 32  钩子命中总次数 */
    int  hook_installed;           /* 36  */
    int  hook_total;               /* 40  */
    int  panel_step;               /* 44  UI 构建卡在第几步（0 = 正常） */
    int  last_event;               /* 48  最近命中的钩子下标 */
    int  fired;                    /* 52  触发过多少次行为 */
    int  ga_found;                 /* 56  1=DLL 已映射 2=域在加载 3=完全就绪 */
    int  popup_ok;                 /* 60  原版弹窗方法是否解析成功 */
    unsigned long long boot_at;    /* 64  引擎就绪时刻 GetTickCount64，delay_ms 从这儿算 */
    int  dedupe_ms;                /* 72  同回合多钩子的去重窗口 */
    unsigned int host_pid;         /* 76  v29：映射该共享内存的游戏进程 PID */
    char log_tail[WARP_LOG_LEN];   /* 80  */
    int  vars[8];                  /* 128 钩子间共享的整数槽：探针结果、计数 */
    /* ---- 命令槽：让 py 能主动命令游戏做事，而不只是挂钩子等它自己触发 ---- */
    int  cmd_seq;                  /* 160  py 每次下命令自增；-1 表示还没用过 */
    int  cmd_ack;                  /* 164  DLL 执行完把 seq 抄回来 */
    int  cmd_type;                 /* 168  1=弹窗 2=杀进程 */
    int  cmd_result;               /* 172  上次执行的结果码（0=成功） */
    char cmd_text[WARP_CMD_TEXT_LEN]; /* 176 弹窗正文 */
} WARP_HEADER;                     /* 432 */

typedef struct _WARP_HOOK {
    char klass[WARP_KLASS_LEN];    /* 0   类名 */
    char method[WARP_METHOD_LEN];  /* 48  方法名 */
    int  argc;                     /* 96  参数个数 */
    int  event_id;                 /* 100 事件号，同号共用一个去重窗口 */
    int  every;                    /* 104 每 N 次触发一次（0/1 = 每次） */
    int  chance;                   /* 108 触发概率 0-100 */
    int  actions;                  /* 112 WARP_ACT_* 位掩码 */
    int  flags;                    /* 116 WARP_HF_* */
    int  hold_ms;                  /* 120 panel 停留毫秒 */
    int  delay_ms;                 /* 124 引擎就绪后再等多久 */
    int  guard_index;              /* 128 参数门：看第几个参数（<0 关闭） */
    int  guard_value;              /* 132 该参数等于它时放行（不拦、不弹） */
    char probe_class[WARP_KLASS_LEN];   /* 136 探针对象类名（空 = 不探针） */
    char probe_method[WARP_METHOD_LEN]; /* 184 探针 getter（0 参） */
    int  probe_index;              /* 232 拿第几个参数当对象（默认 0） */
    int  probe_slot;               /* 236 结果写进 vars[几] */
    int  guard_var;                /* 240 参数门改成比较 vars[几]（>=0 生效） */
    int  text_base;                /* 244 文案从第几句开始挑（多插件分段用） */
    int  read_base;                /* 248 第一条读取链在全局表里的下标 */
    int  read_count;               /* 252 用了几条 */
    int  cache_arg;                /* 256 命中时把第几个参数存进对象槽（<0 关闭） */
    int  cache_slot;               /* 260 存进哪个槽（0..WARP_OBJECT_COUNT-1） */
    int  hits;                     /* 264 运行时：命中数 */
    int  blocked;                  /* 268 运行时：拦下数 */
    int  when;                     /* 272 WARP_WHEN_*：事件在原函数前(0)还是后(1)发 */
    int  ret_kind;                 /* 276 WARP_RET_*：原函数返回值类型（0=不关心） */
    int  ret_slot;                 /* 280 返回值直出的事件格（<0 不直出；与读链别写同一格） */
    int  ret_const;                /* 284 v15：BLOCK 时写回 RAX 的常量（默认 0 = 旧行为） */
    int  guard_self_off;           /* 288 self field offset, <0 off */
    int  guard_self_value;         /* 292 guard value */
    int  write_self_off;           /* 296 field offset to write, <0 off */
    int  write_self_value;         /* 300 value to write */
    int  arg2_old;                 /* 304 */
    int  arg2_new;                 /* 308 */
    int  arg3_old;                 /* 312 */
    int  arg3_new;                 /* 316 */
    int  arg4_old;                 /* 320 */
    int  arg4_new;                 /* 324 */
    int  path_read_ok;             /* 328 path_scale 读链成功数（运行时） */
    int  path_read_fail;           /* 332 path_scale 读链失败数（运行时） */
    int  path_write_ok;            /* 336 path_scale 写链成功数（运行时） */
    int  path_write_fail;          /* 340 非有限值或写链失败数（运行时） */
} WARP_HOOK;                       /* 344 */

typedef char _warp_hook_size_check[(sizeof(WARP_HOOK) == WARP_HOOK_SIZE) ? 1 : -1];

/* 一条读取链：从某个参数出发，按偏移跳 nsteps 次，把落点当成一个值读出来。
 *
 * il2cpp 里的「取字段」只有两种动作：把当前指针加上偏移（内嵌 struct），
 * 或者先解引用再算（class 引用）。所以每一步带一个 deref 位就够了，
 * 不需要知道字段类型 —— 类型只影响最后一步怎么解释（kind）。
 *
 * 钩子把 read_base / read_count 写在自己的钩子槽里，链条本体按下标共用这张全局表。 */
typedef struct _WARP_READ {
    int arg;               /* 0  从第几个参数出发（0 = self，1..3 = 第 1..3 个参数） */
    int nsteps;            /* 4  走几跳（0 = 直接用参数本身） */
    int kind;              /* 8  WARP_READ_* */
    int out;               /* 12 写进事件的哪一格（0=a 1=b 2=c 3=d） */
    int off[WARP_READ_STEPS];    /* 16 每跳的偏移 */
    int deref[WARP_READ_STEPS];  /* 48 每跳是否先解引用 */
} WARP_READ;                /* 80 */

/* 编译期尺寸校验：C 侧改了结构体、Python 侧没跟上（或反过来），这里先炸，
 * 而不是等到真机上读出一堆垃圾值。读链是「钩子表」和「命令代读」共用的
 * 一块内存，两边尺寸一旦漂移，症状全是「数不对」而不是「报错」。 */
typedef char _warp_read_size_check[(sizeof(WARP_READ) == WARP_READ_SIZE) ? 1 : -1];
typedef char _warp_read_steps_check[(WARP_READ_STEPS == 8) ? 1 : -1];

/* 环形队列里的一个事件：py 侧按 events() 批量读走，读完推进 tail。
 *
 * 十二格值（a..l）是给成就那类消费者留的：一条读法往往要「实例号 + 模板号 +
 * 血量 + 上限 + 理智 + 速度」六七个数，伤害钩子更是一次要发行动五件套加
 * 血量五件套 —— 八格就得拆两条钩子再在 Python 里配对，不如一次给够。 */
typedef struct _WARP_EVENT {
    int id;     /* 0  事件号（hook.event_id，0 时用钩子下标） */
    int hook;   /* 4  哪个钩子产生的 */
    int tick;   /* 8  GetTickCount 低 32 位 */
    int a;      /* 12 第 1 格：默认是第 1 个参数，配了读链就是读出来的值 */
    int b;      /* 16 第 2 格 */
    int c;      /* 20 第 3 格 */
    int d;      /* 24 第 4 格：默认 vars[0] 的快照，省一次读 */
    int e;      /* 28 第 5 格 */
    int f;      /* 32 第 6 格 */
    int g;      /* 36 第 7 格 */
    int h;      /* 40 第 8 格 */
    int i;      /* 44 第 9 格 */
    int j;      /* 48 第 10 格 */
    int k;      /* 52 第 11 格 */
    int l;      /* 56 第 12 格 */
} WARP_EVENT;   /* 60 */

#define WARP_EVENT_SLOTS  12  /* 读链的 out 能写到 0..11 */

/* ------------------------------------------------------------------ */
/* il2cpp 接口表（顺序必须和 il2cpp-api-names.txt / Python 侧一致）     */
/* ------------------------------------------------------------------ */

typedef void *(*fn_domain_get)(void);
typedef void **(*fn_domain_get_assemblies)(void *domain, size_t *count);
typedef void *(*fn_assembly_get_image)(void *assembly);
typedef void *(*fn_class_from_name)(void *image, const char *ns, const char *name);
typedef void *(*fn_class_get_method_from_name)(void *klass, const char *name, int argc);
typedef void *(*fn_string_new)(const char *utf8);
typedef void *(*fn_runtime_invoke)(void *method, void *obj, void **params, void **exc);
typedef void *(*fn_thread_attach)(void *domain);
typedef void (*fn_thread_detach)(void *thread);
typedef void *(*fn_object_new)(void *klass);
typedef void *(*fn_class_get_type)(void *klass);
typedef void *(*fn_type_get_object)(void *type);
typedef void *(*fn_array_new)(void *klass, size_t length);
typedef void *(*fn_class_get_parent)(void *klass);
typedef void *(*fn_element_class)(void *array_klass);
typedef void *(*fn_array_new_specific)(void *array_klass, size_t length);
typedef void (*fn_gc_wbarrier_set_field)(void *obj, void **field, void *value);
typedef void *(*fn_object_get_class)(void *obj);
typedef int (*fn_class_is_assignable_from)(void *klass, void *other);
/* Pointer-sized exports: widening only the storage still truncates RAX at
 * this function-call boundary before the handle reaches that storage. */
typedef uintptr_t (*fn_gchandle_new)(void *obj, unsigned int strong);
typedef void (*fn_gchandle_free)(uintptr_t handle);
/* v10：按参数类型选重载 + 读静态字段要用的元数据接口 */
typedef void *(*fn_class_get_methods)(void *klass, void **iter);
typedef const char *(*fn_method_get_name)(const void *method);
typedef unsigned int (*fn_method_get_param_count)(const void *method);
typedef void *(*fn_method_get_param)(const void *method, unsigned int index);
typedef void *(*fn_method_get_return_type)(const void *method);
typedef char *(*fn_type_get_name)(const void *type);
typedef void (*fn_free_mem)(void *mem);
/* v0.9.24b：静态字段读（旧插件的单例姿势 —— SoundManager::_instance 等）。
 * 字段查找沿基类逐层 class_get_field_from_name，记下声明类的 klass 再取值。 */
typedef void *(*fn_class_get_field_from_name)(void *klass, const char *name);
/* IL2CPP export takes FieldInfo + output only, NOT a declaring class.
 * The old three-argument prototype shifted field/output and caused AV. */
typedef void (*fn_field_static_get_value)(void *field, void *value);
/* v28：通用实例字段解析。插件只描述“类名 + 字段名”，不写死偏移。 */
typedef int (*fn_field_get_offset)(const void *field);
typedef const char *(*fn_field_get_name)(const void *field);
typedef void *(*fn_field_get_type)(const void *field);
typedef void (*fn_field_get_value)(void *obj, void *field, void *value);
typedef void (*fn_field_set_value)(void *obj, void *field, void *value);
typedef void *(*fn_class_get_fields)(void *klass, void **iter);
typedef void *(*fn_object_get_class)(void *obj);
typedef const char *(*fn_class_get_name)(void *klass);
/* v24：静态字段写前先显式初始化声明类，避免直接访问未完成类初始化的存储。 */
typedef void (*fn_runtime_class_init)(void *klass);
typedef void (*fn_field_static_set_value)(void *field, void *value);

