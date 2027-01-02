"""插件管理器：扫描/载入/卸载插件，并维护它们注册的回调与命名空间。

插件就是一个目录，安装时只要求有可解析的 ``addon_info.json``；``scr.py``
是脚本入口，管理器会把它 ``exec`` 并通过 ``ADDON_ARG`` 把自身、目录名、
命名空间容器等交给插件。只做成就/资源、不需要脚本的插件可以没有 ``scr.py``。所有插件共享同一个命名空间代理，启动器本身不针对任何具体
插件写死逻辑。

这里的“卸载”分两种：:meth:`AddonManager.unload_addon` 只执行回调并从内存
摘掉插件，:meth:`AddonManager.remove_addon` 才会删磁盘目录。删除/重装前调用
方还要先结束插件拉起的子进程（见 ``addon_processes.py``），否则 Windows 下
目录会因为被占用而删不掉。

运行入口采用显式注册：插件调用 ``register_run_func`` 后，资源页卡片才会出现
▶ 按钮；管理器重载时会清空注册，插件每次载入都要重新注册。

改设置/开关时调用 :meth:`AddonManager.reload_addon`，只卸载重载目标插件与
依赖它的插件；只有安装、删除、依赖补齐这类会改变插件集合的操作才走
:meth:`AddonManager.reload_all_addons`。
"""

import builtins
import importlib
import importlib.util
import itertools
import re
import os
import json
import sys
import threading
import time
from types import ModuleType
from typing import Dict, List, Optional, Any
from functions.web_update.translation_source import CustomTranslateSource
from functions.base.common.json_io import read_json, write_json
from functions.extension.addon.namespace_registry import (
    NamespaceRegistry,
    clear_current_owner,
    set_current_owner,
)

#: Windows 不允许出现在目录名里的字符。插件的 ``name`` 会被直接用作目录名，
#: 所以校验时用同一份规则，避免安装到一半才发现 ``mkdir`` 失败。
_INVALID_DIR_CHARS = frozenset('<>:"/\\|?*')
#: Windows 保留设备名（允许带扩展名，所以比较时只看第一个点之前）。
_RESERVED_DIR_NAMES = frozenset(
    ['CON', 'PRN', 'AUX', 'NUL']
    + [f'COM{i}' for i in range(1, 10)]
    + [f'LPT{i}' for i in range(1, 10)]
)


def is_valid_addon_dir_name(name: str) -> bool:
    """判断插件名能否原样用作 ``addons/`` 下的目录名。

    除了字符白名单，还要挡掉首尾空白、结尾的点以及 ``CON``/``COM1`` 这类
    Windows 保留名 —— 这些都是“看起来正常、真正建目录时才报错”的坑。

    Args:
        name: 欲作为目录名的插件名。

    Returns:
        bool: 能否原样在 ``addons/`` 下建出同名目录。
    """
    name = str(name or '')
    # 判断传入是否是合法的
    if not name or name != name.strip() or name.endswith('.'):
        return False
    # 是否有非法字符等等，能否符合 windows 目录命名
    if any(ch in _INVALID_DIR_CHARS or ord(ch) < 32 for ch in name):
        return False
    return name.split('.', 1)[0].upper() not in _RESERVED_DIR_NAMES


def validate_addon_dir(addon_path: str) -> tuple[str, str]:
    """校验一个目录是不是可安装的插件，返回 ``(插件名, 错误说明)``。

    只校验信息配置文件：必须有可解析的 ``addon_info.json``，``name`` 是
    非空字符串且能安全用作目录名。插件可以没有 ``scr.py``（例如只提供
    成就模块或资源的插件），安装阶段不再据此拒绝。合格时返回
    ``(name, '')``；不合格返回 ``('', 原因)``。

    Args:
        addon_path: 待检查的插件目录（通常是压缩包解压后的暂存目录）。

    Returns:
        tuple[str, str]: ``(清单里的插件名, 错误说明)``；合格时错误说明为空串。
    """
    addon_path = os.path.abspath(str(addon_path or ''))
    info_path = os.path.join(addon_path, 'addon_info.json')
    if not os.path.isfile(info_path):
        return '', '缺少 addon_info.json'
    try:
        info = read_json(info_path)
    except Exception as e:  # noqa: BLE001 - 坏 JSON 也属于“格式不合格”
        return '', f'addon_info.json 解析失败: {e}'
    if not isinstance(info, dict):
        return '', 'addon_info.json 不是 JSON 对象'
    name = str(info.get('name') or '').strip()
    if not name:
        return '', 'addon_info.json 缺少 name'
    if not is_valid_addon_dir_name(name):
        return '', f'插件名不能用作目录名: {name}'
    return name, ''


class _ScratchAddonManager:
    """收集插件回调用的假管理器。

    删除插件时要执行它的 ``on_unload``/删除回调，但插件的 ``scr.py`` 只在真实
    管理器里跑过。这里把脚本再 exec 一遍、让所有注册调用落到这个假对象上，
    就能拿到回调列表而不污染真管理器的状态。
    """

    def __init__(self) -> None:
        """初始化对象状态。"""
        self.menu_items: List[Any] = []
        self.custom_tray_items: List[Any] = []
        self.gamestart_funcs: List[Any] = []
        self.del_funcs: List[Dict[str, Any]] = []
        self.enabled_funcs: List[Dict[str, Any]] = []
        self.disabled_funcs: List[Dict[str, Any]] = []
        self.extend_translate_source: List[Any] = []
        self.extend_font_source: List[Any] = []
        self.run_funcs: Dict[str, Dict[str, Any]] = {}

    def register_tray_item(self, item) -> None:
        """只把菜单项记在收集列表里，不触发任何真实托盘刷新。"""
        self.custom_tray_items.append(item)
        self.menu_items.append(item)

    def register_run_func(self, name, func, title='') -> None:
        """收集阶段也接受注册调用（不生效），避免插件重装时脚本报错。"""
        if callable(func):
            self.run_funcs[str(name or '')] = {'func': func, 'title': str(title or '')}

    def _refresh_tray_menu(self) -> None:
        """收集阶段不需要刷新托盘，留空实现以兼容插件脚本的调用。"""
        pass

#: 最近创建的那个管理器。命名空间、已载入模块都挂在实例上，而插件是 exec 进
#: 各自模块的，谁也拿不到「启动器正在用的是哪个实例」。成就这类非插件功能要借
#: WarpHook 的命名空间时，只能靠这个引用找到它。
_current_manager = None


def current_manager():
    """当前进程里的插件管理器（最近创建的那个），没有就返回 None。"""
    return _current_manager


_ADDON_IMPORTER_SEQ = itertools.count(1)
_ADDON_PREFIX = "_faust_addon_"


