"""Mod（资源包）的加载与卸载核心实现。

本模块负责把「启动器 mods 目录里的 Mod 包」投放成「游戏真正读取的资源」，
以及反过来把投放出去的东西清理干净。理解下面两个目录，才能看懂本文件：

1. **Mod 源目录**（启动器目录）：`<启动器根目录>/mods/<Mod名>/`
   - `mod_info.json`：Mod 元信息，关键字段有 `file_names`（要投放的包）与
     `settings.enable`（是否启用）；
   - `Installer.bat` / `Uninstaller.bat`：可选的安装/卸载脚本；
   - `extra_files/`：可选的本地化文本，会被复制进游戏 `lang/` 目录；
   - 以及 Mod 自带的资源文件（`.bank` / `.carra2` 等）。

2. **投放目录**（单文件 Mod 目录）：`%APPDATA%/LimbusCompanyMods`
   由 :func:`get_mod_root_dir` 给出。投放时会做**重命名**，统一加上
   `{Mod名}_` 前缀，避免不同 Mod 的同名资源互相覆盖：
   - `<Mod名>_<文件名>`：原样复制的资源；
   - `.bank` 额外生成一份同名的 `.rebank` 差分包；差分包是否还能复用，
     由清单条目里的 `built_from`（构建时源 bank 的指纹）判断，源 bank 没变
     且差分仍在就跳过复制与重建；
   - 目录里的 `launcher_manifest.json` 记录「上一轮投放了哪些文件」以及每个
     `.rebank` 的来源与构建版本，下一轮据此找出不再被任何 Mod 引用的陈旧
     文件并直接删除。

本模块的关键约束：**所有清理动作都必须按 `{Mod名}_` 前缀严格匹配**，否则会
误删别的 Mod 的包。:func:`_target_belongs_to` 就是这条规则的唯一实现。

历史说明：早期版本用「给同名 bank 追加数字序号」的方式避免覆盖，现在投放名
已统一带 `{Mod名}_` 前缀，同名冲突由前缀解决，序号方案已整体移除。
"""

import os
import json
import hashlib
import datetime
import shutil
from typing import List, Dict, Any
from functions.base.config.settings_manager import SettingsManager
from functions.base.common.path_utils import get_mod_root_dir
from functions.web_update.translation_source import get_translation_dir_name as _translation_dir_name
from subprocess import run, CREATE_NO_WINDOW
from functions.base.common.json_io import read_json
from functions.base.common.asset_info import clean_asset_info_files


def _decode_output(data):
    """把子进程输出解码成字符串。

    Windows 控制台的编码并不统一：中文系统上批处理脚本输出通常是 GBK，
    而程序自己打印的可能是 UTF-8。这里依次尝试 UTF-8、GBK，全都失败时
    用 UTF-8 + `errors="replace"` 兜底，保证日志不会因为一个坏字节而中断。

    Args:
        data: `subprocess` 拿到的原始字节（可能为 None 或空字节串）。

    Returns:
        解码后的文本；输入为空时返回空字符串。
    """
    if not data:
        return ''
    for enc in ('utf-8', 'gbk'):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode('utf-8', errors='replace')


# 投放目录里的清单文件名：唯一记录投放文件、来源与指纹的状态文件
MANIFEST_NAME = "launcher_manifest.json"
# 清单结构版本：顶层文件名 -> 条目，另含 __meta__ / __loader__ 两个保留键
MANIFEST_VERSION = 2
META_KEY = "__meta__"
LOADER_KEY = "__loader__"
# loader 的实时运行状态（阶段进度 / 线程状态），与投放清单分开存放
LOADER_STATE_NAME = "loader_state.json"
# 旧版分散状态文件：内容不迁移，但每次加载都兜底删除，避免残留干扰
LEGACY_STATE_FILES = ("single_mods.json", "loader_progress.txt", "loader_threads.txt")
# 旧版「隔离备份」目录名：机制已移除，仅用于清理历史残留
_ORPHAN_DIR_NAME = "_orphan"
# 旧版差分包版本标记的后缀：`<xxx>.rebank.src`，仅为兼容读取，不再写入
STAMP_SUFFIX = ".src"


def _is_reserved(name: str) -> bool:
    """判断清单键是否为保留键（不是投放文件）。

    Args:
        name: 清单顶层的键名。

    Returns:
        `__meta__` / `__loader__` 返回 True。
    """
    return name in (META_KEY, LOADER_KEY)


def _manifest_path(mod_root: str) -> str:
    """返回投放目录下清单文件的完整路径。

    Args:
        mod_root: 投放目录（`%APPDATA%/LimbusCompanyMods`）。

    Returns:
        清单文件路径，如 `.../LimbusCompanyMods/launcher_manifest.json`。
    """
    return os.path.join(mod_root, MANIFEST_NAME)


def _purge_legacy_state_files(mod_root: str) -> None:
    """兜底删除旧版的分散状态文件。

    旧版把单文件记录、进度、线程状态分别写在三个文件里，新格式已统一进
    `launcher_manifest.json` 与 `loader_state.json`。这里只删除、不读取、
    不迁移内容，避免旧文件被误当成有效状态。

    Args:
        mod_root: 投放目录。
    """
    for name in LEGACY_STATE_FILES:
        path = os.path.join(mod_root, name)
        if os.path.isfile(path):
            _remove_quietly(path, "旧状态文件")


