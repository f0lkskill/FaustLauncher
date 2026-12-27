"""缓存目录业务注册与清理管理器。

设计目标
--------
1. **注册即受管**：所有真正读写缓存目录的业务，都必须在 :class:`CacheManager`
   上注册自己的缓存名、缓存目录与申请函数。没有注册的缓存内容视为“没有真实业务”，
   清理机制可以安全删除。
2. **调用即记录**：业务函数可以通过 :meth:`CacheManager.invoke` 调用；若使用
   :func:`cache_action` 装饰器包装，则直接调用原函数也会被记录。记录包含调用时间、
   参数、耗时与成功/失败状态。
3. **自动纳入缓存层**：管理器提供 :meth:`CacheManager.register_module`、
   :meth:`CacheManager.register_all_cache_businesses`，通过模块内省把缓存操作层
   里的函数、类方法自动注册，避免“只有被调用过的业务才出现”。
4. **清理废弃缓存**：:meth:`CacheManager.cleanup` 只保留已注册或显式保护的
   缓存目录/文件，未注册内容全部删除，避免遗留废弃缓存占用空间。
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
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "CacheManager",
    "CacheRegistration",
    "CacheCallRecord",
    "CleanupReport",
    "get_cache_manager",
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

#: 项目缓存根下已知的运行期/业务缓存条目；这些条目即使没有显式函数，
#: 也会作为受保护缓存登记，避免清理时误删。
DEFAULT_CACHE_ENTRIES = (
    "achievement",
    "addon_host.lock",
    "artifacts",
    "cheat_offsets.json",
    "hook",
    "icons",
    "il2cpp_exports",
    "lanzou_links.json",
    "lanzou_cooldown.json",
    "mod_probe",
    "new_version",
    "res_icons",
    "sandbox_full",
    "theme_icons",
    "warphook-backups",
    "webnote",
    "workshop",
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
    protected: bool = True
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
            "protected": self.protected,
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
    dry_run: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。"""
        return {
            "root": self.root,
            "kept": list(self.kept),
            "deleted": list(self.deleted),
            "failed": list(self.failed),
            "dry_run": self.dry_run,
        }


