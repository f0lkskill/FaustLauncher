"""游戏启动流程：路径校验、Mod 投放、插件回调与启动 exe。"""


import os
import sys
import hashlib
import shutil
import time
import ctypes
import traceback
import tkinter.messagebox as messagebox

from functions.base.config.settings_manager import get_settings_manager
import functions.web_update.translation_source as translation_source_lib
import functions.web_update.font_source as font_source_lib
from functions.extension.addon.addon_utils import AddonManager
from functions.base.common.translation_patches import apply_patch as _apply_patch, positional_entries
from functions.base.common.json_io import read_json, write_json

def safe_merge_dirs(src, dst, overwrite=True):
    """safemerge目录相关处理。"""
    try:
        os.makedirs(dst, exist_ok=True)
    except Exception as e:
        print(f"[Debug] safe_merge_dirs: os.makedirs({dst!r}) 失败: {e}")
        traceback.print_exc()
        raise
    for item in os.listdir(src):
        src_item = os.path.join(src, item)
        dst_item = os.path.join(dst, item)
        
        if os.path.isdir(src_item):
            safe_merge_dirs(src_item, dst_item, overwrite)
        else:
            try:
                if os.path.exists(dst_item) and overwrite:
                    os.remove(dst_item)
                shutil.copy2(src_item, dst_item)
            except Exception as e:
                print(f"[Debug] safe_merge_dirs: 复制文件失败 src={src_item!r} dst={dst_item!r}: {e}")
                traceback.print_exc()
                raise

def apply_changes_to_data(original_data, changes):
    """按补丁修改数据，返回新对象（不改动原数据）。

    规则统一交给 :func:`translation_patches.apply_patch`，避免网页编辑器与
    游戏端各自维护一份规则而逐渐漂移。这里只保留历史遗留的 ``dataList``
    写法：老补丁直接把数组放在 ``{"dataList": [...]}`` 里。
    """
    import copy

    if isinstance(original_data, list) and isinstance(changes, dict) and 'dataList' in changes:
        changes = changes['dataList']

    if isinstance(original_data, dict) and 'dataList' in original_data and isinstance(changes, list):
        result = original_data.copy()
        result['dataList'] = apply_changes_to_data(original_data['dataList'], changes)
        return result

    result = copy.deepcopy(original_data)
    _apply_patch(result, changes)
    return result

STALE_HOOK_MIN_AGE = 30.0

def _is_own_interpreter_image(image: str) -> bool:
    """内部判断owninterpreter图片。"""
    try:
        from functions.achievement.hook import _is_self_image
        return bool(_is_self_image(image))
    except Exception:  # noqa: BLE001
        pass
    if not image:
        return False
    cand = {sys.executable, getattr(sys, "_base_executable", "") or ""}
    try:
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetModuleFileNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                         wintypes.DWORD]
        buf = ctypes.create_unicode_buffer(1024)
        if k.GetModuleFileNameW(None, buf, wintypes.DWORD(len(buf))):
            cand.add(buf.value)
    except Exception:  # noqa: BLE001
        pass
    want = {os.path.normcase(os.path.abspath(p)) for p in cand if p}
    return os.path.normcase(os.path.abspath(image)) in want

def _process_age_seconds(kernel32, handle) -> float | None:
    """内部进程ageseconds相关处理。"""
    try:
        from ctypes import wintypes
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                             ctypes.POINTER(wintypes.FILETIME),
                                             ctypes.POINTER(wintypes.FILETIME),
                                             ctypes.POINTER(wintypes.FILETIME)]
        created = wintypes.FILETIME()
        dummy = (wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME())
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created),
                                        ctypes.byref(dummy[0]), ctypes.byref(dummy[1]),
                                        ctypes.byref(dummy[2])):
            return None
        ticks = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        if not ticks:
            return None
        return max(0.0, time.time() - (ticks / 1e7 - 11644473600))
    except Exception:  # noqa: BLE001
        return None

