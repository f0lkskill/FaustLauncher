/* warp_cmd.c —— 命令泵：py 主动下发的命令在主线程执行
 *
 * 由 warp_host.c 拆分而来（原第 941-1127 行）。
 * P6 起命令槽不再只有弹窗/杀进程：还有对象构造（MAKE/STR）、方法调用（CALL）
 * 和槽释放（RELEASE）。构造出来的对象挂 il2cpp 强句柄防 GC 收走，写进对象槽；
 * 等下一次同槽写入或 py 主动 release 时解掉。句柄表在 DLL 静态内存
 * （g_gc_handles），不进共享内存 —— 对象槽本身只有指针，Python 不需要看到句柄。
 */
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
#include <setjmp.h>

#include "warp_internal.h"
#include "warp_prof.h"

/* ------------------------------------------------------------------ */
/* 命令泵                                                              */
/*                                                                     */
/* py 侧 `host.popup("...")` 只是往命令槽里写一句话并递增序号；真正     */
/* 弹窗发生在游戏主线程（FixedUpdate / 任意钩子命中）里。这样调用方    */
/* 像写普通代码一样一行搞定，又不用担心理线程碰 Unity UI。              */
/* ------------------------------------------------------------------ */

/* ------------------------------------------------------------------ */
/* invoke 保护                                                         */
/*                                                                     */
/* 调用方传错参数、或时机不对（比如不在战斗里调战斗音频接口），il2cpp   */
/* 或者它内部的 native 代码会直接访问违例，把整个游戏带走。这里用一个   */
/* VEH 只接管「我们正在 invoke」这个窗口里的异常，把它变成一次失败的    */
/* 返回值。                                                            */
/*                                                                     */
/* longjmp 会跳过 il2cpp 的栈展开，异常之后它自己的中间状态可能不干净， */
/* 所以异常路径只做「退出去」：命令返回失败、钩子里当没读到。正常路径   */
/* 完全不受影响（VEH 只在异常时才会被调用）。                          */
/* ------------------------------------------------------------------ */

static jmp_buf s_invoke_jmp;
static volatile LONG s_invoke_depth;
static volatile DWORD s_invoke_tid; /* 谁在 invoke —— VEH 必须认线程 */
static PVOID s_invoke_veh;

static LONG CALLBACK warp_invoke_veh(EXCEPTION_POINTERS *ep)
{
    (void)ep;
    if (s_invoke_depth <= 0)
        return EXCEPTION_CONTINUE_SEARCH;
    /* 只拦我们自己那次 invoke 所在的线程。别的线程这时候炸，跟我们无关， */
    /* 拿它的栈去 longjmp 到 s_invoke_jmp 会把两层栈都弄坏。 */
    if (GetCurrentThreadId() != s_invoke_tid)
        return EXCEPTION_CONTINUE_SEARCH;
    s_invoke_depth = 0;
    longjmp(s_invoke_jmp, 1);
}

/* 直接按 il2cpp 原生 ABI 调用 methodPointer：(self,) args..., MethodInfo*。
 * runtime_invoke 走统一反射入口，每次调用都有可观开销；快照一回合几百次
 * 调用会累计到秒级。玻璃窗 v2.2 的 SafeCall 就是直接调 methodPointer。
 * 这里只接受指针/整数参数（Arena 只支持 h/i），返回值按整数寄存器读取。 */
uintptr_t warp_fast_call(void *method, void *target, int is_static,
                           const uintptr_t *args, int argc)
{
    typedef uintptr_t (*WarpRawFn)(uintptr_t, uintptr_t, uintptr_t,
                                   uintptr_t, uintptr_t, uintptr_t,
                                   uintptr_t, uintptr_t);
    void *fp;
    uintptr_t a[8] = {0};
    int n = 0, i;

    if (!method || argc < 0 || argc > 6)
        return 0;
    fp = warp_method_pointer(method);
    if (!fp)
        return 0;
    if (!is_static)
        a[n++] = (uintptr_t)target;
    for (i = 0; i < argc && n < 7; i++)
        a[n++] = args ? args[i] : 0;
    if (n < 8)
        a[n] = (uintptr_t)method;
    return ((WarpRawFn)fp)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7]);
}

static int warp_return_is_bool(void *method)
{
    void *type;
    const char *name;
    if (!method || !g_ic.method_get_return_type || !g_ic.type_get_name)
        return 0;
    type = g_ic.method_get_return_type(method);
    name = type ? g_ic.type_get_name(type) : NULL;
    return name && strcmp(name, "System.Boolean") == 0;
}

void *warp_safe_invoke(void *method, void *target, void **params, void **exc)
{
    void *ret = NULL;

    if (!method || !g_ic.runtime_invoke) {
        if (exc)
            *exc = NULL;
        return NULL;
    }
    if (0) {
        /* 0.9.14：VEH + longjmp 这条路废弃了。真机上它「接住」第一击之后，
         * 游戏还能再活一分多钟，然后崩在完全无关的地方（Player.log 栈上
         * 一个 warp_host 帧都没有）—— 因为 longjmp 跳过了 il2cpp 的托管栈
         * 展开，运行时状态是脏的。托管异常本来就由 &exc 正常返回，不需要
         * 我们插手；原生 AV 拦下来也救不回来，只会把状态弄得更烂。
         * 真正的护栏改在 Python 侧：Host.call 只认白名单里的方法。 */
        if (!s_invoke_veh)
            s_invoke_veh = AddVectoredExceptionHandler(1, warp_invoke_veh);
    }
    if (exc)
        *exc = NULL;
    if (1) {
        s_invoke_tid = GetCurrentThreadId();
        s_invoke_depth++;
        ret = g_ic.runtime_invoke(method, target, params, exc);
        s_invoke_depth--;
        s_invoke_tid = 0;
    } else {
        /* 跳回来了：调用炸了。给上层一个非 NULL 的 exc，按「抛异常」处理。 */
        s_invoke_depth = 0;
        s_invoke_tid = 0;
        ret = NULL;
        if (exc)
            *exc = (void *)(ULONG_PTR)1;
    }
    return ret;
}

/* v10.2: GC 句柄表 —— 必须 pointer-sized。0.9.14 以前它是 unsigned int[32]，
 * 而 Unity 6（Boehm 64 位）的 il2cpp_gchandle_new 返回 64 位句柄：存进 32 位
 * 槽位被截断，之后 gchandle_free(截断值) 直接 AV —— 这才是 0.9.15 拆句柄时
 * 误判的「句柄不可信」的真因。拆句柄后换来新雷：make_str 造的字符串裸指针
 * 躺在共享内存里，GC 扫描范围不含 MAP，下一次 GC 就把字符串回收，随后的
 * call 拿到悬空指针崩在游戏内部（0.9.18 / 0.9.19 / 0.9.21 三次
 * IsLoadedBank 崩溃同根）。所以句柄回归，并且用完整 64 位。 */
static uintptr_t g_gc_handles[WARP_OBJECT_COUNT];

/* 往对象槽落一个指针。句柄清理只允许挂新句柄的路径（worker 命令线程）
 * 做 —— 游戏线程的钩子事件落槽（with_handle=0）绝不 free：游戏线程没有
 * GC 挂起权，gchandle_free 撞上 GC 移动/回收窗口直接 AV。第 8/9 次崩溃
 * 栈（Player.log）：warp_hook stub → warp_slot_put → gchandle_free
 * （返回地址 RVA 0x3541）。旧句柄多保活一两个旧对象无害，留给下一次
 * with_handle=1 的 put 统一清理（旧插件的做法同款：钩子路径不碰句柄）。 */
void warp_slot_put(int slot, void *obj, int with_handle)
{
    void **objs;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return;
    objs = warp_objects();
    if (!objs)
        return;
    if (with_handle && g_gc_handles[slot]) {
        if (g_ic.gchandle_free)
            g_ic.gchandle_free(g_gc_handles[slot]);
        g_gc_handles[slot] = 0;
    }
    objs[slot] = obj;
    if (with_handle && obj && g_ic.gchandle_new)
        g_gc_handles[slot] = g_ic.gchandle_new(obj, 0);
}

void *warp_slot_get(int slot)
{
    void **objs;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return NULL;
    objs = warp_objects();
    return objs ? objs[slot] : NULL;
}

/* ------------------------------------------------------------------ */
/* 对象构造与方法调用（P6）                                             */
/*                                                                     */
/* 参数值从 vars[0..5] 来（打包字里带 argc），每个参数的类型记在         */
/* cmd_text 的 "#..." 后缀里：i=int32、f=float、p=引用（vars 值就是      */
/* 指针）。先按 direct 所需把参数搬进本地缓冲再取址；runtime_invoke 前 */
/* 仅将引用参数转换为对象本身，值类型仍传存储地址（两种 ABI 不同）。     */
/* 返回值：box 值（int/float）在 +0x10 解包写 vars[6]；引用返回落        */
/* vars[7] 指定的槽并挂句柄。                                           */
/* ------------------------------------------------------------------ */

/* 解析 "#iifp" 后缀。没有后缀时全按 int 处理（构造大多没有参数，这里
 * 宽松点省得 py 忘写后缀就炸）。 */
static void warp_cmd_argkinds(const char *text, char *kinds, int max)
{
    const char *hash = strchr(text, '#');
    int i = 0;

    if (hash) {
        for (hash++; *hash && i < max; hash++) {
            if (*hash == WARP_CMD_ARG_I || *hash == WARP_CMD_ARG_F ||
                *hash == WARP_CMD_ARG_P || *hash == WARP_CMD_ARG_M)
                kinds[i++] = *hash;
        }
    }
    for (; i < max; i++)
        kinds[i] = WARP_CMD_ARG_I;
}

/* 从 cmd_text 头部截出一段名字（到 '#'、'\0' 或 max 为止）。 */
static void warp_cmd_name_until(const char *text, char *out, size_t max)
{
    const char *end = text;
    size_t n;

    while (*end && *end != '#' && *end != ':' && (size_t)(end - text) < max - 1)
        end++;
    n = (size_t)(end - text);
    memcpy(out, text, n);
    out[n] = '\0';
}

/* ---- 按参数类型选重载（v10） -------------------------------------
 * 老路子 warp_find_method 只按「名字 + 参数个数」找，碰到
 * IsLoadedBank(AssetReference) / IsLoadedBank(string) 这种同参数个数的
 * 重载会挑错，把字符串当对象指针传进去 —— 崩在游戏内部（0.9.16 实测）。
 * 这里照旧插件 BattleBGMExtend 的 method() 做法，把每个参数的类型名也
 * 一起比一遍。类型串写在 cmd_text 的 '|' 之后，逗号分隔：
 *   S=System.String  B=System.Boolean  I=System.Int32  F=System.Single
 *   L=System.Int64   D=System.Double   V=System.Void
 *   O 或 ?=不校验（任意类型）
 * 末尾带 '&' 表示 byref（例如 EventInstance&），比对时按 byref 处理。
 */
static void warp_cmd_sig(const char *text, char *sig, size_t max)
{
    const char *bar;
    size_t n;

    sig[0] = '\0';
    if (!text || max < 2)
        return;
    bar = strchr(text, '|');
    if (!bar)
        return;
    bar++;
    n = strlen(bar);
    if (n >= max)
        n = max - 1;
    memcpy(sig, bar, n);
    sig[n] = '\0';
}

static const char *warp_type_full(char abbr)
{
    switch (abbr) {
    case 'S': return "System.String";
    case 'B': return "System.Boolean";
    case 'I': return "System.Int32";
    case 'F': return "System.Single";
    case 'L': return "System.Int64";
    case 'D': return "System.Double";
    case 'V': return "System.Void";
    default:  return NULL;
    }
}

/* 比对第 index 个参数；want 可以是单字符缩写，也可以是全名。 */
static int warp_param_matches(const void *method, int index, const char *want)
{
    const void *type;
    char *actual;
    char buf[96];
    size_t n;
    int ok;

    if (!g_ic.method_get_param || !g_ic.type_get_name)
        return 0;
    n = strlen(want);
    while (n && (want[n - 1] == '&' || want[n - 1] == ' '))
        n--;
    if (n == 0)
        return 0;
    if (n == 1 && (want[0] == 'O' || want[0] == '?'))
        return 1;                       /* 通配，不校验 */
    if (n == 1) {
        const char *full = warp_type_full(want[0]);

        if (!full)
            return 0;
        n = strlen(full);
        if (n >= sizeof(buf))
            return 0;
        memcpy(buf, full, n + 1);
    } else {
        if (n >= sizeof(buf))
            n = sizeof(buf) - 1;
        memcpy(buf, want, n);
        buf[n] = '\0';
    }
    type = g_ic.method_get_param(method, (unsigned int)index);
    if (!type)
        return 0;
    actual = g_ic.type_get_name(type);
    if (!actual)
        return 0;
    ok = (strcmp(actual, buf) == 0);
    if (!ok) {
        /* 有的版本把 byref 写成 "Type&"，也认 */
        size_t alen = strlen(actual);
        size_t blen = strlen(buf);

        if (alen == blen + 1 && actual[alen - 1] == '&' &&
            strncmp(actual, buf, blen) == 0)
            ok = 1;
    }
    if (g_ic.free_mem)
        g_ic.free_mem(actual);
    return ok;
}

static int warp_sig_match(const void *method, int argc, const char *sig)
{
    const char *p = sig;
    int i;

    for (i = 0; i < argc; i++) {
        const char *comma = strchr(p, ',');
        size_t n = comma ? (size_t)(comma - p) : strlen(p);
        char want[96];

        if (n >= sizeof(want))
            n = sizeof(want) - 1;
        memcpy(want, p, n);
        want[n] = '\0';
        if (!warp_param_matches(method, i, want))
            return 0;
        if (!comma)
            return (i == argc - 1);
        p = comma + 1;
    }
    return 1;
}

/* 带签名的查找原来每次都遍历 class_get_methods —— 一个类上千个方法，
 * Arena 里的 INVOKE/CALL_* 每回合几十次，直接把游戏主线程拖到秒级。
 * 这里按 (klass, name, argc, sig) 做一次缓存；类/方法在 il2cpp 里是稳定的。 */
typedef struct {
    void *klass;
    void *method;
    int argc;
    char name[96];
    char sig[32];
} WarpTypedMethodCache;

static SRWLOCK s_typed_method_cache_lock = SRWLOCK_INIT;
static WarpTypedMethodCache s_typed_method_cache[192];
static volatile LONG s_typed_method_cache_next;

static void *warp_find_method_typed(void *klass, const char *name, int argc,
                                    const char *sig)
{
    const char *sig_text = sig ? sig : "";
    void *iter = NULL;
    const void *m;
    int i;

    if (klass && name && *name && argc >= 0) {
        AcquireSRWLockShared(&s_typed_method_cache_lock);
        for (i = 0; i < 192; i++) {
            WarpTypedMethodCache *entry = &s_typed_method_cache[i];
            if (entry->method && entry->klass == klass &&
                entry->argc == argc && strcmp(entry->name, name) == 0 &&
                strcmp(entry->sig, sig_text) == 0) {
                void *found = entry->method;
                ReleaseSRWLockShared(&s_typed_method_cache_lock);
                return found;
            }
        }
        ReleaseSRWLockShared(&s_typed_method_cache_lock);
    }

    if (!g_ic.class_get_methods || !g_ic.method_get_name ||
        !g_ic.method_get_param_count)
        return NULL;
    while ((m = g_ic.class_get_methods(klass, &iter)) != NULL) {
        if (strcmp(g_ic.method_get_name(m), name) != 0)
            continue;
        if ((int)g_ic.method_get_param_count(m) != argc)
            continue;
        if (warp_sig_match(m, argc, sig)) {
            if (klass && name && *name && argc >= 0) {
                int slot = (int)(InterlockedIncrement(&s_typed_method_cache_next) - 1) % 192;
                AcquireSRWLockExclusive(&s_typed_method_cache_lock);
                s_typed_method_cache[slot].klass = klass;
                s_typed_method_cache[slot].method = (void *)m;
                s_typed_method_cache[slot].argc = argc;
                lstrcpynA(s_typed_method_cache[slot].name, name,
                          (int)sizeof(s_typed_method_cache[slot].name));
                lstrcpynA(s_typed_method_cache[slot].sig, sig_text,
                          (int)sizeof(s_typed_method_cache[slot].sig));
                ReleaseSRWLockExclusive(&s_typed_method_cache_lock);
            }
            return (void *)m;
        }
    }
    return NULL;
}

static int warp_cmd_build_params(int argc, const char *kinds,
                                 void *params[], int *ival, float *fval,
                                 void **pval)
{
    int i;

    if (argc > 6)
        return WARP_CMD_RES_BAD_ARGC;
    for (i = 0; i < argc; i++) {
        int v = g_hdr->vars[i];
        switch (kinds[i]) {
        case WARP_CMD_ARG_F:
            ival[i] = v;                    /* vars 里存的就是 float 的位模式 */
            memcpy(&fval[i], &ival[i], 4);
            params[i] = &fval[i];
            break;
        case WARP_CMD_ARG_P:
            /* v10.1：vars 只有 32 位，塞 64 位指针必被截断（游戏拿到野指针直接 AV）。
             * 现在约定 vars 里放的是「对象槽号」，指针在宿主侧查表取。 */
            if (v < 0 || v >= WARP_OBJECT_COUNT)
                return WARP_CMD_RES_BAD_ARGC;
            pval[i] = warp_objects()[v];
            params[i] = &pval[i];
            break;
        case WARP_CMD_ARG_M:
            /* out 参数：v 是 MAP 内缓冲的块内偏移，直接把那块地址给 il2cpp。
             * 游戏往这里写值类型（如 FMOD EventInstance），Python 侧读同一块。 */
            if (v < 0 || v >= WARP_CMD_BUF_COUNT * WARP_CMD_BUF_SIZE)
                return WARP_CMD_RES_BAD_ARGC;
            params[i] = (char *)g_hdr + WARP_CMD_BUF_OFFSET + v;
            break;
        default:
            ival[i] = v;
            params[i] = &ival[i];
            break;
        }
    }
    return 0;
}

/* build_params deliberately retains pointer-to-storage packing for direct.
 * il2cpp_runtime_invoke instead consumes reference objects directly; value and
 * out-buffer parameters must retain their addresses. Apply only at that ABI. */
static void warp_cmd_invoke_params(int argc, const char *kinds,
                                   void *params[], void *pval[])
{
    int i;

    for (i = 0; i < argc; i++) {
        if (kinds[i] == WARP_CMD_ARG_P)
            params[i] = pval[i];
    }
}

int warp_cmd_make(int argc, int slot, const char *argkinds_text)
{
    char kinds[8];
    void *params[6] = {0};      /* 零初始化：桩/游调试环境可以安全扫整个数组 */
    int ival[6];
    float fval[6];
    void *pval[6];
    char name[64];
    void *klass;
    void *obj = NULL;
    int rc;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    warp_cmd_name_until(g_hdr->cmd_text, name, sizeof(name));
    klass = warp_find_class(g_domain, name);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;
    obj = g_ic.object_new(klass);       /* object_new 只分配不调构造 */
    if (!obj)
        return WARP_CMD_RES_FAIL;
    if (argc > 0) {
        void *ctor = warp_find_method(klass, ".ctor", argc);
        void *exc = NULL;

        if (!ctor) {
            return WARP_CMD_RES_NO_METHOD;
        }
        warp_cmd_argkinds(argkinds_text, kinds, 6);
        rc = warp_cmd_build_params(argc, kinds, params, ival, fval, pval);
        if (rc)
            return rc;
        warp_cmd_invoke_params(argc, kinds, params, pval);
        {
            char tbuf[160];
            snprintf(tbuf, sizeof(tbuf), "make: name=%.64s::.ctor via=runtime_invoke argc=%d",
                     name, argc);
            warp_log(tbuf, 0);
        }
        g_ic.runtime_invoke(ctor, obj, params, &exc);
        if (exc)
            return WARP_CMD_RES_EXCEPTION;
    }
    warp_slot_put(slot, obj, 1);
    return WARP_CMD_RES_OK;
}

/* ------------------------------------------------------------------ */
/* methodPointer 直调（v0.9.24）                                        */
/*                                                                     */
/* direct 与 runtime_invoke 的参数 ABI 不同，不能把崩溃归咎于 invoke。 */
/* 旧插件 BattleBGMExtend 的查音库/加载音库实际使用 runtime_invoke：    */
/* string 传对象本身，bool 传地址（battlebgmextend.c:275/287）。         */
/* 这里保留 methodPointer 直调通道；先验证指针位于 GameAssembly 可执行 */
/* 页，再按 C 调用约定调用。~i 通道另做引用参数转换，不能共用打包：    */
/*   实例方法  ret f(this, args..., const MethodInfo*)                  */
/*   静态方法  ret f(args..., const MethodInfo*)                        */
/*   引用返回  隐藏 sret 首参（Win x64：大于 8 字节的返回走 rcx）        */
/* bool/int 返回在 rax 低 32 位（il2cpp 代码生成对 bool 做 movzx，高位  */
/* 干净）；float 返回在 xmm0。参数只收 64 位通用寄存器可容的形状         */
/* （指针/整型）—— 浮点参数、更多参数以后按需再加。                     */
/* ------------------------------------------------------------------ */

/* methodPointer 必须落在 GameAssembly 的可执行页里才敢调。 */
static int warp_direct_fp_ok(const void *fp)
{
    MEMORY_BASIC_INFORMATION mb;
    HMODULE ga;

    if (!fp || !VirtualQuery(fp, &mb, sizeof(mb)))
        return 0;
    ga = GetModuleHandleW(L"GameAssembly.dll");
    if (!ga || mb.AllocationBase != (void *)ga)
        return 0;
    return (mb.Protect & (PAGE_EXECUTE | PAGE_EXECUTE_READ |
                          PAGE_EXECUTE_READWRITE |
                          PAGE_EXECUTE_WRITECOPY)) != 0;
}