class _AddonModuleImporter:
    """单插件隔离导入器：插件自己目录树里的模块以私有名字注册到 sys.modules。

    插件普遍写 ``import panel`` / ``import rules`` / ``from core import x``。
    这些扁平名字如果直接写进全局 ``sys.modules``，先载入的插件会占住名字，
    后载入的插件就会拿到别人的模块（ZylarMulti 的 ``panel`` 与智能P键的
    ``panel`` 冲突即此）。这里给每个插件一份独立的 ``__import__``，把它
    自己目录里的模块映射成 ``_faust_addon_<序号>_<插件>__panel`` 这样的
    私有模块名，只加载本插件目录下的文件：

    - 不占用、也不读取全局的扁平模块名；
    - 载入后回调里再懒加载 ``import panel`` 时，函数仍带着本插件的
      ``__builtins__``，依然解析到自己的模块；
    - 模块文件仍记录真实路径，卸载/重载时 ``_purge_addon_modules`` 会按
      路径一并清掉。
    """

    def __init__(self, addon_name: str, addon_path: str):
        slug = re.sub(r'\W+', '_', str(addon_name or 'addon')).strip('_') or 'addon'
        self.prefix = f"{_ADDON_PREFIX}{next(_ADDON_IMPORTER_SEQ)}_{slug}__"
        self.addon_root = os.path.normcase(os.path.abspath(addon_path))
        self.real_import = builtins.__import__
        self.builtins_dict = dict(vars(builtins))
        self.builtins_dict['__import__'] = self.do_import

    def cleanup(self) -> None:
        """移除本导入器注册到 sys.modules 的所有私有模块。"""

        for key in [k for k in sys.modules if k.startswith(self.prefix)]:
            sys.modules.pop(key, None)

    def _is_own_path(self, entry) -> bool:
        if not entry:
            return False
        try:
            current = os.path.normcase(os.path.abspath(entry))
        except (OSError, TypeError):
            return False
        return current == self.addon_root or current.startswith(self.addon_root + os.sep)

    def _search_local(self, fullname: str):
        """在插件自己的搜索路径里定位模块文件；不是本插件模块时返回 None。"""

        parts = [part for part in fullname.split('.') if part]
        if not parts:
            return None
        roots = [os.path.abspath(self.addon_root)]
        for entry in sys.path:
            if self._is_own_path(entry):
                path = os.path.abspath(entry)
                if path not in roots:
                    roots.append(path)

        top = parts[0]
        top_package_dir = None
        top_file = None
        for root in roots:
            cand_py = os.path.join(root, top + '.py')
            if os.path.isfile(cand_py):
                top_file = cand_py
                break
            cand_pkg = os.path.join(root, top, '__init__.py')
            if os.path.isfile(cand_pkg):
                top_package_dir = os.path.join(root, top)
                break
        if not top_file and not top_package_dir:
            return None
        if len(parts) == 1:
            return top_file or os.path.join(top_package_dir, '__init__.py')
        if not top_package_dir:
            return None
        current_dir = top_package_dir
        for index, part in enumerate(parts[1:], 1):
            sub_pkg_dir = os.path.join(current_dir, part)
            if os.path.isfile(os.path.join(sub_pkg_dir, '__init__.py')):
                current_dir = sub_pkg_dir
                if index == len(parts) - 1:
                    return os.path.join(current_dir, '__init__.py')
                continue
            sub_py = os.path.join(current_dir, part + '.py')
            if os.path.isfile(sub_py):
                return sub_py
            return None
        return None

    def _load(self, logical: str):
        key = self.prefix + logical
        module = sys.modules.get(key)
        if module is not None:
            return module
        parent = None
        child_name = None
        if '.' in logical:
            parent_logical, child_name = logical.rsplit('.', 1)
            parent = self._load(parent_logical)
        path = self._search_local(logical)
        if path is None:
            raise ModuleNotFoundError(f"No module named {logical!r}", name=logical)
        is_package = os.path.basename(path) == '__init__.py'
        spec = importlib.util.spec_from_file_location(
            key, path,
            submodule_search_locations=[os.path.dirname(path)] if is_package else None)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载插件模块 {logical}: {path}")
        module = importlib.util.module_from_spec(spec)
        module.__dict__['__builtins__'] = self.builtins_dict
        sys.modules[key] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(key, None)
            raise
        if parent is not None and child_name:
            setattr(parent, child_name, module)
        return module

    def _import_local(self, fullname: str, fromlist):
        module = self._load(fullname)
        items = fromlist or ()
        if items and items != ('*',):
            for item in items:
                if not isinstance(item, str) or hasattr(module, item):
                    continue
                child = fullname + '.' + item
                if self._search_local(child) is not None:
                    try:
                        self._load(child)
                    except Exception:  # noqa: BLE001
                        pass
        if not fromlist:
            return self._load(fullname.split('.')[0])
        return module

    def _is_local(self, fullname: str) -> bool:
        top = fullname.split('.', 1)[0]
        return bool(top) and self._search_local(top) is not None

    def do_import(self, name, globals=None, locals=None, fromlist=(), level=0):
        """替代插件模块的 ``__import__``。"""

        if level and level > 0:
            package = (globals or {}).get('__package__') or ''
            if isinstance(package, str) and package.startswith(self.prefix):
                logical_pkg = package[len(self.prefix):]
                parts = [p for p in logical_pkg.split('.') if p]
                up = level - 1
                if up and up <= len(parts):
                    parts = parts[:len(parts) - up]
                tail = [p for p in str(name or '').split('.') if p]
                fullname = '.'.join(parts + tail)
                if not fullname:
                    raise ImportError('attempted relative import beyond top-level package')
                return self._import_local(fullname, fromlist)
            return self.real_import(name, globals, locals, fromlist, level)

        if name and self._is_local(name):
            return self._import_local(name, fromlist)
        return self.real_import(name, globals, locals, fromlist, level)


