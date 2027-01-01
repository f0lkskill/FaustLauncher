import base64
import gc
import glob
import io
import json
import xxhash
import lzma
import os.path
import shutil
import logging
import threading
import time
from pathlib import Path
from typing import Optional
from zipfile import ZipFile

from UnityPy.enums import ClassIDType
from UnityPy.files import SerializedFile, BundleFile, ObjectReader
from UnityPy.files.SerializedFile import SerializedType, LocalSerializedObjectIdentifier, FileIdentifier
from UnityPy.helpers.TypeTreeNode import TypeTreeNode
from UnityPy.streams import EndianBinaryReader, EndianBinaryWriter

from compress import compress_lunartique_mod, TYPE_META_NAME

import UnityPy

import progress


def get_bundle_file(env: UnityPy.Environment) -> BundleFile:
    """从环境里取出 BundleFile (UnityPy 1.25 起 env.file 不再可靠, 可能是 SerializedFile 或 None)"""
    bundle = getattr(env, "file", None)
    if isinstance(bundle, BundleFile):
        return bundle
    for f in env.files.values():
        if isinstance(f, BundleFile):
            return f
    raise ValueError("No BundleFile found in environment")


# 还原阶段容错参数: 句柄可能被刚退出的游戏/杀软短暂占用, 先重试再兜底复制
RESTORE_RETRY = 6
RESTORE_RETRY_DELAY = 0.5


def load_bundle(path: str):
    """加载 bundle —— 关键: 绝不能让 UnityPy 自己去 open(path)。

    WinError 32 的根因就在这里:
      UnityPy.load(<路径>) 内部走 fsspec.open() + EndianBinaryReader_Streamable,
      而 Streamable Reader 会把 bound method 塞进自身 __dict__ (endian setter),
      形成"对象 -> 自己"的引用环; Environment <-> BundleFile.environment 也是环。
      环只能靠循环 GC 回收, refcount 永远归不了零 -> 文件句柄一直挂着。
      加载器全程不 gc, 游戏运行时又几乎不分配对象(gen2 不触发), 于是补丁阶段
      打开的 __original 句柄会一直留到进程结束; 游戏退出后执行
      os.replace(__original, __data) 就报 [WinError 32](实测: 32 = 源文件被占用,
      5 = 目标文件被占用), 还原失败、残留 mod 版 bundle。

    这里自己 open() 读进内存再交给 UnityPy(它只看到 BytesIO, 完全不碰文件句柄),
    with 保证句柄一定关闭; path= 保持依赖解析语义与原来的写法一致。
    """
    with open(path, "rb") as fp:
        data = fp.read()
    return UnityPy.load(io.BytesIO(data), path=os.path.dirname(os.path.abspath(path)))


def replace_file_with_retry(src: str, dst: str, attempts: int = RESTORE_RETRY,
                            delay: float = RESTORE_RETRY_DELAY, copy_fallback: bool = False) -> bool:
    """os.replace 的健壮版本: 先 gc 再重试; 仍失败时可按需退回"复制覆盖"。

    Windows 语义(实测): WinError 32 = 源文件被别的句柄占用, WinError 5 = 目标被占用。
    UnityPy 遗留句柄只能靠循环 GC 释放, 所以每次重试前都 gc 一次;
    copy_fallback 用于还原: 只要备份还能读, 复制覆盖就能把原版内容写回去,
    哪怕备份被别的进程只读占用(只是删不掉)。
    """
    last_error = None
    for _ in range(max(1, attempts)):
        try:
            os.replace(src, dst)
            return True
        except OSError as e:
            last_error = e
            gc.collect()
            time.sleep(delay)

    if not copy_fallback:
        logging.error("重命名 %s -> %s 失败: %s", src, dst, last_error)
        return False

    try:
        shutil.copyfile(src, dst)
        logging.warning("重命名 %s -> %s 失败(%s), 已退回复制覆盖方式还原",
                        os.path.basename(src), os.path.basename(dst), last_error)
        try:
            os.remove(src)
        except OSError as e:
            logging.warning("内容已还原, 但残留备份删不掉(仍被占用): %s (%s)", src, e)
        return True
    except OSError as e:
        logging.error("还原 %s 失败: 重命名失败(%s), 复制覆盖也失败(%s)", dst, last_error, e)
        return False