class GameLauncher:

    """游戏Launcher类。"""
    def __init__(self, addon_manager:AddonManager=None, progress=None): # type: ignore

        """初始化对象状态。"""
        self._settings = get_settings_manager()
        self._addon_manager = addon_manager
        self._progress = progress or (lambda text, icon=None: None)
        self._game_path: str = self._settings.get_setting('game_path') or '' # type: ignore

        if self._addon_manager:
            translation_source_lib.set_extend_translate_source(self._addon_manager.extend_translate_source)
            print(f"已同步插件自定义汉化: {[x.name for x in translation_source_lib.extend_translate_source]}")
            font_source_lib.set_extend_font_source(
                getattr(self._addon_manager, 'extend_font_source', []))
            if font_source_lib.extend_font_source:
                print(f"已同步插件自定义字体: {[getattr(x, 'name', '?') for x in font_source_lib.extend_font_source]}")
        self._lang_dir = translation_source_lib.get_translation_dir()

    def launch(self):
        """启动相关操作。"""
        print("启动游戏流水线作业开始。")

        steps = [
            ("复制汉化文件",      "CopyTranslation", "🚀", self._prepare_translation),
            ("应用拓展汉化修改",   "ApplyAddonPatch", "🚀", self._apply_changes),
            ("应用美化功能",      "ApplyCosmetic",   "🚀", self._apply_cosmetic_features),
            ("复制字体文件",      "CopyFonts",       "🚀", self._copy_fonts),
            ("创建零协会配置",     "ZeroAssoConfig",  "🚀", self._create_zeroasso_config),
            ("设置用户名称",      "SetUserName",     "🚀", self._set_user_name),
            ("触发插件启动事件",   "AddonEvents",     "🚀", self._fire_addon_events),
            ("启动游戏进程",      "LaunchGame",      "🚀", self._launch_game_process),
        ]

        launched = False
        for name, label, icon, step in steps:
            self._progress(f"正在{name}...", icon)
            try:
                result = step()
                if label == "LaunchGame":
                    # 启动步骤明确返回 False 才算失败；旧实现返回 None 时仍按成功处理。
                    launched = result is not False
            except Exception as e:
                print(f"[{label}] 失败: {e}")
                traceback.print_exc()
                if name in ("复制汉化文件", "复制字体文件"):
                    try:
                        messagebox.showerror("错误", f"{name}时出错: {str(e)}\n\n已跳过该步骤, 继续启动游戏")
                    except Exception:
                        pass

        print("启动游戏流水线作业结束。")
        return launched

    def _prepare_translation(self):
        """内部准备翻译。"""
        from functions.fancy.bubble_transfer import main as transfer_bubble
        transfer_bubble(config_path=self._lang_dir)

        target = translation_source_lib.get_game_lang_dir(self._game_path)
        print(f"[Debug] _prepare_translation: 游戏路径={self._game_path!r}")
        print(f"[Debug] _prepare_translation: 源={os.path.abspath(self._lang_dir)!r} 存在={os.path.exists(self._lang_dir)} 是目录={os.path.isdir(self._lang_dir)}")
        print(f"[Debug] _prepare_translation: 目标={target!r} 存在={os.path.exists(target)} 是目录={os.path.isdir(target)}")
        if not os.path.isdir(self._lang_dir):
            print(f"[Locale] 汉化包目录不存在: {self._lang_dir}, 跳过汉化文件复制")
            return
        from functions.base.common.deploy import replace_tree
        from functions.base.common.perm_utils import repair_readable_tree
        lang_root = os.path.abspath(os.path.join(self._game_path, "LimbusCompany_Data", "Lang"))
        # 目标必须位于游戏 Lang 目录下一层，防止异常配置把汉化替换到其他目录。
        if os.path.dirname(os.path.abspath(target)) != lang_root:
            raise ValueError("汉化目录无效。")
        # 源汉化目录的 ACL 可能因提权更新写回而受损（无所有者/仅管理员可读），
        # 先尝试恢复可读，避免后续复制因读不到源目录而失败。
        repair_readable_tree(self._lang_dir)
        try:
            replace_tree(self._lang_dir, target)
        except Exception:
            # 复制/替换失败时，尽力让既有目标目录恢复可读，游戏仍能读到已有汉化。
            repair_readable_tree(target)
            raise
        # 归一化目标 ACL：游戏以普通用户权限读取汉化目录，必须显式授予读取权限，
        # 否则继承自受损父目录的“仅管理员/无所有者”ACL 会导致汉化静默失败。
        repair_readable_tree(target)

    @staticmethod
    def _list_changes_files(dir_path, primary_last=False):
        """列出目录里的修改记录文件并按应用顺序排序。

        Args:
            dir_path: 插件/Mod/汉化包目录。
            primary_last: 为 True 时把主层 ``changes.json`` 排到最后。用户
                自己的汉化包用它，保证用户修改最后写入、覆盖插件和 Mod
                的文本；插件/Mod 目录保持主层最先的旧顺序。

        Returns:
            list[str]: 已排序的 ``changes*.json`` 文件名。
        """
        from functions.pages.tools.custom_translation_window import _is_layer_changes_file
        if not os.path.isdir(dir_path):
            return []
        files = [f for f in os.listdir(dir_path) if _is_layer_changes_file(f)]

        def order(name):
            """主层位置：默认最先，用户汉化包最后。"""
            is_main = name.lower() == "changes.json"
            if primary_last:
                return (1 if is_main else 0, name.lower())
            return (0 if is_main else 1, name.lower())

        files.sort(key=order)
        return files

    @staticmethod
    def _lang_folder_candidates(lang_root, preferred=None):
        """内部语言foldercandidates相关处理。"""
        try:
            dirs = [d for d in os.listdir(lang_root)
                    if os.path.isdir(os.path.join(lang_root, d))]
        except Exception:
            dirs = []
        ordered = []
        try:
            current = translation_source_lib.get_translation_dir_name()
        except Exception:
            current = ""
        for name in (preferred, current):
            if name and name in dirs and name not in ordered:
                ordered.append(name)
        ordered.extend(sorted(d for d in dirs if d not in ordered))
        return ordered

    def _current_lang_folder(self, lang_root):
        """当前选中的汉化包子目录名；取不到时返回空串。"""
        try:
            current = translation_source_lib.get_translation_dir_name()
        except Exception:
            current = ""
        if current and os.path.isdir(os.path.join(lang_root, current)):
            return current
        return ""

    def _resolve_change_targets(self, lang_root, relative_path, force_current=False):
        """把修改记录里的相对路径解析成游戏目录中的目标文件。

        用户汉化包（``force_current=False``）尊重路径开头的子汉化包目录：
        ``LLC_zh-CN/AbDlg.json`` 只改 ``LLC_zh-CN``，裸文件名只改当前汉化
        包，不再扩散到所有子目录。

        插件/Mod（``force_current=True``）忽略路径里的子汉化包前缀，只对
        当前选中的汉化包强制生效，避免它们误改其它汉化包。

        Args:
            lang_root: 游戏 ``LimbusCompany_Data/Lang`` 目录。
            relative_path: 修改记录里的键，例如 ``LLC_zh-CN/AbDlg.json``。
            force_current: 是否强制只改当前汉化包（插件/Mod 用）。

        Returns:
            list[str]: 实际存在的目标文件绝对/相对路径。
        """
        rel = str(relative_path or "").replace("\\", "/").strip("/")
        parts = [p for p in rel.split("/") if p]
        if not parts:
            return []

        current = self._current_lang_folder(lang_root)
        first_is_folder = os.path.isdir(os.path.join(lang_root, parts[0]))

        if force_current:
            # 插件/Mod 不认路径里的子汉化包目录，只改当前包。
            rest = parts[1:] if first_is_folder else parts
            folder = current or (parts[0] if first_is_folder else "")
            if not folder:
                return []
            target = os.path.join(lang_root, folder, *rest)
            return [target] if os.path.isfile(target) else []

        if first_is_folder:
            # 用户显式写了子汉化包目录：只改这一个，不扩散。
            # 但第三方汉化源的目录名由插件注册，自定义汉化工具里看不到它；
            # 用户 changes.json 往往仍沿用内置目录前缀（如 LLC_zh-CN/...）。
            # 当前使用第三方源时把内置前缀当作当前汉化包的占位，改投到
            # 当前第三方源目录，否则补丁会写进未启用的内置目录而不生效。
            custom_active = bool(getattr(translation_source_lib, "extend_translate_source", None))
            builtin_prefix = parts[0] in translation_source_lib.DIR_NAME_BY_SOURCE.values()
            if custom_active and current and builtin_prefix and parts[0] != current:
                target = os.path.join(lang_root, current, *parts[1:])
                return [target] if os.path.isfile(target) else []
            target = os.path.join(lang_root, *parts)
            return [target] if os.path.isfile(target) else []

        # 裸文件名：当前汉化包优先；兼容旧的 Lang 根目录布局。
        if current:
            target = os.path.join(lang_root, current, *parts)
            if os.path.isfile(target):
                return [target]
        raw = os.path.join(lang_root, *parts)
        return [raw] if os.path.isfile(raw) else []

    CHANGES_BACKUP_ROOT = os.path.join('cache', 'changes_backup')

    @staticmethod
    def _resource_enabled(kind: str, info: dict) -> bool:
        """内部resourceenabled相关处理。"""
        default = True if kind == 'addon' else False
        try:
            return bool((info or {}).get('settings', {}).get('enable', default))
        except Exception:
            return bool(default)

    @classmethod
    def _changes_backup_dir(cls, kind: str, res_dir: str) -> str:
        """内部changesbackup目录相关处理。"""
        return os.path.join(cls.CHANGES_BACKUP_ROOT, kind, res_dir)

    @staticmethod
    def _load_backup_index(backup_dir: str) -> dict:
        """内部加载backup索引。"""
        if not backup_dir:
            return {}
        p = os.path.join(backup_dir, 'index.json')
        if not os.path.isfile(p):
            return {}
        try:
            data = read_json(p)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _save_backup_index(backup_dir: str, index: dict) -> None:
        """内部保存backup索引。"""
        try:
            os.makedirs(backup_dir, exist_ok=True)
            write_json(os.path.join(backup_dir, 'index.json'), index, indent=2)
        except Exception as e:
            print(f"  警告: 写入文本补丁快照索引失败: {e}")

    @staticmethod
    def _rel_target(lang_root: str, game_file: str) -> str:
        """内部rel目标相关处理。"""
        try:
            return os.path.relpath(game_file, lang_root).replace('\\', '/')
        except Exception:
            return os.path.basename(game_file)

    @classmethod
    def _snapshot_before_patch(cls, backup_dir, index, changes_file, lang_root, game_file):
        """内部snapshotbeforepatch相关处理。"""
        if not backup_dir:
            return False
        rel = cls._rel_target(lang_root, game_file)
        slot = index.setdefault(changes_file, {})
        if rel in slot:
            return False
        # Multiple text layers (changes*.json / pack_lang) may touch the same
        # game file; every slot must reference the original snapshot, not a
        # later layer's intermediate state.
        for other in index.values():
            if isinstance(other, dict) and rel in other:
                slot[rel] = other[rel]
                return True
        name = hashlib.md5(rel.encode('utf-8')).hexdigest()[:16] + '.json'
        try:
            os.makedirs(backup_dir, exist_ok=True)
            shutil.copy2(game_file, os.path.join(backup_dir, name))
            slot[rel] = name
            return True
        except Exception as e:
            print(f"  警告: 备份 {game_file} 失败 (禁用后可能残留文本): {e}")
            return False

    def _restore_backups(self, kind: str, res_dir: str, lang_root: str,
                         only_changes_files=None, skip_folder=None) -> int:
        """内部restorebackups相关处理。"""
        backup_dir = self._changes_backup_dir(kind, res_dir)
        index = self._load_backup_index(backup_dir)
        if not index:
            return 0
        restored = 0
        for cf, slot in index.items():
            if only_changes_files is not None and cf not in only_changes_files:
                continue
            for rel, name in (slot or {}).items():
                top = str(rel).split('/')[0]
                if skip_folder and top == skip_folder:
                    continue
                src = os.path.join(backup_dir, str(name))
                if not os.path.isfile(src):
                    continue
                target = os.path.join(lang_root, *str(rel).split('/'))
                if not os.path.isfile(target):
                    continue
                try:
                    if os.path.getmtime(target) > os.path.getmtime(src) + 2:
                        print(f"  提示: {rel} 比快照新 (已被其他来源改写), 保持现状不还原")
                        continue
                    shutil.copy2(src, target)
                    restored += 1
                except Exception as e:
                    print(f"  警告: 还原 {target} 失败: {e}")
        return restored

    @classmethod
    def _prune_changes_backups(cls, alive) -> None:
        """内部清理changesbackups。"""
        root = cls.CHANGES_BACKUP_ROOT
        if not os.path.isdir(root):
            return
        for kind in os.listdir(root):
            kdir = os.path.join(root, kind)
            if not os.path.isdir(kdir):
                continue
            for res in os.listdir(kdir):
                if (kind, res) not in alive:
                    shutil.rmtree(os.path.join(kdir, res), ignore_errors=True)

    @classmethod
    def _gc_changes_backups(cls, lang_root: str, skip_folder=None) -> dict:
        """内部gcchangesbackups相关处理。"""
        root = cls.CHANGES_BACKUP_ROOT
        stats = {"dirs": 0, "entries": 0, "freed": 0, "kept": 0}
        if not os.path.isdir(root):
            return stats
        for kind in sorted(os.listdir(root)):
            kdir = os.path.join(root, kind)
            if not os.path.isdir(kdir):
                continue
            for res in sorted(os.listdir(kdir)):
                backup_dir = os.path.join(kdir, res)
                if not os.path.isdir(backup_dir):
                    continue
                index = cls._load_backup_index(backup_dir)
                if not index:
                    continue
                changed = False
                for changes_file in list(index.keys()):
                    slot = index.get(changes_file)
                    if not isinstance(slot, dict):
                        index.pop(changes_file, None)
                        changed = True
                        continue
                    for rel in list(slot.keys()):
                        name = slot.get(rel)
                        src = os.path.join(backup_dir, str(name))
                        target = os.path.join(lang_root, *str(rel).split('/'))
                        top = str(rel).split('/')[0]
                        dead = False
                        if skip_folder and top == skip_folder:
                            dead = True
                        elif not os.path.isfile(src):
                            dead = True
                        elif not os.path.isfile(target):
                            dead = True
                        else:
                            try:
                                if os.path.getmtime(target) > os.path.getmtime(src) + 2:
                                    dead = True
                            except OSError:
                                dead = True
                        if not dead:
                            stats["kept"] += 1
                            continue
                        try:
                            size = os.path.getsize(src)
                        except OSError:
                            size = 0
                        try:
                            os.remove(src)
                            stats["freed"] += size
                        except OSError:
                            pass
                        slot.pop(rel, None)
                        stats["entries"] += 1
                        changed = True
                    if not slot:
                        index.pop(changes_file, None)
                if changed:
                    cls._save_backup_index(backup_dir, index)
                    if not index:
                        shutil.rmtree(backup_dir, ignore_errors=True)
                        stats["dirs"] += 1
        return stats

    def _apply_changes(self):
        """内部应用changes。"""
        from functions.extension.mod.mod_utils import ModManager
        from functions.pages.tools.custom_translation_window import CHANGES_PATTERN

        lang_data_dir = os.path.join(self._game_path, 'LimbusCompany_Data', 'Lang')
        mods_off = not self._settings.get_setting('enable_mods')
        try:
            cur_folder = os.path.basename(translation_source_lib.get_game_lang_dir(self._game_path))
        except Exception:
            cur_folder = None

        apply_jobs, revert_jobs = [], []
        alive = set()
        for kind in ('addons', 'mods'):
            if not os.path.isdir(kind):
                continue
            is_mods = (kind == 'mods')
            if is_mods and mods_off:
                print("[TextPatch] 设置里关闭了 Mod 功能，跳过应用模组文本补丁")
            for res_dir in sorted(os.listdir(kind)):
                info_path = os.path.join(kind, res_dir, f"{kind[:-1]}_info.json")
                if is_mods:
                    mod_dir = os.path.join(kind, res_dir)
                    if not (os.path.isfile(os.path.join(mod_dir, "pack.json"))
                            or os.path.isfile(info_path)):
                        continue
                elif not os.path.isfile(info_path):
                    continue
                alive.add((kind, res_dir))
                try:
                    if is_mods:
                        info = ModManager.get_mod_info(res_dir)
                    else:
                        info = read_json(info_path)
                except Exception as e:
                    print(f"  警告: 解析 {info_path} 失败 ({e}), 按禁用处理")
                    info = {}
                enabled = self._resource_enabled(kind[:-1], info) and not (is_mods and mods_off)
                if not enabled:
                    pass
                    # print(f"[TextPatch] {kind}/{res_dir} 已禁用: 不应用它的文本补丁")
                (apply_jobs if enabled else revert_jobs).append((kind, res_dir))

        for kind, res_dir in revert_jobs:
            res_path = os.path.join(kind, res_dir)
            has_snapshot = bool(self._load_backup_index(self._changes_backup_dir(kind, res_dir)))
            n = self._restore_backups(kind, res_dir, lang_data_dir, skip_folder=cur_folder)
            if n:
                print(f"[TextPatch] {kind}/{res_dir} 已禁用 -> 还原它之前改过的 {n} 个文本文件")
            elif not has_snapshot and self._list_changes_files(res_path):
                print(f"[TextPatch] {kind}/{res_dir} 已禁用且没有改动快照。")

        dirs = [os.path.join(kind, res_dir) for kind, res_dir in apply_jobs]
        dirs.append('lang')
        print(f"[Debug] _apply_changes: 需要处理的目录: {dirs}")

        ModManager.load_language('', 'lang')
        # 插件也支持 extra_files/：启动游戏前统一补导一次，避免插件在
        # 设置游戏路径之前载入时漏掉。
        try:
            manager = getattr(self, '_addon_manager', None)
            if manager is not None and hasattr(manager, 'copy_all_extra_files'):
                manager.copy_all_extra_files()
        except Exception as exc:
            print(f"[Addon] 导入插件 extra_files 失败(忽略): {exc}")

        for dir_path in dirs:
            disabled_layers = set()
            layer_state_file = os.path.join(dir_path, 'changes_layers.json')
            if os.path.exists(layer_state_file):
                try:
                    st = read_json(layer_state_file)
                    for marker, v in (st.items() if isinstance(st, dict) else []):
                        if isinstance(v, dict) and v.get('disabled', False):
                            disabled_layers.add(marker)
                except Exception as e:
                    print(f"  警告: 解析 {layer_state_file} 失败: {e}")

            # 用户汉化包最后处理：插件/Mod 的补丁先写入，用户的 changes.json
            # 最后覆盖它们。用户目录内主层也排最后，保证优先级最高。
            is_user_lang = dir_path == 'lang'
            changes_files = self._list_changes_files(dir_path, primary_last=is_user_lang)
            src_label = '插件' if dir_path.startswith('addons') else ('Mod' if dir_path.startswith('mods') else '汉化')
            src_name = os.path.basename(dir_path)
            kind = ('addons' if dir_path.startswith('addons')
                    else ('mods' if dir_path.startswith('mods') else 'lang'))
            has_pack_lang = False
            if kind == 'mods':
                try:
                    from functions.extension.mod_loader import pack_lang
                    has_pack_lang = pack_lang.has_pack_lang_patches(dir_path)
                except Exception as exc:
                    print(f"  警告: 检查 {src_name} 的 pack 语言补丁失败: {exc}")
            if not changes_files and not has_pack_lang:
                continue

            backup_dir = None if kind == 'lang' else self._changes_backup_dir(kind, src_name)
            index = self._load_backup_index(backup_dir) # type: ignore
            index_dirty = False

            if kind != 'lang' and disabled_layers:
                for changes_file in changes_files:
                    m = CHANGES_PATTERN.match(changes_file)
                    marker = m.group(1)[1:] if m and m.group(1) else ""
                    if marker in disabled_layers:
                        n = self._restore_backups(kind, src_name, lang_data_dir,
                                                  only_changes_files={changes_file},
                                                  skip_folder=cur_folder)
                        if n:
                            print(f"[TextPatch] {dir_path} 的图层 {changes_file} 已禁用 -> 还原 {n} 个文本文件")

            self._progress(f"正在应用 {src_label} {src_name} 的文本补丁...", "🚀")

            # pack 皮肤 manifest 的 locale/exclusive 文本补丁与 changes*.json
            # 共用同一套快照/还原/禁用清理流程；先应用 pack 默认文本，再由
            # changes 图层覆盖。
            if has_pack_lang:
                target_folder = cur_folder or self._current_lang_folder(lang_data_dir)
                if target_folder:
                    from functions.extension.mod_loader import pack_lang
                    def _snapshot_pack_lang(game_file, _bd=backup_dir, _idx=index):
                        nonlocal index_dirty
                        if self._snapshot_before_patch(
                            _bd, _idx, pack_lang.PATCH_SOURCE_KEY, lang_data_dir, game_file
                        ):
                            index_dirty = True
                    try:
                        summary = pack_lang.apply_pack_lang(
                            dir_path,
                            os.path.join(lang_data_dir, target_folder),
                            snapshot=_snapshot_pack_lang,
                            log=print,
                        )
                        if summary.get("files"):
                            print(f"[TextPatch] Mod {src_name} 的 pack 语言补丁 -> 修改 {summary['files']} 个文本文件")
                    except Exception as exc:
                        print(f"  警告: 应用 {src_name} 的 pack 语言补丁失败: {exc}")
                else:
                    print(f"[TextPatch] 未检测到当前语言目录，跳过 {src_name} 的 pack 语言补丁")

            for changes_file in changes_files:
                m = CHANGES_PATTERN.match(changes_file)
                marker = m.group(1)[1:] if m and m.group(1) else ""
                if marker in disabled_layers:
                    print(f"  跳过禁用记录文件: {changes_file}")
                    continue

                file_path = os.path.join(dir_path, changes_file)
                try:
                    changes_data = read_json(file_path)
                except Exception as e:
                    print(f"  警告: 无法解析 {file_path}: {e}")
                    continue
                if not changes_data:
                    continue
                if not isinstance(changes_data, dict):
                    print(f"  警告: {file_path} 顶层必须是 {{\"相对路径\": 修改内容}} 对象, 实际是 {type(changes_data).__name__}, 已跳过")
                    continue
                for relative_path, file_changes in changes_data.items():
                    targets = self._resolve_change_targets(
                        lang_data_dir, relative_path, force_current=not is_user_lang)
                    if not targets:
                        print(f"  警告: 游戏目录中未找到 {relative_path} (已尝试 Lang 下全部文件夹)")
                        continue
                    if len(targets) > 1:
                        print(f"  应用补丁 {relative_path} -> {len(targets)} 个文件夹")
                    for game_file in targets:
                        try:
                            if self._snapshot_before_patch(backup_dir, index, changes_file,
                                                           lang_data_dir, game_file):
                                index_dirty = True
                            original = read_json(game_file)
                            modified = apply_changes_to_data(original, file_changes)
                            write_json(game_file, modified, indent=4)
                        except Exception as e:
                            print(f"  警告: 应用补丁 {game_file} 失败: {e}")

            if index_dirty:
                self._save_backup_index(backup_dir, index) # type: ignore

        self._prune_changes_backups(alive)

        gc = self._gc_changes_backups(lang_data_dir, skip_folder=cur_folder)
        if gc["entries"]:
            print(f"[TextPatch] 已回收 {gc['entries']} 份旧快照"
                  f"（{gc['freed'] / 1048576:.1f} MB，剩 {gc['kept']} 份可用）")
        else:
            print(f"[TextPatch] 文本改动快照: {gc['kept']} 份可用，无需回收")

    def _apply_cosmetic_features(self):
        """内部应用cosmeticfeatures。"""
        lang_path = translation_source_lib.get_game_lang_dir(self._game_path)
        lang_root = os.path.join(self._game_path, 'LimbusCompany_Data', 'Lang')

        _bubble_color = self._settings.get_setting('enable_bubble_color')
        if _bubble_color is False:
            try:
                print(f"[Cosmetic] 开启去除气泡文本颜色标签...")
                self._progress("正在去除气泡文本颜色标签...", "🚀")
                from functions.fancy.dialog_colorful import main_remove_color as remove_bubble_color
                remove_bubble_color()
            except Exception as e:
                print(f"[Cosmetic] 去除气泡文本颜色跳过: {e}")
        elif self._settings.get_setting('enable_text_gradient'):
            try:
                print(f"[Cosmetic] 开启应用对话文本渐变色...")
                self._progress("正在应用对话文本渐变色...", "🚀")
                from functions.fancy.dialog_colorful import main as handle_colorful
                handle_colorful()
            except Exception as e:
                print(f"[Cosmetic] 对话文本渐变色跳过: {e}")
        if self._settings.get_setting('enable_ego_style'):
            try:
                print(f"[Cosmetic] 开启应用 EGO 样式美化...")
                self._progress("正在应用 EGO 样式美化...", "🚀")
                from functions.fancy.EGO_colorful import main as apply_ego_style
                apply_ego_style()
            except Exception as e:
                print(f"[Cosmetic] EGO 样式跳过: {e}")

        if self._settings.get_setting('enable_skill_style'):
            try:
                print(f"[Cosmetic] 开启美化技能描述文本...")
                self._progress("正在美化技能描述文本...", "🚀")
                from functions.fancy.skill_info import total_handle
                total_handle(lang_path)
            except Exception as e:
                print(f"[Cosmetic] 技能描述美化跳过: {e}")

        if self._settings.get_setting('enable_ego_gift_style'):
            try:
                print(f"[Cosmetic] 开启美化 EGO 饰品效果...")
                self._progress("正在美化 EGO 饰品效果...", "🚀")
                from functions.fancy.skill_info import handle_EGOgift
                handle_EGOgift(lang_path)
            except Exception as e:
                print(f"[Cosmetic] EGO 饰品跳过: {e}")

        if self._settings.get_setting('enable_buff_style'):
            try:
                print(f"[Cosmetic] 开启美化 Buff 效果文本...")
                self._progress("正在美化 Buff 效果文本...", "🚀")
                from functions.fancy.skill_info import handle_buff
                handle_buff(lang_path + '/')
            except Exception as e:
                print(f"[Cosmetic] Buff 美化跳过: {e}")

        if self._settings.get_setting('enable_special_tip'):
            try:
                print(f"[Cosmetic] 开启替换战斗提示文本...")
                self._progress("正在替换战斗提示文本...", "🚀")
                from functions.fancy.hint_set import simple_replace
                simple_replace(os.path.join(lang_path, 'BattleHint.json'))
            except Exception as e:
                print(f"[Cosmetic] 战斗提示替换跳过: {e}")

        if self._settings.get_setting('enable_skill_text_gradient'):
            try:
                print(f"[Cosmetic] 开启应用技能文本渐变色...")
                self._progress("正在应用技能文本渐变色...", "🚀")
                from functions.fancy.skill_colorful import skill_color_process
                skill_color_process(lang_root + '/')
            except Exception as e:
                print(f"[Cosmetic] 技能渐变色跳过: {e}")

    def _copy_fonts(self):
        """复制内置字体，并应用插件注册的自定义字体源。"""
        from functions.web_update.translation_source import get_game_lang_dir
        from functions.web_update.zeroasso_download import _PROJECT_ROOT as _font_root
        manager = getattr(self, '_addon_manager', None)
        if manager is not None and hasattr(manager, 'extend_font_source'):
            font_source_lib.set_extend_font_source(manager.extend_font_source)
        src = os.path.join(_font_root, 'assets', 'Font')
        target = os.path.join(get_game_lang_dir(self._game_path), 'Font')
        if os.path.isdir(src):
            os.makedirs(target, exist_ok=True)
            shutil.copytree(src, target, dirs_exist_ok=True)
        else:
            print(f"[Font] assets/Font 不存在 ({src}), 跳过内置字体转移")
        applied = font_source_lib.apply_custom_font_sources(target)
        if applied:
            print(f"[Font] 已转移插件自定义字体 {applied} 份 -> {target}")

    def _create_zeroasso_config(self):
        """内部创建zeroasso配置。"""
        from functions.web_update.zeroasso_download import create_config_file
        create_config_file(self._game_path)

    @staticmethod
    def _original_uid_copy(folder: str):
        """内部originaluidcopy相关处理。"""
        root = 'lang'
        candidates = [os.path.join(root, str(folder or ''), 'UserInfo_Friends.json')]
        try:
            for name in sorted(os.listdir(root)):
                path = os.path.join(root, name, 'UserInfo_Friends.json')
                if path not in candidates:
                    candidates.append(path)
        except OSError:
            pass
        for path in candidates:
            if not os.path.isfile(path):
                continue
            try:
                data = read_json(path)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            for item in data.get('dataList', []) or []:
                if isinstance(item, dict) and item.get('id') == 'Uid_Copy':
                    return str(item.get('content') or '')
        return None

    def _set_user_name(self):
        """内部设置用户名称。"""
        from functions.web_update.translation_source import get_game_lang_dir
        lang_dir = get_game_lang_dir(self._game_path)
        file_path = os.path.join(lang_dir, 'UserInfo_Friends.json')
        if not os.path.exists(file_path):
            print("未找到 UserInfo_Friends.json, 跳过用户名设置")
            return

        enabled = self._settings.get_setting('enable_show_user_name')
        enabled = True if enabled is None else bool(enabled)
        name = str(self._settings.get_setting('user_name') or '').strip()
        restore = not enabled or not name
        wanted = self._original_uid_copy(os.path.basename(lang_dir)) if restore else name
        if wanted is None:
            print("[SetUserName] 需要还原原文, 但读不到汉化包里的 UserInfo_Friends.json → 保持现状")
            return

        data = read_json(file_path)
        if not isinstance(data, dict):
            print("[SetUserName] UserInfo_Friends.json 结构异常, 跳过")
            return
        target = None
        for item in data.get('dataList', []) or []:
            if isinstance(item, dict) and item.get('id') == 'Uid_Copy':
                target = item
                break
        if target is None:
            print("[SetUserName] UserInfo_Friends.json 里没有 Uid_Copy, 跳过")
            return
        if str(target.get('content') or '') == wanted:
            print(f"[SetUserName] 无需改动（{'显示用户名' if not restore else '已关闭/昵称为空'}）")
            return
        target['content'] = wanted
        write_json(file_path, data, indent=4)
        print(f"[SetUserName] Uid_Copy 已{'还原为原文' if restore else '写入昵称'}: {wanted}")

    def _fire_addon_events(self):
        """内部fire插件events相关处理。"""
        if not self._addon_manager:
            return
        owners = getattr(self._addon_manager, 'gamestart_owners', {}) or {}
        funcs = list(self._addon_manager.gamestart_funcs)
        total = len(funcs)
        if not total:
            return
        for i, f in enumerate(funcs):
            owner = owners.get(id(f), '未知')
            self._progress(f"正在运行 {owner} 插件启动注入函数 ({i + 1}/{total})...", "🚀")
            try:
                f()
            except Exception as e:
                print(f"执行游戏启动回调失败: {e}")

    def _launch_game_process(self):
        """内部启动游戏进程；启动失败返回 False，成功返回 True。"""
        from functions.base.game.load_mod import launch_game_process
        if launch_game_process() is False:
            return False
        self._start_achievement_hook()
        return True

    def _start_achievement_hook(self):
        """内部启动成就钩子。"""
        try:
            import subprocess

            achievement_on = True
            try:
                achievement_on = self._settings.get_setting(
                    "enable_achievement_hook") is not False
            except Exception:
                pass
            if achievement_on:
                print("[AchMonitor] 准许挂起成就观测进程...")
            else:
                print("[Achievement] 成就观测已关闭。")

            from functions.base.game.game_log import game_log_path as _game_log_path
            game_log_path = _game_log_path()

            try:
                from functions.base.common.path_utils import get_app_root
                project_root = get_app_root()
            except Exception:  # noqa: BLE001
                project_root = os.path.dirname(os.path.dirname(os.path.dirname(
                    os.path.dirname(os.path.abspath(__file__))
                )))
            main_script = os.path.join(project_root, "main.py")
            logs_dir = os.path.join(project_root, "logs")
            hook_log_path = os.path.join(logs_dir, "achievement_hook.log")

            os.makedirs(logs_dir, exist_ok=True)

            cache_dir = os.path.join(project_root, "cache", "achievement")
            os.makedirs(cache_dir, exist_ok=True)
            pid_file = os.path.join(cache_dir, "hook.pid")
            self._kill_stale_hook_child(pid_file)

            with open(hook_log_path, 'wb') as f:
                f.write(b"\xef\xbb\xbf")

            for stale_name in ("achievement_hook_child.log", "battle_watch.log"):
                stale = os.path.join(logs_dir, stale_name)
                try:
                    if os.path.isfile(stale):
                        os.remove(stale)
                        print(f"[Achievement] 已删除合并前的旧日志: {stale_name}")
                except OSError:
                    pass

            if achievement_on:
                cmd = [
                    sys.executable,
                    main_script,
                    "--achievement-hook",
                    "--log", game_log_path,
                    "--output", hook_log_path,
                ]
            else:
                # 成就观测关掉了，但 WarpHook 注入不能跟着停：插件自己的
                # Service 不一定存在，没人注入宿主，warp 能力就全部空转。
                cmd = [
                    sys.executable,
                    main_script,
                    "--achievement-keepalive",
                ]
            child_env = dict(os.environ)
            child_env["FAUST_ACH_TRUNCATED"] = "1"
            child_env["FAUST_NO_FILE_LOG"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8"
            child_env["PYTHONUTF8"] = "1"
            child_env["PYTHONUNBUFFERED"] = "1"
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=project_root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=child_env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=0x08000000 | 0x00004000,
                )
            except OSError as exc:
                print(f"[Hook] WarpHook 子进程: {exc}")
                return
            self._pump_hook_child_log(proc, hook_log_path)
            print(f"[Hook] WarpHook 子进程已拉起 (pid={proc.pid})")
            self._watch_hook_child(proc, hook_log_path)
        except Exception as e:
            print(f"[Hook] WarpHook 子进程拉起失败: {e}")
            traceback.print_exc()

    def _pump_hook_child_log(self, proc, hook_log_path: str) -> None:
        """内部pump钩子child日志相关处理。"""
        import re as _re
        import threading as _threading

        from functions.achievement import log_sink

        dll_raw_re = _re.compile(r"^\d{2}:\d{2}:\d{2}\.\d{3}\s+DLL\b")

        def worker() -> None:
            """工作线程相关处理。"""
            try:
                fh = open(hook_log_path, "a", encoding="utf-8", errors="replace",
                          buffering=1)
            except OSError as exc:
                print(f"[Achievement] 无法打开成就日志 {hook_log_path}: {exc}")
                return
            try:
                stream = proc.stdout
                if stream is None:
                    return
                for raw in stream:
                    line = raw.rstrip("\r\n")
                    if not line.strip():
                        fh.write("\n")
                        continue
                    if dll_raw_re.match(line):
                        continue
                    fh.write(log_sink.format_line(line, area="AchLog") + "\n")
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    fh.close()
                except OSError:
                    pass

        _threading.Thread(target=worker, name="faust-ach-log", daemon=True).start()

    def _watch_hook_child(self, proc, hook_log_path: str) -> None:

        """内部监听钩子child相关处理。"""
        def worker() -> None:
            """工作线程相关处理。"""
            import threading  # noqa: F401  （保持方法自足；主进程已导入也一样）
            deadline = time.time() + 20
            while time.time() < deadline and proc.poll() is None:
                time.sleep(1.0)
            try:
                size = os.path.getsize(hook_log_path)
            except OSError:
                size = -1
            code = proc.poll()
            if code is not None:
                print(f"[Achievement] 成就监测子进程已退出（exit={code}）")
                return
            if size <= 3:
                print("[Achievement] 成就监测子进程无输出，怀疑卡死。")

        try:
            import threading
            threading.Thread(target=worker, name="hook-child-watch", daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            print(f"[Achievement] 子进程健康检查线程启动失败: {exc}")

    @staticmethod
    def _kill_stale_hook_child(pid_file: str, wait_seconds: float = 0.0) -> bool:
        """清理 pid 文件指向的成就监测 / WarpHook 保活子进程。

        为避免 PID 复用误杀：先核对映像是否为本启动器使用的 Python，再比较
        进程创建时间与 pid 文件 mtime（文件写出后新创建的进程说明 PID 已被
        复用），并在仍持有句柄时结束进程。失效的 pid 文件一律删除。

        Args:
            pid_file: ``cache/achievement/hook.pid`` 路径。
            wait_seconds: 大于 0 时先等该进程自行退出这么多秒，再强制结束。

        Returns:
            bool: 是否真的强制结束了一个仍在运行的旧子进程。
        """
        import ctypes
        from ctypes import wintypes

        def _drop_file(expected: str | None = None) -> None:
            try:
                if expected is not None:
                    with open(pid_file, "r", encoding="utf-8") as fh:
                        if fh.read().strip() != expected:
                            return
                os.remove(pid_file)
            except OSError:
                pass

        try:
            with open(pid_file, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError:
            return False
        if not raw:
            _drop_file()
            return False
        try:
            pid = int(raw)
        except ValueError:
            _drop_file()
            return False
        if pid <= 0:
            _drop_file()
            return False
        if pid == os.getpid():
            return False
        if pid == os.getppid():
            _drop_file(str(pid))
            return False
        try:
            pid_mtime = os.path.getmtime(pid_file)
        except OSError:
            pid_mtime = None

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, pid)
        if not handle:
            if ctypes.get_last_error() != 5:  # 非 ACCESS_DENIED 说明进程已不存在
                _drop_file(str(pid))
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf,
                                                       ctypes.byref(size)):
                _drop_file(str(pid))
                return False
            image = buf.value
            age = _process_age_seconds(kernel32, handle)
            if age is not None and pid_mtime is not None:
                created = time.time() - age
                if created > pid_mtime + 10.0:
                    print(f"[Achievement] PID 文件记录的 {pid} 已被其他进程复用，丢弃旧文件")
                    _drop_file(str(pid))
                    return False
            if not _is_own_interpreter_image(image):
                print(f"[Achievement] 丢弃失效 PID 文件：PID {pid} 不是本启动器的 Python 进程")
                _drop_file(str(pid))
                return False
            if wait_seconds > 0:
                rc = kernel32.WaitForSingleObject(
                    handle, max(1, int(float(wait_seconds) * 1000)))
                if rc == 0:
                    _drop_file(str(pid))
                    return False
            elif age is not None and age < STALE_HOOK_MIN_AGE:
                print(f"[Achievement] 残留成就监测子进程（PID {pid}）运行了 {age:.0f}s。")
                return False
            ok = bool(kernel32.TerminateProcess(handle, 1))
            kernel32.WaitForSingleObject(handle, 2000)
        finally:
            kernel32.CloseHandle(handle)
        _drop_file(str(pid))
        if ok:
            print(f"[Achievement] 已结束残留成就监测子进程（PID {pid}）")
        return ok

    @staticmethod
    def cleanup_stale_hook_child(wait_seconds: float = 0.0) -> bool:
        """按启动器根目录定位 pid 文件并清理残留子进程（启动前/游戏退出兜底）。

        Args:
            wait_seconds: 大于 0 时先等子进程自行退出这么多秒，再强制结束。

        Returns:
            bool: 是否强制结束了一个仍在运行的残留子进程。
        """
        try:
            from functions.base.common.path_utils import get_app_root
            root = get_app_root()
        except Exception:  # noqa: BLE001
            root = os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))))
        pid_file = os.path.join(root, "cache", "achievement", "hook.pid")
        return GameLauncher._kill_stale_hook_child(pid_file,
                                                   wait_seconds=wait_seconds)

    @staticmethod
    def _forget_pid_file(pid_file: str) -> None:
        """内部忘记pid文件。"""
        try:
            os.remove(pid_file)
        except OSError:
            pass
