/* warp_plugin_api.h —— WarpHook 给原生插件 DLL 的稳定 C ABI。
 *
 * 目标：插件把大部分逻辑写进自己的 DLL（随插件目录一起分发 .c/.cpp + .dll），
 * WarpHook 只负责找进程、等 GameAssembly、注入 DLL，并把宿主已经拿到的
 * il2cpp 能力以最少的形式借给插件。插件不再需要自己解析混淆后的导出名。
 *
 * 使用方式：
 *   1. 插件用 warp.plugin.Runtime / Service 注入自己的 DLL；
 *   2. DLL 内 GetModuleHandleW(L"WarpHost_<ver>.dll") 拿宿主模块；
 *   3. GetProcAddress(host, "WarpPlugin_MethodPointer") 等导出；
 *   4. 需要每帧回调时调用 WarpPlugin_RegisterTick，卸载时反注册。
 *
 * ABI 版本随 WarpHook 主版本变化；插件应在启动时调用
 * WarpPlugin_ApiVersion()，不等于 WARP_PLUGIN_API_VERSION 就降级/报错。
 *
 * 注意：所有函数都只应在游戏进程内、最好在游戏主线程调用。MethodPointer
 * 和 RegisterTick 可以跨线程调用，但回调本身由宿主在游戏主线程执行。
 */
#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define WARP_PLUGIN_API_VERSION 1

/* 构建宿主时定义 WARP_PLUGIN_BUILD，导出；插件侧保持默认 dllimport。 */
#if defined(WARP_PLUGIN_BUILD)
#define WARP_PLUGIN_API __declspec(dllexport)
#else
#define WARP_PLUGIN_API __declspec(dllimport)
#endif

/* 宿主 DLL 的导出名（GetProcAddress 用）。 */
#define WARP_PLUGIN_EXPORT_API_VERSION   "WarpPlugin_ApiVersion"
#define WARP_PLUGIN_EXPORT_HOST_READY    "WarpPlugin_HostReady"
#define WARP_PLUGIN_EXPORT_METHOD_PTR    "WarpPlugin_MethodPointer"
#define WARP_PLUGIN_EXPORT_REGISTER_TICK "WarpPlugin_RegisterTick"
#define WARP_PLUGIN_EXPORT_UNREGISTER_TICK "WarpPlugin_UnregisterTick"
#define WARP_PLUGIN_EXPORT_RUN_ARENA     "WarpPlugin_RunArena"
#define WARP_PLUGIN_EXPORT_READ_ATTACH   "WarpPlugin_ReadArenaAttach"
#define WARP_PLUGIN_EXPORT_READ_DETACH   "WarpPlugin_ReadArenaDetach"
#define WARP_PLUGIN_EXPORT_RUN_ARENA_READ "WarpPlugin_RunArenaRead"

/* 每帧回调类型。回调在游戏主线程、WarpHook 的命令泵之后执行；
 * 不要在回调里做阻塞 I/O 或长时间计算。返回 void。 */
typedef void (*WarpPluginTickFn)(void);

/* 返回宿主实现的 ABI 版本；插件应和 WARP_PLUGIN_API_VERSION 比较。 */
WARP_PLUGIN_API int WarpPlugin_ApiVersion(void);

/* 宿主是否已经完成 il2cpp 导出绑定（g_domain 可用）。0 = 还没准备好。 */
WARP_PLUGIN_API int WarpPlugin_HostReady(void);

/* 按「类名 + 方法名 + 参数个数（不含 this）」取方法入口地址。
 *
 * 类名支持 `命名空间.类名`、嵌套类（`外层类.嵌套类`）和短名；方法查找会沿
 * 基类链向上找。找不到返回 NULL。返回的是可直接交给 MinHook 的
 * methodPointer，不是 MethodInfo*。
 *
 * 例：
 *   void *target = WarpPlugin_MethodPointer(
 *       "SinManager.AutoTargetManager", "SelectByWinRate", 0);
 */
WARP_PLUGIN_API void *WarpPlugin_MethodPointer(
    const char *klass, const char *method, int argc);

/* 注册/反注册每帧回调。返回槽位号（>=0）或 -1（失败/已满）。
 * 同一个函数重复注册只保留一份。插件卸载前必须调用 UnregisterTick，
 * 否则 DLL 被 FreeLibrary 后宿主仍会跳到已卸载的代码。 */