def bundle_data_paths(appdata: str = os.getenv("APPDATA")):
    """获取游戏数据缓存路径"""
    cache_path = os.path.join(appdata, "../LocalLow/Unity/ProjectMoon_LimbusCompany/*/*/")
    return map(os.path.normpath, glob.glob(cache_path))


def file_digest(file_path):
    """计算文件哈希值"""
    with open(file_path, "rb") as ff:
        xxdigest = xxhash.xxh128()
        while chunk := ff.read(8192):
            xxdigest.update(chunk)

        return xxdigest.hexdigest()


def _detect_lunartique_one(mod_zip: str, thread_name: str = None):
    """单个 zip 转换（供线程调用）"""
    if thread_name:
        progress.thread_update(thread_name, "压缩carra2", os.path.basename(mod_zip))
    try:
        compress_lunartique_mod(mod_zip, mod_zip.replace(".zip", ".carra2"))
        os.remove(mod_zip)
        if thread_name:
            progress.thread_complete(thread_name, f"完成: {os.path.basename(mod_zip)}")
    except Exception as e:
        logging.error("* 错误: %s", e)
        if thread_name:
            progress.thread_error(thread_name, str(e))


def detect_lunartique_mods(mod_zips_root: str, max_threads: int = None):
    """检测并压缩 lunartique 格式的模组 - 多线程版本

    max_threads: 同时处理的最大线程数，None 表示串行（默认）
    """
    mod_zips = sorted(glob.glob(f"{mod_zips_root}/*.zip"))
    if not mod_zips:
        return

    if max_threads is None or max_threads <= 1:
        # 串行模式（兼容原有行为）
        for mod_zip in mod_zips:
            logging.warning("正在压缩 lunartique 格式模组（可能需要一些时间）: %s", mod_zip)
            _detect_lunartique_one(mod_zip)
        return

    # 多线程模式：使用信号量控制并发
    logging.info("使用 %d 个线程并行压缩 lunartique 模组", max_threads)
    semaphore = threading.Semaphore(max_threads)
    threads = []

    for i, mod_zip in enumerate(mod_zips):
        thread_name = f"carra2-{i+1}-{os.path.basename(mod_zip)}"
        progress.thread_start(thread_name, f"压缩 {os.path.basename(mod_zip)}")

        def worker(zip_path=mod_zip, name=thread_name):
            semaphore.acquire()
            try:
                _detect_lunartique_one(zip_path, name)
            finally:
                semaphore.release()

        t = threading.Thread(target=worker, name=thread_name, daemon=True)
        t.start()
        threads.append(t)

    # 等待所有线程完成
    for t in threads:
        t.join()


def mod_file_size(file):
    """获取模组文件大小"""
    try:
        return os.path.getsize(file)
    except:
        return 1 << 64


def _extract_one(mod_zip: str, mod_asset_root: str, thread_name: str = None):
    """单个 carra 提取（供线程调用）"""
    if thread_name:
        progress.thread_update(thread_name, "提取资源", os.path.basename(mod_zip))
    mod_zip = os.path.normpath(mod_zip)
    try:
        with ZipFile(mod_zip) as z:
            logging.info("正在提取 %s", mod_zip)
            z.extractall(mod_asset_root)
        if thread_name:
            progress.thread_complete(thread_name, f"完成: {os.path.basename(mod_zip)}")
    except Exception as e:
        logging.error("处理 %s 时出错: %s", mod_zip, e)
        if thread_name:
            progress.thread_error(thread_name, str(e))


