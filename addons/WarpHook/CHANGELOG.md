## 1.0.32 - 修复部分机器外绘字体缺失导致的启动崩溃（2026-12-29）

- 修复部分机器启动时 `WarpHost_1.0.31.dll` 在 `ImGui::SetCurrentFont` 崩溃的问题。根因是外绘初始化调用 `AddFontFromFileTTF` 加载 `assets/Font/context/ChineseFont.ttf`；当该字体文件缺失或不可读时，ImGui 触发 `IM_ASSERT_USER_ERROR("Could not load font file!")` → `ErrorLog` → `BeginErrorTooltip` → `Begin` → `SetCurrentFont`，而当时字体/渲染后端尚未初始化，进入错误恢复路径后崩溃。
- 中文字体改为先用宽字符 API 读取文件内容，再调用 `AddFontFromMemoryTTF`，同时兼容非 ASCII 安装路径；并在插件目录及 Title 字体位置提供回退。全部读取失败时直接回退 ImGui 内置默认字体，不再触发 ImGui 错误恢复路径。
- 外绘初始化完成前关闭 ImGui 错误提示气泡（`ConfigErrorRecoveryEnableTooltip = false`），初始化成功后再开启，避免初始化阶段的其他可恢复错误走进未就绪的 Begin/SetCurrentFont 路径。
- 不改协议/ABI 与功能逻辑；Dear ImGui 与 MinHook 仍静态编译进宿主 DLL，运行时不依赖外置第三方库或源码目录。版本 1.0.32，DLL 文件为 `WarpHost_1.0.32.dll`。

## 1.0.31 - 更新卸载兜底：仍有其它插件运行时保留共享映射（2026-12-27）

- 更新/重载插件时，若还有其它插件仍处于已载入状态（例如旧版启动器在更新 WarpHook 时会先卸载 WarpHook，而 PaneLib、智能P键、精准胜率等插件的后台线程仍在运行），`on_unload` 不再调用 `UnmapViewOfFile` 解除共享映射，而是把映射保留在 `AddonManager._warphook_maps` 供后续复用，避免第三方插件线程通过 ctypes 写入已失效地址导致启动器 `0xc0000005` 崩溃。
- 仅在没有任何其它插件占用共享映射时才执行原来的解除映射清理；进程退出时由系统统一回收。
- 不改协议/ABI；版本 1.0.31，DLL 文件为 `WarpHost_1.0.31.dll`。

## 1.0.30 - 修复退出卸载共享内存生命周期与后台 worker 等待（2026-12-27）

- 修复退出或重载插件时访问已解除映射的共享内存可能触发进程级访问冲突的问题：`SharedMap` 记录映射是否仍有效，关闭后访问 `cfg` 抛出可捕获的 `RuntimeError`；`ensure_exports` 跳过已关闭的映射，`Runtime.get_block` 在映射失效后惰性重开，`Runtime.close` 标记关闭并丢弃视图，`Service.stop` 同时关闭非共享宿主映射。
- `Service.stop` 唤醒 `waiting_game` 分支中等待游戏启动通知的 worker，消除卸载时最多 2 秒的 `join` 等待。
- 插件卸载改为按载入顺序逆序执行，依赖插件先收尾，WarpHook 最后关闭共享内存；卸载全部插件后输出一次总耗时日志。
- 协议/ABI 不变；版本 1.0.30，DLL 文件为 `WarpHost_1.0.30.dll`。

## 1.0.29 - 修复混淆导出下嵌套类短名解析失效（2026-12-24）

- 游戏 1.122.0 将 il2cpp 导出名混淆后，`warp_il2cpp.c` 里嵌套类短名扫描仍用标准名 `GetProcAddress` 取 `il2cpp_image_get_class_count` / `il2cpp_image_get_class`，导致这两个函数指针为空、`SinManager.AutoTargetManager` 等嵌套类解析失败。
- 将这两个导出加入宿主导出映射表（32 → 34 槽，`HOST_EXPORT_ORDER` 与 `g_export_names` 同步追加，MAP 字节数 401464 → 401592），绑定改为 `find_export`，与其余 il2cpp 接口一样使用混淆导出名。
- 修复后 `WarpPlugin_MethodPointer("SinManager.AutoTargetManager", "SelectByWinRate", 0)` 可恢复，修复智能 P 键等依赖嵌套类挂钩的插件。
- 协议/ABI 版本保持 1；版本 1.0.29，DLL 文件为 `WarpHost_1.0.29.dll`。


- 按 2026-12-24 游戏更新后的 metadata dump 更新 `warphook/fields.py` 中 `BattleUnitModel` 的 30 个字段偏移：`_buffDetail` 0x100 → 0x110、`_state` 0x168 → 0x178，以及速度、阵型、恐慌条件、伤害/回血状态等后续字段同步后移。
- 修复因 `BattleUnitModel._state` 偏移过期导致读取到错误对象（旧 0x168 在新版为 `_discardedSinPrevTurnList`），进而使血量、Buff 等数值变成巨大垃圾值的问题。
- 对比确认 `CharacterState`、`GlobalGameManager`、`BuffDetail`、`BuffModel`、`BuffInfo`、`BuffStaticData` 等字段偏移未变；`ObscuredInt` 布局仍为 key/hidden/fake，解密算法不需要调整。
- 仅更新 Python 字段表与版本号，协议/ABI 不变；版本 1.0.28，DLL 文件名 `WarpHost_1.0.28.dll`。

## 1.0.27 - 外绘多插件增量注册与按归属路由事件（2026-12-22）

- 共享内存协议升级到 v30：在 `WARP_OVERLAY` 尾部追加 `owners[8]`（每槽记录 `used`、插件内原始 `local_id` 与 48 字节 `owner`），前面所有偏移与 C++ 渲染逻辑保持不变。
- `Host.overlay_apply(panels, owner=None)` 改为按 owner 合并：只替换本插件的面板并重排行数据，其他插件的面板与控件状态完整保留；共享区 `panel.id` 写入全局唯一槽号，事件回传后还原为插件内原始 panel id。
- `Host.overlay_clear(owner=None)` 只清理本插件面板；`Host.overlay_poll_event(owner=None)` 先核对事件面板归属，非本插件事件返回 `None` 且不写 `event_ack`，避免多插件互抢确认。
- 新增增量接口 `overlay_register(panel, owner=None)`、`overlay_update(panel_id, rows=None, owner=None, **changes)`、`overlay_unregister(panel_id, owner=None)` 与只读 `overlay_find_panels(owner=None)`。
- 内置「WarpHook 设置」分页不再依赖插件是否注册外绘面板：没有插件分页时按 F7 也会显示默认尺寸的工具箱并自动选中设置页；删除设置页里的「重置窗口位置」按钮（仍可按住标题栏拖动）。
- 外绘声明区读改写与事件确认加进程内互斥锁；`Host` 在旧 DLL 协议不匹配时拒绝外绘写入并保留原有提示。
- 协议版本 v29 → v30，外绘区版本 1 → 2；需重启游戏加载 `WarpHost_1.0.27.dll`。版本 1.0.27，DLL 文件名 `WarpHost_1.0.27.dll`。

## 1.0.26 - Arena 内存区域可读性缓存（2026-12-15）

- 页可读性缓存升级为内存区域缓存：命中一次 `VirtualQuery` 后缓存其返回的整个可读区域（`BaseAddress + RegionSize`），区域内任意地址直接命中，不再只缓存单个 4KB 页。
- 不可读区域仍只缓存被查询页，避免掩盖同区域后续页的状态变化；缓存生命周期仍限定在单次 `warp_arena_exec` 调用内。
- 实测 1.0.25 中页缓存未命中仍占 Arena 时间约 95%（每次 `VirtualQuery` 约 450µs），本版目标是把每次调用的 `VirtualQuery` 次数压到个位数。
- 协议与 ABI 不变；版本 1.0.26，DLL 文件名 `WarpHost_1.0.26.dll`。

## 1.0.25 - Arena 页可读性缓存（2026-12-15）

- 实测每条记录的主要耗时为 `warp_object_matches` 内的 `VirtualQuery` 页可读性校验；新增每次 `warp_arena_exec` 调用期间有效的线程本地页缓存，同一 4KB 页只查询一次，调用开始时代号递增使旧条目失效。
- `warp_readable_ptr` 同时校验跨页区间末尾页，避免跨页读取落在未提交页。
- 统计新增 `om_ptr` / `om_chain` 子阶段与页缓存命中/未命中计数，继续观察剩余热点。
- 协议与 ABI 不变；版本 1.0.25，DLL 文件名 `WarpHost_1.0.25.dll`。

## 1.0.24 - Arena 解释器分项耗时与失败样本统计（2026-12-15）

- `warp_arena_exec` 增加按 op 累计的 QPC 耗时、次数与失败数统计，约每秒向 `warp.log` 输出一行 `arena prof op` 汇总。
- 细分关键子阶段耗时：`FIELD_GET` 的对象校验/字段解析/字段读取，`CALL_INT` 的对象校验/类方法查找/直调/返回值 bool 查询/回退 invoke，`STATIC` 的类查找/静态字段查找，容器 op 的类名查询。
- 增加类、方法、字段解析缓存命中/未命中计数；失败记录按 op + 文本去重保留最多 8 个样本，随汇总输出 `arena prof fail`。
- `CALL_INT` 在 `methodPointer` 为空时回退 `runtime_invoke` 并读取返回值，避免这些调用直接失败。
- 协议与 ABI 不变；版本 1.0.24，DLL 文件名 `WarpHost_1.0.24.dll`。

## 1.0.23 - 后台只读 Arena（2026-12-14）

- 新增 `WarpPlugin_ReadArenaAttach` / `WarpPlugin_ReadArenaDetach` / `WarpPlugin_RunArenaRead`：插件可在自己的工作线程里 `il2cpp_thread_attach` 后执行只读 Arena。
- 快照读取（字段、容器、无副作用 getter）不再必须占用游戏主线程；写回/UI 同步仍走 `WarpPlugin_RunArena` 主线程入口。
- `warp_find_class` / `warp_find_method` / 字段解析缓存改为全局 SRW 锁，跨线程共享。
- 协议 v29 不变；版本 1.0.23，DLL 文件名 `WarpHost_1.0.23.dll`。

## 1.0.22 - Arena 字段/方法解析缓存（2026-12-14）

- `warp_find_class` / `warp_find_method` / `warp_resolve_instance_field` 增加线程本地成功缓存：Arena 记录里的重复「类名+字段名」「类名+方法名」不再每条都扫全程序集。
- SmartP 原生快照在同一回合会读取几十到上百个字段，缓存后快照耗时明显下降；协议 v29 不变。
- 只缓存成功结果；类/方法尚未加载时仍每次重试，不影响原版懒加载。
- 版本 1.0.22，DLL 文件名 `WarpHost_1.0.22.dll`。

## 1.0.21 - 移除 standalone / 心跳判定（2026-12-14）

- 删除 `warp_host.dll` 的“启动器心跳超时 → standalone”逻辑：宿主不再因为启动器退出而切换到独立运行/只读模式。
- 共享内存头部 offset 28 的 `standalone` 固定写 0（保留布局兼容）；`host_pid` 写入原 `reserved0` 槽（offset 76），记录映射该块内存的游戏进程 PID。Python 的 `host_alive()` 改为比较 `host_pid` 与当前游戏 PID，不再依赖心跳新鲜度。
- 重新连上启动器后可以直接写入新钩子表并触发热重装，不再出现“配置未重写（重启游戏后应用）”。
- `WARP_HF_SOFT_LOCK` 保留为标志位，但宿主不再自动释放；启动器正常退出（包括强制关闭程序）时由 `warphook.on_unload()` 统一把 guard 写回放行，崩溃/强杀仍会留到游戏重启。
- 日志收敛：正常模式只保留插件注入成功/失败和插件主动发出的日志；WarpHook 内部阶段、状态轮询、等待/延时、清理等全部归入「调试模式」。
- 协议版本 v28 → v29（头部字段语义变化）；DLL 文件名 `WarpHost_1.0.21.dll`。

## 1.0.20 - 原生插件 ABI（2026-12-14）

- 新增 `include/warp_plugin_api.h`：原生插件 DLL 的稳定 C ABI，插件不再自己解析混淆后的 il2cpp 导出名。
- 导出 `WarpPlugin_ApiVersion` / `WarpPlugin_HostReady` / `WarpPlugin_MethodPointer`，按类名 + 方法名 + 参数个数直接取 `methodPointer`，交给插件自己的 MinHook 挂钩。
- 导出 `WarpPlugin_RegisterTick` / `WarpPlugin_UnregisterTick`：原生插件可注册最多 8 个主线程每帧回调，和 `objects[30]/[31]` 的单槽 tick 并存，不再互相抢占。
- 导出 `WarpPlugin_RunArena`：原生插件可在主线程 tick 里直接执行一串本地句柄 Arena 记录（与 `arena.bin` 同一套解释器），把对象读写留在宿主内，插件不需要重复解析 il2cpp 字段偏移。
- 共享内存布局与协议版本 v28 不变；仅新增宿主 DLL 导出，老插件不受影响。
- `warphook.plugin.Runtime.poll()` 接受 `Service` 传入的 `owner=` 参数，避免自建 DLL 的插件重复注入。
- 版本 1.0.20，DLL 文件名 `WarpHost_1.0.20.dll`。

## 1.0.19 - 修复外绘 ImGui 帧断言（2026-12-13）

- 外绘渲染增加重入保护：同一时刻只允许一个线程处于 `NewFrame..Render`，避免帧状态被并发踩坏。
- 渲染前检查并结束遗留帧，异常路径不再把 `WithinFrameScope=false` 带到下一次 `Begin`。
- 发布构建恢复 `-DNDEBUG`，不再把 ImGui 内部断言弹成 Visual C++ 错误对话框。
- 本版只改外绘生命周期，共享内存协议不变。

## 1.0.9 - Arena 阵营/字典扩展（2026-12-09）

- Arena 新增 `CALL_INT`（9）：主线程调用返回值类型 getter，读取 boxed int。
- Arena 新增 `DICT_ITER`（10）：按活跃条目遍历 `Dictionary<int,T>`，输出 key 与 value 句柄。
- 插件版本 1.0.9，DLL 文件名 `WarpHost_1.0.9.dll`；协议仍为 v28。

## 1.0.8 - 本地句柄 Arena（2026-12-09）

- 新增 `RUN_ARENA`（44）：一次主线程执行内使用私有句柄表（0..63），中间对象不写入全局对象槽，避免与其他插件抢占槽位。
- Arena 指令：`STATIC_GET`、`FIELD_GET`、`CONTAINER_LEN`、`CONTAINER_GET`、`DICT_GET`、`CALL_REF`、`OBJECT_VALID`、`LOAD_OFFSET`。
- 执行结果写入 `arena_result.bin`，Python 通过 `host.run_arena(records)` 读取 64 个句柄值。
- 旧 BATCH、对象槽、Safe 读命令全部保持不变，旧插件继续兼容。
- 插件版本 1.0.8，DLL 文件名 `WarpHost_1.0.8.dll`；协议仍为 v28。

## 1.0.7 - 通用实例字段操作原语（2026-12-09）

- 新增 `FIELD_OFFSET`（27）：按“类名::字段名”沿基类链解析实例字段偏移，插件不再写死 0x??。
- 新增 `FIELD_GET`（28）：按名读取实例字段原始 64 位值，引用字段得到对象指针。
- 新增 `FIELD_SET`（29）：按名写值类型字段。
- 新增 `FIELD_SET_REF`（30）：按名写引用字段；`il2cpp_field_set_value` 对引用类型接收对象指针本身。
- 新增 `CONTAINER_LEN`（31）：List / Array / Dictionary 通用长度。
- 新增 `CONTAINER_GET`（32）：List / Array 按下标取引用。
- 新增 `DICT_GET`（33）：Dictionary<string,T> 按字符串键取值。
- 新增 `BATCH`（34）：主线程一次执行串行通用对象操作（字段/容器/字典/字符串/按偏移加载），减少命令往返。
- 新增 `MAKE_ARRAY`（35）：按元素类名与长度创建托管数组。
- 新增 `ARRAY_SET_REF`（36）：写数组引用元素，走 `il2cpp_gc_wbarrier_set_field`。
- 新增 `OBJECT_VALID`（37）：VirtualQuery 可读性检查 + 类名/基类链校验，避免访问已销毁对象。
- 新增 `OBJECT_CLASS`（38）：读取对象运行时类名。
- 新增 `SAFE_FIELD_GET`（39）/`SAFE_CONTAINER_LEN`（40）/`SAFE_CONTAINER_GET`（41）/`SAFE_DICT_GET`（42）：把“对象校验 + 读取”合并到同一条主线程命令，消除校验后对象被替换的竞态窗口。
- 新增 `SAFE_CALL_REF`（43）：校验对象类名后，在同一主线程命令里调用 0 参 getter，引用返回值落对象槽。
- `Host._command` 在 `seq == ack` 但结果仍为 BUSY 时自动复位，避免上一局/崩溃残留把命令通道永久判忙。
- `FIELD_SET_REF` 与 BATCH 的引用写入改为优先走 GC 写屏障，避免增量 GC 回收。
- il2cpp 导出表 24 → 32，新增字段偏移/名称/类型/读写、类字段枚举、对象类、类名等 8 个导出。
- 共享内存布局随导出表扩大 512 字节，协议版本 v27 → v28，插件版本 1.0.7，DLL 文件名 `WarpHost_1.0.7.dll`。
- 本层只提供通用对象操作，不包含任何 battle / turn / skill / plan 等场景语义；场景插件通过类名+字段名描述自己的数据。

