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

## 已完成：登录 → 单次 `/api/LoadUserDataAll`

使用本机项目目录已有的 `dump.cs` 与当前 `GameAssembly.dll`，静态解析各
`ReqPacket_*/ResPacket_*` 的 `get_PacketId()` 混淆方法（数学幂 + 随机算术尾巴）：

- 实现：`functions/base/player_core/dump_packet_ids.py`（离线、无网络、不启动游戏）。
- 当前构建解析值：`SignInAsSteam` = 373 / 3579615（与下发协议材料一致），
  `LoadUserDataAll` = 88954 / 2060667。
- 登录后携带 `userAuth {uid, dbid:0, authCode, version, synchronousDataVersion}`
  单次请求 `/api/LoadUserDataAll`，参数为空对象。
- 2026-12-17 实测：HTTP 200，`state=ok`，`packetId` 匹配，响应含 `updated`。

`updated` 实测共有 24 个顶层字段：`announcer`、`battlePass`、`chanceList`、
`danteAbilityList`、`egoList`、`eventRewardStateList`、`formationList`、
`formationOrders`、`gachaList`、`isInitialized`、`isResetMirrorDungeon`、
`isUpdateUserBanner`、`itemList`、`lobbyCG`、`mailList`、`mainChapterStateList`、
`membershipList`、`missionList`、`personalityList`、`personalitySkinList`、
`userBgmList`、`userInfo`、`userUISkinList`、`userUnlockCodeList`。

- `userInfo` 字段：`uid`、`level`、`exp`、`stamina`、`first_login_today`、
  `last_stamina_recover`、`current_storybattle_nodeid`。
- `itemList` 实测 43 行；现有白名单解析 `parse_full_response` 成功得到等级、
  体力、狂气（item 2）与模块（item 11）。

## 命令

```powershell
.\venv\Scripts\python.exe -m functions.base.player_core.steam_ticket
.\venv\Scripts\python.exe -m functions.base.player_core.official_login
.\venv\Scripts\python.exe -m functions.base.player_core.dump_packet_ids --ops SignInAsSteam LoadUserDataAll
.\venv\Scripts\python.exe tests\check_official_login_codec.py
.\venv\Scripts\python.exe tests\check_player_fetch_chain.py
```

`official_login` 执行完整链路（取票 → 登录 → 单次全量资料），只输出脱敏摘要，
不输出玩家具体数值或原始载荷；游戏运行期间会拒绝执行，避免顶掉游戏会话。
第一版每个环节只发送一次请求，不重试、不轮换票据。

## 当前缺口

1. 登录响应中的会话是否会影响正在运行的游戏，尚未验证（按约定暂不处理）。
2. `updated` 中的人格/EGO/成就/游戏时长等尚未全部并入白名单快照模型；
   下一步按实测字段扩展 `PlayerSnapshot` 解析与 SQLite 快照，暂不上传服务器。
3. 全局“云端”设置页与初始化调试输出尚未接入。