#define WDC_VA_0
#define WDC_VA_1 void *,
#define WDC_VA_2 void *, void *,
#define WDC_VA_3 void *, void *, void *,
#define WDC_VA_4 void *, void *, void *, void *,
#define WDC_VA_5 void *, void *, void *, void *, void *,

#define WDC_AI_0
#define WDC_AI_1 a[0],
#define WDC_AI_2 a[0], a[1],
#define WDC_AI_3 a[0], a[1], a[2],
#define WDC_AI_4 a[0], a[1], a[2], a[3],
#define WDC_AI_5 a[0], a[1], a[2], a[3], a[4],

#define WDC_INVOKE(N) do { \
    if (retkind == WARP_CMD_RET_REF) { \
        void *sret = NULL; \
        if (target) \
            ((void (*)(void *, WDC_VA_##N void *, void *))fp)(&sret, target, WDC_AI_##N mi); \
        else \
            ((void (*)(WDC_VA_##N void *, void *))fp)(&sret, WDC_AI_##N mi); \
        *out_ref = sret; \
    } else if (retkind == WARP_CMD_RET_FLOAT) { \
        if (target) \
            *out_flt = ((float (*)(void *, WDC_VA_##N void *))fp)(target, WDC_AI_##N mi); \
        else \
            *out_flt = ((float (*)(WDC_VA_##N void *))fp)(WDC_AI_##N mi); \
    } else { \
        if (target) \
            *out_int = (long long)(uintptr_t)((void *(*)(void *, WDC_VA_##N void *))fp)(target, WDC_AI_##N mi); \
        else \
            *out_int = (long long)(uintptr_t)((void *(*)(WDC_VA_##N void *))fp)(WDC_AI_##N mi); \
    } } while (0)

/* 返回 0 成功（值经 out_int/out_flt/out_ref 带出）；负数 = 没进调用就失败。 */
static int warp_direct_call(void *method, void *target, void **params, int argc,
                            int retkind, long long *out_int, float *out_flt,
                            void **out_ref)
{
    void *a[5] = {0};
    void *fp;
    void *mi = method;
    int i;

    if (!method)
    {
        warp_log("direct: no method", 0);
        return -1;
    }
    memcpy(&fp, method, sizeof(fp));    /* MethodInfo 首字段 = methodPointer */
    if (!warp_direct_fp_ok(fp))
    {
        MEMORY_BASIC_INFORMATION mb2;
        HMODULE ga2 = GetModuleHandleW(L"GameAssembly.dll");
        char tbuf[160];
        int q = fp ? VirtualQuery(fp, &mb2, sizeof(mb2)) : 0;
        snprintf(tbuf, sizeof(tbuf),
                 "direct: fp check m=%llx fp=%llx ga=%llx q=%d",
                 (unsigned long long)(uintptr_t)method,
                 (unsigned long long)(uintptr_t)fp,
                 (unsigned long long)(uintptr_t)ga2, q);
        warp_log(tbuf, 0);
        if (q)
        {
            snprintf(tbuf, sizeof(tbuf),
                     "direct: alloc=%llx protect=%x state=%x",
                     (unsigned long long)(uintptr_t)mb2.AllocationBase,
                     (unsigned)mb2.Protect, (unsigned)mb2.State);
            warp_log(tbuf, 0);
        }
        return -2;
    }
    if (argc < 0 || argc > 5)
        return -3;
    for (i = 0; i < argc; i++)
        a[i] = params[i] ? *(void **)params[i] : NULL;

    switch (argc) {
    case 0: WDC_INVOKE(0); break;
    case 1: WDC_INVOKE(1); break;
    case 2: WDC_INVOKE(2); break;
    case 3: WDC_INVOKE(3); break;
    case 4: WDC_INVOKE(4); break;
    default: WDC_INVOKE(5); break;
    }
    return 0;
}

int warp_cmd_call(int argc, int slot, int retkind, int out_slot, const char *argkinds_text)
{
    char kinds[8];
    void *params[6] = {0};
    int ival[6];
    float fval[6];
    void *pval[6];
    char name[64];
    char mname[48];
    char text2[256];
    const char *sep;
    void *klass;
    void *method;
    void *target = NULL;
    int rc;
    /* v0.9.25b：text 尾部带 "~i" = 走 runtime_invoke 而不是 methodPointer 直调。
     * 为什么要双通道：泛型基类方法（SingletonBehavior`1::get_Instance）的
     * 直调尾参是 MethodInfo*，但共享泛型代码要 RGCTX —— 真机探针
     * （test/_v925_probe.py，0.9.25 日志版）证明：方法找到、指针验证通过、
     * 调用本身 AV。runtime_invoke 走 invoker_method 转发器，正确处理泛型
     * 上下文 —— v0.9.23 真机 get_Instance invoke 成功拿到过单例。
     * 普通类方法仍走直调（旧插件 23 条 hook 同款姿势）。 */
    int via_invoke = 0;

    if (out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    /* 槽号打包成一个字节，-1 落进来是 0xFF —— 约定 0xFF = 静态调用。 */
    if (slot >= WARP_OBJECT_COUNT) {
        if (slot != 0xFF)
            return WARP_CMD_RES_BAD_SLOT;
        slot = -1;
    }
    /* text = "Ns.Klass::Method#kind..."；类名必有，this 可选（slot<0 = 静态调用）。
     * v0.9.23 起文本由调用方传入（泵传 g_hdr->cmd_text，worker 传任务拷贝），
     * 函数本身不再读共享 MAP —— worker 执行期间 py 覆盖 cmd_text 也不会撕裂。 */
    if (!argkinds_text || !argkinds_text[0])
        return WARP_CMD_RES_NO_METHOD;
    /* 私有拷贝上剥 "~i" 标志 —— 原文可能是共享 MAP（pump 路径），就地改不干净。
     * 标志放在 text 任意处都行（类名/方法名/sig 都不含 '~'），约定放末尾。 */
    lstrcpynA(text2, argkinds_text, (int)sizeof(text2));
    {
        char *tilde = strchr(text2, '~');
        if (tilde && tilde[1] == 'i') {
            via_invoke = 1;
            *tilde = '\0';
        }
    }
    argkinds_text = text2;
    sep = strstr(argkinds_text, "::");
    if (!sep)
        return WARP_CMD_RES_NO_METHOD;
    warp_cmd_name_until(argkinds_text, name, sizeof(name));
    warp_cmd_name_until(sep + 2, mname, sizeof(mname));
    klass = warp_find_class(g_domain, name);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;
    {
        char sig[WARP_CMD_SIG_MAX];

        warp_cmd_sig(sep, sig, sizeof(sig));
        if (sig[0])
            method = warp_find_method_typed(klass, mname, argc, sig);
        else
            method = warp_find_method(klass, mname, argc);
    }
    {
        char tbuf[240];
        snprintf(tbuf, sizeof(tbuf), "call: name=%s::%s via=%s m=%llx slot=%d argc=%d",
                 name, mname, via_invoke ? "runtime_invoke" : "direct",
                 (unsigned long long)(uintptr_t)method, slot, argc);
        warp_log(tbuf, 0);
    }
    if (!method)
        return WARP_CMD_RES_NO_METHOD;
    if (slot >= 0) {
        target = warp_slot_get(slot);
        if (!target)
            return WARP_CMD_RES_FAIL;      /* 槽是空的，对象可能已被释放 */
    }
    warp_cmd_argkinds(sep, kinds, 6);
    rc = warp_cmd_build_params(argc, kinds, params, ival, fval, pval);
    if (rc)
        return rc;
    if (via_invoke) {
        /* ~i 通道：泛型共享方法专用。invoke 对值类型返回 boxed 对象（头 16
         * 字节后是值），引用类型直接返回对象指针。AV 由 worker 舱的 VEH 接住
         * （v0.9.23 起真机验证进程不死），只会记一次 recovered。 */
        void *ret = NULL;
        void *exc = NULL;

        warp_cmd_invoke_params(argc, kinds, params, pval);
        ret = warp_safe_invoke(method, target, params, &exc);
        if (exc)
            return WARP_CMD_RES_FAIL;
        if (retkind == WARP_CMD_RET_INT32)
            g_hdr->vars[6] = ret ? *(int *)((char *)ret + 16) : 0;
        else if (retkind == WARP_CMD_RET_FLOAT) {
            float fv = ret ? *(float *)((char *)ret + 16) : 0.0f;

            memcpy(&g_hdr->vars[6], &fv, 4);
        } else if (retkind == WARP_CMD_RET_REF) {
            if (out_slot < 0)
                return WARP_CMD_RES_BAD_SLOT;
            warp_slot_put(out_slot, ret, 1);
        }
        return WARP_CMD_RES_OK;
    }
    /* 保留 direct 通道的 pointer-to-storage 打包；只有 ~i 分支转换引用参数。
     * 不因修复 runtime_invoke ABI 而改变现有 methodPointer 调用约定。 */
    {
        long long bits = 0;
        float xf = 0.0f;
        void *ref = NULL;

        rc = warp_direct_call(method, target, params, argc, retkind,
                              &bits, &xf, &ref);
        if (rc)
            return WARP_CMD_RES_FAIL;  /* -1 无方法 / -2 指针验证不过 / -3 参数超限 */
        if (retkind == WARP_CMD_RET_INT32)
            g_hdr->vars[6] = (int)(bits & 0xFFFFFFFFll);
        else if (retkind == WARP_CMD_RET_FLOAT) {
            memcpy(&g_hdr->vars[6], &xf, 4);   /* 位模式直通，py 侧按 float 解 */
        } else if (retkind == WARP_CMD_RET_REF) {
            if (out_slot < 0)
                return WARP_CMD_RES_BAD_SLOT;
            /* 返回的引用挂强句柄，py 用完 release —— 不挂的话下次 GC 一到就没了。 */
            warp_slot_put(out_slot, ref, 1);
        }
    }
    return WARP_CMD_RES_OK;
}

int warp_cmd_str(int slot, const char *text)
{
    void *str;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    str = g_ic.string_new(text ? text : "");
    if (!str)
        return WARP_CMD_RES_FAIL;
    warp_slot_put(slot, str, 1);
    return WARP_CMD_RES_OK;
}

int warp_cmd_release(int slot)
{
    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    warp_slot_put(slot, NULL, 0);
    return WARP_CMD_RES_OK;
}

/* 主线程直接设置 TMP 文本：对象槽里放 TextMeshProUGUI/TMP_Text 组件，
 * cmd_text 是新文本。Python 侧跨进程 runtime_invoke set_text 会崩，
 * 这里在游戏进程内用 il2cpp_string_new + runtime_invoke，和 BattleSnark 同路。 */
int warp_cmd_set_text(int slot, const char *text)
{
    void *obj, *str;
    char tbuf[160];

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!obj)
        return WARP_CMD_RES_FAIL;
    if (!g_ic.string_new)
        return WARP_CMD_RES_FAIL;
    str = g_ic.string_new(text ? text : "");
    if (!str)
        return WARP_CMD_RES_FAIL;
    /* 直接写 TMP_Text.m_text（0xE0）与 dirty 位（m_havePropertiesChanged=0x3B8），
     * 不走 set_text setter —— setter 会触发游戏 UI/本地化内部逻辑并崩溃。
     * TMP 下一帧检测到 dirty 后自行重建网格。 */
    *(void **)((char *)obj + 0xE0) = str;
    *((unsigned char *)obj + 0x3B8) = 1;
    /* 字段改了不会自动重排；显式 ForceMeshUpdate(false,false) 重建网格。 */
    {
        void *klass = *(void **)obj;
        void *method = warp_find_method(klass, "ForceMeshUpdate", 2);
        if (method && g_ic.runtime_invoke) {
            unsigned char b0 = 0, b1 = 0;
            void *params[2];
            void *exc = NULL;
            params[0] = &b0;
            params[1] = &b1;
            g_ic.runtime_invoke(method, obj, params, &exc);
            if (exc)
                warp_log("set_text: ForceMeshUpdate exception", 0);
        } else {
            warp_log("set_text: ForceMeshUpdate not found", 0);
        }
    }
    snprintf(tbuf, sizeof(tbuf), "set_text: slot=%d len=%d m_text ok", slot,
             (int)strlen(text ? text : ""));
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

/* ================================================================== */
/* v27：UI 本地化热重载                                                */
/*                                                                    */
/* 为什么需要它：TextDataSet._uiList（主界面/设置界面的文本表）只在   */
/* 启动时按当时语言加载一次。游戏自己的 LoadLocal 只重载登录/下载/战斗 */
/* 提示 4 张表，运行时切语言不会重建 _uiList，所以设置界面会一直停在  */
/* 旧语言。这里把目标语言的 key→content 直接写回对应的 TextData_UI，  */
/* 再让所有 UITextDataLoader 重跑自己的 SetText()。这样旧界面立即  */
/* 刷新，新打开的面板也会读到新文本。                                  */
/*                                                                    */
/* 通信方式：Python 写好 addons/WarpHook/uilang.bin，再用命令通知宿主。*/
/* 文件格式（小端）：                                                  */
/*   u32 magic 'WUIL' / u32 count                                     */
/*   每项：u32 key_len / u32 text_len / key(utf-8,含\0) / text(...)    */
/* ================================================================== */

#define WARP_UILANG_MAGIC 0x4C495557u   /* "WUIL" */

static void warp_root_string(void *str);
static fn_gc_wbarrier_set_field warp_wbarrier_by_name(const char *name);
static const char *warp_split_optional_name(char *text);

static int warp_uilang_path(wchar_t *out, DWORD cap)
{
    DWORD n = GetModuleFileNameW(g_hinst, out, cap);
    wchar_t *slash;

    if (!n || n >= cap)
        return 0;
    slash = wcsrchr(out, L'\\');
    if (!slash)
        return 0;
    slash[1] = L'\0';
    if (wcslen(out) + 11 >= cap)
        return 0;
    wcscat(out, L"uilang.bin");
    return 1;
}

static char *warp_read_file(const wchar_t *path, DWORD *out_len)
{
    HANDLE f;
    LARGE_INTEGER size;
    DWORD got = 0;
    char *buf;

    *out_len = 0;
    f = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                    NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE)
        return NULL;
    if (!GetFileSizeEx(f, &size) || size.QuadPart <= 8 ||
        size.QuadPart > 256ll * 1024 * 1024) {
        CloseHandle(f);
        return NULL;
    }
    buf = (char *)malloc((size_t)size.QuadPart);
    if (!buf) {
        CloseHandle(f);
        return NULL;
    }
    if (!ReadFile(f, buf, (DWORD)size.QuadPart, &got, NULL) ||
        got != (DWORD)size.QuadPart) {
        free(buf);
        CloseHandle(f);
        return NULL;
    }
    CloseHandle(f);
    *out_len = got;
    return buf;
}

static void *warp_datamanager_instance(void)
{
    void *klass = warp_find_class(g_domain, "TextDataManager");
    void *method;
    void *exc = NULL;

    if (!klass)
        return NULL;
    method = warp_find_method(klass, "get_Instance", 0);
    if (!method)
        return NULL;
    return warp_safe_invoke(method, NULL, NULL, &exc);
}

int warp_cmd_apply_ui_lang(void)
{
    wchar_t path[512];
    DWORD size = 0;
    char *buf;
    uint32_t count, i;
    char *p, *end;
    void *ds, *uilist, *klass, *getdata;
    int applied = 0, missing = 0;
    char tbuf[160];

    if (!g_ic.string_new || !g_ic.runtime_invoke)
        return WARP_CMD_RES_FAIL;
    if (!warp_uilang_path(path, (DWORD)(sizeof(path) / sizeof(path[0])))) {
        warp_log("ui_lang: 找不到 uilang.bin 路径", 0);
        return WARP_CMD_RES_FAIL;
    }
    buf = warp_read_file(path, &size);
    if (!buf) {
        warp_log("ui_lang: 读取 uilang.bin 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    if (size < 8 || *(uint32_t *)buf != WARP_UILANG_MAGIC) {
        warp_log("ui_lang: uilang.bin 头部不匹配", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    ds = warp_datamanager_instance();
    if (!ds) {
        warp_log("ui_lang: 拿不到 TextDataSet 实例", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    uilist = *(void **)((char *)ds + 0x10);
    if (!uilist) {
        warp_log("ui_lang: _uiList 为空", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    klass = *(void **)uilist;
    /* GetData(string, bool)：两参重载唯一，避开 GetData(int)/GetData(string) 歧义 */
    getdata = warp_find_method(klass, "GetData", 2);
    if (!getdata) {
        warp_log("ui_lang: 找不到 JsonDataList.GetData(string,bool)", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }

    p = buf + 8;
    end = buf + size;
    count = *(uint32_t *)(buf + 4);
    for (i = 0; i < count; i++) {
        uint32_t klen, tlen;
        char *key, *text;
        void *key_str, *data, *text_str, *exc = NULL;
        unsigned char flag = 0;
        void *params[2];

        if (p + 8 > end)
            break;
        klen = *(uint32_t *)p;
        tlen = *(uint32_t *)(p + 4);
        p += 8;
        if (klen == 0 || tlen == 0 || p + klen + tlen > end)
            break;
        key = p;
        text = p + klen;
        p += klen + tlen;
        /* 末尾必须是 NUL：string_new 按 C 字符串读 */
        if (key[klen - 1] != '\0' || text[tlen - 1] != '\0')
            continue;

        key_str = g_ic.string_new(key);
        if (!key_str)
            continue;
        params[0] = key_str;
        params[1] = &flag;
        data = warp_safe_invoke(getdata, uilist, params, &exc);
        if (!data || exc) {
            missing++;
            continue;
        }
        text_str = g_ic.string_new(text);
        if (!text_str)
            continue;
        warp_root_string(text_str);
        *(void **)((char *)data + 0x18) = text_str;   /* TextData_UI.content */
        applied++;
    }
    free(buf);
    snprintf(tbuf, sizeof(tbuf), "ui_lang: 写入 %d 条，未命中 %d 条",
             applied, missing);
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

int warp_cmd_refresh_ui(void)
{
    void *type_cls, *type_get, *type, *obj_cls, *find, *arr, *exc = NULL;
    unsigned char include_inactive = 1;
    void *params[2];
    uint64_t length;
    uint64_t i;
    int refreshed = 0;
    char tbuf[128];

    if (!g_ic.string_new || !g_ic.runtime_invoke)
        return WARP_CMD_RES_FAIL;
    type_cls = warp_find_class(g_domain, "System.Type");
    obj_cls = warp_find_class(g_domain, "UnityEngine.Object");
    if (!type_cls || !obj_cls)
        return WARP_CMD_RES_FAIL;
    type_get = warp_find_method(type_cls, "GetType", 1);
    if (!type_get)
        return WARP_CMD_RES_FAIL;
    params[0] = g_ic.string_new("UITextDataLoader");
    if (!params[0])
        return WARP_CMD_RES_FAIL;
    type = warp_safe_invoke(type_get, NULL, params, &exc);
    if (!type || exc) {
        warp_log("refresh_ui: 取 UITextDataLoader 类型失败", 0);
        return WARP_CMD_RES_FAIL;
    }

    /* 优先 FindObjectsOfType(Type, includeInactive=true)：设置面板常常是
     * 已实例化但未激活的对象，只找 active 会漏掉。 */
    find = warp_find_method(obj_cls, "FindObjectsOfType", 2);
    params[0] = type;
    params[1] = &include_inactive;
    arr = find ? warp_safe_invoke(find, NULL, params, &exc) : NULL;
    if (!arr || exc) {
        exc = NULL;
        find = warp_find_method(obj_cls, "FindObjectsOfType", 1);
        params[0] = type;
        arr = find ? warp_safe_invoke(find, NULL, params, &exc) : NULL;
    }
    if (!arr || exc) {
        warp_log("refresh_ui: FindObjectsOfType 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    /* il2cpp 数组：+0x18 = max_length，+0x20 = 元素起始（x64） */
    length = *(uint64_t *)((char *)arr + 0x18);
    for (i = 0; i < length; i++) {
        void *loader = *(void **)((char *)arr + 0x20 + i * 8);
        void *method;
        if (!loader)
            continue;
        method = warp_find_method(*(void **)loader, "SetText", 0);
        if (!method)
            continue;
        exc = NULL;
        warp_safe_invoke(method, loader, NULL, &exc);
        if (!exc)
            refreshed++;
    }
    snprintf(tbuf, sizeof(tbuf), "refresh_ui: 刷新 %d/%llu 个文本组件",
             refreshed, (unsigned long long)length);
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

/* ------------------------------------------------------------------ */
/* v27：文本映射（旧文本 → 目标语言文本）                              */
/*                                                                    */
/* 文件格式（小端）：                                                  */
/*   u32 magic 'WTMP' / u32 version=1 / u32 count                     */
/*   count 项，按 hash 升序：                                          */
/*     u32 hash / u32 old_units / u32 new_units                       */
/*     old UTF-16LE[old_units] / new UTF-16LE[new_units]              */
/*                                                                    */
/* hash = FNV-1a 32 位，对 UTF-16LE 字节计算；Python 侧必须一致。      */
/* 目标字符串按需创建：只有真正命中的文本才调 string_new，避免几万条  */
/* 映射在切语言时一次性创建 il2cpp String。                            */
/* ------------------------------------------------------------------ */

#define WARP_TEXTMAP_MAGIC 0x504D5457u   /* "WTMP" */

typedef struct _WARP_TEXTMAP_ENTRY {
    uint32_t hash;
    uint32_t old_units;
    uint32_t new_units;
    const unsigned char *old_u16;
    const unsigned char *new_u16;
    void *new_str;          /* 懒创建并缓存 */
    void *handle;           /* 防 GC */
} WARP_TEXTMAP_ENTRY;

static WARP_TEXTMAP_ENTRY *g_textmap;
static uint32_t g_textmap_count;
static unsigned char *g_textmap_buf;

/* 注入到游戏字段里的字符串必须挂强根：Unity 6 的增量 GC 不一定能及时
 * 看到我们直接写进字段的引用，未挂根的字符串被回收后字段就成了悬空指针，
 * 表现正是「文本用一会儿开始崩坏、最后崩溃」。 */
static void **g_warp_string_roots;
static int g_warp_string_root_count;
static int g_warp_string_root_cap;

static void warp_root_string(void *str)
{
    if (!str || !g_ic.gchandle_new)
        return;
    if (g_warp_string_root_count >= g_warp_string_root_cap) {
        int cap = g_warp_string_root_cap ? g_warp_string_root_cap * 2 : 1024;
        void **grown = (void **)realloc(g_warp_string_roots,
                                        (size_t)cap * sizeof(void *));
        if (!grown)
            return;
        g_warp_string_roots = grown;
        g_warp_string_root_cap = cap;
    }
    g_warp_string_roots[g_warp_string_root_count++] =
        (void *)(uintptr_t)g_ic.gchandle_new(str, 0);
}

static uint32_t warp_text_hash(const unsigned char *p, uint32_t units)
{
    uint32_t h = 2166136261u;
    uint32_t i;
    uint32_t n = units * 2u;

    for (i = 0; i < n; i++) {
        h ^= (uint32_t)p[i];
        h *= 16777619u;
    }
    return h;
}

int warp_cmd_load_textmap(void)
{
    wchar_t path[512];
    DWORD size = 0;
    unsigned char *buf;
    uint32_t count, i;
    unsigned char *p, *end;
    WARP_TEXTMAP_ENTRY *entries;
    char tbuf[128];

    if (!warp_uilang_path(path, (DWORD)(sizeof(path) / sizeof(path[0])))) {
        warp_log("textmap: 找不到 textmap.bin 路径", 0);
        return WARP_CMD_RES_FAIL;
    }
    {
        /* uilang_path 拼的是 uilang.bin；这里换成 textmap.bin */
        wchar_t *slash = wcsrchr(path, L'\\');
        if (!slash)
            return WARP_CMD_RES_FAIL;
        slash[1] = L'\0';
        if (wcslen(path) + 13 >= (sizeof(path) / sizeof(path[0])))
            return WARP_CMD_RES_FAIL;
        wcscat(path, L"textmap.bin");
    }
    buf = (unsigned char *)warp_read_file(path, &size);
    if (!buf) {
        warp_log("textmap: 读取 textmap.bin 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    if (size < 12 ||
        *(uint32_t *)buf != WARP_TEXTMAP_MAGIC ||
        *(uint32_t *)(buf + 4) != 1u) {
        warp_log("textmap: 头部不匹配", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    count = *(uint32_t *)(buf + 8);
    entries = (WARP_TEXTMAP_ENTRY *)calloc(count ? count : 1,
                                           sizeof(WARP_TEXTMAP_ENTRY));
    if (!entries) {
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    p = buf + 12;
    end = buf + size;
    for (i = 0; i < count; i++) {
        uint32_t ou, nu;
        if (p + 12 > end)
            break;
        entries[i].hash = *(uint32_t *)p;
        ou = *(uint32_t *)(p + 4);
        nu = *(uint32_t *)(p + 8);
        p += 12;
        if (p + ou * 2u + nu * 2u > end)
            break;
        entries[i].old_units = ou;
        entries[i].new_units = nu;
        entries[i].old_u16 = p;
        p += ou * 2u;
        entries[i].new_u16 = p;
        p += nu * 2u;
    }
    if (i != count) {
        warp_log("textmap: 条目越界，已丢弃残缺文件", (int)i);
        free(entries);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    /* 先清空 count 再换指针，避免钩子线程读到半张表。旧表不释放：
     * 切换语言时可能仍有在途的 set_text 持有旧条目指针。 */
    g_textmap_count = 0;
    g_textmap_buf = buf;
    g_textmap = entries;
    g_textmap_count = count;
    snprintf(tbuf, sizeof(tbuf), "textmap: 已加载 %u 条", count);
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

void *warp_textmap_lookup(void *il2cpp_string)
{
    int32_t units;
    const unsigned char *chars;
    uint32_t h;
    uint32_t lo, hi;
    WARP_TEXTMAP_ENTRY *hit = NULL;

    if (!g_textmap || g_textmap_count == 0 || !il2cpp_string)
        return NULL;
    units = *(int32_t *)((char *)il2cpp_string + 0x10);
    if (units <= 0 || units > 65536)
        return NULL;
    chars = (const unsigned char *)il2cpp_string + 0x14;
    h = warp_text_hash(chars, (uint32_t)units);

    lo = 0;
    hi = g_textmap_count;
    while (lo < hi) {
        uint32_t mid = lo + (hi - lo) / 2u;
        if (g_textmap[mid].hash < h)
            lo = mid + 1u;
        else
            hi = mid;
    }
    for (; lo < g_textmap_count && g_textmap[lo].hash == h; lo++) {
        WARP_TEXTMAP_ENTRY *e = &g_textmap[lo];
        if (e->old_units == (uint32_t)units &&
            memcmp(e->old_u16, chars, (size_t)units * 2u) == 0) {
            hit = e;
            break;
        }
    }
    if (!hit)
        return NULL;
    if (!hit->new_str) {
        int need;
        char *utf8;
        if (!g_ic.string_new)
            return NULL;
        need = WideCharToMultiByte(CP_UTF8, 0, (LPCWCH)hit->new_u16,
                                   (int)hit->new_units, NULL, 0, NULL, NULL);
        if (need <= 0)
            return NULL;
        utf8 = (char *)malloc((size_t)need + 1u);
        if (!utf8)
            return NULL;
        WideCharToMultiByte(CP_UTF8, 0, (LPCWCH)hit->new_u16,
                            (int)hit->new_units, utf8, need, NULL, NULL);
        utf8[need] = '\0';
        hit->new_str = g_ic.string_new(utf8);
        free(utf8);
        if (hit->new_str && g_ic.gchandle_new)
            hit->handle = (void *)(uintptr_t)g_ic.gchandle_new(hit->new_str, 0);
    }
    return hit->new_str;
}

/* ------------------------------------------------------------------ */
/* v27：批量改写本地化数据字段                                        */
/*                                                                    */
/* datatext.bin 格式（小端）：                                        */
/*   u32 magic 'WDAT' / u32 version=1 / u32 count                     */
/*   每条：u32 table_off / u32 id_len / u32 text_len / u32 steps      */
/*         u32 field_off                                              */
/*         steps × (u32 list_off / u32 index)                        */
/*         id(utf-8,含\0) / text(utf-8,含\0)                          */
/*                                                                    */
/* 只改已知类型、已知路径、已知字段偏移，不做启发式扫描。              */
/* ------------------------------------------------------------------ */

#define WARP_DATA_MAGIC 0x54414457u   /* "WDAT" */

static int warp_addon_path(const wchar_t *name, wchar_t *out, DWORD cap)
{
    DWORD n = GetModuleFileNameW(g_hinst, out, cap);
    wchar_t *slash;

    if (!n || n >= cap)
        return 0;
    slash = wcsrchr(out, L'\\');
    if (!slash)
        return 0;
    slash[1] = L'\0';
    if (wcslen(out) + wcslen(name) + 1 >= cap)
        return 0;
    wcscat(out, name);
    return 1;
}

int warp_cmd_apply_data(void)
{
    wchar_t path[512];
    DWORD size = 0;
    unsigned char *buf;
    unsigned char *p, *end;
    uint32_t count, i;
    void *ds;
    int applied = 0, missing = 0;
    char tbuf[128];

    if (!g_ic.string_new || !g_ic.runtime_invoke)
        return WARP_CMD_RES_FAIL;
    if (!warp_addon_path(L"datatext.bin", path,
                         (DWORD)(sizeof(path) / sizeof(path[0])))) {
        warp_log("data_text: 找不到 datatext.bin 路径", 0);
        return WARP_CMD_RES_FAIL;
    }
    buf = (unsigned char *)warp_read_file(path, &size);
    if (!buf) {
        warp_log("data_text: 读取 datatext.bin 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    if (size < 12 || *(uint32_t *)buf != WARP_DATA_MAGIC ||
        *(uint32_t *)(buf + 4) != 1u) {
        warp_log("data_text: 头部不匹配", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    ds = warp_datamanager_instance();
    if (!ds) {
        warp_log("data_text: 拿不到 TextDataSet 实例", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    count = *(uint32_t *)(buf + 8);
    p = buf + 12;
    end = buf + size;
    for (i = 0; i < count; i++) {
        uint32_t table_off, id_len, text_len, steps, field_off;
        unsigned char *psteps;
        unsigned char *id, *text;
        void *table, *obj, *key, *str, *getdata, *exc = NULL;
        unsigned char flag = 0;
        void *params[2];
        uint32_t s;
        int ok = 1;

        if (p + 20 > end)
            break;
        table_off = *(uint32_t *)p;
        id_len = *(uint32_t *)(p + 4);
        text_len = *(uint32_t *)(p + 8);
        steps = *(uint32_t *)(p + 12);
        field_off = *(uint32_t *)(p + 16);
        p += 20;
        psteps = p;
        if (steps > 8 || p + steps * 8 > end) {
            break;
        }
        p += steps * 8;
        if (id_len == 0 ||
            p + id_len + text_len > end)
            break;
        id = p;
        text = p + id_len;
        p += id_len + text_len;
        if (id[id_len - 1] != '\0')
            continue;
        if (text_len && text[text_len - 1] != '\0')
            continue;

        table = *(void **)((char *)ds + table_off);
        if (!table) {
            missing++;
            continue;
        }
        getdata = warp_find_method(*(void **)table, "GetData", 2);
        if (!getdata) {
            missing++;
            continue;
        }
        key = g_ic.string_new((char *)id);
        if (!key) {
            missing++;
            continue;
        }
        params[0] = key;
        params[1] = &flag;
        exc = NULL;
        obj = warp_safe_invoke(getdata, table, params, &exc);
        if (!obj || exc) {
            missing++;
            continue;
        }
        for (s = 0; s < steps; s++) {
            uint32_t list_off = *(uint32_t *)(psteps + s * 8);
            uint32_t index = *(uint32_t *)(psteps + s * 8 + 4);
            void *list = *(void **)((char *)obj + list_off);
            void *items;
            int length;
            if (!list) {
                ok = 0;
                break;
            }
            items = *(void **)((char *)list + 0x10);
            length = *(int *)((char *)list + 0x18);
            if (!items || index >= (uint32_t)length || length <= 0) {
                ok = 0;
                break;
            }
            obj = *(void **)((char *)items + 0x20 + (size_t)index * 8);
            if (!obj) {
                ok = 0;
                break;
            }
        }
        if (!ok) {
            missing++;
            continue;
        }
        if (text_len == 0) {
            /* 特殊记录：text_len=0 → 清空该字段指向的 StringBuilder 缓存。
             * 不能把字段置 NULL：GetDesc 会直接使用 _builder，置空必崩。 */
            void *cache = *(void **)((char *)obj + field_off);
            if (cache) {
                void *m = warp_find_method(*(void **)cache, "Clear", 0);
                void *exc = NULL;
                if (m) {
                    warp_safe_invoke(m, cache, NULL, &exc);
                } else {
                    void *setlen = warp_find_method(*(void **)cache,
                                                    "set_Length", 1);
                    if (setlen) {
                        int zero = 0;
                        void *params[1];
                        params[0] = &zero;
                        warp_safe_invoke(setlen, cache, params, &exc);
                    }
                }
            }
            applied++;
            continue;
        }
        str = g_ic.string_new((char *)text);
        if (!str) {
            missing++;
            continue;
        }
        warp_root_string(str);
        *(void **)((char *)obj + field_off) = str;
        applied++;
    }
    free(buf);
    snprintf(tbuf, sizeof(tbuf), "data_text: 写入 %d 条，未命中 %d 条",
             applied, missing);
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

/* v28：通用实例字段解析。输入 "类名::字段名"，沿基类链找字段。
 * 只做元数据查询，不包含任何具体游戏语义。 */
static void *warp_find_class_any(const char *name)
{
    /* 字段解析允许只写短名：按短名扫全部 assembly。
     * 只影响 FIELD_GET 的字段定位，不改变对象类型匹配。 */
    size_t count = 0;
    size_t i;
    void **asm_list;
    const char *dot;
    const char *short_name = name;

    if (!name || !name[0] || !g_ic.domain_get_assemblies ||
        !g_ic.assembly_get_image || !g_ic.class_from_name)
        return NULL;
    dot = strrchr(name, '.');
    if (dot && dot[1])
        short_name = dot + 1;
    asm_list = g_ic.domain_get_assemblies(g_domain, &count);
    if (!asm_list)
        return NULL;
    for (i = 0; i < count; i++) {
        void *image = g_ic.assembly_get_image(asm_list[i]);
        void *klass;
        if (!image)
            continue;
        klass = g_ic.class_from_name(image, "", short_name);
        if (klass)
            return klass;
    }
    return NULL;
}

typedef struct {
    void *field;
    char key[WARP_CMD_TEXT_LEN];
} WarpFieldCache;

static SRWLOCK s_field_cache_lock = SRWLOCK_INIT;
static WarpFieldCache s_field_cache[96];
static volatile LONG s_field_cache_next;

static void *warp_resolve_instance_field(const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    const char *fname;
    void *klass, *cur, *field = NULL;
    int depth;
    int cache_i;

    if (!text_src)
        return NULL;
    if (!g_ic.class_get_field_from_name || !g_ic.class_get_parent)
        return NULL;
    AcquireSRWLockShared(&s_field_cache_lock);
    for (cache_i = 0; cache_i < 96; cache_i++) {
        WarpFieldCache *entry = &s_field_cache[cache_i];
        if (entry->field && strcmp(entry->key, text_src) == 0) {
            void *cached = entry->field;
            ReleaseSRWLockShared(&s_field_cache_lock);
            warp_prof_inc(WARP_PROF_CACHE_FIELD_HIT);
            return cached;
        }
    }
    ReleaseSRWLockShared(&s_field_cache_lock);
    warp_prof_inc(WARP_PROF_CACHE_FIELD_MISS);
    lstrcpynA(text, text_src, (int)sizeof(text));
    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return NULL;
    *sep = '\0';
    fname = sep + 2;
    klass = warp_find_class(g_domain, text);
    if (!klass)
        klass = warp_find_class_any(text);
    if (!klass)
        return NULL;
    for (cur = klass, depth = 0; cur && depth < 32; depth++) {
        field = g_ic.class_get_field_from_name(cur, fname);
        if (field) {
            int slot = (int)(InterlockedIncrement(&s_field_cache_next) - 1) % 96;
            AcquireSRWLockExclusive(&s_field_cache_lock);
            s_field_cache[slot].field = field;
            lstrcpynA(s_field_cache[slot].key, text_src,
                      (int)sizeof(s_field_cache[slot].key));
            ReleaseSRWLockExclusive(&s_field_cache_lock);
            return field;
        }
        cur = g_ic.class_get_parent(cur);
    }
    return NULL;
}

int warp_cmd_field_offset(const char *text_src)
{
    void *field;
    int offset;
    char tbuf[128];

    if (!g_ic.field_get_offset)
        return WARP_CMD_RES_FAIL;
    field = warp_resolve_instance_field(text_src);
    if (!field) {
        warp_log("field_offset: field not found", 0);
        return WARP_CMD_RES_NO_FIELD;
    }
    offset = g_ic.field_get_offset(field);
    if (g_hdr)
        g_hdr->vars[6] = offset;
    snprintf(tbuf, sizeof(tbuf), "field_offset: 0x%X", offset);
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

/* 原始 64 位读：引用字段得到指针，值类型得到低 64 位。
 * 结果写 vars[6]=低 32 位、vars[7]=高 32 位，由调用方自行解释类型。 */
int warp_cmd_field_get(int slot, const char *text_src)
{
    void *obj, *field;
    unsigned char buf[16];
    uint64_t value = 0;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!g_ic.field_get_value)
        return WARP_CMD_RES_FAIL;
    obj = warp_slot_get(slot);
    if (!obj)
        return WARP_CMD_RES_FAIL;
    field = warp_resolve_instance_field(text_src);
    if (!field) {
        warp_log("field_get: field not found", 0);
        return WARP_CMD_RES_NO_FIELD;
    }
    memset(buf, 0, sizeof(buf));
    g_ic.field_get_value(obj, field, buf);
    memcpy(&value, buf, sizeof(value));
    if (g_hdr) {
        g_hdr->vars[6] = (int)(uint32_t)(value & 0xFFFFFFFFu);
        g_hdr->vars[7] = (int)(uint32_t)(value >> 32);
    }
    warp_log("field_get: ok", 0);
    return WARP_CMD_RES_OK;
}

/* 原始 64 位写：vars[0]=低 32 位、vars[1]=高 32 位。
 * 引用字段由插件负责对象生命周期；这里只做通用字段写入。 */
int warp_cmd_field_set(int slot, const char *text_src)
{
    void *obj, *field;
    unsigned char buf[16];
    uint64_t value;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!g_ic.field_set_value || !g_hdr)
        return WARP_CMD_RES_FAIL;
    obj = warp_slot_get(slot);
    if (!obj)
        return WARP_CMD_RES_FAIL;
    field = warp_resolve_instance_field(text_src);
    if (!field) {
        warp_log("field_set: field not found", 0);
        return WARP_CMD_RES_NO_FIELD;
    }
    value = (uint64_t)(uint32_t)g_hdr->vars[0]
          | ((uint64_t)(uint32_t)g_hdr->vars[1] << 32);
    memset(buf, 0, sizeof(buf));
    memcpy(buf, &value, sizeof(value));
    g_ic.field_set_value(obj, field, buf);
    warp_log("field_set: ok", 0);
    return WARP_CMD_RES_OK;
}

/* 引用字段写：il2cpp_field_set_value 对引用类型接收对象指针本身，
 * 不是“指向指针的缓冲区”。 */
int warp_cmd_field_set_ref(int slot, const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    void *obj, *field;
    uint64_t value;
    const char *barrier_name = NULL;
    fn_gc_wbarrier_set_field barrier = NULL;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!g_ic.field_set_value || !g_hdr)
        return WARP_CMD_RES_FAIL;
    obj = warp_slot_get(slot);
    if (!obj)
        return WARP_CMD_RES_FAIL;
    lstrcpynA(text, text_src ? text_src : "", (int)sizeof(text));
    barrier_name = warp_split_optional_name(text);
    field = warp_resolve_instance_field(text);
    if (!field) {
        warp_log("field_set_ref: field not found", 0);
        return WARP_CMD_RES_NO_FIELD;
    }
    value = (uint64_t)(uint32_t)g_hdr->vars[0]
          | ((uint64_t)(uint32_t)g_hdr->vars[1] << 32);
    if (barrier_name && g_ic.field_get_offset) {
        barrier = warp_wbarrier_by_name(barrier_name);
    }
    if (barrier) {
        void **addr = (void **)((char *)obj + g_ic.field_get_offset(field));
        barrier(obj, addr, (void *)(uintptr_t)value);
    } else {
        g_ic.field_set_value(obj, field, (void *)(uintptr_t)value);
    }
    warp_log("field_set_ref: ok", 0);
    return WARP_CMD_RES_OK;
}

/* ---- v28：通用容器访问（List / Array / Dictionary<string, T>） ---- */

static const char *warp_object_class_name(void *obj)
{
    void *klass;
    if (!obj || !g_ic.object_get_class || !g_ic.class_get_name)
        return NULL;
    klass = g_ic.object_get_class(obj);
    return klass ? g_ic.class_get_name(klass) : NULL;
}

/* 可选写屏障导出名由 Python 通过 resolve_exports 解析后随命令传入。 */
static fn_gc_wbarrier_set_field warp_wbarrier_by_name(const char *name)
{
    HMODULE ga;
    if (!name || !name[0])
        return NULL;
    ga = GetModuleHandleW(L"GameAssembly.dll");
    return ga ? (fn_gc_wbarrier_set_field)GetProcAddress(ga, name) : NULL;
}

static const char *warp_split_optional_name(char *text)
{
    char *sep;
    if (!text)
        return NULL;
    sep = strchr(text, '|');
    if (!sep)
        return NULL;
    *sep = '\0';
    return sep + 1;
}

int warp_cmd_container_len(int slot)
{
    void *obj;
    const char *name;
    int count = -1;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!obj)
        return WARP_CMD_RES_FAIL;
    name = warp_object_class_name(obj);
    if (!name)
        return WARP_CMD_RES_FAIL;
    if (strstr(name, "Dictionary")) {
        int total = *(int *)((char *)obj + 0x20);
        int free_count = *(int *)((char *)obj + 0x28);
        if (total >= 0 && free_count >= 0 && free_count <= total)
            count = total - free_count;
    } else if (strstr(name, "List") || strstr(name, "[]")) {
        count = *(int *)((char *)obj + 0x18);
    } else {
        count = *(int *)((char *)obj + 0x18);
    }
    if (count < 0 || count > 1000000)
        return WARP_CMD_RES_FAIL;
    if (g_hdr)
        g_hdr->vars[6] = count;
    return WARP_CMD_RES_OK;
}

int warp_cmd_container_get(int slot, int index, int out_slot)
{
    void *obj, *value = NULL;
    const char *name;
    int count;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT ||
        out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!obj)
        return WARP_CMD_RES_FAIL;
    name = warp_object_class_name(obj);
    if (!name)
        return WARP_CMD_RES_FAIL;
    if (strstr(name, "List")) {
        void *items = *(void **)((char *)obj + 0x10);
        count = *(int *)((char *)obj + 0x18);
        if (items && index >= 0 && index < count)
            value = *(void **)((char *)items + 0x20 + (size_t)index * 8);
    } else {
        count = *(int *)((char *)obj + 0x18);
        if (index >= 0 && index < count)
            value = *(void **)((char *)obj + 0x20 + (size_t)index * 8);
    }
    if (!value)
        return WARP_CMD_RES_FAIL;
    warp_slot_put(out_slot, value, 0);
    return WARP_CMD_RES_OK;
}

static int warp_il2cpp_string_equals_utf8(void *str, const wchar_t *wide, int wlen)
{
    int length;
    if (!str || !wide || wlen < 0)
        return 0;
    length = *(int *)((char *)str + 0x10);
    if (length != wlen)
        return 0;
    return memcmp((char *)str + 0x14, wide, (size_t)wlen * 2) == 0;
}

int warp_cmd_dict_get(int slot, int out_slot, const char *key)
{
    void *obj, *entries, *value = NULL;
    const char *name;
    wchar_t wide[256];
    int wlen, count, stride = 24, value_off = 16, i;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT ||
        out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!obj || !key)
        return WARP_CMD_RES_FAIL;
    name = warp_object_class_name(obj);
    if (!name || !strstr(name, "Dictionary"))
        return WARP_CMD_RES_FAIL;
    wlen = MultiByteToWideChar(CP_UTF8, 0, key, -1, wide, 256);
    if (wlen <= 0)
        return WARP_CMD_RES_FAIL;
    wlen -= 1;
    if (g_hdr) {
        if (g_hdr->vars[0] > 0)
            stride = g_hdr->vars[0];
        if (g_hdr->vars[1] > 0)
            value_off = g_hdr->vars[1];
    }
    entries = *(void **)((char *)obj + 0x18);
    count = *(int *)((char *)obj + 0x20);
    if (!entries || count <= 0 || count > 1000000)
        return WARP_CMD_RES_FAIL;
    for (i = 0; i < count; i++) {
        char *entry = (char *)entries + 0x20 + (size_t)i * stride;
        int hash = *(int *)entry;
        void *key_str;
        if (hash < 0)
            continue;
        key_str = *(void **)(entry + (value_off >= 16 ? value_off - 8 : 8));
        if (!warp_il2cpp_string_equals_utf8(key_str, wide, wlen))
            continue;
        value = *(void **)(entry + value_off);
        break;
    }
    if (!value)
        return WARP_CMD_RES_FAIL;
    warp_slot_put(out_slot, value, 0);
    return WARP_CMD_RES_OK;
}

/* ---- v28：托管数组构造与引用元素写入 ---- */

int warp_cmd_make_array(const char *element_class)
{
    void *klass, *arr;
    int length, out_slot;

    if (!g_hdr || !g_ic.array_new)
        return WARP_CMD_RES_FAIL;
    length = g_hdr->vars[0];
    out_slot = g_hdr->vars[1];
    if (!element_class || !element_class[0] ||
        length < 0 || length > 1000000 ||
        out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_FAIL;
    klass = warp_find_class(g_domain, element_class);
    if (!klass) {
        warp_log("make_array: class not found", 0);
        return WARP_CMD_RES_NO_CLASS;
    }
    arr = g_ic.array_new(klass, (size_t)length);
    if (!arr)
        return WARP_CMD_RES_FAIL;
    warp_slot_put(out_slot, arr, 1);
    warp_log("make_array: ok", length);
    return WARP_CMD_RES_OK;
}

int warp_cmd_array_set_ref(int slot, const char *barrier_name)
{
    void *arr, *value;
    int index, value_slot, length;
    fn_gc_wbarrier_set_field barrier;

    if (!g_hdr || slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    arr = warp_slot_get(slot);
    index = g_hdr->vars[0];
    value_slot = g_hdr->vars[1];
    if (!arr || value_slot < 0 || value_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_FAIL;
    length = *(int *)((char *)arr + 0x18);
    if (index < 0 || index >= length)
        return WARP_CMD_RES_FAIL;
    value = warp_slot_get(value_slot);
    barrier = warp_wbarrier_by_name(barrier_name);
    if (barrier) {
        barrier(arr, (void **)((char *)arr + 0x20 + (size_t)index * 8), value);
    } else {
        *(void **)((char *)arr + 0x20 + (size_t)index * 8) = value;
    }
    warp_log("array_set_ref: ok", index);
    return WARP_CMD_RES_OK;
}

/* ---- v28：对象指针/类名校验 ---- */

/* ---- 内存区域可读性缓存 ----
 * 游戏进程里 VirtualQuery 单次开销很高，而 Arena 每条记录都会对对象指针与
 * 类元数据指针做可读性校验。这里在一次 warp_arena_exec 调用期间启用线程
 * 本地缓存：查询成功时直接记住 VirtualQuery 返回的整个可读区域（跨多个页），
 * 区域内任意地址都命中；调用开始时递增代号使旧条目失效，避免跨调用复用
 * 可能已经被回收/解除提交的页面信息。 */
#define WARP_REGION_CACHE_SIZE 64
typedef struct {
    uintptr_t base;
    uintptr_t end;
    unsigned int gen;
    unsigned char readable;
} WarpRegionCacheEnt;

static __thread WarpRegionCacheEnt s_region_cache[WARP_REGION_CACHE_SIZE];
static __thread unsigned int s_region_gen = 1;
static __thread int s_region_active;
static __thread unsigned int s_region_next;

static int warp_query_addr(uintptr_t addr, uintptr_t *base, uintptr_t *end)
{
    MEMORY_BASIC_INFORMATION mbi;
    uintptr_t b, e;

    if (VirtualQuery((const void *)addr, &mbi, sizeof(mbi)) != sizeof(mbi)) {
        *base = addr & ~(uintptr_t)0xFFF;
        *end = *base + 0x1000;
        return 0;
    }
    b = (uintptr_t)mbi.BaseAddress;
    if (mbi.State != MEM_COMMIT ||
        (mbi.Protect & (PAGE_NOACCESS | PAGE_GUARD))) {
        /* 不可读区域只缓存被查询的 4KB 页，避免误伤同区域后续页状态变化 */
        *base = addr & ~(uintptr_t)0xFFF;
        *end = *base + 0x1000;
        return 0;
    }
    e = b + (uintptr_t)mbi.RegionSize;
    if (e <= b)
        e = b + 1;
    *base = b;
    *end = e;
    return 1;
}

static int warp_region_readable(uintptr_t addr)
{
    int i;
    WarpRegionCacheEnt *ent;

    if (!s_region_active) {
        uintptr_t base, end;
        return warp_query_addr(addr, &base, &end);
    }
    for (i = 0; i < WARP_REGION_CACHE_SIZE; i++) {
        ent = &s_region_cache[i];
        if (ent->gen == s_region_gen && addr >= ent->base && addr < ent->end) {
            warp_prof_inc(WARP_PROF_PAGE_HIT);
            return ent->readable;
        }
    }
    warp_prof_inc(WARP_PROF_PAGE_MISS);
    ent = &s_region_cache[s_region_next++ % WARP_REGION_CACHE_SIZE];
    ent->gen = s_region_gen;
    ent->readable = (unsigned char)warp_query_addr(addr, &ent->base,
                                                   &ent->end);
    return ent->readable;
}

static int warp_readable_ptr(const void *p, size_t size)
{
    uintptr_t addr = (uintptr_t)p;
    uintptr_t end;
    if (!p || size == 0)
        return 0;
    end = addr + size - 1;
    if (end < addr)
        return 0;
    if (!warp_region_readable(addr))
        return 0;
    if ((end & ~(uintptr_t)0xFFF) != (addr & ~(uintptr_t)0xFFF) &&
        !warp_region_readable(end))
        return 0;
    return 1;
}

static int warp_object_matches(void *obj, const char *expected_class)
{
    void *klass;
    int depth;
    const char *short_name = expected_class;
    LARGE_INTEGER pt0, pt1;

    QueryPerformanceCounter(&pt0);
    if (!obj || !warp_readable_ptr(obj, 8)) {
        QueryPerformanceCounter(&pt1);
        warp_prof_record(WARP_PROF_OM_PTR, pt1.QuadPart - pt0.QuadPart, 1);
        return 0;
    }
    klass = *(void **)obj;
    if (!klass || !warp_readable_ptr(klass, 0x20)) {
        QueryPerformanceCounter(&pt1);
        warp_prof_record(WARP_PROF_OM_PTR, pt1.QuadPart - pt0.QuadPart, 1);
        return 0;
    }
    QueryPerformanceCounter(&pt1);
    warp_prof_record(WARP_PROF_OM_PTR, pt1.QuadPart - pt0.QuadPart, 1);
    if (!expected_class || !expected_class[0] || !g_ic.class_get_name)
        return 1;
    /* 允许调用方写「命名空间.类名」；il2cpp class_get_name 只返回短名。 */
    {
        const char *dot = strrchr(expected_class, '.');
        if (dot && dot[1])
            short_name = dot + 1;
    }
    QueryPerformanceCounter(&pt0);
    {
        int matched = 0;
        for (depth = 0; klass && depth < 32; depth++) {
            const char *name = g_ic.class_get_name(klass);
            if (name && strcmp(name, short_name) == 0) {
                matched = 1;
                break;
            }
            if (!g_ic.class_get_parent)
                break;
            klass = g_ic.class_get_parent(klass);
        }
        QueryPerformanceCounter(&pt1);
        warp_prof_record(WARP_PROF_OM_CHAIN, pt1.QuadPart - pt0.QuadPart, 1);
        return matched;
    }
}

int warp_cmd_object_valid(int slot, const char *expected_class)
{
    void *obj;
    int valid;

    if (!g_hdr || slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    valid = warp_object_matches(obj, expected_class);
    g_hdr->vars[6] = valid;
    warp_log("object_valid: checked", valid);
    return WARP_CMD_RES_OK;
}

int warp_cmd_object_class(int slot)
{
    void *obj, *klass;
    const char *name;

    if (!g_hdr || slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!obj || !warp_readable_ptr(obj, 8))
        return WARP_CMD_RES_FAIL;
    klass = *(void **)obj;
    if (!klass || !warp_readable_ptr(klass, 0x20) || !g_ic.class_get_name)
        return WARP_CMD_RES_FAIL;
    name = g_ic.class_get_name(klass);
    if (!name)
        return WARP_CMD_RES_FAIL;
    lstrcpynA(g_hdr->cmd_text, name, WARP_CMD_TEXT_LEN);
    return WARP_CMD_RES_OK;
}

int warp_cmd_safe_field_get(int slot, const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    const char *cls;
    void *obj, *field;
    unsigned char buf[16];
    uint64_t value = 0;

    if (!g_hdr || slot < 0 || slot >= WARP_OBJECT_COUNT ||
        !g_ic.field_get_value)
        return WARP_CMD_RES_FAIL;
    obj = warp_slot_get(slot);
    lstrcpynA(text, text_src ? text_src : "", (int)sizeof(text));
    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return WARP_CMD_RES_FAIL;
    *sep = '\0';
    cls = text;
    if (!warp_object_matches(obj, cls)) {
        warp_log("safe_field_get: object invalid", 0);
        return WARP_CMD_RES_FAIL;
    }
    field = warp_resolve_instance_field(text_src);
    if (!field)
        return WARP_CMD_RES_NO_FIELD;
    memset(buf, 0, sizeof(buf));
    g_ic.field_get_value(obj, field, buf);
    memcpy(&value, buf, sizeof(value));
    g_hdr->vars[6] = (int)(uint32_t)(value & 0xFFFFFFFFu);
    g_hdr->vars[7] = (int)(uint32_t)(value >> 32);
    return WARP_CMD_RES_OK;
}

int warp_cmd_safe_container_len(int slot, const char *expected)
{
    void *obj;
    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!warp_object_matches(obj, expected))
        return WARP_CMD_RES_FAIL;
    return warp_cmd_container_len(slot);
}

int warp_cmd_safe_container_get(int slot, int index, int out_slot)
{
    void *obj;
    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!warp_object_matches(obj, ""))
        return WARP_CMD_RES_FAIL;
    return warp_cmd_container_get(slot, index, out_slot);
}

int warp_cmd_safe_dict_get(int slot, int out_slot, const char *key)
{
    void *obj;
    const char *name;
    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    obj = warp_slot_get(slot);
    if (!warp_object_matches(obj, ""))
        return WARP_CMD_RES_FAIL;
    name = warp_object_class_name(obj);
    if (!name || !strstr(name, "Dictionary"))
        return WARP_CMD_RES_FAIL;
    return warp_cmd_dict_get(slot, out_slot, key);
}

int warp_cmd_safe_call_ref(int slot, int out_slot, const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    char *bar;
    char *sep;
    const char *cls;
    const char *method_name;
    void *obj, *klass, *method, *result, *exc = NULL;

    if (!g_hdr || slot < 0 || slot >= WARP_OBJECT_COUNT ||
        out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!g_ic.runtime_invoke)
        return WARP_CMD_RES_FAIL;
    obj = warp_slot_get(slot);
    lstrcpynA(text, text_src ? text_src : "", (int)sizeof(text));
    bar = strchr(text, '|');
    if (!bar || !bar[1])
        return WARP_CMD_RES_FAIL;
    *bar = '\0';
    cls = text;
    sep = strrchr(bar + 1, ':');
    if (!sep)
        return WARP_CMD_RES_FAIL;
    /* "Class::Method"：找到第二个冒号 */
    if (sep == bar + 1 || sep[-1] != ':')
        return WARP_CMD_RES_FAIL;
    sep[-1] = '\0';
    method_name = sep + 1;
    if (!warp_object_matches(obj, cls)) {
        warp_log("safe_call: object invalid", 0);
        return WARP_CMD_RES_FAIL;
    }
    klass = warp_find_class(g_domain, bar + 1);
    method = klass ? warp_find_method(klass, method_name, 0) : NULL;
    if (!method)
        return WARP_CMD_RES_NO_CLASS;
    result = warp_safe_invoke(method, obj, NULL, &exc);
    if (!result || exc)
        return WARP_CMD_RES_FAIL;
    warp_slot_put(out_slot, result, 1);
    warp_log("safe_call: ok", out_slot);
    return WARP_CMD_RES_OK;
}

/* ---- v28：本地句柄 Arena ----
 * 指令只用 Arena 内部句柄（0..63），不写全局对象槽；执行完把句柄表写入
 * arena_result.bin 供 Python 读取。旧 BATCH/对象槽 API 保持原样。
 */
#define WARP_ARENA_MAGIC 0x4E524157u        /* "WARN" */
#define WARP_ARENA_RESULT_MAGIC 0x53524157u  /* "WARS" */
#define WARP_ARENA_HANDLES 64

#define WARP_ARENA_STATIC 1
#define WARP_ARENA_FIELD_GET 2
#define WARP_ARENA_CONTAINER_LEN 3
#define WARP_ARENA_CONTAINER_GET 4
#define WARP_ARENA_DICT_GET 5
#define WARP_ARENA_CALL_REF 6
#define WARP_ARENA_OBJECT_VALID 7
#define WARP_ARENA_LOAD_OFFSET 8
#define WARP_ARENA_CALL_INT 9
#define WARP_ARENA_DICT_ITER 10
#define WARP_ARENA_INVOKE 11
#define WARP_ARENA_COPY 12

#pragma pack(push, 1)
typedef struct _WARP_ARENA_REC {
    uint16_t op;
    uint16_t flags;
    uint32_t a, b, c, d;
    char text[248];
} WARP_ARENA_REC;
#pragma pack(pop)

static int warp_write_addon_file(const wchar_t *name, const void *data,
                                 DWORD size)
{
    wchar_t path[512];
    HANDLE f;
    DWORD written = 0;
    int ok;

    if (!warp_addon_path(name, path,
                         (DWORD)(sizeof(path) / sizeof(path[0]))))
        return 0;
    f = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE)
        return 0;
    ok = WriteFile(f, data, size, &written, NULL) && written == size;
    CloseHandle(f);
    return ok;
}

static void *warp_arena_static_ref(const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    const char *fname;
    void *klass, *cur, *field = NULL, *value = NULL;
    LARGE_INTEGER t0, t1;
    int depth;

    if (!text_src || !g_ic.class_get_field_from_name ||
        !g_ic.field_static_get_value)
        return NULL;
    lstrcpynA(text, text_src, (int)sizeof(text));
    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return NULL;
    *sep = '\0';
    fname = sep + 2;
    QueryPerformanceCounter(&t0);
    klass = warp_find_class(g_domain, text);
    QueryPerformanceCounter(&t1);
    warp_prof_record(WARP_PROF_STATIC_CLASS, t1.QuadPart - t0.QuadPart, 1);
    if (!klass)
        return NULL;
    QueryPerformanceCounter(&t0);
    for (cur = klass, depth = 0; cur && depth < 32; depth++) {
        field = g_ic.class_get_field_from_name(cur, fname);
        if (field)
            break;
        if (!g_ic.class_get_parent)
            break;
        cur = g_ic.class_get_parent(cur);
    }
    QueryPerformanceCounter(&t1);
    warp_prof_record(WARP_PROF_STATIC_FIELD, t1.QuadPart - t0.QuadPart, 1);
    if (!field)
        return NULL;
    g_ic.field_static_get_value(field, &value);
    return value;
}

/* 执行一串 Arena 记录。data 指向 count 个连续的 WARP_ARENA_REC。
 * 抽成内核是为了让原生插件（WarpPlugin_RunArena）和 arena.bin 共用同一套
 * 解释器，避免两份实现慢慢跑偏。必须由游戏主线程调用。 */
int warp_arena_exec(const uint8_t *data, uint32_t count, uint64_t *handles,
                    int *out_failed)
{
    const WARP_ARENA_REC *src = (const WARP_ARENA_REC *)data;
    uint32_t i;
    int failed = 0;
    LARGE_INTEGER prof_total0, prof_total1;

    if (!data || !handles || !g_domain || !g_ic_ready)
        return WARP_CMD_RES_FAIL;
    s_region_gen++;
    if (!s_region_gen)
        s_region_gen = 1;
    s_region_active = 1;
    QueryPerformanceCounter(&prof_total0);
    for (i = 0; i < count; i++) {
        LARGE_INTEGER prof_t0, prof_t1;
        WARP_ARENA_REC rec = src[i];
        WARP_ARENA_REC *r = &rec;
        char text1[WARP_CMD_TEXT_LEN];
        char text2[WARP_CMD_TEXT_LEN];
        uint64_t in_handle = 0, out_value = 0;
        void *obj = NULL;
        int ok = 1;

        QueryPerformanceCounter(&prof_t0);
        r->text[sizeof(r->text) - 1] = '\0';
        switch (r->op) {
        case WARP_ARENA_STATIC:
            out_value = (uint64_t)(uintptr_t)warp_arena_static_ref(r->text);
            ok = out_value != 0;
            break;
        case WARP_ARENA_FIELD_GET:
        case WARP_ARENA_CALL_REF:
            in_handle = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            obj = (void *)(uintptr_t)in_handle;
            lstrcpynA(text1, r->text, (int)sizeof(text1));
            lstrcpynA(text2, r->text, (int)sizeof(text2));
            if (r->op == WARP_ARENA_FIELD_GET) {
                char *sep = strstr(text1, "::");
                void *field;
                unsigned char value[16];
                LARGE_INTEGER pt0, pt1;
                if (!sep || sep == text1 || !sep[2]) { ok = 0; break; }
                *sep = '\0';
                QueryPerformanceCounter(&pt0);
                if (!warp_object_matches(obj, text1) ||
                    !g_ic.field_get_value) {
                    QueryPerformanceCounter(&pt1);
                    warp_prof_record(WARP_PROF_FIELD_MATCH,
                                     pt1.QuadPart - pt0.QuadPart, 1);
                    ok = 0; break;
                }
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_FIELD_MATCH,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                QueryPerformanceCounter(&pt0);
                field = warp_resolve_instance_field(text2);
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_FIELD_RESOLVE,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                if (!field) { ok = 0; break; }
                QueryPerformanceCounter(&pt0);
                memset(value, 0, sizeof(value));
                g_ic.field_get_value(obj, field, value);
                memcpy(&out_value, value, sizeof(out_value));
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_FIELD_READ,
                                 pt1.QuadPart - pt0.QuadPart, 1);
            } else {
                char *bar = strchr(text1, '|');
                char *sep;
                const char *mname;
                void *klass, *method, *exc = NULL;
                if (!bar || !bar[1]) { ok = 0; break; }
                *bar = '\0';
                if (!warp_object_matches(obj, text1)) { ok = 0; break; }
                sep = strrchr(bar + 1, ':');
                if (!sep || sep == bar + 1 || sep[-1] != ':') { ok = 0; break; }
                sep[-1] = '\0';
                mname = sep + 1;
                klass = warp_find_class(g_domain, bar + 1);
                method = klass ? warp_find_method(klass, mname, 0) : NULL;
                if (!method) { ok = 0; break; }
                out_value = (uint64_t)warp_fast_call(method, obj, 0, NULL, 0);
                if (!out_value) {
                    if (!g_ic.runtime_invoke) { ok = 0; break; }
                    out_value = (uint64_t)(uintptr_t)
                        warp_safe_invoke(method, obj, NULL, &exc);
                }
                ok = out_value != 0 && exc == NULL;
            }
            break;
        case WARP_ARENA_CONTAINER_LEN:
            obj = (void *)(uintptr_t)
                ((r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0);
            if (!obj || !warp_object_matches(obj, "")) { ok = 0; break; }
            {
                LARGE_INTEGER pt0, pt1;
                const char *name;
                int n = -1;
                QueryPerformanceCounter(&pt0);
                name = warp_object_class_name(obj);
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_CONTAINER_CLASS,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                if (!name) { ok = 0; break; }
                if (strstr(name, "Dictionary")) {
                    int total = *(int *)((char *)obj + 0x20);
                    int free_count = *(int *)((char *)obj + 0x28);
                    if (total >= 0 && free_count >= 0 && free_count <= total)
                        n = total - free_count;
                } else {
                    n = *(int *)((char *)obj + 0x18);
                }
                if (n < 0) { ok = 0; break; }
                out_value = (uint64_t)(uint32_t)n;
            }
            break;
        case WARP_ARENA_CONTAINER_GET:
            obj = (void *)(uintptr_t)
                ((r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0);
            if (!obj || !warp_object_matches(obj, "")) { ok = 0; break; }
            {
                LARGE_INTEGER pt0, pt1;
                const char *name;
                int index = (int)r->b;
                void *value = NULL;
                QueryPerformanceCounter(&pt0);
                name = warp_object_class_name(obj);
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_CONTAINER_CLASS,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                if (!name) { ok = 0; break; }
                if (strstr(name, "List")) {
                    void *items = *(void **)((char *)obj + 0x10);
                    int n = *(int *)((char *)obj + 0x18);
                    if (items && index >= 0 && index < n)
                        value = *(void **)((char *)items + 0x20 +
                                           (size_t)index * 8);
                } else {
                    int n = *(int *)((char *)obj + 0x18);
                    if (index >= 0 && index < n)
                        value = *(void **)((char *)obj + 0x20 +
                                           (size_t)index * 8);
                }
                if (!value) { ok = 0; break; }
                out_value = (uint64_t)(uintptr_t)value;
            }
            break;
        case WARP_ARENA_DICT_GET:
            obj = (void *)(uintptr_t)
                ((r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0);
            if (!obj || !warp_object_matches(obj, "")) { ok = 0; break; }
            {
                LARGE_INTEGER pt0, pt1;
                const char *name;
                wchar_t wide[256];
                int wlen, n, stride = (int)r->c, value_off = (int)r->d;
                void *entries, *value = NULL;
                int j;
                QueryPerformanceCounter(&pt0);
                name = warp_object_class_name(obj);
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_CONTAINER_CLASS,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                if (!name || !strstr(name, "Dictionary")) { ok = 0; break; }
                wlen = MultiByteToWideChar(CP_UTF8, 0, r->text, -1, wide, 256);
                if (wlen <= 0) { ok = 0; break; }
                wlen -= 1;
                if (stride <= 0) stride = 24;
                if (value_off <= 0) value_off = 16;
                entries = *(void **)((char *)obj + 0x18);
                n = *(int *)((char *)obj + 0x20);
                if (!entries || n <= 0 || n > 1000000) { ok = 0; break; }
                for (j = 0; j < n; j++) {
                    char *entry = (char *)entries + 0x20 + (size_t)j * stride;
                    int hash = *(int *)entry;
                    void *key_str;
                    if (hash < 0)
                        continue;
                    key_str = *(void **)(entry +
                                (value_off >= 16 ? value_off - 8 : 8));
                    if (!warp_il2cpp_string_equals_utf8(key_str, wide, wlen))
                        continue;
                    value = *(void **)(entry + value_off);
                    break;
                }
                if (!value) { ok = 0; break; }
                out_value = (uint64_t)(uintptr_t)value;
            }
            break;
        case WARP_ARENA_OBJECT_VALID:
            in_handle = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            ok = warp_object_matches((void *)(uintptr_t)in_handle, r->text);
            out_value = ok ? 1u : 0u;
            ok = 1;
            break;
        case WARP_ARENA_LOAD_OFFSET:
            in_handle = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            obj = (void *)(uintptr_t)in_handle;
            if (!obj || !warp_object_matches(obj, "")) { ok = 0; break; }
            memcpy(&out_value, (char *)obj + (uint32_t)r->b,
                   sizeof(out_value));
            break;
        case WARP_ARENA_CALL_INT: {
            char text1[WARP_CMD_TEXT_LEN];
            char *bar, *sep;
            const char *mname;
            void *klass, *method, *exc = NULL, *ret = NULL;
            LARGE_INTEGER pt0, pt1;
            in_handle = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            obj = (void *)(uintptr_t)in_handle;
            lstrcpynA(text1, r->text, (int)sizeof(text1));
            bar = strchr(text1, '|');
            if (!bar || !bar[1] || !obj) { ok = 0; break; }
            *bar = '\0';
            QueryPerformanceCounter(&pt0);
            if (!warp_object_matches(obj, text1)) {
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_CALL_MATCH,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                ok = 0; break;
            }
            QueryPerformanceCounter(&pt1);
            warp_prof_record(WARP_PROF_CALL_MATCH,
                             pt1.QuadPart - pt0.QuadPart, 1);
            sep = strrchr(bar + 1, ':');
            if (!sep || sep == bar + 1 || sep[-1] != ':') { ok = 0; break; }
            sep[-1] = '\0';
            mname = sep + 1;
            QueryPerformanceCounter(&pt0);
            klass = warp_find_class(g_domain, bar + 1);
            method = klass ? warp_find_method(klass, mname, 0) : NULL;
            QueryPerformanceCounter(&pt1);
            warp_prof_record(WARP_PROF_CALL_LOOKUP,
                             pt1.QuadPart - pt0.QuadPart, 1);
            if (!method) { ok = 0; break; }
            {
                uintptr_t raw;
                QueryPerformanceCounter(&pt0);
                raw = warp_fast_call(method, obj, 0, NULL, 0);
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_CALL_RAW,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                if (!warp_method_pointer(method)) {
                    QueryPerformanceCounter(&pt0);
                    if (!g_ic.runtime_invoke) {
                        QueryPerformanceCounter(&pt1);
                        warp_prof_record(WARP_PROF_CALL_FALLBACK,
                                         pt1.QuadPart - pt0.QuadPart, 1);
                        ok = 0; break;
                    }
                    ret = warp_safe_invoke(method, obj, NULL, &exc);
                    QueryPerformanceCounter(&pt1);
                    warp_prof_record(WARP_PROF_CALL_FALLBACK,
                                     pt1.QuadPart - pt0.QuadPart, 1);
                    if (!ret || exc) { ok = 0; break; }
                    out_value = (uint64_t)(uint32_t)
                        *(int32_t *)((char *)ret + 0x10);
                    break;
                }
                QueryPerformanceCounter(&pt0);
                if (warp_return_is_bool(method))
                    out_value = (uint64_t)(raw & 1u);
                else
                    out_value = (uint64_t)(uint32_t)(int32_t)raw;
                QueryPerformanceCounter(&pt1);
                warp_prof_record(WARP_PROF_CALL_RETBOOL,
                                 pt1.QuadPart - pt0.QuadPart, 1);
                break;
            }
        }
        case WARP_ARENA_INVOKE: {
            /* 通用方法调用：text = "ObjClass|DeclClass::Method|h<句柄>|i<整数>..."
             * r->a = 目标句柄，r->b = 输出句柄，r->d = 返回类型
             * (0=void, 1=int32, 2=引用, 3=bool)。对象实参按 invoke 约定直接传指针，
             * 值类型实参传栈上地址。 */
            char text1[WARP_CMD_TEXT_LEN];
            char *bar, *sep, *ap, *next;
            const char *mname;
            void *klass, *method, *exc = NULL, *ret = NULL;
            void *params[6];
            int ival[6];
            int argc = 0, k;
            int retkind = (int)r->d;

            in_handle = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            obj = (void *)(uintptr_t)in_handle;
            lstrcpynA(text1, r->text, (int)sizeof(text1));
            bar = strchr(text1, '|');
            if (!bar || !bar[1]) { ok = 0; break; }
            *bar = '\0';
            /* text 以 '|' 开头（对象类名为空）= 静态方法：obj 可为 NULL。 */
            if (text1[0]) {
                if (!obj || !warp_object_matches(obj, text1)) { ok = 0; break; }
            }
            ap = strchr(bar + 1, '|');
            if (ap) *ap = '\0';
            sep = strrchr(bar + 1, ':');
            if (!sep || sep == bar + 1 || sep[-1] != ':') { ok = 0; break; }
            sep[-1] = '\0';
            mname = sep + 1;
            klass = warp_find_class(g_domain, bar + 1);
            if (!klass) { ok = 0; break; }
            if (ap) ap++;
            uintptr_t raw_args[6];
            for (k = 0; k < 6 && ap && *ap; k++) {
                next = strchr(ap, '|');
                if (next) *next = '\0';
                if (ap[0] == 'h') {
                    int h = atoi(ap + 1);
                    if (h < 0 || h >= WARP_ARENA_HANDLES) { ok = 0; break; }
                    raw_args[argc] = (uintptr_t)handles[h];
                    params[argc] = (void *)raw_args[argc];
                } else if (ap[0] == 'i') {
                    ival[argc] = atoi(ap + 1);
                    raw_args[argc] = (uintptr_t)(intptr_t)ival[argc];
                    params[argc] = &ival[argc];
                } else {
                    ok = 0; break;
                }
                argc++;
                ap = next ? next + 1 : NULL;
            }
            if (!ok) break;
            /* r->c 作为可选守卫句柄：非 0 时若该句柄为空则跳过调用（视为成功、无输出）。
             * 这是通用条件调用机制，不涉及任何场景语义。 */
            if (r->c && r->c < WARP_ARENA_HANDLES && handles[r->c] == 0) {
                out_value = 0;
                break;
            }
            method = warp_find_method(klass, mname, argc);
            if (!method) { ok = 0; break; }
            {
                int is_static = text1[0] == '\0' ? 1 : 0;
                uintptr_t raw = warp_fast_call(
                    method, is_static ? NULL : obj, is_static,
                    raw_args, argc);
                if (retkind == 1)
                    out_value = (uint64_t)(uint32_t)(int32_t)raw;
                else if (retkind == 3)
                    out_value = (uint64_t)(raw & 1u);
                else if (retkind == 2)
                    out_value = (uint64_t)raw;
                else
                    out_value = 1;
                break;
            }
        }
        case WARP_ARENA_DICT_ITER: {
            LARGE_INTEGER pt0, pt1;
            const char *name;
            void *entries;
            int n, nth = (int)r->b;
            int j;
            in_handle = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            obj = (void *)(uintptr_t)in_handle;
            if (!obj || !warp_object_matches(obj, "")) { ok = 0; break; }
            QueryPerformanceCounter(&pt0);
            name = warp_object_class_name(obj);
            QueryPerformanceCounter(&pt1);
            warp_prof_record(WARP_PROF_CONTAINER_CLASS,
                             pt1.QuadPart - pt0.QuadPart, 1);
            if (!name || !strstr(name, "Dictionary")) { ok = 0; break; }
            entries = *(void **)((char *)obj + 0x18);
            n = *(int *)((char *)obj + 0x20);
            if (!entries || n <= 0 || n > 1000000) { ok = 0; break; }
            for (j = 0; j < n; j++) {
                char *entry = (char *)entries + 0x20 + (size_t)j * 24;
                int hash = *(int *)entry;
                if (hash < 0)
                    continue;
                if (nth-- > 0)
                    continue;
                if (r->c < WARP_ARENA_HANDLES)
                    handles[r->c] = (uint64_t)(uint32_t)
                        *(int32_t *)(entry + 8);
                if (r->d < WARP_ARENA_HANDLES)
                    handles[r->d] = (uint64_t)(uintptr_t)
                        *(void **)(entry + 16);
                ok = 1;
                break;
            }
            if (j >= n)
                ok = 0;
            break;
        }
        case WARP_ARENA_COPY:
            /* 通用句柄复制：把 a 的值写到 b，便于在一条命令里同时保留中间对象。 */
            out_value = (r->a < WARP_ARENA_HANDLES) ? handles[r->a] : 0;
            ok = 1;
            break;
        default:
            ok = 0;
            break;
        }
        if (r->b < WARP_ARENA_HANDLES && r->op != WARP_ARENA_CONTAINER_GET
                && r->op != WARP_ARENA_OBJECT_VALID
                && r->op != WARP_ARENA_LOAD_OFFSET) {
            /* FIELD_GET/CALL/DICT 的 b 是输出句柄 */
            if (r->op == WARP_ARENA_FIELD_GET ||
                r->op == WARP_ARENA_CALL_REF ||
                r->op == WARP_ARENA_DICT_GET) {
                handles[r->b] = ok ? out_value : 0;
            } else if (r->op == WARP_ARENA_STATIC) {
                handles[r->b] = ok ? out_value : 0;
            } else if (r->op == WARP_ARENA_CONTAINER_LEN) {
                handles[r->b] = ok ? out_value : 0;
            }
        }
        if (r->op == WARP_ARENA_CONTAINER_GET && r->c < WARP_ARENA_HANDLES)
            handles[r->c] = ok ? out_value : 0;
        if (r->op == WARP_ARENA_OBJECT_VALID && r->b < WARP_ARENA_HANDLES)
            handles[r->b] = out_value;
        if (r->op == WARP_ARENA_LOAD_OFFSET && r->c < WARP_ARENA_HANDLES)
            handles[r->c] = ok ? out_value : 0;
        if (r->op == WARP_ARENA_CALL_INT && r->b < WARP_ARENA_HANDLES)
            handles[r->b] = ok ? out_value : 0;
        if ((r->op == WARP_ARENA_INVOKE || r->op == WARP_ARENA_COPY)
                && r->b < WARP_ARENA_HANDLES)
            handles[r->b] = ok ? out_value : 0;
        if (r->op == WARP_ARENA_DICT_ITER && !ok) {
            if (r->c < WARP_ARENA_HANDLES)
                handles[r->c] = 0;
            if (r->d < WARP_ARENA_HANDLES)
                handles[r->d] = 0;
        }
        if (!ok) {
            failed++;
            warp_prof_fail((int)r->op, r->text);
        }
        QueryPerformanceCounter(&prof_t1);
        warp_prof_record((r->op >= 1 && r->op <= 12) ? (int)r->op
                         : WARP_PROF_OP_UNKNOWN,
                         prof_t1.QuadPart - prof_t0.QuadPart, ok);
    }
    QueryPerformanceCounter(&prof_total1);
    warp_prof_add_time(WARP_PROF_TOTAL,
                       prof_total1.QuadPart - prof_total0.QuadPart);
    warp_prof_inc(WARP_PROF_RUNS);
    warp_prof_flush_if_due();
    s_region_active = 0;
    if (out_failed)
        *out_failed = failed;
    return WARP_CMD_RES_OK;
}

int warp_cmd_run_arena(void)
{
    wchar_t path[512];
    DWORD size = 0;
    unsigned char *buf;
    uint32_t count;
    uint64_t handles[WARP_ARENA_HANDLES];
    int failed = 0;
    struct {
        uint32_t magic;
        uint32_t count;
        uint64_t handles[WARP_ARENA_HANDLES];
    } result;
    char tbuf[128];

    if (!warp_addon_path(L"arena.bin", path,
                         (DWORD)(sizeof(path) / sizeof(path[0]))))
        return WARP_CMD_RES_FAIL;
    buf = (unsigned char *)warp_read_file(path, &size);
    if (!buf) {
        warp_log("arena: 读取 arena.bin 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    if (size < 12 || *(uint32_t *)buf != WARP_ARENA_MAGIC ||
        *(uint32_t *)(buf + 4) != 1u) {
        warp_log("arena: 头部不匹配", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    count = *(uint32_t *)(buf + 8);
    if (size < 12 + (size_t)count * sizeof(WARP_ARENA_REC)) {
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    memset(handles, 0, sizeof(handles));
    if (warp_arena_exec(buf + 12, count, handles, &failed)
            != WARP_CMD_RES_OK) {
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    free(buf);
    result.magic = WARP_ARENA_RESULT_MAGIC;
    result.count = WARP_ARENA_HANDLES;
    memcpy(result.handles, handles, sizeof(handles));
    if (!warp_write_addon_file(L"arena_result.bin", &result,
                               (DWORD)sizeof(result))) {
        warp_log("arena: 写 arena_result.bin 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    snprintf(tbuf, sizeof(tbuf), "arena: 完成 %u / 失败 %d", count, failed);
    warp_log(tbuf, 0);
    return WARP_CMD_RES_OK;
}

/* ---- v28：通用 BATCH 执行器 ----
 * Python 写 batch.bin，宿主在主线程一次执行，减少命令往返。
 * 指令只包含字段/容器/字典/字符串等通用对象操作，不含场景语义。
 */
#define WARP_BATCH_MAGIC 0x54414257u   /* "WBAT" */
#define WARP_BATCH_OP_STRING       1
#define WARP_BATCH_OP_FIELD_GET    2
#define WARP_BATCH_OP_FIELD_SET_REF 3
#define WARP_BATCH_OP_FIELD_SET_RAW 4
#define WARP_BATCH_OP_CONTAINER_LEN 5
#define WARP_BATCH_OP_CONTAINER_GET 6
#define WARP_BATCH_OP_DICT_GET     7
#define WARP_BATCH_OP_LOAD_OFFSET  8

#pragma pack(push, 1)
typedef struct _WARP_BATCH_REC {
    uint16_t op;
    uint16_t flags;
    uint32_t a, b, c, d;
    char text[248];
} WARP_BATCH_REC;
#pragma pack(pop)

int warp_cmd_batch(void)
{
    wchar_t path[512];
    DWORD size = 0;
    unsigned char *buf;
    uint32_t count, i;
    WARP_BATCH_REC *recs;
    int done = 0, failed = 0;
    char tbuf[128];

    if (!warp_addon_path(L"batch.bin", path,
                         (DWORD)(sizeof(path) / sizeof(path[0])))) {
        warp_log("batch: 找不到 batch.bin 路径", 0);
        return WARP_CMD_RES_FAIL;
    }
    buf = (unsigned char *)warp_read_file(path, &size);
    if (!buf) {
        warp_log("batch: 读取 batch.bin 失败", 0);
        return WARP_CMD_RES_FAIL;
    }
    if (size < 12 || *(uint32_t *)buf != WARP_BATCH_MAGIC ||
        *(uint32_t *)(buf + 4) != 1u) {
        warp_log("batch: 头部不匹配", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    count = *(uint32_t *)(buf + 8);
    if (size < 12 + (size_t)count * sizeof(WARP_BATCH_REC)) {
        warp_log("batch: 指令长度不匹配", 0);
        free(buf);
        return WARP_CMD_RES_FAIL;
    }
    recs = (WARP_BATCH_REC *)(buf + 12);
    for (i = 0; i < count; i++) {
        WARP_BATCH_REC *r = &recs[i];
        int ok = 1;
        recs[i].text[sizeof(recs[i].text) - 1] = '\0';
        switch (r->op) {
        case WARP_BATCH_OP_STRING: {
            void *str;
            if (!g_ic.string_new || r->a >= WARP_OBJECT_COUNT) { ok = 0; break; }
            str = g_ic.string_new(r->text);
            if (!str) { ok = 0; break; }
            warp_root_string(str);
            warp_slot_put((int)r->a, str, 0);
            break;
        }
        case WARP_BATCH_OP_FIELD_GET:
        case WARP_BATCH_OP_FIELD_SET_REF:
        case WARP_BATCH_OP_FIELD_SET_RAW: {
            void *obj = warp_slot_get((int)r->a);
            void *field = warp_resolve_instance_field(r->text);
            if (!obj || !field) { ok = 0; break; }
            if (r->op == WARP_BATCH_OP_FIELD_GET) {
                unsigned char val[16];
                uint64_t raw = 0;
                if (!g_ic.field_get_value || r->b >= WARP_OBJECT_COUNT) { ok = 0; break; }
                memset(val, 0, sizeof(val));
                g_ic.field_get_value(obj, field, val);
                memcpy(&raw, val, sizeof(raw));
                warp_slot_put((int)r->b, (void *)(uintptr_t)raw, 0);
            } else if (r->op == WARP_BATCH_OP_FIELD_SET_REF) {
                char txt[248];
                const char *bname;
                fn_gc_wbarrier_set_field barrier = NULL;
                uint64_t value = (uint64_t)(uintptr_t)warp_slot_get((int)r->b);
                if (!g_ic.field_set_value) { ok = 0; break; }
                lstrcpynA(txt, r->text, (int)sizeof(txt));
                bname = warp_split_optional_name(txt);
                field = warp_resolve_instance_field(txt);
                if (!field) { ok = 0; break; }
                if (bname && g_ic.field_get_offset)
                    barrier = warp_wbarrier_by_name(bname);
                if (barrier) {
                    void **addr = (void **)((char *)obj + g_ic.field_get_offset(field));
                    barrier(obj, addr, (void *)(uintptr_t)value);
                } else {
                    g_ic.field_set_value(obj, field, (void *)(uintptr_t)value);
                }
            } else {
                unsigned char val[16];
                uint64_t value = (uint64_t)(uintptr_t)warp_slot_get((int)r->b);
                if (!g_ic.field_set_value) { ok = 0; break; }
                memset(val, 0, sizeof(val));
                memcpy(val, &value, sizeof(value));
                g_ic.field_set_value(obj, field, val);
            }
            break;
        }
        case WARP_BATCH_OP_CONTAINER_LEN: {
            void *obj = warp_slot_get((int)r->a);
            const char *name;
            int n = -1;
            if (!obj) { ok = 0; break; }
            name = warp_object_class_name(obj);
            if (!name) { ok = 0; break; }
            if (strstr(name, "Dictionary")) {
                int total = *(int *)((char *)obj + 0x20);
                int free_count = *(int *)((char *)obj + 0x28);
                if (total >= 0 && free_count >= 0 && free_count <= total)
                    n = total - free_count;
            } else {
                n = *(int *)((char *)obj + 0x18);
            }
            if (n < 0 || r->b >= WARP_OBJECT_COUNT) { ok = 0; break; }
            warp_slot_put((int)r->b, (void *)(uintptr_t)n, 0);
            break;
        }
        case WARP_BATCH_OP_CONTAINER_GET: {
            void *obj = warp_slot_get((int)r->a);
            const char *name;
            void *value = NULL;
            int index = (int)r->b;
            if (!obj || r->c >= WARP_OBJECT_COUNT) { ok = 0; break; }
            name = warp_object_class_name(obj);
            if (!name) { ok = 0; break; }
            if (strstr(name, "List")) {
                void *items = *(void **)((char *)obj + 0x10);
                int n = *(int *)((char *)obj + 0x18);
                if (items && index >= 0 && index < n)
                    value = *(void **)((char *)items + 0x20 + (size_t)index * 8);
            } else {
                int n = *(int *)((char *)obj + 0x18);
                if (index >= 0 && index < n)
                    value = *(void **)((char *)obj + 0x20 + (size_t)index * 8);
            }
            if (!value) { ok = 0; break; }
            warp_slot_put((int)r->c, value, 0);
            break;
        }
        case WARP_BATCH_OP_DICT_GET: {
            void *obj = warp_slot_get((int)r->a);
            const char *name;
            wchar_t wide[256];
            int wlen, n, stride = (int)r->c, value_off = (int)r->d;
            void *entries, *value = NULL;
            if (!obj) { ok = 0; break; }
            name = warp_object_class_name(obj);
            if (!name || !strstr(name, "Dictionary")) { ok = 0; break; }
            wlen = MultiByteToWideChar(CP_UTF8, 0, r->text, -1, wide, 256);
            if (wlen <= 0) { ok = 0; break; }
            wlen -= 1;
            if (stride <= 0) stride = 24;
            if (value_off <= 0) value_off = 16;
            entries = *(void **)((char *)obj + 0x18);
            n = *(int *)((char *)obj + 0x20);
            if (!entries || n <= 0 || n > 1000000 || r->b >= WARP_OBJECT_COUNT) {
                ok = 0;
                break;
            }
            for (int j = 0; j < n; j++) {
                char *entry = (char *)entries + 0x20 + (size_t)j * stride;
                int hash = *(int *)entry;
                void *key_str;
                if (hash < 0)
                    continue;
                key_str = *(void **)(entry + (value_off >= 16 ? value_off - 8 : 8));
                if (!warp_il2cpp_string_equals_utf8(key_str, wide, wlen))
                    continue;
                value = *(void **)(entry + value_off);
                break;
            }
            if (!value) { ok = 0; break; }
            warp_slot_put((int)r->b, value, 0);
            break;
        }
        case WARP_BATCH_OP_LOAD_OFFSET: {
            void *obj = warp_slot_get((int)r->a);
            uint64_t raw = 0;
            if (!obj || r->c >= WARP_OBJECT_COUNT) { ok = 0; break; }
            memcpy(&raw, (char *)obj + (uint32_t)r->b, sizeof(raw));
            warp_slot_put((int)r->c, (void *)(uintptr_t)raw, 0);
            break;
        }
        default:
            ok = 0;
            break;
        }
        if (ok)
            done++;
        else
            failed++;
    }
    free(buf);
    if (g_hdr)
        g_hdr->vars[6] = failed;
    snprintf(tbuf, sizeof(tbuf), "batch: 完成 %d / 失败 %d", done, failed);
    warp_log(tbuf, 0);
    return failed == 0 ? WARP_CMD_RES_OK : WARP_CMD_RES_FAIL;
}

/* v0.9.24b：静态字段读。text = "类名::字段名"，值落 out_slot（引用类型）。
 *
 * 为什么要它：get_Instance 这类泛型基类方法（SingletonBehavior`1）的
 * methodPointer 直调验证不过（v0.9.24 真机日志待证），而旧插件
 * BattleBGMExtend 拿单例从来不用 get_Instance —— 它读静态字段 _instance
 * （battlebgmextend.c:592 instance_field + :67 singleton）。dump.cs:572303
 * `private static T _instance;`。字段可能声明在基类（泛型定义类），所以
 * 沿基类逐层找，记下声明类的 klass（静态字段挂在声明类的 static_fields）。 */
int warp_cmd_static(const char *text_src, int out_slot)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    const char *fname;
    void *klass, *cur, *field = NULL, *holder = NULL, *value = NULL;
    int depth;

    if (out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!g_ic.class_get_field_from_name || !g_ic.field_static_get_value ||
        !g_ic.class_get_parent)
        return WARP_CMD_RES_FAIL;
    if (!text_src)
        return WARP_CMD_RES_FAIL;
    lstrcpynA(text, text_src, (int)sizeof(text));
    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return WARP_CMD_RES_FAIL;
    *sep = '\0';
    fname = sep + 2;

    klass = warp_find_class(g_domain, text);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;

    /* 沿基类找字段（学 warp_find_method 的 32 层），holder = 声明类 */
    for (cur = klass, depth = 0; cur && depth < 32;
         cur = g_ic.class_get_parent(cur), depth++) {
        field = g_ic.class_get_field_from_name(cur, fname);
        if (field) {
            holder = cur;
            break;
        }
    }
    if (!field)
        return WARP_CMD_RES_NO_FIELD;

    {
        char tbuf[128];
        snprintf(tbuf, sizeof(tbuf),
                 "static: field=%llx holder=%llx",
                 (unsigned long long)(uintptr_t)field,
                 (unsigned long long)(uintptr_t)holder);
        warp_log(tbuf, 0);
    }
    /* Match the standalone plugin: use the runtime's static-field API.
     * A readable guessed Class+0xB8 is NOT proof of static_fields: on the
     * current game it produced off=0, readable sf, val=0 for an active singleton.
     * Do not fall back to version-dependent offsets or invoke generic getters.
     * This command runs in the worker's guarded runtime context. */
    g_ic.field_static_get_value(field, &value);
    if (!value) {
        warp_log("static: runtime API returned null (uninitialized singleton)", out_slot);
        return WARP_CMD_RES_FAIL;
    }
    warp_log("static: runtime API resolved reference", out_slot);
    warp_slot_put(out_slot, value, 1);
    return WARP_CMD_RES_OK;
}

/* 写静态 bool 字段。text = "类名::字段名|class_init导出|field_set导出"。
 *
 * 静态字段可能声明在基类，因此字段与 holder 的查找规则和 static_get 完全
 * 一致。写入前调用 il2cpp_runtime_class_init(holder)，避免命中尚未完成类
 * 初始化的静态存储；value 只取 vars[0] 的真假，按一字节 bool 传给运行时。 */
int warp_cmd_static_set(const char *text_src, int value)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    char *class_init_name;
    char *field_set_name;
    char *next;
    const char *field_name;
    HMODULE ga;
    fn_runtime_class_init runtime_class_init;
    fn_field_static_set_value field_static_set_value;
    void *klass;
    void *cur;
    void *field = NULL;
    void *holder = NULL;
    unsigned char raw_value;
    int depth;

    if (!text_src || strlen(text_src) >= sizeof(text))
        return WARP_CMD_RES_FAIL;
    if (!g_ic.class_get_field_from_name || !g_ic.class_get_parent)
        return WARP_CMD_RES_FAIL;
    lstrcpynA(text, text_src, (int)sizeof(text));

    class_init_name = strchr(text, '|');
    if (!class_init_name || !class_init_name[1])
        return WARP_CMD_RES_FAIL;
    *class_init_name++ = '\0';
    field_set_name = strchr(class_init_name, '|');
    if (!field_set_name || !field_set_name[1])
        return WARP_CMD_RES_FAIL;
    *field_set_name++ = '\0';
    next = strchr(field_set_name, '|');
    if (next)
        return WARP_CMD_RES_FAIL;

    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return WARP_CMD_RES_FAIL;
    *sep = '\0';
    field_name = sep + 2;

    ga = GetModuleHandleW(L"GameAssembly.dll");
    if (!ga)
        return WARP_CMD_RES_FAIL;
    runtime_class_init =
        (fn_runtime_class_init)GetProcAddress(ga, class_init_name);
    field_static_set_value =
        (fn_field_static_set_value)GetProcAddress(ga, field_set_name);
    if (!runtime_class_init || !field_static_set_value)
        return WARP_CMD_RES_FAIL;

    klass = warp_find_class(g_domain, text);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;
    for (cur = klass, depth = 0; cur && depth < 32;
         cur = g_ic.class_get_parent(cur), depth++) {
        field = g_ic.class_get_field_from_name(cur, field_name);
        if (field) {
            holder = cur;
            break;
        }
    }
    if (!field)
        return WARP_CMD_RES_NO_FIELD;

    raw_value = value ? 1 : 0;
    runtime_class_init(holder);
    field_static_set_value(field, &raw_value);
    warp_log("static_set: bool field updated", value ? 1 : 0);
    return WARP_CMD_RES_OK;
}

int warp_cmd_static_set_int(const char *text_src, int value)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    char *class_init_name;
    char *field_set_name;
    char *next;
    const char *field_name;
    HMODULE ga;
    fn_runtime_class_init runtime_class_init;
    fn_field_static_set_value field_static_set_value;
    void *klass;
    void *cur;
    void *field = NULL;
    void *holder = NULL;
    int raw_value = value;
    int depth;

    if (!text_src || strlen(text_src) >= sizeof(text))
        return WARP_CMD_RES_FAIL;
    if (!g_ic.class_get_field_from_name || !g_ic.class_get_parent)
        return WARP_CMD_RES_FAIL;
    lstrcpynA(text, text_src, (int)sizeof(text));

    class_init_name = strchr(text, '|');
    if (!class_init_name || !class_init_name[1])
        return WARP_CMD_RES_FAIL;
    *class_init_name++ = '\0';
    field_set_name = strchr(class_init_name, '|');
    if (!field_set_name || !field_set_name[1])
        return WARP_CMD_RES_FAIL;
    *field_set_name++ = '\0';
    next = strchr(field_set_name, '|');
    if (next)
        return WARP_CMD_RES_FAIL;

    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return WARP_CMD_RES_FAIL;
    *sep = '\0';
    field_name = sep + 2;

    ga = GetModuleHandleW(L"GameAssembly.dll");
    if (!ga)
        return WARP_CMD_RES_FAIL;
    runtime_class_init =
        (fn_runtime_class_init)GetProcAddress(ga, class_init_name);
    field_static_set_value =
        (fn_field_static_set_value)GetProcAddress(ga, field_set_name);
    if (!runtime_class_init || !field_static_set_value)
        return WARP_CMD_RES_FAIL;

    klass = warp_find_class(g_domain, text);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;
    for (cur = klass, depth = 0; cur && depth < 32;
         cur = g_ic.class_get_parent(cur), depth++) {
        field = g_ic.class_get_field_from_name(cur, field_name);
        if (field) {
            holder = cur;
            break;
        }
    }
    if (!field)
        return WARP_CMD_RES_NO_FIELD;

    runtime_class_init(holder);
    field_static_set_value(field, &raw_value);
    warp_log("static_set_int: field updated", value);
    return WARP_CMD_RES_OK;
}

int warp_cmd_static_set_ref(const char *text_src, int value_slot)
{
    char text[WARP_CMD_TEXT_LEN];
    char *sep;
    char *class_init_name;
    char *field_set_name;
    char *next;
    const char *field_name;
    HMODULE ga;
    fn_runtime_class_init runtime_class_init;
    fn_field_static_set_value field_static_set_value;
    void *klass;
    void *cur;
    void *field = NULL;
    void *holder = NULL;
    void *raw_value;
    int depth;

    if (!text_src || strlen(text_src) >= sizeof(text))
        return WARP_CMD_RES_FAIL;
    if (value_slot < 0 || value_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    raw_value = warp_slot_get(value_slot);
    if (!raw_value)
        return WARP_CMD_RES_FAIL;
    if (!g_ic.class_get_field_from_name || !g_ic.class_get_parent)
        return WARP_CMD_RES_FAIL;
    lstrcpynA(text, text_src, (int)sizeof(text));

    class_init_name = strchr(text, '|');
    if (!class_init_name || !class_init_name[1])
        return WARP_CMD_RES_FAIL;
    *class_init_name++ = '\0';
    field_set_name = strchr(class_init_name, '|');
    if (!field_set_name || !field_set_name[1])
        return WARP_CMD_RES_FAIL;
    *field_set_name++ = '\0';
    next = strchr(field_set_name, '|');
    if (next)
        return WARP_CMD_RES_FAIL;

    sep = strstr(text, "::");
    if (!sep || sep == text || !sep[2])
        return WARP_CMD_RES_FAIL;
    *sep = '\0';
    field_name = sep + 2;

    ga = GetModuleHandleW(L"GameAssembly.dll");
    if (!ga)
        return WARP_CMD_RES_FAIL;
    runtime_class_init =
        (fn_runtime_class_init)GetProcAddress(ga, class_init_name);
    field_static_set_value =
        (fn_field_static_set_value)GetProcAddress(ga, field_set_name);
    if (!runtime_class_init || !field_static_set_value)
        return WARP_CMD_RES_FAIL;

    klass = warp_find_class(g_domain, text);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;
    for (cur = klass, depth = 0; cur && depth < 32;
         cur = g_ic.class_get_parent(cur), depth++) {
        field = g_ic.class_get_field_from_name(cur, field_name);
        if (field) {
            holder = cur;
            break;
        }
    }
    if (!field)
        return WARP_CMD_RES_NO_FIELD;

    runtime_class_init(holder);
    field_static_set_value(field, &raw_value);
    warp_log("static_set_ref: field updated", value_slot);
    return WARP_CMD_RES_OK;
}

#include "warp_audio_score.inc"

/* v7 代读：Python 把一条读链写进 MAP 尾部的 cmd_read 段，这里在游戏主线程上
 * 按槽取对象、执行链，结果写 vars[6]（值）与 vars[7]（遍历链的活跃数）。
 *
 * 为什么要绕命令通道这么一圈：插件跑在启动器进程，游戏对象在另一个进程里，
 * 插件自己按地址读就是访问违规（0.9.8 之前 read_object 就是这么崩的）。
 * 只有这里的 warp_can_read 校验才有意义 —— 读到坏地址当"没读到"返回。 */
int warp_cmd_read(int slot)
{
    WARP_READ *r;
    void *self;
    int out[WARP_EVENT_SLOTS];
    int total = 0;
    int ok, i;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!g_hdr)
        return WARP_CMD_RES_FAIL;

    self = warp_slot_get(slot);
    if (!self)
        return WARP_CMD_RES_FAIL;   /* 槽是空的：钩子还没命中过，或对象已被释放 */

    r = (WARP_READ *)(void *)((char *)g_hdr + WARP_CMD_READ_OFFSET);
    for (i = 0; i < WARP_EVENT_SLOTS; i++)
        out[i] = 0;

    ok = warp_read_chain(r, self, 0, NULL, NULL, NULL, NULL, NULL, NULL,
                         -1, out, &total);
    g_hdr->vars[6] = out[0];
    g_hdr->vars[7] = total;
    return ok ? WARP_CMD_RES_OK : WARP_CMD_RES_FAIL;
}

/* 写 List<int> 的第 index 个元素：List._items(0x10) -> Array 数据(0x20) +
 * index*4。只用于静态数据/普通 List，不做 Unity 调用，worker 线程安全。 */
int warp_cmd_write_list(int slot, int index, int value)
{
    void *list = warp_slot_get(slot);
    void *items;
    int size;

    if (!list || index < 0)
        return WARP_CMD_RES_FAIL;
    items = *(void **)((char *)list + 0x10);
    size = *(int *)((char *)list + 0x18);
    if (!items || index >= size)
        return WARP_CMD_RES_FAIL;
    *(int *)((char *)items + 0x20 + (size_t)index * 4) = value;
    return WARP_CMD_RES_OK;
}

/* 写对象字段 int：obj + off。用于静态数据里的普通 int 字段，worker 安全。 */
int warp_cmd_write_int(int slot, int off, int value)
{
    void *obj = warp_slot_get(slot);

    if (!obj || off < 0)
        return WARP_CMD_RES_FAIL;
    *(int *)((char *)obj + off) = value;
    return WARP_CMD_RES_OK;
}

/* Read a reference element from List<T> (element size 8) into an object
 * slot without creating a new GC handle; the list keeps the object alive. */
int warp_cmd_list_item(int slot, int index, int out_slot)
{
    void *list = warp_slot_get(slot);
    void *items, *value;
    int size;

    if (!list || index < 0)
        return WARP_CMD_RES_FAIL;
    if (out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    items = *(void **)((char *)list + 0x10);
    size = *(int *)((char *)list + 0x18);
    if (!items || index >= size)
        return WARP_CMD_RES_FAIL;
    value = *(void **)((char *)items + 0x20 + (size_t)index * 8);
    if (!value)
        return WARP_CMD_RES_FAIL;
    warp_slot_put(out_slot, value, 0);
    return WARP_CMD_RES_OK;
}

/* Replace a reference element in List<T>. The source slot must already be
 * rooted (MemberwiseClone/CALL ret='ref' does that); the list then points at
 * the replacement object. */
int warp_cmd_set_item(int list_slot, int index, int value_slot)
{
    void *list = warp_slot_get(list_slot);
    void *items, *value;
    int size;

    if (!list || index < 0)
        return WARP_CMD_RES_FAIL;
    items = *(void **)((char *)list + 0x10);
    size = *(int *)((char *)list + 0x18);
    value = warp_slot_get(value_slot);
    if (!items || !value || index >= size)
        return WARP_CMD_RES_FAIL;
    *(void **)((char *)items + 0x20 + (size_t)index * 8) = value;
    return WARP_CMD_RES_OK;
}

/* Insert a reference element into List<T> at index. The backing array must
 * already have spare capacity; insertion never reallocates it. */
int warp_cmd_list_insert(int list_slot, int index, int value_slot)
{
    void *list = warp_slot_get(list_slot);
    void *items, *value;
    int size, capacity;

    if (!list || index < 0)
        return WARP_CMD_RES_FAIL;
    items = *(void **)((char *)list + 0x10);
    size = *(int *)((char *)list + 0x18);
    value = warp_slot_get(value_slot);
    if (!items || !value || index > size)
        return WARP_CMD_RES_FAIL;
    capacity = *(int *)((char *)items + 0x18);
    if (size >= capacity)
        return WARP_CMD_RES_FAIL;
    memmove((char *)items + 0x20 + (size_t)(index + 1) * 8,
            (char *)items + 0x20 + (size_t)index * 8,
            (size_t)(size - index) * 8);
    *(void **)((char *)items + 0x20 + (size_t)index * 8) = value;
    *(int *)((char *)list + 0x18) = size + 1;
    *(int *)((char *)list + 0x1C) += 1;
    return WARP_CMD_RES_OK;
}

/* 把对象槽里的引用追加到 List<T>。现有 list_insert 只处理已有空容量；
 * 这里在满容量时分配同类型的真实托管数组，并复制旧元素。text 传五个
 * il2cpp 导出名，避免把新导出写进固定协议布局：
 *
 *   il2cpp_class_get_element_class|il2cpp_array_new_specific|
 *   il2cpp_gc_wbarrier_set_field|il2cpp_object_get_class|
 *   il2cpp_class_is_assignable_from
 *
 * 只支持引用类型元素。调用前会校验待追加对象可赋给列表元素类型；值类型
 * 列表的元素步长不是 8，必须由调用方使用专用写入命令，不能靠这个接口猜。
 */
int warp_cmd_list_append(int list_slot, int value_slot, const char *export_names)
{
    char names[WARP_CMD_TEXT_LEN];
    char *second;
    char *third;
    char *fourth;
    char *fifth;
    HMODULE ga;
    fn_element_class get_element_class;
    fn_array_new_specific array_new_specific;
    fn_gc_wbarrier_set_field wbarrier_set_field;
    fn_object_get_class object_get_class;
    fn_class_is_assignable_from class_is_assignable_from;
    void *list = warp_slot_get(list_slot);
    void *value = warp_slot_get(value_slot);
    void *items;
    void *array_klass;
    void *element_class;
    void *value_class;
    void *grown_items;
    void *handle;
    int i;
    int size;
    int capacity;
    int next_capacity;

    if (!list || !value)
        return WARP_CMD_RES_FAIL;
    if (!export_names || !export_names[0])
        return WARP_CMD_RES_FAIL;
    lstrcpynA(names, export_names, (int)sizeof(names));
    second = strchr(names, '|');
    if (!second || !second[1])
        return WARP_CMD_RES_FAIL;
    *second++ = '\0';
    third = strchr(second, '|');
    if (!third || !third[1])
        return WARP_CMD_RES_FAIL;
    *third++ = '\0';
    fourth = strchr(third, '|');
    if (!fourth || !fourth[1])
        return WARP_CMD_RES_FAIL;
    *fourth++ = '\0';
    fifth = strchr(fourth, '|');
    if (!fifth || !fifth[1] || strchr(fifth + 1, '|'))
        return WARP_CMD_RES_FAIL;
    *fifth++ = '\0';

    ga = GetModuleHandleW(L"GameAssembly.dll");
    if (!ga)
        return WARP_CMD_RES_FAIL;
    get_element_class = (fn_element_class)GetProcAddress(ga, names);
    array_new_specific = (fn_array_new_specific)GetProcAddress(ga, second);
    wbarrier_set_field = (fn_gc_wbarrier_set_field)GetProcAddress(ga, third);
    object_get_class = (fn_object_get_class)GetProcAddress(ga, fourth);
    class_is_assignable_from =
        (fn_class_is_assignable_from)GetProcAddress(ga, fifth);
    if (!get_element_class || !array_new_specific || !wbarrier_set_field ||
        !object_get_class || !class_is_assignable_from)
        return WARP_CMD_RES_FAIL;

    items = *(void **)((char *)list + 0x10);
    size = *(int *)((char *)list + 0x18);
    if (!items || size < 0)
        return WARP_CMD_RES_FAIL;
    capacity = *(int *)((char *)items + 0x18);
    if (capacity < size)
        return WARP_CMD_RES_FAIL;
    array_klass = *(void **)items;
    element_class = get_element_class(array_klass);
    value_class = object_get_class(value);
    if (!element_class || !value_class ||
        !class_is_assignable_from(element_class, value_class))
        return WARP_CMD_RES_FAIL;

    if (size < capacity) {
        wbarrier_set_field(
            items,
            (void **)((char *)items + 0x20 + (size_t)size * 8),
            value);
        *(int *)((char *)list + 0x18) = size + 1;
        *(int *)((char *)list + 0x1C) += 1;
        return WARP_CMD_RES_OK;
    }

    next_capacity = capacity > 0 ? capacity * 2 : 4;
    if (next_capacity <= capacity)
        return WARP_CMD_RES_FAIL;
    grown_items = array_new_specific(array_klass, (size_t)next_capacity);
    if (!grown_items)
        return WARP_CMD_RES_FAIL;

    /* 新数组分配后到写回 list 之间没有托管根；先挂强句柄，避免并发 GC
     * 把它收走。复制和最后写回都走写屏障。 */
    handle = g_ic.gchandle_new
        ? (void *)(uintptr_t)g_ic.gchandle_new(grown_items, 1)
        : NULL;
    for (i = 0; i < size; i++) {
        void *old_value = *(void **)((char *)items + 0x20 + (size_t)i * 8);

        if (old_value)
            wbarrier_set_field(
                grown_items,
                (void **)((char *)grown_items + 0x20 + (size_t)i * 8),
                old_value);
    }
    wbarrier_set_field(
        grown_items,
        (void **)((char *)grown_items + 0x20 + (size_t)size * 8),
        value);
    wbarrier_set_field(
        list,
        (void **)((char *)list + 0x10),
        grown_items);
    *(int *)((char *)list + 0x18) = size + 1;
    *(int *)((char *)list + 0x1C) += 1;
    if (handle && g_ic.gchandle_free)
        g_ic.gchandle_free((uintptr_t)handle);
    return WARP_CMD_RES_OK;
}

/* 沿对象字段引用链读取最终对象。text 是逗号分隔的偏移串，例如
 * "0x4A0,0x10,0x10"：每一步都把当前对象的字段值当作下一跳对象。
 *
 * 只支持对象引用字段，最多 16 跳；最终对象挂强句柄写进 out_slot。偏移和
 * 指针访问都在 worker 隔离舱里完成，坏链只会让这一条命令失败。 */
int warp_cmd_load_field(int slot, int out_slot, const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    char *cursor;
    void *value;
    int depth = 0;

    if (slot < 0 || slot >= WARP_OBJECT_COUNT ||
        out_slot < 0 || out_slot >= WARP_OBJECT_COUNT)
        return WARP_CMD_RES_BAD_SLOT;
    if (!text_src || strlen(text_src) >= sizeof(text))
        return WARP_CMD_RES_FAIL;
    lstrcpynA(text, text_src, (int)sizeof(text));
    value = warp_slot_get(slot);
    if (!value)
        return WARP_CMD_RES_FAIL;

    cursor = text;
    while (*cursor) {
        char *end;
        unsigned long offset;

        while (*cursor == ' ' || *cursor == '\t')
            cursor++;
        if (!*cursor || depth >= 16)
            return WARP_CMD_RES_FAIL;
        offset = strtoul(cursor, &end, 0);
        if (end == cursor || offset > INT32_MAX)
            return WARP_CMD_RES_FAIL;
        while (*end == ' ' || *end == '\t')
            end++;

        value = *(void **)((char *)value + (size_t)offset);
        if (!value)
            return WARP_CMD_RES_FAIL;
        depth++;
        if (!*end)
            break;
        if (*end != ',' || !end[1])
            return WARP_CMD_RES_FAIL;
        cursor = end + 1;
    }
    if (depth == 0)
        return WARP_CMD_RES_FAIL;

    warp_slot_put(out_slot, value, 1);
    warp_log("load_field: reference chain resolved", depth);
    return WARP_CMD_RES_OK;
}

int warp_kill_game(void)
{
    HANDLE proc = GetCurrentProcess();
    TerminateProcess(proc, 0);
    return 0;
}

void   *g_pump_target = NULL;
void   *g_pump_original = NULL;
int     g_pump_installed = 0;

/* 装完那一刻的钩子表指纹。控制线程拿它和当前映射里的表比对，变了就重装 ——
   插件在游戏运行中改钩子表（切插件、改设置）不该逼着用户重开游戏。 */
unsigned int g_hook_sig = 0;

unsigned int warp_hook_signature(void)
{
    unsigned int hash = 2166136261u;   /* FNV-1a 32 */
    int i;

    for (i = 0; i < WARP_MAX_HOOKS; i++) {
        const WARP_HOOK *h = &g_warp_hooks[i];
        const unsigned char *p;
        int k;

        for (p = (const unsigned char *)h->klass, k = 0; k < WARP_KLASS_LEN && *p; k++, p++)
            hash = (hash ^ *p) * 16777619u;
        hash = (hash ^ (unsigned char)'|') * 16777619u;
        for (p = (const unsigned char *)h->method, k = 0; k < WARP_METHOD_LEN && *p; k++, p++)
            hash = (hash ^ *p) * 16777619u;
        hash = (hash ^ (unsigned char)'|') * 16777619u;
        hash = (hash ^ (unsigned int)(h->argc & 0xff)) * 16777619u;
        /* Only machine-entry identity belongs here. FIRED is runtime state;
         * actions/flags/return policy are read live by the thunk. */
    }
    return hash;
}

/* 宿主自己补的那条「泵点」：没有用户钩子的时候也能每帧跑一次命令泵。 */
void __stdcall hk_warp_pump(void *self, void *mi)
{
    typedef void (__stdcall *warp_fixedupdate_fn)(void *, void *);
    if (g_pump_original)
        ((warp_fixedupdate_fn)g_pump_original)(self, mi);
    /* 顺手把 self（GlobalGameManager 单例）缓存进对象槽 29：外面要读
       场景 / 时间缩放直接读这个槽，不必自己再钩 FixedUpdate —— 那会把
       命令泵的入口抢掉（真机实测：抢了就 pump: no free entry point，
       CMD_READ 全废）。 */
    if (self)
        warp_slot_put(WARP_SLOT_SCENE, self, 0);
    warp_pump_commands();
    warp_pump_ticks();
}

/* 共享 tick 槽：小插件（battle_snark 的立绘淡出）把「每帧回调」注册进
   objects[30]=WARP_TICK_MAGIC / objects[31]=函数指针，泵每帧代跑一次。
   v0.9.1 同目标双钩崩游戏的教训——别的模块不再各自挂钩子，改协作调用。
   回调跑在游戏主线程（FixedUpdate detour 里），il2cpp 调用安全。 */
#define WARP_TICK_MAGIC ((void *)(size_t)0x534B5431ull)   /* "SKT1" */
void warp_pump_ticks(void)
{
    void **slot;
    void (*tick)(void);
    if (!g_hdr)
        return;
    slot = (void **)((char *)g_hdr + WARP_OBJECTS_OFFSET);
    if (slot[WARP_SLOT_TICK_MAGIC] == WARP_TICK_MAGIC) {
        tick = (void (*)(void))slot[WARP_SLOT_TICK_FN];
        if (tick)
            tick();
    }
    /* 原生插件注册的回调（WarpPlugin_RegisterTick）走独立表，
     * 不再抢 objects[30]/[31] 这个单槽。 */
    warp_plugin_pump_ticks();
}

/* 诊断：列出某类里同名方法的全部重载签名。

    只碰 il2cpp 的元数据接口（class_get_methods / method_get_name /
    method_get_param_count / method_get_param / method_get_return_type /
    type_get_name），**绝不 runtime_invoke**。所以它是安全的 —— 在搞不清
    某个方法有几个重载、签名长什么样之前，先跑这个，别拿游戏进程试错。

    结果按 ``\0`` 分隔写进 MAP 尾部的命令缓冲（WARP_CMD_BUF_* 那段，
    4×64=256 字节），py 侧用 read_buf(0) 取回。 */
static int warp_cmd_list(const char *text_src)
{
    char text[WARP_CMD_TEXT_LEN];
    char name[64];
    char mname[48];
    char sig[WARP_CMD_SIG_MAX];
    char line[224];
    char *out = (char *)g_hdr + WARP_CMD_BUF_OFFSET;
    size_t cap = (size_t)WARP_CMD_BUF_COUNT * WARP_CMD_BUF_SIZE;
    const char *sep;
    void *klass;
    void *iter = NULL;
    void *m;
    size_t used = 0;
    int count = 0;
    int depth;

    if (!g_ic.class_get_methods || !g_ic.method_get_name ||
        !g_ic.method_get_param_count || !g_ic.method_get_param ||
        !g_ic.method_get_return_type || !g_ic.type_get_name)
        return WARP_CMD_RES_NO_METHOD;
    if (!text_src || !text_src[0])
        return WARP_CMD_RES_NO_METHOD;

    /* 先在本地副本上把 "|签名" 切掉，否则方法名会连签名一起被读出来。 */
    lstrcpynA(text, text_src, sizeof(text));
    warp_cmd_sig(text_src, sig, sizeof(sig));
    {
        char *bar = strchr(text, '|');
        if (bar)
            *bar = 0;
    }
    sep = strstr(text, "::");
    if (!sep)
        return WARP_CMD_RES_NO_METHOD;
    warp_cmd_name_until(text, name, sizeof(name));
    warp_cmd_name_until(sep + 2, mname, sizeof(mname));
    klass = warp_find_class(g_domain, name);
    if (!klass)
        return WARP_CMD_RES_NO_CLASS;

    /* 整块清零：只清 out[0] 的话上一次 LIST 的残留行还在，py 侧按 \0 切分
     * 会切出「m.Boolean)->S」这类碎片（0.9.21 真机输出证实过）。 */
    memset(out, 0, cap);
    /* 沿基类链往上找：il2cpp_class_get_methods 只列本类声明的方法，
       get_Instance 这类继承来的 getter 必须往上走才能列出来。 */
    for (depth = 0; klass != NULL && depth < 8; depth++) {
    iter = NULL;
    while ((m = g_ic.class_get_methods(klass, &iter)) != NULL) {
        const char *mn = g_ic.method_get_name(m);
        int argc;
        int i;
        size_t n;

        if (!mn || strcmp(mn, mname) != 0)
            continue;
        argc = (int)g_ic.method_get_param_count(m);
        n = (size_t)snprintf(line, sizeof(line), "%s(", mn);
        for (i = 0; i < argc && n + 1 < sizeof(line); i++) {
            char *tn = g_ic.type_get_name(g_ic.method_get_param(m, (uint32_t)i));
            n += (size_t)snprintf(line + n, sizeof(line) - n, "%s%s",
                                  i ? "," : "", tn ? tn : "?");
            if (tn && g_ic.free_mem)
                g_ic.free_mem(tn);
        }
        {
            char *rt = g_ic.type_get_name(g_ic.method_get_return_type(m));
            if (n + 5 < sizeof(line))
                snprintf(line + n, sizeof(line) - n, ")->%s", rt ? rt : "?");
            if (rt && g_ic.free_mem)
                g_ic.free_mem(rt);
        }
        if (sig[0] && warp_sig_match(m, argc, sig) &&
            n + 9 < sizeof(line))
            snprintf(line + n, sizeof(line) - n, " [match]");
        if (used + strlen(line) + 1 >= cap)
            break;
        lstrcpynA(out + used, line, (int)(cap - used));
        used += strlen(line) + 1;
        count++;
    }
    klass = g_ic.class_get_parent ? g_ic.class_get_parent(klass) : NULL;
    }
    return count > 0 ? 0 : WARP_CMD_RES_NO_METHOD;
}

/* ------------------------------------------------------------------ */
/* worker 线程：invoke 类命令的隔离舱（v0.9.23）                        */
/*                                                                     */
/* 六次崩溃的教训：CALL/LIST/MAKE/STR 这类要进 il2cpp 元数据与 runtime  */
/* 的命令跑在游戏主线程（FixedUpdate 泵）上，一旦踩到坏指针就是整个进程  */
/* 陪葬；在栈上挂 VEH+longjmp 救场又会弄脏 trampoline 链（0.9.12-0.9.14）。*/
/* 旧插件 BattleBGMExtend 在自己的 worker 线程 attach 后 runtime_invoke  */
/* 稳跑多年 —— 这次彻底照抄它的线程模型：invoke 类命令全部投递 worker，  */
/* 主线程泵只负责投递；worker 上挂只认自己 TID 的 VEH，就算踩到 AV 也是  */
/* longjmp 回 worker 循环顶记一次失败，进程不死。                        */
/* ------------------------------------------------------------------ */

typedef struct {
    int  seq;                       /* 对应提交时的 hdr->cmd_seq */
    int  type;                      /* 完整打包的命令字 */
    int  out_slot;                  /* call 的 vars[7] */
    char text[WARP_CMD_TEXT_LEN];   /* cmd_text 的任务私有拷贝 */
} WARP_WORK;

/* Owned from command claim through worker completion, including reentrant hooks. */
static volatile LONG s_cmd_busy;
static BOOL s_work_cs_ready;
static HANDLE s_work_ev;
static HANDLE s_work_thread;
static DWORD  s_work_tid;
static volatile LONG s_work_quit;
static volatile LONG s_work_armed;      /* jmp_buf 是否有效（VEH 里判断） */
static jmp_buf s_work_jmp;
static void  *s_veh;
static CRITICAL_SECTION s_work_cs;
static WARP_WORK s_work;

/* 只接 worker 自己线程的 AV。主线程任何异常都不经这里（CONTINUE_SEARCH），
 * 不重演 0.9.12「任何线程的 AV 都被 longjmp 进别人的栈」的事故。 */
static LONG WINAPI work_veh(EXCEPTION_POINTERS *ep)
{
    if (ep->ExceptionRecord->ExceptionCode == EXCEPTION_ACCESS_VIOLATION &&
        s_work_armed && GetCurrentThreadId() == s_work_tid) {
        s_work_armed = 0;
        longjmp(s_work_jmp, 1);
    }
    return EXCEPTION_CONTINUE_SEARCH;
}

static DWORD WINAPI work_main(LPVOID arg)
{
    (void)arg;
    /* Idle native workers must not remain registered with IL2CPP: runtime
     * shutdown may join them before DLL_PROCESS_DETACH can signal g_stop. */
    for (;;) {
        DWORD w = WaitForSingleObject(s_work_ev, 1000);
        if (s_work_quit)
            break;
        if (w != WAIT_OBJECT_0)
            continue;
        {
            WARP_WORK job;
            volatile int jseq;          /* longjmp 后寄存器变量不可靠 */
            int rc = WARP_CMD_RES_FAIL;
            void *volatile attached = NULL; /* must survive VEH longjmp */

            EnterCriticalSection(&s_work_cs);
            job = s_work;
            LeaveCriticalSection(&s_work_cs);
            jseq = job.seq;

            /* Refuse unsafe fallback when detach is unavailable. Registration
             * and deregistration themselves must not be longjmp-interrupted. */
            if (g_ic.thread_attach && g_ic.thread_detach) {
                void *dom = g_domain ? g_domain :
                            (g_ic.domain_get ? g_ic.domain_get() : NULL);
                if (dom)
                    attached = g_ic.thread_attach(dom);
            }
            if (!attached) {
                warp_log("worker: thread attach/detach unavailable", 0);
            } else if (setjmp(s_work_jmp) == 0) {
                /* armed 必须在 setjmp 正常返回之后再置位：否则 AV 落在
                   setjmp 前的窗口里，VEH 会 longjmp 进未初始化的 jmp_buf。 */
                s_work_armed = 1;
                switch (WARP_CMD_CODE(job.type)) {
                case WARP_CMD_MAKE:
                    rc = warp_cmd_make(WARP_CMD_ARGC(job.type),
                                       WARP_CMD_SLOT(job.type), job.text);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_CALL:
                    rc = warp_cmd_call(WARP_CMD_ARGC(job.type),
                                       WARP_CMD_SLOT(job.type),
                                       WARP_CMD_RETKIND(job.type), job.out_slot,
                                       job.text);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_STR:
                    rc = warp_cmd_str(WARP_CMD_SLOT(job.type), job.text);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_LIST:
                    rc = warp_cmd_list(job.text);
                    break;
                case WARP_CMD_STATIC:
                    rc = warp_cmd_static(job.text, job.out_slot);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_AUDIO_SCORE:
                    rc = warp_cmd_audio_score(job.text);
                    break;
                case WARP_CMD_READ:
                    /* 查询不是"动作"，不计 fired */
                    rc = warp_cmd_read(WARP_CMD_SLOT(job.type));
                    break;
                case WARP_CMD_WRITE_LIST:
                    rc = warp_cmd_write_list(WARP_CMD_SLOT(job.type),
                                             (int)g_hdr->vars[0],
                                             (int)g_hdr->vars[1]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_WRITE_INT:
                    rc = warp_cmd_write_int(WARP_CMD_SLOT(job.type),
                                            (int)g_hdr->vars[0],
                                            (int)g_hdr->vars[1]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_LIST_ITEM:
                    rc = warp_cmd_list_item(WARP_CMD_SLOT(job.type),
                                            (int)g_hdr->vars[0],
                                            (int)job.out_slot);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_SET_ITEM:
                    rc = warp_cmd_set_item(WARP_CMD_SLOT(job.type),
                                           (int)g_hdr->vars[0],
                                           (int)g_hdr->vars[1]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_LIST_INSERT:
                    rc = warp_cmd_list_insert(WARP_CMD_SLOT(job.type),
                                              (int)g_hdr->vars[0],
                                              (int)g_hdr->vars[1]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_LIST_APPEND:
                    rc = warp_cmd_list_append(WARP_CMD_SLOT(job.type),
                                              (int)g_hdr->vars[0],
                                              job.text);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_STATIC_SET:
                    rc = warp_cmd_static_set(job.text, (int)g_hdr->vars[0]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_STATIC_SET_INT:
                    rc = warp_cmd_static_set_int(job.text,
                                                 (int)g_hdr->vars[0]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_STATIC_SET_REF:
                    rc = warp_cmd_static_set_ref(job.text,
                                                 (int)g_hdr->vars[0]);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                case WARP_CMD_LOAD_FIELD:
                    rc = warp_cmd_load_field(WARP_CMD_SLOT(job.type),
                                             (int)job.out_slot, job.text);
                    if (rc == 0 && g_hdr)
                        g_hdr->fired++;
                    break;
                default:
                    rc = WARP_CMD_RES_UNKNOWN;
                    break;
                }
            } else {
                /* VEH 接住 AV 跳回这里：命令记失败，线程活着继续下一单。 */
                warp_log("worker: exception recovered", 0);
                rc = WARP_CMD_RES_FAIL;
            }
            s_work_armed = 0;
            if (attached && g_ic.thread_detach) {
                g_ic.thread_detach((void *)attached);
                attached = NULL;
            }
            {
                char trace[96];
                snprintf(trace, sizeof(trace), "worker done seq=%d type=%d rc=%d",
                         (int)jseq, WARP_CMD_CODE(job.type), rc);
                warp_log(trace, 0);
            }

            if (g_hdr) {
                g_hdr->cmd_result = rc;
                g_hdr->cmd_ack = jseq;
            }
            InterlockedExchange(&s_cmd_busy, 0);
        }
    }
    return 0;
}

void warp_work_start(void)
{
    if (s_work_thread)
        return;
    InitializeCriticalSection(&s_work_cs);
    s_work_cs_ready = TRUE;
    s_work_quit = 0;
    s_work_armed = 0;
    s_work_ev = CreateEventW(NULL, FALSE, FALSE, NULL);
    s_veh = s_work_ev ? AddVectoredExceptionHandler(1, work_veh) : NULL;
    if (s_work_ev && s_veh)
        s_work_thread = CreateThread(NULL, 0, work_main, NULL, 0, &s_work_tid);
    if (!s_work_thread) {
        warp_log("worker: create failed", 0);
        if (s_veh) {
            RemoveVectoredExceptionHandler(s_veh);
            s_veh = NULL;
        }
        if (s_work_ev) {
            CloseHandle(s_work_ev);
            s_work_ev = NULL;
        }
        DeleteCriticalSection(&s_work_cs);
        s_work_cs_ready = FALSE;
        return;
    }
    warp_log("worker started", 0);
}

void warp_work_stop(void)
{
    if (s_work_thread) {
        s_work_quit = 1;
        SetEvent(s_work_ev);
        if (WaitForSingleObject(s_work_thread, 3000) != WAIT_OBJECT_0) {
            /* The live thread still owns its CS/event/VEH and may be in il2cpp. */
            warp_log("worker: stop timeout, resources retained", 0);
            return;
        }
        CloseHandle(s_work_thread);
        s_work_thread = NULL;
    }
    if (s_veh) {
        RemoveVectoredExceptionHandler(s_veh);
        s_veh = NULL;
    }
    s_work_armed = 0;
    if (s_work_ev) {
        CloseHandle(s_work_ev);
        s_work_ev = NULL;
    }
    if (s_work_cs_ready) {
        DeleteCriticalSection(&s_work_cs);
        s_work_cs_ready = FALSE;
    }
}

/* 泵投递一个任务。返回 0=已受理（结果稍后由 worker 写回），非 0=没跑成。 */
static int work_submit(int seq, int type, int out_slot)
{
    WARP_WORK job;

    if (!s_work_thread || s_work_quit || !s_work_ev || !g_hdr)
        return -1;
    ZeroMemory(&job, sizeof(job));
    job.seq = seq;
    job.type = type;
    job.out_slot = out_slot;
    lstrcpynA(job.text, g_hdr->cmd_text, WARP_CMD_TEXT_LEN);
    EnterCriticalSection(&s_work_cs);
    s_work = job;
    LeaveCriticalSection(&s_work_cs);
    SetEvent(s_work_ev);
    return 0;
}

void warp_pump_commands(void)
{
    int seq;
    int type;
    int rc = 0;

    if (!g_hdr)
        return;

    if (InterlockedCompareExchange(&s_cmd_busy, 1, 0) != 0)
        return;
    seq = g_hdr->cmd_seq;
    if (seq == g_hdr->cmd_ack) {
        InterlockedExchange(&s_cmd_busy, 0);
        return;
    }

    type = g_hdr->cmd_type;
    {
        char trace[80];
        snprintf(trace, sizeof(trace), "command claimed seq=%d type=%d", seq,
                 WARP_CMD_CODE(type));
        warp_log(trace, 0);
    }
    /* 先记账再执行：弹窗里可能重入（弹窗自己又触发钩子），不能重复执行。
       但记账之后、执行完之前 cmd_result 还停在上一条的旧值 —— py 侧一看到
       ack 到位就把旧值当成结果读走，表现为莫名其妙的「失败(-1)」。所以
       先标成 BUSY，真跑完再把 rc 写回。 */
    /* Publish BUSY before ack; otherwise readers can accept the old result. */
    g_hdr->cmd_result = WARP_CMD_RES_BUSY;
    MemoryBarrier();
    g_hdr->cmd_ack = seq;

    switch (WARP_CMD_CODE(type)) {
    case WARP_CMD_POPUP:
        rc = warp_show_popup(g_hdr->cmd_text) ? 0 : 1;
        if (rc == 0 && g_hdr)
            g_hdr->fired++;
        break;
    case WARP_CMD_KILL:
        rc = warp_kill_game();
        break;
    case WARP_CMD_CALL_MAIN:
        /* 主线程直接执行：CreateEnemyInStage / ForceCreateUnitsInQueue 这类
         * 会创建 Unity View 的调用必须留在游戏主线程。异常经 &exc 返回，
         * 不会像 worker 舱那样被 VEH 吞掉。 */
        rc = warp_cmd_call(WARP_CMD_ARGC(type), WARP_CMD_SLOT(type),
                           WARP_CMD_RETKIND(type), (int)g_hdr->vars[7],
                           g_hdr->cmd_text);
        break;
    case WARP_CMD_SET_TEXT:
        /* 主线程设置 TMP 文本；UI 组件只能在主线程安全访问。 */
        rc = warp_cmd_set_text(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        if (rc == 0 && g_hdr)
            g_hdr->fired++;
        break;
    case WARP_CMD_APPLY_UI_LANG:
        rc = warp_cmd_apply_ui_lang();
        break;
    case WARP_CMD_REFRESH_UI:
        rc = warp_cmd_refresh_ui();
        break;
    case WARP_CMD_LOAD_TEXTMAP:
        rc = warp_cmd_load_textmap();
        break;
    case WARP_CMD_APPLY_DATA:
        rc = warp_cmd_apply_data();
        break;
    case WARP_CMD_FIELD_OFFSET:
        rc = warp_cmd_field_offset(g_hdr->cmd_text);
        break;
    case WARP_CMD_FIELD_GET:
        rc = warp_cmd_field_get(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_FIELD_SET:
        rc = warp_cmd_field_set(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_FIELD_SET_REF:
        rc = warp_cmd_field_set_ref(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_CONTAINER_LEN:
        rc = warp_cmd_container_len(WARP_CMD_SLOT(type));
        break;
    case WARP_CMD_CONTAINER_GET:
        rc = warp_cmd_container_get(WARP_CMD_SLOT(type), (int)g_hdr->vars[0],
                                    (int)g_hdr->vars[1]);
        break;
    case WARP_CMD_DICT_GET:
        rc = warp_cmd_dict_get(WARP_CMD_SLOT(type), (int)g_hdr->vars[2],
                               g_hdr->cmd_text);
        break;
    case WARP_CMD_BATCH:
        rc = warp_cmd_batch();
        break;
    case WARP_CMD_MAKE_ARRAY:
        rc = warp_cmd_make_array(g_hdr->cmd_text);
        break;
    case WARP_CMD_ARRAY_SET_REF:
        rc = warp_cmd_array_set_ref(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_OBJECT_VALID:
        rc = warp_cmd_object_valid(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_OBJECT_CLASS:
        rc = warp_cmd_object_class(WARP_CMD_SLOT(type));
        break;
    case WARP_CMD_SAFE_FIELD_GET:
        rc = warp_cmd_safe_field_get(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_SAFE_CONTAINER_LEN:
        rc = warp_cmd_safe_container_len(WARP_CMD_SLOT(type), g_hdr->cmd_text);
        break;
    case WARP_CMD_SAFE_CONTAINER_GET:
        rc = warp_cmd_safe_container_get(WARP_CMD_SLOT(type),
                                         (int)g_hdr->vars[0],
                                         (int)g_hdr->vars[1]);
        break;
    case WARP_CMD_SAFE_DICT_GET:
        rc = warp_cmd_safe_dict_get(WARP_CMD_SLOT(type), (int)g_hdr->vars[2],
                                    g_hdr->cmd_text);
        break;
    case WARP_CMD_SAFE_CALL_REF:
        rc = warp_cmd_safe_call_ref(WARP_CMD_SLOT(type), (int)g_hdr->vars[2],
                                    g_hdr->cmd_text);
        break;
    case WARP_CMD_RUN_ARENA:
        rc = warp_cmd_run_arena();
        break;
    case WARP_CMD_MAKE:
    case WARP_CMD_CALL:
    case WARP_CMD_STR:
    case WARP_CMD_LIST:
    case WARP_CMD_STATIC:
    case WARP_CMD_AUDIO_SCORE:
    case WARP_CMD_READ:
    case WARP_CMD_WRITE_LIST:
    case WARP_CMD_WRITE_INT:
    case WARP_CMD_LIST_ITEM:
    case WARP_CMD_SET_ITEM:
    case WARP_CMD_LIST_INSERT:
    case WARP_CMD_LIST_APPEND:
    case WARP_CMD_STATIC_SET:
    case WARP_CMD_STATIC_SET_INT:
    case WARP_CMD_STATIC_SET_REF:
    case WARP_CMD_LOAD_FIELD:
        /* v0.9.23：要进 il2cpp runtime/元数据的命令全部投递 worker 隔离舱，
         * 主线程泵不再亲自执行（六次崩溃都在这条路径上）。先标 BUSY，结果
         * 与 ack 由 worker 写回；worker 没起来就记 FAIL，绝不回退主线程执行。
         *
         * v0.9.46：代读（READ）也并入这一组。原来它在泵上同步执行，退出
         * 游戏时正好撞上 il2cpp 关机 —— 主线程卡在读里，整局结束时窗口
         * 就是「未响应」（真机 2026-11-03，日志最后一行正好是 claimed
         * type=7）。放到 worker 上，同样的卡顿只会挡住后台线程，冻结不了
         * 游戏的 UI 线程。 */
        g_hdr->cmd_result = WARP_CMD_RES_BUSY;
        if (work_submit(seq, type, (int)g_hdr->vars[7]) != 0) {
            g_hdr->cmd_result = WARP_CMD_RES_FAIL;
            warp_log("worker unavailable, cmd dropped", 0);
            InterlockedExchange(&s_cmd_busy, 0);
        }
        rc = -1;                        /* 告诉尾部：结果已有人写，别覆盖 */
        break;
    case WARP_CMD_RELEASE:
        rc = warp_cmd_release(WARP_CMD_SLOT(type));
        break;
    default:
        rc = WARP_CMD_RES_UNKNOWN;      /* 未知命令 */
        break;
    }

    if (rc != -1) {
        if (g_hdr) g_hdr->cmd_result = rc;
        InterlockedExchange(&s_cmd_busy, 0);
    }
}

/* 目标入口是不是已经被别的模块（或本表其他条目）钩过了。
 *
 * 各 DLL 的 MinHook 实例互不知情：两个 DLL 钩同一个方法会形成嵌套跳板链，
 * 后挂者把自己的 original 指向前者的 thunk，调用一次、两边逻辑各跑两遍，
 * 挂载时机一撞就是撕裂的跳板 —— v0.9.1 真机上就是这么把游戏崩掉的。
 * 入口是 E9（近 jmp）或 FF 25（间接 jmp）就视为已占用：少装一个钩子、
 * 降级运行，好过崩掉整个进程。必须在 MH_CreateHook 之前检查 —— create
 * 时 MinHook 会把别人的 jmp 当普通指令拷进跳板，嵌套就成立了。 */
static int warp_target_taken(void *target)
{
    unsigned char pro[6];
    MEMORY_BASIC_INFORMATION mb;

    if (!target)
        return 0;
    if (!VirtualQuery(target, &mb, sizeof(mb)) ||
        mb.State != MEM_COMMIT ||
        (mb.Protect & (PAGE_NOACCESS | PAGE_GUARD)))
        return 0;
    CopyMemory(pro, target, sizeof(pro));
    if (pro[0] == 0xE9)
        return 1;
    if (pro[0] == 0xFF && pro[1] == 0x25)
        return 1;
    /* 表内同 target 的情形不再在这里拦：那条路径已经在 warp_bind_hook 里
     * 合并到同一条槽的分发链上，走不到新建分支。 */
    return 0;
}

/* MinHook 初始化只做一次；重试路径也要能确保它已经就绪。 */
static BOOL s_mh_ready = FALSE;

static BOOL warp_mh_ensure(void)
{
    MH_STATUS st;

    if (s_mh_ready)
        return TRUE;
    st = MH_Initialize();
    if (st == MH_OK || st == MH_ERROR_ALREADY_INITIALIZED) {
        s_mh_ready = TRUE;
        return TRUE;
    }
    return FALSE;
}

/* Physical slots and their trampolines live until process exit. Disable does
 * not imply that a thread has left the detour (it may be inside runtime_invoke).
 * Freeing/reusing that trampoline is therefore never safe during hot reload. */

/* ---- 分发链的维护（机制见 warp_hook.c 顶部说明） ----
 *
 * 一条物理槽（一个游戏入口）可以挂多个订阅者，用 g_link_next 串起来。
 * 槽的 hook_index 是链头，行号按链序排列。 */
static void warp_link_clear(int slot)
{
    int row;

    if (slot < 0 || slot >= WARP_MAX_HOOKS)
        return;
    row = (int)g_slots[slot].hook_index;
    while (row >= 0 && row < WARP_MAX_HOOKS) {
        int next = g_link_next[row];
        g_link_next[row] = -1;
        row = next;
    }
    InterlockedExchange(&g_slots[slot].hook_index, -1);
}

static void warp_link_push(int slot, int row)
{
    int cur;

    if (slot < 0 || slot >= WARP_MAX_HOOKS || row < 0 || row >= WARP_MAX_HOOKS)
        return;
    /* 同一行只该在链上出现一次：重试装配会在槽已装好之后再次绑同一行，
     * 不去重就会一次命中触发两遍。 */
    cur = (int)g_slots[slot].hook_index;
    while (cur >= 0) {
        if (cur == row)
            return;
        if (g_link_next[cur] < 0)
            break;
        cur = g_link_next[cur];
    }
    g_link_next[row] = -1;
    if (cur < 0 || cur >= WARP_MAX_HOOKS) {
        InterlockedExchange(&g_slots[slot].hook_index, row);
        return;
    }
    g_link_next[cur] = row;
}

static int warp_row_installed(int row)
{
    int n;
    int cur;

    if (row < 0 || row >= WARP_MAX_HOOKS)
        return 0;
    for (n = 0; n < WARP_MAX_HOOKS; n++) {
        if (!g_slots[n].installed)
            continue;
        for (cur = (int)g_slots[n].hook_index; cur >= 0; cur = g_link_next[cur]) {
            if (cur == row)
                return 1;
        }
    }
    return 0;
}

static int warp_bind_hook(int row, void *target, int argc)
{
    int n, free_slot = -1;
    int ret_kind = g_warp_hooks[row].ret_kind;
    WARP_SLOT *slot;
    void *thunk;

    /* 已经有一条槽挂在这个入口上：不再装第二个 detour。
     *
     * MinHook 一个入口只能挂一次；硬装会形成嵌套跳板（后挂者把自己的
     * original 指向前者的 thunk），调用一次两边各跑两遍，挂载时机一撞就是
     * 撕裂的跳板 —— v0.9.1 真机上就是这么把游戏崩掉的。改为把这一行接到
     * 那条槽的分发链上，命中时由 thunk 依次问遍所有订阅者。 */
    for (n = 0; n < WARP_MAX_HOOKS; n++) {
        slot = &g_slots[n];
        if (slot->target != target || !slot->installed)
            continue;
        if (slot->argc != argc) {
            /* 同一个方法被按不同参数个数登记，说明有插件配置写错了：
             * 共用一条 thunk 会把栈参数读歪，宁可不装。 */
            warp_log("hook: shared entry argc mismatch", row);
            return 0;
        }
        if (slot->ret_kind == WARP_RET_VOID && ret_kind != WARP_RET_VOID)
            slot->ret_kind = ret_kind;
        warp_link_push(n, row);
        warp_log("hook joined shared entry", row);
        return 1;
    }

    for (n = 0; n < WARP_MAX_HOOKS; n++) {
        slot = &g_slots[n];
        if (slot->target == target) {
            if (slot->argc != argc)
                return 0;
            break;
        }
        if (!slot->target && free_slot < 0)
            free_slot = n;
    }
    if (n == WARP_MAX_HOOKS) n = free_slot;
    if (n < 0) { warp_log("hook: retained slot capacity exhausted", row); return 0; }
    slot = &g_slots[n];
    if (!slot->target) {
        thunk = warp_pick_thunk(n, argc);
        if (!thunk || warp_target_taken(target) || !warp_mh_ensure()) return 0;
        slot->hook_index = -1;
        slot->argc = argc;
        if (MH_CreateHook(target, thunk, &slot->original) != MH_OK) return 0;
        slot->target = target;
    } else {
        /* 复用的老槽：上一轮的链作废，从这一行重新开头。 */
        warp_link_clear(n);
    }
    /* Publish all metadata BEFORE enabling: the game can enter immediately. */
    slot->ret_kind = ret_kind;
    warp_link_push(n, row);
    slot->installed = TRUE;
    if (MH_EnableHook(target) != MH_OK) {
        slot->installed = FALSE;
        warp_link_clear(n);
        return 0;
    }
    return 1;
}

int warp_install_hooks(void)
{
    void *domain;
    int i;
    int installed = 0;
    int total = 0;
    BOOL mh_ready = FALSE;

    /* 自检：thunk 表每个数组必须全槽非空。v0.9.1 把 16 槽扩到 32 时
     * 初始化实例漏补一半，槽 16+ 的 thunk 全是 NULL，装钩全数死在
     * "unsupported argc"——而且日志打印的是 argc 值，极具迷惑性。
     * 这里在装钩前把这类结构性错误显式掀出来。 */
    {
        void *const *const tabs[10] = {
            g_thunks0, g_thunks1, g_thunks2, g_thunks3, g_thunks4,
            g_thunks5, g_thunks6, g_thunks7, g_thunks8, g_thunks9
        };
        int t;
        for (t = 0; t < 10; t++) {
            if (!tabs[t][WARP_MAX_HOOKS - 1]) {
                warp_log("thunk table truncated (argc slot)", t);
                warp_status(WARP_ST_ERROR, WARP_ERR_MH_INIT);
                return 0;
            }
        }
    }

    domain = g_ic.domain_get();
    if (!domain)
        return 0;

    warp_resolve_popup(domain);
    warp_status(WARP_ST_HOOKING, WARP_ERR_OK);

    for (i = 0; i < WARP_MAX_HOOKS; i++) {
        WARP_HOOK *h = &g_warp_hooks[i];
        void *klass;
        void *method;
        void *target;

        if (!h->klass[0] || !h->method[0])
            continue;
        total++;
        /* GlobalGameManager 的 FixedUpdate / Update 是命令泵自己占的入口：
         * 用户钩了它，pump 就找不到空位，CMD_READ / 弹窗 / 每帧回调全线
         * 失效（真机实测日志：pump: no free entry point）。场景对象宿主
         * 已经每帧缓存进 WARP_SLOT_SCENE，改读那个槽即可。 */
        if (!strcmp(h->klass, "GlobalGameManager")
            && (!strcmp(h->method, "FixedUpdate") || !strcmp(h->method, "Update")))
            warp_log("warn: GlobalGameManager timeline is the command pump "
                     "entry, hooking it disables CMD_READ (slot)", i);
        if (warp_row_installed(i)) {
            installed++;
            continue;
        }

        klass = warp_find_class(domain, h->klass);
        if (!klass) {            warp_log("hook: class not found", i);
            continue;
        }
        method = warp_find_method(klass, h->method, h->argc);
        if (!method) {
            warp_log("hook: method not found", i);
            continue;
        }
        target = warp_method_pointer(method);
        if (!target) {
            warp_log("hook: null method pointer", i);
            continue;
        }
        if (!mh_ready) {
            if (!warp_mh_ensure()) return installed;
            mh_ready = TRUE;
        }
        if (!warp_bind_hook(i, target, h->argc)) {
            warp_log("hook: bind failed", i);
            continue;
        }
        installed++;
        warp_log("hook installed", i);
    }

    /* 用户没钩 FixedUpdate 的话，宿主自己补一条：命令泵需要一个每帧都会
       跑到的主线程入口，否则 py 主动调用 popup 要等到下次抽卡才生效。
       FixedUpdate 若已被别的模块钩走（warp_target_taken），退而求其次用
       Update —— 再被占用就只能放弃命令通道，事件钩子照常工作。 */
    if (mh_ready && !g_pump_installed && g_pump_target) {
        if (MH_EnableHook(g_pump_target) == MH_OK) g_pump_installed = 1;
    }
    if (mh_ready && !g_pump_installed && !g_pump_target) {
        static const char *PUMP_CANDIDATES[] = { "FixedUpdate", "Update" };
        int ci;
        for (ci = 0; ci < 2 && !g_pump_installed; ci++) {
            void *gklass = warp_find_class(domain, "GlobalGameManager");
            void *gmethod = gklass ? warp_find_method(gklass, PUMP_CANDIDATES[ci], 0) : NULL;
            void *gtarget = gmethod ? warp_method_pointer(gmethod) : NULL;
            if (!gtarget || warp_target_taken(gtarget))
                continue;
            if (MH_CreateHook(gtarget, hk_warp_pump, &g_pump_original) == MH_OK) {
                if (MH_EnableHook(gtarget) == MH_OK) {
                    g_pump_target = gtarget;
                    g_pump_installed = 1;
                    warp_log("pump hook installed on", ci);
                } else {
                    MH_RemoveHook(gtarget);
                }
            }
        }
        if (!g_pump_installed)
            warp_log("pump: no free entry point, cmd channel off", 0);
    }

    g_installed = installed;
    g_hook_sig = warp_hook_signature();
    if (g_hdr) {
        g_hdr->hook_total = total;
        g_hdr->hook_installed = installed;
        g_hdr->hooked = installed > 0 ? 1 : 0;
    }

    if (installed > 0) {
        warp_status(WARP_ST_HOOKED, WARP_ERR_OK);
    } else if (total > 0) {
        warp_status(WARP_ST_ERROR, WARP_ERR_NO_TARGET);
    }

    /* worker 隔离舱随钩子装配一起就位：domain 已就绪（上面 find_class 用过），
       invoke 类命令从此有了安全的落脚点。 */
    warp_work_start();
    return installed;
}

int warp_retry_hooks(void)
{
    void *domain;
    int i;
    int newly = 0;

    if (!g_hdr || !g_ic_ready)
        return 0;
    domain = g_ic.domain_get();
    if (!domain)
        return 0;

    /* il2cpp 的类是按需加载的：DLL 在 engine ready 时就装配，那时战斗类
       （BattleObjectManager 之类）往往还没被游戏代码碰过，class_from_name
       返回 NULL。装配阶段放弃的槽如果就这么算了，那些钩子一辈子装不上 ——
       表现是「插件逻辑不执行、也不报错」。所以主循环定期回来重试一次。 */
    for (i = 0; i < WARP_MAX_HOOKS; i++) {
        WARP_HOOK *h = &g_warp_hooks[i];
        void *klass;
        void *method;
        void *target;

        if (!h->klass[0] || !h->method[0])
            continue;
        if (warp_row_installed(i))
            continue;
        klass = warp_find_class(domain, h->klass);
        if (!klass)
            continue;
        method = warp_find_method(klass, h->method, h->argc);
        if (!method)
            continue;
        target = warp_method_pointer(method);
        if (!target)
            continue;
        if (!warp_bind_hook(i, target, h->argc))
            continue;
        newly++;
        warp_log("hook installed (late)", i);
    }
    if (newly && g_hdr) {
        g_installed += newly;
        g_hdr->hook_installed = g_installed;
        g_hdr->hooked = g_installed > 0 ? 1 : 0;
    }
    return newly;
}

void warp_uninstall(void)
{
    int i;
    /* Hot reload is a logical unbind, not a trampoline destruction barrier.
     * Keep worker and all original addresses alive for in-flight calls. */
    for (i = 0; i < WARP_MAX_HOOKS; i++) {
        if (!g_slots[i].installed) continue;
        MH_DisableHook(g_slots[i].target);
        g_slots[i].installed = FALSE;
        warp_link_clear(i);
    }
    if (g_pump_installed) {
        MH_DisableHook(g_pump_target);
        g_pump_installed = 0;
    }
    /* No MH_RemoveHook / MH_Uninitialize: both free executable memory. */
    /* 归零，否则控制线程会一直以为「已经装好了」而不去重装新表 */
    g_installed = 0;
    if (g_hdr) {
        g_hdr->hook_installed = 0;
        g_hdr->hooked = 0;
    }
}