## 1.0.6 - UI 本地化热重载（2026-12-08）

- 新增运行时 UI 文本热重载：切换官方语言或自定义汉化包后，无需重启游戏即可刷新主界面、设置界面已加载的文本。
- 新增 `APPLY_UI_LANG`（23）：把目标语言 `key → content` 写回 `TextDataSet._uiList`。
- 新增 `REFRESH_UI`（24）：让所有 `UITextDataLoader` 重跑自己的 `SetText()`。
- 新增 `LOAD_TEXTMAP`（25）与 `WARP_HF_TEXT_MAP` 钩子标志：`TMP_Text.set_text / SetText` 命中时按“旧文本 → 目标文本”持续替换，页面重渲染不会退回旧语言。
- 新增 `APPLY_DATA`（26）：按“表 + id + 嵌套路径 + 字段偏移”改写技能描述、硬币效果、buff、关键词、被动等数据模板；描述中的变量由游戏自己重新拼接。
- UI 表跳过带 `{}` 占位符的条目，避免不同语言参数数量不一致导致 `FormatException`。
- 技能描述缓存改为调用 `StringBuilder.Clear()`，不再把 `_builder` 置空，修复 `TextData_SkillPerLevel.GetDesc` 的 `NullReferenceException`。
- 所有注入到游戏字段的字符串统一挂 `il2cpp_gchandle_new` 强根，避免 Unity 增量 GC 回收后出现文本逐渐崩坏与崩溃。
- 修复成就子进程的注入判断：不再依据共享内存里上一局残留的 `hooked=1` 跳过注入，改为按游戏进程实际加载的模块判重。
- 插件内注册常驻文本改写钩子，并在游戏就绪后强制重推一次，避免启动早期钩子表被后续插件覆盖。
- 协议版本 v26 → v27；插件版本 1.0.6，DLL 文件名为 `WarpHost_1.0.6.dll`。git 标签保持 `warphook/V1.0.0` 不变。
- 归档：热重载能力默认关闭，WarpHook 不会自动监听语言变化或注册文本改写钩子；需要时显式打开 `ENABLE_AUTO_UI_LOCALIZATION` 或调用 `warphook.langreload.start()`。

## 1.0.5 - 防运行时重装与启动器重开撞车（2026-12-04）

- 启动器关闭后 WarpHook 会进入 standalone 继续跑旧钩子；重新打开启动器时，`Host` 现在检测 `cfg.standalone` 并进入只读复用，不再重写共享内存钩子表。启动器里的新设置保留到下一次游戏重启后生效，避免触发运行时重装。
- `Host._write_config()` 也加了只读保护，即使插件在退出回调里直接调用 `set_enabled()`/`clear_hooks()` 也不会改写 standalone 宿主的配置。
- DLL 运行时重装增加安全窗口：`g_reinstalling` 期间 thunk 直接放行原函数，并等待 `g_active_calls` 归零后再 `warp_uninstall()`；重新装配完成才清除标志。避免游戏线程还停在旧分发链/thunk 里时被重装打断。
- `warp_on_event` / `warp_on_event_post` 都纳入在途调用计数。
- 协议保持 v26，文件名变为 `WarpHost_1.0.5.dll`。

## 1.0.4 - 修复版本化 DLL 改名后的模块路径（2026-12-04）

- `module_dir()` 之前写死 `GetModuleHandleW(L"warp_host.dll")`。DLL 从 1.0.1 起改名为 `WarpHost_<version>.dll` 后这里永远找不到模块，回退到游戏 exe 目录，字体路径变成游戏目录下的 `..\..\assets\...`，实际不存在。
- 字体加载失败后 `io.FontDefault` 在 1.0.2 里为空，ImGui 读字体大小时直接崩溃；1.0.1/1.0.3 则表现为 `g.WithinFrameScope` 断言和界面异常。1.0.0 的 DLL 还叫 `warp_host.dll`，所以路径碰巧正确、能运行。
- 现在改用 DllMain 保存的 `g_hinst` 取本 DLL 目录，与文件名无关；字体、图标都从 `D:\FaustLauncher\addons\WarpHook\..\..\assets\...` 正确解析。
- 协议保持 v26，文件名变为 `WarpHost_1.0.4.dll`。

## 1.0.3 - 修复 1.0.2 启动崩溃（2026-12-04）

- 1.0.2 在部分用户机器上启动即崩溃，堆栈落在 ImGui 内部读取字体大小的指令。根因是字体在 `ImGui_ImplDX11_Init` 之后才加载，后端初始化时构建的字体纹理与 `io.FontDefault` 不一致，渲染阶段访问到空字体指针。
- 现在先加载字体、再初始化 D3D11/Win32 后端，让后端一次性构建完整字体纹理；字体加载失败时也明确回退并设置 `io.FontDefault`。
- 构建回退到 1.0.0 使用的 `-O1` 优化级别，不再用 `-O2` 重新编译整份 ImGui；路径映射继续保留，发布 DLL 仍不会泄露构建机路径。
- 协议保持 v26，文件名变为 `WarpHost_1.0.3.dll`。

## 1.0.2 - 修复发布 DLL 的开发机路径（2026-12-04）

- 发布版 DLL 不再把构建机的绝对源码路径写进 `__FILE__`。此前 ImGui 断言会把 `D:\projects\...\imgui.cpp` 原样弹给用户，看起来像客户端使用了别人的本机路径；现在统一映射成 `/addons/...` 相对路径。
- Release 构建加入 `-DNDEBUG`，ImGui 的 `IM_ASSERT` 不再在用户机器上弹 Visual C++ 断言框。
- 只重新编译宿主 DLL，协议保持 v26；文件名随版本变为 `WarpHost_1.0.2.dll`。
- `tools/build_host.ps1` 增加 `-ffile-prefix-map` / `-fmacro-prefix-map`，后续构建不会再泄露构建路径。

## 1.0.1 - 宿主 DLL 版本化与注入安全（2026-12-04）

- 宿主 DLL 改为版本化命名 `WarpHost_<addon_info.version>.dll`。Windows 对同名 DLL 的再次 `LoadLibrary` 只增加引用计数、不会重读文件；新版本用新文件名落盘，游戏重启后自然会加载新文件，不再出现「磁盘已是新版、进程里还是旧版」。
- 注入前枚举游戏进程已加载模块：当前版本已加载则跳过；发现任意旧版 WarpHook 则拒绝再注入第二份，避免两个宿主同时写同一块共享内存。
- 注入前清理插件目录里的旧版本 DLL；被游戏占用的文件无法删除时保留，等下一次注入前再清，不阻塞更新。
- 启动器自动更新永久依赖时，如果插件目录里的 DLL 正在游戏进程中加载，跳过本次更新；关闭游戏后的下一次启动再完成替换，避免整目录替换失败或版本记录先行更新。
- 宿主 DLL 协议低于当前 Python 要求时，`Host` 会清空本进程管理的钩子并拒绝写入新配置，插件拿到明确的“请重启游戏”结果，不再出现 block 生效但返回空文本。
- 构建自包含：MinHook 源码收进 `third_party/minhook`，`tools/build_host.ps1` 默认输出到 `addons/WarpHook/WarpHost_<version>.dll`，不再依赖项目根 `test/` 里的第三方目录。
- 版本号进入 1.0.1，协议保持 v26。

## 1.0.0 - 游戏内外绘生态（2026-12-02）

- 新增游戏内 Dear ImGui 外绘：独立 D3D11 设备 + 单个通用窗口，顶部分页卡承载各插件注册的分页；WarpHook 默认不创建面板，由插件写入声明后才渲染。
- 共享内存协议升级到 v26，新增 `WARP_OVERLAY` 声明区（8 个分页 / 128 行 / 控件事件回传）；`Host.overlay_apply()`、`overlay_clear()`、`overlay_poll_event()` 提供正式的注册与交互接口。
- 外绘改用分层窗口合成：D3D11 离屏渲染后经 `UpdateLayeredWindow` 呈现，不调用 DXGI `Present`，避免 ReShade 等 Present hook 捕获，并支持真正的像素透明与圆角。
- 外绘支持标题栏拖拽、仅游戏前台显示、完整 CJK 字体、面板外鼠标穿透，以及 F7 显示/隐藏。
- 新增启动欢迎提示（项目图标 + F7 提示，渐入渐出）与“WarpHook 设置”分页（版本、启动提示开关、重置窗口位置）。
- 外绘日志、面板文案与诊断信息统一中文化；`UpdateLayeredWindow` 失败会记录错误码，便于定位无窗口问题。
- 增加外绘结构编译期尺寸断言与离线自测 `tools/test_overlay_decl.py`；构建脚本在头文件变化时重编全部单元，避免装入旧目标文件。
- 版本号进入 1.0.0 系列（此前 0.9.89），协议保持 v26。

## 0.9.89 - 新增受伤观察（最小验证版）

- 新增 `game.watch_take_hp_damage()` / `game.clear_take_hp_damage()`：只读挂 `BattleUnitModel::OnTryTakeHpDamage`（6 参，RVA 0x1866F00），事件号 34。
- 事件字段：a=受伤单位 instance id / b=finalDamage / c=hpDamage / d=dmgSrcType / e=actionOrNull / f=attackerOrNull / g=timing，均由 `reads` 从参数直接装载。
- 配套开发插件 `DamageProbe` 打印事件，用于确认绝对 HP 伤害是否也走这个通知点；若打不到，下一步才扩 13 参 thunk 直接挂 `TakeAbsHpDamage` 本体。
- 纯 Python 侧变更，协议仍为 v24，无需替换 `warp_host.dll`。

## 0.9.88 - 修复跨战斗 BattleObjectManager 缓存失效

- `Live.battle()` 在单位数读取为 `0` 时，以 1 秒节流强制重新解析 `SingletonBehaviorCollector::get_BattleObjectManager`，避免 `SLOT_MANAGER` 持有上一场战斗已销毁的实例。
- 离开战斗场景时主动清空 `SLOT_MANAGER`；下一场战斗重新获取 manager，恢复 `on_round_start` 业务回调。
- 保留 `_round_pending` 重试逻辑；首次战斗和后续战斗均可重新识别回合命中。
- 同步包含自定义关卡入口的非破坏复制、Walpu3 子章节复用和顶部插入修复。

## 0.9.87 - 修复更新时 warp.log 无法删除

- Python 与原生宿主的日志都允许共享删除：`warp.log` 在启动器/游戏进程仍持有句柄时也能被 7-Zip 覆盖或删除。
- `warp.log` 不再用长期独占的 `logging.FileHandler`，改为 Windows `CreateFileW(... FILE_SHARE_DELETE)` 的单句柄写入。
- `warp_host.dll` 的日志句柄同步加入 `FILE_SHARE_DELETE`；重启游戏后加载新 DLL。
- 修复 WarpHook 更新时 7-Zip 报 `Cannot delete output file: addons/WarpHook/warp.log` 并回退到 zipfile 的问题。

## 0.9.86 - 适配 2026-11-19 metadata 字段偏移

- 按新 `20261119_compare/dump.cs` 更新 `BattleUnitModel` 的 40 项字段偏移；新增的 `LimtoErosion*` 字段把 `0x68` 之后整体后移 8 字节，`_instanceID` 现为 `0x70`，`_state` 现为 `0x168`。
- 同步 `BuffDetail._grantedBuffList` 与 `BuffModel._buffData` 的新字段名，更新 `objects.py`、字段表和设计文档，避免按旧名查找失败。
- 回归测试锁定新的 `BattleUnitModel` 关键偏移；字段表来源切换到新 dump 的 metadata SHA256。
- 审计方法挂载路径：WarpHook 通过 `il2cpp_class_get_method_from_name` + `MethodInfo` 首指针 + MinHook 工作，不维护方法 RVA；本次更新只需刷新字段表。

## 0.9.85 - 静态字段写入、字段链加载与动态列表扩容

- 协议升至 v24，新增 `WARP_CMD_STATIC_SET`（18）、`WARP_CMD_LOAD_FIELD`（19）、`WARP_CMD_STATIC_SET_INT`（20）与 `WARP_CMD_STATIC_SET_REF`（21）；必须完整退出游戏后加载新版 `warp_host.dll`。
- `Host.static_set()` 支持按 `类名::字段名` 写入静态 `bool`，会沿基类查找字段声明类，并在写入前调用 `il2cpp_runtime_class_init`，避免访问未完成初始化的静态存储。
- `Host.static_set_int()` 新增 `WARP_CMD_STATIC_SET_INT`（20），复用基类字段查找与类初始化流程，写 4 字节静态 `int32`；`LimtoEntranceDials::UnlockCode` 必须走此接口。
- `Host.static_set_ref()` 新增 `WARP_CMD_STATIC_SET_REF`（21），把一个对象槽里的引用写入静态字段，用于把运行时创建的单例组件挂回静态缓存。
- `Host.load_field()` 支持沿最多 16 个对象引用字段读取最终对象，结果写入插件对象槽并挂强 GC 句柄；静态数据管理器、包装对象和底层 `List` 可以用一条命令解析。
- `Host.list_append()` 改用 `WARP_CMD_LIST_APPEND`（17）：容量不足时分配同类型托管数组并复制旧元素，同时校验元素类型可赋值；修复旧实现把 `List` 版本号误写成 `next_capacity` 的问题。
- 修正列表追加在确认底层数组非空前读取容量的问题，坏列表只会让本次命令失败，不会在 worker 中访问空指针。

## 0.9.84 - 适配新版回合入口与战斗字段

- 回合钩子从失效的 `BattleObjectManager.OnRoundStart_Model` 切换到新版游戏实际入口 `StageController.StartRound`，在 POST 阶段派发，恢复 `on_round_start` 与 BattleBGMExtend 的换曲锁触发。
- BattleObjectManager 改由 `SingletonBehaviorCollector::get_BattleObjectManager` 静态惰性获取，避免调用泛型共享单例方法导致访问冲突。
- 按 GameAssembly SHA256 `1ECCA01A...361CE1` 的 metadata v39 dump 更新 BattleUnitModel 字段偏移；实例 ID 移至 `0x68`，`_state` 移至 `0x160`。
- 新增 `tools/test_battle_hooks.py`，锁定新回合入口、POST 时机、静态单例获取和关键字段偏移。

## 0.9.83 — 卸载清理与文案池扩容

- `Service.stop()` 在停止后台线程和抽卡 watcher 后，清空当前插件在共享宿主中的钩子与文案，并提交停用；清理失败时保留服务登记，避免映射仍被使用时误报卸载完成。
- 共享文案池从 256 槽扩到 384 槽，主段与辅段各 192 槽，避免第三方插件文案较多时整段被截断。
- 协议升至 v23，尾部偏移和映射大小同步更新；必须退出当前游戏进程后加载新版 `warp_host.dll`。
- 新增 `tools/test_service_lifecycle.py`，覆盖共享宿主清理、清理失败保留登记、非共享宿主跳过和已关闭宿主不重开。
- 修复 `Service.stop()` 停止 watcher 异常路径引用未导入 `traceback` 的问题。

## 0.9.82 — 可配置注入延时

- WarpHook 在 `GameAssembly.dll` 就绪后默认等待 3 秒再注入 `warp_host.dll`，避开启动期模块尚未稳定的阶段。
- 新增设置「注入延时(秒)」，支持 `0..300` 秒；`0` 表示立即注入，非法值回退到默认 3 秒。
- `Service`、`Runtime` 和 `Host.inject_now()` 共用同一延时时长，等待可被停止事件取消。
- 永久插件设置弹窗继续锁定「启用」，同时显示「调试模式」和其他可调设置。
- `warp.inject.inject()` 仍是立即注入的底层原语；0.9.82 不修改 C 协议或 `warp_host.dll`。

## 0.9.81 — 延后首次装钩与启动期重装

