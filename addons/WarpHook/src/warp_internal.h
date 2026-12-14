/* warp_internal.h —— 宿主内部共享的符号表。
 *
 * 拆分前所有东西都在一个 warp_host.c 里，靠 static 藏着；拆成多个翻译
 * 单元之后，这些符号必须彼此可见，于是统一在这里登记一遍。
 * 对外导出面仍然只有 DllMain 一个，这里的东西不出这个 DLL。
 */
#pragma once
#include "warp_layout.h"
#include <string.h>
#include <setjmp.h>

/* ---- 类型 ---- */
typedef struct {
    fn_domain_get                 domain_get;
    fn_domain_get_assemblies      domain_get_assemblies;
    fn_assembly_get_image         assembly_get_image;
    fn_class_from_name            class_from_name;
    fn_class_get_method_from_name class_get_method_from_name;
    fn_string_new                 string_new;
    fn_runtime_invoke             runtime_invoke;
    fn_thread_attach              thread_attach;
    fn_thread_detach              thread_detach;
    fn_object_new                 object_new;
    fn_class_get_type             class_get_type;
    fn_type_get_object            type_get_object;
    fn_array_new                  array_new;
    fn_class_get_parent           class_get_parent;
    fn_gchandle_new               gchandle_new;
    fn_gchandle_free              gchandle_free;
    fn_class_get_methods              class_get_methods;
    fn_method_get_name              method_get_name;
    fn_method_get_param_count              method_get_param_count;
    fn_method_get_param              method_get_param;
    fn_method_get_return_type              method_get_return_type;
    fn_type_get_name              type_get_name;
    fn_free_mem              free_mem;
    fn_class_get_field_from_name  class_get_field_from_name;
    fn_field_static_get_value     field_static_get_value;
    fn_field_get_offset           field_get_offset;
    fn_field_get_name             field_get_name;
    fn_field_get_type             field_get_type;
    fn_field_get_value            field_get_value;
    fn_field_set_value            field_set_value;
    fn_class_get_fields           class_get_fields;
    fn_object_get_class           object_get_class;
    fn_class_get_name             class_get_name;
} WARP_IC;

typedef struct {
    void *target;
    void *original;
    BOOL  installed;
    int   argc;
    /* Native thunk identity is process-lifetime; configuration rows may move. */
    volatile LONG hook_index;  /* 分发链头（配置行号），-1 while disabled */
    int ret_kind;              /* preserve return ABI while logically unbound */
} WARP_SLOT;

/* ---- 全局状态 ---- */
extern HINSTANCE     g_hinst;
/* 运行时重装的安全窗口：重装期间 thunk 直接放行原函数，并等待在途调用
 * 退出后再 DisableHook，避免游戏线程还停在旧分发链/trampoline 里。 */
extern volatile LONG  g_reinstalling;
extern volatile LONG  g_active_calls;
extern HANDLE        g_map;
extern LONG          g_hit_count[WARP_MAX_HOOKS];
extern ULONGLONG     g_last_fire[WARP_MAX_HOOKS];
extern int           g_last_vals[WARP_MAX_HOOKS][WARP_EVENT_SLOTS];
extern unsigned char g_last_valid[WARP_MAX_HOOKS];
extern WARP_HEADER  *g_hdr;
extern WARP_HOOK    *g_warp_hooks;
extern char         *g_texts;
extern char         *g_exports;
extern HANDLE        g_thread;
extern HANDLE        g_stop;
extern WARP_IC       g_ic;
extern const char   *g_export_names[WARP_EXPORT_COUNT];
extern WARP_SLOT     g_slots[WARP_MAX_HOOKS];
/* 分发链：同一个游戏入口只装一次 detour，命中时按这条链表把每个订阅者
 * （配置行）依次问一遍。g_link_next[row] 是同一槽里的下一行，-1 结束。 */
