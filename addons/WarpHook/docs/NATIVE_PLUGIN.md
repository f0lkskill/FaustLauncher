# 原生插件 DLL 契约（WarpHook 1.0.23 / API v1）

WarpHook 的定位不变：只做注入、il2cpp 解析和主线程调度。插件把大部分逻辑
放进自己的 DLL，随插件目录分发 `*.c/*.cpp + *.dll`（参考 BattleSnark、
DamageMultiplier 的打包方式）。

## 1. 插件侧必需内容

```
addons/YourAddon/
  addon_info.json
  scr.py            # 只负责设置、面板、注入托管
  your_addon.dll    # 发布产物
  native/           # C/C++ 源码（必须随包分发）
    main.cpp
    ...
    build_native.ps1
```

`scr.py` 用 `warp.plugin.Runtime` / `Service` 注入 DLL：

```python
PLUGIN = _W.plugin.Runtime(
    addon_name=ADDON_NAME,
    map_name=r"Local\YourAddon_Plugin",
    struct_cls=YourConfig,      # 共享内存配置结构体
    magic=YOUR_MAGIC,
    dll_name="your_addon.dll",
    exports=IL2CPP_EXPORTS,     # 可选：需要自己解析 il2cpp 时
    apply=_apply,
    read=_read,
)
```

## 2. 宿主导出的 C ABI

DLL 内先拿到宿主模块，再按名字取函数：

```cpp
HMODULE host = GetModuleHandleW(L"WarpHost_1.0.23.dll"); // 或枚举已加载模块
auto api_version = (int (*)(void))
    GetProcAddress(host, WARP_PLUGIN_EXPORT_API_VERSION);
auto method_ptr = (void *(*)(const char *, const char *, int))
    GetProcAddress(host, WARP_PLUGIN_EXPORT_METHOD_PTR);
auto register_tick = (int (*)(WarpPluginTickFn))
    GetProcAddress(host, WARP_PLUGIN_EXPORT_REGISTER_TICK);
```

| 导出 | 作用 |
| --- | --- |
| `WarpPlugin_ApiVersion` | 返回 `WARP_PLUGIN_API_VERSION`，插件启动时校验 |
| `WarpPlugin_HostReady` | il2cpp 导出是否已绑定完成 |
| `WarpPlugin_MethodPointer` | `("类名", "方法名", argc)` → 可交给 MinHook 的 `methodPointer` |
| `WarpPlugin_RegisterTick` | 注册主线程每帧回调，返回槽位或 -1 |
| `WarpPlugin_UnregisterTick` | 反注册；DLL 卸载前必须调用 |
| `WarpPlugin_RunArena` | 在主线程 tick 里执行一串本地句柄 Arena 记录（同一套 `arena.bin` 解释器） |
| `WarpPlugin_ReadArenaAttach` | 工作线程进入 il2cpp（`il2cpp_thread_attach`） |
| `WarpPlugin_RunArenaRead` | 已 attach 的工作线程执行只读 Arena（快照读取） |
| `WarpPlugin_ReadArenaDetach` | 工作线程退出 il2cpp |

类名支持 `命名空间.类名`、嵌套类 `外层类.嵌套类`、短名；方法查找会沿基类链
向上找。`argc` 不含 `this`。

## 3. 推荐生命周期

1. `DllMain(PROCESS_ATTACH)`：只做初始化，不起线程、不调游戏 API。
2. 宿主完成 il2cpp 绑定后（`WarpPlugin_HostReady()==1`）再安装自己的钩子。
   可以用 `WarpPlugin_RegisterTick` 轮询，或用宿主注入后已有的
   `WarpPlugin_MethodPointer` 立即挂钩。
3. 钩子回调运行在游戏主线程，可以直接读/写托管对象、调用 `il2cpp_runtime_invoke`。
4. `DllMain(PROCESS_DETACH)` / 插件卸载：反注册 tick，`MH_DisableHook` +
   `MH_RemoveHook`，停掉自己的线程。
5. 插件共享内存只用来传配置和状态；不要把裸对象指针写进共享内存跨进程用。

## 4. 和共享内存 tick 槽的关系

老接口 `objects[30]=WARP_TICK_MAGIC / objects[31]=fn` 仍然保留（BattleSnark
在用）。新插件应改用 `WarpPlugin_RegisterTick`，最多 8 个回调，互不抢占。

## 5. 为什么不在宿主里做业务

WarpHook 不包含 battle / turn / skill / plan 等场景语义。快照组装、决策、
写回顺序、回滚都属于插件；宿主只提供通用原语和方法指针。

SmartP 就是这个模式的实例：Python 只留设置面板/总开关/注入，快照读取、
写回、指令槽 UI 同步都在 `smartp.dll` 内；决策仍调用
`SmartPEngine.exe`（插件目录内），避免把 170 KB 的 vendor 决策核心编进 DLL。


