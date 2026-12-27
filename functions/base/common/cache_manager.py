"""缓存目录业务注册、调用记录与废弃清理管理器。

设计目标
--------
1. **注册即受管**：所有真正读写缓存目录的业务，都必须在 :class:`CacheManager`
   上注册自己的缓存名、缓存目录与申请函数。没有注册的缓存内容视为“没有真实业务”，
   清理机制可以安全删除。
2. **调用即记录**：业务函数可以通过 :meth:`CacheManager.invoke` 调用；若使用
   :func:`cache_action` 装饰器包装，则直接调用原函数也会被记录。记录包含调用时间、
   参数、耗时与成功/失败状态。
3. **真实业务自动纳入**：管理器通过 :data:`CACHE_BUSINESS_SPECS` 与
   :meth:`CacheManager.register_all_cache_businesses` 显式登记未废弃的缓存业务，
   覆盖图标、皮肤封面、云端笔记、蓝奏直链、更新包、头像缓存等真实缓存层；
   已废弃业务不注册，清理时会被删除。
4. **清理废弃缓存**：:meth:`CacheManager.cleanup` 只保留已注册缓存条目，
   未注册内容全部删除。清理前可通过 :meth:`CacheManager.backup_research_caches`
   把具有研究价值的废弃缓存复制到 ``.local/cache``，其余内容不做特殊保护。
"""

from __future__ import annotations

import ast
import functools
import glob
import importlib
import inspect
import os
import re
import shutil
import stat
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "CacheManager",
    "CacheRegistration",
    "CacheCallRecord",
    "CleanupReport",
    "CACHE_BUSINESS_SPECS",
    "REAL_CACHE_PATHS",
    "RESEARCH_CACHE_ENTRIES",
    "get_cache_manager",
    "register_cache_business",
    "cache_action",
]


#: 自动注册时识别缓存业务的函数名模式。
DEFAULT_CACHE_NAME_PATTERNS = (
    r"cache",
    r"(^|_)icon(_|$)|icons",
    r"webnote",
    r"hook_index",
    r"cheat_offset",
    r"il2cpp",
    r"lanzou_link",
    r"bat_cache",
    r"theme_icon",
    r"res_icon",
)

#: 真实、未废弃的缓存路径条目。这些条目在启动器初始化时登记为受管缓存，
#: 清理时保留；未登记的路径视为废弃并删除。
REAL_CACHE_PATHS = (
    "achievement",
    "addon_host.lock",
    "artifacts",
    "download_tmp",
    "icons",
    "il2cpp_exports",
    "lanzou_cooldown.json",
    "lanzou_links.json",
    "new_version",
    "new_version_pkg",
    "res_icons",
    "theme_icons",
    "update_bak",
    "update_choice.json",
    "update_tmp",
    "updater.log",
    "webnote",
    "workshop",
)

#: 需要保留研究价值、清理前备份到 ``.local/cache`` 的废弃缓存条目。
RESEARCH_CACHE_ENTRIES = (
    "114514",
    "cheat_offsets.json",
    "hook",
)

#: 真实缓存业务模块登记表：``(模块名, 指定函数名, 缓存目录)``。
#: 函数名为 ``None`` 时按默认模式自动识别模块内缓存函数/类方法。
CACHE_BUSINESS_SPECS = (
    ("functions.base.common.icon_cache", None, "icons"),
    ("functions.base.ui.skin_store", None, "theme_icons"),
    ("functions.webFunc.Webnote", None, "webnote"),
    ("functions.web_update.lanzou_utils", None, "lanzou_links.json"),
    ("functions.update.version_utils", None, "new_version"),
    ("functions.pages.app.app_web", None, "res_icons"),
    ("functions.pages.download.download_center", None, "icons"),
    ("functions.launcher.icons", None, "icons"),
    ("functions.base.player_core.user_api", ("avatar_cache_dir",), "avatar_cache"),
    ("functions.base.game.mod_force_uninstall", ("unity_cache_root",), "unity_cache"),
    ("functions.extension.mod.mod_utils", ("_bat_cache_root",), "bat_cache"),
)

_DEFAULT_MANAGER_LOCK = threading.RLock()
_DEFAULT_MANAGER: Optional["CacheManager"] = None


