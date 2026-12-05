# tools/ — 开发与排障工具

根目录只留**入口和基本文件**（`main.py` ...），其余零散的小工具都收到这里，按用途分目录。

> `tools/` 整体被 `.gitignore` 当成"本地脚手架目录"忽略（`**/tools/` + `/tools/*`）。
> 下面这些**手写工具要入库**，所以在 `.gitignore` 末尾逐项放行了
> `tools/README.md` / `tools/dev/` / `tools/diag/` / `tools/run/` / `tools/doc/` /
> `tools/build/` / `tools/workflow/` / `tools/build_temp/updater.vbs`；

| 目录 | 放什么 |
|---|---|
| `build/` | 打包：可视化构建工具 + PyInstaller spec |
| `build_temp/` | 打包输入：`updater.vbs`（唯一入库的文件，其余是产物，包含在本项目独立发布的附属构建文件内，不入库） |
| `dev/` | 开发时跑的小脚本（统计、检查） |
| `diag/` | 线上排障用的一次性诊断脚本（网络/云端/缓存） |
| `run/` | 免记命令的启动快捷方式（`.bat`，双击即用） |
| `doc/` | 面向二次开发的文档 |
| `workflow/` | YisangMirrorFlow：单页融合（打包 + 信息 + 发布）。把 `.zip` / `.bank` 批量打包成 `.carra2` / `.rebank`、导入时自动解包 zip/7z/rar；包内就地填写 Mod/插件信息并发布到云端（版本自增、插件包免打包） |
| `preview/` | 界面预览图与预览页（本地产物，不入库） |

## build/

| 文件 | 用法 | 说明 |
|---|---|---|
| `build.py` | `python tools/build/build.py` | 可视化构建工具（pywebview）：PyInstaller → 复制运行环境/资产/配置 → 压缩 7z → 可选发布。产物统一落在 `cache/artifacts/`。**素材没拉时第一步就报错**并提示去跑 `assets.bat fetch` |
| `FaustLauncher.spec` | `python -m PyInstaller tools/build/FaustLauncher.spec` | PyInstaller 配方。源路径全部锚定仓库根（`SPECPATH` 现在是 `tools/build/`，不能直接拿来拼 `web/`、`config/`），所以不依赖当前工作目录 |
| `assets_pack.py` | `python tools/build/assets_pack.py pack\|status\|fetch\|upload` | 素材资源包：制作 / 校验 / 拉取 / 发布。素材（`assets/images`、`assets/voices`、皮肤图片）不入库，靠它分发；包是"**解压到仓库根即合并**"的覆盖包，内含逐文件 sha256 清单 |

> **发布写笔记需要令牌**：服务端 `/api/note/write`（兼容 `/update/`）已禁止匿名写入。
> 运行 `build.py` 的版本信息上传、`workflow` 的 Mod/插件发布、`functions.hook.push_cloud()`
> 前，在本机设置环境变量 `NOTE_WRITE_TOKEN`，或把令牌写入
> `config/note_write_token.key`（该文件已 gitignore，不会随客户端发布）。未配置时
> `write_note()` 会本地直接失败，不发任何请求。

## build_temp/

| 文件 | 说明 |
|---|---|
| `updater.vbs` | 版本更新器：启动器下载新版本后以 `wscript` 运行它，由它把新版本文件覆盖到安装目录。**必须入库**（换机器/重新 clone 后 `build.py` 找不到就会直接报错），`.gitignore` 里为此专门放行了这一条 |

> 这个目录里其它的 `addons/ lang/ mods/ _internal/` 是历史构建产物（不入库、也没有任何代码引用），可以随时删。

> 打包产物统一落在 `cache/artifacts/`：`build/`（PyInstaller workpath + 内嵌 `web_config_data`）、
> `dist/`、`build_<版本>/`（最终发布目录）、`packages/`（7z 与资源包）。仓库根只留源码和运行期目录。

## dev/

| 工具 | 用法 | 说明 |
|---|---|---|
| `count_lines.py` | `python tools/dev/count_lines.py [目录]` | 统计 `.py`/`.js`/`.html` 行数并排行。**不带参数默认统计整个仓库**（按脚本位置推仓库根，不受当前工作目录影响） |
| `audit_log.py` | `python tools/dev/audit_log.py` | 统计注释 / 文档串 / `print()` / 日志调用的分布，用来评估日志与注释改造的范围 |
| `test_logger.py` | `python tools/dev/test_logger.py` | 日志系统冒烟测试：四个级别的渲染、`print` 归 INFO、按级别归档是否生效 |

## doc/

| 文档 | 说明 |
|---|---|
| `Logging.md` | 日志系统约定：行格式、四个级别的用法、各出口分工、`[文件:行号]` 的来源推断、日志文件与按级别归档 |
| `MakeAnAddon.md` | 插件开发：目录结构、`scr.py` 回调、自定义汉化源注册 |

## diag/

