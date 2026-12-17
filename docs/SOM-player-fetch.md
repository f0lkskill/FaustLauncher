# SOM 玩家数据获取与 FaustLauncher 接入决策

核查版本：[SeedOfMirror d3eb64f3](https://github.com/HZBHZB1234/SeedOfMirror/tree/d3eb64f3)。
以下是静态源码结论，未登录游戏或向游戏服务器发请求。

## 协议材料专项核查（2026-12-17）

早先直接用默认脚本访问 `https://som.lcta.top/api/v1/...` 得到 403 或 HTML，
**不是缺少 SOM 账号凭证**，而是两处接入错误：

1. `som.lcta.top` 只托管网页前端，任意未知路径都回退为 `index.html`；
2. 前端脚本中写明的 API 主机是 `https://mirror.lcta.top`，且默认 URLLIB
   的用户代理会被 Cloudflare 拦截。

改用 API 主机并带上普通浏览器 User-Agent 后，两个公开材料路由均可直接
匿名获取，**无需 SOM 账号登录，也不需要提供个人密码**：

| 请求（2026-12-17 实测） | 结果 |
| --- | --- |
| `GET /api/v1/capabilities` | 200 JSON；enable 合同 2.3.0、`LUXCAVATION`、官方类别 `GAME_AUTH`/`GAME_SESSION` |
| `GET /api/v1/protocol/profile` | 200 JSON；`profile_id=limbus-1.121.1`、`game_version=1.121.1`、`synchronous_data_version=1149`，仅下发 `auth.sign_in_steam` 一个操作编号 |
| `GET /api/v1/protocol/codec-literals` | 200 JSON；`content_hash`、`xor_source`、`base64_source` 齐备 |
| 按公开规范化规则复算两材料的 `content_hash` | 均与响应自报值一致（`integrity_verified=true`） |

注意：部署下发的 `xor_source` 长度为 2，明显小于游戏真实字面量规模，可能是
该部署的占位/测试材料；在未完成真实游戏登录前不能确认它能否解码官方响应。
`profile` 也只包含登录操作，不含 `LoadUserDataAll` 的操作编号，说明服务端
按自身需要另行维护全量查询配置，本地复刻需要补齐该操作的材料。

材料与凭据必须区分：

| 类别 | 内容 | 来源与状态 |
| --- | --- | --- |
| 协议 profile | profile_id、游戏版本、同步数据版本、content_hash、操作编号映射 | 已从 `mirror.lcta.top` 匿名取得，哈希校验通过 |
| codec 材料 | content_hash、xor_source、base64_source | 已匿名取得且哈希通过；不应在日志输出具体值 |
| Steam 身份证明 | 当前用户授权生成的短期证明 | 仍未生成，不等于公开 Steam ID |
| 游戏会话 | 游戏 UID、游戏认证结果、版本上下文 | 登录成功后产生，本次未获取 |
| SOM 服务令牌 | 工作台登录及托管权限 | 证明协议材料不需要它；本地封装应继续避免依赖 SOM 账号 |

客户端读取材料的依据为 `ServiceApiClient.GetCodecLiteralsAsync`、
`GetProtocolProfileAsync`、`ProtocolProfileCache` 和 `ProtocolProfileFile`。
客户端将材料缓存成文件供 helper 使用；缓存需要复算内容哈希，
而不是只相信文件自报哈希。操作编号依赖游戏构建，缺失时不能猜测回退。
`CodecLiterals` 源码表明材料来自游戏构建，但不同文件对分发许可的注释
存在差异，不能将公开下载等同于拥有自由再分发许可。

现有独立诊断入口：

```powershell
.\venv\Scripts\python.exe -m functions.base.player_core.protocol_probe
.\venv\Scripts\python.exe -m functions.base.player_core.protocol_probe --remote
.\venv\Scripts\python.exe -m functions.base.player_core.protocol_probe --remote --game-version 1.121.1
.\venv\Scripts\python.exe -m functions.base.player_core.protocol_probe --materials-dir <材料目录>
```

`--remote` 默认访问 `https://mirror.lcta.top`，可用 `--base-url` 覆盖；
收到 HTML 时返回 `frontend_html`，提示误连网页前端。诊断按公开规范化规则
复算 `content_hash`，并在提供 `--game-version` 时报告版本是否匹配，但只输出
布尔字段与缺项，不输出材料值。匿名材料获取现已验证完成（`materials_ready=true`），
剩余缺项为：本机游戏版本匹配、Steam 身份证明提供器、游戏登录与单次资料传输。
当前仍是前置诊断框架，不是完整 SOM 登录复刻，也没有获取真实游戏资料。

## 结论

SOM 使用游戏服务的登录态获取账号数据，不是从 Steam 的游戏时长接口读取库存。
Steam 身份、游戏会话、SOM 服务账号是三种不同的身份。能登录启动器不等于可以读取游戏账号。
SOM 的桌面端和托管服务器共同完成流程；仅移植服务器的 refresh 无法独立运行。

| 证据（相对参考仓库） | 职责 |
| --- | --- |
| `client/native/steam_auth_helper/README.md` | 依赖当前 Steam 客户端的身份验证，短期证明不作为持久化玩家资料 |
| `client/src/ui/SeedOfMirrorClient/ClientSessionController.cs` | 分别处理服务登录、Steam 登录、恢复会话、重新授权和会话失效 |
| `server/src/domain/session_lifecycle.py`、`server/src/automation/repository.py` | 按账号与会话代次管理状态，避免同一会话重复全量刷新 |
| `server/src/automation/adapter.py:1865` 的 `refresh` | 会话开始时获取 LoadUserDataAll 全量视图，从响应提取 updated，再构建快照并补充编队和通行证信息 |
| `server/src/automation/adapter.py:1681`、`server/src/engine/resources.py` | 归一化等级、脑啡肽、道具和章节状态；后续业务回执只覆盖出现的字段 |

SOM 的定时资源估算和业务回执更新不是新的全量查询。编队只证明已装备内容，不能计算全部人格与 E.G.O 持有数。
本机 `addons/MOS/scr.py` 的 `_panel_request` 仅调用回环地址的工作台，不能据此认定它实现了游戏认证。

## 启动器决策

1. 游戏资料只接官方来源。已确认的是游戏客户端使用的服务，尚未验证 Project Moon 为第三方提供的授权方式或只读范围。官方主页未列出开发者契约，不能据此断言不存在。
2. 在确认授权前保持 `fetch_official=None`。接入前需明确授权入口、账号归属、只读查询契约、是否影响游戏登录和有效期。若必须新建互斥游戏会话，则不在后台自动登录。
3. 经授权后在 `player_core` 内实现本地提供器，启动器账号哈希仅作缓存分区，不作游戏身份凭据。核对游戏账号绑定后才合并，禁止跨账号复用。只保留白名单业务字段，不持久化原始响应，不向启动器服务器发送游戏资料。
4. 初始化按开关读取一次，切换账号隔离快照，游戏启动暂停，游戏退出后单次刷新。运行中不轮询玩家数据，不重试登录。无授权、超时或响应不完整时保留原快照及其时间，未确认收藏保持未知。
5. 接入验收：验证两账号切换、游戏运行中零查询、重复事件去重、失效后停止、空库存与缺失字段区分、日志与数据库无认证信息。现有模拟响应测试不代表真实联网成功。
