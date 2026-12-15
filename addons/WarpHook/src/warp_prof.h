/* warp_prof.h —— WarpHook Arena 解释器分项耗时与失败样本统计
 *
 * 给 warp_arena_exec 及各 op 内部的关键子阶段（对象校验、类/方法/字段解析、
 * 直调、返回值查询等）打点，按固定桶在内存中无锁累计。约每秒由触发打点的
 * 线程汇总输出到 warp.log，便于定位 Arena 每条记录的真实开销来源。
 */
#pragma once

#include <stdint.h>

/* 统计桶编号。1..12 与 Arena op 常量一一对应，可直接用 op 值索引。 */
enum {
    WARP_PROF_OP_UNKNOWN = 0,
    /* 1..12：Arena op（STATIC..COPY） */
    WARP_PROF_TOTAL = 13,          /* 整次 warp_arena_exec 调用耗时 */
    WARP_PROF_RUNS = 14,           /* 调用次数（只计数） */
    WARP_PROF_SUB_BASE = 16,
    WARP_PROF_FIELD_MATCH = 16,    /* FIELD_GET：对象类型校验 */
    WARP_PROF_FIELD_RESOLVE = 17,  /* FIELD_GET：字段缓存/解析 */
    WARP_PROF_FIELD_READ = 18,     /* FIELD_GET：field_get_value 与拷贝 */
    WARP_PROF_CALL_MATCH = 19,     /* CALL_INT：对象类型校验 */
    WARP_PROF_CALL_LOOKUP = 20,    /* CALL_INT：类/方法查找 */
    WARP_PROF_CALL_RAW = 21,       /* CALL_INT：直调 methodPointer */
    WARP_PROF_CALL_RETBOOL = 22,   /* CALL_INT：返回值是否 bool 查询 */
    WARP_PROF_CALL_FALLBACK = 23,  /* CALL_INT：runtime_invoke 回退路径 */
    WARP_PROF_STATIC_CLASS = 24,   /* STATIC：类查找 */
    WARP_PROF_STATIC_FIELD = 25,   /* STATIC：静态字段沿继承链查找 */
    WARP_PROF_CONTAINER_CLASS = 26,/* 容器类 op：object_get_class + 类名 */
    WARP_PROF_CACHE_CLASS_HIT = 27,
    WARP_PROF_CACHE_CLASS_MISS = 28,
    WARP_PROF_CACHE_METHOD_HIT = 29,
    WARP_PROF_CACHE_METHOD_MISS = 30,
    WARP_PROF_CACHE_FIELD_HIT = 31,
    WARP_PROF_CACHE_FIELD_MISS = 32,
    WARP_PROF_OM_PTR = 33,         /* object_matches：对象/类指针可读性校验 */
    WARP_PROF_OM_CHAIN = 34,       /* object_matches：类名与继承链比较 */
    WARP_PROF_PAGE_HIT = 35,       /* 页可读性缓存命中 */
    WARP_PROF_PAGE_MISS = 36,      /* 页可读性缓存未命中（真正调用 VirtualQuery） */
    WARP_PROF_BUCKETS = 37
};

/* 记录一次带耗时的桶事件。
 * Args:
 *     bucket: 统计桶编号。
 *     ticks: QPC 差值，<=0 时只累计计数。
 *     ok: 非 0 表示成功，0 递增该桶失败计数。
 */
void warp_prof_record(int bucket, LONGLONG ticks, int ok);

/* 只向桶累加耗时，不改变计数。
 * Args:
 *     bucket: 统计桶编号。
 *     ticks: QPC 差值。
 */
void warp_prof_add_time(int bucket, LONGLONG ticks);

/* 只递增桶计数（缓存命中/未命中等纯计数统计）。
 * Args:
 *     bucket: 统计桶编号。
 */
void warp_prof_inc(int bucket);

/* 记录一个失败记录的样本文本，按 op + 文本去重累计，最多保留 8 个样本。
 * Args:
 *     op: Arena op 常量值。
 *     text: 记录原始 text 字段（可能为 NULL）。
 */
void warp_prof_fail(int op, const char *text);

/* 距上次输出超过约 1 秒且期间有 Arena 活动时，汇总写入 warp.log 并清零统计。
 */
void warp_prof_flush_if_due(void);
