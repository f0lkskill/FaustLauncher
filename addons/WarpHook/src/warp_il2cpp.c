/* warp_il2cpp.c —— 导出名绑定：找函数地址、填接口表
 *
 * 由 warp_host.c 拆分而来（原第 341-415 行）。
 */
#include "warp_internal.h"
#include "warp_prof.h"

/* 嵌套类型查找（见 warp_find_class）：在文件前部声明，绑定处可直接赋值。 */
typedef uint32_t (*fn_image_get_class_count)(void *image);
typedef void *(*fn_image_get_class)(void *image, uint32_t index);
static fn_image_get_class_count g_image_get_class_count;
static fn_image_get_class g_image_get_class;

/* ------------------------------------------------------------------ */
/* 导出名绑定                                                          */
/* ------------------------------------------------------------------ */

void *find_export(HMODULE ga, int index)
{
    const char *canonical;
    const char *mapped;
    void *addr;

    if (index < 0 || index >= WARP_EXPORT_COUNT)
        return NULL;
    canonical = g_export_names[index];

    /* 共享内存里那一列是 Python 算好的「混淆名」，可能为空 */
    mapped = g_exports ? (g_exports + index * WARP_NAME_MAX) : NULL;
    if (mapped && mapped[0]) {
        addr = (void *)GetProcAddress(ga, mapped);
        if (addr)
            return addr;
    }
    /* 兜底：有些版本的导出名没被混淆，直接按原名找 */
    addr = (void *)GetProcAddress(ga, canonical);
    if (addr)
        return addr;
    return NULL;
}