extern int           g_link_next[WARP_MAX_HOOKS];
extern int           g_installed;
extern int           g_ic_ready;
extern int           g_armed;
extern int           g_log_fresh;
extern void         *g_domain;
extern void         *g_popup_mgr_method;
extern void         *g_popup_open_method;
extern void         *g_popup_mgr_cached;
extern unsigned int  g_rng;
extern void         *g_pump_target;
extern void         *g_pump_original;
extern int           g_pump_installed;
extern void *const   g_thunks0[WARP_MAX_HOOKS];
extern void *const   g_thunks1[WARP_MAX_HOOKS];
extern void *const   g_thunks2[WARP_MAX_HOOKS];
extern void *const   g_thunks3[WARP_MAX_HOOKS];
extern void *const   g_thunks4[WARP_MAX_HOOKS];
extern void *const   g_thunks5[WARP_MAX_HOOKS];
extern void *const   g_thunks6[WARP_MAX_HOOKS];
extern void *const   g_thunks7[WARP_MAX_HOOKS];
extern void *const   g_thunks8[WARP_MAX_HOOKS];
extern void *const   g_thunks9[WARP_MAX_HOOKS];

/* ---- 函数 ---- */
void warp_pump_commands(void);
void warp_pump_ticks(void);   /* objects[30]/[31] 共享 tick 槽（battle_snark 淡出） */
void warp_plugin_pump_ticks(void); /* 原生插件通过 WarpPlugin_RegisterTick 注册的回调 */
void warp_log(const char *msg, int value);
void warp_status(int st, int err);
unsigned int warp_rand(void);
int warp_open_map(void);
void *find_export(HMODULE ga, int index);
int warp_bind_exports(void);
int warp_wait_ready(void);
void *warp_find_class(void *domain, const char *name);
void *warp_find_method(void *klass, const char *name, int argc);
void *warp_method_pointer(void *method);
void warp_resolve_popup(void *domain);
int warp_show_popup(const char *utf8);
DWORD WINAPI warp_kill_thread(LPVOID param);
const char *warp_pick_text(int base);
/* v8：命中时该钩子要不要改写第 arg 个参数；返回替换指针，NULL = 不改。 */
void *warp_rewrite_value(int hook_index, int arg_index);
void warp_fire(int hook_index);
int warp_probe_int(const char *klass_name, const char *method_name, void *obj);
/* 分发链的遍历：thunk 里按 slot 走一遍所有订阅者（配置行）。
 * 声明成函数而不是宏，是为了让 thunk 生成器只需要认这两个名字。 */
int warp_slot_row_first(int slot);
int warp_slot_row_next(int slot, int row);
int warp_on_event(int hook_index, void *self, int argc,
                  void *a1, void *a2, void *a3,
                  void *a4, void *a5, void *a6);
void warp_on_event_post(int hook_index, WARP_HOOK *h, void *self, int argc,
                        void *a1, void *a2, void *a3,
                        void *a4, void *a5, void *a6, int ret);
int warp_emits_post(const WARP_HOOK *h);
static inline WARP_HOOK *warp_hook_at(int index)
{
    if (!g_warp_hooks || index < 0 || index >= WARP_MAX_HOOKS)
        return NULL;
    return &g_warp_hooks[index];
}
void *warp_pick_thunk(int index, int argc);
void **warp_objects(void);
void warp_slot_put(int slot, void *obj, int with_handle);
void *warp_slot_get(int slot);
/* v7：命令通道代读要复用钩子那条读链执行器（原来只在 warp_action.c 内部用）。
 * nth=-1 是普通求值，iter_total 只有遍历链才有意义。返回 1 成功 / 0 没读到。 */
int warp_read_chain(const WARP_READ *r, void *self, int argc,
                    void *a1, void *a2, void *a3,
                    void *a4, void *a5, void *a6, int nth, int *out,
                    int *iter_total);