- `warp_ready` 在程序集稳定后额外等待 `WARP_INSTALL_DELAY_MS=3000ms`，总稳定窗从 1.5s 提高到 4.5s，避开 Addressables/CG/首场景异步加载。
- `warp_thread` 在 `boot_at + WARP_HOOK_REINSTALL_GRACE_MS=8000ms` 内不改装钩子，避免启动资源回调期间 MinHook 卸载/重装造成竞态。
- `warp_retry_hooks` 同样延迟到启动 8s 后再执行。
- 协议仍为 v22，需重启加载新 DLL。

## 0.9.80 — 补 Host.events/call 存根

- `Host` 新增 `events(limit=None)`、`call(...)`、完整的 `read(slot, chain, ...)`、`write_int/write_list_int`。
- 修复 `_game.live().host().events()` 的 Pylance 未知属性。
- `pyright addons/WarpHook/warp_stub.py`：0 errors。

## 0.9.77 — 补全 Game 实时/BGM/注入存根

- `warp_stub.Game` 补齐 `battle/units/count/unit/player/scene/start/status/describe/popup/close`。
- 补齐 `on_round_start/on_scene_changed/on_battle_start/on_battle_end` 和 `SCENES`。
- 补齐 `bgm/bgm_stop/bgm_playing/bgm_index/bgm_hook/bgm_unhook/bgm_lock_install/bgm_lock/bgm_lock_status`。
- 补齐 `inject` 以及 `Live/Battle/GACHA_TYPE_NAMES` 类属性。
- `pyright addons/WarpHook/warp_stub.py`：0 errors。

## 0.9.76 — 补 game.live 存根

- `warp_stub.Game` 新增 `live(owner=None, host=None)`，修复 Pylance 的 `Game.live` 未知属性。
- 返回类型暂用 `Any`，避免继续展开 `Live` 全部实时接口导致存根循环依赖。
- `pyright addons/WarpHook/warp_stub.py`：0 errors。

## 0.9.75 — 修正 warp_stub 协议存根

- 给所有只有 docstring 的 Protocol 方法补上 `...`，修复 Pylance 的 `reportReturnType` 和 `Game.access` 被推断成 None 的问题。
- 补齐 `stage_add` 的 `replace/deep`、`chapter_add_top` 的 `new_subchapter_id`、`custom_stage_server_guard` 的 node/sub 参数。
- 扩充 `Access.manager/units/get_obj/count/scene/close` 和新增关卡接口的中文文档。
- `pyright addons/WarpHook/warp_stub.py`：0 errors。

## 0.9.74 — 关卡深拷贝与 UI 配置复制

- `stage_add` 默认 `deep=True`：复制 `StageStaticData`、`waveList`、每个 `Wave`、四类敌人列表、每个 `EnemyData`、脚本列表和 `story`，不再共享 Walpu3 引用。
- 用 `MemberwiseClone` + `System.Array::Clone` 复制 List 对象和底层数组；修改自定义敌人不会影响源关卡。
- 新 UI 的 `uiConfig` 单独克隆，节点隐藏/不可见标志清零，减少 unknown/不可点问题。
- 新增 `tools/dev/link_new_stage.py`、`replace_walpu_stage.py`、`promote_walpu_stage.py` 等调试路线。
- 协议 v22：hook 支持 self 字段条件改写和 `arg2/3/4` 整数参数改写，用于入口 `HttpEnterStageBattleCommand` 的 stage/node/sub。
- 仍需重启加载 v22 DLL；章节详情数据复制尚未完成。

## 0.9.73 — 自定义章节置顶与完整服务器字段旁路

- `chapter_add_top` 把新 `SubChapterData` 同时插到 `subchapters` 顶部，章节面板不再排到最底部。
- 新 `SubChapterData.stageNodeList` 指向复用的未引用节点列表，点击章节节点现在能解析到节点。
- `custom_stage_server_guard` 支持 `stageid/nodeid/subchapterid` 三组字段，并同时 hook `ReqPacket_*` 与 `Http*Command..ctor`；只改写自定义值。
- `make_custom_stage.py` 默认传入 `node=10001`/`subchapter=9910 -> 9108`。

## 0.9.72 — 自定义关卡服务器包旁路

- 协议 v21：`WARP_HOOK` 增加 `guard_self_off/value` 与 `write_self_off/value`，POST 阶段可按 self 字段条件改写另一个字段；Python 对应 `Host.hook(field_guard=..., field_write=...)`。
- 新增 `game.custom_stage_server_guard(custom_stage_id, source_stage_id)`：只拦截 `ReqPacket_EnterStageBattle` / `ReqPacket_ExitStageBattle` 构造函数，若 `stageid==自定义 id` 就改成素材 id；普通关卡和其他服务器通信不受影响。
- `tools/dev/make_custom_stage.py` 自动安装该 guard。
- 需要重新启动游戏加载协议 v21 的 `warp_host.dll`。

## 0.9.71 — 新增关卡与章节顶栏入口

- 协议 v20：新增 `WARP_CMD_LIST_INSERT`（16），对应 `Host.list_insert` / `Host.list_append`；可在底层数组有空余容量时插入/追加引用元素。
- 新增 `game.stage_add(source_id, new_id, enemy_ids=..., level=..., sync_level=..., count=...)`：克隆源关卡、换成新 id、改 wave 敌人并追加到关卡表，不替换源关卡。
- 新增 `game.chapter_add_top(source_node_id=910803, new_node_id=910804, stage_id=990001)`：克隆章节 `STAGE_NODE` UI 条目和 `StageNodeInfo`，插到章节 UI 列表顶部；原 Walpu3 条目保留。
- 新增 `tools/dev/make_custom_stage.py`：用 Walpu3 素材生成 `990001 / 910804`，默认敌人 `1100` 嫉妒罪种、等级 45、`unitSyncLevel=1`。
- 注意：`MemberwiseClone` 是浅拷贝，`waveList`/`stageScriptList` 仍与素材共享；需要完全隔离时下一步做深拷贝。
- 退出自定义关卡时，`ExitStoryBattleCommand.Request` 会把 `990001` 发给服务器并失败；后续在退出请求上做按 stage id 的设备端旁路。

## 0.9.70 — 章节大关卡绑定

- 协议 v19：新增 `WARP_CMD_LIST_ITEM`（14，把 `List<T>` 元素指针读进对象槽）和 `WARP_CMD_SET_ITEM`（15，把对象槽指针写回 `List<T>` 元素），对应 `Host.list_item` / `Host.set_list_item`。
- 修复 `stage_clone`：`StageStaticDataList.GetStage` 在当前版本返回错位对象，改为 `GetList()` + 直接读 List 元素，再用 `list_item` 取元素槽。
- 新增 `game.stage_bind(source_id, slot=30)`：把克隆的 `StageStaticData` 写回关卡表同 id 元素。
- 新增 `game.stage_use(source_id, strip_story=True)`：克隆并立即绑定，点现有章节大关卡 UI 即可走原有编队/战斗流程。
- 已确认 `SUBCHAPTER_TYPE.STAGE_NODE=3` 是直接进单场景的章节大关卡：`9106/910603 → stage 10554`、`9108/910803 → stage 10557`。
- 注意：需要重新启动游戏加载协议 v19 的 `warp_host.dll`。

## 0.9.69 — 主线关卡克隆

- 新增 `game.stage_clone(source_id, strip_story=True)`：在 `StageStaticDataList` 里找关卡，`System.Object.MemberwiseClone` 到对象槽 30；可清空 `story` / `eventScriptName`。
- 新增 `game.stage_strip_story(slot=30)`。
- 新增 `tools/dev/scan_stages.py`：扫描主线关卡表找纯战斗关卡，支持 `--clone 911410`。
- 注意：目前是浅拷贝，`waveList` / `stageScriptList` 仍与源关卡共享引用；下一步再做 Wave/EnemyData 改写。

## 0.9.68 — 场景门控

- `set_abnormality_personality` 在场景 `0`（Login/等待）或 `2`（Main/主界面）直接跳过，避免静态数据命令必然超时/命令通道忙。
- 返回值/日志补充 `scene`，便于确认当前在哪个界面。

## 0.9.67 — 限制 Abnormality 最大行动槽

- `set_abnormality_personality` 不再强制 `IsSinSlotLogicSameAsPlayer=False`：那会把玩家式技能/行动逻辑一起关掉，敌人站着不出招。
- 改为 hook `BattleUnitModel_Abnormality.GetMaxActionSlotNum` 返回 1，保留行动逻辑并阻止每回合加空槽。
- 返回/日志仍带 `changed / failed / hook / pushed`。

## 0.9.66 — 强制 Abnormality 槽逻辑 + 调试信息

- `set_abnormality_personality` 现在同时装 `BattleUnitModel_Abnormality.IsSinSlotLogicSameAsPlayer` 钩子（BLOCK + `ret_const=0`），禁止 override 后每回合加槽导致空槽 `UseSin` 崩溃。
- 返回值/日志补充 `changed / failed / hook / pushed` 调试信息。
- 新增 `clear_abnormality_personality`：恢复 `overridePersonalityId=0` 并撤掉强制槽逻辑钩子。
- 测试插件恢复调用 `set_abnormality_personality(10415)`。

## 0.9.65 — Abnormality 人格覆盖

- 协议 v18：新增 `WARP_CMD_WRITE_INT`（13），`Host.write_int(slot, offset, value)` 写对象 int 字段。
- 新增 `game.set_abnormality_personality(personality_id, source_ids=None)`：写 `AbnormalityStaticData.overridePersonalityId`（0x1B0），让嫉妒罪种按指定人格加载技能/内容。
- part 表里没有正常人 personality 的 part；这条路线改的是本体字段，不依赖 part。
- 测试插件改为调用 `set_abnormality_personality(10415)`，重进场景生效。
- 需重编译 `warp_host.dll`（v18）。

## 0.9.64 — 观察 Abnormality part 静态数据入口

- `watch_enemy_spawn` 新增 `AbnormalityPartStaticDataList.GetData` 观察：事件 33，`a=part id`。用来确认嫉妒罪种的 part 是否走 `GetData`，为下一步按 id 改写做准备。

## 0.9.63 — game.wait_ready 门面

- 补上模块级 `game.wait_ready(wait_timeout=120)`，插件不需要再写 `game.live().wait_ready`。

## 0.9.62 — Abnormality part 静态数据替换

- 协议 v17：新增 `WARP_CMD_WRITE_LIST`（12），`Host.write_list_int(slot, index, value)` 直接写 `List<int>` 元素。
- 新增 `game.replace_abnormality_part(target_part_id, source_ids=None)`：改 `AbnormalityStaticData.abnormalityPartList`，让游戏下次正常生成嫉妒罪种时使用目标 part 的静态数据（技能/人格内容）。
- 测试插件 `EnemySpawnProbe` 改为后台等宿主就绪后调用 `replace_abnormality_part(100101)`，并提示重进场景。
- 需重编译 `warp_host.dll`（v17）。

## 0.9.61 — 改写槽在宿主就绪后补写

- `hook_enemy_spawn` 记录 `_spawn_enemy_id`，`_push` 时重新 `put_slot(31, id)`；修复插件在游戏启动前加载时槽 31 写入失败、`CreateEnemyUnit` 改写不生效的问题。

## 0.9.60 — 敌人生成观察钩子就绪后重推

- `watch_enemy_spawn` / `hook_enemy_spawn` 现在调用 `Live.start()`：插件在游戏启动前加载时，Service 会在宿主就绪后重新 `_push` 钩子表，修复“插件已载入但事件永远为空”的问题。

## 0.9.59 — 敌人生成观察 / 改写钩子

- 新增 `game.watch_enemy_spawn()`：只读观察 `BattleObjectManager.CreateEnemyUnit` 与 `CreateEnemyInStage`；事件 31/32 分别带 id/level/syncLevel 和 GenerationData.id/level/syncLevel/faction。
- 新增 `game.hook_enemy_spawn(enemy_id)`：观察并改写 `CreateEnemyUnit` 第 1 个参数（id），常量放在对象槽 31。
- 新增 `game.clear_enemy_spawn()`。
- 测试插件 `addons/EnemySpawnProbe` 打印命中事件，用来确认 Abnormality 走哪个入口。
- 说明：嫉妒罪种若走 `CreateEnemyInStage`，`hook_enemy_spawn` 的 int 改写不会生效，需要改 `GenerationData`；先用观察事件确认。

## 0.9.58 — 主线程调用与敌人完整初始化

- 协议 v16：新增 `WARP_CMD_CALL_MAIN`（11），由主线程命令泵直接执行 CALL；`Host.call(..., main=True)` 使用它。`CreateEnemyInStage` / `ForceCreateUnitsInQueue` 这类创建 Unity View 的调用不再投递 worker。
- `game.create_enemy(...)` 默认 `main=True`：`EnqueueCreateUnit` + `ForceCreateUnitsInQueue(ON_START_WAVE)`，创建时跑 `PickSkills`；嫉妒罪种等 Abnormality 需要把 `level/syncLevel` 设成当前关卡正常敌人的等级（例如 47/4）。
- `create_enemy(..., immediate=True)` 主线程直接 `CreateEnemyInStage` 并补一次 `PickSkills`；`main=False` 回退旧 worker 队列路径。
- 需重编译 `warp_host.dll`（v16）。调试脚本 `try_create_enemy.py` 增加 `--worker`，`--immediate` 改为主线程安全。

## 0.9.57 — 敌人生成 / 移除封装

- 新增 `game.create_enemy(id, ...)`：默认走 `EnqueueCreateUnit`，只入队，下一回合由游戏主线程创建；`immediate=True` 直接 `CreateEnemyInStage` 会在 worker 线程建 View 并崩 Unity，仅诊断用。
- 新增 `game.remove_enemy(id)` / `remove_enemies(ids)` / `clear_enemies(keep=...)`：走 `EnqueueRemoveUnitInstanceID`，只改队列，worker 安全；`clear_enemies` 用 `GetModelList` 按阵营取表后逐个入队。
- 新增 `Host.write_buf`（值类型参数缓冲）与 `Host.put_slot`（调试用裸指针写槽）。
- 注意：`EnqueueCreateUnit` 只保证模型 + View；行动槽 / pattern / AI 技能不保证完整，嫉妒罪种这类 `BattleUnitModel_Abnormality` 仍需依赖游戏自身的 wave 生成流程。
- 新增调试脚本：`tools/dev/try_create_enemy.py`、`try_remove_units.py`、`scan_units.py`、`scan_actions.py`、`scan_pattern.py`。

## 0.9.56 — 阵营改写（判定层）

- 钩子协议 v15：`+284` 的 `pad` 改为 `ret_const`，拦截时写回该常量（默认 0，旧语义不变）；
  `flags` 新增 `HF_GUARD_NEG`（0x10）反向参数门；`probe_index=-1` 可读 `self`。
- 新增 `game.set_unit_faction(unit, 'enemy')` / `game.clear_unit_faction()`：
  拦 `BattleUnitModel_Ally.get__faction` 返回 ENEMY，只对目标 InstanceID 生效。
  IsOpponent、可攻击目标列表随之把它当敌人；单位自身行动逻辑不变。
- 需重编译 `warp_host.dll`（v15）；`tools/dev/try_faction.py` 是实机验证脚本。

## 0.9.55 — 更新插件图标

- 更换 WarpHook 插件图标；功能无变化。

## 0.9.54 — 重载时安全回收线程与共享映射

- 修复跨模块重载后旧代 Live、watcher、Service 未被新代清理的问题；将资源注册表保存在 AddonManager 并在卸载时遍历所有代次。
- 停止线程或共享 Host 失败时中止映射关闭并保留资源；验证 Host 缓存映射仍有效，失效时重新打开，避免向已解除映射地址写入。
- 检查 Win32 映射关闭结果并记录完整失败信息；同一进程重载时不再重复写入启动日志标记。
- 新增跨代生命周期、超时保留、Host 映射恢复及日志标记回归。离线测试通过；倒数第二次启动器进程异常退出无转储，具体原生崩溃原因仍待实机复测。

## 0.9.53 — 重载时升级 Host 单例

- 修复插件模块重新加载后，AddonManager 保留的 Host 单例仍属于旧类，导致李箱特殊曲换曲时找不到新增的 audio_score 参数桥。
- 复用单例时升级到当前 Host 类，保留实例身份、共享内存、锁及插件归属状态，避免创建第二个宿主。
- 参数桥缺失提示明确发生在 Python Host 对象上、尚未提交 DLL 命令，不再误导为必须更新候选 DLL。
- 新增三项离线回归，覆盖旧单例获得新方法、连续重载及同代复用；无需更新原生 DLL，未验证游戏实际出声。

## 0.9.52 — BattleBGMExtend hotfix2 音频参数桥