int warp_bind_exports(void)
{
    HMODULE ga;
    int i;
    int got = 0;

    if (g_ic_ready)
        return 1;

    ga = GetModuleHandleW(L"GameAssembly.dll");
    if (!ga)
        return 0;

    g_ic.domain_get                 = (fn_domain_get)find_export(ga, 0);
    g_ic.domain_get_assemblies      = (fn_domain_get_assemblies)find_export(ga, 1);
    g_ic.assembly_get_image         = (fn_assembly_get_image)find_export(ga, 2);
    g_ic.class_from_name            = (fn_class_from_name)find_export(ga, 3);
    g_ic.class_get_method_from_name = (fn_class_get_method_from_name)find_export(ga, 4);
    g_ic.string_new                 = (fn_string_new)find_export(ga, 5);
    g_ic.runtime_invoke             = (fn_runtime_invoke)find_export(ga, 6);
    g_ic.thread_attach              = (fn_thread_attach)find_export(ga, 7);
    /* Optional appended slot: keep every existing protocol offset unchanged. */
    {
        const char *name = g_hdr ? (const char *)g_hdr + WARP_THREAD_EXPORT_OFFSET : NULL;
        g_ic.thread_detach = name && name[0] ?
            (fn_thread_detach)GetProcAddress(ga, name) : NULL;
        if (!g_ic.thread_detach)
            g_ic.thread_detach = (fn_thread_detach)GetProcAddress(ga, "il2cpp_thread_detach");
    }
    g_ic.object_new                 = (fn_object_new)find_export(ga, 8);
    g_ic.class_get_type             = (fn_class_get_type)find_export(ga, 9);
    g_ic.type_get_object            = (fn_type_get_object)find_export(ga, 10);
    g_ic.array_new                  = (fn_array_new)find_export(ga, 11);
    g_ic.class_get_parent           = (fn_class_get_parent)find_export(ga, 12);
    /* gchandle 两个是对象构造（P6）用的：构造出来的对象挂强句柄防 GC 收走。
     * 缺了不致命 —— make/str 退化为裸指针落槽（对象可能在用之前被回收），
     * 所以不进「前 5 个」那种命脉检查。 */
    g_ic.gchandle_new               = (fn_gchandle_new)find_export(ga, 13);
    g_ic.gchandle_free              = (fn_gchandle_free)find_export(ga, 14);
    /* v10：重载区分。缺了不致命（退回按名字+个数找），但 call 就会失去
     * 「按类型选重载」的保护 —— 别用它在同名不同参的方法上赌运气。 */
    g_ic.class_get_methods          = (fn_class_get_methods)find_export(ga, 15);
    g_ic.method_get_name            = (fn_method_get_name)find_export(ga, 16);
    g_ic.method_get_param_count     = (fn_method_get_param_count)find_export(ga, 17);
    g_ic.method_get_param           = (fn_method_get_param)find_export(ga, 18);
    g_ic.method_get_return_type     = (fn_method_get_return_type)find_export(ga, 19);
    g_ic.type_get_name              = (fn_type_get_name)find_export(ga, 20);
    g_ic.free_mem                   = (fn_free_mem)find_export(ga, 21);
    /* v0.9.24b：静态字段读。缺了不致命（只有 static_get 命令会拒绝工作）。 */
    g_ic.class_get_field_from_name  = (fn_class_get_field_from_name)find_export(ga, 22);
    g_ic.field_static_get_value     = (fn_field_static_get_value)find_export(ga, 23);
    /* v28：通用实例字段解析 */
    g_ic.field_get_offset           = (fn_field_get_offset)find_export(ga, 24);
    g_ic.field_get_name             = (fn_field_get_name)find_export(ga, 25);
    g_ic.field_get_type             = (fn_field_get_type)find_export(ga, 26);
    g_ic.field_get_value            = (fn_field_get_value)find_export(ga, 27);
    g_ic.field_set_value            = (fn_field_set_value)find_export(ga, 28);
    g_ic.class_get_fields           = (fn_class_get_fields)find_export(ga, 29);
    g_ic.object_get_class           = (fn_object_get_class)find_export(ga, 30);
    g_ic.class_get_name             = (fn_class_get_name)find_export(ga, 31);

    /* 短名兜底（可选，按导出名直接取，不进共享内存布局）。
     * 取不到时 warp_find_nested_class 自动退化为不支持嵌套类。 */
    g_image_get_class_count = (fn_image_get_class_count)
        GetProcAddress(ga, "il2cpp_image_get_class_count");
    g_image_get_class = (fn_image_get_class)
        GetProcAddress(ga, "il2cpp_image_get_class");

    for (i = 0; i < WARP_EXPORT_COUNT; i++) {
        void *p = find_export(ga, i);
        if (p)
            got++;
    }

    /* 前 5 个是元数据查询的命脉，缺一个就没法干活 */
    if (!g_ic.domain_get || !g_ic.domain_get_assemblies ||
        !g_ic.assembly_get_image || !g_ic.class_from_name ||
        !g_ic.class_get_method_from_name) {
        warp_status(WARP_ST_ERROR, WARP_ERR_NO_IL2CPP);
        warp_log("bind exports failed", got);
        return 0;
    }

    g_ic_ready = 1;
    /* 前面几轮可能失败过（初始化早期导出表还是空的），这里成功就把
     * 那条残留错误清掉 —— 否则状态行会一直挂着「取不到 il2cpp 接口」，
     * 明明已经能用，看日志的人会以为坏了。 */
    if (g_hdr && g_hdr->last_error == WARP_ERR_NO_IL2CPP)
        g_hdr->last_error = 0;
    warp_log("bind exports ok", got);
    return 1;
}


/* warp_il2cpp.c —— 类与方法查询
 *
 * 由 warp_host.c 拆分而来（原第 476-550 行）。
 */
#include "warp_internal.h"

/* ------------------------------------------------------------------ */
/* 类与方法查询                                                        */
/* ------------------------------------------------------------------ */

/* 嵌套类/短名兜底：il2cpp_class_get_nested_types 是迭代器接口，签名容易用错，
 * 这里改用稳定的 image 枚举（image_get_class_count + image_get_class），
 * 按短名匹配且要求全局唯一，避免撞名。 */
typedef uint32_t (*fn_image_get_class_count)(void *image);
typedef void *(*fn_image_get_class)(void *image, uint32_t index);
static fn_image_get_class_count g_image_get_class_count;
static fn_image_get_class g_image_get_class;