class AddonManager:
    @property
    def player(self):
        from functions.base.player_core.user_system import get_player_manager
        return get_player_manager().reader


    """插件管理器。"""
    def __init__(self, menu_items=None, app=None) -> None:
        """新建管理器并立即扫描 ``addons/``。

        构造时把自己登记为 :func:`current_manager`，这样插件脚本内部（拿不到
        管理器实例）也能通过全局函数找到它。

        Args:
            menu_items: 外部已有的托盘菜单项列表；None 时自建。
            app: 主应用对象，仅用于刷新托盘菜单，可为 None。
        """
        global _current_manager
        _current_manager = self
        self.menu_items = menu_items if menu_items is not None else []
        self.app = app
        self.gamestart_funcs: List[Any] = []
        self.del_funcs: List[Dict[str, Any]] = []
        self.enabled_funcs: List[Dict[str, Any]] = []
        self.disabled_funcs: List[Dict[str, Any]] = []
        self.addon_paths: List[str] = []
        self.addon_names: List[str] = []
        self.loaded_modules: Dict[str, ModuleType] = {}
        self.custom_tray_items: List[Any] = []
        self.addons_dir = 'addons'
        self.extend_translate_source:list[CustomTranslateSource] = []
        self.extend_font_source: List[Any] = []
        # 插件自己的「运行入口」：插件载入时调用 register_run_func 注册，
        # 资源页卡片只在注册过时显示 ▶ 按钮（没注册的插件完全不出现）。
        # 值形如 {'func': callable, 'title': '仓库面板'}。
        self.run_funcs: Dict[str, Dict[str, Any]] = {}
        # 插件命名空间代理层：所有插件通过 ADDON_ARG['Namespaces'] 拿同一份
        # 容器。谁想开命名空间、往里放什么工具，全由插件自己决定，
        # 启动器不针对任何插件做特殊适配。见 namespace_registry.py。
        self.namespaces = NamespaceRegistry()
        # 载入时被依赖关系挡下的插件 -> 原因，供界面提示
        self.dep_skipped: Dict[str, str] = {}
        # 必需插件的下载器（由 app 层注入）。签名：callable(addon_name) -> bool。
        # 交给外部注入是为了让 extension 层不必知道云端下载怎么做。
        self.required_installer: Optional[Any] = None
        # 单个插件载入时产生的副作用，卸载时按插件精确回收，避免只重载一个
        # 插件却留下旧菜单/汉化源/命名空间。
        self._addon_menu_items: Dict[str, List[Any]] = {}
        self._addon_translate_sources: Dict[str, List[Any]] = {}
        self._addon_font_sources: Dict[str, List[Any]] = {}
        # 禁用回调刚执行过的函数 id；随后 unload_addon 再遇到同一个 on_unload
        # 时跳过，避免插件把 disabled = on_unload 后重复清理。
        self._disabled_callback_ids: Dict[str, set] = {}
        # 全量重载与单插件重载不能同时改管理器状态；RLock 允许嵌套调用。
        self._reload_lock = threading.RLock()
        self.scan_addons()

    def register_tray_item(self, item) -> None:
        """注册一个托盘菜单项并立刻刷新原生菜单。"""
        self.custom_tray_items.append(item)
        self.menu_items.append(item)
        self._refresh_tray_menu()

    # ---- 插件独立运行入口 ----
    # 插件在 scr.py 里调用：
    #   ADDON_ARG['AddonManager'].register_run_func(ADDON_ARG['AddonName'], 函数, '按钮悬停提示')
    # 注册后资源页的插件卡片右侧会多出一个 ▶ 图标按钮；没注册的插件不会显示。
    def register_run_func(self, name, func, title='') -> bool:
        """注册本插件的独立运行入口（资源页卡片上的 ▶ 按钮）。

        Args:
            name: 插件目录名，通常直接传 ``ADDON_ARG['AddonName']``。
            func: 点击按钮时执行的无参可调用对象。
            title: 可选的按钮悬停提示；留空时前端显示「运行」。

        Returns:
            注册是否成功（名字为空或 func 不可调用时返回 False）。
        """
        addon_name = str(name or '').strip()
        if not addon_name or not callable(func):
            print(f"插件运行入口注册失败: name={addon_name!r} func={func!r}")
            return False
        self.run_funcs[addon_name] = {'func': func, 'title': str(title or '').strip()}
        print(f"插件 {addon_name} 注册了运行入口")
        return True

    def has_run_func(self, addon_name: str) -> bool:
        """插件是否注册过运行入口（决定资源页是否显示 ▶ 按钮）。"""
        return str(addon_name or '').strip() in self.run_funcs

    def run_addon_entry(self, addon_name: str) -> Dict[str, Any]:
        """执行插件注册的运行入口。

        入口可能是打开一个 Tk 面板这类会阻塞的调用，所以放到后台线程执行，
        前端点击后立即返回，不卡住 pywebview 的 JS 桥。
        """
        name = str(addon_name or '').strip()
        entry = self.run_funcs.get(name)
        if not entry:
            return {'ok': False, 'error': '该插件未注册运行入口'}
        func = entry.get('func')
        if not callable(func):
            return {'ok': False, 'error': '运行入口不可用'}

        def _call() -> None:
            """内部call相关处理。"""
            try:
                func()
            except Exception as exc:  # noqa: BLE001 - 插件自己的异常不能拖垮启动器
                print(f"执行插件 {name} 的运行入口失败: {type(exc).__name__}: {exc}")

        threading.Thread(target=_call, name=f"faust-addon-run-{name}", daemon=True).start()
        return {'ok': True}

    def _refresh_tray_menu(self) -> None:
        """让主应用重建托盘菜单；没有 app 或刷新失败时静默跳过。"""
        try:
            if self.app is not None and hasattr(self.app, 'tray') and self.app.tray is not None:
                self.app.tray.update_menu()
        except Exception:
            pass

    def clear_custom_tray_items(self) -> None:
        """清空插件注册的菜单项并刷新托盘（重载插件前调用）。"""
        self.custom_tray_items.clear()
        self.menu_items.clear()
        self._refresh_tray_menu()

    def get_custom_tray_items(self) -> List[Any]:
        """合并两个来源的菜单项并按对象 id 去重，坏条目由 _is_tray_item 过滤。"""
        seen: set = set()
        merged: List[Any] = []
        for item in [*self.custom_tray_items, *self.menu_items]:
            if not self._is_tray_item(item):
                continue
            if id(item) not in seen:
                seen.add(id(item))
                merged.append(item)
        return merged

    @staticmethod
    def _is_tray_item(item: Any) -> bool:
        """过滤掉混进来的非菜单项。

        插件可能把字符串/None 之类的东西塞进 ``menu_items``（例如把插件名
        当参数传给 ``pystray.Menu(...)``）。pystray 在构建原生菜单时会遍历
        items 并对每一项取 ``.visible``，一旦遇到 str 就直接抛
        ``AttributeError: 'str' object has no attribute 'visible'``，
        整个托盘菜单（连带主菜单）都建不出来。这里提前把非菜单项过滤掉，
        坏插件只影响自己，不拖垮托盘。
        """
        if item is None or isinstance(item, (str, bytes)):
            return False
        # pystray.MenuItem / Menu 都有 visible 属性；其它对象一律不放行。
        # 取值本身也可能抛错（Menu 里混了 str 时 .visible 会炸），一并兜住。
        try:
            return bool(item.visible)
        except Exception:
            return False

    def build_tray_menu_items(self) -> List[Any]:
        """Only show menus explicitly registered by addons, including the legacy API."""
        return self.get_custom_tray_items()

    def _print_addon_status(self) -> None:
        """把扫描结果按“启用/禁用/永久/因依赖跳过”打印到终端，供排障用。"""
        print(f"共扫描到 {len(self.addon_names)} 个插件：")
        for name in self.addon_names:
            info = self.get_addon_info(name)
            try:
                enabled = bool(info.get('settings', {}).get('enable', True)) if info else True
            except Exception:
                enabled = True
            if self.is_addon_permanent(name):
                status = "🔒 永久启用"
            else:
                status = "✅ 已启用" if enabled else "⛔ 已禁用"
            needs = self.get_addon_requires(name)
            suffix = f"  ← 依赖 {', '.join(needs)}" if needs else ""
            print(f"  {status}  {name}{suffix}")
        if self.dep_skipped:
            print(f"因依赖问题跳过 {len(self.dep_skipped)} 个：")
            for name, reason in self.dep_skipped.items():
                print(f"  ⚠️  {name}: {reason}")
        print(f"插件自定义菜单项: {len(self.get_custom_tray_items())} 个")

    def scan_addons(self) -> None:
        """重新列出 ``addons/`` 下的一级目录；目录不存在时创建它。

        只按目录名登记，不在这里校验插件格式：缺清单或缺 scr.py 的目录会在
        后续载入时自然失败，不应拖垮整个扫描。
        """
        self.addon_paths = []
        self.addon_names = []
        if not os.path.exists(self.addons_dir):
            os.makedirs(self.addons_dir)
            return

        for item in os.listdir(self.addons_dir):
            item_path = os.path.join(self.addons_dir, item)
            if os.path.isdir(item_path):
                self.addon_paths.append(item_path)
                self.addon_names.append(os.path.basename(item_path))
    
    def get_addon_info(self, addon_name: str) -> Optional[Dict[str, Any]]:
        """读指定插件的 addon_info.json。

        Args:
            addon_name: 插件目录名，不是清单里的显示名。

        Returns:
            解析出的字典；目录不存在、缺文件或 JSON 损坏时返回 None。
        """
        addon_path = self.get_addon_path(addon_name)
        if not addon_path:
            return None
        
        info_path = os.path.join(addon_path, 'addon_info.json')
        if not os.path.exists(info_path):
            print(f"插件 {addon_name} 缺少 addon_info.json 文件")
            return None
        
        try:
            return read_json(info_path)
        except Exception as e:
            print(f"读取插件信息失败: {e}")
            return None
    
    def get_addon_path(self, addon_name: str) -> Optional[str]:
        """按目录名在已扫描的插件里找路径，找不到返回 None。"""
        for path in self.addon_paths:
            if os.path.basename(path) == addon_name:
                return path
        return None
    
    def _canonical_addon_name(self, addon_name: str) -> str:
        """按 Windows 目录规则（忽略大小写）找到实际插件目录名。"""
        want = os.path.normcase(str(addon_name or '').strip())
        if not want:
            return ''
        for name in self.addon_names:
            if os.path.normcase(name) == want:
                return name
        return ''

    def get_all_addons(self) -> List[Dict[str, Any]]:
        """返回 ``[{'name', 'path', 'info'}, ...]``；清单读不到时用占位描述。"""
        addons = []
        for path in self.addon_paths:
            addon_name = os.path.basename(path)
            info = self.get_addon_info(addon_name)
            if info:
                addons.append({
                    'name': addon_name,
                    'path': path,
                    'info': info
                })
            else:
                addons.append({
                    'name': addon_name,
                    'path': path,
                    'info': {'name': addon_name, 'description': '无描述'}
                })
        return addons
    
    def get_addon_requires(self, addon_name: str) -> List[str]:
        """读插件声明的依赖插件名列表。

        ``addon_info.json`` 里的 ``requires`` 是可选键——没有依赖的插件根本不
        写这个键，所以这里返回空列表即可，不需要兼容「空数组」这种半状态。
        也接受单个字符串写法（``"requires": "WarpHook"``），方便手写清单。

        Args:
            addon_name: 插件目录名。

        Returns:
            依赖的插件目录名列表，顺序与清单里一致。
        """
        info = self.get_addon_info(addon_name) or {}
        raw = info.get('requires')
        if not raw:
            return []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple, set)):
            return []
        result: List[str] = []
        for item in raw:
            name = str(item).strip()
            if name and name not in result:
                result.append(name)
        return result

    def is_addon_permanent(self, addon_name: str) -> bool:
        """插件是否标记为「永久启用」（依赖库类插件，界面不允许关闭）。"""
        info = self.get_addon_info(addon_name) or {}
        return bool(info.get('permanent'))

    def get_addon_provides(self, addon_name: str) -> List[str]:
        """插件声明自己提供的命名空间名，纯自描述元数据，启动器不校验。"""
        info = self.get_addon_info(addon_name) or {}
        raw = info.get('provides')
        if not raw:
            return []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple, set)):
            return []
        return [str(item).strip() for item in raw if str(item).strip()]

    def resolve_load_order(self) -> tuple:
        """按 ``requires`` 做拓扑排序，算出插件载入顺序与被跳过项。

        被依赖的插件先载入（提供方必须先于使用方注册命名空间）。
        三种异常情况都会被挡下并记录原因：

            * 缺依赖：``requires`` 里写的插件目录不存在 → ``缺少依赖: X``
            * 循环依赖：A 依赖 B、B 又依赖 A → ``循环依赖``
            * 依赖不可用：依赖本身因上述原因被跳过 → ``依赖不可用: X``

        Returns:
            ``(载入顺序, 跳过原因表)``，后者形如 ``{'某插件': '缺少依赖: 某插件'}``。
        """
        names = list(self.addon_names)
        exists = set(names)
        requires: Dict[str, List[str]] = {}
        for name in names:
            requires[name] = [
                self._canonical_addon_name(dep) or dep
                for dep in self.get_addon_requires(name)
            ]

        order: List[str] = []
        state: Dict[str, int] = {}       # 1=访问中 2=已完成
        skipped: Dict[str, str] = {}

        def visit(name: str, stack: List[str]) -> bool:
            """DFS 访问一个节点；返回它是否可载入，失败原因写进 skipped。"""
            if state.get(name) == 2:
                return name not in skipped
            if state.get(name) == 1:
                # 回边即环：把环上所有节点都标掉
                try:
                    start = stack.index(name)
                except ValueError:
                    start = 0
                for item in stack[start:]:
                    skipped.setdefault(item, '循环依赖')
                return False

            state[name] = 1
            stack.append(name)
            try:
                for dep in requires.get(name, []):
                    if dep not in exists:
                        skipped[name] = f'缺少依赖: {dep}'
                        state[name] = 2
                        return False
                    if not visit(dep, stack):
                        skipped.setdefault(name, f'依赖不可用: {dep}')
                        state[name] = 2
                        return False
            finally:
                if stack and stack[-1] == name:
                    stack.pop()

            state[name] = 2
            order.append(name)
            return True

        for name in names:
            try:
                visit(name, [])
            except Exception as exc:  # 依赖声明写坏了也不该拖垮整个启动
                skipped[name] = f'依赖解析失败: {exc}'
                state[name] = 2

        return [name for name in order if name not in skipped], skipped

    @staticmethod
    def _new_items(before: List[Any], after: List[Any]) -> List[Any]:
        """按对象身份找出 ``after`` 里新出现的项（插件可能直接 append 列表）。"""
        seen = {id(item) for item in before}
        return [item for item in after if id(item) not in seen]

    def _record_addon_side_effects(self, addon_name: str,
                                   menu_before: List[Any],
                                   custom_before: List[Any],
                                   source_before: List[Any],
                                   font_before: Optional[List[Any]] = None) -> None:
        """记录本次载入新增的托盘项、汉化源与字体源，供单插件卸载时回收。

        有些老插件不走 ``register_tray_item``，而是直接
        ``MANAGER.menu_items.append(...)``；这里统一按对象身份做前后对比，
        两种写法都能覆盖。记录在载入失败时同样生效，避免半初始化的插件
        把菜单留在托盘里。
        """
        added = self._new_items(menu_before, self.menu_items)
        added += self._new_items(custom_before, self.custom_tray_items)
        if added:
            self._addon_menu_items.setdefault(addon_name, []).extend(added)
        sources = self._new_items(source_before, self.extend_translate_source)
        if sources:
            self._addon_translate_sources.setdefault(addon_name, []).extend(sources)
        font_sources = self._new_items(font_before or [], self.extend_font_source)
        if font_sources:
            self._addon_font_sources.setdefault(addon_name, []).extend(font_sources)

    def _copy_extra_files(self, addon_name: str) -> None:
        """把插件的 ``extra_files/`` 导入游戏当前语言目录。

        和 Mod 的约定一致：``addons/<插件>/extra_files/`` 里的文本资源会
        覆盖到 ``<游戏>/LimbusCompany_Data/lang/<当前语言>/``。没有游戏路径
        或没有 extra_files 时静默跳过，不影响插件本身载入。

        Args:
            addon_name: 插件目录名。
        """
        try:
            source = os.path.join(self.addons_dir, addon_name, 'extra_files')
            if not os.path.isdir(source):
                return
            from functions.base.config.settings_manager import get_settings_manager
            game_path = str(get_settings_manager().get_setting('game_path') or '')
            if not game_path or not os.path.isdir(game_path):
                return
            from functions.extension.mod.mod_utils import _translation_dir_name
            target = os.path.join(game_path, 'LimbusCompany_Data', 'lang',
                                  _translation_dir_name())
            os.makedirs(target, exist_ok=True)
            import shutil
            shutil.copytree(source, target, dirs_exist_ok=True)
            print(f"插件 {addon_name} 的 extra_files 已导入: {target}")
        except Exception as exc:  # noqa: BLE001 - 额外文件失败不影响插件
            print(f"插件 {addon_name} 的 extra_files 导入失败: {exc}")

    def copy_all_extra_files(self) -> None:
        """为所有启用中的插件补导 extra_files，游戏启动前调用一次。"""
        for name in self.addon_names:
            info = self.get_addon_info(name) or {}
            if not self.is_addon_permanent(name) and not bool(
                    (info.get('settings') or {}).get('enable', True)):
                continue
            self._copy_extra_files(name)

    def run_addon(self, addon_name: str, ADDON_ARG: Optional[Dict[str, Any]] = None) -> bool:
        """按依赖顺序载入单个插件：检查启用状态/依赖，再 exec 它的 scr.py。

        Args:
            addon_name: 插件目录名。
            ADDON_ARG: 可选的扩展参数字典；管理器会往里注入 AddonManager、
                AddonName、ExtendTranslateSource、Namespaces 四个键。

        Returns:
            bool: 是否成功执行完脚本并登记模块。
        """
        if ADDON_ARG is None:
            ADDON_ARG = {}

        info = self.get_addon_info(addon_name)
        if info is None:
            print(f"插件 {addon_name} 信息读取失败，跳过载入")
            return False

        # 依赖库类插件（permanent）永远载入，不受 settings.enable 控制：
        # 它自己不产生行为，被关掉只会让依赖它的插件静默失效。
        permanent = self.is_addon_permanent(addon_name)
        try:
            if not permanent and not bool(info.get("settings", {}).get("enable", True)):
                # 用户主动禁用的插件不载入是正常状态，普通日志不刷屏；
                # 排查“插件为什么没起来”时再用 --debug 看。
                if '--debug' in sys.argv:
                    print(f"插件 {addon_name} 被禁用，跳过载入")
                return False
        except Exception:
            pass

        requires = [
            self._canonical_addon_name(dep) or dep
            for dep in self.get_addon_requires(addon_name)
        ]
        missing = [dep for dep in requires if dep not in self.addon_names]
        if missing:
            reason = '缺少依赖: ' + ', '.join(missing)
            self.dep_skipped[addon_name] = reason
            print(f"插件 {addon_name} 跳过载入（{reason}）")
            return False
        # 依赖被禁用或载入失败时，子插件不能继续启动；不能只看目录是否存在。
        unavailable = [dep for dep in requires if dep not in self.loaded_modules]
        if unavailable:
            reason = '依赖未载入: ' + ', '.join(unavailable)
            self.dep_skipped[addon_name] = reason
            print(f"插件 {addon_name} 跳过载入（{reason}）")
            return False

        addon_path = self.get_addon_path(addon_name)
        if not addon_path:
            print(f"插件 {addon_name} 不存在")
            return False

        scr_path = os.path.join(addon_path, 'scr.py')
        if not os.path.exists(scr_path):
            # 没有 scr.py 不是安装错误：成就/资源类插件可能只由其它模块消费。
            if '--debug' in sys.argv:
                print(f"插件 {addon_name} 没有 scr.py，跳过插件脚本载入")
            return False

        self._copy_extra_files(addon_name)
        print(f"载入插件 {addon_name}...")
        module_globals: Dict[str, Any] = {}

        try:
            ADDON_ARG['AddonManager'] = self
            ADDON_ARG['AddonName'] = addon_name
            ADDON_ARG['ExtendTranslateSource'] = self.extend_translate_source
            ADDON_ARG['ExtendFontSource'] = self.extend_font_source
            # 插件命名空间代理层：所有插件共享同一个容器，任何插件都可以
            # 往里注册自己的命名空间，其他插件按名字读取。
            # 见 namespace_registry.py。
            ADDON_ARG['Namespaces'] = self.namespaces

            _gs_before = len(self.gamestart_funcs)

            builtins_dict = vars(__builtins__) if isinstance(__builtins__, ModuleType) else dict(__builtins__)
            importer = _AddonModuleImporter(addon_name, addon_path)
            module_globals: Dict[str, Any] = {
                **builtins_dict,
                '__builtins__': importer.builtins_dict,
                'ADDON_ARG': ADDON_ARG,
                '__file__': scr_path,
                '__name__': f"__addon_{addon_name}__",
            }

            with open(scr_path, 'r', encoding='utf-8') as f:
                addon_scr = f.read()

            menu_before = list(self.menu_items)
            custom_before = list(self.custom_tray_items)
            source_before = list(self.extend_translate_source)
            font_before = list(self.extend_font_source)
            set_current_owner(addon_name)
            try:
                exec(compile(addon_scr, scr_path, 'exec'), module_globals)
            finally:
                clear_current_owner()
                self._record_addon_side_effects(
                    addon_name, menu_before, custom_before, source_before,
                    font_before)
                if not hasattr(self, 'gamestart_owners'):
                    self.gamestart_owners = {}
                for f in self.gamestart_funcs[_gs_before:]:
                    self.gamestart_owners[id(f)] = addon_name

            mod = ModuleType(f"__addon_{addon_name}__")
            mod.__dict__.update({k: v for k, v in module_globals.items() if not k.startswith('__')})
            mod.__file__ = scr_path
            self.loaded_modules[addon_name] = mod
            self.dep_skipped.pop(addon_name, None)

            # Legacy addons append directly to menu_items; refresh after loading too.
            self._refresh_tray_menu()
            print(f"插件 {addon_name} 初始化完成!")
            return True
        except Exception as e:
            # 失败也要走一次卸载收尾：插件可能已经启动线程、注册回调或命名空间。
            partial = ModuleType(f"__addon_{addon_name}__")
            try:
                partial.__dict__.update({
                    k: v for k, v in module_globals.items()
                    if not k.startswith('__')
                })
                partial.__file__ = scr_path
            except Exception:
                pass
            try:
                self.unload_addon(addon_name, module=partial)
            except Exception as cleanup_error:
                print(f"回滚插件 {addon_name} 失败: {cleanup_error}")
            self.dep_skipped[addon_name] = f'载入失败: {e}'
            print(f"插件 {addon_name} 载入失败: {e}")
            return False
        
    def when_addon_enabled(self, addon_name: str) -> None:
        """执行该插件注册的启用回调；单个回调出错只打印，不影响其他插件。"""
        for enabled_func in self.enabled_funcs:
            if enabled_func.get('name') == addon_name and enabled_func.get('func'):
                try:
                    enabled_func['func']()
                    print(f"插件 {addon_name} 的启用回调已执行")
                except Exception as e:
                    print(f"执行插件 {addon_name} 的启用回调失败: {e}")
                    
    def when_addon_disabled(self, addon_name: str) -> None:
        """执行该插件注册的禁用回调；单个回调出错只打印，不影响其他插件。"""
        for disabled_func in self.disabled_funcs:
            if disabled_func.get('name') == addon_name and disabled_func.get('func'):
                try:
                    func = disabled_func['func']
                    self._disabled_callback_ids.setdefault(addon_name, set()).add(id(func))
                    func()
                    print(f"插件 {addon_name} 的禁用回调已执行")
                except Exception as e:
                    print(f"执行插件 {addon_name} 的禁用回调失败: {e}")

    def _purge_addon_modules(self, addon_name: str) -> None:
        """移除插件目录下的模块缓存和 sys.path 条目，保证重载能读到新代码。"""
        addon_path = self.get_addon_path(addon_name)
        if not addon_path:
            return
        root = os.path.normcase(os.path.abspath(addon_path))
        prefix = root + os.sep
        for module_name, module in list(sys.modules.items()):
            file_path = getattr(module, '__file__', None)
            if not file_path:
                continue
            try:
                current = os.path.normcase(os.path.abspath(file_path))
            except (OSError, TypeError):
                continue
            if current == root or current.startswith(prefix):
                sys.modules.pop(module_name, None)
        for entry in list(sys.path):
            try:
                current = os.path.normcase(os.path.abspath(entry or ''))
            except (OSError, TypeError):
                continue
            if current == root or current.startswith(prefix):
                sys.path.remove(entry)
        importlib.invalidate_caches()

    def unload_addon(self, addon_name: str, module=None) -> bool:
        """卸载单个插件：执行它的 ``on_unload`` 并从管理器里摘掉。

        与 :meth:`remove_addon` 的区别：这里**只停插件、不碰磁盘**。重装插件前
        要先让插件的线程、共享内存、外部子进程收尾，之后才能安全删除目录。

        Args:
            addon_name: 插件目录名。
            module: 可选的已执行模块；插件载入失败时传入部分执行的 globals，
                让 ``on_unload`` 仍能清理已启动的资源。
        """
        name = str(addon_name or '').strip()
        mod = self.loaded_modules.pop(name, None)
        if module is not None:
            mod = module
        if mod is not None:
            fired = self._disabled_callback_ids.pop(name, set())
            try:
                on_unload = getattr(mod, 'on_unload', None)
                # 禁用流程已经执行过同一个 on_unload 时不要重复调用。
                if callable(on_unload) and id(on_unload) not in fired:
                    on_unload()
            except Exception as e:  # noqa: BLE001 - 插件收尾失败也要继续删
                print(f"卸载插件 {name} 时出错: {type(e).__name__}: {e}")
        else:
            self._disabled_callback_ids.pop(name, None)

        # 摘掉这个插件遗留的回调，避免重装后同一函数被注册两次。
        owners = getattr(self, 'gamestart_owners', {}) or {}
        self.gamestart_funcs[:] = [
            f for f in self.gamestart_funcs if owners.get(id(f)) != name]
        self.gamestart_owners = {k: v for k, v in owners.items() if v != name}
        for bucket in (self.del_funcs, self.enabled_funcs, self.disabled_funcs):
            bucket[:] = [x for x in bucket if x.get('name') != name]
        self.run_funcs.pop(name, None)

        # 单插件重载时只回收这个插件自己的副作用；其他插件注册的菜单、
        # 汉化源和命名空间原样保留。
        menu_ids = {id(item) for item in self._addon_menu_items.pop(name, [])}
        if menu_ids:
            self.menu_items[:] = [
                item for item in self.menu_items if id(item) not in menu_ids]
            self.custom_tray_items[:] = [
                item for item in self.custom_tray_items if id(item) not in menu_ids]
        for source in self._addon_translate_sources.pop(name, []):
            self.extend_translate_source[:] = [
                item for item in self.extend_translate_source if item is not source]
        for source in self._addon_font_sources.pop(name, []):
            self.extend_font_source[:] = [
                item for item in self.extend_font_source if item is not source]
        self.namespaces.drop_owner(name)
        self.dep_skipped.pop(name, None)
        self._purge_addon_modules(name)
        self._refresh_tray_menu()
        return mod is not None

    def unload_all_addons(self) -> None:
        """执行所有插件的 on_unload，清空回调/命名空间/运行入口/托盘菜单。

        不删磁盘文件；重载流程会紧接着重新扫描并载入。
        """
        # 按载入顺序的逆序卸载：依赖方先收尾，WarpHook 这类底层提供方最后
        # 关闭共享内存，避免依赖插件 on_unload 访问已解除映射的视图。
        total_started = time.perf_counter()
        for name, mod in reversed(list(self.loaded_modules.items())):
            try:
                on_unload = getattr(mod, 'on_unload', None)
                if callable(on_unload):
                    on_unload()
            except Exception as e:
                print(f"插件 {name} 清理时出错: {e}")

            for key in [f"__addon_{name}__"]:
                if key in sys.modules:
                    del sys.modules[key]
            self._purge_addon_modules(name)

        total_ms = (time.perf_counter() - total_started) * 1000
        print(f"插件卸载事件完成，耗时 {total_ms:.0f} ms")

        self.loaded_modules.clear()
        self.gamestart_funcs.clear()
        if hasattr(self, 'gamestart_owners'):
            self.gamestart_owners.clear()
        self.del_funcs.clear()
        self.enabled_funcs.clear()
        self.disabled_funcs.clear()
        self.namespaces.clear()
        self.dep_skipped.clear()
        self.run_funcs.clear()
        self._addon_menu_items.clear()
        self._addon_translate_sources.clear()
        self._addon_font_sources.clear()
        self._disabled_callback_ids.clear()
        self.clear_custom_tray_items()

    def reload_all_addons(self, ADDON_ARG: Optional[Dict[str, Any]] = None) -> bool:
        """卸载全部插件后重新扫描并按依赖顺序载入。

        Args:
            ADDON_ARG: 透传给 :meth:`run_all_addon` 的扩展参数。

        Returns:
            bool: 重载流程是否没有抛出异常（单个插件载入失败仍算成功）。
        """
        print("开始重载插件...")
        try:
            with self._reload_lock:
                self.extend_translate_source.clear()
                self.extend_font_source.clear()

                self.unload_all_addons()
                self.scan_addons()
                self.run_all_addon(ADDON_ARG)
            print("插件重载完成")
            return True
        except Exception as e:
            print(f"插件重载失败: {e}")
            return False

    def _dependent_addons(self, addon_name: str) -> List[str]:
        """找出直接或间接依赖 ``addon_name`` 的插件。

        单插件重载时被依赖方也必须一起卸载重跑：使用方通常在载入时就把
        命名空间对象存成局部变量，只换掉提供方会让它们继续拿着旧对象。

        Args:
            addon_name: 插件目录名。

        Returns:
            list[str]: 依赖它的插件名（不含自身），顺序不保证。
        """
        addon_name = self._canonical_addon_name(addon_name) or str(addon_name or '').strip()
        reverse: Dict[str, List[str]] = {name: [] for name in self.addon_names}
        for name in self.addon_names:
            for dep in self.get_addon_requires(name):
                canonical = self._canonical_addon_name(dep)
                if canonical:
                    reverse[canonical].append(name)

        result: List[str] = []
        seen = {addon_name}
        stack = list(reverse.get(addon_name, []))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            result.append(current)
            stack.extend(reverse.get(current, []))
        return result

    def get_dependent_addons(self, addon_name: str) -> List[str]:
        """返回依赖指定插件的插件（供禁用/卸载做级联判断）。"""
        return self._dependent_addons(addon_name)

    def reload_addon(self, addon_name: str,
                     ADDON_ARG: Optional[Dict[str, Any]] = None) -> bool:
        """只重载一个插件及其依赖者，不碰无关插件。

        改插件设置或开关时，全量重载会把所有插件卸载再跑一遍：无关插件的
        线程、窗口和命名空间都会被无谓地打断。这里先算出受影响的集合
        （目标 + 直接/间接依赖它的插件），按载入顺序卸载、再按顺序重新
        载入；目标被禁用时，依赖它的插件也保持卸载状态并记录跳过原因。

        Args:
            addon_name: 插件目录名。
            ADDON_ARG: 透传给 :meth:`run_addon` 的扩展参数。

        Returns:
            bool: 流程是否完成（插件自身载入失败仍返回 True，失败信息由
            ``run_addon`` 打印）。
        """
        requested = str(addon_name or '').strip()
        if not requested:
            return False
        args = ADDON_ARG if ADDON_ARG is not None else {}

        with self._reload_lock:
            self.scan_addons()
            name = self._canonical_addon_name(requested) or requested
            dependents = self._dependent_addons(name)
            targets = [name] + dependents

            order, _skipped = self.resolve_load_order()
            rank = {item: index for index, item in enumerate(order)}
            # 目标插件先载入，完成后再按依赖顺序重载依赖它的子插件。
            targets.sort(key=lambda item: (
                0 if item == name else 1, rank.get(item, len(order) + 1)))

            for item in reversed(targets):
                self.unload_addon(item)

            info = self.get_addon_info(name) or {}
            enabled = bool(info.get('permanent')) or bool(
                (info.get('settings') or {}).get('enable', True))

            if not enabled:
                for item in dependents:
                    self.dep_skipped[item] = f'依赖已禁用: {name}'

            target_failed = False
            for item in targets:
                if item != name:
                    if not enabled:
                        continue
                    if target_failed:
                        self.dep_skipped[item] = f'依赖重载失败: {name}'
                        continue
                try:
                    ok = self.run_addon(item, args)
                except Exception as exc:
                    print(f"重载插件 {item} 时发生未捕获错误: {exc}")
                    ok = False
                if item == name and not ok:
                    target_failed = True

            self._sync_extend_translate_source()
            self._sync_extend_font_source()
            self._refresh_tray_menu()
            return True

    def add_addon(self, addon_path: str, addon_name: Optional[str] = None) -> bool:
        """把一个现成的插件目录复制进 ``addons/``。

        默认沿用源目录名，保持旧调用方的行为；本地导入时由调用方传入
        :func:`validate_addon_dir` 解析出的清单名，让落盘目录和插件自称的
        名字一致，而不是让暂存目录名（以前是 ``faust_inst_*``）泄漏进来。

        Args:
            addon_path: 源插件目录。
            addon_name: 显式的落盘目录名；留空时取源目录名。

        Returns:
            bool: 是否复制成功；目标已存在或复制失败时返回 False（半成品
            目录会被清掉，避免下次安装被误判为“已存在”）。
        """
        if not os.path.exists(addon_path):
            print(f"插件路径不存在: {addon_path}")
            return False

        addon_name = str(addon_name or '').strip() or os.path.basename(addon_path)
        dest_path = os.path.join(self.addons_dir, addon_name)

        if os.path.exists(dest_path):
            print(f"插件 {addon_name} 已存在")
            return False

        import shutil
        try:
            shutil.copytree(addon_path, dest_path)
            self.scan_addons()
            print(f"插件 {addon_name} 添加成功")
            return True
        except Exception as e:
            # 复制到一半失败会留下半个目录，下次安装会被误判成“已存在”。
            shutil.rmtree(dest_path, ignore_errors=True)
            print(f"添加插件失败: {e}")
            return False
    
    def _run_del_funcs(self, addon_name: str, funcs: List[Dict[str, Any]]) -> bool:
        """执行列表里属于该插件的删除回调，单个失败也继续并记为已尝试。

        Returns:
            bool: 是否至少找到并执行过一个回调。
        """
        ran = False
        for del_func in funcs:
            if del_func.get('name') == addon_name and del_func.get('func'):
                try:
                    del_func['func']()
                    print(f"插件 {addon_name} 的删除回调已执行")
                    ran = True
                except Exception as e:
                    print(f"执行插件 {addon_name} 的删除回调失败: {e}")
                    ran = True
        return ran

    def collect_addon_callbacks(self, addon_name: str) -> _ScratchAddonManager:
        """用假管理器再跑一遍 scr.py，收集该插件注册的清理回调。

        插件没载入过时也能拿到删除回调，是 :meth:`remove_addon` 的兜底来源。
        脚本执行出错只打印，返回收集到的部分结果。

        Args:
            addon_name: 插件目录名。

        Returns:
            _ScratchAddonManager: 只含回调记录的假管理器。
        """
        scratch = _ScratchAddonManager()
        addon_path = self.get_addon_path(addon_name)

        if not addon_path:
            return scratch
        scr_path = os.path.join(addon_path, 'scr.py')
        if not os.path.exists(scr_path):
            return scratch
        
        try:
            addon_arg: Dict[str, Any] = {
                'AddonManager': scratch,
                'AddonName': addon_name,
                'ExtendTranslateSource': scratch.extend_translate_source,
                'ExtendFontSource': scratch.extend_font_source,
                'Namespaces': self.namespaces,
            }
            builtins_dict = vars(__builtins__) if isinstance(__builtins__, ModuleType) else dict(__builtins__)
            importer = _AddonModuleImporter(addon_name, addon_path)
            module_globals: Dict[str, Any] = {
                **builtins_dict,
                '__builtins__': importer.builtins_dict,
                'ADDON_ARG': addon_arg,
                '__file__': scr_path,
                '__name__': f"__addon_collect_{addon_name}__",
            }
            with open(scr_path, 'r', encoding='utf-8') as f:
                addon_scr = f.read()
            try:
                exec(compile(addon_scr, scr_path, 'exec'), module_globals)
            finally:
                importer.cleanup()
        except Exception as e:
            print(f"收集插件 {addon_name} 的清理回调失败: {e}")
        return scratch

    def remove_addon(self, addon_name: str) -> bool:
        """先执行删除回调（必要时从脚本重新收集），再删除插件目录。

        这里只负责插件自己的清理逻辑；占用目录的子进程要由调用方在调用本
        方法之前结束，否则 Windows 下目录会删不掉。

        Returns:
            bool: 目录是否成功删除。
        """
        ran = self._run_del_funcs(addon_name, self.del_funcs)

        if not ran:
            scratch = self.collect_addon_callbacks(addon_name)
            if scratch.del_funcs:
                self._run_del_funcs(addon_name, scratch.del_funcs)
            else:
                print(f"插件 {addon_name} 未注册删除回调, 仅删除插件目录 (游戏目录残留需手动清理)")

        addon_path = self.get_addon_path(addon_name)
        if not addon_path:
            print(f"插件 {addon_name} 不存在")
            return False
        
        try:
            import shutil
            shutil.rmtree(addon_path)
            self.scan_addons()
            print(f"插件 {addon_name} 删除成功")
            return True
        
        except Exception as e:
            print(f"删除插件失败: {e}")
            return False

    def delete_addon(self, addon_name: str) -> bool:
        """卸载插件后删除目录，不触发全量重载。

        已载入的插件先走它自己的 ``on_unload``（清理钩子、线程、命名空间、
        菜单等），然后直接删目录；没有载入的插件才回退到删除回调收集。
        删除只改变一个插件，其他插件不需要被卸载重跑。

        Args:
            addon_name: 插件目录名。

        Returns:
            bool: 目录是否成功删除。
        """
        name = str(addon_name or '').strip()
        if not name:
            return False

        if name in self.loaded_modules:
            self.unload_addon(name)
        else:
            ran = self._run_del_funcs(name, self.del_funcs)
            if not ran:
                scratch = self.collect_addon_callbacks(name)
                if scratch.del_funcs:
                    self._run_del_funcs(name, scratch.del_funcs)

        addon_path = self.get_addon_path(name)
        if not addon_path:
            print(f"插件 {name} 不存在")
            return False
        try:
            import shutil
            shutil.rmtree(addon_path)
            self.scan_addons()
            print(f"插件 {name} 删除成功")
            return True
        except Exception as e:
            print(f"删除插件失败: {e}")
            return False

    def ensure_required(self) -> Dict[str, Dict[str, Any]]:
        """补齐必需插件；下载器还没注入时只是记录缺失原因。

        下载完成后会重扫插件目录并重载，让新装上的插件立刻生效。
        """
        try:
            from functions.extension.addon.required_addons import ensure_all
        except Exception as exc:
            print(f"载入必需插件声明失败: {exc}")
            return {}
        
        result = ensure_all(installer=self.required_installer, root=self.addons_dir)

        installed = [
            str((state or {}).get('addon') or '').strip()
            for state in result.values()
            if (state or {}).get('status') == 'installed'
        ]
        if installed:
            self.scan_addons()
            # 启动初期还没载入任何插件时，交给 run_all_addon 统一载入；
            # 启动后补装（例如 Web UI 拿到下载器后）才单独重载新插件及其依赖者。
            if self.loaded_modules:
                for name in installed:
                    if not name:
                        continue
                    try:
                        self.reload_addon(name)
                    except Exception as exc:
                        print(f"重载必需插件 {name} 失败: {exc}")

        return result

    def run_all_addon(self, ADDON_ARG: Optional[Dict[str, Any]] = None) -> None:
        """启动流程入口：补必需插件 → 算依赖顺序 → 逐个载入 → 同步汉化源。

        单个插件抛异常只打印并继续，坏插件不会拖垮启动器。

        Args:
            ADDON_ARG: 透传给每个 :meth:`run_addon` 的扩展参数。
        """
        # 先把「必需插件」补齐（例如 WarpHook）。缺失时不阻塞启动：
        # 下载失败只是让依赖它的功能降级，其它插件照常载入。
        self.ensure_required()

        if not self.addon_names:
            self.scan_addons()

        self.dep_skipped = {}
        order, skipped = self.resolve_load_order()
        self.dep_skipped = dict(skipped)

        for name, reason in skipped.items():
            print(f"插件 {name} 跳过载入（{reason}）")
        args = ADDON_ARG if ADDON_ARG is not None else {}

        for name in order:
            try:
                self.run_addon(name, args)
            except Exception as e:
                print(f"运行插件 {name} 时发生未捕获错误: {e}")

        if self.namespaces and '--debug' in sys.argv:
            print(f"[debug] 插件命名空间: {self.namespaces.snapshot()}")

        self._sync_extend_translate_source()
        self._sync_extend_font_source()

    def _sync_extend_translate_source(self) -> None:
        """把插件注册的自定义汉化源推给翻译模块，失败只打印。"""
        try:
            from functions.web_update.translation_source import set_extend_translate_source
            set_extend_translate_source(self.extend_translate_source)
            names = [str(getattr(x, "name", "") or "?") for x in self.extend_translate_source]
            # 没有插件提供汉化源是常态，不需要输出“无”这种噪声。
            if names:
                print(f"已同步插件自定义汉化源: {names}")
        except Exception as e:
            print(f"同步插件自定义汉化源失败: {e}")

    def _sync_extend_font_source(self) -> None:
        """把插件注册的自定义字体源推给字体模块，失败只打印。"""
        try:
            from functions.web_update.font_source import set_extend_font_source
            set_extend_font_source(self.extend_font_source)
            names = [str(getattr(x, "name", "") or "?") for x in self.extend_font_source]
            if names:
                print(f"已同步插件自定义字体源: {names}")
        except Exception as e:
            print(f"同步插件自定义字体源失败: {e}")

    def run_game_start_event(self) -> None:
        """依次触发插件注册的游戏启动回调，单个失败不影响后续。"""
        for f in list(self.gamestart_funcs):
            try:
                f()
            except Exception as e:
                print(f"执行游戏启动回调失败: {e}")