| 工具 | 用法 | 说明 |
|---|---|---|
| `webnote_diag.py` | `python tools/diag/webnote_diag.py` | 云端访问自检：逐个源打印解析 / 连接 / 握手 / 响应状态与耗时 / 缓存命中情况。用户反馈"浏览器能开、启动器云端全失败"时用它定位卡在哪一环 |
| `enkephalin_probe.py` | `python tools/diag/enkephalin_probe.py` | 脑啡肽内存读取自检：找进程 / `OpenProcess` 权限 / `GameAssembly.dll` 基址与大小 / 逐级指针 / 最终值，逐步打印。**不依赖启动器**，游戏跑着就能单独测。`--watch` 连续读、`--raw` 只出数字、`--json` 机器可读；退出码 0 成功 / 1 游戏没开 / 2 权限被拒 / 3 找不到模块 / 4 指针链断 |

## workflow/ — YisangMirrorFlow

独立的小工具，不复用启动器主界面。合并前端分两页，共用顶部常驻标题栏（品牌 + 页面切换）：

- **打包工作流**：总览页管理多个“包”，每个包点开始后单独开一个打包窗口，可并行跑。
- **扩展工具**：包装 Mod / 生成插件模板 / 发布 Mod·插件信息到云端。

| 文件 | 说明 |
|---|---|
| `main.py` | 入口：`python tools/workflow/main.py` 打开合并前端；`--worker --package-dir <目录>` 是内部子进程入口 |
| `core.py` | 包/文件管理、游戏路径、`.workflow_job.json` 状态、启动 worker |
| `overview_api.py` | 合并前端的 pywebview API（包管理 + 解包/打包 + 游戏目录 + 窗口控制） |
| `extension_api.py` | 扩展工具后端（包装 Mod / 生成插件模板 / 发布 Mod·插件），并入 OverviewApi |
| `worker.py` | 启动 `mod_loader --package-only`，并复用 `web/mod_loader` 页面显示打包进度 |
| `mods/` | 用户数据：每个包一个文件夹，不入库 |
| `settings.json` | 本工具的设置（覆盖游戏路径、线程数），不入库 |

> 前端页面在 `web/mod_workflow/`（`index.html` / `app.js` / `style.css`），通过
> `apply_window_chrome` 注入共享主题与常驻标题栏；扩展工具的包装/发布功能复用
> `functions/tools/post_extension_tools.py`（启动器不再提供该入口，也不再需要开发者密钥）。

打包规则：
- `.zip` → `.carra2`（lunartime 压缩）
- `.bank` → `.rebank`（需要游戏目录里的原版 bank 做对照）
- `.carra2` / `.rebank` 原样保留；不启动游戏、不修改游戏目录、不备份原版文件

解包规则：
- 点“解包”会处理包根目录下的全部 `.zip`
- 每个 zip 取第一个顶层目录，把里面的内容解压到包根目录；没有顶层目录时按 zip 根目录解压
- 同名文件直接覆盖；原 `.zip` 保留

运行环境：用启动器自带的 `venv\Scripts\python.exe`（pywebview）；打包阶段会自动切到
`resources\mod_loader\_internal\venv\Bins\python.exe`（UnityPy / FMOD）。

## run/

| 快捷方式 | 等价命令 | 说明 |
|---|---|---|
| `assets.bat` | `python tools/build/assets_pack.py <动作>` | 素材资源包：`pack`（生成 `cache/artifacts/packages/faust-assets.zip`）/ `status`（本地 vs 包）/ `fetch`（下载合并）/ `upload`（gh 发布）。**不带参数＝pack**。clone 之后先跑 `assets.bat fetch` |
| `upload_assets.bat` | `pack` + `upload` 两步 | **素材改动后的一键发布**：先查关键素材在不在 → `pack`（覆盖 `cache/artifacts/packages/faust-assets.zip`）→ `upload`（覆盖 Release `tag=assets` 的资产）。可选参数传版本号（默认今天日期）。任何一步失败就中止，不会拿旧 zip 去传。改完素材、想让别人 `fetch` 到新版就跑它 |
| `debug.bat` | `python main.py --debug` | 调试模式启动启动器（`--debug` 不重定向 stdout，控制台能直接看到输出） |
| `yisang_workflow.bat` | `python tools/workflow/main.py` | 打开 YisangMirrorFlow 合并前端（打包工作流 + 扩展工具） |
| `yisang_workflow_dev.bat` | `python tools/workflow/main.py --debug` | 开发调试启动（pywebview 调试/devtools） |
| `update_hook.bat` | `python -m functions.hook.main update` | 手动重建并上传偏移索引（约 1~2 分钟满核）请先挂起游戏之后再运行 |

这几个 `.bat` 都先 `cd /d "%~dp0..\.."` 回到仓库根再执行，所以**双击、从任意目录调用都能用**；
找不到 `venv\Scripts\python.exe` 时自动退回 PATH 里的 `python`。