static void *warp_find_class_by_leaf(void *domain, const char *leaf)
{
    size_t asm_count = 0;
    size_t i;
    void **asm_list;
    void *found = NULL;

    if (!leaf || !leaf[0] || !g_image_get_class_count ||
        !g_image_get_class || !g_ic.domain_get_assemblies ||
        !g_ic.assembly_get_image || !g_ic.class_get_name)
        return NULL;
    asm_list = g_ic.domain_get_assemblies(domain, &asm_count);
    if (!asm_list)
        return NULL;
    for (i = 0; i < asm_count; i++) {
        void *image = g_ic.assembly_get_image(asm_list[i]);
        uint32_t j, class_count;
        if (!image)
            continue;
        class_count = g_image_get_class_count(image);
        for (j = 0; j < class_count; j++) {
            void *klass = g_image_get_class(image, j);
            const char *name = klass ? g_ic.class_get_name(klass) : NULL;
            if (!name || strcmp(name, leaf) != 0)
                continue;
            if (found && found != klass)
                return NULL;  /* 短名撞名：宁可不解析，也不要挂错类 */
            found = klass;
        }
    }
    return found;
}

static void *warp_find_nested_class(void *domain, const char *name)
{
    const char *dot = strrchr(name, '.');
    return warp_find_class_by_leaf(domain, dot && dot[1] ? dot + 1 : name);
}

static void *warp_find_class_uncached(void *domain, const char *name)
{
    size_t count = 0;
    void **asm_list;
    size_t i;
    char ns_buf[64];
    const char *dot;
    const char *type_name;
    if (!name || !name[0])
        return NULL;

    /* 名字里带点就是「命名空间.类名」——按**最后一个**点分割：
     * 命名空间自身可以带点（LimbusCompany.RailwayDungeon.HistoryLibs），
     * 类名永远是末段。v0.9.2 之前按第一个点分，多级命名空间全灭。 */
    dot = strrchr(name, '.');
    if (dot && (size_t)(dot - name) < sizeof(ns_buf)) {
        memcpy(ns_buf, name, (size_t)(dot - name));
        ns_buf[dot - name] = '\0';
        type_name = dot + 1;
    } else {
        ns_buf[0] = '\0';
        type_name = name;
    }

    asm_list = g_ic.domain_get_assemblies(domain, &count);
    if (!asm_list)
        return NULL;

    /* 第一遍：ns + 短名精确查（标准路径）。 */
    for (i = 0; i < count; i++) {
        void *image = g_ic.assembly_get_image(asm_list[i]);
        void *klass;
        if (!image)
            continue;
        if (ns_buf[0]) {
            klass = g_ic.class_from_name(image, ns_buf, type_name);
            if (klass)
                return klass;
            continue;
        }
        klass = g_ic.class_from_name(image, "", type_name);
        if (klass)
            return klass;
        klass = g_ic.class_from_name(image, "System", type_name);
        if (klass)
            return klass;
    }
    if (!ns_buf[0])
        goto not_found;

    /* 第二遍兜底：只按短名扫全图（ns=""）。真机 v0.9.3 实证铁路三类
     * （LimbusCompany.RailwayDungeon.*）精确 ns 查询全灭而短名类能找到
     * —— 有些版本的 metadata 里 ns 字符串和 C# 逻辑命名空间对不上，
     * 短名至少能把类捞回来。短名撞名概率低，先到先得。 */
    for (i = 0; i < count; i++) {
        void *image = g_ic.assembly_get_image(asm_list[i]);
        void *klass;
        if (!image)
            continue;
        klass = g_ic.class_from_name(image, "", type_name);
        if (klass)
            return klass;
    }

not_found:
    return warp_find_nested_class(domain, name);
}

/* 类名解析缓存：Arena 每条 FIELD_GET/INVOKE 都会按名字找类，不缓存时
 * 每次都要扫全程序集。缓存只保存成功结果，类没加载时下次仍会重试。 */
