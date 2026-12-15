/* warp_prof.c —— WarpHook Arena 解释器分项耗时统计实现
 *
 * 所有桶用 Interlocked 累计，允许多线程（主线程 Arena / 后台只读 Arena）
 * 同时打点。汇总输出在任意调用 warp_prof_flush_if_due 的线程上执行，
 * 用 s_flushing 保证同一时刻只有一个线程输出。输出后清零，周期约 1 秒。
 */
#include "warp_internal.h"
#include "warp_prof.h"
#include <stdio.h>
#include <stdarg.h>

typedef struct {
    volatile LONG64 qpc;   /* 累计 QPC ticks */
    volatile LONG count;   /* 事件次数 */
    volatile LONG fail;    /* 失败次数 */
} WarpProfSlot;

static WarpProfSlot s_slots[WARP_PROF_BUCKETS];

typedef struct {
    int op;
    volatile LONG count;
    char text[144];
} WarpProfFail;

#define WARP_PROF_FAIL_SLOTS 8
static WarpProfFail s_fails[WARP_PROF_FAIL_SLOTS];
static SRWLOCK s_fail_lock = SRWLOCK_INIT;

static volatile LONG s_flushing;
static LONGLONG s_last_flush_qpc;
static volatile LONG64 s_freq;

/* 取 QPC 频率，首次调用时查询并缓存。
 * Returns:
 *     QPC 每秒计数；查询失败返回 0。
 */
static LONGLONG warp_prof_freq(void)
{
    LONGLONG f = s_freq;
    if (!f) {
        LARGE_INTEGER li;
        if (QueryPerformanceFrequency(&li) && li.QuadPart > 0) {
            f = li.QuadPart;
            s_freq = f;
        }
    }
    return f;
}

void warp_prof_record(int bucket, LONGLONG ticks, int ok)
{
    if (bucket < 0 || bucket >= WARP_PROF_BUCKETS)
        return;
    if (ticks > 0)
        InterlockedExchangeAdd64(&s_slots[bucket].qpc, ticks);
    InterlockedIncrement(&s_slots[bucket].count);
    if (!ok)
        InterlockedIncrement(&s_slots[bucket].fail);
}

void warp_prof_add_time(int bucket, LONGLONG ticks)
{
    if (bucket < 0 || bucket >= WARP_PROF_BUCKETS || ticks <= 0)
        return;
    InterlockedExchangeAdd64(&s_slots[bucket].qpc, ticks);
}

void warp_prof_inc(int bucket)
{
    if (bucket < 0 || bucket >= WARP_PROF_BUCKETS)
        return;
    InterlockedIncrement(&s_slots[bucket].count);
}

void warp_prof_fail(int op, const char *text)
{
    int i, empty = -1;

    if (!text)
        text = "";
    AcquireSRWLockExclusive(&s_fail_lock);
    for (i = 0; i < WARP_PROF_FAIL_SLOTS; i++) {
        if (s_fails[i].count > 0 && s_fails[i].op == op &&
            strcmp(s_fails[i].text, text) == 0) {
            InterlockedIncrement(&s_fails[i].count);
            ReleaseSRWLockExclusive(&s_fail_lock);
            return;
        }
        if (s_fails[i].count == 0 && empty < 0)
            empty = i;
    }
    if (empty >= 0) {
        s_fails[empty].op = op;
        lstrcpynA(s_fails[empty].text, text,
                  (int)sizeof(s_fails[empty].text));
        InterlockedExchange(&s_fails[empty].count, 1);
    }
    ReleaseSRWLockExclusive(&s_fail_lock);
}

/* 追加格式化文本到日志缓冲，空间不足时截断并返回 0。
 * Args:
 *     buf: 目标缓冲。
 *     cap: 缓冲总大小。
 *     len: 当前已写长度（输入输出）。
 *     fmt: printf 风格格式串。
 * Returns:
 *     1 表示完整写入，0 表示被截断或失败。
 */
