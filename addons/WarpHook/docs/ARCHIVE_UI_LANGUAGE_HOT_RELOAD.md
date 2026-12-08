# 归档记录：UI 本地化热重载（2026-12-09）

## 状态

- 能力已实现并完成双向验证，但**默认关闭自动启用**。
- WarpHook 启动时不会自动监听语言变化，也不会自动注册 `TMP_Text` 文本改写钩子，不会主动修改游戏文本。
- 代码与文档保留在 `addons/WarpHook/`，需要时可显式开启。

## 如何显式开启

在 `addons/WarpHook/scr.py` 中把：

```python
ENABLE_AUTO_UI_LOCALIZATION = False
```

改为 `True`，然后重载插件或重启启动器。

也可以由插件代码手动调用：

```python
warphook.langreload.start(host, log=print)
```

停止监听：

```python
warphook.langreload.stop()
```

## 已实现能力

1. 运行中切换官方语言或自定义汉化包后，刷新 `TextDataSet._uiList`（主界面 / 设置界面）。
2. 让所有 `UITextDataLoader` 重跑 `SetText()`，已打开页面立即更新。
3. 批量改写技能等级、硬币效果、buff、关键词、被动等数据模板，让游戏重新拼接目标语言文本。
4. `TMP_Text.set_text / SetText` 文本映射钩子，页面重渲染也不会退回旧语言。
5. 注入字符串挂 `il2cpp_gchandle_new` 强根，避免增量 GC 回收导致文本崩坏/崩溃。
6. 修复成就子进程依据残留共享内存 `hooked=1` 跳过注入的问题。

## 宿主协议

| 命令 | 值 |
| --- | --- |
| `WARP_CMD_APPLY_UI_LANG` | 23 |
| `WARP_CMD_REFRESH_UI` | 24 |
| `WARP_CMD_LOAD_TEXTMAP` | 25 |
| `WARP_CMD_APPLY_DATA` | 26 |

钩子标志：`WARP_HF_TEXT_MAP = 0x1000`。协议 v27。

## 关键文件

- `addons/WarpHook/warphook/langreload.py`：语言检测、映射生成、文件写入、钩子注册。
- `addons/WarpHook/docs/UI_LANGUAGE_HOT_RELOAD.md`：完整实现说明。
- `addons/WarpHook/src/warp_cmd.c`：四条新命令与 GC 强根。
- `addons/WarpHook/src/warp_hook.c`：`WARP_HF_TEXT_MAP` thunk 改写。
- `addons/WarpHook/src/warp_layout.h` / `warp_internal.h`：命令与标志定义。
- `addons/WarpHook/warphook/host.py`：`apply_ui_lang / refresh_ui / load_textmap / apply_data`。
- 运行时中间文件（不入库）：`uilang.bin`、`textmap.bin`、`datatext.bin`。

## 验证记录

读取游戏内存中的 `TextData_UI.content`、`TextDataSet.SkillList` 技能名/描述、硬币描述、`GlobalGameManager.get_Lang`：

- 英文：`Deflect` / `[OnSucceedAttackHead] Inflict 1 [Sinking]` / `Window`
- 中文：`偏折` / `[OnSucceedAttackHead] 使目标增加1级沉沦强度` / `玻璃窗`
- 再切英文：恢复英文。

游戏在同一次运行中经历多次中英切换仍存活，最终恢复到中文。

## 已知限制

- UI 表里带 `{}` 占位符的条目不替换，避免参数数量不一致造成 `FormatException`。
- 每次切换会保留旧字符串的 GC 根，内存随切换次数缓慢增长。
- 首次切换需要解析多个语言目录，约 5~10 秒。
- 完全由代码动态拼接、模板不在语言 JSON 中的文本不会命中映射。

## 版本

- 插件/DLL：1.0.6
- git 标签：保持 `warphook/V1.0.0` 不变
- 分支：`warphook-redesign-V1`
