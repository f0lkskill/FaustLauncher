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
- `itemList` 实测 43 行，映射为本地资源表（含狂气 item 2、模块 item 11、
  体力 stamina 以及全部道具计数）。
- `personalityList` 每行含 `personality_id`、`level`、`exp`、`gacksung`、
  `order_id`、`gacksung_illust_type`、`acquire_time`，实测持有 153 个人格。
- `egoList` 每行含 `ego_id`、`gacksung`、`acquire_time`，实测持有 64 个 E.G.O。

## 玩家数据模型（白名单）

`functions/base/player_core/user_player.py`：

| 模型 | 字段 | 来源 |
| --- | --- | --- |
| `PlayerProfile` | `name`、`achievements`、`steam_seconds`、`steam_accounts` | 启动器本地资料、Steam 本地时长、已记录成就 |
| `PlayerProfile` | `level`、`game_uid`、`exp` | 官方 `updated.userInfo` |
| `PlayerSnapshot` | `identities`（排序去重的 `personality_id` 元组）、`egos`（`ego_id` 元组） | 官方 `personalityList` / `egoList`，界面只显示数量 |
| `PlayerSnapshot` | `resources` | 官方 `userInfo.stamina` 与 `itemList` 全部道具，`get_item(2)` 取狂气、`get_item(11)` 取模块 |
| `PlayerSnapshot` | `current_story_node`、`stamina_recover_at` | 官方 `updated.userInfo` 可选字段 |
| `PlayerSnapshot` | `game_updated_at`、`captured_at` | 本地解析/采集时间 |

- `None` 表示未知，`()` 表示已确认空（例如新账号没有 E.G.O）。
- `personalityList` / `egoList` 缺失、类型错误或编号重复时整体拒绝该响应，
  保留上一次有效快照，避免把旧收藏清零。
- 旧版本 SQLite 快照缺少新增字段时仍可加载（新增字段均有默认值）。
- 摘要 `summary()` 提供等级、经验、时长、成就数、人格数、EGO 数、体力、
  狂气、模块数；不保存原始响应。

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

## 落地接入

- `official_login.fetch_profile_response()` 复用同一条取票 → 登录 → 单次
  `/api/LoadUserDataAll` 链路，返回含 `updated` 的完整响应供
  `parse_full_response` 解析；错误只抛出稳定原因码。
- `PlayerManager` 的默认提供器已接上官方链路；取票与登录前再次检查游戏进程，
  游戏运行期间只读缓存、不发送任何官方请求。
- `player.db` 增加 `bindings(account, game_uid)` 一对一绑定表：首次成功解析时
  记录启动器账号与游戏 UID；后续 UID 不一致或该 UID 已绑定其他启动器账号时，
  拒绝该响应并保留上次游戏数据。
- 启动器初始化（Web / 旧版界面）都会触发一次 `startup` 事件并输出
  `[Player]` 调试日志；游戏启动只暂停获取，游戏退出后单次刷新。
- 设置页“云端”只保留“启用本地玩家数据功能”“启动器初始化时刷新玩家数据”
  两项开关，默认开启且无额外提示；原成就监测开关移到“其它”页。

## 当前缺口

1. 登录响应中的会话是否会影响正在运行的游戏，尚未验证（按约定暂不处理）。
2. 公开材料接口偶发连接重置，材料拉取已加入仅限连接阶段的 3 次有限重试；
   游戏登录与资料请求仍保持单次、不重试。