- 特殊曲 Battle_Cp9_Boss_10 先预检临时 EventInstance，再对实际事件设置 Ryoshu=1；不以 PLAYING 或提交成功冒充出声验证。
- CMD10 携带五个已解析的 IL2CPP 元数据混淆导出名；严格验证静态值类型字段大小及方法 byref/bool/实例签名，协议布局不变。
- 预检失败不停止原曲，实际切换失败清理后尝试同会话已提交上一首或默认曲；恢复失败如实报告。
- 本地正式版本；离线验证通过，未游戏注入/听音验证，不修复旧 worker 的 GC 显式注册风险。详见 docs/warphook-bgm-hotfix2-release.md。

## 0.9.51 — 导出解析兼容性与缓存恢复

- 修正混淆名字仅匹配恰好 11 字符的问题，按完整 C 字符串与真实 PE 导出表匹配；支持 REX 高寄存器 RIP-relative LEA、正负位移及截断指令保护。
- 标准 il2cpp 导出按名字直接映射；顺序映射要求数量和唯一性一致，不截断或去重凑表。混淆注册顺序仍需与基准表一致，数量检查不能证明任意重排安全。
- 诊断分别报告 PE 导出、匹配字符串、引用/唯一引用及两 DLL 摘要，不再把解析失败误报为基准表缺失或要求换表。
- 磁盘缓存绑定两个 DLL、基准表有序内容和解析器版本；拒绝损坏/旧身份缓存。宿主失败短暂退避后重试，路径或 DLL 改变自动失效。
- 用临时合成 DLL、fake PE 和隔离宿主缓存回归；没有读取本机游戏，远端故障机兼容结果待反馈。本版本包含此前 0.9.50 退出与日志修复。

## 0.9.50 — 工作线程退出生命周期与日志降噪

- 原生 worker 空闲时不再保持 IL2CPP 线程注册，执行任务前 attach、完成或异常恢复后 detach，避免外来线程与运行时关闭相互等待的风险。缺失配对导出时拒绝任务，不回退永久注册。
- 协议 v14 在末尾追加 thread_detach 导出名，原有所有偏移不变；新 DLL 与 Python 一起更新，完整退出游戏和启动器再加载。
- WarpHook 新增默认关闭的「调试模式」；详细注入、周期状态、回合、音库阶段和事件流水受开关控制。普通日志保留状态变化和实际失败。
- BGM 自动扫描及锁计数改调试输出，重复错误合并；NoGacha 统一日志路由。手动恢复与规则重载仍反馈。
- 启动器 Hang 监控只报告持续无响应或退出延迟，不再根据低 CPU 或窗口消失自动强杀。
- 新增原生线程生命周期、C/Python 布局及插件日志回归。现场没有线程栈，真实游戏退出效果仍需复测。

## 0.9.49 — 一个游戏入口可以挂多条钩子（统一分发总管）

- 以前同一个类方法只能被一条配置挂上：`warp_bind_hook` 发现槽里已经有一条
  installed 就直接失败（日志只有一句 `hook: bind failed`），`warp_target_taken`
  也会把「表内已有同 target」当成占用。结果是两个插件都想挂同一个函数时，只有
  先到的那个真正生效，另一个静默失效。
- 现在入口只装一次 detour，thunk 本身就是总管：命中时按分发链把所有订阅者依次
  问一遍，各跑各的参数门、探针、读链、事件、动作。`block` 取或，参数改写按登记
  顺序后写覆盖先写，返回值所有订阅者共享同一个。
- 前提是 `argc` 一致；不一致的后登记者被拒绝并记 `hook: shared entry argc mismatch`，
  因为共用一条跳板时栈参数会读歪。
- 链上按行号去重，重试装配重复绑同一行不会导致一次命中触发两遍。

## 0.9.48 — 文案槽扩到 512 字节，弹窗不再偶发空白

- 文案槽原来只有 128 字节，`_write_fixed` 按字节硬切：社区文案里 13 条超过这个
  长度（最长 167 字节），会被切在汉字中间，还会把 `<color=…>` 这类富文本标签切成
  半截。游戏用 TMP 渲染，半个标签会把后面整段吞掉 —— 现象是「弹窗框出来了，正文
  一个字都没有」，挑到长文案才出现，所以看着像偶发。现在槽位 512 字节，截断也改成
  按字符边界（真机 2026-11-03，NoGacha 65 条文案 13 条超限）。
- 共享内存布局随之变化，协议版本 12 → 13，DLL 与 Python 必须一起更新。
- 弹窗用到的托管对象（`il2cpp_string_new` 造的字符串、缓存的 GlobalGameManager
  单例）现在挂强句柄保活。它们在 C 侧只是裸指针，Boehm GC 看不到，随时可能被回收，
  回收之后弹窗同样是空壳。
- `popup: ok` 日志改成带文案长度，下次出问题能直接看出传进去的是多长的串。

## 0.9.47 — 辅段钩子的文案下标加上段偏移，弹窗终于能取到词

- `_layout()` 里 `text_base` 用的是段内相对下标，而辅段的文案实际落在
  `HOST_TEXTS_PRIMARY`(192) 之后 —— C 按绝对下标取词，于是每个辅段钩子都读到
  主段的空格子，`popup: empty text`，拦得住但不弹（真机 2026-11-03 07:21）。
- 现在 `text_base` 直接是池子里的绝对下标。

## 0.9.46 — 代读命令改由后台线程执行，退出游戏不再卡在「未响应」

- `WARP_CMD_READ` 并入 worker 隔离舱。原来它在主线程泵上同步跑，退出游戏时正好
  撞上 il2cpp 关机，主线程卡在读里、窗口整片白，只能强杀（真机 2026-11-03 07:06，
  日志最后一行正是 `command claimed seq=1071 type=7`，栈顶停在 il2cpp 的等待里）。
- 同样的卡顿以后只会挡住后台线程：游戏的 UI 线程不再被代读拖住。

## 0.9.45 — 原生弹窗的文案与钩子归属对齐

- `gacha.watch_native()` 改用线程里认领的 owner，不再回落到单例第一次构造的插件名。
  之前从后台推送线程调用时，钩子记到别的插件名下、文案留给自己，弹窗取到的是空串，
  表现为「拦得住、命中数在涨，但弹窗一个都不出来」（真机 2026-11-03）。

## 0.9.44 — 退出游戏不再卡在「未响应」

- `DllMain` 的 `DLL_PROCESS_DETACH` 现在只置 `g_detaching` 标记再叫醒控制线程，控制线程看到标记直接 `return`，**不再调 `warp_uninstall()` / `warp_work_stop()`**。
- 原因：`MH_DisableHook` 要挂起游戏里所有其它线程才能回填原始字节，而进程退出这一刻系统正在拆线程（有的已进终止流程、有的卡在加载器锁里），挂起/恢复可能永远等不到回应 —— 表现就是点退出之后窗口卡住、报「未响应」。进程反正要结束，补丁与改写过的代码页由 OS 一并回收，退出时再补一次 DisableHook 没有任何收益。
- 这个卡死是长期问题（Windows 事件日志里 10 天内 50 多次 `Application Hang`，最早 2026-10-24），不是某一版引入的。**需要重装 `warp_host.dll`**。

## 0.9.43 — 启动器断开时自动放行软锁

- 新增钩子标志 `WARP_HF_SOFT_LOCK`（Python 侧 `HF_SOFT_LOCK = 0x08`）。宿主心跳过期转入 standalone 的那一刻，把带这一位的钩子的参数门改写成「放行」，并把这批数量写进 `launcher gone, standalone` 那行日志。
- 动机：换曲锁是 `vars[4]==1` 放行的设计。锁着的时候把启动器关掉，游戏自己的 `StartBGM` / `StopBGM` 会被永久丢弃 —— 下一场战斗直接没有 BGM，只能重开游戏。锁不该比驱动它的进程活得久。
- 拦截类钩子（抽卡、弹窗）**不加**这一位：启动器没了正该继续拦。所以这里不是「一刀切解锁」，而是逐个钩子声明。
- `audio.guard_hook_defs()` 的四条换曲锁钩子已加上该标志。**需要重装 `warp_host.dll`**（C 侧改动），Python 侧单独更新不起作用。

## 0.9.42 — 抽卡拦截支持 DLL 侧原生弹窗

- 新增 `Gacha.watch_native(host, allow_paid)`：把「拦 + 弹」整单交给宿主，`OnGachaSelected` 钩子带 `ACT_POPUP`，命中后由 `warp_fire()` 从本插件文案段里随机挑一句弹出来。这条路径全在游戏进程里完成，**启动器退出后 DLL 转入 standalone 仍然照弹**。
- 与 `on_buy` 的分工：`on_buy` 把决定权交给 Python（回调里想怎么弹怎么弹，但依赖启动器进程活着）；`watch_native` 只适合「命中即弹窗」，换来的是零线程、零轮询、零命令通道占用。
- 台词必须先 `host.configure(texts=[...])` 预载：宿主只在**该钩子的文案段**里随机挑，段为空就只有拦截、没有弹窗。
- `Gacha.hooks(allow_paid=True, native_popup=False)` 多一个开关；默认行为不变。

## 0.9.41 — 修复后台线程把命中数算到别的插件头上

- `_owner_of_caller()` 靠调用栈里的 `env.ADDON_NAME` 认插件。插件的后台线程（`Service` 的 auto/hit 线程、`Live` 的 pump、抽卡 `on_buy` 的 pump）没有 `scr.py` 的栈帧，于是回落到 `Host` 单例第一次构造时的 `addon_name` —— 也就是「最先载入的那个插件」。结果：`hits()` / `blocked()` 恒读 0，状态行的 `hook_total` 显示成别人的钩子数。
- 症状是「抽卡被拦住了、但永远不弹窗」：拦截发生在 DLL 侧（纯共享内存计数），Python 侧那个 0.25s 轮询线程却永远看不到计数变化，`handle_gacha` 一次都不会被调用。日志里表现为「命中 0 次 / 已生效 0 次」，而同一个 `owner_requested=` 在两个插件上显示同一个数字。
- 新增 `Host.bind_owner(owner)`：插件自己的后台线程开头认领身份，之后 `configure` / `push` / 计数全部算在本插件名下。`Service` 的 auto 线程与命中回调线程、`Live` 的 pump 线程、`Gacha.on_buy` 的 pump 线程都会调用。
- `Service.status()` 改为 `host.poll(owner=self.addon_name)`，命中回调计数改 `host.hits(method=..., owner=self.addon_name)`；`Live.status()` 传 `owner=self.owner`；`Gacha.blocked(host, owner=None)` 与 pump 里的两次读取都带上 `on_buy` 当场捕获的 owner。显式传 owner 与线程绑定互为保险，任一处漏了都不会再串到别人头上。

## 0.9.40 — 钩子表扩容到 128 槽（协议 v12）

- 辅段从 5 格扩到 101 格（主段仍 0..26 留给成就观测）。此前换曲锁自己占 4 条，再加一两个插件就满，「规则: 禁止浪费狂气」的抽卡拦截钩子整条被丢弃且只在日志里说一句，表现为插件静默失效。
- 容量告警改为「丢弃集合变了才打一次」。`_layout` 被 `hits` / `hook_status` 这类只读接口复用，抽卡插件的 0.25s 轮询会把同一批丢弃刷成每秒十几条。
- 协议 v11→v12：`WARP_MAX_HOOKS` 32→128 会让共享内存里钩子段之后的每个偏移都变，**DLL 与 Python 必须一起换**。旧 DLL 会被新版 Python 按版本协商判为「没活」，不会写错位内存。
- thunk 表（参数个数 0..9 × 128 槽）改为 `tools/gen_thunks.py` 生成 `src/warp_thunks.inc`，槽数再变时重跑脚本即可，不再是手抄 300 行。代价是 DLL 体积 280KB→941KB（全是 thunk 代码，未命中的页不会常驻）。
- 共享内存改成整块映射后自核尺寸，版本不一致直接报「宿主 DLL 与本插件的协议版本不一致（旧游戏进程里跑的还是旧 DLL，重启游戏即可）」。此前这类情况只会说一句「映射共享内存失败」，看不出根因；同一块映射的故障每个进程只提示一次，不再每秒刷屏。
- 弹窗失败不再静默：`host.popup()` 非「已执行」时打一行日志（含 DLL 回话与文案）；抽卡回调 `on_buy` 里的 handler 抛异常会记 traceback（10 秒限流一次）。这两处原本一个 `except: pass` + 一个丢弃返回值，正好把「拦下来了但没弹窗」变成完全无声的谜案。

## 0.9.39 — 音库预载去重与卡顿诊断

- 修复 IsLoadedBank 持续 False 时每次换曲重复提交同一音库双文件加载的问题。按游戏 PID + 进程创建时间缓存已完成提交；失败不缓存，重启/未知会话不复用，不宣称已验证 FMOD 驻留。音频引擎重置/外部卸载后可显式 invalidate_bank_cache。
- 音库与播放/停止串行，避免并发音频链互相改写共享字符串/单例临时槽；并发请求合并为一次预载。两个不同的 .assets.bank/.bank 文件仍各加载一次，不是磁盘写入。
- 增加单文件加载、预载总耗时/锁等待、停止/播放阶段耗时。跨进程等待不是 GPU/帧时间，不能仅凭调用耗时认定所有掉帧根因。首次加载仍可能同步执行于游戏线程，本轮不冒险更改未验证的 FMOD 加载参数。

## 0.9.38 — 保护附加曲停止入口与条件失效释放

- 补齐 BattleSoundGenerator.StopAddedBGM(STOP_MODE,bool) 拦截，与 StartAddBGM 的播放层配对；原有 StopBGM 仅保护主曲路径，不能替代附加曲停止保护。不改生产 DLL，不盲目全局阻断 FMOD。
- Live 锁安装结果检查四个必需入口是否全部分配，辅助槽被其他插件占用时返回 missing/ok=False，而非把 push 成功当完整配置成功；协议仍无法逐项确认原生安装。
- BGM 按当前有效条件维护锁：条件消失则后台解锁、停止临时曲并尝试恢复默认曲；低优先级规则只在当前活动条件已失效时可接替。转换边沿规则需保持目标 buff 存在，避免转换完成后下一回合错误解锁。同一有效规则不逐回合重播。
- 锁日志显式区分 guard 实际值与放行期望值，消除“0==1放行”的歧义。保留部分覆盖、共享槽容量与跨进程播放未验证的边界。

## 0.9.37 — 修复声明式换曲锁未编码与真实拦截诊断

- 修复 Host._write_config 忽略声明式 block/guard：audio.guard_hook_defs 虽声明阻断，原生却一直收到 flags=0、guard_var=-1。现与 Host.hook 的编码一致，保留现有 flags 与计数，不以每回合重播掩盖锁失效。
- 增加只读 bgm_lock_status：显示本 owner 实际分配的锁入口、flags、guard 当前值、hits/blocked 及缺失入口；不推配置/解析导出/发送游戏命令。协议没有逐入口安装状态，明确返回未验证，不把配置存在当安装成功。
- 自动回合、手动判定与换曲提交均输出结果/锁计数，锁开关写入不再宣称实际拦截成功。更正三入口覆盖全部回合换曲的无证据注释：旧版保护范围显著更广，当前仍部分覆盖；共享辅助槽容量、vars[4] 被五/六参命令覆盖及全局解锁窗口是已知边界。
- 新增真实共享配置编码/诊断测试及实际 MinHook guard 拦截回归通过；本轮生产改动仅 Python，无需替换生产 DLL，仍需真机多回合验证。

## 0.9.36 — 回合可靠投递与无人工换曲延时

- 移除 BGM 提交前 sleep(0.1)，仍用后台串行任务与 revision 取消过期请求；手动检测立即记录受理，读取快照和状态锁等待移到后台，所有退出分支都有独立于播报开关的日志。
- Live 回合 pending 仅由真实 hooks hits 建立，首次非零不丢弃，计数重置后可继续；快照失败保留待重试而非先消费事件，不以定时业务回调假装钩子正常。
- 同入口配置重推不再清除 hits/blocked，避免每次安装换曲锁或应用配置导致回合高水位倒退；不同入口/显式 reset 仍清零。
- BGM 战斗身份不再由动态单位名单推导；增援/死亡/短时缺读不清 active，按旧版整场优先级地板保持，战斗结束再重置，避免每回合重播与重复预载。

## 0.9.35 — 撤销额外的本地音库登记复查门槛

- 对齐旧版 preload_bank：初次查询已加载时跳过加载；否则双 bank 加载调用完成后继续播放，不再强求 IsLoadedBank 再次返回 True。该查询是否覆盖本地加载的登记语义没有确证，不能将 False 当作播放必然失败。
- 仍保留调用异常/超时失败中止，结果 verified=False；只记录预载调用完成，不声称已验证加载或出声。BGM 18 项回归通过，包含登记查询始终 False 仍继续 StopBGM/StartAddBGM，以及加载调用真失败不停止原曲。