def extract_assets(mod_asset_root: str, mod_zips_root: str, max_threads: int = 1):
    """提取模组资源 - 多线程版本

    max_threads: 同时处理的最大线程数，None 表示串行
    """
    mod_zips = sorted(glob.glob(f"{mod_zips_root}/*.carra*"), key=mod_file_size, reverse=True)
    if not mod_zips:
        return

    if max_threads is None or max_threads <= 1:
        # 串行模式
        for mod_zip in mod_zips:
            _extract_one(mod_zip, mod_asset_root)
    else:
        # 多线程模式
        logging.info("使用 %d 个线程并行提取 carra 资源", max_threads)
        semaphore = threading.Semaphore(max_threads)
        threads = []

        for i, mod_zip in enumerate(mod_zips):
            thread_name = f"carra2-extract-{i+1}-{os.path.basename(mod_zip)}"
            progress.thread_start(thread_name, f"提取 {os.path.basename(mod_zip)}")

            def worker(zip_path=mod_zip, name=thread_name):
                semaphore.acquire()
                try:
                    _extract_one(zip_path, mod_asset_root, name)
                finally:
                    semaphore.release()

            t = threading.Thread(target=worker, name=thread_name, daemon=True)
            t.start()
            threads.append(t)

        for t in threads:
            t.join()

    # 这部分还是串行（重命名操作是文件系统级别，不适合并发）
    for mod_carra in glob.glob(f"{mod_asset_root}/*/*/*"):
        mod_carra_path = Path(mod_carra)
        new_mod_carra = os.path.join(mod_carra_path.parent.parent, mod_carra_path.name)
        os.replace(mod_carra, new_mod_carra)


def cleanup_assets(bundle_data=bundle_data_paths):
    """清理资源文件（把 __original 还原回 __data）

    单个 bundle 失败不再中断整体流程, 也不会向上抛异常
    （旧版一旦 os.replace 报错就直接跳出, 结果 main.cleanup_assets 里
     紧跟在后面的 sound.restore_sound 一起被跳过, 音效也回不去原版）
    """
    logging.info("正在恢复数据")
    failed = []
    for bundle_root in bundle_data():
        bundle_path = os.path.join(bundle_root, "__data")
        new_path = os.path.join(bundle_root, "__original")
        if not os.path.isfile(new_path):
            continue
        try:
            if not _restore_one_bundle(bundle_path, new_path):
                failed.append(bundle_path)
        except Exception:
            logging.exception("恢复 %s 失败", bundle_path)
            failed.append(bundle_path)

    if failed:
        logging.error("有 %d 个 bundle 未能还原为原版文件: %s", len(failed), ", ".join(failed))


def _restore_one_bundle(bundle_path: str, new_path: str) -> bool:
    """还原单个 bundle: 确认 __data 是 mod 版 -> 把 __original 换回去"""
    modded = True
    try:
        env = load_bundle(bundle_path)
        bundle = get_bundle_file(env)
        modded = bundle.version_player == "limbus_modded"
        env = bundle = None      # 断开引用, 下面的 gc 才能真正释放
    except Exception as e:
        logging.warning("检测到损坏的文件 %s: %s（仍按已修改处理）", bundle_path, e)
    # UnityPy 的 reader/environment 是引用环, 只能靠循环 GC 回收; 先把垃圾清掉,
    # 免得自己上一次的加载句柄把同名文件锁住
    gc.collect()

    if not modded:
        try:
            os.remove(new_path)
        except OSError as e:
            logging.warning("删除多余备份 %s 失败: %s", new_path, e)
        return True

    logging.info("正在恢复 %s", bundle_path)
    if replace_file_with_retry(new_path, bundle_path, copy_fallback=True):
        logging.info("已还原原版 bundle: %s", bundle_path)
        return True
    return False


