<a id="top"></a>

<div align="center">

<img src="previews/readme/icon.png" alt="FaustLauncher 图标">

# FaustLauncher

**把《边狱巴士》启动前要做的事，收进一次点击。**

汉化、美化、Mod、插件、社区资源、成就与账号，统一在一个启动器里完成。

[![版本](https://img.shields.io/github/v/release/f0lkskill/FaustLauncher?style=flat-square&label=%E7%89%88%E6%9C%AC&color=6366f1&labelColor=2b2f3a&logo=github&include_prereleases)](https://github.com/f0lkskill/FaustLauncher/releases)
[![平台](https://img.shields.io/static/v1?style=flat-square&label=%E5%B9%B3%E5%8F%B0&message=Windows%2010%20%7C%2011&color=9ca3af&labelColor=2b2f3a&logo=windows&logoColor=white)](#quickstart)
[![许可证](https://img.shields.io/static/v1?style=flat-square&label=%E8%AE%B8%E5%8F%AF%E8%AF%81&message=CC%20BY-NC-SA%204.0&color=6366f1&labelColor=2b2f3a&logo=creativecommons&logoColor=white)](LICENSE)
[![Stars](https://img.shields.io/github/stars/f0lkskill/FaustLauncher?style=social)](https://github.com/f0lkskill/FaustLauncher/stargazers)

[核心能力](#features) · [快速开始](#quickstart) · [界面预览](#preview) · [工作原理](#how) · [源码与构建](#dev) · [常见问题](#faq)

</div>

<p align="center">
  <img src="previews/preview_1.png" alt="FaustLauncher 主界面" width="760">
</p>

---

<a id="about"></a>

## 这是什么

**FaustLauncher** 是《边狱巴士 (Limbus Company)》玩家的一体化启动器。

它的核心理念很简单：**玩家只需要决定“今天想怎么玩”，剩下的文件处理交给启动器。**

点一次「启动游戏」，它会按顺序完成当前启用的汉化、美化、Mod 和插件准备，再把游戏拉起来。你不需要记哪个补丁要先装、哪个 Mod 要放在哪里，也不需要每次更新后手动重做一遍。

它不只是游戏导航页，而是真正处理本地文件的一层：

- 下载并应用汉化与自定义翻译；
- 应用气泡、技能、EGO、Buff、Tip 等美化；
- 管理 Mod 与插件的安装、启停、依赖和更新；
- 观测成就与战斗事件；
- 在游戏退出后保留配置，方便下次直接启动。

<a id="features"></a>

## 核心能力

| 能力 | 说明 |
|:---|:---|
| 🚀 **一键启动** | 汉化 → 补丁 → 美化 → 字体 → 插件 → Mod → 游戏，一条流水线完成。 |
| 🌐 **汉化更新** | 支持零协会、OurPlay 等汉化源；更新游戏后不用重新找包、重新覆盖。 |
| 📝 **自定义翻译** | 可视化编辑 `lang/` 文本，按层保存差异补丁，更新后尽量保留你的修改。 |
| 🎨 **游戏美化** | 气泡、技能、EGO、Buff、Tip、字体替换；按需开启，随时还原。 |
| 🧩 **Mod 与插件** | 依赖排序、独立宿主、本地导入、重装保留设置；单个坏插件不拖垮其它插件。 |
| 📥 **社区下载中心** | 云端插件 / Mod 搜索、详情、下载、取消、重试与依赖自动补齐。 |
| 🏆 **成就与账号** | 战斗事件观测、成就云端同步、用户资料与公告收件箱。 |
| 🛠️ **创意工坊** | YisangMirrorFlow：打包、包装、发布 Mod 与插件，走完整审核流程。 |

界面、工具与皮肤的更多说明见 [docs/index.md](docs/index.md)。

<a id="quickstart"></a>

## 快速开始

1. 到 [Releases](https://github.com/f0lkskill/FaustLauncher/releases) 下载最新版，解压到**不需要管理员权限**的目录。
2. 双击 `FaustLauncher.exe`。
3. 在「设置」里把**游戏安装路径**指向 `LimbusCompany.exe` 所在目录。
4. 回到主页点 **「启动游戏」**，等待流水线完成即可。

> [!IMPORTANT]
> 游戏路径必须指向 `LimbusCompany.exe` 所在的那一层目录。路径不对时启动器会停下来提示，不会去改别的文件。

> [!TIP]
> 启动器更新只替换运行时文件；`config`、`lang`、`mods`、`addons` 会留在原地。

<a id="preview"></a>

## 界面预览

| 主界面 | 插件与 Mod 管理 | 社区下载中心 |
|:---:|:---:|:---:|
| <img src="previews/preview_1.png" alt="主界面" width="100%"> | <img src="previews/preview_2.png" alt="插件与 Mod 管理" width="100%"> | <img src="previews/preview_3.png" alt="社区下载中心" width="100%"> |

| 关于界面 | 个性化设置 | 工具组 |
|:---:|:---:|:---:|
| <img src="previews/preview_4.png" alt="关于界面" width="100%"> | <img src="previews/preview_5.png" alt="个性化设置" width="100%"> | <img src="previews/preview_6.png" alt="工具组" width="100%"> |

<a id="how"></a>

## 它是怎么工作的

启动器把“启动游戏”拆成一条可恢复的流水线：

```text
准备汉化与翻译 → 应用美化 → 部署字体 → 触发插件事件 → 投放 Mod → 启动游戏
```

几个关键原则：

- **文本改动可回滚**：修改前保存快照，禁用的补丁会按快照还原。
- **失败不阻塞**：非关键步骤失败只记日志，复制汉化或字体失败会提示你，但不会把整个启动流程卡死。
- **插件与 Mod 分层**：插件负责游戏内能力，Mod 负责资源替换；两者可以声明依赖，由启动器统一排序。
- **云端资源与本地安装分离**：下载、解压、校验、替换分开做，坏包或取消不会破坏现有安装。
- **成就观测独立运行**：只读解析战斗与按键事件，可在设置里关闭。

> 想了解具体的文件布局和实现，请直接看对应目录的 README / 代码，而不是把启动器当成黑盒。

<a id="dev"></a>

## 源码与构建

```bash
git clone https://github.com/f0lkskill/FaustLauncher.git
cd FaustLauncher
pip install -r requirements.txt

# 图标 / 音效 / 背景 / 皮肤图片不在仓库里，先拉一次素材
tools\run\assets.bat fetch

python main.py            # 默认 Web UI
python main.py --debug    # 调试日志
```

打包使用可视化构建工具：

```bash
python tools/build/build.py
```

更细的开发入口：

| 需求 | 文档 |
|:---|:---|
| 写插件 | [tools/doc/MakeAnAddon.md](tools/doc/MakeAnAddon.md) |
| 开发工具 / 脚本 | [tools/README.md](tools/README.md) |
| 创意工坊 | [functions/workflow/README.md](functions/workflow/README.md) |
| 项目文档 | [docs/index.md](docs/index.md) |

<a id="faq"></a>

## 常见问题

<details>
<summary>启动器被安全软件拦截 / 进程被杀</summary>

启动器需要读写游戏目录，并做只读的内存观测，容易被误判。请把安装目录加入杀软白名单；如果不想用成就与战斗观测，可以在设置里关闭。
</details>

<details>
<summary>刚更新完游戏，第一次启动明显变慢</summary>

成就观测子进程启动时会后台刷新偏移索引，占用一段时间的 CPU 与磁盘；适配完成后后续启动会恢复正常。
</details>

<details>
<summary>Mod 资源怎么彻底还原？</summary>

Mod 视觉资源默认不会在游戏退出时自动恢复。要彻底清空改动，请使用资源页的「强卸载」，或用 Steam 的「验证游戏文件完整性」。
</details>

<a id="credits"></a>

## 贡献者

| 贡献者 | 角色 |
|:---|:---|
| **FolkSkill** | 项目创始人 & 主开发者 |
| **HZBHZB1234** | 程序贡献，LCTA 作者 |
| **尘** | 程序贡献，LC Mod Loader 手机版作者 |
| **Bob** | 修复自定义汉化的递归问题 |
| **Chrismick111** | 安装 / 重装、补丁规则与状态同步修复 |
| **民间有色战斗气泡文本作者** | 内容支持 |
| **零协会** | 汉化支持 |
| **社区贡献者** | 测试与反馈 |

**反馈**：[Bug 反馈](https://github.com/f0lkskill/FaustLauncher/issues/new?template=bug_report.md) · [功能建议](https://github.com/f0lkskill/FaustLauncher/issues/new?template=feature_request.md) · [讨论区](https://github.com/f0lkskill/FaustLauncher/discussions)

---

## 免责声明

1. 本项目非商业、免费，仅限学习、研究与个人交流，禁止商业用途。
2. 《边狱巴士》及其素材版权归 **Project Moon** 及相关权利方；汉化文本版权归**零协会汉化组**等原权利人。请确保你已购买正版游戏。
3. 本软件会修改游戏本地化文件与 Mod 资源；因版本更新、文件结构变更导致的问题，作者与贡献者不承担责任。
4. 使用 Mod、汉化或第三方脚本产生的账号风险由使用者自行承担。
5. 下载中心资源的版权归原作者，请自行确认授权与合法性。

## 许可证

本项目采用 **[CC BY-NC-SA 4.0](LICENSE)**：允许非商业查看、学习、修改与再分发；禁止商业使用，衍生作品须以相同协议共享并保留署名。

部分代码引用自 [LCTA (Limbus Company Transfer Auto)](https://github.com/HZBHZB1234/LCTA-Limbus-company-transfer-auto)，遵循其 [MIT 许可证](https://github.com/HZBHZB1234/LCTA-Limbus-company-transfer-auto/blob/main/LICENSE)。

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

*Built with ❤️ for Limbus Company players.*

**© 2025-2026 FaustLauncher Contributors**

</div>