def _default_cache_root() -> str:
    """返回默认缓存根目录：``<app_root>/cache``。"""
    try:
        from functions.base.common.path_utils import get_app_root

        return os.path.join(get_app_root(create=False), "cache")
    except Exception:  # noqa: BLE001 - 独立测试时允许没有 path_utils
        root = os.path.abspath(
            os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
        return os.path.join(root, "cache")


def _default_backup_root() -> str:
    """返回研究缓存备份根目录：``<app_root>/.local/cache``。"""
    try:
        from functions.base.common.path_utils import get_app_root

        root = get_app_root(create=False)
    except Exception:  # noqa: BLE001
        root = os.path.abspath(
            os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
    return os.path.join(root, ".local", "cache")


def _unwrap_callable(func: Optional[Callable[..., Any]]) -> Optional[Callable[..., Any]]:
    """剥离装饰器包装，拿到真正的可调用对象，避免重复包装后递归调用。"""
    while func is not None and getattr(func, "__wrapped__", None) is not None:
        func = getattr(func, "__wrapped__")
    return func


@dataclass
class CacheRegistration:
    """一条缓存业务注册信息。"""

    name: str
    cache_dir: str
    func: Optional[Callable[..., Any]] = None
    description: str = ""
    module: str = ""
    pattern: Optional[str] = None
    registered_at: float = field(default_factory=time.time)
    call_count: int = 0

    @property
    def registered(self) -> bool:
        """是否已登记为受管缓存。"""
        return bool(self.name and self.cache_dir)

    def to_dict(self) -> Dict[str, Any]:
        """转为便于日志/状态展示的字典。"""
        return {
            "name": self.name,
            "cache_dir": self.cache_dir,
            "module": self.module,
            "description": self.description,
            "pattern": self.pattern,
            "has_func": self.func is not None,
            "call_count": self.call_count,
        }


@dataclass
class CacheCallRecord:
    """一次缓存调用记录。"""

    name: str
    cache_dir: str = ""
    path: str = ""
    args: Tuple[Any, ...] = field(default_factory=tuple)
    kwargs: Dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    error: str = ""
    duration_ms: float = 0.0
    at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。"""
        return {
            "name": self.name,
            "cache_dir": self.cache_dir,
            "path": self.path,
            "args": list(self.args),
            "kwargs": dict(self.kwargs),
            "ok": self.ok,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "at": self.at,
        }


@dataclass
class CleanupReport:
    """清理结果报告。"""

    root: str
    kept: List[str] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    backed_up: List[str] = field(default_factory=list)
    dry_run: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。"""
        return {
            "root": self.root,
            "kept": list(self.kept),
            "deleted": list(self.deleted),
            "failed": list(self.failed),
            "backed_up": list(self.backed_up),
            "dry_run": self.dry_run,
        }


class CacheManager:
    """缓存目录业务注册、调用记录与废弃清理管理器。

    典型用法::

        manager = CacheManager()
        manager.register("icon", icon_cache.icon_cache_path, cache_dir="icons")
        manager.invoke("icon", icon_url, item_name)
        manager.cleanup()

    启动器初始化应调用 :meth:`startup_cache_cleanup`：先登记真实业务，
    备份研究缓存，再删除未注册的废弃缓存。
    """

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        *,
        auto_register: bool = True,
        auto_cleanup: bool = False,
        create: bool = False,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        """初始化管理器。

        Args:
            cache_dir: 缓存根目录，默认是 ``<app_root>/cache``。
            auto_register: 初始化后是否自动登记项目内已知真实缓存业务。
            auto_cleanup: 是否在注册完成后立即清理未注册缓存（默认关闭，避免启动
                时误删尚未加载的业务缓存）。
            create: 是否自动创建缓存根目录。
            on_log: 诊断日志回调。
        """
        self.cache_dir = os.path.abspath(cache_dir or _default_cache_root())
        self.auto_register = auto_register
        self.auto_cleanup = auto_cleanup
        self.on_log = on_log
        self._lock = threading.RLock()
        self._registrations: Dict[str, CacheRegistration] = {}
        self._call_records: List[CacheCallRecord] = []
        if create:
            self.ensure_cache_dir()
        if auto_register:
            self.register_all_cache_businesses()
        if auto_cleanup:
            self.startup_cache_cleanup(backup=False)

    # ------------------------------------------------------------------
    # 基础属性与路径工具
    # ------------------------------------------------------------------

    def ensure_cache_dir(self) -> str:
        """确保缓存根目录存在并返回其路径。"""
        os.makedirs(self.cache_dir, exist_ok=True)
        return self.cache_dir

    @staticmethod
    def _normalize_cache_dir(cache_dir: str, root: str) -> str:
        """把注册时传入的缓存目录规范成绝对路径。

        相对路径按缓存根解析，避免受当前工作目录影响。
        """
        if root and not os.path.isabs(str(cache_dir)):
            cache_dir = os.path.join(root, str(cache_dir))
        return os.path.abspath(os.path.normpath(str(cache_dir)))

    @staticmethod
    def _relative_to_root(path: str, root: str) -> str:
        """返回路径相对缓存根的相对形式；不在根下时返回原绝对路径。"""
        abs_path = os.path.abspath(os.path.normpath(str(path)))
        abs_root = os.path.abspath(os.path.normpath(str(root)))
        if abs_path == abs_root:
            return ""
        try:
            return os.path.relpath(abs_path, abs_root)
        except ValueError:
            return abs_path

    def _log(self, message: str) -> None:
        """输出诊断日志。"""
        if self.on_log:
            try:
                self.on_log(message)
            except Exception:  # noqa: BLE001 - 日志失败不影响业务
                pass

    # ------------------------------------------------------------------
    # 注册
    # ------------------------------------------------------------------

    def register(
        self,
        name: str,
        func: Optional[Callable[..., Any]] = None,
        *,
        cache_dir: Optional[str] = None,
        description: str = "",
        module: str = "",
        pattern: Optional[str] = None,
        overwrite: bool = False,
    ) -> Optional[Callable[..., Any]]:
        """注册一个缓存业务。

        Args:
            name: 缓存业务名，必须唯一。
            func: 申请/操作函数；注册后可通过 :meth:`invoke` 调用并记录。
            cache_dir: 该业务使用的缓存目录或文件；相对路径按缓存根解析。
            description: 业务说明。
            module: 来源模块名，便于排查。
            pattern: 可选的 glob 模式，用于登记动态命名的缓存条目。
            overwrite: 已存在同名注册时是否覆盖。

        Returns:
            若传入 ``func``，返回记录包装后的函数；否则返回 ``None``。
        """
        name = str(name or "").strip()
        if not name:
            raise ValueError("缓存业务名不能为空")
        target_dir = cache_dir or self.cache_dir
        normalized = self._normalize_cache_dir(target_dir, self.cache_dir)

        original = _unwrap_callable(func)
        with self._lock:
            existing = self._registrations.get(name)
            if existing is not None and not overwrite:
                raise ValueError(f"缓存业务已注册: {name}")
            registration = CacheRegistration(
                name=name,
                cache_dir=normalized,
                func=original,
                description=description,
                module=module,
                pattern=pattern,
            )
            self._registrations[name] = registration
        self._log(f"[CacheManager] 注册缓存业务: {name} -> {normalized}")

        if original is None:
            return None

        @functools.wraps(original)
        def _recorded_wrapper(*args: Any, **kwargs: Any) -> Any:
            return self.invoke(name, *args, **kwargs)

        return _recorded_wrapper

    def register_path(
        self,
        cache_dir: str,
        name: Optional[str] = None,
        *,
        description: str = "",
        overwrite: bool = False,
    ) -> str:
        """登记一个真实缓存路径（可不带申请函数），清理时保留该条目。"""
        normalized = self._normalize_cache_dir(cache_dir, self.cache_dir)
        rel = self._relative_to_root(normalized, self.cache_dir)
        name = str(name or (rel.replace(os.sep, ".") if rel else "cache_root")).strip()
        if self.is_registered(name) and not overwrite:
            return name
        return str(self.register(
            name, None, cache_dir=normalized, description=description,
            overwrite=overwrite) or "")

    def register_module(
        self,
        module: Any,
        *,
        names: Optional[Sequence[str]] = None,
        cache_dir: Optional[str] = None,
        patterns: Optional[Sequence[str]] = None,
        description: str = "",
        overwrite: bool = False,
    ) -> List[str]:
        """登记模块中的缓存相关函数与类方法。

        Args:
            module: 模块对象或模块名字符串。
            names: 指定要注册的函数/方法名；为空时按 ``patterns`` 自动识别。
            cache_dir: 统一指定缓存目录；为空时尝试从模块常量推断。
            patterns: 函数名匹配模式，默认使用 :data:`DEFAULT_CACHE_NAME_PATTERNS`。
            description: 注册说明。
            overwrite: 同名注册是否覆盖。

        Returns:
            成功注册的业务名列表。
        """
        if isinstance(module, str):
            module = importlib.import_module(module)
        if module is None:
            return []
        compiled = [re.compile(str(p), re.IGNORECASE) for p in
                    (patterns or DEFAULT_CACHE_NAME_PATTERNS)]
        names_to_register = list(names or [])
        if not names_to_register:
            names_to_register = self._matching_member_names(module, compiled)

        inferred_dir = cache_dir or self._infer_cache_dir(module, names_to_register)
        module_name = getattr(module, "__name__", "")
        registered: List[str] = []
        for member_name in names_to_register:
            member = self._get_cache_member(module, member_name)
            if member is None:
                continue
            func, is_method = member
            biz_name = f"{module_name}.{member_name}" if module_name else member_name
            if self.is_registered(biz_name) and not overwrite:
                continue
            try:
                self.register(
                    biz_name,
                    func if not is_method else None,
                    cache_dir=inferred_dir,
                    description=description or f"来自 {module_name} 的缓存业务",
                    module=module_name,
                    overwrite=overwrite,
                )
                registered.append(biz_name)
            except Exception as exc:  # noqa: BLE001
                self._log(f"[CacheManager] 注册 {biz_name} 失败: {exc}")
        return registered

    @staticmethod
    def _matching_member_names(module: Any, patterns: List[re.Pattern[str]]) -> List[str]:
        """找出模块中函数名匹配缓存模式的函数/方法名。"""
        result: List[str] = []
        seen = set()
        for attr_name, attr in vars(module).items():
            if attr_name.startswith("__"):
                continue
            if (inspect.isfunction(attr) or inspect.ismethod(attr)) and any(
                    p.search(attr_name) for p in patterns):
                result.append(attr_name)
                seen.add(attr_name)
            for cls_name, cls in vars(module).items():
                if not isinstance(cls, type):
                    continue
                for method_name, method in vars(cls).items():
                    if method_name.startswith("__"):
                        continue
                    if inspect.isfunction(method) and any(
                            p.search(method_name) for p in patterns):
                        full = f"{cls_name}.{method_name}"
                        if full not in seen:
                            result.append(full)
                            seen.add(full)
        return result

    @staticmethod
    def _get_cache_member(module: Any, member_name: str) -> Optional[Tuple[Optional[Callable[..., Any]], bool]]:
        """从模块中取得成员；类方法返回 ``(None, True)`` 以避免误调用未绑定方法。"""
        attr = vars(module).get(member_name)
        if attr is not None:
            if callable(attr):
                return attr, False
            return None, False
        if "." in member_name:
            cls_name, method_name = member_name.split(".", 1)
            cls = vars(module).get(cls_name)
            if isinstance(cls, type):
                method = vars(cls).get(method_name)
                if callable(method):
                    return None, True
        return None

    def _infer_cache_dir(self, module: Any, names: Sequence[str]) -> str:
        """根据模块常量、业务名或模块名推断缓存目录。"""
        module_name = getattr(module, "__name__", "")
        for attr_name, attr in vars(module).items():
            if attr_name.startswith("__") or attr_name in ("_RES_ICON_CACHE",):
                continue
            upper = attr_name.upper()
            if ("CACHE" in upper or "ICON" in upper) and (
                    "DIR" in upper or "FILE" in upper or "PATH" in upper):
                if isinstance(attr, str) and "cache" in attr.lower():
                    return attr
        joined = " ".join(names).lower()
        module_lower = module_name.lower()
        if "res_icon" in joined or "res_icon" in module_lower:
            return "res_icons"
        if "theme_icon" in joined or "skin" in module_lower:
            return "theme_icons"
        if "webnote" in joined or "webnote" in module_lower:
            return "webnote"
        if "hook_index" in joined or "hook.paths" in module_lower:
            return "hook"
        if "cheat_offset" in joined or "cheat_offsets" in module_lower:
            return "cheat_offsets.json"
        if "il2cpp" in joined or "il2cpp_exports" in module_lower:
            return "il2cpp_exports"
        if "lanzou_link" in joined or "lanzou_utils" in module_lower:
            return "lanzou_links.json"
        if "icon" in joined or "icon_cache" in module_lower:
            return "icons"
        if "version_utils" in module_lower or "sync_setting" in module_lower:
            return "new_version"
        if "addon_host" in module_lower:
            return "addon_host.lock"
        if "mod_utils" in module_lower:
            return "bat_cache"
        return module_lower.replace(".", "_") or "cache_business"

    def register_all_cache_businesses(
        self,
        *,
        scan_project: bool = False,
        overwrite: bool = False,
    ) -> List[str]:
        """登记项目内未废弃的真实缓存业务。

        默认按 :data:`CACHE_BUSINESS_SPECS` 导入并注册真实缓存函数/类方法，
        再按 :data:`REAL_CACHE_PATHS` 登记真实缓存目录。已废弃的 ``hook``、
        ``cheat_offsets.json`` 等不注册，清理时会被删除。

        Returns:
            注册成功的业务名列表。
        """
        with self._lock:
            registered: List[str] = []
            for module_name, names, cache_dir in CACHE_BUSINESS_SPECS:
                try:
                    module = importlib.import_module(module_name)
                    # 对显式声明的绝对路径函数，先取出真实路径再注册。
                    if names and cache_dir in ("avatar_cache", "unity_cache", "bat_cache"):
                        func_name = names[0]
                        func = getattr(module, func_name, None)
                        if func is not None:
                            biz_name = f"{module_name}.{func_name}"
                            if self.is_registered(biz_name) and not overwrite:
                                registered.append(biz_name)
                                continue
                            try:
                                real_dir = str(func())
                            except Exception:  # noqa: BLE001
                                real_dir = cache_dir
                            self.register(
                                biz_name, func,
                                cache_dir=real_dir,
                                description=f"来自 {module_name} 的缓存业务",
                                module=module_name, overwrite=overwrite)
                            registered.append(biz_name)
                            continue
                    registered.extend(self.register_module(
                        module, names=names, cache_dir=cache_dir,
                        overwrite=overwrite))
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[CacheManager] 注册 {module_name} 失败: {exc}")

            # 真实缓存目录先登记，清理时保留。
            for entry in REAL_CACHE_PATHS:
                try:
                    self.register_path(
                        entry, f"real.cache.{entry}",
                        description="真实缓存条目", overwrite=overwrite)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[CacheManager] 登记真实缓存 {entry} 失败: {exc}")

            if scan_project:
                registered.extend(self.scan_and_register_project_caches(
                    overwrite=overwrite))
            return registered

    def scan_and_register_project_caches(
        self,
        *,
        root: Optional[str] = None,
        patterns: Optional[Sequence[str]] = None,
        overwrite: bool = False,
    ) -> List[str]:
        """扫描 ``functions`` 包，自动登记包含缓存函数的新模块。"""
        project_root = root or os.path.abspath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
        functions_root = os.path.join(project_root, "functions")
        if not os.path.isdir(functions_root):
            return []
        compiled = [re.compile(str(p), re.IGNORECASE) for p in
                    (patterns or DEFAULT_CACHE_NAME_PATTERNS)]
        modules: List[str] = []
        for dirpath, _dirnames, filenames in os.walk(functions_root):
            if "__pycache__" in dirpath:
                continue
            for filename in filenames:
                if not filename.endswith(".py"):
                    continue
                path = os.path.join(dirpath, filename)
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        tree = ast.parse(fh.read())
                except (OSError, SyntaxError, ValueError):
                    continue
                names = [
                    node.name
                    for node in ast.walk(tree)
                    if isinstance(node, ast.FunctionDef)
                    and any(p.search(node.name) for p in compiled)
                ]
                if not names:
                    continue
                rel = os.path.relpath(path, project_root).replace(os.sep, ".")
                if rel.endswith(".__init__"):
                    rel = rel[:-len(".__init__")]
                elif rel.endswith(".py"):
                    rel = rel[:-3]
                modules.append(rel)

        registered: List[str] = []
        for module_name in dict.fromkeys(modules):
            try:
                registered.extend(self.register_module(
                    module_name, overwrite=overwrite))
            except Exception as exc:  # noqa: BLE001
                self._log(f"[CacheManager] 扫描注册 {module_name} 失败: {exc}")
        return registered

    # ------------------------------------------------------------------
    # 备份研究缓存
    # ------------------------------------------------------------------

    def backup_research_caches(
        self,
        dest_dir: Optional[str] = None,
        *,
        entries: Optional[Sequence[str]] = None,
        overwrite: bool = True,
    ) -> List[str]:
        """把有研究价值的废弃缓存复制到 ``.local/cache``。

        只备份 :data:`RESEARCH_CACHE_ENTRIES`（或显式传入的条目），
        其他缓存不处理。目录递归复制，文件直接复制；目标已存在时默认覆盖更新。

        Returns:
            成功备份到目标路径的条目列表。
        """
        target_root = os.path.abspath(dest_dir or _default_backup_root())
        entries_to_backup = tuple(entries or RESEARCH_CACHE_ENTRIES)
        backed_up: List[str] = []
        if not os.path.isdir(self.cache_dir):
            return backed_up
        os.makedirs(target_root, exist_ok=True)
        for entry in entries_to_backup:
            src = os.path.join(self.cache_dir, entry)
            if not os.path.exists(src):
                continue
            dst = os.path.join(target_root, entry)
            try:
                if os.path.isdir(src) and not os.path.islink(src):
                    if overwrite:
                        shutil.copytree(src, dst, dirs_exist_ok=True)
                    else:
                        shutil.copytree(src, dst)
                else:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
                backed_up.append(dst)
            except OSError as exc:
                self._log(f"[CacheManager] 备份研究缓存 {entry} 失败: {exc}")
        if backed_up:
            self._log(f"[CacheManager] 已备份 {len(backed_up)} 个研究缓存到 {target_root}")
        return backed_up

    def startup_cache_cleanup(
        self,
        *,
        backup: bool = True,
        backup_dir: Optional[str] = None,
        dry_run: bool = False,
    ) -> CleanupReport:
        """启动器初始化链路：登记真实业务 → 备份研究缓存 → 清理废弃缓存。"""
        self.register_all_cache_businesses()
        backed_up = self.backup_research_caches(backup_dir) if backup else []
        report = self.cleanup(dry_run=dry_run)
        report.backed_up = backed_up
        return report

    # ------------------------------------------------------------------
    # 查询与调用
    # ------------------------------------------------------------------

    @property
    def registrations(self) -> Dict[str, CacheRegistration]:
        """返回当前注册映射（副本引用，避免外部直接篡改内部状态）。"""
        with self._lock:
            return dict(self._registrations)

    def get_registration(self, name: str) -> CacheRegistration:
        """获取指定缓存业务注册信息，不存在时抛 ``KeyError``。"""
        with self._lock:
            registration = self._registrations.get(str(name))
            if registration is None:
                raise KeyError(f"缓存业务未注册: {name}")
            return registration

    def is_registered(self, name: str) -> bool:
        """判断缓存业务是否已注册。"""
        with self._lock:
            return str(name) in self._registrations

    def registered_names(self) -> List[str]:
        """返回已注册缓存业务名。"""
        with self._lock:
            return sorted(self._registrations.keys())

    def call_count(self, name: str) -> int:
        """返回缓存业务被调用次数。"""
        with self._lock:
            return self._registrations.get(str(name), CacheRegistration(
                name=str(name), cache_dir="")).call_count

    def call_records(
        self,
        name: Optional[str] = None,
        *,
        limit: Optional[int] = None,
    ) -> List[CacheCallRecord]:
        """返回调用记录；可按业务名过滤，最新记录在后。"""
        with self._lock:
            records = [r for r in self._call_records if name is None or r.name == name]
        if limit is not None and limit >= 0:
            records = records[-int(limit):] if limit else []
        return list(records)

    def record(
        self,
        name: str,
        *,
        path: str = "",
        ok: bool = True,
        error: str = "",
        args: Optional[Tuple[Any, ...]] = None,
        kwargs: Optional[Dict[str, Any]] = None,
        duration_ms: float = 0.0,
    ) -> CacheCallRecord:
        """手动记录一次缓存调用。"""
        registration = self.get_registration(name)
        record = CacheCallRecord(
            name=registration.name,
            cache_dir=registration.cache_dir,
            path=path,
            args=tuple(args or ()),
            kwargs=dict(kwargs or {}),
            ok=bool(ok),
            error=str(error),
            duration_ms=float(duration_ms),
        )
        with self._lock:
            registration.call_count += 1
            self._call_records.append(record)
        return record

    def invoke(
        self,
        name: str,
        *args: Any,
        path: str = "",
        **kwargs: Any,
    ) -> Any:
        """调用已注册缓存业务并自动记录调用。"""
        registration = self.get_registration(name)
        if registration.func is None:
            return self.record(name, path=path, args=args, kwargs=kwargs)
        started = time.perf_counter()
        try:
            result = registration.func(*args, **kwargs)
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000.0
            self.record(
                name, path=path, ok=False, error=f"{type(exc).__name__}: {exc}",
                args=args, kwargs=kwargs, duration_ms=duration)
            raise
        duration = (time.perf_counter() - started) * 1000.0
        self.record(
            name, path=path, ok=True, args=args, kwargs=kwargs, duration_ms=duration)
        return result

    #: ``call`` 是 ``invoke`` 的别名，方便业务代码按习惯命名调用。
    call = invoke

    def tracked(self, name: str, *, path: str = "") -> "_TrackedCall":
        """返回上下文管理器：退出时记录一次调用结果与耗时。"""
        return _TrackedCall(self, name, path=path)

    def clear_calls(self, name: Optional[str] = None) -> int:
        """清空调用记录；指定业务名时只清该业务。"""
        with self._lock:
            if name is None:
                removed = len(self._call_records)
                self._call_records.clear()
                for registration in self._registrations.values():
                    registration.call_count = 0
                return removed
            registration = self._registrations.get(str(name))
            if registration is None:
                return 0
            before = registration.call_count
            registration.call_count = 0
            self._call_records = [
                r for r in self._call_records if r.name != str(name)]
            return before

    def status(self) -> Dict[str, Any]:
        """返回管理器状态快照。"""
        with self._lock:
            return {
                "cache_dir": self.cache_dir,
                "registered": [r.to_dict() for r in self._registrations.values()],
                "call_count": len(self._call_records),
            }

    # ------------------------------------------------------------------
    # 缓存目录查询
    # ------------------------------------------------------------------

    def check_cache(self) -> List[str]:
        """返回缓存根下的顶层条目（兼容旧接口）。"""
        try:
            return sorted(glob.glob(os.path.join(self.cache_dir, "*")))
        except OSError:
            return []

    #: ``list_cache`` 是 ``check_cache`` 的语义化别名。
    def list_cache(self) -> List[str]:
        """返回缓存根下的顶层条目。"""
        return self.check_cache()

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------

    def _registered_paths(self) -> List[str]:
        """汇总所有已注册缓存路径。"""
        with self._lock:
            paths: List[str] = []
            for registration in self._registrations.values():
                path = os.path.abspath(os.path.normpath(registration.cache_dir))
                if path not in paths:
                    paths.append(path)
                if registration.pattern:
                    pattern = os.path.join(self.cache_dir, registration.pattern)
                    for matched in glob.glob(pattern, recursive=True):
                        abs_matched = os.path.abspath(os.path.normpath(matched))
                        if abs_matched not in paths:
                            paths.append(abs_matched)
            return paths

    @staticmethod
    def _is_registered(path: str, registered: Sequence[str]) -> bool:
        """判断路径是否属于任一已注册缓存条目或其祖先/后代。"""
        abs_path = os.path.abspath(os.path.normpath(str(path)))
        for registered_path in registered:
            registered_abs = os.path.abspath(os.path.normpath(registered_path))
            if abs_path == registered_abs:
                return True
            # 注册路径在目标内部：保留外层目录，避免删掉含注册内容的目录。
            if registered_abs.startswith(abs_path + os.sep):
                return True
            # 目标在已注册目录内：保留注册内容。
            if abs_path.startswith(registered_abs + os.sep):
                return True
        return False

    @staticmethod
    def _remove_tree(path: str) -> None:
        """递归删除目录，并处理 Windows 上只读文件（例如 .git 对象）的权限问题。"""
        def _on_remove_error(func, target, _exc_info):
            try:
                os.chmod(target, stat.S_IWRITE)
                func(target)
            except OSError:
                raise

        shutil.rmtree(path, onerror=_on_remove_error)

    def cleanup(self, *, dry_run: bool = False) -> CleanupReport:
        """清理缓存根下未注册的废弃缓存内容。

        遍历缓存根顶层条目：已注册条目全部保留；其余目录递归删除，
        其余文件直接删除。已注册缓存目录内的内容不在本次清理范围内。
        """
        report = CleanupReport(root=self.cache_dir, dry_run=dry_run)
        if not os.path.isdir(self.cache_dir):
            return report
        registered = self._registered_paths()
        try:
            entries = sorted(os.listdir(self.cache_dir))
        except OSError as exc:
            report.failed.append(f"{self.cache_dir}: {exc}")
            return report

        for entry in entries:
            path = os.path.join(self.cache_dir, entry)
            if self._is_registered(path, registered):
                report.kept.append(path)
                continue
            try:
                if dry_run:
                    report.deleted.append(path)
                elif os.path.isdir(path) and not os.path.islink(path):
                    self._remove_tree(path)
                    report.deleted.append(path)
                elif os.path.isfile(path) or os.path.islink(path):
                    try:
                        os.remove(path)
                    except PermissionError:
                        os.chmod(path, stat.S_IWRITE)
                        os.remove(path)
                    report.deleted.append(path)
                else:
                    report.kept.append(path)
            except OSError as exc:
                report.failed.append(f"{path}: {exc}")
        self._log(
            f"[CacheManager] 清理完成：保留 {len(report.kept)}，删除 {len(report.deleted)}，"
            f"失败 {len(report.failed)}（dry_run={dry_run}）")
        return report

    #: ``prune`` 是 ``cleanup`` 的语义化别名。
    def prune(self, *, dry_run: bool = False) -> CleanupReport:
        """清理未注册缓存内容。"""
        return self.cleanup(dry_run=dry_run)


class _TrackedCall:
    """``CacheManager.tracked`` 返回的上下文管理器。"""

    def __init__(self, manager: CacheManager, name: str, *, path: str = "") -> None:
        self._manager = manager
        self._name = name
        self._path = path
        self._started = 0.0

    def __enter__(self) -> "_TrackedCall":
        self._started = time.perf_counter()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        duration_ms = (time.perf_counter() - self._started) * 1000.0
        self._manager.record(
            self._name,
            path=self._path,
            ok=exc is None,
            error="" if exc is None else f"{type(exc).__name__}: {exc}",
            duration_ms=duration_ms)
        return False


def get_cache_manager(cache_dir: Optional[str] = None, **kwargs: Any) -> CacheManager:
    """返回进程级默认缓存管理器单例。

    首次调用时按参数构造；后续调用忽略参数，避免同一进程内多个管理器造成
    注册和清理口径不一致。
    """
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = CacheManager(cache_dir, **kwargs)
        return _DEFAULT_MANAGER


def register_cache_business(
    name: str,
    func: Optional[Callable[..., Any]] = None,
    *,
    cache_dir: Optional[str] = None,
    description: str = "",
    module: str = "",
    overwrite: bool = False,
) -> Optional[Callable[..., Any]]:
    """把缓存业务注册到默认管理器，方便各包模块在自身导入时登记。"""
    return get_cache_manager().register(
        name, func, cache_dir=cache_dir, description=description,
        module=module, overwrite=overwrite)


def cache_action(
    name: str,
    *,
    cache_dir: Optional[str] = None,
    description: str = "",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """装饰器：把缓存业务注册到默认管理器，并让直接调用也记录。"""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        manager = get_cache_manager()
        wrapper = manager.register(
            name, func, cache_dir=cache_dir, description=description)
        return wrapper if wrapper is not None else func

    return decorator