def _read_manifest(mod_root: str) -> Dict[str, Any]:
    """读取投放清单。

    清单只是「上一轮状态的缓存」，不是权威数据：文件缺失、内容损坏、不是
    字典时都返回空字典，让调用方按「第一次运行」处理，绝不能因此中断加载。

    Args:
        mod_root: 投放目录。

    Returns:
        清单内容字典；读取失败时返回 `{}`。
    """
    try:
        with open(_manifest_path(mod_root), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_manifest(mod_root: str, entries: Dict[str, Dict[str, Any]],
                    loader: Dict[str, Any] | None = None) -> None:
    """写入统一投放清单（先写临时文件再原子替换）。

    顶层就是「文件名 -> 条目」的字典，另加 `__meta__`（版本/写入时间）和
    可选的 `__loader__`（loader 上次应用状态）。用 `os.replace` 而不是直接
    覆盖，避免写到一半崩溃留下半截 JSON。

    Args:
        mod_root: 投放目录。
        entries: 文件名到条目字典的映射；每个条目含 `kind`（`package` /
            `manual`）、`source`（来源 Mod 名或 None）、`origin`（源文件名）、
            `derived`（`rebank` / None）与 `fingerprint`；`.rebank` 条目还含
            `built_from`（构建时源 bank 指纹）与 `result`（`rebank` / `same`）。
        loader: loader 已应用状态；None 表示清除该状态，强制下次重新应用。
    """
    tmp = _manifest_path(mod_root) + ".tmp"
    try:
        payload = {name: info for name, info in entries.items()
                   if not _is_reserved(name)}
        payload[META_KEY] = {
            "version": MANIFEST_VERSION,
            "written": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        if loader is not None:
            payload[LOADER_KEY] = loader
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _manifest_path(mod_root))
    except OSError as e:
        print(f"写入 mod 清单失败: {e}", flush=True)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _read_stamp(path: str) -> str:
    """读取旧版差分包版本标记（源 bank 的 MD5）。

    仅用于把旧版 `.rebank.src` 迁移成清单里的 `built_from`，新版本不再写入。

    Args:
        path: 标记文件路径，形如 `<xxx>.rebank.src`。

    Returns:
        文件内容（已 strip）；文件不存在或读不出来时返回空字符串，
        调用方会把它当成「标记不匹配」，从而重建差分。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _purge_rebank_stamps(target_dir: str) -> None:
    """删除投放目录里遗留的旧版 `.rebank.src` 版本标记。

    新版本把「源 bank 版本」记录在清单条目的 `built_from` 里，不再需要这些
    独立标记文件。迁移逻辑会先尝试读取并转换它们，剩下的在这里统一清掉。

    Args:
        target_dir: 投放目录。
    """
    for name in _listdir_safe(target_dir):
        if name.lower().endswith(".rebank" + STAMP_SUFFIX):
            _remove_quietly(os.path.join(target_dir, name), "旧版本标记")


def _prune_converted_bank_entries(entries: Dict[str, Dict[str, Any]],
                                  target_dir: str) -> None:
    """移除“已经被 loader 转成 `.rebank` 并删除”的 `.bank` 条目。

    loader 转换成功后会删掉投放目录里的 `.bank`，清单不应该继续登记一个
    不存在的文件。只有对应差分已成功构建（`built_from` 与源指纹一致）时才
    移除，避免把“复制失败、文件丢失”误当成正常转换。

    Args:
        entries: 清单条目字典，会被原地修改。
        target_dir: 投放目录。
    """
    for name in list(entries):
        info = entries[name]
        if (info.get("kind") == "manual" or info.get("derived")
                or not name.lower().endswith(".bank")):
            continue
        if os.path.isfile(os.path.join(target_dir, name)):
            continue
        rebank = entries.get(os.path.splitext(name)[0] + ".rebank") or {}
        if (rebank.get("result") in ("rebank", "same")
                and rebank.get("built_from") == info.get("fingerprint")):
            del entries[name]


def _remove_quietly(path: str, label: str = "文件") -> None:
    """删除一个文件，失败只打日志、不抛异常。

    卸载路径上个别文件删不掉（被游戏或杀软占用）不应中断整个卸载流程，
    所以这里吞掉 `OSError`。

    Args:
        path: 要删除的文件路径。
        label: 日志里用来称呼它的中文名，如「旧差分」「版本标记」。
    """
    try:
        if os.path.isfile(path):
            os.remove(path)
            print(f"删除{label}: {path}", flush=True)
    except OSError as e:
        print(f"删除{label} {path} 失败: {e}", flush=True)


def _listdir_safe(path: str) -> List[str]:
    """安全地列目录：目录不存在或没有权限时返回空列表。

    Args:
        path: 目录路径。

    Returns:
        目录下的条目名列表；出错时返回 `[]`（不抛异常）。
    """
    try:
        return os.listdir(path)
    except OSError:
        return []


def _target_belongs_to(target_name: str, prefix: str) -> bool:
    """判断投放目录里的某个文件是否属于指定 Mod。

    投放文件名规则是 `{Mod名}_{文件名}`，不同 Mod 的同名资源靠前缀天然区分，
    不再需要给 bank 追加序号。判定时先剥掉 `.src` 版本标记后缀，再取扩展名
    之前的主干，要求它与 `prefix`（`{Mod名}_{文件名主干}`）**完全相等**。

    这里刻意不用 `startswith` 做宽松匹配：Mod 名本身可能带下划线，宽松匹配会
    把 `A_B` 的包误判成属于 `A`，进而误删。

    Args:
        target_name: 投放目录里的文件名（可能带 `.src` / `.rebank` 等后缀）。
        prefix: 期望的前缀，形如 `{Mod名}_{文件名主干}`。

    Returns:
        属于该 Mod 时返回 True。

    Examples:
        >>> _target_belongs_to("Shadow_1.rebank.src", "Shadow_1")
        True
        >>> _target_belongs_to("Shadow_2.bank", "Shadow_1")
        False
    """
    name = target_name
    # `.src` 是版本标记，判断归属时先剥掉，否则扩展名解析会出错
    if name.lower().endswith(STAMP_SUFFIX):
        name = name[:-len(STAMP_SUFFIX)]
    stem = os.path.splitext(name)[0]
    return stem == prefix


def _deploy_names(mod_name: str, file_names) -> set:
    """列出某个 Mod 会投放到投放目录的全部文件名（与 load_all_mods 的命名一致）。

    `.bank` 还会派生一个 `.rebank` 差分包，这里一并列出。旧版 `.rebank.src`
    标记已废弃，只在卸载时按前缀顺带清理，不再视为本轮投放文件。

    Args:
        mod_name: Mod 目录名（投放前缀）。
        file_names: `mod_info.json` 里的 `file_names` 列表。

    Returns:
        该 Mod 会产生的投放文件名集合。
    """
    names = set()
    for file_name in file_names or []:
        if not isinstance(file_name, str) or not file_name:
            continue
        names.add(f"{mod_name}_{file_name}")
        if file_name.lower().endswith('.bank'):
            rebank = f"{mod_name}_{os.path.splitext(file_name)[0]}.rebank"
            names.add(rebank)
    return names


def _remove_stale_packages(target_dir: str, stale_names: List[str]) -> None:
    """把不再被任何 Mod 引用的陈旧包直接删除。

    旧版会把它们移到 `_orphan/` 目录作「隔离备份」，该机制已整体移除：
    禁用中的 Mod 本来就会走 :meth:`unload_mod` 删包，再把残留挪个地方存着
    只是攒垃圾；真需要找回源文件应该去 `mods\\<Mod名>\\` 里找。
    旧版本遗留的 `_orphan` 目录（连同里面的包）会在本轮一并清掉。

    以下文件会被跳过（它们不是 Mod 投放的包）：
    - `*.orig` / `*.disabled`：备份与手动禁用的文件；
    - `launcher_manifest.json`：清单本身；
    - `log.txt`：日志。

    Args:
        target_dir: 投放目录。
        stale_names: 需要删除的文件名列表（来自旧清单与本轮投放结果的差集）。
    """
    removed = []
    for name in stale_names:
        path = os.path.join(target_dir, name)
        if not os.path.isfile(path):
            continue
        if name.lower().endswith((".orig", ".disabled")) or name in (
                MANIFEST_NAME, LOADER_STATE_NAME, "log.txt"):
            continue
        try:
            os.remove(path)
            removed.append(name)
        except OSError as e:
            print(f"删除残留文件 {name} 失败: {e}", flush=True)
    if removed:
        print(f"已删除 {len(removed)} 个不再使用的附属文件: {', '.join(removed)}", flush=True)
    legacy_orphan = os.path.join(target_dir, _ORPHAN_DIR_NAME)
    if os.path.isdir(legacy_orphan):
        try:
            shutil.rmtree(legacy_orphan)
            print(f"已清理旧版本遗留的 {_ORPHAN_DIR_NAME} 备份目录", flush=True)
        except OSError as e:
            print(f"清理 {_ORPHAN_DIR_NAME} 目录失败: {e}", flush=True)


def _run_mod_bat(mod_path, bat_name, mod_name, timeout=None):
    """在 Mod 目录里执行它的 `.bat` 脚本（Install / Uninstall）。

    Mod 作者常用批处理做「拷贝资源」之类的自定义安装步骤，启动器必须支持。
    实现上有几个刻意的处理：

    1. 读取脚本内容后**删掉所有 `pause`**，写到临时文件 `_no_pause_<原名>`
       再执行 —— 否则批处理会卡在「请按任意键继续」把启动器一起挂住；
    2. `CREATE_NO_WINDOW` 避免弹出黑色控制台窗口；
    3. 捕获 stdout/stderr 并按 GBK/UTF-8 解码后打日志，方便排查 Mod 脚本报错；
    4. 无论成功失败都删掉临时脚本。

    Args:
        mod_path: Mod 目录（脚本所在目录，同时作为工作目录）。
        bat_name: 脚本文件名，如 `Installer.bat` / `Uninstaller.bat`。
        mod_name: Mod 名，仅用于日志前缀。
        timeout: 超时秒数；超时会抛 `TimeoutExpired`，由调用方决定如何处理。
    """
    try:
        abs_path = os.path.abspath(mod_path)
        bat_file = os.path.join(abs_path, bat_name)
        if not os.path.isfile(bat_file):
            print(f"[{mod_name}] 未找到 {bat_file}, 跳过", flush=True)
            return
        print(f"[{mod_name}] 运行 {bat_name} (cwd={abs_path})", flush=True)
        tmp_bat = os.path.join(abs_path, '_no_pause_' + bat_name)
        try:
            with open(bat_file, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read()
            # 去掉 pause（含其后同行内容），否则脚本会等人按键而卡死
            import re as _re
            content = _re.sub(r'\bpause\b[^\r\n]*', '', content, flags=_re.IGNORECASE)
            with open(tmp_bat, 'w', encoding='utf-8', errors='replace') as f:
                f.write(content)
            result = run(
                [tmp_bat],
                shell=True, creationflags=CREATE_NO_WINDOW,
                cwd=abs_path,
                capture_output=True,
                timeout=timeout,
            )
        finally:
            # 临时脚本必须清理，即使执行时抛了超时异常
            try:
                os.remove(tmp_bat)
            except Exception:
                pass
        for line in _decode_output(result.stdout).splitlines():
            if line.strip():
                print(f"[{mod_name} {bat_name}] {line}", flush=True)
        for line in _decode_output(result.stderr).splitlines():
            if line.strip():
                print(f"[{mod_name} {bat_name} stderr] {line}", flush=True)
    except Exception as e:
        print(f"执行 {mod_name} {bat_name} 失败: {e}", flush=True)


BAT_STATE_NAME = ".launcher_bat_state.json"


def _bat_cache_root() -> str:
    """Limbus 的 Unity 资源缓存目录，与 Installer.bat 的 `%localappdata%\\..\\LocalLow` 一致。"""
    base = os.getenv("LOCALAPPDATA") or ""
    return os.path.normpath(os.path.join(base, "..", "LocalLow", "Unity", "ProjectMoon_LimbusCompany"))


def _bat_source_files(mod_path: str, folder: str) -> Dict[str, int]:
    """列出 `Assets/<folder>` 下的文件及大小。

    Args:
        mod_path: Mod 目录。
        folder: `Installation` 或 `Uninstallation`。

    Returns:
        `{相对路径(用 / 分隔): 文件大小}`；目录不存在时返回空字典。
    """
    root = os.path.join(mod_path, "Assets", folder)
    files: Dict[str, int] = {}
    if not os.path.isdir(root):
        return files
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            files[rel] = os.path.getsize(full)
    return files


def _bat_fingerprint(mod_path: str) -> str:
    """Mod 的 bat 与资源清单指纹；任一变化即视为「Mod 内容已更新」。"""
    digest = hashlib.sha1()
    for name in ("Installer.bat", "Uninstaller.bat"):
        path = os.path.join(mod_path, name)
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                digest.update(fh.read())
    for folder in ("Installation", "Uninstallation"):
        for rel, size in sorted(_bat_source_files(mod_path, folder).items()):
            digest.update(f"{folder}/{rel}:{size}\n".encode("utf-8"))
    return digest.hexdigest()


def _stat_key(path: str):
    """文件的 `[大小, 修改时间]`，不存在时返回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _bat_targets(mod_path: str) -> Dict[str, list]:
    """Installation 落到缓存里的文件状态：`{相对路径: [大小, 修改时间]}`。"""
    root = _bat_cache_root()
    targets = {}
    for rel in _bat_source_files(mod_path, "Installation"):
        key = _stat_key(os.path.join(root, *rel.split("/")))
        if key is not None:
            targets[rel] = key
    return targets


def _targets_intact(state: Dict[str, Any]) -> bool:
    """记录中的每个缓存文件是否仍与安装时一致（被游戏/他人改写则返回 False）。"""
    targets = state.get("targets") or {}
    if not targets:
        return False
    root = _bat_cache_root()
    for rel, key in targets.items():
        if _stat_key(os.path.join(root, *rel.split("/"))) != key:
            return False
    return True


def _read_bat_state(mod_path: str):
    """读取 Mod 目录里的 bat 安装记录；没有记录（老版本安装或从未安装）时返回 None。"""
    try:
        with open(os.path.join(mod_path, BAT_STATE_NAME), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_bat_state(mod_path: str, state: Dict[str, Any]) -> None:
    """原子写入 Mod 目录里的 bat 安装记录。"""
    path = os.path.join(mod_path, BAT_STATE_NAME)
    tmp = path + ".tmp"
    try:
        payload = dict(state)
        payload["written"] = datetime.datetime.now().isoformat(timespec="seconds")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        print(f"写入 bat 安装记录失败 {path}: {e}", flush=True)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _invalidate_loader_manifest() -> None:
    """清除清单里的 loader 已应用状态，强制它走完整加载流程。

    loader 在 no_clean 模式下只要 `__loader__` 记录的文件表未变就跳过补丁；
    bat 改动了同一份缓存后，这个假设已经不成立，必须让它重新应用。
    """
    root = get_mod_root_dir(create=False)
    if not os.path.isfile(_manifest_path(root)):
        return
    data = _read_manifest(root)
    entries = {name: info for name, info in data.items()
               if not _is_reserved(name) and isinstance(info, dict)}
    _write_manifest(root, entries, loader=None)


class ModManager:
    """Mod 的加载器 / 卸载器。

    职责边界：
    - **加载**（:meth:`load_all_mods`）：把 `mods/<Mod名>/` 里登记的资源复制到
      投放目录 `%APPDATA%/LimbusCompanyMods`，按需生成 `.rebank` 差分包，复制
      语言文件，并维护清单、清理陈旧包；
    - **卸载**（:meth:`unload_mod` / :meth:`unload_all_mods`）：删除投放目录里
      属于该 Mod 的包及其 `.rebank` / `.src` 附属文件，必要时先跑
      `Uninstaller.bat`。

    注意：这里的「卸载」只清理**投放目录**里的副本，不动 Mod 源目录，也
    不还原游戏本体资源；要还原游戏本体被改写的资源请用
    `functions.base.game.mod_force_uninstall`（强卸载）。

    Attributes:
        mod_dir: Mod 源目录名，相对于启动器根目录（即 `mods`）。
    """

    # Mod 源目录（启动器根目录下的 mods/），相对路径依赖进程工作目录为启动器根
    mod_dir = 'mods'

    def __init__(self):
        # 目前无需实例状态：目录与设置都实时从环境/配置文件读取
        """初始化对象状态。"""
        pass

    def get_mod_directory(self) -> str:
        """返回投放目录（单文件 Mod 目录）的绝对路径。

        即 `%APPDATA%/LimbusCompanyMods`，由
        :func:`functions.base.common.path_utils.get_mod_root_dir` 负责创建与
        返回。所有「复制出去的包」都放在这里，游戏侧的 mod loader 从这里读取。

        Returns:
            投放目录的绝对路径字符串。
        """
        return get_mod_root_dir()

    @staticmethod
    def get_mod_info(mod_name: str) -> Dict[str, Any]:
        """读取指定 Mod 的 `mod_info.json`。

        Args:
            mod_name: Mod 目录名（不是 `mod_info.json` 里显示的展示名）。

        Returns:
            解析后的字典，常见字段：`name`、`version`、`author`、
            `description`、`file_names`、`settings`、`icon`。

        Raises:
            FileNotFoundError: Mod 目录或 `mod_info.json` 不存在。
        """
        mod_info_path = os.path.join(
            'mods', 
            mod_name, 
            'mod_info.json'
        )
        
        if not os.path.exists(mod_info_path):
            raise FileNotFoundError(f"Mod信息文件不存在: {mod_info_path}")
        
        return read_json(mod_info_path)
    
    @staticmethod
    def get_mod_path() -> List[str]:
        """列出所有「结构完整」的 Mod 目录路径。

        判定标准：`mods/` 下的子目录，且其中存在 `mod_info.json`。没有
        `mod_info.json` 的目录（比如用户随手放的文件夹）会被忽略。

        Returns:
            形如 `['mods/A', 'mods/B']` 的相对路径列表。
        """
        mods_dir = 'mods'
        mod_paths = []
        
        for mod_name in _listdir_safe(mods_dir):
            mod_path = os.path.join(mods_dir, mod_name)
            
            if os.path.isdir(mod_path) and os.path.exists(os.path.join(mod_path, 'mod_info.json')):
                mod_paths.append(mod_path)

        return mod_paths
    
    def load_all_mods(self) -> List[str]:
        """加载所有启用中的 Mod（启动器启动流程的核心步骤）。

        完整流程：

        1. 读旧清单，按统一字典算出本轮应存在的文件条目 `new_entries`；
        2. 遍历每个 Mod 目录：
           - 若 `settings.enable` 为真且存在 `Installer.bat`，先执行安装脚本；
           - 若为启用状态，把 `file_names` 里的文件复制到投放目录，统一加
             `{Mod名}_` 前缀；`.bank` 额外生成 `.rebank` 差分包，并在清单条目
             里用 `built_from` 记录构建时的源 bank 指纹（源没变且差分仍在
             则跳过重建）；
           - 复制该 Mod 的语言文件（:meth:`load_language`）；
           - 若为禁用状态，调用 :meth:`unload_mod` 清掉它投放的包；
        3. 用「旧清单 - 本轮包名 - 仍存在的 Mod 前缀」求出陈旧包并直接删除
           （见 :func:`_remove_stale_packages`，顺带清理旧版遗留的 `_orphan/`），最后写回新清单。

        单个 Mod 出错只打日志并继续处理下一个，保证一个坏 Mod 不会让整个
        启动流程失败。

        Returns:
            本轮成功加载的 Mod 名列表。
        """
        loaded_mods = []

        manifest_root = self.get_mod_directory()
        _purge_legacy_state_files(manifest_root)
        old_manifest = _read_manifest(manifest_root)
        old_entries = {name: info for name, info in old_manifest.items()
                       if not _is_reserved(name) and isinstance(info, dict)}
        new_entries: Dict[str, Dict[str, Any]] = {}

        all_mod_paths = self.get_mod_path()
        if not all_mod_paths:
            print("mods 目录下没有可处理的 mod, 清理残留投放与孤儿资源")
            try:
                stale = []
                kept = {}
                for name, info in old_entries.items():
                    if info.get("kind") == "manual":
                        if info.get("derived"):
                            kept[name] = info
                            continue
                        path = os.path.join(manifest_root, name)
                        if os.path.isfile(path):
                            entry = dict(info)
                            entry["fingerprint"] = _stat_key(path)
                            kept[name] = entry
                        continue
                    stale.append(name)
                if stale:
                    _remove_stale_packages(manifest_root, stale)
                _purge_rebank_stamps(manifest_root)
                if stale or old_entries or old_manifest.get(LOADER_KEY) is not None:
                    _write_manifest(manifest_root, kept, loader=None)
            except Exception as e:
                print(f"清理残留投放失败: {e}", flush=True)
            self._cleanup_orphan_bank_backups(set())
            self._cleanup_orphan_carra2_backups()
            return loaded_mods
        # 载入前先清掉 Mod 源目录里的 Unity 缓存元数据，避免 Installer.bat
        # 或投放复制把它们带进游戏缓存、覆盖 Unity 自己的 __info 索引。
        for mod_path in all_mod_paths:
            removed_info = clean_asset_info_files(mod_path)
            if removed_info:
                print(f"[{os.path.basename(mod_path)}] 已清理 "
                      f"{removed_info} 个资源缓存元数据（__info / *_info）",
                      flush=True)
        # 仍然存在的 Mod 前缀：它们的旧包不应被当成「陈旧包」误删
        alive_prefixes = {os.path.basename(p) + '_' for p in all_mod_paths}

        for mod_path in all_mod_paths:
            
            mod_name = os.path.basename(mod_path)
            
            try:
                # 有安装脚本的 Mod 需要在投放前先跑一遍（可能自带解包/转换逻辑）
                has_installer = os.path.exists(os.path.join(mod_path, 'Installer.bat'))
                    
                mod_info = self.get_mod_info(mod_name)
                if mod_info.get('settings', {}).get('enable', False) and has_installer:
                    self._sync_bat_install(mod_path, mod_name)
                    print(f"成功加载Mod贴图资源: {mod_name}")
            
                # 重新读取：Installer.bat 有可能改写了 mod_info.json
                mod_info = self.get_mod_info(mod_name)
                
                file_names = mod_info.get('file_names', [])
                    
                if mod_info.get("settings", {}).get("enable", False):
                    target_dir = self.get_mod_directory()

                    for file_name in file_names:
                        source_file = os.path.join(mod_path, file_name)
                        if not os.path.isfile(source_file):
                            print(f"跳过缺失文件: {source_file}")
                            continue

                        # 投放名统一加前缀，避免不同 Mod 的同名资源互相覆盖
                        target_name = f"{mod_name}_{file_name}"
                        target_file = os.path.join(target_dir, target_name)
                        source_key = _stat_key(source_file)
                        new_entries[target_name] = {
                            "kind": "package",
                            "source": mod_name,
                            "origin": file_name,
                            "derived": None,
                            "fingerprint": source_key,
                        }

                        if file_name.lower().endswith('.bank'):
                            # .bank 本体 + 同名 .rebank 差分。差分包是否可复用，
                            # 看清单里的 built_from（构建时源 bank 的指纹），
                            # 不再额外写 .rebank.src 标记文件。
                            stem = os.path.splitext(file_name)[0]
                            rebank_name = f"{mod_name}_{stem}.rebank"
                            rebank_path = os.path.join(target_dir, rebank_name)
                            legacy_stamp = rebank_path + STAMP_SUFFIX
                            old_rebank = old_entries.get(rebank_name) or {}
                            built_from = old_rebank.get("built_from")
                            result = old_rebank.get("result")

                            # 旧版 .src：MD5 对得上就迁移成清单标记，然后删除
                            if (os.path.isfile(legacy_stamp)
                                    and os.path.isfile(rebank_path)
                                    and _read_stamp(legacy_stamp)
                                    == self._file_md5(source_file)):
                                built_from = source_key
                                result = "rebank"
                            _remove_quietly(legacy_stamp, "旧版本标记")

                            # 复用条件：源 bank 指纹一致，且差分与 result 相符
                            reusable = built_from == source_key and (
                                (result == "same" and not os.path.isfile(rebank_path))
                                or (result != "same"
                                    and os.path.isfile(rebank_path)))
                            if reusable:
                                new_entries[rebank_name] = {
                                    "kind": "package",
                                    "source": mod_name,
                                    "origin": file_name,
                                    "derived": "rebank",
                                    "fingerprint": _stat_key(rebank_path),
                                    "built_from": source_key,
                                    "result": result,
                                }
                                print(f"跳过 {file_name}: 差分已是最新 (源 bank 未变化)")
                                continue

                            if os.path.isfile(rebank_path):
                                print(f"检测到 mod 更新: {file_name} 已变化, 重新生成差分")
                                _remove_quietly(rebank_path, "旧差分")
                            new_entries[rebank_name] = {
                                "kind": "package",
                                "source": mod_name,
                                "origin": file_name,
                                "derived": "rebank",
                                "fingerprint": None,
                                "built_from": None,
                                "result": None,
                            }
                            os.makedirs(os.path.dirname(target_file), exist_ok=True)
                            shutil.copy2(source_file, target_file)
                            print(f"复制 Mod 文件: {source_file} -> {target_file}")
                            continue

                        # 源文件指纹未变且投放文件仍在：无需再复制
                        old_entry = old_entries.get(target_name) or {}
                        if old_entry.get("fingerprint") == source_key and os.path.isfile(target_file):
                            print(f"跳过 {file_name}: 投放内容未变化")
                            continue

                        os.makedirs(os.path.dirname(target_file), exist_ok=True)

                        shutil.copy2(source_file, target_file)
                        print(f"复制 Mod 文件: {source_file} -> {target_file}")

                    self.load_language(mod_name, self.mod_dir)
                    
                    loaded_mods.append(mod_name)
                    print(f"成功加载Mod: {mod_name}")
                else:
                    # 禁用状态：确保它之前投放的包不残留
                    print(f"跳过Mod {mod_name}: 没有启用")
                    self.unload_mod(mod_name)

            except Exception as e:
                print(f"处理Mod {mod_name} 失败: {e}")
        
        target_root = self.get_mod_directory()

        # 人工文件（手动放进投放目录）不参与自动清理；.bank 的派生文件可能
        # 还没生成，保留登记，等 loader 生成后下一轮再补指纹。
        for name, info in old_entries.items():
            if info.get("kind") != "manual":
                continue
            if info.get("derived"):
                new_entries.setdefault(name, info)
                continue
            path = os.path.join(target_root, name)
            if os.path.isfile(path):
                entry = dict(info)
                entry["fingerprint"] = _stat_key(path)
                new_entries.setdefault(name, entry)

        # loader 转换成功后已删掉投放目录里的 .bank：清单不再登记这个不存在的文件
        _prune_converted_bank_entries(old_entries, target_root)
        _prune_converted_bank_entries(new_entries, target_root)

        # 旧版 .src 若没能迁移成功（源 bank 已变、差分缺失等），统一删除
        _purge_rebank_stamps(target_root)

        # 只比较「直接投放文件」：.rebank 由 loader 生成，指纹变化不代表
        # Mod 内容变化，不能因此触发整轮重新应用。
        def _direct_signature(entries):
            return {name: (info.get("kind"), info.get("source"),
                           info.get("origin"), info.get("fingerprint"))
                    for name, info in entries.items()
                    if not info.get("derived")}

        changed = _direct_signature(old_entries) != _direct_signature(new_entries)

        # 清理陈旧包：不在本轮投放列表、且所属 Mod 已不存在的旧包
        try:
            stale = [name for name, info in old_entries.items()
                     if name not in new_entries
                     and info.get("kind") != "manual"
                     and not any(name.startswith(p) for p in alive_prefixes)]

            if stale:
                changed = True
                _remove_stale_packages(target_root, stale)
            _write_manifest(
                target_root,
                new_entries,
                loader=None if changed else (old_manifest.get(LOADER_KEY) or None),
            )
        except Exception as e:
            print(f"同步 mod 清单失败: {e}", flush=True)

        # 投放内容相对上次应用有变化：清单里不保留 __loader__，让 loader 重新应用
        if changed:
            print("Mod 投放内容有变化，通知 loader 重新应用", flush=True)

        # 清理已经没有任何生效 .rebank 引用的 .bank.orig 孤儿备份。
        # 有活动引用时保留，卸载/还原仍需要它。
        active_origins = {
            str(info.get("origin") or "").lower()
            for info in new_entries.values()
            if isinstance(info, dict)
            and info.get("derived") == "rebank"
            and info.get("origin")
        }
        self._cleanup_orphan_bank_backups(active_origins)
        self._cleanup_orphan_carra2_backups()
        return loaded_mods

    def _cleanup_orphan_carra2_backups(self) -> int:
        """还原没有生效 carra2 包引用的 Unity `__original` 孤儿缓存。"""
        try:
            from functions.base.game import mod_force_uninstall as mfu
            return mfu.cleanup_orphan_carra2_backups(
                mfu.active_carra2_hashes(), log=print)
        except Exception as e:
            print(f"清理孤儿资源缓存失败: {e}", flush=True)
            return 0

    def _cleanup_orphan_bank_backups(self, active_origins: set) -> int:
        """清理没有被任何生效 ``.rebank`` 引用的 ``.bank.orig`` 备份。

        判定为孤儿后按以下顺序处理：

        1. 目标 bank 已不存在：直接删除备份；
        2. 目标 bank 与备份内容一致：备份冗余，直接删除；
        3. 目标 bank 仍是被改写的版本：先用备份还原，再删除备份。

        游戏路径无效、目标目录不存在，或投放目录里存在无法解析的
        ``.rebank`` 包时，不做任何删除：无法确认引用关系时宁可保留，
        也不能误还原仍在生效的音效。引用关系直接按 ``.rebank`` 内嵌的
        ``base_bank`` 精确判定，不再用文件名后缀猜测。

        Args:
            active_origins: 当前清单里仍在生效的 ``.rebank`` 源 bank 文件名
                （大小写不敏感）。

        Returns:
            int: 实际清理的备份数量。
        """
        target_root = self.get_mod_directory()
        try:
            game_path = str(SettingsManager().get_setting('game_path') or '').strip()
        except Exception:
            game_path = ''

        if not game_path or not os.path.isdir(game_path):
            return 0

        desktop = os.path.join(game_path, 'LimbusCompany_Data', 'StreamingAssets',
                               'Assets', 'Sound', 'FMODBuilds', 'Desktop')
        if not os.path.isdir(desktop):
            return 0

        try:
            entries = sorted(os.listdir(target_root))
        except OSError:
            entries = []
        try:
            from functions.base.game import mod_force_uninstall as mfu
        except Exception:
            mfu = None

        # 汇总所有仍生效的 bank：清单记录的来源 + 目录里有效 .rebank 的 base_bank。
        protected = set()
        for value in (active_origins or set()):
            key = mfu._bank_key(value) if mfu else str(value).lower()
            if key:
                protected.add(key)

        unresolved = []
        for name in entries:
            if not name.lower().endswith('.rebank'):
                continue

            path = os.path.join(target_root, name)
            if not os.path.isfile(path):
                continue

            base = mfu._rebank_target(path) if mfu else None
            if not base:
                # 解析失败不能当成「没有引用」，否则会误还原仍在使用的 bank。
                unresolved.append(name)
                continue

            key = mfu._bank_key(base)
            if key:
                protected.add(key)

        if unresolved:
            print("存在无法解析的音效包，跳过孤儿音效备份清理（避免误还原）: "
                  + ", ".join(unresolved), flush=True)
            return 0

        cleaned = 0
        suffix = '.bank.orig'
        for name in entries:
            if not name.lower().endswith(suffix):
                continue

            backup = os.path.join(target_root, name)
            bank_name = name[:-len(suffix)] + '.bank'
            bank_lower = bank_name.lower()

            if bank_lower in protected:
                continue

            target = os.path.join(desktop, bank_name)
            try:
                if not os.path.isfile(target):
                    os.remove(backup)
                    print(f"清理孤儿音效备份: {name}（目标 bank 不存在）", flush=True)
                    cleaned += 1
                    continue
                if (os.path.getsize(backup) == os.path.getsize(target)
                        and self._file_md5(backup) == self._file_md5(target)):
                    os.remove(backup)
                    print(f"清理冗余音效备份: {name}（目标已是原版）", flush=True)
                    cleaned += 1
                    continue
                shutil.copy2(backup, target)
                os.remove(backup)
                print(f"还原孤儿音效备份: {name} -> {bank_name}", flush=True)
                cleaned += 1
            except OSError as exc:
                print(f"清理孤儿音效备份失败: {name}: {exc}", flush=True)
        return cleaned
        
    def _sync_bat_install(self, mod_path: str, mod_name: str) -> None:
        """让 bat 类 Mod 的缓存状态与「应当安装」保持一致（只在需要时运行脚本）。

        - 记录完整且 Mod 内容未变：什么都不做；
        - Mod 内容已更新：先按旧记录还原，再安装新内容；
        - 缓存被外部改写（游戏自修复、其他工具）：直接重新安装；
        - 安装后逐文件校验缓存，全部一致才记为已安装，否则下次启动重试。
        """
        installer = os.path.join(mod_path, 'Installer.bat')
        if not os.path.isfile(installer):
            return
        fingerprint = _bat_fingerprint(mod_path)
        state = _read_bat_state(mod_path)
        if state and state.get("installed"):
            if state.get("fingerprint") == fingerprint and _targets_intact(state):
                print(f"[{mod_name}] 安装记录完整且缓存未变化，跳过 Installer.bat", flush=True)
                return
            if state.get("fingerprint") != fingerprint:
                print(f"[{mod_name}] Mod 内容已更新，先还原旧版本再安装", flush=True)
                self._restore_bat(mod_path, mod_name)
            else:
                print(f"[{mod_name}] 缓存已被外部改写，重新安装", flush=True)

        _run_mod_bat(mod_path, 'Installer.bat', mod_name, timeout=300)

        source = _bat_source_files(mod_path, "Installation")
        targets = _bat_targets(mod_path)
        installed = bool(source) and all(
            rel in targets and targets[rel][0] == size for rel, size in source.items())
        _write_bat_state(mod_path, {
            "installed": installed,
            "fingerprint": fingerprint,
            "targets": targets if installed else {},
        })
        _invalidate_loader_manifest()
        if installed:
            print(f"[{mod_name}] bat 安装完成，已校验 {len(targets)} 个缓存文件", flush=True)
        else:
            print(f"[{mod_name}] bat 安装未完整生效（缓存文件缺失或大小不符），下次启动重试", flush=True)

    def _restore_bat(self, mod_path: str, mod_name: str) -> None:
        """执行 Uninstaller.bat 还原缓存，并把记录改为「未安装」。"""
        if os.path.isfile(os.path.join(mod_path, 'Uninstaller.bat')):
            _run_mod_bat(mod_path, 'Uninstaller.bat', mod_name, timeout=30)
        _write_bat_state(mod_path, {
            "installed": False,
            "fingerprint": _bat_fingerprint(mod_path),
            "targets": {},
        })
        _invalidate_loader_manifest()

    @staticmethod
    def _file_md5(path: str, chunk: int = 1 << 20) -> str:
        """分块计算文件的 MD5。

        用 1MB 分块而不是一次性读入，避免把几百 MB 的 bank 整个塞进内存。
        用于判断「源 bank 是否变化」以及「目标位置是否已存在同样内容」。

        Args:
            path: 文件路径。
            chunk: 每次读取的字节数，默认 1MB。

        Returns:
            32 位小写十六进制 MD5 摘要。
        """
        h = hashlib.md5()
        with open(path, "rb") as f:
            while True:
                b = f.read(chunk)
                if not b:
                    break
                h.update(b)
        return h.hexdigest()

    @staticmethod
    def load_language(name: str, dir: str) -> None:
        """把 Mod 自带的语言文件复制进游戏的语言目录。

        Mod 可以在 `mods/<Mod名>/extra_files/` 放本地化文本，游戏只会读取
        `<游戏目录>/LimbusCompany_Data/lang/<当前语言>/`，因此这里整体拷贝。
        目标语言目录名由
        :func:`functions.web_update.translation_source.get_translation_dir_name`
        给出（跟随启动器当前语言设置）。

        任何失败（游戏路径未配置、目录不存在、复制出错）都只打日志，不影响
        Mod 主体资源的加载。

        Args:
            name: Mod 目录名；传空字符串时表示从 `dir/extra_files` 读取
                （`dir` 直接作为源目录）。
            dir: Mod 源目录的父目录，通常传 `ModManager.mod_dir`（即 `mods`）。
        """
        try:
            game_path: str = SettingsManager().get_setting('game_path') # type: ignore
            
            if not os.path.exists(game_path):
                print(f"错误: 游戏路径不存在: {game_path}")
                return
            
            if name != '':
                lang_dir = os.path.join(dir, name, 'extra_files')
            else:
                lang_dir = dir + '/extra_files'
            
            if not os.path.exists(lang_dir):
                return
            
            target_lang_dir = os.path.join(game_path, 'LimbusCompany_Data', 'lang',
                                           _translation_dir_name())
            
            os.makedirs(target_lang_dir, exist_ok=True)
            
            # dirs_exist_ok=True：多次加载时覆盖旧文本而不是报「目录已存在」
            shutil.copytree(lang_dir, target_lang_dir, dirs_exist_ok=True)
            print(f"语言文件复制成功: {lang_dir} -> {target_lang_dir}/")
            
        except Exception as e:
            print(f"复制语言文件失败: {e}")
    
    def unload_all_mods(self) -> List[str]:
        """卸载所有 Mod 投放到投放目录里的包。

        对 `mods/` 下每个目录调用 :meth:`unload_mod`；注意它只清理投放目录，
        不会删除 Mod 源目录。

        Returns:
            实际处理过的 Mod 名列表（`unload_mod` 返回非空时计入）。
        """
        unloaded_mods = []
        mods_dir = self.mod_dir
        
        for mod_name in _listdir_safe(mods_dir):
            result = self.unload_mod(mod_name)
            if result:
                unloaded_mods.append(result)
        
        return unloaded_mods

    def _names_claimed_by_other_enabled(self, mod_name: str) -> set:
        """其他**已启用**的 Mod 会精确投放的文件名集合（卸载时必须保护它们）。

        投放名只靠 `{Mod名}_` 前缀区分，Mod 名本身带下划线时会出现
        `A` + `B_x` 与 `A_B` + `x` 投放到同一个名字的情况。卸载其中一方时
        若只按前缀删，就会把另一方仍在使用的文件删掉。

        Args:
            mod_name: 正在卸载的 Mod 目录名（排除在外）。

        Returns:
            其他启用 Mod 的投放文件名集合。
        """
        claimed = set()
        for mod_path in self.get_mod_path():
            other = os.path.basename(mod_path)
            if other == mod_name:
                continue
            try:
                info = self.get_mod_info(other)
            except Exception:
                continue
            if info.get('settings', {}).get('enable', False):
                claimed |= _deploy_names(other, info.get('file_names', []))
        return claimed

    def _remove_manifest_entries(self, mod_name: str) -> None:
        """从清单中移除某个 Mod 的投放条目，并清除 loader 已应用状态。

        Args:
            mod_name: 正在卸载的 Mod 目录名。
        """
        root = self.get_mod_directory()
        if not os.path.isfile(_manifest_path(root)):
            return
        data = _read_manifest(root)
        entries = {name: info for name, info in data.items()
                   if not _is_reserved(name) and isinstance(info, dict)}
        prefix = f"{mod_name}_"
        kept = {name: info for name, info in entries.items()
                if info.get("source") != mod_name and not name.startswith(prefix)}
        if len(kept) != len(entries):
            _write_manifest(root, kept, loader=None)

    def unload_mod(self, mod_name: str, run_bat: bool = True, *, source_dir=None) -> str | None:
        """卸载单个 Mod：清掉它在投放目录里的所有包。

        步骤：

        1. 若 `mods/<Mod名>/` 存在且含 `mod_info.json`，读取它的
           `file_names` 作为「归属判定」的依据；
        2. `run_bat=True` 且存在 `Uninstaller.bat` 时先执行卸载脚本（失败只
           打日志，不阻断后续清理）；
        3. 对每个登记文件名，构造前缀 `{Mod名}_{文件名主干}`，遍历投放目录，
           用 :func:`_target_belongs_to` 找出属于它的文件并删除；
        4. 删除 `.bank` 时顺带删除对应的 `.rebank` 差分与遗留 `.rebank.src`
           版本标记。

        注意：这里**不会**还原游戏本体被 Mod 改写的资源，也不会删除 Mod
        源目录；完全还原请用 `functions.base.game.mod_force_uninstall` 的强卸载。

        Args:
            mod_name: Mod 目录名。
            run_bat: 是否执行 Mod 自带的 `Uninstaller.bat`。批量清理时若不想
                触发 Mod 脚本，可传 False。
            source_dir: 安装更新后原 Mod 的备份目录。

        Returns:
            Mod 名（表示已处理）；Mod 目录不存在或处理异常时返回 None。
        """
        mod_path = source_dir if source_dir is not None else os.path.join(self.mod_dir, mod_name)

        # 没有 mod_info.json 的目录不视为 Mod，直接跳过
        if os.path.isdir(mod_path) and os.path.exists(os.path.join(mod_path, 'mod_info.json')):
            try:
                mod_info = (read_json(os.path.join(mod_path, 'mod_info.json'))
                            if source_dir is not None else self.get_mod_info(mod_name))
                file_names = mod_info.get('file_names', [])
                do_flag = False

                # 投放目录（单文件 Mod 目录）
                target_dir = self.get_mod_directory()

                # 先跑 Mod 自带卸载脚本：它可能删掉本模块不认识的附属文件。
                # 只有记录显示已安装才执行；无记录（老版本安装）时迁移执行一次。
                if run_bat and os.path.exists(
                    os.path.join(mod_path, 'Uninstaller.bat')):
                    state = _read_bat_state(mod_path)
                    if state is None or state.get("installed"):
                        try:
                            self._restore_bat(mod_path, mod_name)
                            print(f"{mod_name} Mod 资源缓存成功清理", flush=True)
                        except Exception as e:
                            print(f"执行 {mod_name} Uninstaller.bat 失败(超时或异常): {e}", flush=True)
                    else:
                        print(f"{mod_name} 未记录为已安装，跳过 Uninstaller.bat", flush=True)

                kept = self._names_claimed_by_other_enabled(mod_name)

                for file_name in file_names:
                    if not isinstance(file_name, str) or not file_name:
                        continue
                    parts = file_name.replace('\\', '/').split('/')
                    if any(part in ('', '.', '..') or ':' in part for part in parts):
                        continue
                    stem, _ = os.path.splitext(file_name)
                    # 归属前缀：{Mod名}_{去掉扩展名的文件名}
                    deployed, prefix = os.path.split(mod_name + '_' + stem)
                    deployed = os.path.join(target_dir, deployed)
                    try:
                        targets = os.listdir(deployed)
                    except OSError:
                        print(f"无法读取目标目录: {deployed}")
                        continue
                    for target_name in targets:
                        # 检查目标文件是否属于当前Mod
                        if not _target_belongs_to(target_name, prefix):
                            # 不属于
                            continue
                        if target_name in kept:
                            # 其他启用中的 Mod 也投放了这个文件，不能由本 Mod 删除
                            continue
                        chosen_file = os.path.join(deployed, target_name)

                        try:
                            os.remove(chosen_file)
                            print(f"删除附属文件: {chosen_file}", flush=True)
                            do_flag = True
                        except OSError as e:
                            print(f"删除附属文件 {chosen_file} 失败: {e}", flush=True)

                        # .bank 的配套差分与版本标记一并清掉，否则会残留孤儿文件
                        if os.path.splitext(target_name)[1].lower() == ".bank":
                            cache = os.path.join(
                                deployed, os.path.splitext(target_name)[0] + ".rebank")
                            if os.path.basename(cache) in kept:
                                continue
                            if os.path.isfile(cache):
                                try:
                                    os.remove(cache)
                                    print(f"删除缓存: {cache}", flush=True)
                                except OSError as e:
                                    print(f"删除缓存 {cache} 失败: {e}", flush=True)
                            if os.path.basename(cache + STAMP_SUFFIX) not in kept:
                                _remove_quietly(cache + STAMP_SUFFIX, "版本标记")

                if do_flag:
                    self._remove_manifest_entries(mod_name)
                    print(f"成功卸载Mod: {mod_name}")
                return mod_name
            except Exception as e:
                print(f"卸载Mod {mod_name} 失败: {e}")
        return None

    def get_all_mods(self) -> List[Dict[str, Any]]:
        """读取所有 Mod 的元信息。

        用于资源管理页面的 Mod 列表：遍历 `mods/` 下结构完整的目录，逐个
        读取 `mod_info.json`，并把目录名写入返回字典的 `name` 字段（后端
        后续操作用目录名作为唯一标识）。

        个别 Mod 的 `mod_info.json` 损坏时只打日志并跳过，不影响列表整体。

        Returns:
            Mod 信息字典列表，每项至少包含 `name`（目录名），其余字段来自
            `mod_info.json`。
        """
        mods = []
        mods_dir = 'mods'
        
        for mod_name in _listdir_safe(mods_dir):
            mod_path = os.path.join(mods_dir, mod_name)
            
            if os.path.isdir(mod_path) and os.path.exists(os.path.join(mod_path, 'mod_info.json')):
                try:
                    mod_info = self.get_mod_info(mod_name)
                    mod_info['name'] = mod_name
                    mods.append(mod_info)
                except Exception as e:
                    print(f"获取Mod {mod_name} 信息失败: {e}")
        
        return mods