def _load_carra2_type_meta(mod_path: str) -> dict:
    """读取 carra2 附带的类型表。

    Args:
        mod_path: 解包后的单个 bundle 资源目录。

    Returns:
        dict: ``{序列化文件名: 类型表条目}``；旧版 carra2 没有类型表时返回空字典。
    """
    meta_path = os.path.join(mod_path, TYPE_META_NAME)
    try:
        with open(meta_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries = {}
    for entry in data.get("files", []):
        if isinstance(entry, dict) and entry.get("name"):
            entries[entry["name"]] = entry
    return entries


def _hex_bytes(value):
    """把类型表里的十六进制字符串还原成字节。"""
    return bytes.fromhex(value) if value else b""


def _descriptor_signature(desc: dict):
    """返回类型表条目的可比较签名（不含类型树）。"""
    return (
        desc.get("class_id"),
        desc.get("is_stripped_type"),
        desc.get("script_type_index", -1),
        _hex_bytes(desc.get("script_id")),
        _hex_bytes(desc.get("old_type_hash")),
        tuple(desc.get("type_dependencies") or ()),
    )


def _deserialize_serialized_type(desc: dict, version: int, endian: str) -> SerializedType:
    """根据类型表条目重建 UnityPy 的 SerializedType（含类型树）。"""
    serialized_type = SerializedType.__new__(SerializedType)
    serialized_type.class_id = desc["class_id"]
    serialized_type.is_stripped_type = desc.get("is_stripped_type")
    serialized_type.script_type_index = desc.get("script_type_index", -1)
    serialized_type.script_id = _hex_bytes(desc.get("script_id")) or None
    serialized_type.old_type_hash = _hex_bytes(desc.get("old_type_hash")) or None
    deps = desc.get("type_dependencies")
    serialized_type.type_dependencies = tuple(deps) if deps is not None else ()
    tree = desc.get("tree")
    serialized_type.node = (
        TypeTreeNode.parse_blob(
            EndianBinaryReader(base64.b64decode(tree), endian), version
        )
        if tree
        else None
    )
    serialized_type.m_ClassName = None
    serialized_type.m_NameSpace = None
    serialized_type.m_AssemblyName = None
    return serialized_type


def _merge_script_types(serialized_file: SerializedFile, entry: dict) -> None:
    """把 carra2 类型表里新增的脚本类型索引追加到游戏 bundle。

    ``SerializedType.script_type_index`` 指向 ``SerializedFile.script_types``；
    只追加类型、不追加脚本类型时，新增 MonoBehaviour 的脚本索引会越界。
    只有当前脚本类型列表是 Mod 列表的前缀时才追加，避免索引错位。
    """
    meta = entry.get("script_types")
    if not meta:
        return
    current = [
        (item.local_serialized_file_index, item.local_identifier_in_file)
        for item in serialized_file.script_types
    ]
    wanted = [
        (int(item[0]), int(item[1]))
        for item in meta
        if isinstance(item, (list, tuple)) and len(item) >= 2
    ]
    if wanted[:len(current)] != current:
        logging.warning("- carra2 脚本类型表与游戏不一致，跳过脚本类型追加")
        return
    for local_index, local_id in wanted[len(current):]:
        item = LocalSerializedObjectIdentifier.__new__(LocalSerializedObjectIdentifier)
        item.local_serialized_file_index = local_index
        item.local_identifier_in_file = local_id
        serialized_file.script_types.append(item)
    if len(wanted) > len(current):
        logging.info("- 补充 %d 个脚本类型索引", len(wanted) - len(current))


def _merge_externals(serialized_file: SerializedFile, entry: dict) -> None:
    """把 carra2 类型表里新增的外部引用追加到游戏 bundle（前缀一致时）。"""
    meta = entry.get("externals")
    if not meta:
        return
    current = [
        (item.path, item.temp_empty, bytes(item.guid) if item.guid else b"", item.type)
        for item in serialized_file.externals
    ]
    wanted = [
        (item.get("path"), item.get("temp_empty"), _hex_bytes(item.get("guid")), item.get("type"))
        for item in meta
        if isinstance(item, dict) and item.get("path") is not None
    ]
    if wanted[:len(current)] != current:
        logging.warning("- carra2 外部引用表与游戏不一致，跳过外部引用追加")
        return
    for desc in meta[len(current):]:
        item = FileIdentifier.__new__(FileIdentifier)
        item.path = desc.get("path")
        item.temp_empty = desc.get("temp_empty")
        item.guid = _hex_bytes(desc.get("guid"))
        item.type = desc.get("type")
        serialized_file.externals.append(item)
    if len(wanted) > len(current):
        logging.info("- 补充 %d 个外部引用", len(wanted) - len(current))


def _build_type_resolver(serialized_file: SerializedFile, entry: Optional[dict]):
    """为单个序列化文件构建“Mod 类型索引 -> 游戏类型索引”的映射器。

    优先复用游戏 bundle 已有的同签名类型；找不到且索引超出时，把 Mod
    新增类型追加到类型表末尾。返回值是 ``resolve(type_id)`` 函数，无法
    解析时返回 ``None``。
    """
    if not entry:
        return None

    version = int(entry.get("version") or serialized_file.header.version)
    endian = entry.get("endian") or serialized_file.reader.endian
    extra = {
        int(item["index"]): item
        for item in entry.get("types", [])
        if isinstance(item, dict) and "index" in item
    }
    if not extra:
        return None

    signature_to_index = {}
    for index, serialized_type in enumerate(serialized_file.types):
        signature_to_index.setdefault(_type_signature(serialized_type), index)

    cache = {}

    def resolve(type_id: int):
        if type_id in cache:
            return cache[type_id]
        desc = extra.get(type_id)
        if desc is None:
            cache[type_id] = None
            return None

        signature = _descriptor_signature(desc)
        if signature in signature_to_index:
            cache[type_id] = signature_to_index[signature]
            return cache[type_id]

        if serialized_file._enable_type_tree and not desc.get("tree"):
            logging.warning("- 类型表缺少类型树，无法补入类型索引 %d", type_id)
            cache[type_id] = None
            return None
        if version >= 16 and desc.get("class_id") == 114 and not _hex_bytes(desc.get("script_id")):
            logging.warning("- 类型表缺少 MonoBehaviour 脚本标识，无法补入类型索引 %d", type_id)
            cache[type_id] = None
            return None
        if version >= 13 and not _hex_bytes(desc.get("old_type_hash")):
            logging.warning("- 类型表缺少旧类型哈希，无法补入类型索引 %d", type_id)
            cache[type_id] = None
            return None

        try:
            serialized_type = _deserialize_serialized_type(desc, version, endian)
        except Exception:
            logging.exception("- 还原 Mod 新增类型 %d 失败", type_id)
            cache[type_id] = None
            return None

        serialized_file.types.append(serialized_type)
        index = len(serialized_file.types) - 1
        signature_to_index[signature] = index
        cache[type_id] = index
        logging.info("- 补充 Mod 新增类型索引 %d -> %d (class %d)",
                     type_id, index, serialized_type.class_id)
        return index

    return resolve


def _type_signature(serialized_type) -> tuple:
    """返回 SerializedType 的可比较签名（不含类型树）。"""
    return (
        serialized_type.class_id,
        serialized_type.is_stripped_type,
        serialized_type.script_type_index,
        bytes(serialized_type.script_id) if serialized_type.script_id else b"",
        bytes(serialized_type.old_type_hash) if serialized_type.old_type_hash else b"",
        tuple(serialized_type.type_dependencies or ()),
    )


def _apply_carra2_resources(bundle: BundleFile, mod_path: str) -> None:
    """把 carra2 携带的资源节点（.resS/.resource 等）替换进游戏 bundle。

    贴图像素数据保存在 bundle 内部的资源节点里，只替换 Texture2D 对象而不替换
    .resS 时，所有贴图都会丢失。carra2 里同名文件即视为资源节点。
    """
    for entry in os.listdir(mod_path):
        existing = bundle.files.get(entry)
        if existing is None or isinstance(existing, SerializedFile):
            continue
        path = os.path.join(mod_path, entry)
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as fp:
            data = fp.read()
        writer = EndianBinaryWriter()
        writer.flags = getattr(existing, "flags", 0)
        writer.endian = getattr(existing, "endian", ">")
        writer.name = entry
        writer.write(data)
        bundle.files[entry] = writer
        logging.info("- 替换资源节点 %s (%.1f MB)", entry, len(data) / 1048576)


def patch_bundle_asset(env: UnityPy.Environment, mod_path: str):
    """修补游戏资源包"""
    type_meta = _load_carra2_type_meta(mod_path)
    bundle = get_bundle_file(env)
    _apply_carra2_resources(bundle, mod_path)
    for f in bundle.files.values():
        if not isinstance(f, SerializedFile):
            # 同一个 bundle 里除了 CAB 序列化文件, 还会有 .resS/.resource 节点
            # （UnityPy 把它们原样放在 files 里, 类型是 EndianBinaryReader）
            # 旧版这里直接 return: 一旦这些节点排在前面, 整个 bundle 一个对象都不会注入,
            # 表现为"mod 没生效但日志显示修补成功" -> 改成 continue
            # 这是每个带 .resS 的 bundle 都会走到的正常分支, 所以用 INFO, 不用 WARNING 惊吓用户
            logging.info("- 跳过非序列化节点 %s（.resS/.resource 资源节点, 属正常）", type(f).__name__)
            continue

        entry = type_meta.get(f.name)
        if entry:
            _merge_script_types(f, entry)
            _merge_externals(f, entry)
        resolver = _build_type_resolver(f, entry)
        objects = f.objects
        for modded_asset in os.listdir(mod_path):
            try:
                name = modded_asset.split(".")
                path_id = int(name[0])
                type_id = -1
                if len(name) > 1:
                    type_id = int(name[1])
            except ValueError:
                continue

            mod_part_path = os.path.join(mod_path, modded_asset)
            if not os.path.isfile(mod_part_path):
                continue
            if obj := objects.get(path_id):
                if not isinstance(obj, ObjectReader):
                    logging.error("- 对象不是 ObjectReader，什么情况？")
                    continue
                # logging.info("- 正在加载 %s", mod_part_path)
                expected_type = type_id
                if type_id > 0 and resolver:
                    mapped = resolver(type_id)
                    if mapped is not None:
                        expected_type = mapped
                if type_id > 0 and expected_type != obj.type_id:
                    logging.warning("- 资源类型不匹配，原版: %d, 模组: %d, 已跳过", obj.type_id, expected_type)
                    continue
                with open(mod_part_path, "rb") as mf:
                    obj.set_raw_data(lzma.decompress(mf.read(), format=lzma.FORMAT_XZ))
            elif type_id >= 0:
                mapped_type_id = resolver(type_id) if resolver else None
                if mapped_type_id is None:
                    if type_id < len(f.types):
                        # 旧版 carra2 没有类型表；能落在游戏类型表内就按原逻辑使用
                        mapped_type_id = type_id
                    else:
                        logging.warning("- 未知类型索引 %d 对应 %s, 已跳过", type_id, mod_part_path)
                        continue
                serialized_type = f.types[mapped_type_id]
                # logging.info("- 添加未使用的模组资源类型 %d: %s", type_id, mod_part_path)
                with open(mod_part_path, "rb") as mf:
                    data = lzma.decompress(mf.read(), format=lzma.FORMAT_XZ)
                obj = ObjectReader(
                    assets_file=f,
                    reader=f.reader,
                    path_id=path_id,
                    type_id=mapped_type_id,
                    serialized_type=serialized_type,
                    class_id=serialized_type.class_id,
                    type=ClassIDType(serialized_type.class_id),
                    byte_start=0,
                    byte_size=len(data),
                    is_destroyed=None,
                    is_stripped=None,
                )
                obj.set_raw_data(data)
                objects[path_id] = obj



def _patch_one_bundle(bundle_root: str, mod_asset_root: str, thread_name: str = None):
    """修补单个 bundle - 多线程 worker"""
    try:
        bundle_root_path = Path(bundle_root)
        mod_path = os.path.join(mod_asset_root, bundle_root_path.parent.name)
        if not os.path.isdir(mod_path):
            if thread_name:
                progress.thread_complete(thread_name, "无对应 mod 资源，跳过")
            return

        bundle_path = os.path.join(bundle_root, "__data")
        new_path = os.path.join(bundle_root, "__original")
        os.chmod(bundle_path, 0o777)
        if thread_name:
            progress.thread_update(thread_name, "备份", os.path.basename(bundle_path))
        logging.info("已备份 %s", bundle_path)
        had_backup = os.path.isfile(new_path)
        pre_patch_path = bundle_path + ".prepatch"
        if had_backup:
            # 已有 __original（例如 pack 皮肤路线建立）：保留备份，从当前
            # __data（含 pack 层）继续叠加传统 carra2 修改。
            shutil.copy2(bundle_path, pre_patch_path)
            load_path = bundle_path
        else:
            os.replace(bundle_path, new_path)
            load_path = new_path

        try:
            if thread_name:
                progress.thread_update(thread_name, "UnityPy 加载", os.path.basename(bundle_path))
            logging.info("正在修补 %s", bundle_path)
            # 用 load_bundle 而不是 UnityPy.load(路径): 后者会留下一个直到进程结束
            # 都回收不掉的文件句柄, 导致游戏退出后还原 __original 报 WinError 32
            env = load_bundle(load_path)
            patch_bundle_asset(env, mod_path)

            bundle = get_bundle_file(env)
            bundle.version_player = "limbus_modded"
            if thread_name:
                progress.thread_update(thread_name, "保存", os.path.basename(bundle_path))
            with open(bundle_path, "wb") as out:
                out.write(bundle.save(packer="original"))
            logging.info("\u001b[92m* 修补完成 %s (%d) -> %s (%d)\u001b[0m", file_digest(load_path), os.path.getsize(load_path),
                         file_digest(bundle_path), os.path.getsize(bundle_path), stacklevel=100)
            if thread_name:
                progress.thread_complete(thread_name, f"完成: {os.path.basename(bundle_path)}")
        except Exception:
            logging.exception("修补 %s 失败, 正在回滚", bundle_path)
            if had_backup:
                if os.path.isfile(pre_patch_path):
                    replace_file_with_retry(pre_patch_path, bundle_path, attempts=3, delay=0.2)
            elif os.path.isfile(new_path):
                try:
                    if os.path.isfile(bundle_path):
                        os.remove(bundle_path)
                except OSError as e:
                    logging.warning("回滚时删除残缺的 %s 失败: %s", bundle_path, e)
                replace_file_with_retry(new_path, bundle_path, attempts=3, delay=0.2)
            if thread_name:
                progress.thread_error(thread_name, "修补失败，已回滚")
            raise
        finally:
            try:
                if os.path.isfile(pre_patch_path):
                    os.remove(pre_patch_path)
            except OSError:
                pass
            # UnityPy 的对象图(Environment <-> BundleFile.environment)是引用环,
            # refcount 回收不掉: 不主动 gc 会把整个 bundle(几十 MB)内存挂到进程结束
            env = bundle = None
            gc.collect()
    except Exception as e:
        if thread_name:
            progress.thread_error(thread_name, str(e))
        raise


def patch_assets(mod_asset_root: str, bundle_data=bundle_data_paths, max_threads: int = None):
    """修补资源文件 - 多线程版本

    不同的 bundle 之间相互独立（不同 cache 目录），可并行处理。
    max_threads: 同时处理的最大线程数，None 表示串行
    """
    # 先把总控线程注册上，确保 GUI 在 data 阶段一定能看见
    progress.thread_start("data-patch-main", "扫描并修补 data 资源")

    bundle_roots = [b for b in bundle_data()
                    if os.path.isdir(os.path.join(mod_asset_root, Path(b).parent.name))]

    # 诊断日志
    logging.info("patch_assets: max_threads=%s, bundle_roots count=%d, roots=%s", max_threads, len(bundle_roots), bundle_roots[:5])

    if not bundle_roots:
        progress.thread_complete("data-patch-main", "无可修补的 bundle")
        return

    if max_threads is None or max_threads <= 1 or not bundle_roots:
        # 串行模式
        progress.thread_update("data-patch-main", "串行修补", f"{len(bundle_roots)} 个 bundle")
        for bundle_root in bundle_roots:
            _patch_one_bundle(bundle_root, mod_asset_root)
        progress.thread_complete("data-patch-main", f"串行完成 {len(bundle_roots)} 个")
        return

    # 多线程模式
    logging.info("使用 %d 个线程并行修补 %d 个 bundle", max_threads, len(bundle_roots))
    progress.thread_update("data-patch-main", "并行修补", f"{len(bundle_roots)} 个 bundle，{max_threads} 线程")
    semaphore = threading.Semaphore(max_threads)
    threads = []
    failed = []
    failed_lock = threading.Lock()

    for i, bundle_root in enumerate(bundle_roots):
        bundle_root_norm = bundle_root.rstrip("/\\")
        bundle_name = os.path.basename(bundle_root_norm)
        thread_name = f"data-{i+1}-{bundle_name}"

        def worker(b_path=bundle_root_norm, name=thread_name):
            # 进入 worker 才注册线程：保证 GUI 看到的是真正在跑的线程
            progress.thread_start(name, f"修补 {os.path.basename(b_path)}")
            semaphore.acquire()
            try:
                _patch_one_bundle(b_path, mod_asset_root, name)
            except Exception as e:
                # 旧版这里只 pass, 失败不往上报: 现在收集起来, 任一失败即整体失败
                logging.error("修补 %s 失败: %s", b_path, e)
                with failed_lock:
                    failed.append(e)
            finally:
                semaphore.release()

        t = threading.Thread(target=worker, name=thread_name, daemon=True)
        t.start()
        threads.append(t)

    # 收集异常，任一失败即整体失败
    for t in threads:
        t.join()

    if failed:
        progress.thread_error("data-patch-main", f"{len(failed)} 个 bundle 失败")
        raise failed[0]
    progress.thread_complete("data-patch-main", f"全部完成 {len(bundle_roots)} 个")