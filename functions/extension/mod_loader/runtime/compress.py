"""把 lunartime 模组包压缩成 carra2 容器。

carra2 只保存与 Uninstallation 有差异的对象原始数据，文件名为
``<bundle哈希>/<bundle文件名>/<对象ID>.<类型索引>``。

从 2026-12 起，压缩时会把 Mod bundle 的完整序列化类型表写入同一 bundle
目录下的 ``__carra2_types.json``；loader 修补时按签名匹配游戏已有类型，
匹配不到的追加到游戏 bundle，否则新增对象会因“未知类型索引”被跳过。
"""

import base64
import json
import logging
import lzma
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

import UnityPy
from UnityPy.files import SerializedFile, BundleFile
from UnityPy.streams import EndianBinaryWriter
from xxhash import xxh128


TYPE_META_NAME = "__carra2_types.json"


def scan_lunartique_mod_root(zip_file: ZipFile) -> str:
    names = set()
    for name in zip_file.namelist():
        name_parts = name.split("/")
        while name_parts:
            name_part = "/".join(name_parts)
            names.add(name_part)
            name_parts.pop()

    for root in names:
        if f"{root}/Uninstallation" in names and f"{root}/Installation" in names:
            return root

    raise Exception("Root folder for installation folder and uninstallation folder not found")


def scan_lunartique_data(zip_path: ZipFile, data_folder: str) -> set[str]:
    root = scan_lunartique_mod_root(zip_path)
    names = set()
    for name in zip_path.namelist():
        if name.startswith(f"{root}/{data_folder}/") and name.endswith("/__data"):
            names.add(name)
    return names


def _dump_type_tree(node, version, endian):
    """把类型树序列化成 Unity 的 blob 字节（base64），供 loader 还原。"""
    if node is None:
        return None
    writer = EndianBinaryWriter(endian=endian)
    node.dump_blob(writer, version)
    return base64.b64encode(writer.bytes).decode("ascii")


def _iter_serialized_files(env):
    """遍历环境里的序列化文件（BundleFile 内部的也算）。"""
    for f in env.files.values():
        if isinstance(f, SerializedFile):
            yield f
        elif isinstance(f, BundleFile):
            for child in f.files.values():
                if isinstance(child, SerializedFile):
                    yield child


def _get_bundle(env):
    """从环境里取出 BundleFile；没有则返回 None。"""
    for f in env.files.values():
        if isinstance(f, BundleFile):
            return f
    return None


def _collect_resource_digests(env):
    """收集 bundle 内资源节点（.resS/.resource 等）的大小和哈希。"""
    bundle = _get_bundle(env)
    if not bundle:
        return {}
    result = {}
    for name, node in bundle.files.items():
        if isinstance(node, SerializedFile):
            continue
        data = node.bytes
        result[name] = (len(data), xxh128(data).digest())
    return result


def _collect_type_meta(env):
    """收集 Mod bundle 的完整类型表，供 loader 按签名映射/补入。

    这里不能只存“相对包内 Uninstallation 新增”的类型：Uninstallation 是作者
    打包时的游戏版本，和用户当前游戏版本的类型表可能不同，按用户游戏判断
    才准确。loader 会用签名匹配已有类型，匹配不到的才追加。

    Args:
        env: 已加载的 Mod bundle 环境。

    Returns:
        dict: 可直接写入 ``__carra2_types.json`` 的元数据。
    """
    files = []
    for f in _iter_serialized_files(env):
        version = f.header.version
        endian = f.reader.endian
        types = []
        for index, t in enumerate(f.types):
            types.append({
                "index": index,
                "class_id": t.class_id,
                "is_stripped_type": t.is_stripped_type,
                "script_type_index": t.script_type_index,
                "script_id": t.script_id.hex() if t.script_id else None,
                "old_type_hash": t.old_type_hash.hex() if t.old_type_hash else None,
                "type_dependencies": list(t.type_dependencies) if t.type_dependencies else None,
                "tree": _dump_type_tree(t.node, version, endian),
            })
        if types:
            files.append({
                "name": f.name,
                "version": version,
                "endian": endian,
                "type_tree": bool(f._enable_type_tree),
                "types": types,
                "script_types": [
                    [s.local_serialized_file_index, s.local_identifier_in_file]
                    for s in f.script_types
                ],
                "externals": [
                    {
                        "path": e.path,
                        "temp_empty": e.temp_empty,
                        "guid": e.guid.hex() if e.guid else None,
                        "type": e.type,
                    }
                    for e in f.externals
                ],
            })
    return {"format": 1, "files": files}


def compress_lunartique_mod(zip_path: str, output: str):
    with ZipFile(zip_path, "r") as root:
        vanilla_dict = {}
        vanilla_resources = {}
        vanilla_paths = scan_lunartique_data(root, "Uninstallation")
        if len(vanilla_paths) == 0:
            raise Exception("No asset files found")

        for vanilla_path in vanilla_paths:
            parts = vanilla_path.split("/")[-3:]
            with root.open(vanilla_path, "r") as f:
                env = UnityPy.load(f)
                vanilla_resources["/".join(parts[:2])] = _collect_resource_digests(env)

                for obj in env.objects:
                    data = obj.get_raw_data()
                    parts[2] = str(obj.path_id)
                    vanilla_dict["/".join(parts)] = xxh128(data).digest()

        with ZipFile(output, "w", compression=ZIP_STORED) as z:
            for modded_path in map(lambda s: s.replace("Uninstallation", "Installation"), vanilla_paths):
                parts = modded_path.split("/")[-3:]
                bundle_key = "/".join(parts[:2])
                with root.open(modded_path, "r") as f:
                    env = UnityPy.load(f)
                    type_meta = _collect_type_meta(env)
                    meta_written = False

                    # 资源节点独立于对象判断：同尺寸贴图替换时对象数据可能完全一致，
                    # 只有 .resS 内容变了，不能漏掉。
                    bundle = _get_bundle(env)
                    include_all_objects = False
                    if bundle:
                        base_res = vanilla_resources.get(bundle_key, {})
                        for res_name, node in list(bundle.files.items()):
                            if isinstance(node, SerializedFile):
                                continue
                            data = node.bytes
                            signature = (len(data), xxh128(data).digest())
                            if base_res.get(res_name) == signature:
                                continue
                            logging.info("* Writing resource %s (%.1f MB)",
                                         res_name, len(data) / 1048576)
                            z.writestr(f"{bundle_key}/{res_name}", data,
                                       compress_type=ZIP_DEFLATED)
                            include_all_objects = True
                            del data

                    for obj in env.objects:
                        data = obj.get_raw_data()
                        parts[2] = str(obj.path_id)
                        key = "/".join(parts)
                        if not include_all_objects and vanilla_dict.get(key) == xxh128(data).digest():
                            continue
                        if key not in vanilla_dict:
                            logging.info("* New object found: %s", "/".join(parts))
                        if type_meta["files"] and not meta_written:
                            z.writestr(
                                f"{bundle_key}/{TYPE_META_NAME}",
                                json.dumps(type_meta, ensure_ascii=False, separators=(",", ":")),
                                compress_type=ZIP_DEFLATED,
                            )
                            meta_written = True
                        key += f".{obj.type_id}"
                        with z.open(key, "w") as z_f:
                            logging.info("* Writing %s", key)
                            z_f.write(lzma.compress(data, preset=9, format=lzma.FORMAT_XZ))