typedef struct {
    void *domain;
    void *klass;
    char name[160];
} WarpClassCache;

static SRWLOCK s_class_cache_lock = SRWLOCK_INIT;
static WarpClassCache s_class_cache[128];
static volatile LONG s_class_cache_next;

void *warp_find_class(void *domain, const char *name)
{
    int i;
    int slot;

    if (!domain || !name || !*name)
        return warp_find_class_uncached(domain, name);
    AcquireSRWLockShared(&s_class_cache_lock);
    for (i = 0; i < 128; i++) {
        WarpClassCache *entry = &s_class_cache[i];
        if (entry->klass && entry->domain == domain &&
            strcmp(entry->name, name) == 0) {
            void *klass = entry->klass;
            ReleaseSRWLockShared(&s_class_cache_lock);
            warp_prof_inc(WARP_PROF_CACHE_CLASS_HIT);
            return klass;
        }
    }
    ReleaseSRWLockShared(&s_class_cache_lock);
    warp_prof_inc(WARP_PROF_CACHE_CLASS_MISS);
    {
        void *klass = warp_find_class_uncached(domain, name);
        if (klass) {
            slot = (int)(InterlockedIncrement(&s_class_cache_next) - 1) & 127;
            AcquireSRWLockExclusive(&s_class_cache_lock);
            s_class_cache[slot].domain = domain;
            s_class_cache[slot].klass = klass;
            lstrcpynA(s_class_cache[slot].name, name,
                      (int)sizeof(s_class_cache[slot].name));
            ReleaseSRWLockExclusive(&s_class_cache_lock);
        }
        return klass;
    }
}

/* 沿继承链找方法：class_get_method_from_name 只查本类 */
static void *warp_find_method_uncached(void *klass, const char *name, int argc)
{
    void *cur = klass;
    int depth = 0;

    while (cur && depth < 32) {
        void *m = g_ic.class_get_method_from_name(cur, name, argc);
        if (m)
            return m;
        if (!g_ic.class_get_parent)
            break;
        cur = g_ic.class_get_parent(cur);
        depth++;
    }
    return NULL;
}

typedef struct {
    void *klass;
    void *method;
    int argc;
    char name[120];
} WarpMethodCache;

static SRWLOCK s_method_cache_lock = SRWLOCK_INIT;
static WarpMethodCache s_method_cache[128];
static volatile LONG s_method_cache_next;

void *warp_find_method(void *klass, const char *name, int argc)
{
    int i;
    int slot;

    if (!klass || !name || !*name || argc < 0)
        return warp_find_method_uncached(klass, name, argc);
    AcquireSRWLockShared(&s_method_cache_lock);
    for (i = 0; i < 128; i++) {
        WarpMethodCache *entry = &s_method_cache[i];
        if (entry->method && entry->klass == klass && entry->argc == argc &&
            strcmp(entry->name, name) == 0) {
            void *method = entry->method;
            ReleaseSRWLockShared(&s_method_cache_lock);
            warp_prof_inc(WARP_PROF_CACHE_METHOD_HIT);
            return method;
        }
    }
    ReleaseSRWLockShared(&s_method_cache_lock);
    warp_prof_inc(WARP_PROF_CACHE_METHOD_MISS);
    {
        void *method = warp_find_method_uncached(klass, name, argc);
        if (method) {
            slot = (int)(InterlockedIncrement(&s_method_cache_next) - 1) & 127;
            AcquireSRWLockExclusive(&s_method_cache_lock);
            s_method_cache[slot].klass = klass;
            s_method_cache[slot].method = method;
            s_method_cache[slot].argc = argc;
            lstrcpynA(s_method_cache[slot].name, name,
                      (int)sizeof(s_method_cache[slot].name));
            ReleaseSRWLockExclusive(&s_method_cache_lock);
        }
        return method;
    }
}

void *warp_method_pointer(void *method)
{
    return method ? *(void **)method : NULL;
}