## 0.9.34 — 对齐旧版音库 invoke 路径与引用参数 ABI

- 原生日志确认音库两次 void 加载已执行但加载后查询仍 False；文件实际存在，不能以桥接 rc0 认定成功。保留失败不停止原曲及加载后复查。
- runtime_invoke 与 direct 不能复用引用参数层级：新增 invoke 参数转换，String/对象直接传对象指针，值类型/out 参数仍传地址；构造函数路径同步修复，direct 行为不变。
- 音库查询及预载显式选择独立旧版使用的 runtime_invoke；更正旧版从不 invoke 的错误注释。调用日志记录方法名及通道，Python 记录 bank/路径/大小/前后结果。
- 新增原生 fake invoke/ctor/实际 direct 参数兼容回归，全部原生回归通过；BGM 离线回归 18 项通过。此修复不等于真机确认出声。

## 0.9.33 — 移除历史调用白名单与空闲场景退避

- 删除 Host.call 的方法名白名单准入；unsafe 仅保留为兼容参数，不再以未经证实的历史崩溃推断阻断音库预载。保留对象槽、签名及参数校验，不能将准入视为实际播放或原生安全保证。
- 场景轮询先检查连接阶段、对象槽与在途命令，仅采样公开接口需要的三个字段；任一读取失败立即中止并指数退避，未知场景不误触离战事件。
- 命令等待日志首次保留，重复等待合并并定期报告数量；不清空或覆盖在途请求，不用延长超时掩盖异常。

## 0.9.32 — 命令通道串行化与非阻塞初始化

- 真机确认 SoundManager 静态 API 读取成功；音库查询等待期间 READ 请求持续覆盖单槽命令。新增进程内全局 RLock，覆盖提交、代读链准备与返回值解码，跨 Host/插件共享，避免仅锁序号仍读错结果。
- 超时请求未完成前不再覆盖下一请求；日志记录 seq/type/ack/result 区分未领取与执行中超时。
- Host.call(ret='bool') 返回真正 bool，不再返回 0/1 导致音库 is True / is False 判定失效。
- Live 回合注册只登记并启动后台，取消初始化同步 _push / ensure_exports；后台就绪前不访问共享配置。Service 手动注入请求也只排入后台，不在启动事件（创建游戏进程之前）等待游戏或模块。

## 0.9.31 — 静态单例读取与正常健康日志

- 修正 il2cpp_field_static_get_value 原型：实际是 (FieldInfo*, out*) 两参数，非 (klass, field, out) 三参数；错误原型是旧 API 读取 AV 的具体 ABI 缺陷。
- 静态字段读取恢复运行时 API，与独立旧版一致；删除 Class+0xB8 / FieldInfo+0x18 的猜测偏移路径。本次真机日志 off=0、sf 可读但 val=0，不能据此认为单例未初始化。
- 原生回归新增继承字段的 API 读取和空单例失败覆盖；未取得真实实例时仍保留原曲，不盲目播放。
- 健康日志将全局安装数和本插件请求数分开显示，不再出现误导性的 hooks=24/4；启动器日志分类支持 error=0 等号零计数，真实失败仍为 ERROR。

## 0.9.30 — 延迟启动重连、回合重复调用安全与诊断

- Service 持续等待游戏并在注入失败、进程退出/重启后重试，不再等待超时后静默退出；以目标进程实际加载的 DLL 模块而非 Python 写入的心跳判断是否已注入。
- Live 复用同一个 Host，不再用空配置重建同 owner；后台配置推送显式绑定线程本地 owner，避免不同插件互相覆盖。
- 单插件卸载不再关闭全局共享 Host；停止超时保留在途线程及映射，避免释放后访问。
- 原生装配签名只包含入口身份，不将 ONCE 运行时旗标纳入；热重装保留 trampoline、稳定复用物理槽，命令通过原子锁领取，BUSY 先于 ack 发布。
- GC handle 的函数指针返回值/参数同步改为 uintptr_t，修复仅扩大句柄数组但调用原型仍截断高位的遗漏。
- 恢复唯一、返回 tuple 的 ensure_bank：按旧版逻辑使用绝对安装路径预载两个 bank；失败保留原曲。命令执行成功明确标记 verified=False，不冒充实际出声验证。
- Python 输出即时 flush，新增 warp_python.log 轮转日志，包含时间/PID/线程；后台异常记录完整 traceback，注入错误包含 Win32 阶段及错误码。
- 新 DLL 必须在游戏进程完整退出后使用；不能对已加载旧 DLL 的游戏热替换验证。

## 0.9.27 — 换曲锁：guard 钩子拦住「回合结束盖回默认曲」

- BGM 打通后（0.9.26 静态链）游戏每回合结束把曲子盖回默认 —— 照旧插件
  `block_game` 的哲学补上锁：`StartBGM` / `StartAddBGM` / `StopBGM` /
  `TryStartBattleBgmByName` / `TryResumeBattleBgm` 五个入口 `block=True`
  挂钩，锁着时游戏想换/想停一律丢弃，FMOD 实例不中断、不重播。
- **guard 放行机制**：钩子带 `guard=(vars[4], 1)` —— 槽等于 1 时彻底放行。
  于是「解锁 → 放曲 → 上锁」只是插件先写 `vars[4]=1` 再直调、放完写回 0，
  锁开关是一次共享内存写入，不用每回合重推钩子表，也绕开了旧插件
  `own_call()` 那套「自己的调用要放行」的复杂度。
- py 侧：`Host.set_var(index, value)`、`audio.install_guard_hooks()` /
  `audio.lock()`、门面 `game.bgm_lock_install()` / `game.bgm_lock(allow)`。

## 0.9.26 — CALL 双通道：`~i` 标志走 runtime_invoke（泛型共享方法专用）

- **真机定案**（0.9.25 日志版探针 `test/_v925_probe.py`）：`SingletonBehavior<T>::get_Instance`
  直调时方法找到、methodPointer 验证通过、**调用本身 AV** —— 共享泛型代码的
  隐藏参数要 RGCTX，直调传的 MethodInfo* 被拿去当 RGCTX 解引用，必死。
- `CALL` 文本尾部支持 `~i` 标志：走 `warp_safe_invoke`（invoker_method 转发器
  正确处理泛型上下文；0.9.23 真机 get_Instance invoke 成功拿到过单例）。
  普通类方法保持 methodPointer 直调（旧插件姿势）。AV 由 worker 舱 VEH 接住，
  只记一次 `recovered`，进程不死。
- py 侧 `Host.call(..., via="invoke")`；值类型返回按 boxed 对象 +0x10 解包。

## 0.9.22 — GC 句柄回归（64 位）：三次「IsLoadedBank 崩溃」同根定案

**结论先行**：0.9.18 / 0.9.19 / 0.9.21 三次 `IsLoadedBank` 崩溃（同形栈
`runtime_invoke → AV`）真因**不是重载匹配**，而是 **`make_str` 造的字符串没有
GC 根**。0.9.15 拆掉句柄后，对象槽里是裸指针，而共享内存 MAP 不在 il2cpp GC
的扫描范围里 —— 下一次 GC 就把字符串回收，随后的 `call` 拿到悬空指针直接崩。
0.9.21 的「本机没有 `IsLoadedBank(string)`」结论**作废**：那是 LIST 输出缓冲
残留造成的误读，dump.cs:571721 明确有两个重载，`sig='S'` 的 typed 匹配一直
是对的。

- `warp_slot_put` 恢复句柄路径（`gchandle_new` / `gchandle_free`），句柄表
  `g_gc_handles[]` 从 `unsigned int[32]` 改为 **`uintptr_t[]`**：0.9.15 拆句柄时
  误判的「free 会崩」真因是 32 位截断 —— Unity 6（Boehm 64 位）的句柄是
  pointer-sized，截断后的值传回 `gchandle_free` 才 AV。现在 free 的是完整
  64 位、由我们自己 new 的句柄，恒安全。
- `warp_cmd_list` 输出缓冲改整块 `memset`（原来只清 `out[0]`，上一次 LIST 的
  残留行还在，py 侧按 `\0` 切分会切出 `m.Boolean)->S` 这类碎片行）。
- 事件 cache 落槽（`warp_action.c` 的 `warp_slot_put(...,0)`）行为不变；
  `MAKE` / `STR` / `CALL` 返回值落槽挂强句柄，`RELEASE` 走 put(NULL) 自动解句柄。

## 0.9.21 — LIST 标注签名匹配 + 沿基类链列方法

- `LIST` 命令支持 `"类名::方法名|签名串"`：除列出每个重载，还在**会被 `call(sig=...)`
  选中的那一个**后面标 ` [match]`。纯元数据遍历，不 invoke —— 用它就能在不动游戏
  的前提下回答「这个签名到底挑到了哪个重载」。
- `warp_cmd_list` 沿 `il2cpp_class_get_parent` 往上走最多 8 层：原来只列本类声明的
  方法，`SoundManager::get_Instance` 这类继承来的 getter 永远列不出来（`call` 能调到
  是因为 `class_get_method_from_name` 会查基类，两条路径的行为本来就不一致）。
- `il2cpp_class_get_parent` 早在 15 项导出时代就有（index 12），本次只是把 LIST 用上，
  导出表没有变动。
- 顺带记一条实测结论：**本机版本 `SoundManager` 没有 `IsLoadedBank(string)`**，
  只有 `IsLoadedBank(UnityEngine.AddressableAssets.AssetReference)`。所以「先查音库
  是否已加载」这个思路在本版本走不通，别再用它。

## 0.9.20 — 新增 LIST 诊断命令：只读方法签名，不再拿游戏试错

`IsLoadedBank` 经 `runtime_invoke` 必崩，而它有两个 1 参重载（`AssetReference` /
`string`）。v10 的类型匹配看起来对，但每次验证都以「游戏崩了」结束 —— 这种靠赔一次
重启来排除变量的方式不可接受，所以加了一条**只读**诊断通道。

- 新命令 `WARP_CMD_LIST`（8）：给 `"类名::方法名"`，宿主遍历 `class_get_methods`，
  把每个重载拼成 `Name(参数类型,参数类型)->返回类型` 写进 MAP 尾部的命令缓冲
  （`WARP_CMD_BUF_*`，4×64=256 字节），py 侧 `read_buf(0)` 取回。
- 只调元数据接口（`class_get_methods` / `method_get_name` / `method_get_param_count` /
  `method_get_param` / `method_get_return_type` / `type_get_name`），**绝不 invoke**。
- py 侧 `Host.list_methods(name, timeout)`。
- 附 `test/_v10_list.py`：一次列出 `IsLoadedBank` / `LoadBankFromLocal` /
  `TryCreateInstance` / `StartAddBGM` / `TryStartBattleBgmByName` / `ApplyBGMData` 的重载。

## 0.9.19 — 对象参数传槽号，修掉 64 位指针被截断

`WARP_HEADER.vars` 是 8 个 **32 位**整数槽，而 `call(..., args=(('slot', 27),))` 往里面塞的是
64 位对象指针 —— 高 32 位在写进共享内存时就丢了。游戏侧拿到的是截断后的野指针，
访问其字段即 AV。

真机表现：`IsLoadedBank` / `LoadBankFromLocal` 一调就「方法抛了异常」或直接超时，
随后进程崩，崩溃栈永远是 `hk_warp_pump → warp_pump_commands → warp_cmd_call →
warp_safe_invoke+0x22`（`call *0x30(%rax)` 即 `runtime_invoke`）。看起来像「调游戏方法
就会崩」，实际是参数根本没传对。

- C 侧 `warp_cmd_build_params` 的 `WARP_CMD_ARG_P` 分支：`vars[i]` 现在按**对象槽号**
  解释，指针由宿主侧 `warp_objects()[v]` 查表取出（越界返回 `BAD_ARGC`）。
- Python 侧 `Host._pack_args` 的 `('slot', n)` 改为传真槽号，不再传真指针。
- 教训：共享内存里跨进程传的东西，先问清楚「这个字段有多宽」，别假设 C 的 `int` 装得下指针。

## 0.9.18 — 协议 v10：按参数类型选重载

**这次是「防崩」而不是「加功能」**：0.9.16/0.9.17 三次把游戏打崩，根因
都是**同参数个数的重载选错**。

### 重载歧义是病根
`SoundManager.IsLoadedBank` 有 `IsLoadedBank(AssetReference)` 与
`IsLoadedBank(string)` 两个 1 参重载。宿主原来只按「名字 + 参数个数」找
方法（`il2cpp_class_get_method_from_name`），必然挑到第一个 —— 把 C 字符串
当对象指针传进去，崩在 GameAssembly 内部。

### v10 的做法（照旧插件 BattleBGMExtend 的 `method()`）
- 新增 7 个导出：`il2cpp_class_get_methods` / `method_get_name` /
  `method_get_param_count` / `method_get_param` /
  `method_get_return_type` / `type_get_name` / `il2cpp_free`
  （`WARP_EXPORT_COUNT 15 → 22`，MAP 178064 字节）。
- `warp_find_method_typed()` 遍历类的全部方法，名字、参数个数、每个参数的
  类型名三重比对才返回；`il2cpp_class_get_method_from_name` 退为兜底。
- `Host.call(..., sig=...)` 传类型串，写在命令文本的 `|` 之后：
  `S`=String `B`=bool `I`=int `F`=float `L`=long `D`=double `V`=void，
  `O`/`?` 不校验，末尾 `&` 表示 byref。
  例：`sig="S"`、`sig="S,B,B"`、`sig="S,FMOD.Studio.EventInstance&"`。

### 音库加载彻底关掉
`LoadBankFromLocal` 对已加载的 bank 重复调用会崩（连 `Master.strings.bank`
都崩）。白名单里**永久移除** `SoundManager::LoadBank` / `LoadBankFromLocal`；
`audio.ensure_bank()` 改成只查 `IsLoadedBank(string)`（`sig='S'`），
没加载就返回失败，交给调用方决定。

# WarpHook 更新记录

这里只记 WarpHook 自身的改动。启动器本体（`functions/`、`web/`）的改动不在这个文件里。

看完整历史：`git log --oneline -- addons/WarpHook/`

## 0.9.17

协议 **v9**：命令通道能接 out 参数了 —— 值类型返回值（FMOD 的
`EventInstance&`）终于能传出去。这一版把「换 BGM」补成跟旧插件一样的四步。

**一、命令的 out 参数缓冲（`('buf', n)`）。**

有些游戏方法要一个可写的值类型落点，`SoundManager.TryCreateInstance(string,
out EventInstance)` 就是。il2cpp 的 `runtime_invoke` 要求那个参数直接指向内存，
而插件进程没法往游戏堆里塞一块（也没法替它分配）。做法是把 MAP 尾部开 4 块
64 字节缓冲（`WARP_CMD_BUF_OFFSET`），参数类型多一个 `'m'`：C 侧把
「MAP 基址 + 块内偏移」当参数传进去 —— 共享内存在游戏进程里本来就是可写的，
游戏写进去，Python 侧 `read_buf(n)` 读同一块。

**二、`audio.try_create`：换曲前先验名字。**

旧插件的 `switch_rule` 在停原曲**之前**先调 `TryCreateInstance`，失败就报
「Cannot create BGM; original music retained.」直接返回。我们之前没这步，
于是曲名拼错时先停掉原曲、`StartAddBGM` 再静默失败，玩家只剩静音。
现在 `audio.play(..., check=True)` 默认走预检，名字无效就不动原曲。

**三、一个反直觉的取证结论。**

`Battle_Cp9_Boss_10` 这类名字**不是 FMOD 事件名**：遍历全部 `.bank`（867 个）
零命中，只在 `.assets.bank` 里以 `Battle_Cp9_Boss_10_AR` / `_MR` 的形式存在
（那是音频资源名）。`BGM_Default_S7_3.bank` 里真正的事件名是 `Battle_1_0`、
`Battle_2_S1` 这种。所以曲名要从 bank 里取，不能照抄规则表。

## 0.9.16

协议 **v8**：钩子能改参数了 —— 从「看着游戏做事」变成「改掉游戏要做的事」。
另外放开音频方法的直调白名单（0.9.15 已证明崩点是句柄不是 invoke）。

**一、钩子参数改写（`rewrite=`）。**

`Host.hook(..., rewrite=(参数序号, 槽号))`：命中时把第 N 个参数换成对象槽
里的指针，再照常调原函数。槽里通常先放一个 `make_str` 造好的 il2cpp String，
于是「游戏要放 A 曲」变成「游戏放 B 曲」，全程不调游戏方法。

C 侧只在 thunk 里替换一个形参，不构造任何对象；String 的归属仍在 Python 侧。
MAP 尾部追加 `WARP_REWRITE[32]`（8 字节/条），前面所有偏移不动。

**二、`audio.play` 解禁。**

