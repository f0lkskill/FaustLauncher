<a id="top"></a>

<div align="center">

<img src="previews/readme/icon.png" alt="FaustLauncher 图标">

# FaustLauncher

[![版本](https://img.shields.io/github/v/release/f0lkskill/FaustLauncher?style=flat-square&label=%E7%89%88%E6%9C%AC&color=6366f1&labelColor=2b2f3a&logo=github&include_prereleases)](https://github.com/f0lkskill/FaustLauncher/releases)
[![平台](https://img.shields.io/static/v1?style=flat-square&label=%E5%B9%B3%E5%8F%B0&message=Windows%2010%20%7C%2011&color=9ca3af&labelColor=2b2f3a&logo=windows&logoColor=white)](#stack)
[![许可证](https://img.shields.io/static/v1?style=flat-square&label=%E8%AE%B8%E5%8F%AF%E8%AF%81&message=CC%20BY-NC-SA%204.0&color=6366f1&labelColor=2b2f3a&logo=creativecommons&logoColor=white)](LICENSE)
[![Stars](https://img.shields.io/github/stars/f0lkskill/FaustLauncher?style=social)](https://github.com/f0lkskill/FaustLauncher/stargazers)
[![下载量](https://img.shields.io/github/downloads/f0lkskill/FaustLauncher/total?style=flat-square&label=%E4%B8%8B%E8%BD%BD%E9%87%8F&color=6366f1&labelColor=2b2f3a&logo=github)](https://github.com/f0lkskill/FaustLauncher/releases)

[这是什么](#about) · [功能特性](#features) · [界面导览](#ui) · [界面预览](#preview) · [快速开始](#quickstart) · [工作原理](#how) · [Mod 与插件](#mods) · [下载中心](#download) · [自定义汉化](#translation) · [创意工坊](#workflow) · [运行模式](#cli) · [二次开发](#dev) · [常见问题](#faq) · [更新日志](https://github.com/f0lkskill/FaustLauncher/releases)

</div>

<p align="center">
  <img src="previews/preview_1.png" alt="FaustLauncher 主界面" width="760">
</p>

---

<a id="about"></a>

## 📖 这是什么

**FaustLauncher** 是《边狱巴士 (Limbus Company)》玩家的一体化启动器：把**汉化更新、游戏美化、Mod 与插件管理、自定义翻译、云端资源下载、成就与账号**收进一个界面。点一次「启动游戏」，后端按固定流水线处理完所需文件，再把游戏拉起来。

它不只是导航页，而是真正动手处理本地文件的一层：下载并复制汉化包、应用文本补丁与美化、投放 Mod 资源、拉起插件宿主、最后启动游戏或交给 Steam。

> [!NOTE]
> **可逆性的边界**：文本改动有快照，被禁用的记录会自动还原；但 Mod 视觉资源默认**不在游戏退出时自动恢复**（设置「退出时不恢复Mod资源」默认开启）。要彻底还原游戏资源，请使用资源页的「强卸载」或 Steam 文件完整性验证。

<a id="features"></a>

## ✨ 功能特性

| | | | |
|:---:|:---:|:---:|:---:|
| 🚀<br>**一键启动**<br><sub>复制汉化 → 文本补丁 → 美化 → 字体 → 插件事件 → Mod → 游戏</sub> | 🌐<br>**汉化更新**<br><sub>零协会 / OurPlay 普通版 / 神人版；4 种下载方式可选</sub> | 🎨<br>**界面美化**<br><sub>气泡渐变 · 技能与 EGO · Buff · Tip · 字体替换</sub> | 🧩<br>**Mod + 插件**<br><sub>依赖排序 · 独立宿主 · 运行入口 · 本地导入与重装保留设置</sub> |
| 📝<br>**自定义翻译**<br><sub>文本树 / 搜索替换 / 分层 changes.json / 更新后保留修改</sub> | 📥<br>**下载中心**<br><sub>云端插件与 Mod · 任务抽屉 · 取消与重试 · 自动补依赖</sub> | 🏆<br>**成就与账号**<br><sub>战斗事件观测 · 云端同步 · 改名冷却 · 公告收件箱</sub> | 🛠️<br>**创意工坊**<br><sub>YisangMirrorFlow：打包 carra2/rebank、包装与发布资源</sub> |

<a id="ui"></a>

## 🖥️ 界面导览

主界面共 10 个导航页（默认 Web UI，旧 Tk UI 可用 `--tk-ui` 启动）：

| 页面 | 作用 |
|:---|:---|
| 主页 | 启动游戏 / 汉化更新、游戏路径与汉化源状态、更新内容与随机推荐、流水线进度 |
| 资源管理 | 已安装插件 / Mod 卡片、启停、重装、删除、强卸载、打开目录、运行入口 ▶、依赖卡片 |
| 下载中心 | 云端插件 / Mod 搜索分页、详情模态、一键下载、任务抽屉与进度 |
| 实用工具 | 7 个工具卡（见下表，点卡片图标启动独立窗口） |
| 快捷方式 | 常用目录与链接入口 |
| 玻璃窗 | 皮肤列表、解锁条件、换肤与旧版本自动下载 |
| 收件箱 | 云端公告与本地已读状态（未读红点） |
| 用户 | 账号信息、头像、成就（已完成 / 未完成 / 搜索 / 稀有度）、云端同步 |
| 设置 | 分组页签：通用 / 美化 / Mod / 翻译 / 其它 / 成就；单项重置与恢复默认 |
| 关于 | 版本信息、项目与社区链接 |

Web 工具页的 7 个工具：

| 工具 | 作用 |
|:---|:---|
| 🔧 自定义汉化 | 可视化编辑 `lang/` 下任意 JSON，按层保存差异补丁 |
| 📝 字体修改 | 选择并替换汉化包字体 |
| 💻 渐变文本处理器 | 生成 Unity 富文本渐变色代码（支持起止色与渐变系数） |
| 📂 文件夹超链接 | 创建符号链接，转移 C 盘资源 |
| 📖 今日指令 | 娱乐向的「食指指令」 |
| 🧩 创意工坊 | YisangMirrorFlow 打包 / 包装 / 发布 Mod 与插件 |
| 🚀 零协会 CDN 优选 | 自动选择更优 CDN |

旧 Tk UI 还额外提供「自动汉化」与「Mod 管理器」入口。

<a id="preview"></a>

## 🖼️ 界面预览

| 主界面 | 插件与 Mod 管理 | 社区下载中心 |
|:---:|:---:|:---:|
| <img src="previews/preview_1.png" alt="主界面" width="100%"> | <img src="previews/preview_2.png" alt="插件与 Mod 管理" width="100%"> | <img src="previews/preview_3.png" alt="社区下载中心" width="100%"> |

| 关于界面 | 个性化设置 | 工具组 |
|:---:|:---:|:---:|
| <img src="previews/preview_4.png" alt="关于界面" width="100%"> | <img src="previews/preview_5.png" alt="个性化设置" width="100%"> | <img src="previews/preview_6.png" alt="工具组" width="100%"> |

<a id="quickstart"></a>

## 🚀 快速开始

1. 到 [Releases](https://github.com/f0lkskill/FaustLauncher/releases) 下载最新版，解压到**不需要管理员权限**的目录。
2. 双击 `FaustLauncher.exe`。
3. 在「设置」里确认**游戏安装路径**指向 `LimbusCompany.exe` 所在目录；启动器会校验该路径。
4. 回主页点 **「启动游戏」**，等待流水线完成；更新内容显示在主页「当前版本」卡片里。
5. 可选：在「设置」调美化 / Mod / 音效 / 主题，在「玻璃窗」换皮肤，在「实用工具」里用自定义汉化、字体、渐变与创意工坊。

> [!IMPORTANT]
> 游戏路径必须指向 `LimbusCompany.exe` 所在的那一层目录。路径不对时启动流程会停下来提示，不会去改别的文件。

> [!TIP]
> 启动器自动更新只替换运行时目录（`_internal` 等），`config` / `lang` / `mods` / `addons` 留在原地；更新窗体会显示下载与安装进度。

<details>
<summary>🖥️ 从源码运行 / 自己打包</summary>

```bash
git clone https://github.com/f0lkskill/FaustLauncher.git
cd FaustLauncher
pip install -r requirements.txt

# 素材（图标 / 音效 / 背景 / 皮肤图片）不在仓库里，先拉一次：
tools\run\assets.bat fetch

python main.py            # 默认 Web UI；--tk-ui 旧界面；--debug 调试输出
```

打包：`python tools/build/build.py`（可视化构建工具），或直接用 PyInstaller 跑 `tools/build/FaustLauncher.spec`。各独立窗口以 `main.py --xxx-window` 子进程拉起。

</details>

<a id="how"></a>

## ⚙️ 工作原理

点一次「启动游戏」，后端按固定顺序跑完这条流水线：

```mermaid
flowchart LR
    A["点击启动游戏"] --> B["复制汉化文件"]
    B --> C["应用插件 / 翻译补丁"]
    C --> D["应用美化"]
    D --> E["复制字体"]
    E --> F["生成零协会配置"]
    F --> G["写入用户名"]
    G --> H["触发插件事件"]
    H --> I["加载 Mod → 启动游戏"]
```

| 步骤 | 内容 |
|:---:|:---|
| 1 | 复制汉化文件到游戏语言目录，并转换气泡文本 |
| 2 | 启用插件 / Mod / 自定义翻译的文本补丁（`changes*.json`），禁用项按快照还原 |
| 3 | 应用美化（气泡 / 技能 / EGO / Buff / Tip） |
| 4 | 部署字体 |
| 5 | 生成零协会配置 |
| 6 | 写入用户名（`UserInfo_Friends.json`，可关闭） |
| 7 | 触发插件启动事件（含独立宿主交接） |
| 8 | Mod 投放到 `%APPDATA%/LimbusCompanyMods`，再启动游戏或交给 Steam |

- **文本可回滚**：改前快照在 `cache/changes_backup`，禁用时还原；若游戏文件比快照新超过 2 秒，则认为已被外部改动，不再覆盖。
- **失败不阻塞**：非关键步骤只记日志继续；复制汉化 / 字体失败会弹窗提示但继续尝试后续步骤。
- **成就观测**走独立子进程 `--achievement-hook`，只读解析战斗与按键事件，可在设置里关闭；偏移索引在观测子进程启动时后台刷新。

<a id="mods"></a>

## 🧩 Mod 与插件

### 插件（addons）

- 每个插件是 `addons/<目录>/`，必须包含 `addon_info.json` 与 `scr.py`；单个坏插件不会影响其它插件载入。
- `requires` 声明依赖：按拓扑顺序载入；缺依赖、循环依赖、依赖不可用会跳过并写明原因。`permanent: true` 的依赖库始终载入且不允许关闭。
- 资源页卡片上的 **▶** 按钮只在插件调用 `register_run_func` 注册过运行入口后出现；点击后后台执行，不卡界面。
- 插件可共享 `ADDON_ARG['Namespaces']` 容器来提供 / 读取工具；可注册托盘菜单项；可注册自定义汉化源。
- 必需插件（当前为 `achievement → WarpHook`）缺失时走云端下载链路自动补齐，失败只降级不阻塞启动。
- 独立宿主进程 `--addon-host` 无窗口运行插件，单实例锁在 `cache/addon_host.lock`；游戏退出即卸载，交接期间游戏已退出则及时结束。

### Mod（mods）

- `mods/<名>/` 里的 `file_names` 资源会被复制到 `%APPDATA%/LimbusCompanyMods`，统一加 `{Mod名}_` 前缀；`.bank` 会生成 `.rebank` 差分包与 `.src` 源 MD5 标记。
- 投放目录用 `launcher_manifest.json` 记录包列表，用于清理陈旧包；文本补丁使用 `changes.json` / `changes_<标记>.json` 与 `changes_layers.json`。
- 支持 `mod_info.json.requires` 依赖（可跨 Mod / 插件），下载中心安装时递归补齐并检测循环。
- 带 `Installer.bat` / `Uninstaller.bat` 的 Mod：脚本执行前校验目标 hash 路径与素材大小，不符则跳过并在流程结束后弹窗汇总可能失效的 Mod；脚本中的 `pause` 会被剥离以免卡住启动器。
- Mod 加载器参数：`--threads=N`；Steam 启动模式下加 `--file-mode`；设置「退出时不恢复Mod资源」→ `--no-clean`（默认开启），「仅清理」→ `--only-clean`。可配置外置加载器路径，否则用内置 `yisangModLoader.exe` 或 venv 直跑源码。

### 安装与重装

- 本地 ZIP / 7z 导入：先在临时目录解包并校验清单，再替换目标目录；坏包或取消不会破坏当前安装。
- 重装时合并旧 `settings`，保留旧目录独有的用户文件与「外来外观 / 外观资源缓存」等同名内容；替换失败会回滚。
- 删除 / 重装前会结束仍占用插件目录的子进程（不会结束游戏进程）；失败重试使用带等待的删除逻辑。

> [!WARNING]
> 视觉 Mod 默认不会在游戏退出后自动还原。要彻底清空 Mod 改动，请用资源页的「强卸载」（会清 carra2 缓存、还原 / 删除 bank 与投放包）或 Steam「验证游戏文件完整性」。

<a id="download"></a>

## 📥 下载中心与云端资源

- 独立「下载中心」页：插件 / Mod 页签、搜索、分页、卡片详情、下载任务抽屉（进度、取消、失败重试、图标缓存）。
- 蓝奏云直链解析：抓分享页 / iframe / downprocess 接口，带进程内与 `cache/lanzou_links.json` 双层缓存，以及限流冷却；原链接失败后立刻改走直链解析，不反复重试原链接。
- Range 分段并行下载 + `.part` 断点续传（大文件才启用）。
- 云端目录缓存供资源页、重装与依赖解析共用；启动时会对比已安装资源版本，后台更新并重载。
- 云端条目（插件与 Mod）的 `requires` 会递归安装依赖，跨类型查找、环跳过；离线时降级读本地清单展示信息。

<a id="translation"></a>

## 📝 汉化与自定义翻译

- 汉化平台：零协会 / OurPlay 普通版 / OurPlay 神人版；下载方式在设置里选择：**蓝奏云转存 / gh-proxy / upfile / GitHub Releases**（不是自动轮询全部源，但单个链路内部有重试）。
- 自定义汉化工具：`lang/` 下任意 JSON 的文本树、搜索 / 替换、图层增删改禁、原始 JSON、打开 changes 目录。
- 补丁格式：普通数组按真实下标记录（`{"[2]": "译文"}`），带 id 的数组按 id 记录；兼容旧位置数组，编辑器与游戏端共用同一套 diff / apply 规则。
- 分层：`changes.json` 为主层，`changes_<标记>.json` 为附加层，`changes_layers.json` 记录禁用状态；被禁用层在编辑器和游戏里都不会应用。
- BOM / GB18030 编码可正常读取；解析失败的补丁不会被保存覆盖成空文件。

<a id="workflow"></a>

## 🧩 YisangMirrorFlow 创意工坊

从「实用工具 → 创意工坊」打开，也可独立运行：`tools\run\yisang_workflow.bat` 或 `venv\Scripts\python.exe tools\workflow\main.py`。

- **打包页**：`.zip → .carra2`、`.bank → .rebank`（需要原版 bank 作对照）；支持进度显示与错误定位。
- **扩展工具页**：把文件包装成 Mod / 插件，自动生成 `mod_info.json` / `addon_info.json`，设置图标、作者、版本、依赖等；版本号与云端相同则自动 +1。
- 导入 zip / 7z / rar 时自动解包；带 `Installer.bat` 的完整包会单独再压 zip 上传，发布前自动展开；`*.json` / 日志等散文件不进发布包。
- 发布走「测验 → 上传 → 提交审核」流程，上传日志窗口可最小化到浮标；发布需要 `NOTE_WRITE_TOKEN` 或 `config/note_write_token.key`。
- 打包失败 / 无打包文件也允许直接按当前包内文件发布；发布状态记录在包内 `.workflow_publish.json`。
- 详细使用说明见 [tools/workflow/README.md](tools/workflow/README.md)。

<a id="cli"></a>

## ⌨️ 运行模式与命令行参数

| 参数 | 行为 |
|:---|:---|
| 无参数 | 默认 Web UI |
| `--tk-ui` | 旧版 Tk 界面 |
| `--web-ui` | 强制 Web UI |
| `--debug` | 输出调试日志 |
| `--addon-host` | 独立插件宿主（无窗口，单实例） |
| `--launcher-mode` | Steam 启动项拉起：静默跑完整后端流程，不建 UI |
| `--file-mode` | 传给 Mod 加载器：直接启动游戏 exe，不再走 Steam |
| `--custom-translation-window` | 独立自定义汉化窗口 |
| `--mod-manager-window` / `--nyos-window` | Mod 管理器 / 今日指令独立窗口 |
| `--update-window [--update-payload ...]` | 版本更新窗口 |
| `--mod-loader-progress --pid N` | Mod 加载进度窗口 |
| `--achievement-hook --log … --output …` | 成就 / 战斗观测子进程 |

> Steam 启动项绑定功能**已下线**：设置页不再提供开关；旧配置键 `steam_launch_with_launcher` 读取恒为关闭、写入被拒绝，启动器初始化时反而会清理遗留的 Steam 启动项。

<a id="stack"></a>

## 🧰 技术栈

| 层 | 技术 |
|:---|:---|
| **界面** | pywebview 6.2.1（WebView2）+ 原生 HTML / CSS / JavaScript，无前端框架；按 `core → ui → features → app` 分层 |
| **后端** | Python 3.14（标准库 + `requests` / `Pillow` 等） |
| **进程间** | pywebview `js_api` 双向桥；独立窗口以 `main.py --xxx-window` 子进程拉起 |
| **打包** | PyInstaller（onedir），运行时收在 `_internal/`，由 `tools/build/FaustLauncher.spec` 描述 |
| **更新** | Windows Script Host（`updater.vbs`，运行时目录暂存回滚） |
| **游戏资源** | UnityPy · texture2ddecoder · astc-encoder · etcpak · fmod_toolkit · pyfmodex |
| **逆向 / Hook** | capstone · pefile · pythonnet（由 pywebview 间接引入，用于偏移索引 / 元数据恢复 / 战斗事件观测） |
| **目标平台** | Windows 10 / 11 |

<a id="structure"></a>

## 📁 项目结构

```text
FaustLauncher/
├─ main.py                       # 入口（默认 Web UI；独立窗口以 --xxx-window 子进程拉起）
├─ tools/                        # 开发 / 打包 / 排障 / 工作流脚本
│  ├─ build/                     #   构建工具 + PyInstaller spec + 资源包脚本
│  ├─ build_temp/                #   打包输入
│  ├─ dev/ doc/ run/             #   小脚本 / 开发文档 / .bat 快捷方式
│  ├─ netfix/ wiki_fetch/        #   网络排障 / 图标抓取（本地产物）
│  └─ workflow/                  #   YisangMirrorFlow 创意工坊
├─ web/                          # 前端
│  ├─ app/                       #   主界面：index.html + css + js(core/ui/features)
│  ├─ app_skins/                 #   皮肤（css / config 在仓库，图片在素材包）
│  ├─ custom_translation/        #   自定义汉化工具界面
│  └─ mod_workflow/              #   创意工坊界面
├─ functions/                    # 后端
│  ├─ base/                      #   设置、路径、账户、日志、Steam 与目标平台
│  ├─ pages/                     #   pywebview API 与各独立窗口入口
│  ├─ extension/addon|mod/       #   插件 / Mod 管理器、独立宿主、进程清理
│  ├─ web_update/ webFunc/       #   云端目录、下载源与缓存
│  ├─ fancy/                     #   游戏美化（气泡 / 技能 / EGO / Tip）
│  ├─ hook/ achievement/         #   偏移索引、元数据恢复、成就与战斗事件
│  ├─ translate/ tools/          #   翻译与扩展工具
│  └─ update/                    #   版本更新流程
├─ assets/                       # 素材（图片 / 语音），不在仓库里，用资源包分发
├─ config/                       # settings.json（用户设置）/ web_config.json（云端地址）
├─ resources/                    # 运行期资源（含 mod_loader，启动器自动下载，不入库）
└─ previews/                     # README 截图与图标
```

<a id="dev"></a>

## 🛠️ 二次开发

| 需求 | 入口 |
|:---|:---|
| 写插件 | [tools/doc/MakeAnAddon.md](tools/doc/MakeAnAddon.md) —— 目录约定、`addon_info.json`、`scr.py`、命名空间与运行入口 |
| 写皮肤 | 复制 `web/app_skins/faust/`，改 `css/style.css` 与 `config.json`（皮肤图片属于素材资源包） |
| 素材资源包 | `tools\run\assets.bat [pack\|status\|fetch\|upload]` —— clone 后先 `fetch`，否则图标 / 音效 / 背景是空的 |
| 发布素材 | `tools\run\upload_assets.bat [版本号]` —— 打包并上传到 Release `tag=assets`（只影响开发者拉取） |
| 打包发布 | `python tools/build/build.py` |
| 工具索引 | [tools/README.md](tools/README.md) —— 每个脚本做什么、怎么跑 |
| 创意工坊 | [tools/workflow/README.md](tools/workflow/README.md) |

> 维护约定：前端改动后请同步提升 `web/app/index.html` 里对应资源的 `?v=NN` 缓存版本号；所有 JS 文件共享全局作用域，新模块要追加到入口脚本之前。

<a id="faq"></a>

## ❓ 常见问题

<details>
<summary>启动器被安全软件拦了 / 进程被杀</summary>

启动器需要读写游戏目录，并做只读的内存观测，容易被误判。请把安装目录加入杀软白名单；如果只是不想用成就与战斗观测，可在设置里关掉，不影响其它功能。
</details>

<details>
<summary>刚更新完游戏，第一次启动明显变慢</summary>

成就监测子进程启动时会后台刷新偏移索引链，占用 CPU 与磁盘；适配完成后后续启动恢复正常。日志见 `logs/achievement_hook.log` 与 `cache/achievement/hook_boot.log`。
</details>

<details>
<summary>成就 / 战斗观测没有生效</summary>

先确认设置里「启用成就监测与战斗观测」已打开，再看 `logs/achievement_hook.log`。成就入口在「用户」页，不在独立导航页。
</details>

<details>
<summary>改了用户名但没有变化</summary>

昵称修改有 1 小时冷却，登录另有 12 小时冷却（服务端也有校验）；冷却结束后可再次修改。「显示用户名」关闭时，游戏里那处文本会还原成原文。
</details>

<details>
<summary>汉化包下载失败</summary>

在「设置 → 翻译下载方式」里换一种方式再试（蓝奏云转存 / gh-proxy / upfile / GitHub Releases）。蓝奏链接会在原链接失败后自动尝试本地直链解析；其它方式按所选链路重试。
</details>

<details>
<summary>自定义汉化改动没生效 / 看不到修改记录</summary>

确认 `changes.json` 放在 `lang/` 根目录（附加层为 `changes_<标记>.json`），且 `changes_layers.json` 里该层没有被禁用。自定义汉化工具窗口能直接打开该目录。BOM 与 GB18030 编码的清单可正常读取。
</details>

<details>
<summary>插件重装后提示文件夹被占用</summary>

重装前启动器会结束占用插件目录的插件子进程（不会结束游戏进程），并对删除做带等待的重试。若仍失败，请关闭游戏 / 资源管理器中占用该目录的窗口后重试。
</details>

<details>
<summary>源码运行报"找不到素材"</summary>

素材不在仓库里。跑一次 `tools\run\assets.bat fetch` 把资源包合并进来即可，详见 [tools/README.md](tools/README.md)。
</details>

<a id="credits"></a>

## 🤝 贡献者

| 头像 | 姓名 | 角色 | 贡献 |
|:---:|:---|:---|:---|
| <img src="previews/readme/contributors/folkskill.png" width="40" height="40" alt="FolkSkill"> | **FolkSkill** | 项目创始人 & 主开发者 | 整体架构设计与核心功能（2025-11-25 立项） |
| <img src="previews/readme/contributors/HZB.png" width="40" height="40" alt="HZBHZB1234"> | **HZBHZB1234** | 项目程序贡献者 | 早期代码贡献与流程指导，LCTA 作者 |
| <img src="previews/readme/contributors/chen.png" width="40" height="40" alt="尘"> | **尘** | 项目程序贡献者 | LC Mod Loader 手机版作者，贡献 rebank 加载机制 |
| <img src="previews/readme/contributors/bob.png" width="40" height="40" alt="Bob"> | **Bob** | 项目程序贡献者 | 修复自定义汉化的递归问题 |
| <img src="previews/readme/contributors/Ariko.png" width="40" height="40" alt="里诺Ariko"> | **民间有色战斗气泡文本作者** | 内容支持 | 持续提供有色战斗气泡文本 |
| <img src="previews/readme/contributors/zeroasso.jpg" width="40" height="40" alt="零协会"> | **零协会** | 汉化支持 | 都市零协会汉化组官方本地化项目 |
| <img src="previews/readme/contributors/community.png" width="40" height="40" alt="社区贡献者"> | **社区贡献者** | 测试 & 反馈 | 使徒 · HZB · 尘 · 海螺 · 庭渡久歌 · 终末之影 · 四季交融 · 快乐咸鱼君 · 盘 等 |
| — | **Chrismick111** | 项目程序贡献者 | 安装 / 重装、补丁规则与状态同步相关修复 |

**反馈渠道**：[Bug 反馈](https://github.com/f0lkskill/FaustLauncher/issues/new?template=bug_report.md) · [功能建议](https://github.com/f0lkskill/FaustLauncher/issues/new?template=feature_request.md) · [讨论区](https://github.com/f0lkskill/FaustLauncher/discussions)

---

## 📜 免责声明（必读）

> [!WARNING]
> 使用本软件即视为您已阅读并同意以下全部内容。

1. **软件性质**：非商业、免费，仅限学习、研究与个人交流，禁止商业用途。
2. **版权归属**：《边狱巴士 (Limbus Company)》及其素材版权归 **Project Moon** 及相关权利方；汉化文本版权归**零协会汉化组**等原权利人。本项目不含盗版内容，请确保您已购买正版游戏。
3. **修改风险**：本软件会写入与修改游戏本地化文件及 Mod 资源；因版本更新、文件结构变更导致游戏无法启动、存档异常或其它损失，**作者与贡献者不承担任何责任**。
4. **风险自担**：使用 Mod、汉化、第三方脚本产生的账号风险（含封禁、处罚）由使用者自行承担。
5. **第三方内容**：通过「下载中心」获取的资源版权归原作者，请自行确认授权与合法性。
6. **版权申诉**：如认为本项目引用了您的受版权保护内容，请通过 [Issues](https://github.com/f0lkskill/FaustLauncher/issues) 联系，我们会尽快处理。

## 📄 许可证

本项目采用 **[CC BY-NC-SA 4.0](LICENSE)**（署名-非商业性使用-相同方式共享 4.0 国际）协议分发：允许为非商业目的查看、学习、修改与再分发，**禁止任何商业使用**；衍生作品须以相同协议共享并保留署名。GitHub 侧栏可能显示为 “Other”，因为 GitHub 不提供该协议的自动识别标签，以 `LICENSE` 文件为准。

部分代码引用自 [LCTA (Limbus Company Transfer Auto)](https://github.com/HZBHZB1234/LCTA-Limbus-company-transfer-auto)，该部分仍遵循其 [MIT 许可证](https://github.com/HZBHZB1234/LCTA-Limbus-company-transfer-auto/blob/main/LICENSE)，原版权声明予以保留。

---

<div align="center">

### ⭐ Star History

[![Star History Chart](https://api.star-history.com/svg?repos=f0lkskill/FaustLauncher&type=Date)](https://star-history.com/#f0lkskill/FaustLauncher&Date)

<p align="center">
  <a href="https://github.com/f0lkskill/FaustLauncher"><img alt="总用户" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ffolkskill.pythonanywhere.com%2Fapi%2Foverview&query=%24.users.total&label=%E6%80%BB%E7%94%A8%E6%88%B7&color=6366f1&labelColor=2b2f3a&style=flat-square&cacheSeconds=600"></a>
  <a href="https://github.com/f0lkskill/FaustLauncher"><img alt="Mod 数量" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ffolkskill.pythonanywhere.com%2Fapi%2Foverview&query=%24.mods.listed&label=Mod&color=6366f1&labelColor=2b2f3a&style=flat-square&cacheSeconds=600"></a>
  <a href="https://github.com/f0lkskill/FaustLauncher"><img alt="插件数量" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ffolkskill.pythonanywhere.com%2Fapi%2Foverview&query=%24.addons.listed&label=%E6%8F%92%E4%BB%B6&color=6366f1&labelColor=2b2f3a&style=flat-square&cacheSeconds=600"></a>
  <a href="https://github.com/f0lkskill/FaustLauncher"><img alt="站点访问量" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ffolkskill.pythonanywhere.com%2Fstatus&query=%24.visit&label=%E7%AB%99%E7%82%B9%E8%AE%BF%E9%97%AE&color=6366f1&labelColor=2b2f3a&style=flat-square&cacheSeconds=600"></a>
</p>

<br>

*Built with ❤️ for Limbus Company players.*

**© 2025-2026 FaustLauncher Contributors**
