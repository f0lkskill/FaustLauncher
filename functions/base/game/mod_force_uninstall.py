"""全部 Mod 强卸载：把 mod 改写过的游戏资源还原成原始状态。

用户语义里的「强卸载」= 把 mod loader 打过的补丁撤掉，让游戏回到没有 mod 的样子。
mod 包本身保留在磁盘上（否则用户连自己装过什么都不知道），但资源会回到原版，
下次启动器启动时 mod loader 会因为找不到被打补丁的资源而加载失败——这正是提示
用户「先去 Steam 做完整性验证」的原因。

扫描范围覆盖启动器环境里的**所有单文件型 mod**：
1. 启动器 `mods\\<名>\\mod_info.json` 里 `file_names` 登记的单文件 mod（源）；
2. `%APPDATA%\\LimbusCompanyMods`里已投放的包（启动器把源复制过去
   并加 `{mod名}_` 前缀，重复的按目标资源去重）。
文件夹型 mod（靠 `extra_files` 覆盖汉化、或自带 Installer.bat）不产生 bundle/bank
改写，不在扫描范围内。

两类 mod 的落地位置完全不同，卸载动作也不一样:

- `.carra2`: 本质是 zip。包内路径形如 `<hash1>/<hash2>/<xxx>`，对应 Unity 的
  bundle 缓存 `%LOCALAPPDATA%\\..\\LocalLow\\Unity\\ProjectMoon_LimbusCompany\\
  <hash1>\\<hash2>`。loader 修补 bundle 前会把原版保存为同目录的
  `__original`，所以只用它把 `__data` 还原回原版。**没有 `__original` 就不
  删除或改动缓存**：那说明这个 bundle 没有被实际应用过改写，直接删除会误伤
  原版缓存。**`<hash1>` 才是这个资源在 Unity 缓存里的索引**，`<hash2>` 只是
  某一版 bundle 的缓存名（mod 包更新或游戏版本重打 bundle 后会变）。
- `.rebank` / `.bank`: 本质也是 zip。根目录 `rebank.json` 里的 `base_bank` 指明了
  被改写的 bank（`<base_bank>.bank`，位于游戏目录 `LimbusCompany_Data\\StreamingAssets\\
  Assets\\Sound\\FMODBuilds\\Desktop`）。mods 目录里如果留着 `<base_bank>.bank.orig`
  就覆盖还原（多个启用 Mod 共用时保留备份）；**没有备份就不删除目标 bank**，
  避免把从未被该 Mod 改写过的原版 bank 误删。

除「全部强卸载」，本模块也把**单个 mod** 的两层卸载动作包装成可复用函数：

- `uninstall_resource(kind, target)` / `uninstall_package_file(path)`:
  还原一条 / 一个包（`.carra2` / `.rebank` / `.bank`）留下的资源残留；
- `uninstall_launcher_package(mod_name)`: 撤掉启动器投放到 mod loader 目录里的
  `{mod名}_` 包副本（`ModManager.unload_mod` 的薄包装）；
- `scan_mod(mod_name)` / `force_uninstall_mod(mod_name)`: 只针对这一个 mod
  的扫描与强卸载，语义与全部强卸载一致（资源回到原版，mod 包目录保留）。
"""

import json
import os
import shutil
import zipfile

from functions.base.config.settings_manager import get_settings_manager

CARRA_EXT = ".carra2"
REBANK_EXT = ".rebank"
BANK_EXT = ".bank"
MOD_SUFFIXES = (CARRA_EXT, REBANK_EXT, BANK_EXT)
MANIFEST_NAME = "launcher_manifest.json"
BANK_ORIG_SUFFIX = ".bank.orig"
REBANK_MANIFEST = "rebank.json"

_DESKTOP_BANK = os.path.join(
    "LimbusCompany_Data", "StreamingAssets", "Assets", "Sound",
    "FMODBuilds", "Desktop",
)


def mods_dir() -> str:
    """mod loader 的存放目录。"""
    return os.path.join(os.getenv("APPDATA", ""), "LimbusCompanyMods")


def unity_cache_root() -> str:
    """Unity 的 bundle 缓存根目录（ProjectMoon_LimbusCompany）。"""
    appdata = os.getenv("APPDATA", "")
    return os.path.normpath(
        os.path.join(appdata, "..", "LocalLow", "Unity", "ProjectMoon_LimbusCompany")
    )


def game_bank_dir() -> str:
    """游戏里 FMOD bank 所在的目录；游戏路径没配置时返回空串。"""
    game_path = get_settings_manager().get_setting("game_path") or ""
    if not game_path:
        return ""
    return os.path.join(game_path, _DESKTOP_BANK)