白名单加入 `BattleSoundGenerator` 的 `StartAddBGM` / `StopBGM` /
`StopAddedBGM` / `StartBGM` / `PauseBGM` 与 `SoundManager::StopBGM`。
`allow_unsafe` 参数随之取消 —— 换曲走旧插件同一套三步顺序，不再需要逃生门。

## 0.9.15

0.9.14 的白名单拦住了「乱调游戏方法」，但白名单内第一条真机连调就崩了
—— 崩点不在游戏方法里，在我们自己写槽的句柄回收上。

**一、对象槽不再挂 GC 句柄（崩溃修复）。**

现象：`host.call("BattleObjectManager::get_Instance", ret="ref", out_slot=28)`
第一次成功，第二次起 `失败(-1)`，随后整条命令通道超时、游戏崩。

`Player-prev.log` 的栈把范围缩到 `warp_slot_put`：

```
warp_slot_put.part.0+0x3F   <- call il2cpp_gchandle_free
warp_cmd_call+0x31F
warp_pump_commands+0x164
hk_warp_pump+0x36
GameAssembly (gchandle_free 内部)
```

即「往同一个槽写第二次」时，先解掉上一次挂的强句柄，`gchandle_free`
在 GameAssembly 内部炸了。句柄本身不可信，这条路径整段关掉：对象槽
只存裸指针。槽里装的都是长命对象（场景单例、战斗单例）和当场用掉的
临时对象，不需要强引用保护。

**二、命令结果加 BUSY 哨兵。**

`warp_pump_commands()` 是先记 `cmd_ack` 再执行，而 `cmd_result` 要到执行
完才写。py 侧一看到 ack 到位就把上一条的旧值当结果读走 —— 这就是那次
第二次调用返回 `失败(-1)` 的直接原因。现在取走命令时先写
`WARP_CMD_RES_BUSY`(-2)，跑完再写 rc；py 侧遇到 BUSY 继续等。

## 0.9.14

`Host.call()` 这条路本身就是风险源 —— 这一版不再试图「保护」它，而是
默认不让它走。另外补掉 0.9.12 引入的一个重装回归。

**一、`Host.call` 改白名单。**
真机 18:08 / 18:21 / 18:44 三次崩溃全部源于「插件调了游戏自己的方法」。
现在 `call()` 只放 `SAFE_CALLS` 里的四条：

- `BattleObjectManager::get_Instance`
- `GlobalGameManager::get_Instance`
- `BattleSoundGenerator::IsBattleBgmPlaying`（只读 getter，实测 0.02s）
- `BattleSoundGenerator::get_CurrentBgmIndex`（同上）

其他方法一律返回 `未在安全白名单（...）`，要试必须显式 `unsafe=True`。
`audio.play()` / `stop()` / `pause()` 内部那几个换曲调用已标好 `unsafe=True`。

**二、VEH + `longjmp` 彻底废弃。**
0.9.12 的异常保护在真机上的表现是：接住第一击之后游戏还能活一分多钟，
然后崩在完全无关的地方 —— `Player.log` 里整条栈上一个 `warp_host` 帧
都没有。原因是 `longjmp` 跳过了 il2cpp 的托管栈展开，运行时状态变脏，
最后由游戏自己踩到。

托管异常本来就通过 `&exc` 正常返回，不需要插手；原生访问违例拦下来也
救不回来，只会把状态弄得更烂。所以 `warp_safe_invoke()` 里的 VEH 注册
改成 `if (0)` 关掉，只保留直调 + `exc` 检查。

**三、修 0.9.12 的重装回归：`s_mh_ready` 没复位。**
`warp_uninstall()` 里 `MH_Uninitialize()` 之后忘了清 `s_mh_ready`，于是
第二次重装时 `warp_mh_ensure()` 看见标志还是 TRUE 就直接返回，而 MinHook
其实已经反初始化 —— 结果 23 条钩子全部 `hook: create failed`，整张钩子表
死掉（含成就），只能重启游戏。真机 18:35 撞到。现在 `MH_Uninitialize()`
后面紧跟 `s_mh_ready = FALSE;`。

## 0.9.13

`Host.call()` 依然能弄死游戏 —— 0.9.12 的异常保护有个真 bug，而且
`StartAddBGM` 本身就不是能安全调用的方法。

**一、0.9.12 的 VEH 没认线程（真 bug）。**
`AddVectoredExceptionHandler` 是进程级的，`s_invoke_depth > 0` 时任何线程
的任何访问违例都会被 `longjmp` 到主线程的 `jmp_buf` 上 —— 拿别人的栈跳回
自己的帧，两层栈一起坏掉，于是第一击被接住了、几百毫秒后进程还是死
（`Player.log` 里栈是 `hk_warp_pump → warp_pump_commands → warp_slot_put`，
全是无辜的路过代码）。

- `warp_safe_invoke()` 记录 `s_invoke_tid`，VEH 里 `GetCurrentThreadId()`
  不一致就 `EXCEPTION_CONTINUE_SEARCH`。

**二、`StartAddBGM` 确认不能调。**
就算异常保护修好，它内部对 FMOD 实例状态的操作也会把进程带走。所以
`audio.play()` 现在**默认直接拒绝**（`ok=False`，不再发命令），要冒险得
显式传 `allow_unsafe=True`。

只读的 `audio.is_playing()` / `audio.current_index()` 是安全的，实测
`0.02s` 返回（`IsBattleBgmPlaying → 1`、`get_CurrentBgmIndex → 1`）。
真要做 BGM 替换，得走「钩住游戏自己的换曲调用、替换字符串参数」那条路，
需要协议支持字符串参数 —— 还没做。

## 0.9.12

修三件事，都是 BGM 真机验收时暴露的。

**一、`Host.call()` 能把游戏打崩 —— 现在打不动了。**
0.9.10 的 `audio.play` 直接 `runtime_invoke` 了 `StartAddBGM`，在非战斗场景下
它内部碰 FMOD 的句柄会访问违例，整个游戏进程直接消失（`Player.log` 栈顶三帧
全在 `warp_host`，反查到 `warp_cmd_call` 里 `call *0x30(%rax)`，即
`g_ic.runtime_invoke`）。插件一个调用就能崩掉用户的游戏，这是不能留的。

- `warp_cmd.c` 新增 `warp_safe_invoke()`：用 `AddVectoredExceptionHandler`
  只接管「我们正在 invoke」这个窗口里的异常，`longjmp` 回来变成一次失败返回；
  正常路径零开销。`warp_cmd_call` 与 `warp_probe_int` 都改走它。
- `audio.play()` 新增 `require_battle=True`：先确认 `sceneState == 1`（战斗）
  再放，不在战斗里返回 `{'ok': False, 'reason': '不在战斗场景'}`。

**二、装配阶段「类还没加载」的钩子槽现在会重试。**
il2cpp 的类是懒加载的，DLL 在 `engine ready` 就装配，那会儿
`BattleObjectManager` 还不存在 → `hook: class not found` → 该槽一辈子装不上，
插件表现成「逻辑不执行、也不报错」。BattleBGMExtend 的回合钩子就是这么丢的。

- 新增 `warp_retry_hooks()`，主循环每 2 秒补一次未装上的槽，装上打印
  `hook installed (late)`。
- MinHook 初始化提成 `warp_mh_ensure()`，重试路径也能确保它已就绪。

**三、`StartAddBGM` 只能点在战斗里这件事写进文档。**
`audio.py` 的模块注释与 `play()` 的 docstring 都写明时机约束。

## 0.9.11

修掉「重载插件时启动器整个消失」的崩溃（没有 traceback，日志停在
`载入插件 WarpHook...` 那一行）。

根因不在载入，而在**上一步的卸载**：`on_unload()` 会解除共享内存映射，可
`Live` / `Service` / `gacha` 起的后台线程只收到 `_stop.set()` 就没人等了。
线程下一轮 `host.beat()` / `host.read()` 访问的正是刚被解除映射的那块地址 ——
访问违规发生在后台线程，主线程日志已经往前走了几行，所以看起来像
「载入时崩」。没开游戏也会崩，因为 `Host.block()` 会自己建映射。

- **`Host.close()` 新增 `_closed` 标记**，关闭后 `block()` 一律返回 `None`。
  这样还在跑的线程拿到的是一次立刻返回的 `False` / `None`，不会再碰已释放的地址，
  也不会把映射重新建起来（只置 `_block=None` 是拦不住的，`block()` 是惰性打开的）。
- **`Live.close()` / `Service.stop()` 先 `host.close()` 再 join 线程**（5 秒）。
  顺序很关键：先关视图，线程里正在跑的 `scene()` 一次十几个字段本来每个都要等
  命令通道超时，关掉视图后立刻返回，join 才等得及。
- **`GachaWatcher.stop()` 也 join**。
- 新增复现脚本 `test/_reload_crash.py`：同一进程内模拟启动器
  `reload_addons()` 三轮（载入 WarpHook + BattleBGMExtend → 卸载 → 删
  `sys.modules` → 再来一轮），修复前稳定 `EXIT=139`，修复后三轮全过。

## 0.9.10

给插件「放一首 BGM」的能力，并把 `BattleBGMExtend` 从自带 DLL 的老插件移植成
纯 WarpHook 插件。

- **新增 `warphook/audio.py`**：`play(host, name)` / `stop(host, restore=True)` /
  `pause(host, value)` / `is_playing(host)` / `current_index(host)`。
  播放序列照抄老插件的成功路径 —— `BattleSoundGenerator.StopBGM(0, 0)` →
  `StartAddBGM(短名, STOP_MODE=1, 0)`，短名是 `event:/BGM/Battle/` 之后的部分
  （`StartAddBGM` 收的是短名，不是完整 event 路径）。
- **新增 `warp.audio` 命名空间**（给要自己拼序列的插件）与 **`game.bgm()` 门面**
  （`bgm/bgm_stop/bgm_playing/bgm_index`，默认等宿主就绪再发，和 `popup` 一致）。
  `Live.wait_ready()` 从 `popup` 里抽出来，两者共用。
- **`BattleBGMExtend` 移植版（2.0.0）**：删掉自带 `battlebgmextend.dll` 与
  `il2cpp-api-names.txt`，只留 `rules.json` + `icon.png`，靠 `requires: ["WarpHook"]`
  取能力。触发侧从「钩 `BuffDetail.RightAfterGetAnyBuff` + `TLS`」。改成
  `game.on_round_start` + `Unit.buff()`，9 条规则与四种条件原样保留，
  换战斗自动清状态，战斗结束 `bgm_stop`。
- 行为差别写在插件里：`has_buff()` 是「buff 在列表里」而不是
  `HasActivatedBuff` 的「已激活」，判定用 `stack > 0` 近似。
- **没有搬的部分**：老插件那套 30 多个音频方法的「锁定」（防止游戏把曲子切走）
  与 bank 预加载。附加曲会不会被游戏自己的换曲逻辑掐掉，要靠真机验证，
  如果会，走重放而不是拦截。

## 0.9.9

协议 **v7**：让插件能用「一行调用」读游戏对象。三件事——读链加宽、命令通道
代读、高层门面。

- **读链 4 跳 → 8 跳（`WARP_READ` 48B → 80B）**。「遍历 → 单位 → 模型 →
  状态 → 血量」刚好 4 跳，一步富余都没有；buff 名字那条要 6 跳，4 跳进不去。
  加宽后一条链能从头走到尾。`WARP_MAP_BYTES` 172928 → 177104（前面所有偏移
  不变，只在尾部追加），`HOST_VERSION`/`WARP_VERSION` = 7，`host_alive` 按
  `version≥7` 拒绝旧 DLL。
- **新增命令 `CMD_READ = 7`（代读）**。Python 把一条 `WARP_READ` 写到 MAP 尾部
  的 `代读链`（`WARP_CMD_READ_OFFSET`），连同对象槽号发命令，DLL 在游戏主线程
  跑 `warp_read_chain`，值写 `vars[6]`、遍历链活跃数写 `vars[7]`。
  `warp_read_chain` 去掉 `static` 供 `warp_cmd.c` 调用。**为什么必须代读**：
  插件在启动器进程，裸读游戏地址必崩（0.9.8 实测 exit 139）。
- **`Host.read(slot, chain, kind, detail=False)`**：一次同步往返读一个值，
  真机 20–40 ms，不占钩子槽、不用重装钩子表；`read_object()` 改走它
  （保留 `read_local()` 给同进程诊断）。
- **新增 `warphook/fields.py`（字段表）**。类名 + 字段名 → 读链，偏移只在这一处
  记；每条带 `verified`（真机验过没有）与 `note`（踩过的坑）。覆盖
  BattleObjectManager / BattleUnit / BattleUnitModel / CharacterState /
  GlobalGameManager / BuffDetail / BuffModel / BuffStaticData。
- **新增 `warphook/objects.py`（对象门面）**：
  `bind_manager()` / `units()` / `unit(i)` / `snapshot()` / `count()` /
  `scene()`，`Unit` 有 `instance_id()/hp()/max_hp()/mp()/speed()/alive()`。
  双轨设计：底层 `hook(reads=...)` / `Host.read(slot, chain)` 原样保留，
  门面与底层共用同一个 `_encode_read`，不存在两套翻译表。
- **`_encode_read` 抽成共用函数**。钩子表装配与命令代读原先各写一份读链编码，
  现在只有一份（dict 步缺省值漏改过一次，就是这么漏的）。
- **`env.py` 版本号改成读 `addon_info.json`**。原先硬写 `"0.9.6"`，
  `addon_info.json` 已经 0.9.8 了日志里还播 0.9.6 —— 又一个「同一常量抄两份」。
- **`warp_layout.h` 加编译期尺寸校验**：`sizeof(WARP_READ) == WARP_READ_SIZE`、
  `WARP_READ_STEPS == 8` 不符合直接编译失败，不让「布局漂移」跑到真机上变成
  「数不对但不报错」。
- **真机首次接线暴露的两个坑（都已修）**：
  - **`actions` 缺省值原本是 `WARP_ACT_POPUP`**。声明式 dict 路径没写
    `actions` 的钩子一律变成「弹窗动作」——真机实测：装了条每帧的
    `GlobalGameManager.FixedUpdate`，DLL 每帧刷 `fire actions (1)` 与
    `popup: empty text`（游戏里每帧弹一次空窗）。缺省改 **0**，要动作用显式
    写。既有插件（AutoBoom / gacha）本来就显式写 `'actions': 0`，未受影响。
  - **声明式 dict 路径不认 `cache=(arg, 槽)` 元组**，只认平铺的
    `cache_arg`/`cache_slot`，于是 `bind_manager()` 传的 cache 被静默丢掉，
    钩子装上了、对象槽永远空。现在两条路径同一套语义。
- **命令泵入口是保留位**：`GlobalGameManager.FixedUpdate` / `Update` 由宿主
  自己钩来跑命令泵。插件也钩它的话 `warp_target_taken` 会让泵找不到落点，
  日志是 `pump: no free entry point, cmd channel off`，`CMD_READ` 全线失效。
  现在装配时遇到这两个方法会打 warning；场景对象改由泵每帧缓存在
  **对象槽 29**（`WARP_SLOT_SCENE`），`bind_scene()` 只等不钩。
  对象槽 30/31 是每帧回调保留位（`"SKT1"` 魔法值 + 函数指针），别占用。
- **字段表扩到 8 类 62 字段**（`warphook/fields.py`）。原先只有十几个「够用就行」
  的字段，现在按 dump.cs 把 `BattleUnitModel`(37) / `CharacterState`(26) /
  `GlobalGameManager`(13) / `BattleObjectManager`(13) 的字段全收了；每条带
  `verified`，`fields.unverified_names(cls)` 一次列出「还只是照 dump 抄的」。
  抽取工具 `test/_dump_fields.py`（大文件必须用 bash grep，ops_grep 在 81 MB
  的 dump.cs 上匹配不到东西）。
- **`Unit` 门面扩了属性和扫描**：`is_panic()/is_break()/is_low_morale()/
  hp_ratio()/buff_count()/buff_id(i)/buff_ids()/scan()`，以及
  `objects.scan_class()` / `objects.scene_full()`。`scan()` 把一个单位的
  BattleUnitModel + CharacterState **全部 63 个字段**读一遍，是摸底工具
  （每字段一次往返，整场要十几秒），不是业务接口。
- **buff 名字只有指纹**：`buff_id(i)` 走 8 跳正好用满链长，落点 `kind='text'`
  给的是 il2cpp string 的数字换算而不是原文；要原文得等协议 v8 支持
  「读 UTF-16 到文本区」。
- **新增 `test/_v9_scan_all.py`**：一条命令扫出「当前场景全部对象与属性」
  （探协议/构建戳 → 抓 manager → 场景全字段 → 逐单位 63 字段 + buff 指纹，
  可 `--json` 落盘）；`test/_v9_fields_check.py` 离线校验字段表结构与链长
  （不超 8 跳）。

