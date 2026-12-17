# 本机玩家数据验证链路记录

目标：在不依赖第三方账号的前提下，验证自有 Steam 账号能否完成游戏官方登录并取得只读玩家资料。
所有凭据（Steam 票据、游戏会话）只在内存中使用，不落盘、不打印、不入库。

## 已完成：Steam 取票 → 官方登录

| 步骤 | 实现 | 2026-12-17 实测 |
| --- | --- | --- |
| 加载本机游戏自带 `steam_api64.dll` | `functions/base/player_core/steam_ticket.py` | 32 位/64 位校验通过，所需导出函数齐全 |
| 初始化 Steamworks（当前已登录的 Steam 客户端） | 同文件，临时目录写入 `steam_appid.txt` 并在退出时清理 | `BLoggedOn=true` |
| 请求 `GetAuthTicketForWebApi("limbus_auth")` | 同文件，手动分发回调轮询 10 秒 | 取得 234 字节票据 |
| 获取协议材料并校验 `content_hash` | `functions/base/player_core/official_login.py` | 两份材料哈希均通过 |
| 按游戏协议加密 `/login/SignInAsSteam` | 同文件，紧凑 JSON + 旋转 XOR 流 | HTTP 200，`state=ok`，`packetId` 匹配 |
| 读取 `result.userAuth` | 同文件，仅统计形状 | `uid` 有效，`auth_code` 9 字符 |

登录响应 `result` 字段：`accountInfo`、`presenceToken`、`userAuth`、`walletCurrency`。
本次没有输出、保存其中任何具体值。

## 命令

```powershell
.\venv\Scripts\python.exe -m functions.base.player_core.steam_ticket
.\venv\Scripts\python.exe -m functions.base.player_core.official_login
```

两条命令都只输出脱敏摘要。`official_login` 在游戏运行期间会拒绝执行，避免顶掉游戏会话。
第一版只发送一次请求，不重试、不轮换票据。

## 当前缺口

1. 登录成功只解决身份。要读取玩家资料还需要 `/api/LoadUserDataAll` 的请求/响应
   packetId；部署下发的客户端 profile 只包含登录操作，不包含该端点。
   该值随游戏构建变化，需要从本机游戏二进制静态提取（IL2CPP 方法反混淆解析）
   或提供对应版本的完整协议 profile 文件。
2. 登录响应中的会话是否会影响正在运行的游戏，尚未验证（按约定暂不处理）。
3. 取得资料后的白名单模型、SQLite 快照与上传仍未接入真实数据；
   `PlayerCore` 目前只保留此前的最小验证字段。
