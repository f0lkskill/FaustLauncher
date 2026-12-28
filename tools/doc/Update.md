# 版本更新策略

> 面向维护者。说明 `functions/update/version_staging.py`、`functions/update/updater_launcher.py`
> 与 `tools/build_temp/updater.vbs` 如何配合完成一次启动器自更新。

## 一句话

**两条进程接力**：旧启动器（Python）负责"把新版本下载、校验、解压到暂存区，并把用户设置合进新包"，然后主动退出；独立的 `updater.vbs`（Windows 自带 `wscript.exe`）负责"等旧启动器退出后，把安装目录事务式地换成新版本，再把新启动器拉起来"。任何一步失败都尽量回滚到旧版本；下次启动可复用已经下载/解压好的包，不用重下；但同一版本连续尝试 3 次仍未成功时，会删除本地已有包、完全重置更新信息并重新完整下载一次（计数归零，强制更新继续）。

```
┌──────────────────────────── 阶段 1：旧启动器 (Python) ────────────────────────────┐
│ version_staging.install_version(version, url)                                      │
│  0. 同一目标版本 attempts ≥ 3（已连续 3 次写回失败）→ 删整个暂存目录（包/解压/    │
│     结果/日志/state），重置 state.json 且 attempts=0，按下面 2→7 重新完整下载一次  │
│  1. 有完整解压目录(.faust_ready)？ ── 是 ─► 复用，跳过下载/解压                     │
│  2. 有校验通过的 zip？ ── 是 ─► 跳过下载；否 ─► 下载 → 校验(7z/zip)                  │
│  3. 解压到 work/<ver> → 找到 FaustLauncher/ → 校验关键文件 → 写 .faust_ready        │
│  4. sync_setting.sync_settings：用户设置合进新包（不覆盖新包的版本号）              │
│  5. 写 state.json (phase=writeback_started, attempts+1)，删旧 updater_result.txt   │
│  6. launch_updater：复制 updater.vbs 到 %TEMP%\FaustUpdater-*                       │
│     需要写安装根/缓存 → runas 提权；否则普通模式                                   │
│  7. 启动 updater.vbs → os._exit(0)（让出 exe/_internal 文件锁）                    │
└────────────────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌──────────────────────────── 阶段 2：更新器 (updater.vbs) ─────────────────────────┐
│  1. 解析参数（--root --stage --source --version --pid --mode --result --log）      │
│  2. ValidateLayout：安装目录/源目录/new 关键文件齐全                               │
│  3. MigrateLegacyDirs：清理老的 _update_tmp/_update_bak                            │
│  4. WaitForLauncherExit：WMI 等 pid 退出，必要时结束仍锁文件的同源进程             │
│  5. 恢复上次中断的提交：_internal 缺失且备份存在 → 备份搬回                        │
│  6. 清理 stageRoot / bakRoot 残留（合并旧皮肤）                                    │
│  7. Stage：sourceDir ──复制──► stageRoot（安装盘事务区）                           │
│  8. Commit（事务式）：                                                             │
│       旧 _internal → bakRoot\_internal；stageRoot\_internal → 安装目录\_internal   │
│       顶层文件（exe/LICENSE/README…）：旧→备份，新→安装                            │
│       其它子目录：按文件逐个 旧→备份，新→安装                                     │
│  9. VerifyInstalled：关键文件在不在                                                │
│      任何一步失败 → RollbackCommit（备份搬回）→ result=failed → 拉起旧版          │
│ 10. 成功：合并旧 _internal 里的用户皮肤；删 bakRoot/stageRoot/source               │
│            result=success；NormalizeInstallAcl；拉起新 FaustLauncher.exe          │
│            （提权模式下用 explorer.exe 去提权拉起）                               │
└────────────────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌──────────────────────────── 阶段 3：下次启动 ─────────────────────────────────────┐
│ 后台线程 cleanup_staging_on_startup()：                                            │
│   current == target  → 更新已落地：删整个暂存目录、清旧 cache\new_version*         │
│   target  > current  → 更新未完成：保留 zip/解压目录，下次直接复用重试            │
│   其它              → 直接删暂存                                                  │
│ 上次更新器写回 failed → 启动界面之前弹出「更新失败」消息框：简明提示 + 原始错误   │
│   （结果被消费一次，不重复弹；日志仍保留在 logs\updater.log）                      │
│ 下次 install_version 开头会打印上次 updater_result.txt 的 status/stage/error      │
└────────────────────────────────────────────────────────────────────────────────────┘
```

## 目录与文件职责