- **门面层（0.9.9 补）**：`objects.Access` / `Unit` / `Buff`。`game.access(host)`
  → `acc.get_obj(id=1)` → `u.hp` / `u.sp` / `u.identity` / `u.is_panic` /
  `u.buffs[i].name·stack·turn`；`u.get_pro("origin_id")` 走别名表，
  `u.props()` 一次拿 62 个字段。底层 `read()` / `fields.read_chain()` 不变。
- **ObscuredBool 解码**：`_isDead/_isPanic/_isBreak/_isLowMorale` 分两次读、
  按 byte 解（`hidden ^ key`），假码 `0xB5`、真码 `0xD5`；C 侧 `kind='obscured'`
  按 ObscuredInt 解会恒 181。
- **buff 明细**：`BuffInfo._stack@0x6C`（强度/层数）、`_turn@0x70`（次数）、
  `_maxStack@0x64`、`_maxTurn@0x68`；名字原文走一次跨进程读（`access.reader()`）。
- **buff 英文 ID（`Buff.key`）**：`BuffInfo._name` 只是本地化显示名（"呼吸法"），
  插件判断 buff 要用 `BuffStaticData.id@0x18` —— 真机值如
  `BurningWoundYisangMask` / `Breath` / `Combustion` / `Protection`。
  门面：`b.key` / `b.icon`(iconId) / `b.type_id`(BUFF_UNIQUE_KEYWORD) /
  `b.has("Breath")`、`u.has_buff("Breath")`、`u.buff("Breath")`（英文 ID 与
  中文名都认）。`BuffStaticData` 同时补了 `_id/iconId/buffClass/buffType/
  attributeType/totalStack/stackLimitPerTurn/maxStack/maxTurn`。
  `Unit.buff_id(i)` 的 8 跳末端从 `name` 改指英文 ID；要原文用 `Buff.key`。

## 0.9.8

0.9.7 上真机后必修的一轮：**il2cpp 的 Dictionary 字段序和 .NET 参考源码不一样**，
以及几处「只在真机才暴露」的装配/诊断问题。

- **字典字段序纠错（真机实测）**。0.9.7 按 .NET reference source 把 freeCount
  读在 `+0x2C`，il2cpp 实际是
  `buckets@+0x10 / entries@+0x18 / count@+0x20 / freeList@+0x24 / freeCount@+0x28 /
  version@+0x2C`（freeList=-1 表示无死坑）。读错一个字段的直接后果：
  `count - freeCount` 读到的是 `count - version`，负数 → `dict_count` 恒 0、
  遍历轮数也错。涉及 `src/warp_action.c`（`warp_dict_nth_value`、
  `warp_count_dict`）、`warphook/base.py`（三处）、`src/warp_layout.h` 注释、
  `DESIGN.md`。**教训：单元测试用同一份错误假设伪造内存，所以全绿也说明不了对
  ——「测试绿≠对」第二次应验。**
- **批去重真机验证通过**。连续三个回合不击杀、字典内容完全不变时，只有第一个
  回合投递 3 条事件，后两回合整批被吞（`head` 因成就钩子继续涨，
  hook 自己的批不再出现）。去重位 `HF_DEDUPE`（0x04）必须显式打开，
  没开时引擎只做单值去重、每回合全量重投——这是行为边界，写进 DESIGN。
- **新增 `warphook/remote.py`（跨进程读链）**。`base.read_chain` 走本进程
  `ctypes.from_address`，拿游戏地址去读必然段错误（实测 exit 139）；诊断脚本
  从外部进程验证读链时改用 `RemoteReader`（`OpenProcess`+`ReadProcessMemory`，
  支持 dict/dict_val/list/array 与 sum/count/dict_count/text/obscured 落点）。
- **`host_alive` 修 standalone 误判**。启动器退出后心跳没人写，age 动辄几十万
  毫秒，「心跳新鲜」判据把活着的宿主判成死的；现在心跳过期时若
  `standalone=1` 且 `hooked>0` 也算活。
- **构建戳**。`warp_host.c` 启动时写
  `build <__DATE__> <__TIME__> proto v<N>`，`host.py` 新增 `host_build()`
  从日志尾部读回来。此前编译产物落在 `test/`、注入路径却读
  `addons/WarpHook/warp_host.dll`，导致「源码已改、游戏里跑旧 DLL」，
  症状是读到垃圾值（新 kind 被旧 DLL 当默认 int 落点处理）。**只比 `version`
  区分不了同协议号的两次构建，必须比构建戳。**
- **字典步缺省值修正**。`host.py` 装配 `value_off`/`stride` 的缺省值原写成 0，
  落盘成 `0x80000000`，永远取 `entry[0]` 的 hashCode 当 value；改为文档写的
  16/24。
- 附带：`DESIGN.md` 编译命令改为直接输出到 `addons/WarpHook/warp_host.dll`
  并附 md5 核对；`README`/`addon_info.json` 版本随动。

## 0.9.7

读取链补上最后一块容器拼图：**Dictionary 遍历**（协议 v6，只改读链语义、
布局不变，`MAP_BYTES` 仍 172928）。

- **字典容器步 `6`/`7`（`'dict'`/`'dict_val'`）**。`Dictionary<K,V>` 布局
  固定（entries Array@+0x18、count@+0x20、freeCount@+0x2C，entry 形如
  `{hashCode@0, next@4, TKey@8, TValue}`），`Remove` 留死坑
  （hashCode<0）要跳过，活跃数 = count − freeCount。**注：freeCount 的偏移
  0.9.8 真机实测为 `+0x28`，`+0x2C` 是 version，见 0.9.8 条目。** entry 尺寸/ value 偏移
  由配置方从 dump.cs 算好写进步里（`value_off`/`stride`，缺省 16/24）。
  拿全场单位从此不用绕 List：`BattleObjectManager._allUnitDictionary`
  （+0x90）直接下脚。
- **遍历链（iter）**。字典步写 `'dict': 'iter'` 时一次命中按活跃 value
  逐轮装载、逐轮发事件（上限 `WARP_ITER_MAX=256`）；配套批去重
  （轮 0 快照哈希 + 轮数，只缓存一个 int）拦住每帧钩子的重复批。
- **`dict_count` 落点（kind 9）**。活跃 entry 数一步读出，与 List 的
  `count`（+0x18）偏移不同。
- **版本协商（A3 部分修复）**。`host_alive` 校验宿主 `version ≥ HOST_VERSION`：
  旧 DLL 不认识新步，直接拒绝装配而不是静默出错。
- 偏移依据：`docs/游戏内存探索.md`；单元测试以 ctypes 伪造 Dictionary
  内存全过（随机访问/死坑跳过/iter/dict_count/int→int 值直读/链后续跳）。

## 0.9.6

第七轮：BUF 事件转发上线 —— buff 类成就（"心脏，心脏！"的 eyebuff
条件）终于有了数据源。协议 v5。

- **buff 关注哈希表（共享内存尾部新段）**。共享内存 objects 之后追加
  32×8B：成就侧把规则里盯着的 buff 名做 fnv1a64 写进去（0 哨兵），
  C 侧新的 `buff_mask` 读法沿「单位→buff详情→List→模型→名字串」遍历，
  名字哈希命中关注表就置位，产出 32 位掩码。表为空时读法直接放弃，
  没有成就看 buff 就零开销。`WARP_VERSION`/`HOST_VERSION` 升 5，
  `WARP_MAP_BYTES` 172672→172928。
- **BUF 行**。unit 一帧（SPD+VAL）追加第三行
  `BUF tag=.. iid=.. oid=.. m=<掩码> n=<buff总数>`，格式与老链路
  `_apply_buffs` 的解析一字不差；`n=-1` 表示链没走到（读不到 ≠ 没 buff）。
  名单非空时才带这两格读链（`build_hooks(buffs=...)`），名单热变化
  每 5 秒查一次，开关翻转自动重挂钩子。
- **unit 钩子改 POST**（顺手修"呃啊，我脚崴了"浮士德 9 速成就的半个
  根因）：SetSpeed/SetRandomSpeed 是写速度的方法，PRE 读 self 拿到的
  是写入前的 -1；POST 无害且读的是终值。

## 0.9.5

真机第五轮：李箱成就触发（v0.9.4 钩点迁移生效）。本轮修「采光本被锁」
的根因——一个藏在所有 thunk 里的返回值覆盖 bug。

- **RAX 返回值被 warp_on_event_post 覆盖（真机反汇编实锤）**。thunk
  用 `void` cast 调 original，靠「寄存器透传」把 bool/int 返回值带回
  调用方——但 v0.9.1 引入的 `warp_on_event_post`（POST 事件发射）在
  original 之后调用，RAX 从此装着 post 的返回值。反汇编
  warp_thunk3_0（`IsNodeCleared` 用的形状）看到 `call *%rax` 之后
  紧跟 post 调用——所有未配置 ret_kind 的 bool/int/指针 getter 返回
  值全毁。表现：游戏把已通关的主线判成「通过 1-11 才能解锁」——
  采光本永久上锁（重启才恢复）；启用拦截插件必现（它带 BLOCK 钩子，
  拦截路径同样丢返回值）。
- **修法：一律接住 + 无条件写回**。original 全部按 64 位整数 cast 调
  用（int/bool/指针返回值都从 RAX 走，VOID 方法的 RAX 没人读、写回
  也无害），`ret_` 升为 64 位（`movq` 写回保住指针高 32 位）；尾部
  写回从「配置了 ret_kind 才写」改为无条件——float 写 XMM0，其余写
  RAX。BLOCK 拦截路径没调 original，写 0 = 「拦截未成功」。

## 0.9.4

真机第四轮排障：李箱链的钩点在当前游戏版本里换了地方，读法跟着重写。

- **事件钩点整体迁移**。当前版本 `BattleActionModel` 类里已经没有
  `OnEndTurn` / `DoneWithAction`（slot7/8 钩到 parent 链上的别的方法，
  timing 枚举读出 32 这种垃圾值）。真实钩点是
  `BattleSystemAbilityDetail::DoneWithAction(BattleActionModel)`（1 参）；
  `SkillAbility::DoneWithAction` 是 2 参虚方法、6 个子类 override 各自
  实现，MinHook 只认基类方法地址拦不到子类，弃用。damage 钩实际命中
  的是 `BattleUnitModel` 嵌套族的 4 参
  `GetTakeAttackDmgMultiplier(action,coin,attacker,isCritical)`（与
  BuffManager 的 6 参版是两套独立方法），签名按 4 参校正。
- **skill 读链重写（skid=2010341209 的根因）**。`SkillDataModel.id` 与
  `skillTier` 都是 `ObscuredInt`，旧读链按裸 int 读拿到的是混淆 key 分
  量。新链：actor = action→[0x18 解引用 `_model`]→[0x64 `origin_id`]，
  commander = [0xB4]，skid/tier = action→[0x20 `_skill`]→[0x10
  `_skillData`]→[0x10/0x40 按 obscured 异或]。
- **`action_actor_id` 偏移过时**。`BattleActionModel._model` 现在在
  0x18（旧配置 0xBC 是已删字段），且它是引用、必须显式解引用。
- **同 target 双钩防御**。`node_cleared_short` 与 `IsNodeCleared` 是同
  一个方法（MinHook 一方法只能一个 detour），从 FIRST_BATCH 删去；
  `node_state` 钩自带缓存（self 落对象槽 0）但照常占事件号。
- **类查找兜底**。`warp_find_class` 在精确命名空间查询全灭后按短名再扫
  全 assembly——铁路三类在第四轮真机上依旧 class not found，留这条
  退路。
- **注入重试**。成就观测先于游戏启动时，`inject_now(wait=False)` 直接
  放弃导致整轮无引擎；改为后台线程 `wait=True` 死等游戏进程出现。

## 0.9.3

真机第三轮排障：装钩失败的三大根因，逐条掀掉。

- **thunk 表截断（本轮最致命）**。v0.9.1 把钩子表从 16 槽扩到 32 槽
  时，`warp_hook.c` 的十个 thunk 数组声明改成了 32 槽，但初始化实例
  还停在 16 个——槽 16..31 的 thunk 全是 NULL，`warp_pick_thunk` 返
  回 NULL 后报 "unsupported argc"（而且日志打印的是 argc 值不是槽
  号，极具迷惑性）。真机上铁路五件套、伤害、两条抽卡钩全死在这。
  现在 160 个实例补齐，装钩前自检：任何一槽为 NULL 即拒绝装钩并打
  "thunk table truncated"。
- **argc 配错 5 条**。`ARGC_OVERRIDE` 一直是「老 thunk 取几格」而非
  真实参数个数，对着 dump.cs 逐条核过：`OnEndTurn`/`DoneWithAction`
  各 1 参（原配 3/2）、`UpdateData`/`GetData` 各 1 参（原配 0）、
  `IsNodeCleared` 选 3 参重载（原配 0）。argc 错 = 方法查不到，全
  数 "method not found"。
- **铁路三类 "class not found"**。`RailwayDungeonHistoryDataByCollection`
  和 `RailwayDungeonMapUpperUILine1002` 不在全局命名空间（分别在
  `LimbusCompany.RailwayDungeon.HistoryLibs` / `.UI`）。FALLBACK_HOOKS
  补全名，`warp_find_class` 的点分分割从「第一个点」改为「最后一个
  点」——命名空间自身可以带点，类名永远是末段。
- **李箱三技能成就链修复**。SKV 读链偏移 0x120 实为 `_targetDir`
  （float 0.0 → 位模式 0 → 全零事件），`_attackerInstanceID` 真身
  在 0x130。配合前两条修复，`OnEndTurn` 的 ACT 行恢复流动后
  `match_skill` 才有数据可比。
- **成就观测注入重试**。旧代码 `inject_now(wait=False)`：游戏还没开
  就直接放弃，之后没人再试（用户先开启动器后开游戏时引擎整轮不起
  来）。改为后台线程 `wait=True` 死等，游戏一起来就注入。

## 0.9.2

真机第二轮排障：钩子表不是不够大，是**多个插件进程在互踩**。

- **多作者分段协议（共享内存写规则）**。成就观测跑在独立子进程，
  NoGacha 在主进程——两个进程各自 push 同一段共享内存，而旧
  `_write_config` 是全表清写：后 push 的把先 push 的整表清掉。真机
  现场就是这样：子进程先写 25 条成就钩子，主进程 NoGacha 一 push，
  表里只剩 2 条抽卡钩子，C 侧「老老实实」只装 2 条——成就钩子全军
  覆没而两边日志都说自己成功了。现在按 owner 名字把表分段：名字含
  「成就/achievement」的进程占主段（钩子槽 0..26、读链 0..95、文案
  0..191），其余进辅段（27..31 / 96..127 / 192..255），每个作者只清、
  只写自己的段，`enabled` 也不再被别人的 push 关掉。谁先谁后、谁崩
  谁活，都不再互相覆盖。
- **ticks：battle_snark 的每帧驱动改走 WarpHost 的泵**。上一版为解
  崩溃删掉了 battle_snark 的 `FixedUpdate` 钩，气泡淡出就没了驱动——
  真机上立绘常驻不消失。直接钩 `Update`/`LateUpdate` 真机全失败
  （游戏类未必重载这两个方法）。改为函数指针共享：battle_snark 把
  `sk_ui_tick` 写进对象槽 30（magic `SKT1`）/31，WarpHost 泵每帧
  代跑——钩子装不装得上不再影响气泡生命周期。
- **battle_snark**：UI 加 `DontDestroyOnLoad`（崩溃根因：战斗场景
  卸载后缓存指针悬空，tick 对死对象 invoke）；`blind` 守卫（alpha
  调用失败即盲化，`show` 退回原版弹窗，绝不双重弹窗）。
- **诊断日志（`warphook/diag.py`）**：CFG/EVT/ST/DROP 四层，落
  `addons/WarpHook/warp_events.log`（2MB×3 轮转），`WARP_DIAG=0`
  关闭。真机上「配置写没写进去、C 装了几条、事件翻译成什么行」从此
  有账可查。
- 测试：warp_hook 64 项（新增 `test_dual_owner` 双实例互不覆盖）、
  warp_reads / warp_source / warp_cmd_smoke / nogacha_host 全绿；
  `test/shm_probe.py` 修 64 位指针截断与 `popup_ok` 偏移。

## 0.9.1

真机首航排障：一次上线暴露三个问题（成就不触发、NoGacha 拦了不弹窗、
游戏闪退），根因两个，都在协议与共存层面。

- **协议 v3 → v4：钩子表 16 → 32 槽**。成就 25 条 + NoGacha 2 条早就
  超过 16 槽，`_layout` 静默截断——真机上 NoGacha 的钩子整条消失，
  插件盯着 `hits()` 永远是 0，日志只说「工作中，命中 0 次」。截断现在
  会打日志点名被丢弃的钩子；映射总长 168064 → 172672。
