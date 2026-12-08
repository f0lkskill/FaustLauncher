# UI 本地化热重载（1.0.6）

> **归档状态（2026-12-09）**：能力已实现并验证，但默认关闭自动启用。
> WarpHook 启动时不会自动监听语言变化或注册文本改写钩子。启用方式见
> `ARCHIVE_UI_LANGUAGE_HOT_RELOAD.md` 或 `scr.py` 里的
> `ENABLE_AUTO_UI_LOCALIZATION`。

## 目标

在游戏运行中切换**官方语言**或**自定义汉化包**后，不重启游戏，让主界面、设置界面、技能页、编队页等已经加载的文本立即切换到目标语言，并在后续页面重渲染时保持目标语言。

## 为什么需要它

游戏有三层文本来源：

1. `TextDataSet._uiList`：主界面 / 设置界面的文本表，**只在启动时按当时语言加载一次**；
2. `TextDataSet` 的其他数据表：技能、buff、关键词、被动等，文本是“模板 + 变量”在渲染时拼出来的；
3. `TMP_Text` 组件：最终显示文本，由 `UITextDataLoader.SetText()` 或页面代码调用 `TMP_Text.SetText / set_text` 设置。

游戏自身的 `LoadLocal` 只重载登录、下载、战斗提示四张表，运行时切语言不会重建 `_uiList`；已经打开的页面也不会重新执行初始化。所以会出现“UI 表还是旧语言、技能描述混语言”的现象。

## 总体流程

切换语言或汉化包时，WarpHook 的 `warphook/langreload.py` 会：

1. 读取目标语言的明文文本表：
   - 官方：`LimbusCompany_Data/Assets/Resources_moved/Localize/{kr,en,jp}`
   - 自定义汉化：`LimbusCompany_Data/Lang/<包名>`
2. 生成 `uilang.bin`，由宿主命令 `APPLY_UI_LANG` 写回 `TextDataSet._uiList` 的 `TextData_UI.content`；
3. 生成 `datatext.bin`，由宿主命令 `APPLY_DATA` 按“表 + id + 嵌套路径 + 字段偏移”改写技能/buff/关键词等数据模板；
4. 生成 `textmap.bin`，由宿主命令 `LOAD_TEXTMAP` 加载“旧文本 → 目标文本”映射；
5. 调用 `REFRESH_UI` 让所有 `UITextDataLoader` 重跑 `SetText()`；
6. 扫描当前 `TMP_Text`，把已经显示、但不会再次触发 `set_text` 的文本立即替换；
7. 注册常驻钩子：`TMP_Text.set_text` / `SetText` 命中时按 `textmap` 替换第一个字符串参数。这样页面重渲染、再次传入旧语言文本时也会被持续替换。

## 后台检测

`langreload.watch()` 每秒检查一次语言签名：

```
(GlobalGameManager.get_Lang, Lang/config.json 里的 lang)
```

签名变化后等待约 1.2 秒（让游戏先完成自己的 `LoadRemote`），再执行重载。游戏启动后的第一次签名只记录、不重载，避免启动阶段无意义地改表。

## 宿主协议新增

| 命令 | 值 | 作用 |
| --- | --- | --- |
| `WARP_CMD_APPLY_UI_LANG` | 23 | 读取 `uilang.bin`，写回 `_uiList` |
| `WARP_CMD_REFRESH_UI` | 24 | 所有 `UITextDataLoader.SetText()` |
| `WARP_CMD_LOAD_TEXTMAP` | 25 | 加载 `textmap.bin` |
| `WARP_CMD_APPLY_DATA` | 26 | 按 `datatext.bin` 改写数据字段 |

钩子标志：`WARP_HF_TEXT_MAP = 0x1000`。

协议版本从 v26 升到 v27，DLL 文件名为 `WarpHost_1.0.6.dll`。

## 安全性

- 不直接写 `TMP_Text.m_text` 字段，也不直接调用 `TMP_Text.set_text`；显示文本全部走游戏自己的 `SetText` / loader 初始化路径。
- 所有注入到游戏字段的字符串都会调用 `il2cpp_gchandle_new` 挂强根，避免 Unity 增量 GC 回收后留下悬空指针（否则会出现“文本用一会儿开始崩坏、最终崩溃”）。
- 清空技能描述缓存时调用 `StringBuilder.Clear()`，不把 `_builder` 置空（置空会导致 `TextData_SkillPerLevel.GetDesc` 抛 `NullReferenceException`）。
- `textmap` 只替换映射里存在的旧文本，未命中（目标语言文本、动态数字等）原样放行。

## 已知限制

- UI 表里带 `{}` 占位符的条目不做替换：不同语言的占位符数量可能不一致，硬换会触发 `FormatException`。
- 每次切换会保留旧字符串的 GC 根，内存会随切换次数缓慢增长；当前优先保证稳定，后续可做释放优化。
- 极少数完全由代码动态拼接、且模板不在语言 JSON 中的文本不会命中映射。
- 首次切换需要解析多个语言目录（约 5~10 秒），之后使用进程内缓存会更快。

## 验证方法

参考 `tools/dev/` 下的临时脚本思路，可以直接读游戏内存中的：

- `TextDataSet._uiList` 的 `TextData_UI.content`；
- `TextDataSet.SkillList` 里某个技能 `levelList[0].name/desc` 与硬币 `coindescs[0].desc`；
- `GlobalGameManager.get_Lang` 与 `Lang/config.json`。

依次切到中文、英文，确认上述字段与界面文本都跟随变化，即可完成双向验证。
