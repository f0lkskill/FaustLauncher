# SOM 玩家数据获取与 FaustLauncher 接入决策

核查版本：[SeedOfMirror d3eb64f3](https://github.com/HZBHZB1234/SeedOfMirror/tree/d3eb64f3)。
以下是静态源码结论，未登录游戏或向游戏服务器发请求。

## 协议材料专项核查（2026-12-17）

本次向用户指定的 `https://som.lcta.top` 查询了两个公开材料路由：
`/api/v1/protocol/profile` 和 `/api/v1/protocol/codec-literals`，
均返回 HTTP 403。未登录，未发送身份票据，未重试绕过拦截。
`overview` 页面可返回 HTML，不说明 API 允许访问。
源码 `server/src/api/routes/identity.py` 将材料分发描述为无需认证；
因此不能把部署环境的 403 直接解释为缺少 SOM 用户令牌。

材料与凭据必须区分：

| 类别 | 内容 | 来源与状态 |
| --- | --- | --- |
| 协议 profile | profile_id、游戏版本、同步数据版本、content_hash、操作编号映射 | SOM 分发；本次被拒绝 |
| codec 材料 | content_hash、xor_source、base64_source | SOM 分发；本次被拒绝；不应在日志输出具体值 |
| Steam 身份证明 | 当前用户授权生成的短期证明 | 本次未生成，不等于公开 Steam ID |
| 游戏会话 | 游戏 UID、游戏认证结果、版本上下文 | 登录成功后产生，本次未获取 |
| SOM 服务令牌 | 工作台登录及托管权限 | 仅使用公开材料接口时，源码不要求它；本地封装不应引入这套账号依赖 |

客户端读取材料的依据为 `ServiceApiClient.GetCodecLiteralsAsync`、
`GetProtocolProfileAsync`、`ProtocolProfileCache` 和 `ProtocolProfileFile`。
客户端将材料缓存成文件供 helper 使用；缓存需要复算内容哈希，
而不是只相信文件自报哈希。操作编号依赖游戏构建，缺失时不能猜测回退。
`CodecLiterals` 源码表明材料来自游戏构建，但不同文件对分发许可的注释
存在差异，不能将公开下载等同于拥有自由再分发许可。

现有独立诊断入口：

```powershell
.\venv\Scripts\python.exe -m functions.base.player_core.protocol_probe
.\venv\Scripts\python.exe -m functions.base.player_core.protocol_probe --materials-dir <材料目录>
```

期望文件名为 `profile.json` 和 `codec-literals.json`，支持路由响应信封
和扁平缓存对象。诊断仅验证结构、明确缺项，不代表完整性和版本已验证。
`--remote` 显式开启单次材料查询，不自动重试，不读取浏览器登录状态。
当前只是前置诊断框架，不是完整 SOM 登录复刻，更没有获取真实游戏资料。
下一步先由部署维护者解释 403 或提供可合法使用的材料文件，再进行哈希和
本机版本验证；无需为解决此阶段问题提供个人账号凭据。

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
