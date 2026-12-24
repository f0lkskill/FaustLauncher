/* warp_state.c —— il2cpp 接口表实例、全局变量、日志与随机数
 *
 * 由 warp_host.c 拆分而来（原第 162-292 行）。
 */
#include "warp_internal.h"
#include <stdio.h>

WARP_IC g_ic;

/* 必须和 Python 侧 IL2CPP_EXPORTS 顺序一致 */
const char *g_export_names[WARP_EXPORT_COUNT] = {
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
    "il2cpp_class_get_methods",
    "il2cpp_method_get_name",
    "il2cpp_method_get_param_count",
    "il2cpp_method_get_param",
    "il2cpp_method_get_return_type",
    "il2cpp_type_get_name",
    "il2cpp_free",
    "il2cpp_class_get_field_from_name",
    "il2cpp_field_static_get_value",
    "il2cpp_field_get_offset",
    "il2cpp_field_get_name",
    "il2cpp_field_get_type",
    "il2cpp_field_get_value",
    "il2cpp_field_set_value",
    "il2cpp_class_get_fields",
    "il2cpp_object_get_class",
    "il2cpp_class_get_name",
    /* 嵌套类按短名扫描全图时用；新版游戏混淆导出后也必须走映射表。 */
    "il2cpp_image_get_class_count",
    "il2cpp_image_get_class",
};

/* ------------------------------------------------------------------ */
/* 全局状态                                                            */
/* ------------------------------------------------------------------ */

HINSTANCE     g_hinst;
volatile LONG g_reinstalling = 0;
volatile LONG g_active_calls = 0;
HANDLE        g_map = NULL;
LONG        g_hit_count[WARP_MAX_HOOKS];  /* 每个钩子自己被命中多少次 */
ULONGLONG   g_last_fire[WARP_MAX_HOOKS];  /* 每个钩子上次执行动作的时刻 */

/* 去重用的「上次读出来的值」。
 *
 * 放在进程静态内存里而不是共享内存里，有两个原因：一是共享内存的布局已经
 * 被 Python 侧按字节偏移写死了，多一个字段就要两边同时改，容易对不上；
 * 二是这些值只对 DLL 自己有参考意义，插件不需要读。游戏重启就重来，正合适。
 *
 * 只有标了 WARP_HF_DEDUPE 又配了读链的钩子才用得上：值没变就把这次命中的
 * 事件吞掉，别让 FixedUpdate 这种东西每帧往环形队列里塞一条。 */
int         g_last_vals[WARP_MAX_HOOKS][WARP_EVENT_SLOTS];
unsigned char g_last_valid[WARP_MAX_HOOKS];
WARP_HEADER  *g_hdr = NULL;

WARP_HOOK    *g_warp_hooks = NULL;      /* 指向 map 内 128 偏移 */
char         *g_texts = NULL;      /* 指向 map 内 2176 偏移 */
char         *g_exports = NULL;    /* 指向 map 内 6272 偏移 */

HANDLE        g_thread = NULL;
HANDLE        g_stop = NULL;

WARP_SLOT g_slots[WARP_MAX_HOOKS];
int  g_installed = 0;
int  g_ic_ready = 0;
int  g_armed = 0;             /* 1 = 门闩已通过 */
int  g_log_fresh = 1;         /* 1 = 本进程还没写过 warp.log，首写要清空重建 */

void *g_popup_mgr_method = NULL;   /* GlobalGameManager.get_Instance */
void *g_domain = NULL;             /* 就绪后缓存的 il2cpp 域，探针要用 */
void *g_popup_open_method = NULL;  /* GlobalGameManager.OpenGlobalPopup */
void *g_popup_mgr_cached = NULL;   /* 缓存的单例实例（主线程里取） */

unsigned int g_rng = 0x9E3779B9u;

/* ------------------------------------------------------------------ */
/* 小工具                                                              */
/* ------------------------------------------------------------------ */

void warp_log(const char *msg, int value)
{
    char line[512];
    char path[MAX_PATH];
    SYSTEMTIME stamp;
    HANDLE f;
    DWORD wrote = 0;
    DWORD path_len;
    DWORD attr;
    int n;

    if (!g_hinst)
        return;
    path_len = GetModuleFileNameA(g_hinst, path, MAX_PATH);
    if (!path_len || path_len >= MAX_PATH)
        return;
    {
        char *slash = path;
        char *p = path;
        while (*p) {
            if (*p == '\\' || *p == '/')
                slash = p;
            p++;
        }
        *(slash + 1) = 0;
    }
    if (strlen(path) + sizeof(WARP_LOG_FILE) > sizeof(path))
        return;
    lstrcatA(path, WARP_LOG_FILE);

    GetLocalTime(&stamp);
    n = snprintf(line, sizeof(line),
                 "%04u-%02u-%02u %02u:%02u:%02u.%03u [host] pid=%lu t%lu %s (%d)\r\n",
                 stamp.wYear, stamp.wMonth, stamp.wDay, stamp.wHour,
                 stamp.wMinute, stamp.wSecond, stamp.wMilliseconds,
                 (unsigned long)GetCurrentProcessId(),
                 (unsigned long)GetCurrentThreadId(), msg ? msg : "(null)", value);
    if (n < 0) return;
    if ((size_t)n >= sizeof(line)) n = (int)sizeof(line) - 1;

    /* 只有一个日志文件（warp.log）：每个进程第一次写时清空重建，之后追加。
     * 共享读/写是为了让启动器与诊断工具能在游戏运行中随时 tail。 */
    attr = GetFileAttributesA(path);
    f = CreateFileA(path, FILE_APPEND_DATA | FILE_WRITE_DATA,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL,
                    (attr == INVALID_FILE_ATTRIBUTES) ? CREATE_ALWAYS : OPEN_EXISTING,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE)
        return;

    if (g_log_fresh) {
        LARGE_INTEGER zero;
        zero.QuadPart = 0;
        SetFilePointerEx(f, zero, NULL, FILE_BEGIN);
        SetEndOfFile(f);
        g_log_fresh = 0;
        {
            char head[256];
            int m = snprintf(head, sizeof(head),
                             "==== WarpHook host pid=%lu at %04u-%02u-%02u %02u:%02u:%02u "
                             "injected, truncated (whole addon shares this one file) ====\r\n",
                             (unsigned long)GetCurrentProcessId(),
                             stamp.wYear, stamp.wMonth, stamp.wDay,
                             stamp.wHour, stamp.wMinute, stamp.wSecond);
            if (m > 0) {
                if ((size_t)m >= sizeof(head)) m = (int)sizeof(head) - 1;
                WriteFile(f, head, (DWORD)m, &wrote, NULL);
            }
        }
    }

    SetFilePointer(f, 0, NULL, FILE_END);
    WriteFile(f, line, (DWORD)n, &wrote, NULL);
    CloseHandle(f);

    if (g_hdr) {
        lstrcpynA(g_hdr->log_tail, msg, WARP_LOG_LEN);
    }
}

void warp_status(int st, int err)
{
    if (!g_hdr)
        return;
    g_hdr->status = st;
    if (err)
        g_hdr->last_error = err;
}

unsigned int warp_rand(void)
{
    unsigned int x = g_rng;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    g_rng = x;
    return x;
}
