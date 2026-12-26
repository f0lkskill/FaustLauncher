# 本地启动器服务

`python -X utf8 -u -m functions.launcher` 为桌面客户端提供一条独立的标准输入输出管道。现有 Web 和 Tk 窗口可继续从 `main.py` 进入。服务与兼容界面读取同一份 `config/settings.json`、汉化补丁和扩展目录。

## 安装

在 Windows 上使用含 Tk 的 Python 3.13。根据用途选择一条命令。

| 用途 | 命令 |
| --- | --- |
| 桌面服务 | `python -m pip install -r requirements/native.txt` |
| 原版 Web、Tk 和独立窗口 | `python -m pip install -r requirements.txt` |
| 打包环境 | `python -m pip install -r requirements/build.txt` |

## 运行与排查

从仓库根目录运行以下 PowerShell 命令可检查首屏数据能否读取。

```powershell
'{"v":1,"id":1,"action":"snapshot","args":{}}' | python -X utf8 -u -m functions.launcher
python tests/test_native_launcher.py -v
```

- 每行一个 UTF-8 JSON 对象。请求携带协议版本 `v`、正整数 `id`、操作名 `action` 和对象 `args`。应答沿用请求 ID，通过 `data` 或 `error` 返回结果。普通日志写入标准错误。
- 同一进程一次处理一个任务。进度事件为 `event=progress`，托盘事件为 `event=tray`。取消请求通过 `args.id` 指定正在进行的任务，客户端应等原任务的最终结果再提交下一项操作。
- `snapshot` 只读取本地数据。扩展列表由清单构建。启动和插件操作才会初始化扩展管理器。桌面客户端应只加载用户信任的插件。
- 缺少 `config/web_config.json` 时可以使用本地功能。云目录、公告、账号及部分汉化镜像需要相应的服务配置。
- 角色使用 `assets/images/character` 或 `_internal/assets/images/character` 的原图，台词按文件名匹配 `config/character_greetings.json`。关闭角色后，服务跳过图片索引。

## 回归测试

测试在临时目录内构造设置、资源包、模拟游戏目录和玩家缓存。下载与实际启动调用使用本地样本和替身。测试覆盖设置写盘回滚、图层冲突、下载源选择、失败重试、取消和并发保护。