class CacheManager:
    """缓存目录业务注册、调用记录与废弃清理管理器。

    典型用法::

        manager = CacheManager()
        manager.register("icon", icon_cache.icon_cache_path, cache_dir="icons")
        manager.invoke("icon", icon_url, item_name)
        manager.cleanup()

    也可以使用模块级 :func:`cache_action` 装饰器，让缓存函数被直接调用时也记录。
    """

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        *,
        auto_register: bool = True,
        auto_cleanup: bool = False,
        create: bool = False,
        on_log: Optional[Callable[[str], None]] = None,
        protected_paths: Optional[Iterable[str]] = None,
    ) -> None:
        """初始化管理器。

        Args:
            cache_dir: 缓存根目录，默认是 ``<app_root>/cache``。
            auto_register: 初始化后是否自动登记项目内已知缓存业务。
            auto_cleanup: 是否在注册完成后立即清理未注册缓存（默认关闭，避免启动
                时误删尚未加载的业务缓存）。
            create: 是否自动创建缓存根目录。
            on_log: 诊断日志回调。
            protected_paths: 额外的受保护路径，清理时不删除。
        """
        self.cache_dir = os.path.abspath(cache_dir or _default_cache_root())
        self.auto_register = auto_register
        self.auto_cleanup = auto_cleanup
        self.on_log = on_log
        self._lock = threading.RLock()
        self._registrations: Dict[str, CacheRegistration] = {}
        self._call_records: List[CacheCallRecord] = []
        self._protected_paths: List[str] = [
            os.path.abspath(str(p)) for p in (protected_paths or []) if str(p).strip()
        ]
        if create:
            self.ensure_cache_dir()
        if auto_register:
            self.register_all_cache_businesses()
        if auto_cleanup:
            self.cleanup()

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
        protected: bool = True,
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
            protected: 是否在清理时保护该缓存目录/文件。
            pattern: 可选的 glob 模式，用于保护动态命名的缓存条目。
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
                protected=protected,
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
        protected: bool = True,
        overwrite: bool = False,
    ) -> str:
        """注册一个缓存路径（可不带申请函数），主要用于保护已知缓存目录。"""
        normalized = self._normalize_cache_dir(cache_dir, self.cache_dir)
        rel = self._relative_to_root(normalized, self.cache_dir)
        name = str(name or (rel.replace(os.sep, ".") if rel else "cache_root")).strip()
        return str(self.register(
            name, None, cache_dir=normalized, description=description,
            protected=protected, overwrite=overwrite) or "")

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
        """自动注册模块中的缓存相关函数与类方法。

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
        # 未知模块也要避免把整个缓存根设为受保护目录，否则清理会失效。
        return module_lower.replace(".", "_") or "cache_business"

    def register_all_cache_businesses(
        self,
        *,
        scan_project: bool = False,
        overwrite: bool = False,
    ) -> List[str]:
        """登记项目内已知缓存业务。

        默认按内置模块清单导入并注册缓存函数，覆盖图标、钩子索引、云端笔记、
        il2cpp 导出映射、蓝奏直链、皮肤封面、更新包等缓存层。``scan_project=True``
        时还会扫描 ``functions`` 包，按函数名模式自动注册新出现的缓存模块。

        Returns:
            注册成功的业务名列表。
        """
        with self._lock:
            registered: List[str] = []
            builtin_modules = (
                "functions.base.common.icon_cache",
                "functions.webFunc.Webnote",
                "functions.hook.paths",
                "functions.base.runtime.cheat_offsets",
                "functions.base.runtime.il2cpp_exports",
                "functions.base.ui.skin_store",
                "functions.web_update.lanzou_utils",
                "functions.extension.addon.addon_host",
                "functions.extension.mod.mod_utils",
                "functions.update.version_utils",
                "functions.update.sync_setting",
                "functions.pages.app.app_web",
                "functions.pages.download.download_center",
            )
            for module_name in builtin_modules:
                try:
                    registered.extend(self.register_module(
                        module_name, overwrite=overwrite))
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[CacheManager] 自动注册 {module_name} 失败: {exc}")

            # 已知缓存目录先登记为受保护业务，即使其函数未被自动识别。
            for entry in DEFAULT_CACHE_ENTRIES:
                try:
                    self.register_path(
                        entry, f"builtin.cache.{entry}",
                        description="内置已知缓存条目", overwrite=overwrite)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[CacheManager] 登记内置缓存 {entry} 失败: {exc}")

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
        """扫描 ``functions`` 包，自动注册包含缓存函数的新模块。"""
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
                "protected_paths": list(self._protected_paths),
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

    def _collect_protected_paths(self) -> List[str]:
        """汇总所有受保护路径。"""
        with self._lock:
            protected = list(self._protected_paths)
            for registration in self._registrations.values():
                if not registration.protected:
                    continue
                path = os.path.abspath(os.path.normpath(registration.cache_dir))
                if path not in protected:
                    protected.append(path)
                if registration.pattern:
                    pattern = os.path.join(self.cache_dir, registration.pattern)
                    for matched in glob.glob(pattern, recursive=True):
                        abs_matched = os.path.abspath(os.path.normpath(matched))
                        if abs_matched not in protected:
                            protected.append(abs_matched)
            return protected

    @staticmethod
    def _is_protected(path: str, protected: Sequence[str]) -> bool:
        """判断路径是否属于任一受保护路径或其祖先/后代。"""
        abs_path = os.path.abspath(os.path.normpath(str(path)))
        for protected_path in protected:
            protected_abs = os.path.abspath(os.path.normpath(protected_path))
            if abs_path == protected_abs:
                return True
            # 受保护路径在目标内部：保留外层目录，避免删掉含注册内容的目录。
            if protected_abs.startswith(abs_path + os.sep):
                return True
            # 目标在受保护目录内：保留注册内容。
            if abs_path.startswith(protected_abs + os.sep):
                return True
        return False

    def cleanup(self, *, dry_run: bool = False) -> CleanupReport:
        """清理缓存根下未注册、未保护的缓存内容。

        遍历缓存根顶层条目：受保护或已注册的条目全部保留；其余目录递归删除，
        其余文件直接删除。已注册缓存目录内的内容不在本次清理范围内，避免误删
        动态业务文件。
        """
        report = CleanupReport(root=self.cache_dir, dry_run=dry_run)
        if not os.path.isdir(self.cache_dir):
            return report
        protected = self._collect_protected_paths()
        try:
            entries = sorted(os.listdir(self.cache_dir))
        except OSError as exc:
            report.failed.append(f"{self.cache_dir}: {exc}")
            return report

        for entry in entries:
            path = os.path.join(self.cache_dir, entry)
            if self._is_protected(path, protected):
                report.kept.append(path)
                continue
            try:
                if dry_run:
                    report.deleted.append(path)
                elif os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                    report.deleted.append(path)
                elif os.path.isfile(path) or os.path.islink(path):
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
        # manager.register 已返回包装函数；若未创建则返回原函数。
        return wrapper if wrapper is not None else func

    return decorator