/* v24d：按读链走到最后一步，把 4 字节值写回（只支持普通/deref 步，
 * 容器步直接失败）。返回 1 成功 / 0 越界。 */
int warp_write_chain(const WARP_READ *r, void *self, int argc,
                     void *a1, void *a2, void *a3,
                     void *a4, void *a5, void *a6, int value);
/* 从第 slot 个对象槽出发执行 cmd_read 段里的那条链，结果写 vars[6]（值）
 * 与 vars[7]（遍历链的活跃数）。返回 WARP_CMD_RES_*。 */
int warp_cmd_read(int slot);

/* 带异常保护地调一个 il2cpp 方法（VEH 接管访问违例）。 */
void *warp_safe_invoke(void *method, void *target, void **params, void **exc);

/* 重试装配阶段因「类还没加载」而失败的钩子槽，返回新装上的数量。 */
int warp_retry_hooks(void);
int warp_cmd_make(int argc, int slot, const char *argkinds);
int warp_cmd_call(int argc, int slot, int retkind, int out_slot, const char *argkinds);
int warp_cmd_str(int slot, const char *text);
int warp_cmd_static(const char *text, int out_slot);
int warp_cmd_static_set(const char *text, int value);
int warp_cmd_static_set_int(const char *text, int value);
int warp_cmd_static_set_ref(const char *text, int value_slot);
int warp_cmd_load_field(int slot, int out_slot, const char *text);
int warp_cmd_release(int slot);
int warp_cmd_apply_ui_lang(void);
int warp_cmd_refresh_ui(void);
int warp_cmd_load_textmap(void);
int warp_cmd_apply_data(void);
int warp_cmd_field_offset(const char *text);
int warp_cmd_field_get(int slot, const char *text);
int warp_cmd_field_set(int slot, const char *text);
int warp_cmd_field_set_ref(int slot, const char *text);
int warp_cmd_container_len(int slot);
int warp_cmd_container_get(int slot, int index, int out_slot);
int warp_cmd_dict_get(int slot, int out_slot, const char *key);
int warp_cmd_batch(void);
int warp_cmd_make_array(const char *text);
int warp_cmd_array_set_ref(int slot, const char *text);
int warp_cmd_object_valid(int slot, const char *expected_class);
int warp_cmd_object_class(int slot);
int warp_cmd_safe_field_get(int slot, const char *text);
int warp_cmd_safe_container_len(int slot, const char *expected);
int warp_cmd_safe_container_get(int slot, int index, int out_slot);
int warp_cmd_safe_dict_get(int slot, int out_slot, const char *key);
int warp_cmd_safe_call_ref(int slot, int out_slot, const char *text);
int warp_cmd_run_arena(void);
/* 原生插件 WarpPlugin_RunArena 的内核：执行连续 Arena 记录（必须主线程）。 */
int warp_arena_exec(const uint8_t *data, uint32_t count, uint64_t *handles,
                    int *out_failed);
/* v27：按 textmap.bin 把旧文本替换成目标文本；未命中返回 NULL。 */
void *warp_textmap_lookup(void *il2cpp_string);
int warp_cmd_write_list(int slot, int index, int value);
int warp_cmd_write_int(int slot, int off, int value);
int warp_cmd_list_item(int slot, int index, int out_slot);
int warp_cmd_set_item(int list_slot, int index, int value_slot);
int warp_cmd_list_insert(int list_slot, int index, int value_slot);
int warp_cmd_list_append(int list_slot, int value_slot, const char *export_names);
int warp_kill_game(void);
void __stdcall hk_warp_pump(void *self, void *mi);
void warp_work_start(void);
void warp_work_stop(void);
int warp_install_hooks(void);
void warp_uninstall(void);
unsigned int warp_hook_signature(void);
extern unsigned int g_hook_sig;
DWORD WINAPI warp_thread(LPVOID param);
void warp_start(void);
void warp_stop_cleanup(void);