- **同目标双钩防御（`warp_target_taken`）**：安装前读目标函数入口，
  已是 jmp（E9 / FF 25）或表内已有同方法就跳过并记日志。各 DLL 的
  MinHook 实例互不知情，双钩同一方法会形成嵌套跳板链——真机崩溃栈
  里 warp_host 与 battle_snark 在 `GlobalGameManager::FixedUpdate` 和
  `BattleActionModelManager::OnRoundStart_Before` 上各嵌一层，最内层
  游戏方法调 Unity API 时整个进程带走。命令泵也加了备胎：FixedUpdate
  被占用就退到 `Update`，再占用就放弃命令通道（事件钩子照常）。
  注意：这只防「别人先挂」；防不住别人在我们之后挂——多插件共存
  的礼仪靠这一条加文档约束。
- 配套的成就侧：`WarpSource.attach` 的 `int(h['event'])` 撞上只缓存
  钩子的 `event=None`（v0.9.0 子进程直连打通后才暴露），成就观测整条
  线炸成「仅日志成就生效」——现在跳过 `event is None` 的钩子。
- **battle_snark 同步**（独立插件，改动随本仓库）：删掉与 WarpHook 撞车
  的两条钩子（`GlobalGameManager::FixedUpdate` 气泡 tick、
  `BattleActionModelManager::OnRoundStart_Before` 触发候选 2）；气泡收起
  走回合兜底，触发候选还剩 BattleObjectManager 两个。

## 0.9.0

P6 对象构造落地：命令通道从「弹窗 / 杀进程」两条硬编码泛化成**可编程的
构造 / 调用通道**，插件不改 C 就能在游戏主线程造对象、调方法、造字符串。

- **协议 v2 → v3**：导出表 13 → 15（追加 `il2cpp_gchandle_new` / `free`，
  构造对象挂强句柄防 GC 收走；缺了退化裸指针）；`EV_CTRL` 起偏移 +128
  字节平移，映射总长 167936 → 168064。
- **命令扩展**：`cmd_type` 变打包字（code | argc | retkind | slot），新增
  MAKE（object_new + .ctor）/ CALL（runtime_invoke，实例 + 静态）/
  STR（string_new）/ RELEASE（解句柄清槽）四条；参数走 `vars[0..5]`
  （≤6 个，`#iif` 后缀标类型），int32/float 返回从 box +0x10 解包进
  `vars[6]`，引用返回落 `vars[7]` 指定槽；0xFF = 静态调用哨兵；结果码
  0..7 细分到「类没找到 / 方法没找到 / 槽越界 / 参数超六个 / 方法抛异常」。
- **GC 句柄生命周期**：对象槽写入口统一 `warp_slot_put`——写之前先解掉
  旧句柄，句柄表 `g_gc_handles[32]` 与槽同生命周期；探针读链照旧经
  `0x100+槽` 出发，构造出来的对象立刻就能当读链起点。
- **Python API**：`Host.make / make_str / call / release`；引用参数
  `('slot', n)` 打包时解析成真实指针；`ret='ref'` 返回输出槽号。
- **新增 `test/warp_cmd_smoke.py`**：假 GameAssembly（真桩、真 MinHook
  挂钩、真命令泵）26 项断言全绿；顺带 `warp_host_smoke.py` 的布局常量
  改为直接 import `warphook.host`，彻底告别手抄漂移。
- 防御性修复：`warp_cmd_build_params` 的 params 数组零初始化（真实
  il2cpp 只读前 argc 个，但桩和调试器会扫整段）。

## 0.8.0

三个新原语进宿主，成就桥老链路的**全部事件钩子**至此迁完（P5 收官的前一半）。

- **读返回值**：钩子槽加 `when` / `ret_kind` / `ret_slot` 三个字段。
  `ret_kind='int32'/'float'` 让 thunk 按类型调原函数（int 在 RAX、float 在 XMM0），
  返回值直出进事件的第 `ret_slot` 格，并在离开 thunk 前把值**写回寄存器**——
  原先 void thunk 靠 RAX/XMM0「没人碰就透传」碰巧正确，但后续任何 C 代码都会
  破坏 XMM0，带返回值的钩子必须显式写回。带 `ret_kind` 或 `when=1`（POST）时
  事件在原函数调用**之后**发，构造函数里「调用之后才填好」的字段读得到。
- **值类型容器遍历**：deref 位扩出 `list_val`(4) / `array_val`(5) 两种步，按
  4 字节元素取值（原先只有引用型的 8 字节指针步）；`sum` / `count` 两种落点
  直接对 `List<int>` 求和 / 计数。九参构造函数
  `RailwayDungeonHistoryDataByCollection::.ctor` 的 `clear_turns`（List<int>）
  一条配置就求出总回合。
- **字符串取数**：`text` 落点读 il2cpp string（len@+0x10、UTF-16 data@+0x14）
  取开头数字。`RailwayDungeonMapUpperUILine1002::UpdateUI` 之后 UI 文本 "86"
  → 86。
- **事件八格 → 十二格**（`a..l`，44 → 60 字节/格）：damage 钩子一条命中要同时
  还原 ACT + VAL 两行共十个数，八格装不下。配套 `WARP_READ_MAX` 64 → 128。
- **thunk 形状补齐 7/8/9 参**，且所有形状显式收发 il2cpp 的隐藏 `MethodInfo*`
  参数（原先直接丢掉——非泛型方法体不读它所以没炸，九参构造不敢赌）。
- 协议版本 1 → 2（钩子槽 272 → 288 字节、事件 44 → 60、读链 64 → 128 条，
  映射总长 131840 → **167936**）。
- 成就桥接上剩下六条钩子：`railway_total` / `railway_node` / `railway_hist` /
  `stage_node_id` / `railway_ui_text` / `take_attack_dmg_multiplier`，
  行格式与老 DLL 逐字一致（RWT / RWT node / RWT line+total+nodes / SNI / RUT /
  ACT+VAL），规则引擎零改动。damage 钩子的 BUF 行本轮不发（buff 链遍历 +
  FNV-1a 哈希仍无通用表达，buff 类成就继续走采样器路径，与 0.7 行为一致）。
- 踩坑两笔：`_write_config` 的 dict 路径原先只认整型 `ret_kind`，`'int32'`
  字符串 `int()` 失败后**静默回退 VOID**——返回值就丢了，现在与 `hook()`
  关键字路径共用 `HOST_RET_NAMES`；`out` 槽原先用 `& (SLOTS-1)` 掩码钳位，
  十二格不是 2 的幂，out=12 会被折到 8，改成显式钳制。

## 0.7.0

- **对象槽（object slot）**：钩子槽加两个字段 `cache_arg` / `cache_slot`，命中时
  把第 `cache_arg` 个参数（0 = self）的指针写进第 `cache_slot` 个对象槽。
  这是「先记住对象在哪儿，回头再摸」原语的第一次落地 —— 老链路里
  `cache_self` / `cache_arg1` 那两种读法只缓存指针、不当场发事件，之前在新引擎里
  没有对应物。映射里多了一片 `HOST_OBJECTS_OFFSET` 起的 32 × 8 字节区，
  总长 131456 → 131840。
- **读链可以拐道对象槽**：读链的 `arg` 写到 `0x100 + 槽号` 时表示「从那个对象槽
  里存着的对象出发」。这样一条链就能接在几秒前缓存下来的对象上，而不是只能挂在
  当次命中的参数上。
- **Python 侧也有了读取链解释器**（`warphook.base.read_chain` / `can_read`）：
  规则与 C 侧完全一致（加偏移 / 解引用 / List / Array / obscured），每一步都先问
  `VirtualQuery`。理由很实际 —— Python 读非法地址是直接段错误，没有异常可捕获，
  校验只能自己做。`Host.read_object(slot, chain, kind)` 是它的读端。
- 成就桥接上五种「只缓存不发事件」的钩子：`stage_clear_info` / `stage_clear_query` /
  `stage_clear_last` / `node_cleared_short`（缓存 self 到槽 0）、`stage_progress`
  （缓存第一个参数到槽 1）。它们不加事件号，只让对象槽里有值。
- 踩坑：`_write_config` 里读链的 `arg` 原来被钳在 `0..6`，`0x100 + 槽号` 会被截成
  0，链会莫名其妙从参数 0 开始读。现在 `arg >= 0x100` 原样落盘。

## 0.6.1

- **读取链支持「零跳」**：链长为 0 时不再把参数当指针解引用，而是把它本身的值
  当结果。关卡节点查询那类方法的签名是 `(self, int main, int sub, int node)`，
  三个参数全是值类型，直接躺在寄存器上，没有任何偏移可跟 —— 老链路为它们单独
  写了 thunk，现在一条空链就表达了。
- 顺带接上两种读法：`skv`（读表现层 `_attackerInstanceID`，发 `RND` 行）与
  `node_state`（三个 int 参数原样发 `NCL` 行）。成就桥挂的钩子从 8 条增加到 13 条。
- 记一笔之前踩过的坑：`KIND_SIGNATURES` 里的数只代表「老 thunk 从寄存器取几格」，
  不等于方法真实声明的参数个数（`Skill_Start()` 无参、`IsNodeCleared` 是 3 参），
  装钩子必须用 dump.cs 的真实签名，由 `warp_source.ARGC_OVERRIDE` 兜底。

## 0.6.0

- **事件环扩容 512 → 2048 格**（44 字节/格，约 90 KB），映射总长 63872 → **131456**
  字节。老容量在 `dedupe` 关掉的 60fps 钩子下 8.5 秒就翻一轮，读侧稍微慢一点
  就开始丢事件 —— 而丢了之后 Python 完全看不出来。
- **丢事件现在有准确的数字**：覆盖最旧槽时 `WARP_EV_CTRL` 的 `dropped` 累加，
  Python 侧读事件时把增量并进 `host.events_lost`，`WarpSource.stats()['lost']`
  也带出来了。「漏了 37 条」和「什么都没发生」不该长得一样。
- 钩子参数槽从 3 个扩到 6 个（112 个 thunk，`argc` 0..6）：读取链的 `arg` 可以写
  1..6，`GetTakeAttackDmgMultiplier(unit, action, coin, attacker, isCritical, info)`
  这类六参方法里的出手者终于读得到。
- `DESIGN.md` 补「事件队列与背压」一节（游标分工、为什么丢事件要计数、容量怎么选）。

## 0.5.0

- 事件从四格值（`a/b/c/d`）扩到**八格**（`a..h`），读链的 `out` 可以写 0..7。
  起因是成就那套读法：一条 `VAL` 要「实例号 + 模板号 + 血量 + 上限 + 理智」五个数，
  四条 `SPD` 要六个 —— 四格装不下只能把一条钩子拆成两条再在 Python 里按
  instanceID 配对，比加 16 字节难受得多。
- `WARP_EVENT` 28 → 44 字节，映射总长 63872 字节，`HOST_EVENT_SIZE` /
  `HOST_READ_OFFSET` / `HOST_MAP_BYTES` 跟着变，两侧测试已同步。
- 去重表 `g_last_vals` 从四列扩到八列，八格一起比。
- 修 `out` 落盘时被 `& 0x3` 掩掉高位的旧限制。

## 0.4.1

- 钩子新增 `dedupe=True`：**读链的值没变就不投递事件**。挂在
  `GlobalGameManager::FixedUpdate` 这类每帧调用的方法上时必开，否则 512 格的
  环形队列连一秒都撑不住（实测 8 秒翻一轮，消费者捞不到有用的东西）。
- 判断放在自增 `head` 之前，被吞掉的命中不会在队列里留空洞；
  拦截（`HF_BLOCK`）、一次性标记（`HF_ONCE`）、命中计数都不受去重影响。
- 「上次的值」放在 DLL 静态内存，不动共享内存布局 —— 少改一处就少一次两边对不上。

## 0.4.0

- 读取链新增**容器步**：`deref` 位可写 `'list'` / `'array'`，按下标取 `List<T>` /
  `Array<T>` 的元素。管理器身上的单位列表终于跳得进去了，
  `BattleObjectManager._deadUnitList[0] → _state → _hp` 一条配置写完。
- `deref` 位的四种取值（0 加偏移 / 1 解引用 / 2 List / 3 Array）在 `DESIGN.md` 里成表。

## 0.3.2

**读取链上线前的三个硬伤** —— 都是真机跑出来的，不是想出来的。

- **写错偏移不再崩游戏**：`warp_read_chain` 每跳与落点都先 `VirtualQuery`
  确认可读，读不到就当这一条没读到。实测中的崩法是插件把
  `sceneState`（0~15 的枚举）当对象指针解引用，`*(int*)0` 直接送游戏退出；
  读取链是插件写的东西，不能假设它一定对。
- **顶层 `deref` 数组生效**：`reads` 里 `off=[...]` 与 `deref=[...]` 并列写
  （跟 C 那张表一样）之前被忽略，一律按「解引用」处理。现在两种写法都收：
  元素级 `{'off':..,'deref':..}`，或者顶层并列数组；没写 `deref` 的一律默认解引用。
- **残留错误自清**：注入早期 `bind exports failed` 留下的
  「取不到 il2cpp 接口」现在会在绑定成功后清掉，不再一直挂在状态行上。

## 0.3.1

**混淆整数读法** —— 血量、理智这类数字在内存里不是明文 int，而是
`ObscuredInt { key, hidden, fake }`，真实值 = `hidden ^ key`。

- 读取链新增 `WARP_READ_OBSCURED`（`kind='obscured'`）：落点按 12 字节结构解，
  读 `[0]` 与 `[4]` 异或。老链路的 `read_unit_vitals()` 就是干这个的，
  现在不用再为它写 C 了。
- `Host.hook(reads=[...])` 的 `kind` 现在可以写名字：`'int' / 'float' / 'bool' /
  'ptr' / 'obscured'`，写数字仍然认。

## 0.3.0

**读取链** —— 钩子不再只能上报「第几个参数是个指针」，而是能直接给出「伤害多少、剩多少血」。

- 共享映射尾部新增读取链表：64 条 × 48 字节，`WARP_READ { arg, nsteps, kind, out, off[4], deref[4] }`。
  一条链 = 从某个参数出发，按偏移跳几跳（每跳可解引用），落点按 `int/float/bool/ptr` 解释。
- 钩子登记时写 `reads=[...]`，引擎命中时把读到的值直接填进事件槽 `a/b/c/d`；
  没配读链的钩子保持老行为（原始参数、`vars[0]` 快照）。
- `warp_on_event()` 现在带 `self` —— 成就那类钩子最常读的就是 `self` 上的单位状态。
  链上碰到空指针一律静默跳过，保留上一次的值，不打印也不抛。
- 钩子项 256 → **264** 字节（新增 `read_base` / `read_count`）；映射总长 52480 → **55680**。

## 0.2.0

**事件总线** —— 钩子从「只报次数」升级成「逐条报现场」。

- 共享映射尾部新增环形事件队列：512 条 × 28 字节，`WARP_EVENT { id, hook, tick, a, b, c, d }`，
  `d` 是 `vars[0]` 的快照，省得回调里再读一次。
- 钩子登记时写 `event=事件号`，引擎每命中一次就入队一条；队列满了丢最旧的。
  事件与行为位互相独立：`actions & WARP_ACT_EVENT` 的钩子可以同时什么都不做。
- Python 侧 `Host.events(limit=None)` 批量读走并推进 tail；`Service.on_event(callback)`
  在 Service 的轮询线程里逐条回调 `callback(host, event)`。
- 映射总长 38128 → **52480** 字节（新增 `WARP_EV_CTRL_OFFSET` 38128 / `WARP_EVENTS_OFFSET` 38144）。

## 0.1.0

**拆成独立组件**，从「一个 1241 行的 C 文件 + 一个 2310 行的 scr.py」变成可分发的包。

- C 侧：`src/` 下 9 个 `.c` + 2 个 `.h`（`warp_layout.h` 只放结构与宏、`warp_internal.h` 放内部声明）。
- Python 侧：`warphook/` 包 —— `env`（注入的上下文）、`base`（Win32/共享内存/il2cpp/注入）、
  `host`（Host 单例与钩子表）、`game`（抽卡语义层）、`service`（运行骨架）、`registry`（命名空间）。
  `scr.py` 只剩 40 行胶水，重载时会清掉 `sys.modules` 里的 `warphook*`。
- 新增 `README.md`（用法与编译）、`warp_stub.py`（给 IDE 的类型桩）、`DESIGN.md`（协议与设计约束）。

## 更早

WarpHook 最初是三个插件（NoGacha / AutoBoom / Yesod 监督器）共用的依赖库，
之前的演进（命名空间收编、多插件身份隔离、命令通道、文案池扩容）都在 git 历史里。