def _carra2_target(path: str):
    """从 carra2 包里取出 (hash1, hash2)。"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (OSError, zipfile.BadZipFile):
        return None
    for name in names:
        parts = name.replace("\\", "/").split("/")
        if len(parts) >= 2 and parts[0] and parts[1]:
            return parts[0], parts[1]
    return None


def _carra2_targets(path: str):
    """列出 carra2 包对应的 Unity 缓存目录（按资源索引整目录删除）。

    包里写的是 `{hash1}/{hash2}`，其中 **`{hash1}` 才是这个资源在 Unity 缓存
    里的索引**，`{hash2}` 只是某一版 bundle 的缓存名，会随 mod 包更新或游戏
    版本重打而变化（实测「扭曲裁缝 罗佳」：包里 9f52a9…、磁盘 52f123…）。

    所以这里直接返回 `<缓存根>/<hash1>` 整个目录，删除时连它下面所有版本的
    缓存一起清掉 —— 只按包里那个 hash2 删，就会出现「显示还原 0 处，但
    `7a1078d78aa0ff8cf7d286e67a20c842` 还好好躺着」的情况。
    """
    pair = _carra2_target(path)
    if not pair:
        return []
    hash1_dir = os.path.join(unity_cache_root(), pair[0])
    if os.path.isdir(hash1_dir):
        return [hash1_dir]
    # 目录还不存在时保留包里的原始路径，让上层能把它记成「缺失」而不是「解析失败」
    return [os.path.join(hash1_dir, pair[1])]


def _rebank_target(path: str):
    """从 rebank 包里读出 base_bank（例如 Voice_Default_S2_4.assets）。"""
    try:
        with zipfile.ZipFile(path) as zf:
            config = next(
                (name for name in zf.namelist()
                 if name.replace("\\", "/").rsplit("/", 1)[-1].lower()
                 == REBANK_MANIFEST),
                None,
            )
            if not config:
                return None
            raw = zf.read(config)
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    try:
        info = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    base = str(info.get("base_bank") or "").strip()
    return base or None


def _listdir_safe(path: str):
    """内部listdirsafe相关处理。"""
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def launcher_mods_dir() -> str:
    """启动器自己的 `mods` 目录（打包后是 exe 同级，开发时是仓库根）。"""
    from functions.base.common.path_utils import get_app_root
    return os.path.join(get_app_root(create=False), "mods")


def _launcher_mod_files(mod_name: str = None):
    """遍历启动器 `mods\\<名>\\` 下 `mod_info.json` 里**登记了文件**的 mod 包。

    判据是 `file_names` —— 它记录这个 mod 往游戏里投了哪些包（`.carra2` /
    `.rebank` / `.bank`）。启动器把这些文件复制进 APPDATA（加 `{mod名}_` 前缀）
    交给 mod loader 打补丁，所以只要登记了就是会改写游戏资源的 mod。

    文件夹型 mod（靠 `extra_files` 覆盖汉化、或自带 Installer.bat）的 `file_names`
    是空的，或者登记的是目录，这里靠 `os.path.isfile` 自然排除。

    只看启动器目录会漏掉「装了但还没启用过」的 mod，只看 APPDATA 又会漏掉
    「启用过但被清空过」的 mod，所以两边都扫，最后按目标资源去重。

    传入 `mod_name` 时只遍历这一个 mod 的目录（单 mod 强卸载用）。
    """
    root = launcher_mods_dir()
    for name in _listdir_safe(root):
        if mod_name and name != mod_name:
            continue
        mod_path = os.path.join(root, name)
        info_path = os.path.join(mod_path, "mod_info.json")
        pack_path = os.path.join(mod_path, "pack.json")
        if not (os.path.isfile(info_path) or os.path.isfile(pack_path)):
            continue
        try:
            from functions.extension.mod.mod_info import load_mod_info
            normalized = load_mod_info(mod_path)
            info = normalized.as_dict() if normalized is not None else {}
        except Exception:
            continue
        for file_name in info.get("file_names") or []:
            path = os.path.join(mod_path, str(file_name))
            if os.path.isfile(path) and path.lower().endswith(MOD_SUFFIXES):
                yield path


def _iter_mod_files(mod_name: str = None):
    """遍历生效目录下的 carra2 / rebank 包。

    已投放的包会带 `{mod名}_` 前缀，传入 `mod_name` 时只保留该 mod 的包。
    """
    roots = (mods_dir(),)
    prefix = (mod_name + "_") if mod_name else None
    seen = set()
    for root in roots:
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in sorted(names):
            if not name.lower().endswith(MOD_SUFFIXES):
                continue
            if prefix and not name.startswith(prefix):
                continue
            path = os.path.join(root, name)
            if path in seen or not os.path.isfile(path):
                continue
            seen.add(path)
            yield path


def _bank_target(base: str):
    """把 `Voice_Default_S2_4`（或带 `.bank` 后缀）换成游戏里的绝对路径。"""
    bank_dir = game_bank_dir()
    base = str(base or "").strip()
    if not bank_dir or not base:
        return None
    if not base.lower().endswith(BANK_EXT):
        base += BANK_EXT
    return os.path.join(bank_dir, base)


def _bank_key(value) -> str:
    """把 bank 名称/路径统一成小写、带 `.bank` 后缀的基名。"""
    base = os.path.basename(str(value or "").strip())
    if not base:
        return ""
    if not base.lower().endswith(BANK_EXT):
        base += BANK_EXT
    return base.lower()


def _manifest_source_map(root: str):
    """读取投放清单里的 `{文件名: 来源Mod}`；缺失或损坏时返回空字典。"""
    try:
        with open(os.path.join(root, MANIFEST_NAME), "r", encoding="utf-8-sig") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    sources = {}
    for name, info in data.items():
        if str(name).startswith("__") or not isinstance(info, dict):
            continue
        if "source" in info:
            sources[name] = info.get("source")
    return sources


def _package_belongs_to_mod(name: str, mod_name: str, sources: dict) -> bool:
    """判断投放包是否属于指定 Mod；优先用清单来源，缺失时回退前缀。"""
    if name in sources:
        return sources[name] == mod_name
    return name.startswith(mod_name + "_")


def _deployed_package_names(mod_name: str) -> list:
    """列出投放目录里属于指定 Mod 且仍然存在的包文件名。

    优先用清单里的 `source` 精确归属，清单未登记时才回退 `{Mod名}_` 前缀。
    """
    name = str(mod_name or "").strip()
    root = mods_dir()
    if not name or not root:
        return []

    sources = _manifest_source_map(root)
    result = []
    for file_name in _listdir_safe(root):
        if not file_name.lower().endswith(MOD_SUFFIXES):
            continue

        path = os.path.join(root, file_name)
        if not os.path.isfile(path):
            continue

        # 清单里登记了来源时按 source 精确归属；否则才回退前缀判断。
        if file_name in sources:
            belongs = sources[file_name] == name
        else:
            belongs = file_name.startswith(name + "_")

        if belongs:
            result.append(file_name)

    return result


def _mod_has_deployment_evidence(mod_name: str) -> bool:
    """判断 Mod 是否有过部署：投放目录存在包，或清单里仍有它的来源记录。"""
    if _deployed_package_names(mod_name):
        return True
    sources = _manifest_source_map(mods_dir())
    return any(source == mod_name for source in sources.values())


def _has_origin_backup(kind: str, target) -> bool:
    """目标资源是否存在可用于证明「已被实际改写」的原版备份。"""
    if not target:
        return False

    if kind == "carra2":
        hash1_dir = _carra2_hash1_dir(target)
        if not hash1_dir or not os.path.isdir(hash1_dir):
            return False
        return any(_iter_carra2_original_backups(hash1_dir))

    base = os.path.basename(str(target))
    if not base.lower().endswith(BANK_EXT):
        return False

    backup = os.path.join(mods_dir(), base[:-len(BANK_EXT)] + BANK_ORIG_SUFFIX)
    return os.path.isfile(backup)


def unresolved_carra2_packages() -> list:
    """列出投放目录里无法解析的 carra 资源包（保守清理用）。"""
    root = mods_dir()
    unresolved = []
    if not root or not os.path.isdir(root):
        return unresolved

    for name in _listdir_safe(root):
        if not name.lower().endswith((CARRA_EXT, ".carra")):
            continue

        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue

        pair = _carra2_target(path)
        if not (pair and pair[0]):
            unresolved.append(name)

    return unresolved


def _pack_skin_targets(root: str) -> list:
    """读取清单中 pack 路线记录的目标标识（``__loader__.skin_targets``）。"""
    try:
        from functions.extension.mod.manifest_store import read_skin_targets

        return [
            entry["target"]
            for entry in read_skin_targets(root)
            if entry.get("target")
        ]
    except Exception:
        return []


def pack_active_targets(root: str, exclude_mod: str = None) -> tuple:
    """解析当前生效的 pack 目标，返回 ``(hash1 集合, bank 基名集合, 是否有未解析目标)``。

    pack 路线修改的是 Unity 缓存里的 ``__data`` 或游戏 bank，不会在投放目录
    留下 ``.carra2`` / ``.rebank`` 文件；孤儿清理必须把清单里登记的目标与
    当前启用皮肤的目标都算作生效引用，否则会把 pack 刚写好的资源误判成
    孤儿并还原。即使清单里的 ``skin_targets`` 丢失或尚未写入，也能从当前
    启用的 pack Mod 反推出目标 bundle。
    """
    targets = _pack_skin_targets(root)
    hashes = set()
    banks = set()
    unresolved = False

    try:
        from functions.extension.mod.environment import (
            find_bundle_by_query,
            index_personalities,
            parse_catalog,
        )
        from functions.extension.mod.pack_apply import build_project_config
        from functions.extension.mod.skin_manifest import discover_mods

        game_path = get_settings_manager().get_setting("game_path") or ""
        cfg = build_project_config(game_path, launcher_mods_dir(), mod_root=root)
        excluded = set()
        excluded_dir = None
        if exclude_mod:
            from functions.extension.mod.uninstall import _matches, _mod_candidates

            folder = os.path.join(launcher_mods_dir(), str(exclude_mod))
            if os.path.isdir(folder):
                excluded = _mod_candidates(folder, cfg)
                excluded_dir = os.path.abspath(folder)
        skins = discover_mods(cfg)

        def _skin_excluded(skin) -> bool:
            if not excluded_dir:
                return False
            try:
                return os.path.commonpath([
                    os.path.abspath(str(skin.mod_dir)), excluded_dir
                ]) == excluded_dir
            except ValueError:
                return False

        records = None
        personalities = None

        def _ensure_catalog():
            nonlocal records, personalities
            if records is None:
                records = parse_catalog(cfg)
                personalities = index_personalities(records)
            return records, personalities

        # 当前启用的 pack 皮肤本身就是生效目标；清单索引只用于补充和卸载定位。
        for skin in skins:
            if _skin_excluded(skin):
                continue
            target_kind = getattr(skin, "target_kind", "")
            pid = int(getattr(skin, "personality_id", 0) or 0)
            if target_kind == "personality" and pid > 0:
                _records, indexed = _ensure_catalog()
                for record in (indexed.get(pid) or {}).values():
                    if record is not None and record.top_hash:
                        hashes.add(str(record.top_hash).lower())
            for patch in getattr(skin, "fx_shared_bundle_patches", None) or []:
                query = str(
                    patch.get("source_bundle_query")
                    or patch.get("bundle_query")
                    or ""
                ).strip()
                if not query:
                    continue
                current_records, _index = _ensure_catalog()
                record = find_bundle_by_query(current_records, query)
                if record is not None and record.top_hash:
                    hashes.add(str(record.top_hash).lower())
                else:
                    unresolved = True

        for target in targets:
            if excluded and any(_matches(candidate, target) for candidate in excluded):
                continue
            if target.startswith("bank:"):
                key = _bank_key(target.split(":", 1)[1])
                if key:
                    banks.add(key)
                else:
                    unresolved = True
            elif target.startswith("personality:"):
                parts = target.split(":")
                try:
                    pid = int(parts[1])
                    role = ":".join(parts[2:])
                except (IndexError, ValueError):
                    unresolved = True
                    continue
                _records, indexed = _ensure_catalog()
                record = indexed.get(pid, {}).get(role)
                if record is None or not record.top_hash:
                    unresolved = True
                else:
                    hashes.add(str(record.top_hash).lower())
            elif target.startswith("shared:"):
                query = target.split(":", 1)[1]
                current_records, _index = _ensure_catalog()
                record = find_bundle_by_query(current_records, query)
                if record is None or not record.top_hash:
                    unresolved = True
                else:
                    hashes.add(str(record.top_hash).lower())
            else:
                unresolved = True
    except Exception:
        return hashes, banks, True
    return hashes, banks, unresolved


def active_carra2_hashes(exclude_mod: str = None) -> set:
    """收集当前已投放 carra2 包与 pack 目标引用的 `<hash1>` 集合。

    传统投放包优先按 ``%APPDATA%/LimbusCompanyMods`` 里的 `.carra2` 文件名
    解析；pack 路线从清单 ``__loader__.skin_targets`` 解析 Unity 缓存索引。
    传入 ``exclude_mod`` 时排除该 Mod 自己的投放包与 pack 目标。
    """
    exclude = str(exclude_mod or "").strip()
    active = set()
    root = mods_dir()
    if not root:
        return active
    sources = _manifest_source_map(root) if exclude else {}
    for name in _listdir_safe(root):
        if not name.lower().endswith(CARRA_EXT):
            continue
        if exclude and _package_belongs_to_mod(name, exclude, sources):
            continue
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        pair = _carra2_target(path)
        if pair and pair[0]:
            active.add(pair[0].lower())
    pack_hashes, _pack_banks, _unresolved = pack_active_targets(
        root, exclude_mod=exclude or None)
    active.update(pack_hashes)
    return active


def active_bank_targets(exclude_mod: str = None) -> set:
    """收集当前已投放音效包与 pack 目标会改写的游戏 bank 基名（小写）。"""
    exclude = str(exclude_mod or "").strip()
    active = set()
    root = mods_dir()
    if not root:
        return active
    sources = _manifest_source_map(root) if exclude else {}
    for name in _listdir_safe(root):
        lower = name.lower()
        if not lower.endswith((REBANK_EXT, BANK_EXT)):
            continue
        if exclude and _package_belongs_to_mod(name, exclude, sources):
            continue
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        if lower.endswith(REBANK_EXT):
            base = _rebank_target(path) or os.path.basename(name)[:-len(REBANK_EXT)]
        else:
            # 有些 Mod 把 rebank 包直接命名成 .bank，按内嵌配置解析才准确。
            base = _rebank_target(path) or os.path.basename(name)[:-len(BANK_EXT)]
        key = _bank_key(base)
        if key:
            active.add(key)
    _pack_hashes, pack_banks, _unresolved = pack_active_targets(
        root, exclude_mod=exclude or None)
    active.update(pack_banks)
    return active


def _exists(kind: str, target) -> bool:
    """内部exists相关处理。"""
    if not target:
        return False
    return os.path.isdir(target) if kind == "carra2" else os.path.isfile(target)


def _target_for(path: str):
    """把一个 mod 包解析成 `(kind, 被改写的目标路径)`；解析不出目标时为 None。"""
    lower = path.lower()
    if lower.endswith(CARRA_EXT):
        pair = _carra2_target(path)
        if not pair:
            return "carra2", None
        return "carra2", os.path.join(unity_cache_root(), pair[0], pair[1])
    if lower.endswith(BANK_EXT):
        base = _rebank_target(path) or os.path.splitext(os.path.basename(path))[0]
        return "rebank", _bank_target(base)
    base = _rebank_target(path)
    return "rebank", (_bank_target(base) if base else None)


def _targets_for(path: str):
    """把一个 mod 包解析成 `(kind, 需要清理的全部路径列表)`。

    carra2 会展开成 `<hash1>` 下所有缓存目录（见 :func:`_carra2_targets`），
    其它类型只有一个目标，保持与 :func:`_target_for` 一致。
    """
    kind, target = _target_for(path)
    if kind == "carra2":
        return kind, _carra2_targets(path)
    return kind, ([target] if target else [])



def scan(mod_name: str = None):
    """列出 mod 以及它们改写的目标资源位置。

    两个来源都会扫，按 `(kind, target)` 去重:
    - `launcher`: 启动器 `mods\\<名>\\` 里单文件型 mod 登记的包
    - `appdata`: `%APPDATA%\\LimbusCompanyMods`里已投放的包

    传入 `mod_name` 时只扫描这一个 mod（启动器目录同名 + APPDATA `{mod名}_`
    前缀的包），供单 mod 强卸载使用。

    返回的每一项: `{name, path, source, kind, target, targets, exists}`
    - `kind`: `carra2` / `rebank`
    - `target`: 被改写的资源路径（主目标）
    - `targets`: 实际要清理的全部路径（carra2 会带上同 `hash1` 下的旧缓存）
    - `exists`: 这些路径里是否有任何一个当前真的存在
    """
    items = []
    seen_targets = set()
    sources = {"launcher": 0, "appdata": 0}
    for source, paths in (("launcher", _launcher_mod_files(mod_name)),
                          ("appdata", _iter_mod_files(mod_name))):
        for path in paths:
            sources[source] += 1
            kind, targets = _targets_for(path)
            target = targets[0] if targets else None
            key = (kind, target)
            # 同一个包可能在启动器目录与 APPDATA 各存一份，按目标资源去重
            if target and key in seen_targets:
                continue
            if target:
                seen_targets.add(key)
            name = os.path.basename(path)
            if source == "launcher":
                name = os.path.basename(os.path.dirname(path)) + "/" + name
            items.append({
                "name": name,
                "path": path,
                "source": source,
                "kind": kind,
                "target": target,
                "targets": targets,
                "exists": any(_exists(kind, t) for t in targets),
            })
    # Pack-route skin targets recorded in launcher_manifest.json::__loader__.
    try:
        from functions.extension.mod.uninstall import collect_pack_scan_items
        game_path = get_settings_manager().get_setting("game_path") or ""
        for item in collect_pack_scan_items(
            mod_name=mod_name,
            mod_root=mods_dir(),
            game_path=game_path,
            launcher_mods_dir=launcher_mods_dir(),
        ):
            key = (item["kind"], item["target"])
            if key in seen_targets:
                continue
            seen_targets.add(key)
            items.append(item)
    except Exception:
        pass
    return items


def scan_mod(mod_name: str):
    """只扫描一个 mod 会改写的资源；`mod_name` 为空时返回空列表。"""
    name = str(mod_name or "").strip()
    return scan(name) if name else []


def _carra2_hash1_dir(target: str):
    """把 carra2 的目标路径归并到 Unity 缓存里的 `<hash1>` 目录。"""
    if not target:
        return None
    root = os.path.abspath(unity_cache_root())
    target_abs = os.path.abspath(target)
    try:
        rel = os.path.relpath(target_abs, root)
    except ValueError:
        rel = ""
    if rel and rel != "." and not rel.startswith("..") and not os.path.isabs(rel):
        first = rel.split(os.sep)[0]
        candidate = os.path.join(root, first)
        if os.path.isdir(candidate):
            return candidate
    if os.path.isdir(target_abs):
        return target_abs
    return None


def _iter_carra2_original_backups(hash1_dir: str):
    """遍历一个 `<hash1>` 缓存目录下所有 `__original` 备份。"""
    try:
        for dirpath, _dirs, files in os.walk(hash1_dir):
            if "__original" in files:
                yield os.path.join(dirpath, "__original")
    except OSError:
        return


def _restore_carra2_backup(backup: str) -> bool:
    """用 `__original` 备份覆盖同目录的 `__data`，成功后删掉备份。"""
    target = os.path.join(os.path.dirname(backup), "__data")
    if os.path.isfile(target):
        shutil.copy2(backup, target)
    else:
        os.replace(backup, target)
        return True
    try:
        os.remove(backup)
    except OSError as exc:
        # 内容已经还原，备份删不掉通常是短暂占用，下次清理还会再处理。
        print(f"[ModForceUninstall] 已还原但暂时无法删除备份 {backup}: {exc}", flush=True)
    return True


def _restore_carra2_originals(hash1_dir: str, *, log=None) -> int:
    """把一个 `<hash1>` 下所有 `__original` 还原回 `__data`，返回还原数量。"""
    restored = 0
    for backup in sorted(_iter_carra2_original_backups(hash1_dir)):
        try:
            if _restore_carra2_backup(backup):
                restored += 1
        except OSError as exc:
            if log:
                log(f"[ModForceUninstall] 还原失败: {exc}")
    return restored


def _restore_bank(target: str, *, keep_backup: bool = False):
    """还原一条 bank：只在存在 `.bank.orig` 备份时覆盖还原，否则跳过。

    没有备份就无法证明该 bank 被 Mod 实际改写过（可能只是原版文件），
    因此绝不直接删除目标。多个启用 Mod 共用该 bank 时保留备份，供下一次
    还原继续使用。返回 `restored`；没有备份时返回 None。
    """
    base = os.path.basename(target)[: -len(BANK_EXT)]
    backup = os.path.join(mods_dir(), base + BANK_ORIG_SUFFIX)
    if not os.path.isfile(backup):
        return None
    shutil.copy2(backup, target)
    if keep_backup:
        return "restored"
    try:
        os.remove(backup)
    except OSError as exc:
        print(f"[ModForceUninstall] 已还原但暂时无法删除备份 {backup}: {exc}", flush=True)
    return "restored"


def _uninstall_resource(kind: str, target: str, *, keep_backup: bool = False):
    """还原一处被 mod 改写的资源（必须有原版备份才会动作）。

    - `carra2`: 用 Unity 缓存里的 `__original` 还原回 `__data`；没有备份时
      跳过（返回 None），不删除 `<hash1>` 缓存；
    - `rebank`: 用 `.bank.orig` 覆盖还原并删除备份（共用时保留）；没有备份
      时跳过（返回 None），不删除游戏 bank。

    返回 `restored`；没有备份返回 None；还原/删除失败抛 `OSError`。
    """
    if kind == "carra2":
        hash1_dir = _carra2_hash1_dir(target)
        if not hash1_dir or not os.path.isdir(hash1_dir):
            return None
        backups = list(_iter_carra2_original_backups(hash1_dir))
        if not backups:
            return None
        restored = _restore_carra2_originals(hash1_dir)
        if restored == len(backups):
            return "restored"
        raise OSError(f"原版缓存还原失败（可能被游戏占用）: {hash1_dir}")
    return _restore_bank(target, keep_backup=keep_backup)


def cleanup_orphan_carra2_backups(active_hashes=None, *, cache_root=None, log=None) -> int:
    """还原没有被任何生效 carra2 引用的孤儿 `__original` 缓存。

    删除 Mod 时如果资源暂时被占用，或用户直接从资源管理器删掉了 Mod 目录，
    对应投放包已经消失，无法再从包反推目标；这里直接扫描 Unity 缓存里的
    `__original` 备份，把不属于任何现存 carra2 包的缓存还原回原版。

    Args:
        active_hashes: 仍然生效的 carra2 包所引用的 `<hash1>` 集合（大小写不敏感）。
        cache_root: Unity 缓存根目录；默认取 :func:`unity_cache_root`。
        log: 可选日志回调。

    Returns:
        实际还原的 bundle 备份数量。
    """
    unresolved = unresolved_carra2_packages()
    if unresolved:
        if log:
            log("[ModForceUninstall] 存在无法解析的资源包，跳过孤儿缓存清理"
                f"（避免误还原仍被引用的资源）: {', '.join(unresolved)}")
        return 0
    pack_hashes, _pack_banks, pack_unresolved = pack_active_targets(mods_dir())
    if pack_unresolved:
        if log:
            log("[ModForceUninstall] 存在无法解析的 pack 目标，跳过孤儿缓存清理"
                "（避免误还原仍被引用的资源）: __loader__.skin_targets")
        return 0
    root = cache_root or unity_cache_root()
    active = {str(name).lower() for name in (active_hashes or set()) if name}
    active.update(pack_hashes)
    if not root or not os.path.isdir(root):
        return 0
    restored = 0
    for name in _listdir_safe(root):
        if name.lower() in active:
            continue
        hash1_dir = os.path.join(root, name)
        if not os.path.isdir(hash1_dir):
            continue
        restored += _restore_carra2_originals(hash1_dir, log=log)
    if restored and log:
        log(f"[ModForceUninstall] 已还原孤儿资源缓存（{restored} 个 bundle）")
    return restored


def uninstall_resource(kind: str, target):
    """对外包装：还原一处资源残留。

    只处理「当前确实存在且有原版备份」的目标；不存在或没有备份时返回 None
    （没有可证明的改写残留）。
    """
    if not _exists(kind, target) or not _has_origin_backup(kind, target):
        return None
    return _uninstall_resource(kind, target)


def uninstall_package_file(path: str):
    """对外包装：还原单个 mod 包（`.carra2` / `.rebank` / `.bank`）改写的资源。

    解析不出目标资源时抛 `ValueError`；目标不存在或没有原版备份时
    `action` 为 None。返回 `{name, path, kind, target, action}`，方便调用方汇总。
    """
    kind, targets = _targets_for(path)
    if not targets:
        raise ValueError("无法解析资源位置")
    action = None
    for target in targets:
        if _exists(kind, target) and _has_origin_backup(kind, target):
            action = _uninstall_resource(kind, target)
    return {
        "name": os.path.basename(path),
        "path": path,
        "kind": kind,
        "target": targets[0],
        "targets": targets,
        "action": action,
    }


def uninstall_launcher_package(mod_name: str):
    """对外包装：撤掉启动器投放到 mod loader 目录里的整个 mod 包。

    这一步与「资源残留」不同：它删的是 `%APPDATA%\\LimbusCompanyMods` 里
    `{mod名}_` 前缀的包副本（`.bank` / `.rebank` / `.src` 标记），并在 mod
    自带 `Uninstaller.bat` 时执行它 —— 也就是 `ModManager.unload_mod` 的全部
    职责。包清理失败不应该回滚已经还原的资源，所以这里只把错误交回调用方。

    返回 `(ok, error)`。投放包仍有残留（例如文件被占用）时返回 `False`，
    调用方必须保留 Mod 源目录，方便用户关闭游戏后重试。
    """
    name = str(mod_name or "").strip()
    try:
        from functions.extension.mod.mod_utils import ModManager
        ModManager().unload_mod(name)
        remaining = _deployed_package_names(name)
        if remaining:
            return False, f"投放目录仍有未清理的文件: {remaining[0]}"
        return True, None
    except Exception as exc:
        return False, str(exc)


def _run_uninstall(items, *, dry_run: bool = False, log=None):
    """对扫描结果逐条执行还原，返回统一的统计结构。

    `log` 是可选的日志回调（传 `print` 就能在启动器终端里看到每一处明细）；
    `removed` 里记录**每个被真正删掉/还原的路径**，方便调用方把
    `7a1078d78aa0ff8cf7d286e67a20c842` 这种缓存目录名回显给用户。
    """
    uninstalled, missing, errors, actions, removed = [], [], [], [], []
    for item in items:
        name = item["name"]
        targets = item.get("targets") or ([item["target"]] if item["target"] else [])

        # 解析不出目标的包保持失败，不能当成「没有要清理的东西」。
        if not targets:
            errors.append({"name": name, "error": "无法解析资源位置"})
            continue

        if not item["exists"]:
            missing.append(name)
            continue

        # 只有存在原版备份（`__original` / `.bank.orig`）的目标才说明确实被
        # Mod 改写；没有备份的目标一律跳过，不能为清理而删除原版资源。
        restorable = [t for t in targets
                      if _exists(item["kind"], t)
                      and _has_origin_backup(item["kind"], t)]
        if not restorable:
            missing.append(name)
            if log:
                log(f"[ModForceUninstall] 跳过 {name}: 未找到原版备份")
            continue

        if dry_run:
            uninstalled.append(name)
            continue

        cleaned = 0
        action = None
        error_count = len(errors)
        for target in restorable:
            try:
                action = _uninstall_resource(
                    item["kind"], target,
                    keep_backup=bool(item.get("keep_backup")),
                )
                if action is None:
                    continue

                cleaned += 1
                removed.append({
                    "name": name,
                    "kind": item["kind"],
                    "action": action,
                    "path": target,
                    "skin_target": item.get("skin_target"),
                })
            except OSError as exc:
                errors.append({"name": name, "error": str(exc)})
                if log:
                    log(f"[ModForceUninstall] 还原失败: {name} ({exc})")
                action = None
                break

        if action is not None:
            if log:
                log(f"[ModForceUninstall] 已还原 Mod 内容: {name}（{cleaned} 个 bundle）")
            actions.append({"name": name, "action": action, "count": cleaned})
            uninstalled.append(name if cleaned == 1 else f"{name}（{cleaned} 处）")
        elif len(errors) == error_count:
            missing.append(name)

    return {
        "ok": not errors,
        "total": len(items),
        "uninstalled": uninstalled,
        "missing": missing,
        "errors": errors,
        "actions": actions,
        "removed": removed,
    }


def force_uninstall_all(*, dry_run: bool = False, log=None):
    """卸载所有 mod 对游戏资源的改写，并清掉无处归属的孤儿缓存/备份。

    `dry_run=True` 只扫描不落盘。返回:
    `{ok, total, uninstalled, missing, errors, actions, removed,
      orphans_cleaned, unity_root, bank_dir}`
    """
    result = _run_uninstall(scan(), dry_run=dry_run, log=log)
    result["orphans_cleaned"] = 0
    if not dry_run:
        try:
            from functions.extension.mod.uninstall import prune_skin_targets
            restored = {r.get("skin_target") for r in result.get("removed") or [] if r.get("skin_target")}
            prune_skin_targets(mods_dir(), restored)
        except Exception as exc:
            if log:
                log(f"[ModForceUninstall] 失效加载状态失败: {exc}")
        try:
            result["orphans_cleaned"] += cleanup_orphan_carra2_backups(
                active_carra2_hashes(), log=log)
        except Exception as exc:
            if log:
                log(f"[ModForceUninstall] 清理孤儿资源缓存失败: {exc}")
        try:
            from functions.extension.mod.mod_utils import ModManager
            result["orphans_cleaned"] += ModManager()._cleanup_orphan_bank_backups(
                active_bank_targets())
        except Exception as exc:
            if log:
                log(f"[ModForceUninstall] 清理孤儿音效备份失败: {exc}")
    result["unity_root"] = unity_cache_root()
    result["bank_dir"] = game_bank_dir()
    return result


def force_uninstall_mod(mod_name: str, *, dry_run: bool = False, log=None):
    """只卸载指定 mod 对游戏资源的改写，不影响其它 mod。

    顺序:
    1. `scan_mod` 只收这个 mod 的包（启动器目录 + APPDATA `{mod名}_` 前缀）；
       如果这个 mod 从未部署（投放目录没有它的包）且没有任何原版备份，
       说明它从未实际改写游戏资源，直接跳过资源处理；
    2. 逐条还原资源（只有存在 `__original` / `.bank.orig` 备份的目标才
       还原；没有备份的目标绝不删除原版资源）；
    3. 资源全部还原成功后，`uninstall_launcher_package` 清掉启动器投放的
       包副本并校验确实没有残留；任一步失败都保留投放包与 Mod 源目录，
       方便关闭游戏后重试。

    `dry_run=True` 只扫描不落盘。返回结构与 `force_uninstall_all` 一致，
    额外带 `mod_name` / `package_cleaned`。
    """
    name = str(mod_name or "").strip()
    items = scan_mod(name)
    if items and name:
        pack_items = [i for i in items if i.get("origin") == "pack"]
        # 只登记在源目录、从未投放且清单里也没有来源记录的 Mod，说明它从未
        # 实际改写游戏资源，删除它时完全不碰游戏资源（残留由孤儿清理处理）。
        if not _mod_has_deployment_evidence(name) and not pack_items:
            if log:
                log(f"[ModForceUninstall] {name} 未部署，跳过游戏资源处理")
            items = []
        else:
            deployed = bool(_deployed_package_names(name))
            has_backup = any(
                item.get("target")
                and _has_origin_backup(item.get("kind"), item.get("target"))
                for item in items
            )
            if not deployed and not has_backup:
                if log:
                    log(f"[ModForceUninstall] {name} 未投放且未发现改写备份，跳过游戏资源处理")
                items = []

        if items:
            # 其它启用中的 Mod 仍共用同一个游戏 bank 时，还原原版后先保留
            # `.bank.orig`：它之后卸载时还需要用这份备份还原。
            active_banks = active_bank_targets(exclude_mod=name)
            for item in items:
                if (item.get("kind") == "rebank"
                        and _bank_key(item.get("target")) in active_banks):
                    item["keep_backup"] = True

    # 第一步：只还原有原版备份的资源。失败时保留投放包与源目录。
    result = _run_uninstall(items, dry_run=dry_run, log=log)
    result["mod_name"] = name
    result["package_cleaned"] = False
    if not dry_run:
        try:
            from functions.extension.mod.uninstall import prune_skin_targets
            restored = {r.get("skin_target") for r in result.get("removed") or [] if r.get("skin_target")}
            prune_skin_targets(mods_dir(), restored)
        except Exception as exc:
            if log:
                log(f"[ModForceUninstall] 失效加载状态失败: {exc}")
    if not dry_run and name:
        if result["ok"]:
            # 第二步：资源已全部还原，再清理投放目录里的包副本并校验无残留。
            ok, error = uninstall_launcher_package(name)
            result["package_cleaned"] = bool(ok)
            if error:
                result["errors"].append({
                    "name": name,
                    "error": f"启动器 mod 包清理失败: {error}",
                })
                result["ok"] = False
        elif log:
            log(f"[ModForceUninstall] {name} 资源还原未完成，保留投放包与源目录以便重试")

    # 只有前面全部成功，才顺手清理已经没有任何投放引用的孤儿残留。
    result["orphans_cleaned"] = 0
    if not dry_run and result["ok"]:
        try:
            result["orphans_cleaned"] += cleanup_orphan_carra2_backups(
                active_carra2_hashes(), log=log)
        except Exception as exc:
            if log:
                log(f"[ModForceUninstall] 清理孤儿资源缓存失败: {exc}")

        try:
            from functions.extension.mod.mod_utils import ModManager
            result["orphans_cleaned"] += ModManager()._cleanup_orphan_bank_backups(
                active_bank_targets())
        except Exception as exc:
            if log:
                log(f"[ModForceUninstall] 清理孤儿音效备份失败: {exc}")
    result["unity_root"] = unity_cache_root()
    result["bank_dir"] = game_bank_dir()
    return result


def _describe(result) -> str:
    """内部describe相关处理。"""
    lines = [
        f"扫描到 {result['total']} 个 mod",
        f"已卸载 {len(result['uninstalled'])} 个",
    ]
    if result["missing"]:
        lines.append(f"资源已不存在 {len(result['missing'])} 个")
    if result["errors"]:
        lines.append(f"失败 {len(result['errors'])} 个")
    return " | ".join(lines)


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    plan = scan()
    for item in plan:
        flag = "存在" if item["exists"] else "缺失"
        print(f"[{item['kind']:7}] {item['source']:8} {flag} {item['name']}")
        print(f"          -> {item['target']}")
    print()
    print(_describe(force_uninstall_all(dry_run=True)))