WARP_PLUGIN_API int WarpPlugin_RegisterTick(WarpPluginTickFn fn);
WARP_PLUGIN_API int WarpPlugin_UnregisterTick(WarpPluginTickFn fn);

/* ---------------- 本地句柄 Arena（通用对象读写原语） ---------------- */

#define WARP_PLUGIN_ARENA_HANDLES 64

/* 与 WarpHook 的 WARP_ARENA_REC 完全一致（268 字节）。op 取值见
 * WARP_PLUGIN_ARENA_*；a/b/c/d 与 text 的语义和 Arena 命令一致。 */
#pragma pack(push, 1)
typedef struct WarpPluginArenaRec {
    uint16_t op;
    uint16_t flags;
    uint32_t a, b, c, d;
    char text[248];
} WarpPluginArenaRec;
#pragma pack(pop)

#define WARP_PLUGIN_ARENA_STATIC         1
#define WARP_PLUGIN_ARENA_FIELD_GET      2
#define WARP_PLUGIN_ARENA_CONTAINER_LEN  3
#define WARP_PLUGIN_ARENA_CONTAINER_GET  4
#define WARP_PLUGIN_ARENA_DICT_GET       5
#define WARP_PLUGIN_ARENA_CALL_REF       6
#define WARP_PLUGIN_ARENA_OBJECT_VALID   7
#define WARP_PLUGIN_ARENA_LOAD_OFFSET    8
#define WARP_PLUGIN_ARENA_CALL_INT       9
#define WARP_PLUGIN_ARENA_DICT_ITER     10
#define WARP_PLUGIN_ARENA_INVOKE        11
#define WARP_PLUGIN_ARENA_COPY          12

/* 在游戏主线程同步执行一串 Arena 记录。
 *
 * - recs 指向 count 个连续的 WarpPluginArenaRec；
 * - handles 是 64 个 uint64 的本地句柄表，调用方决定初值（通常全 0），
 *   执行完由宿主写回；跨记录只通过这张表传对象/中间值；
 * - failed 返回执行失败（任一记录 ok=0）的条数，可为 NULL。
 *
 * 返回 0 表示整条命令执行完；非 0 表示参数错误/宿主尚未就绪。
 * 必须从 WarpPlugin_RegisterTick 的回调里调用（即游戏主线程）；从其他线程
 * 调用会直接返回错误，避免在非主线程碰托管对象。 */
WARP_PLUGIN_API int WarpPlugin_RunArena(
    const WarpPluginArenaRec *recs, int count, uint64_t *handles, int *failed);

/* ---------------- 后台只读 Arena（原生插件线程） ----------------
 *
 * 快照读取通常有上千次字段/方法访问，放在游戏主线程会让渲染卡住。
 * 这三条导出允许插件在自己的工作线程里执行**只读** Arena：
 *
 *   WarpPlugin_ReadArenaAttach();          // 工作线程进入 il2cpp
 *   WarpPlugin_RunArenaRead(recs,...);     // 只读记录
 *   WarpPlugin_ReadArenaDetach();          // 线程退出 il2cpp
 *
 * 只允许契约里的读操作（字段读取、容器/字典读取、无副作用 getter）。
 * 写回/UI 同步仍必须走主线程的 WarpPlugin_RunArena。 */
WARP_PLUGIN_API int WarpPlugin_ReadArenaAttach(void);
WARP_PLUGIN_API void WarpPlugin_ReadArenaDetach(void);
WARP_PLUGIN_API int WarpPlugin_RunArenaRead(
    const WarpPluginArenaRec *recs, int count, uint64_t *handles, int *failed);

/* 可选的导出集合，方便插件一次性保存函数指针。宿主不直接导出这个结构；
 * 插件按上面的导出名 GetProcAddress 后自行填充。 */
typedef struct WarpPluginApi {
    int version;
    int (*api_version)(void);
    int (*host_ready)(void);
    void *(*method_pointer)(const char *klass, const char *method, int argc);
    int (*register_tick)(WarpPluginTickFn fn);
    int (*unregister_tick)(WarpPluginTickFn fn);
    int (*run_arena)(const WarpPluginArenaRec *recs, int count,
                     uint64_t *handles, int *failed);
    int (*read_attach)(void);
    void (*read_detach)(void);
    int (*run_arena_read)(const WarpPluginArenaRec *recs, int count,
                          uint64_t *handles, int *failed);
} WarpPluginApi;

#ifdef __cplusplus
} /* extern "C" */
#endif