static int prof_append(char *buf, size_t cap, size_t *len,
                       const char *fmt, ...)
{
    va_list ap;
    int n;

    if (*len >= cap)
        return 0;
    va_start(ap, fmt);
    n = vsnprintf(buf + *len, cap - *len, fmt, ap);
    va_end(ap);
    if (n < 0)
        return 0;
    if ((size_t)n >= cap - *len) {
        *len = cap - 1;
        return 0;
    }
    *len += (size_t)n;
    return 1;
}

static const char *const s_op_names[13] = {
    "?", "STATIC", "FIELD_GET", "CONT_LEN", "CONT_GET", "DICT_GET",
    "CALL_REF", "OBJ_VALID", "LOAD_OFF", "CALL_INT", "DICT_ITER",
    "INVOKE", "COPY"
};

static double prof_ms(LONGLONG ticks, LONGLONG freq)
{
    return (double)ticks * 1000.0 / (double)freq;
}

void warp_prof_flush_if_due(void)
{
    LARGE_INTEGER now;
    LONGLONG freq;
    char buf[420];
    size_t len;
    int i;
    WarpProfFail copied[WARP_PROF_FAIL_SLOTS];

    freq = warp_prof_freq();
    if (!freq)
        return;
    QueryPerformanceCounter(&now);
    if (!s_last_flush_qpc) {
        s_last_flush_qpc = now.QuadPart;
        return;
    }
    if (now.QuadPart - s_last_flush_qpc < freq)
        return;
    if (InterlockedCompareExchange(&s_flushing, 1, 0) != 0)
        return;
    if (s_slots[WARP_PROF_RUNS].count <= 0) {
        s_last_flush_qpc = now.QuadPart;
        s_flushing = 0;
        return;
    }
    s_last_flush_qpc = now.QuadPart;

    /* 1. 各 Arena op 的耗时/次数/失败数 */
    len = 0;
    prof_append(buf, sizeof(buf), &len, "arena prof op(ms/cnt/fail):");
    for (i = 1; i <= 12; i++) {
        if (!s_slots[i].count)
            continue;
        prof_append(buf, sizeof(buf), &len,
                    " %s=%.1f/%ld/%ld", s_op_names[i],
                    prof_ms(s_slots[i].qpc, freq),
                    (long)s_slots[i].count, (long)s_slots[i].fail);
    }
    buf[len < sizeof(buf) ? len : sizeof(buf) - 1] = '\0';
    warp_log(buf, (int)s_slots[WARP_PROF_RUNS].count);

    /* 2. 关键子阶段耗时/次数 */
    len = 0;
    prof_append(buf, sizeof(buf), &len, "arena prof sub(ms/cnt):");
    prof_append(buf, sizeof(buf), &len, " f_match=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_FIELD_MATCH].qpc, freq),
                (long)s_slots[WARP_PROF_FIELD_MATCH].count);
    prof_append(buf, sizeof(buf), &len, " f_resolve=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_FIELD_RESOLVE].qpc, freq),
                (long)s_slots[WARP_PROF_FIELD_RESOLVE].count);
    prof_append(buf, sizeof(buf), &len, " f_read=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_FIELD_READ].qpc, freq),
                (long)s_slots[WARP_PROF_FIELD_READ].count);
    prof_append(buf, sizeof(buf), &len, " c_match=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_CALL_MATCH].qpc, freq),
                (long)s_slots[WARP_PROF_CALL_MATCH].count);
    prof_append(buf, sizeof(buf), &len, " c_lookup=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_CALL_LOOKUP].qpc, freq),
                (long)s_slots[WARP_PROF_CALL_LOOKUP].count);
    prof_append(buf, sizeof(buf), &len, " c_raw=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_CALL_RAW].qpc, freq),
                (long)s_slots[WARP_PROF_CALL_RAW].count);
    prof_append(buf, sizeof(buf), &len, " c_retbool=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_CALL_RETBOOL].qpc, freq),
                (long)s_slots[WARP_PROF_CALL_RETBOOL].count);
    prof_append(buf, sizeof(buf), &len, " c_fallback=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_CALL_FALLBACK].qpc, freq),
                (long)s_slots[WARP_PROF_CALL_FALLBACK].count);
    prof_append(buf, sizeof(buf), &len, " s_class=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_STATIC_CLASS].qpc, freq),
                (long)s_slots[WARP_PROF_STATIC_CLASS].count);
    prof_append(buf, sizeof(buf), &len, " s_field=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_STATIC_FIELD].qpc, freq),
                (long)s_slots[WARP_PROF_STATIC_FIELD].count);
    prof_append(buf, sizeof(buf), &len, " cont_cls=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_CONTAINER_CLASS].qpc, freq),
                (long)s_slots[WARP_PROF_CONTAINER_CLASS].count);
    prof_append(buf, sizeof(buf), &len, " om_ptr=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_OM_PTR].qpc, freq),
                (long)s_slots[WARP_PROF_OM_PTR].count);
    prof_append(buf, sizeof(buf), &len, " om_chain=%.1f/%ld",
                prof_ms(s_slots[WARP_PROF_OM_CHAIN].qpc, freq),
                (long)s_slots[WARP_PROF_OM_CHAIN].count);
    buf[len < sizeof(buf) ? len : sizeof(buf) - 1] = '\0';
    warp_log(buf, 0);

    /* 3. 缓存命中/未命中与总耗时 */
    len = 0;
    prof_append(buf, sizeof(buf), &len,
                "arena prof cache hit/miss: class=%ld/%ld method=%ld/%ld "
                "field=%ld/%ld page=%ld/%ld | total=%.1fms runs=%ld",
                (long)s_slots[WARP_PROF_CACHE_CLASS_HIT].count,
                (long)s_slots[WARP_PROF_CACHE_CLASS_MISS].count,
                (long)s_slots[WARP_PROF_CACHE_METHOD_HIT].count,
                (long)s_slots[WARP_PROF_CACHE_METHOD_MISS].count,
                (long)s_slots[WARP_PROF_CACHE_FIELD_HIT].count,
                (long)s_slots[WARP_PROF_CACHE_FIELD_MISS].count,
                (long)s_slots[WARP_PROF_PAGE_HIT].count,
                (long)s_slots[WARP_PROF_PAGE_MISS].count,
                prof_ms(s_slots[WARP_PROF_TOTAL].qpc, freq),
                (long)s_slots[WARP_PROF_RUNS].count);
    buf[len < sizeof(buf) ? len : sizeof(buf) - 1] = '\0';
    warp_log(buf, 0);

    /* 4. 失败样本：先在锁内复制并清空，再在锁外输出 */
    AcquireSRWLockExclusive(&s_fail_lock);
    for (i = 0; i < WARP_PROF_FAIL_SLOTS; i++) {
        copied[i] = s_fails[i];
        copied[i].count = s_fails[i].count;
        s_fails[i].count = 0;
        s_fails[i].op = 0;
    }
    ReleaseSRWLockExclusive(&s_fail_lock);
    for (i = 0; i < WARP_PROF_FAIL_SLOTS; i++) {
        if (copied[i].count <= 0)
            continue;
        len = 0;
        prof_append(buf, sizeof(buf), &len,
                    "arena prof fail op=%s n=%ld text=%.140s",
                    copied[i].op >= 1 && copied[i].op <= 12
                        ? s_op_names[copied[i].op] : "?",
                    (long)copied[i].count, copied[i].text);
        buf[len < sizeof(buf) ? len : sizeof(buf) - 1] = '\0';
        warp_log(buf, copied[i].op);
    }

    /* 5. 清零所有桶，开始下一周期 */
    for (i = 0; i < WARP_PROF_BUCKETS; i++) {
        InterlockedExchange64(&s_slots[i].qpc, 0);
        InterlockedExchange(&s_slots[i].count, 0);
        InterlockedExchange(&s_slots[i].fail, 0);
    }
    s_flushing = 0;
}
