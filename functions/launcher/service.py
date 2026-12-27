"""桌面传输层与集成测试共用的应用命令实现。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from functions.base.config.settings_manager import get_settings_manager

from . import presentation, workbench
from .icons import IconStore
from .library import KINDS, Library
from .preferences import Preferences, desktop_options, game_folder, save_options
from .runtime import Runtime, checked

# 独立兼容工具对应的命令行参数。
TOOLS = {
    "custom_translation": "--custom-translation-window",
    "nyos": "--nyos-window",
    "mod_manager": "--mod-manager-window",
    "yisang_workflow": "--yisang-workflow",
    "legacy": "--web-ui",
}


class Service:
    """把协议请求分派到配置、资源库、原生工具和兼容流水线。"""

    def __init__(self, root, emit, manager=None):
        self.root = Path(root).resolve()
        self.manager = manager or get_settings_manager()
        self.preferences = Preferences(self.manager)
        self.library = Library(self.root)
        self.icons = IconStore(self.root)
        self.runtime = Runtime(emit, self.manager, self.icons)
        self._notices = None
        self._editor = None

    def snapshot(self):
        """读取桌面端首屏所需的全部本地数据。"""
        from functions.base.config.web_config import get_api_base
        from functions.base.player_core import user_status
        from functions.base.player_core.user_api import has_session

        user = user_status.get_section("user", {})
        if not isinstance(user, dict):
            user = {}

        schema = self.preferences.schema()
        if not schema:
            raise ValueError(
                "config/settings.json 无法读取或没有可用的设置，请检查原文件和备份。"
            )

        launches = user.get("game_launches")
        return {
            "version": str(self.manager.get_setting("version_info") or ""),
            "player": presentation.player_summary(self.manager),
            "settings": schema,
            "game": self.preferences.game(),
            "account": {
                "name": str(self.manager.get_setting("user_name") or "Player"),
                "logged_in": has_session(),
                "cloud": bool(get_api_base()),
                "launches": launches if type(launches) is int else 0,
            },
            "options": desktop_options(),
            "items": self.library.scan(),
            "characters": presentation.characters(self.root, self.manager),
            "contributors": presentation.credits(self.root),
            "skins": presentation.local_skins(),
            "skin": str(self.manager.get_setting("skin") or ""),
            "notes": presentation.local_version_notes(self.root),
        }

    def login(self, uid):
        """登录启动器账号并返回刷新后的首屏快照。"""
        from functions.base.config.web_config import get_api_base

        if not isinstance(uid, str) or not 1 <= len(uid.strip()) <= 128:
            raise ValueError("请输入启动器用户 ID。")
        if not get_api_base():
            raise ValueError(
                "当前缺少云端配置，请添加 config/web_config.json 后重启，或先使用本地模式。"
            )

        from functions.base.player_core.user_system import login_user

        checked(login_user(uid.strip(), self.manager), "登录失败，请检查用户 ID。")
        return self.snapshot()

    def open_dir(self, folder, kind=None, key=None):
        """在资源管理器中打开指定目录。"""
        if folder == "resource":
            target = self.library.path(kind, key).parent
        elif folder == "game":
            target = Path(game_folder(self.manager.get_setting("game_path")))
        elif folder in {"config", "logs", "lang", "addons", "mods", "cache"}:
            target = self.root / folder
            target.mkdir(exist_ok=True)
        else:
            raise ValueError("无效的目录。")
        os.startfile(target)
        return {}

    def tool(self, name):
        """以独立进程打开旧版兼容工具窗口。"""
        if name not in TOOLS:
            raise ValueError("未知工具。")

        if not getattr(sys, "frozen", False):
            from importlib.util import find_spec

            if not find_spec("webview"):
                raise ValueError("此独立工具需要兼容组件。请安装 requirements/legacy.txt。")

        args = [sys.executable]
        if not getattr(sys, "frozen", False):
            args.append(str(self.root / "main.py"))
        subprocess.Popen(
            [*args, TOOLS[name]],
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"message": "已打开独立工具"}

    def notices(self, refresh=False, read=None):
        """读取、刷新或标记已读公告，返回前端所需列表。"""
        from functions.base.config.web_config import get_webnote

        if not get_webnote("notice")[0]:
            raise ValueError("未配置公告服务，请检查 config/web_config.json。")

        if self._notices is None:
            from functions.pages.notice.notice import AppNoticeManager

            self._notices = AppNoticeManager()
        elif refresh:
            self._notices.load_data(allow_refresh=True)

        if read is not None:
            checked(self._notices.mark_read(read), "未能标记为已读。")
        if self._notices.last_load_error and not self._notices.notice_data:
            raise ValueError("暂时无法获取公告，请稍后再试。")

        return [
            {
                "id": str(item["id"]),
                "title": item["title"],
                "content": item["content"],
                "date": str(
                    item.get("timeline") or item.get("date") or item.get("time") or ""
                ),
                "read": bool(item["is_read"]),
            }
            for item in self._notices.get_notices()
        ]

    def dispatch(self, action, args, request_id=0):
        """按操作名执行请求；参数缺失会由传输层转换为格式错误。"""
        # 首屏数据与设置保存。
        if action == "snapshot":
            return self.snapshot()
        if action == "save":
            values = self.preferences.commit(args["changes"])
            if "user_name" in values:
                from functions.base.player_core.user_api import has_session

                if has_session():
                    self.runtime.api()._push_user_name()
            result = {
                "settings": self.preferences.schema(),
                "game": self.preferences.game(),
            }
            if "char_enabled" in values:
                result["characters"] = presentation.characters(self.root, self.manager)
            return result
        if action == "skin":
            return presentation.select_skin(self.manager, args["id"])
        if action == "options":
            return save_options(args["changes"])

        # 更新日志、推荐与快捷入口。
        if action == "changelog":
            from functions.base.config.web_config import get_webnote

            notes = (
                self.runtime.api().get_changelog()
                if get_webnote("version_info")[0]
                else ""
            )
            return {
                "notes": (notes or presentation.local_version_notes(self.root))[:32000]
            }
        if action == "recommend":
            from random import choice

            from functions.base.config.web_config import get_webnote

            rows = []
            for kind in KINDS:
                if get_webnote(kind + "_info")[0]:
                    rows.extend(self.runtime.catalog(kind))
            if not rows:
                raise ValueError("暂无可用推荐。")
            return choice(rows)
        if action == "shortcut":
            options = {
                "zero": "🔄 零协会",
                "wiki": "📝 维基",
                "nexus": "📖 N网",
                "github": "📦 GitHub",
                "bubble": "📒 气泡文本",
            }
            self.runtime.api().open_feature(options[args["name"]])
            return {}

        # 账号、游戏路径与玩家摘要。
        if action == "locate":
            from functions.base.steam.steam_locator import find_steam_game_path

            path = find_steam_game_path()
            if not path:
                raise ValueError("在 Steam 库中没找到游戏，请手动选择目录。")
            return {"path": game_folder(path)}
        if action == "player":
            return presentation.player_summary(
                self.manager,
                refresh=args.get("refresh") is True,
            )
        if action == "login":
            return self.login(args["uid"])

        # 原生小工具与汉化编辑器。
        if action == "font":
            return workbench.fonts(self.root, **args)
        if action == "gradient":
            return workbench.gradient(**args)
        if action == "prescript":
            return workbench.prescript()
        if action == "manual":
            return workbench.manual_mods(**args)
        if action == "editor":
            if self._editor is None or args.get("command") == "files":
                self._editor = workbench.Editor(self.root)
            return self._editor.dispatch(**args)

        # 本地资源安装、启停和详情操作。
        if action == "import":
            file = Path(args["path"])
            kind = args["kind"]
            if (
                kind not in KINDS
                or not file.is_file()
                or file.suffix.lower() not in {".zip", ".7z"}
            ):
                raise ValueError("请选择 ZIP 或 7z 资源包。")
            api = self.runtime.with_plugins() if kind == "addon" else self.runtime.api()
            checked(api._install_from_archive(str(file), kind))
            return self.library.scan()
        if action == "resource":
            kind, key = args["kind"], args["key"]
            path = self.library.path(kind, key)
            from functions.base.common.json_io import read_json

            info = read_json(path)
            operation = args["operation"]
            if operation == "restore" and kind == "mod":
                checked(self.runtime.api().force_uninstall_mod(key))
            elif operation == "run" and kind == "addon":
                checked(self.runtime.with_plugins().run_addon_entry(key))
            elif operation == "remove" and kind == "addon":
                if info.get("permanent"):
                    raise ValueError("该依赖库不能删除。")
                checked(self.runtime.with_plugins().delete_addon(key))
            elif operation == "remove" and kind == "mod":
                from functions.base.game.mod_force_uninstall import force_uninstall_mod

                checked(
                    force_uninstall_mod(key, log=print),
                    "未能还原游戏资源，已保留原目录。",
                )
                errors = self.runtime.api()._rmtree_robust(str(path.parent))
                if errors:
                    raise OSError("文件被占用，无法删除。")
            else:
                raise ValueError("该资源不支持此操作。")
            return self.library.scan()
        if action == "library":
            return self.library.scan()
        if action == "toggle":
            return self.library.set_enabled(
                args["kind"],
                args["key"],
                args["enabled"],
                self.runtime.with_plugins,
            )

        # 云端目录、下载与成就同步。
        if action == "catalog":
            return self.runtime.catalog(**args)
        if action == "download":
            self.runtime.download(args["kind"], args["key"], request_id)
            return self.library.scan()
        if action == "achievements":
            return presentation.achievements()
        if action == "sync":
            from functions.base.player_core.user_api import has_session

            if not has_session():
                raise ValueError("请先登录启动器账号。")
            checked(self.runtime.api().cloud_sync_achievements())
            return self.dispatch("achievements", {})

        # 需要运行游戏流水线的改文件和启动操作。
        if action in {"launch", "translate"}:
            self._editor = None
            message = self.runtime.pipeline(action == "launch")
            return {
                "message": message,
                "game": self.preferences.game(),
                "items": self.library.scan(),
            }

        # 系统目录、兼容工具、公告与 Steam 启动项。
        if action == "open":
            return self.open_dir(**args)
        if action == "tool":
            return self.tool(args["name"])
        if action == "notices":
            return self.notices(**args)
        if action == "steam":
            from functions.base.steam.steam_game_args import sync_from_settings

            result = checked(sync_from_settings(self.manager))
            return {"message": result.get("message") or "启动参数已同步"}

        raise ValueError("未知的桌面操作。")