| 路径 | 何时存在 | 作用 |
| --- | --- | --- |
| `<安装目录>`（如 `D:\FaustLauncher`） | 始终 | 正式运行目录：`FaustLauncher.exe`、`_internal/`、`config/` 等 |
| `%LOCALAPPDATA%\FaustLauncher\versions\<安装目录标识>\` | 更新过程中 | **暂存根 `stageBase`**，按安装目录路径哈希隔离（多份安装互不干扰） |
| └ `packages\FaustLauncher_<ver>.zip` | 下载后 | 更新包（失败时可复用，不重下） |
| └ `work\<ver>\FaustLauncher\` | 解压后 | 新版本目录 `sourceDir`；`.faust_ready` 标记解压完整 |
| └ `state.json` | 全程 | `target_version`、`attempts`、`phase`、`new_dir`、`last_error` |
| └ `updater_result.txt` | 更新器写出 | 最近一次结果：`version/status/stage/error/time` |
| └ `logs\updater.log` | 更新器写出 | 更新器逐步日志（每次启动 mode/pid/elevated、失败原因、回滚） |
| `%TEMP%\FaustUpdater-<rand>\updater.vbs` | 启动更新器瞬间 | 更新脚本副本，避免脚本自身被占用或受安装目录权限影响 |
| `<安装目录>\cache\update_tmp`（`stageRoot`） | 写回期间 | 新版本在安装盘的暂存副本 |
| `<安装目录>\cache\update_bak`（`bakRoot`） | 写回期间 | 旧文件备份（回滚用） |

**一条固定规则**：下载/解压缓存永远在 `%LOCALAPPDATA%`（C:），写回事务区永远在
`<安装目录>\cache`（安装盘）。`updater.vbs` 的提交阶段全部是同盘改名：
`FileSystemObject.MoveFolder` 不支持跨盘（错误 70「没有权限」），而把事务区固定到
安装盘后，提交/回滚里的 `MoveFolder`、`MoveFile` 都只在安装盘内改名，不存在跨盘移动。
跨盘只发生一次：`stage` 步骤用 `CopyFolder`/`CopyFile` 把新版本从 C 的缓存复制到
安装盘的 `update_tmp`（复制本身支持跨盘）。

## 这样设计的原因

- **为什么需要独立的 updater.vbs**：Windows 上运行中的 exe 与 `_internal` 里的 dll 不能覆盖，
  必须有进程外的东西在启动器退出后替换文件。用 VBS 是因为 `wscript.exe` 系统自带、
  不受 PowerShell 执行策略限制、也不用额外分发可执行文件。
- **为什么暂存放 `%LOCALAPPDATA%`**：不占安装目录、失败后能直接复用已下载/解压的包，
  且无需管理员权限即可写；安装目录只在写回瞬间被触碰。
- **为什么提交要备份/回滚**：防止更新一半断电、被杀、文件被占用把启动器弄坏。
  先备份、再替换，失败把备份搬回。
- **为什么有提权分支**：安装目录不可写（如 Program Files）时启动器用 `runas` 拉起更新器；
  提权模式下更新完用 `explorer.exe <exe>` 以普通权限重启启动器。
- **为什么有进程清理**：残留的 `FaustLauncher.exe`（含后台/子进程）会锁 `_internal`，
  更新器按路径/命令行匹配并结束它们。
- **为什么有 legacy 模式**：兼容尚未升级的旧客户端——旧启动器把包放在
  `<安装目录>\cache\new_version\FaustLauncher` 并直接调 `updater.vbs`（无参数）。
- **为什么更新后要 `NormalizeInstallAcl`**：提权写回可能留下"仅管理员/无所有者"ACL，
  导致普通权限运行的启动器/游戏读不到文件；写回后统一给 `lang` 目录归一化 ACL。
- **为什么连续 3 次失败要重置**：`state.json` 的 `attempts` 每次启动更新器前 +1。
  达到 `MAX_UPDATE_ATTEMPTS`（3）后仍失败，说明本地缓存的包/解压内容本身可能有问题，
  继续复用只会反复失败；此时删除整个暂存目录（包、解压目录、结果、日志、state）并
  把 `attempts` 归零，再按正常流程完整重新下载一次。强制更新不会因为尝试次数多而取消，
  新的一轮重新计数（下载/写回成功后 `attempts` 从 1 开始累计）。
- **为什么失败要弹窗**：更新器在启动器退出后运行，失败发生在后台进程里（写日志后
  自动回滚并重新拉起旧启动器），用户原本看不到任何提示。启动器再次启动时会读取
  `updater_result.txt` 里 `status=failed` 的结果，弹出「更新失败」消息框：先给出
  对应阶段的简明提示，再附上原始错误（`error=` 字段），然后消费掉这条结果。

## 失败排查顺序

1. `%LOCALAPPDATA%\FaustLauncher\versions\<标识>\updater_result.txt` → `status/stage/error`。
2. 同目录 `logs\updater.log` → 看 `updater start ... elevated=...`、`commit failed: ...`、
   `rollback ...`、`terminated processes [...]`。
3. 同目录 `state.json` → `target_version / attempts / phase / last_error`。
4. 安装目录存在旧文件说明回滚成功；`<安装目录>\cache\update_bak` 还在说明上次中断，下次更新器会先恢复。
5. 如果 `updater_result.txt` 已被消费（启动时弹过错误框后删除），以 `logs\updater.log` 为准。

常见错误：
| error | 含义 / 原因 |
| --- | --- |
| `backup _internal failed: 没有权限` | 历史 bug：暂存在 C:、安装在 D:，`MoveFolder` 跨盘报 70（已修：事务区固定为 `<安装目录>\cache`，不再有跨盘 Move） |
| `backup _internal failed: <被占用>` | 有进程仍锁着 `_internal` 内文件，检查进程清理是否覆盖 |
| `replace _internal failed` / `merge subdir failed` | 新文件写入失败（权限/占用/磁盘） |
| `installed files verification failed` | 替换后关键文件缺失（多半包不完整或中途失败） |

## 测试覆盖

- `tests/test_update_new_chain.py`：暂存路径、下载/解压/复用、settings 同步、启动清理。
- `tests/test_update_integration.py`：真实 `updater.vbs` 完整成功更新、进程锁等待、
  提交失败回滚后复用重试、旧客户端（legacy）升级。
- `tests/test_update_cross_volume.py`：安装目录在副盘符、暂存在系统盘时的跨盘符更新。
  （仅有一个可写盘符的机器自动跳过。）
- `tests/test_update_failure_notice.py`：更新器失败结果被整理成「简明提示 + 原始错误」、
  结果只消费一次；真实 updater 失败后能读取并消费该结果。
