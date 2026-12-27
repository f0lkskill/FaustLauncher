"""桌面端原生工具操作；汉化补丁仍由现有 TranslationEngine 负责落盘。"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from .runtime import checked


def fonts(root, kind=None, path=None, remove=False):
    """查询、安装或移除指定类别的汉化字体。"""
    base = root / "assets" / "Font"

    if kind is not None:
        if kind not in {"context", "title"}:
            raise ValueError("无效的字体类别。")
        destination = base / kind / "ChineseFont.ttf"

        if remove:
            destination.unlink(missing_ok=True)
        else:
            source = Path(path)
            if source.suffix.lower() not in {".ttf", ".otf"} or not source.is_file():
                raise ValueError("请选择 TTF 或 OTF 字体。")
            if source.stat().st_size > 128 * 1024 * 1024:
                raise ValueError("字体文件过大。")

            with source.open("rb") as stream:
                if stream.read(4) not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
                    raise ValueError("无法识别字体文件。")

            destination.parent.mkdir(parents=True, exist_ok=True)
            tmp = NamedTemporaryFile(dir=destination.parent, delete=False)
            try:
                with tmp, source.open("rb") as stream:
                    shutil.copyfileobj(stream, tmp)
                os.replace(tmp.name, destination)
            finally:
                # 写入或替换失败时清理临时文件，不影响旧字体。
                try:
                    Path(tmp.name).unlink(missing_ok=True)
                except OSError:
                    pass

    def size(kind_name):
        """返回指定类别字体文件字节数；不存在时返回 0。"""
        file = base / kind_name / "ChineseFont.ttf"
        return file.stat().st_size if file.is_file() else 0

    return {name: size(name) for name in ("context", "title")}


def gradient(text, start, end, rate):
    """校验颜色与渐变系数后生成彩色文字效果。"""
    if not isinstance(text, str) or not 1 <= len(text) <= 4096:
        raise ValueError("请输入 1 至 4096 个字符。")
    if not all(re.fullmatch(r"#[0-9A-Fa-f]{6}", color) for color in (start, end)):
        raise ValueError("颜色格式应为 #RRGGBB。")
    if not 0.1 <= float(rate) <= 10:
        raise ValueError("渐变系数应在 0.1 到 10 之间。")

    from functions.fancy.dialog_colorful import apply_color_gradient_custom

    return apply_color_gradient_custom(text, start, end, float(rate))


def prescript():
    """重载数据并生成 Nyos 脚本。"""
    from functions.pages.tools.nyos_prescript import NyosPrescript

    NyosPrescript.reload_data()
    return NyosPrescript.spawn_prescript()


def manual_mods(command="list", key="", path=None):
    """管理旧式手动 Mod 文件：列出、导入、启停、删除或打开目录。"""
    from functions.pages.tools import mod_manager_window as manager

    if command == "import":
        checked(manager._add_files([path])[0])
    elif command in ("toggle", "delete"):
        if not manager._safe_raw_name(key) or not manager._is_mod_file(key):
            raise ValueError("无效的文件名。")
        result = manager._toggle_file(key) if command == "toggle" else manager._delete_file(key)
        checked(result)
    elif command == "open":
        os.startfile(manager._get_mod_dir())
    elif command != "list":
        raise ValueError("不支持的文件操作。")

    return [
        {
            "key": row["raw_name"],
            "kind": "single",
            "name": row["name"],
            "version": row["ext"],
            "author": row["size"],
            "enabled": row["enabled"],
        }
        for row in manager._scan_files()
    ]


class Editor:
    """桌面端汉化编辑器会话，封装 TranslationEngine 的分页与保存流程。"""

    PAGE = 60

    def __init__(self, root):
        from functions.pages.tools.custom_translation_window import TranslationEngine

        self.root = (root / "lang").resolve()
        self.engine = TranslationEngine(str(self.root))
        self.allowed = set()
        self.query = ""
        self.start = 0
        self.previous = {}
        self.revision = self._revision()

    def _revision(self):
        """收集汉化文件和图层的变更标记，用于发现外部修改。"""
        paths = list(self.root.glob("changes*.json"))
        if self.engine.current_relative:
            paths.append(self.root / self.engine.current_relative)

        revision = []
        for path in sorted(paths):
            if path.is_file():
                stat = path.stat()
                revision.append((path, stat.st_size, stat.st_mtime_ns, stat.st_ino))
        return tuple(revision)

    def files(self):
        """返回当前汉化文件的全部字段路径和可用图层。"""
        def visit(nodes):
            for node in nodes:
                if node.get("type") == "file":
                    yield node["path"]
                else:
                    yield from visit(node.get("children", []))

        files = list(visit(self.engine.get_tree()["nodes"]))
        self.allowed = set(files)
        return {"files": files, "layers": self.engine.list_layers()}

    def page(self):
        """返回当前查询条件下的分页条目。"""
        result = self.engine.get_entries(self.start, self.PAGE, {"keyword": self.query})
        self.previous = {
            item["p"]: item["v"]
            for item in result["entries"]
            if not item.get("c") and "v" in item
        }
        return {
            "file": self.engine.current_relative or "",
            "offset": self.start,
            "total": result["total"],
            "rows": result["entries"],
            "layers": self.engine.list_layers(),
            "query": self.query,
        }

    def dispatch(self, command="files", **args):
        """处理文件、分页、保存和图层操作。"""
        if command == "files":
            return self.files()

        # 除分页查询外，其余操作都要求磁盘文件没有被外部修改过。
        if command != "page" and self.revision != self._revision():
            raise ValueError("汉化文件或图层已在别处修改，请刷新后重新打开。")

        if command == "open":
            file = args["file"]
            if file not in self.allowed or not (self.root / file).resolve().is_relative_to(self.root):
                raise ValueError("汉化文件已变更，请刷新文件列表。")
            checked(self.engine.open_file(file))
            self.start, self.query = 0, ""

        elif command == "page":
            self.query = str(args.get("query", self.query)).strip()[:256]
            self.start = max(0, int(args.get("offset", 0)))

        elif command == "save":
            field = args["field"]
            if (
                self.engine.current_relative != args["file"]
                or field not in self.previous
                or args["previous"] != self.previous[field]
            ):
                raise ValueError("文本已发生变化，请重新打开文件。")

            checked(self.engine.set_value(field, args["value"]))
            try:
                checked(self.engine.compute_and_save())
            except BaseException:
                # 保存失败后重建引擎并重新打开文件，避免失败的修改残留在
                # 内存补丁中，影响下一次保存请求。
                from functions.pages.tools.custom_translation_window import (
                    TranslationEngine,
                )

                file = self.engine.current_relative
                self.engine = TranslationEngine(str(self.root))
                checked(self.engine.open_file(file))
                self.revision = self._revision()
                raise

        elif command in ("activate", "create", "toggle"):
            marker = str(args["marker"])
            if command == "activate":
                checked(self.engine.set_active_layer(marker))
            elif command == "create":
                checked(self.engine.create_layer(marker))
            else:
                checked(self.engine.set_layer_disabled(marker, args["disabled"]))
        else:
            raise ValueError("无法识别的汉化操作。")

        if command != "page":
            self.revision = self._revision()
        return self.page()
