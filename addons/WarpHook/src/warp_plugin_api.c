/* warp_plugin_api.c —— 原生插件 DLL 的宿主侧 C ABI。
 *
 * 这里只暴露「插件确实需要、又不想重复实现」的两件事：
 *   - 按类名/方法名拿到 methodPointer（插件自己用 MinHook 挂钩）；
 *   - 注册每帧主线程回调（插件做状态轮询/UI 同步用）。
 *
 * 不暴露 il2cpp 内部结构、不暴露共享内存偏移，避免协议升级时插件跟着重编。
 */
#include "warp_internal.h"
#define WARP_PLUGIN_BUILD 1
#include "warp_plugin_api.h"

#define WARP_PLUGIN_MAX_TICKS 8

static SRWLOCK g_plugin_tick_lock = SRWLOCK_INIT;
static WarpPluginTickFn g_plugin_ticks[WARP_PLUGIN_MAX_TICKS];
static volatile LONG g_plugin_tick_count;
/* 最近一次主线程 tick 的线程 ID；WarpPlugin_RunArena 用它拒绝非主线程调用。 */
static volatile DWORD g_plugin_tick_tid;

static int warp_plugin_tick_find(WarpPluginTickFn fn)
{
    int i;
    for (i = 0; i < WARP_PLUGIN_MAX_TICKS; i++) {
        if (g_plugin_ticks[i] == fn)
            return i;
    }
    return -1;
}

int WarpPlugin_ApiVersion(void)
{
    return WARP_PLUGIN_API_VERSION;
}

int WarpPlugin_HostReady(void)
{
    return (g_ic_ready && g_domain) ? 1 : 0;
}

void *WarpPlugin_MethodPointer(const char *klass_name, const char *method,
                               int argc)
{
    void *klass;
    void *method_info;

    if (!g_domain || !g_ic_ready || !klass_name || !method || argc < 0)
        return NULL;
    klass = warp_find_class(g_domain, klass_name);
    if (!klass)
        return NULL;
    method_info = warp_find_method(klass, method, argc);
    if (!method_info)
        return NULL;
    return warp_method_pointer(method_info);
}

int WarpPlugin_RegisterTick(WarpPluginTickFn fn)
{
    int slot = -1;
    int i;

    if (!fn)
        return -1;
    AcquireSRWLockExclusive(&g_plugin_tick_lock);
    if (warp_plugin_tick_find(fn) < 0) {
        for (i = 0; i < WARP_PLUGIN_MAX_TICKS; i++) {
            if (g_plugin_ticks[i] == NULL) {
                g_plugin_ticks[i] = fn;
                InterlockedIncrement(&g_plugin_tick_count);
                slot = i;
                break;
            }
        }
    } else {
        slot = warp_plugin_tick_find(fn);
    }
    ReleaseSRWLockExclusive(&g_plugin_tick_lock);
    return slot;
}

int WarpPlugin_UnregisterTick(WarpPluginTickFn fn)
{
    int slot;
    int removed = 0;

    if (!fn)
        return -1;
    AcquireSRWLockExclusive(&g_plugin_tick_lock);
    slot = warp_plugin_tick_find(fn);
    if (slot >= 0) {
        g_plugin_ticks[slot] = NULL;
        InterlockedDecrement(&g_plugin_tick_count);
        removed = 1;
    }
    ReleaseSRWLockExclusive(&g_plugin_tick_lock);
    return removed ? slot : -1;
}

/* 由 warp_pump_ticks() 在游戏主线程调用。先复制一份再执行，回调里
 * 反注册自己不会死锁。 */
void warp_plugin_pump_ticks(void)
{
    WarpPluginTickFn local[WARP_PLUGIN_MAX_TICKS];
    int i;

    if (!g_plugin_tick_count)
        return;
    g_plugin_tick_tid = GetCurrentThreadId();
    AcquireSRWLockShared(&g_plugin_tick_lock);
    for (i = 0; i < WARP_PLUGIN_MAX_TICKS; i++)
        local[i] = g_plugin_ticks[i];
    ReleaseSRWLockShared(&g_plugin_tick_lock);

    for (i = 0; i < WARP_PLUGIN_MAX_TICKS; i++) {
        if (local[i])
            local[i]();
    }
}

int WarpPlugin_RunArena(const WarpPluginArenaRec *recs, int count,
                        uint64_t *handles, int *failed)
{
    if (!recs || count < 0 || count > 100000 || !handles)
        return -1;
    /* Arena 解释器会直接读写托管对象，只允许在注册过的 tick 回调里
     * （即游戏主线程）执行。 */
    if (!g_plugin_tick_tid || GetCurrentThreadId() != g_plugin_tick_tid)
        return -2;
    return warp_arena_exec((const uint8_t *)recs, (uint32_t)count, handles,
                           failed);
}

/* ---- 后台只读 Arena：插件工作线程先 attach 再执行 ---------- */
static __thread int s_read_attached;
static __thread void *s_read_domain;

int WarpPlugin_ReadArenaAttach(void)
{
    if (!g_domain || !g_ic_ready || !g_ic.thread_attach)
        return 0;
    if (g_plugin_tick_tid && GetCurrentThreadId() == g_plugin_tick_tid)
        return 1; /* 主线程本来就在 il2cpp 里 */
    if (s_read_attached && s_read_domain == g_domain)
        return 1;
    g_ic.thread_attach(g_domain);
    s_read_attached = 1;
    s_read_domain = g_domain;
    return 1;
}

void WarpPlugin_ReadArenaDetach(void)
{
    if (s_read_attached && s_read_domain && g_ic.thread_detach)
        g_ic.thread_detach(s_read_domain);
    s_read_attached = 0;
    s_read_domain = NULL;
}

int WarpPlugin_RunArenaRead(const WarpPluginArenaRec *recs, int count,
                            uint64_t *handles, int *failed)
{
    if (!recs || count < 0 || count > 100000 || !handles)
        return -1;
    if (!s_read_attached &&
        (!g_plugin_tick_tid || GetCurrentThreadId() != g_plugin_tick_tid))
        return -2;
    return warp_arena_exec((const uint8_t *)recs, (uint32_t)count, handles,
                           failed);
}
