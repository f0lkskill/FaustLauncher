import glob
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import zipfile
from argparse import Namespace

if __package__:
    from . import rebank
    from .fmodbank import FmodDlls, default_cpu_threads, bank_integrity_problem
    from . import progress
else:
    import rebank
    from fmodbank import FmodDlls, default_cpu_threads, bank_integrity_problem
    import progress

if sys.stdout is None:
    # 没有控制台时给个能吞掉任何字符的流(locale 编码的 devnull 在 cp950 机器上写中文会抛异常)
    sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
if sys.stderr is None:
    sys.stderr = sys.stdout

ORIG_SUFFIX = ".bank.orig"
# 启动器写的"当前登记的 mod 附属文件"清单(用于同名 bank 的应用优先级)
MANIFEST_NAME = "launcher_manifest.json"
# 旧版 <目标 rebank>.src 标记: 仅用于迁移后删除, 新版本不再写入
STAMP_SUFFIX = ".src"

# 多线程转换时, 构建信息写回清单需要串行, 避免互相覆盖
_manifest_lock = threading.Lock()


def _stat_key(path: str):
    """返回文件 `[大小, 修改时间]`；文件不存在时返回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _record_rebank_build(mod_folder: str, rebank_path: str, bank_path: str,
                         result: str) -> None:
    """把差分包构建信息写回启动器清单里对应的 `.rebank` 条目。

    Args:
        mod_folder: 投放目录。
        rebank_path: 差分包的完整路径，其文件名就是清单里的 key。
        bank_path: 构建这个差分所用的源 bank；若源 bank 已被改名/删除，
            传入仍能代表源内容的路径。
        result: `rebank`（已生成差分）或 `same`（与原版一致，无需差分）。
    """
    source_key = _stat_key(bank_path)
    if source_key is None:
        return
    name = os.path.basename(rebank_path)
    with _manifest_lock:
        path = os.path.join(mod_folder, MANIFEST_NAME)
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        entry = data.get(name)
        if not isinstance(entry, dict) or entry.get("derived") != "rebank":
            return
        entry["built_from"] = source_key
        entry["result"] = result
        entry["fingerprint"] = _stat_key(rebank_path)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            logging.warning("写入启动器清单失败 %s: %s", name, e)


def _remove_legacy_stamp(mod_folder: str, stem: str) -> None:
    """删除旧版 `.rebank.src` 标记（迁移后不再需要）。"""
    try:
        os.remove(os.path.join(mod_folder, stem + ".rebank" + STAMP_SUFFIX))
    except OSError:
        pass


def _drop_manifest_entry(mod_folder: str, name: str) -> None:
    """从启动器清单里移除一个已经不存在的投放文件条目。

    Args:
        mod_folder: 投放目录。
        name: 要移除的投放文件名（例如已被删除的 `.bank`）。
    """
    with _manifest_lock:
        path = os.path.join(mod_folder, MANIFEST_NAME)
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or name not in data:
            return
        data.pop(name, None)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            logging.warning("移除清单条目失败 %s: %s", name, e)


def _atomic_copy(src: str, dst: str) -> None:
    """先写同目录临时文件再 os.replace，避免中途失败留下半截文件。

    旧版直接用 shutil.copy*，复制被打断（进程被杀/断电/占用）时会把目标文件
    截断成半截；之后 .orig 备份/恢复又会把这个半截文件来回覆盖。
    """
    dst_abs = os.path.abspath(dst)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(dst_abs) + ".", suffix=".tmp", dir=dst_dir)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        if os.path.exists(dst_abs):
            try:
                os.chmod(dst_abs, 0o777)
            except OSError:
                pass
        os.replace(tmp, dst_abs)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def sound_folder(game_path: str):
    """获取音效文件夹路径"""
    return os.path.join(game_path, "LimbusCompany_Data/StreamingAssets/Assets/Sound/FMODBuilds/Desktop")


def _read_launcher_manifest(mod_folder: str):
    """读取启动器写的 manifest，返回 {文件名: True}；没有清单时返回 None。

    新格式顶层就是「文件名 -> 条目」，`__meta__` / `__loader__` 是保留键。
    清单里是启动器/Mod管理器当前登记的文件名，用于决定同名音频的应用优先级：
    登记的 mod 最后写入（最终生效），没登记的残留文件先写（会被覆盖）。
    """
    path = os.path.join(mod_folder, MANIFEST_NAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:   # 清单可能带 BOM
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("package"), (list, tuple)) or \
            isinstance(data.get("manual"), (list, tuple)):
        # 旧格式：启动器会很快重写，这里按旧字段读取，避免把字段名当成文件
        names = []
        for key in ("package", "manual"):
            value = data.get(key)
            if isinstance(value, (list, tuple)):
                names.extend(str(n) for n in value)
        return {name: True for name in names} if names else None
    names = [str(name) for name in data if not name.startswith("__")]
    return {name: True for name in names} if names else None


def strip_suffix_number(name: str):
    """去掉名字末尾的数字（同名 mod 的 1,2,3... 序列后缀）"""
    m = re.match(r"^(.*?)(\d+)$", name)
    return m.group(1) if m else name


def suffix_number(name: str):
    """名字末尾的数字；没有数字的按 0（最先应用）"""
    m = re.match(r"^(.*?)(\d+)$", name)
    return int(m.group(2)) if m else 0


def _existing_bank_name(target_folder: str, candidate: str):
    """按不区分大小写返回游戏目录中的实际 bank 文件名。"""
    wanted = candidate.lower()
    try:
        for name in os.listdir(target_folder):
            if name.lower() == wanted and name.lower().endswith(".bank"):
                return name
    except OSError:
        pass
    return None


def _rebank_config_info(path: str) -> dict:
    """读取 .rebank 内的 rebank.json；损坏或缺失时返回空字典。"""
    try:
        with zipfile.ZipFile(path) as archive:
            config_name = next(
                (name for name in archive.namelist()
                 if name.replace("\\", "/").lower().rsplit("/", 1)[-1] == rebank.CONFIG_NAME),
                None,
            )
            if not config_name:
                return {}
            config = json.loads(archive.read(config_name).decode("utf-8-sig"))
            return config if isinstance(config, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError, zipfile.BadZipFile):
        return {}


def _rebank_base_bank(rebank_path: str):
    """从 .rebank(zip) 的 rebank.json 读取 base_bank。"""
    if not rebank_path or not os.path.isfile(rebank_path):
        return None
    try:
        with zipfile.ZipFile(rebank_path) as archive:
            config_name = next(
                (name for name in archive.namelist()
                 if name.replace("\\", "/").lower().rsplit("/", 1)[-1] == rebank.CONFIG_NAME),
                None,
            )
            if not config_name:
                return None
            config = json.loads(archive.read(config_name).decode("utf-8-sig"))
            base_bank = str(config.get("base_bank") or "").strip()
            if not base_bank:
                return None
            return base_bank if base_bank.lower().endswith(".bank") else base_bank + ".bank"
    except (OSError, ValueError, UnicodeDecodeError, zipfile.BadZipFile):
        return None


def _bank_name_candidates(stem: str):
    """生成新旧命名均可识别的原 bank 候选名。"""
    candidates = [stem]
    voice_pos = stem.lower().find("voice")
    if voice_pos >= 0:
        candidates.append(stem[voice_pos:])
    for candidate in list(candidates):
        stripped = strip_suffix_number(candidate)
        if stripped and stripped != candidate:
            candidates.append(stripped)
    return list(dict.fromkeys(candidates))


def resolve_original_bank(game_path: str, mod_bank_name: str, mod_path=None, sound_dir=None):
    """根据 mod bank/rebank 文件名解析对应原版 bank 文件名（游戏目录内）。

    sound_dir: 直接指定 FMODBuilds/Desktop, 打包模式不需要传 game_path。
    """
    target_folder = sound_dir or sound_folder(game_path)
    base = os.path.basename(mod_bank_name)
    low = base.lower()
    if low.endswith(".bank"):
        stem = base[:-5]
    elif low.endswith(".rebank"):
        stem = base[:-7]
    else:
        stem = base
    if low.endswith(".rebank"):
        configured = _rebank_base_bank(mod_path or mod_bank_name)
        if configured:
            resolved = _existing_bank_name(target_folder, os.path.basename(configured))
            if resolved:
                return resolved

    candidates = _bank_name_candidates(stem)
    for candidate in candidates:
        resolved = _existing_bank_name(target_folder, candidate + ".bank")
        if resolved:
            return resolved

    try:
        names = [name for name in os.listdir(target_folder) if name.lower().endswith(".bank")]
    except OSError:
        names = []
    matches = [name for name in names if any(
        candidate.lower().endswith(name[:-5].lower()) for candidate in candidates
    )]
    if matches:
        return max(matches, key=len)
    return None


class _LogTee:
    """把 rebank 工具的控制台输出转发进本加载器的 logging"""

    def __init__(self, thread_name=None):
        self.thread_name = thread_name

    def write(self, text):
        line = text.rstrip("\r\n")
        if line and "[Processed " not in line:
            if self.thread_name:
                progress.thread_update(self.thread_name, "处理中", line[:80])
            logging.info(line)

    def flush(self):
        pass

    def close(self):
        pass


def _make_log(thread_name=None):
    log = rebank.Logger()
    log._files.append(_LogTee(thread_name))
    return log


def _is_rebank_archive(path: str) -> bool:
    """判断文件是否其实是 rebank 包（ZIP 内含 rebank.json）。

    旧 Mod 里存在把 .rebank 直接改名成 .bank 的写法，按原版 bank 解析会失败；
    这里先识别出来，交给差分流程处理。

    Args:
        path: 待检测的文件路径。

    Returns:
        文件是含 rebank.json 的 ZIP 包时返回 True。
    """
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            if fh.read(2) != b"PK":
                return False
        with zipfile.ZipFile(path) as archive:
            return any(
                name.replace("\\", "/").lower().rsplit("/", 1)[-1] == rebank.CONFIG_NAME
                for name in archive.namelist()
            )
    except (OSError, zipfile.BadZipFile):
        return False


def _adopt_zip_bank(path: str):
    """把扩展名为 .bank、内容却是 rebank 包的文件改名为 .rebank。

    改名前后文件内容一致，因此直接写入 .src 版本标记；启动器据此就不会
    再重复投放同一个 .bank。

    Args:
        path: 投放目录里的 .bank 文件。

    Returns:
        改名为 .rebank 后的路径；不是 rebank 包或改名失败时返回 None。
    """
    if not path.lower().endswith(".bank") or not _is_rebank_archive(path):
        return None
    folder = os.path.dirname(path)
    stem = os.path.basename(path)[:-5]
    rebank_path = os.path.join(folder, stem + ".rebank")
    try:
        os.replace(path, rebank_path)
    except OSError as e:
        logging.warning("把 %s 按 rebank 包处理失败: %s", os.path.basename(path), e)
        return None
    _drop_manifest_entry(folder, os.path.basename(path))
    _record_rebank_build(folder, rebank_path, rebank_path, "rebank")
    _remove_legacy_stamp(folder, stem)
    logging.info("发现扩展名为 .bank 的 rebank 包，已按差分处理: %s",
                 os.path.basename(rebank_path))
    return rebank_path


def _rebank_rule_outdated(path: str) -> bool:
    """差分是否由旧版判定规则生成（没有 rule 字段视为旧版；读不出来就不管）"""
    try:
        cfg, _ = rebank.read_rebank_info(path)
    except Exception:
        return False
    if not cfg:
        return False
    return cfg.get("rule") != rebank.RULE_VERSION


def _compare_to_rebank(dlls, orig_path, mod_bank, rebank_path, name, thread_name=None):
    """rebank compare：生成 .rebank 差分包（与原版文件对照）"""
    log = _make_log(thread_name)
    try:
        args = Namespace(
            original=orig_path, modded=mod_bank, output=rebank_path,
            name=name, version=None, author="", desc="",
            work_dir=None, log=None, dll_dir=None,
        )
        rebank.cmd_compare(args, dlls, log)
    finally:
        log.close()
        log_file = os.path.splitext(rebank_path)[0] + ".log"
        if os.path.isfile(log_file):
            try:
                os.remove(log_file)
            except OSError:
                pass


def process_sounds(mod_folder: str, game_path: str, dlls, max_threads: int = None):
    """运行时处理所有 mod bank - 多线程版本

    max_threads: 同时处理的最大线程数，None 表示串行
    """
    stats = {
        "ok": True, "targets": 0, "applied": 0, "failed": [],
        "skipped": [], "bank_to_convert": 0, "rebank_apply": 0,
        "dll_dir": getattr(dlls, "dir", ""),
    }
    target_folder = sound_folder(game_path)
    logging.info("[音效] 开始处理音效 | 投放目录=%s", mod_folder)
    logging.info("[音效] 游戏原版音效目录=%s", target_folder)
    logging.info("[音效] 原生库目录=%s", getattr(dlls, "dir", "(未知)"))
    if not os.path.isdir(target_folder):
        message = f"找不到游戏音效目录: {target_folder}"
        logging.error("[音效] %s", message)
        stats["ok"] = False
        stats["error"] = message
        return stats

    banks = []
    for mod_bank in sorted(glob.glob(os.path.join(mod_folder, "*.bank"))):
        if _adopt_zip_bank(mod_bank):
            continue
        banks.append(mod_bank)
    rebanks = sorted(glob.glob(os.path.join(mod_folder, "*.rebank")))
    if not banks and not rebanks:
        logging.info("[音效] 投放目录没有 .bank/.rebank 文件，跳过音效处理。")
        return stats

    stats["bank_to_convert"] = len(banks)
    stats["rebank_apply"] = len(rebanks)
    logging.info("[音效] 发现待转换 .bank %d 个，现成 .rebank 差分 %d 个", len(banks), len(rebanks))
    for mod_bank in banks:
        logging.info("[音效]   待转换 bank: %s", os.path.basename(mod_bank))
    for rebank_path in rebanks:
        logging.info("[音效]   待应用差分: %s", os.path.basename(rebank_path))

    progress.stage(5, "处理音效差分")
    rebanks_by_target = {}
    applied = set()
    manifest = _read_launcher_manifest(mod_folder)
    if manifest:
        logging.info("已读取启动器清单: 登记文件 %d 个（同一原版 bank 的多个 mod，以启动器登记的最后应用、最终生效）",
                     len(manifest))

    use_multithread = max_threads is not None and max_threads > 1
    semaphore = threading.Semaphore(max_threads) if use_multithread else None
    compare_threads = []
    compare_lock = threading.Lock()

    # ) 新放入的 .bank: 先转成 .rebank 差分 (成功后删除原 bank)
    def _process_one_bank(mod_bank):
        """处理单个 bank（compare 阶段）"""
        base = os.path.basename(mod_bank)
        stem = base[:-5] if base.lower().endswith(".bank") else base
        orig = resolve_original_bank(game_path, base, mod_bank)

        thread_name = f"rebank-{stem}"
        if use_multithread:
            progress.thread_start(thread_name, f"转换 {base}")
            semaphore.acquire()
        try:
            if orig is None:
                logging.warning("跳过 %s: 游戏音效目录找不到对应原版 bank（含去掉末尾数字后）", base)
                with compare_lock:
                    stats["skipped"].append(base)
                if use_multithread:
                    progress.thread_complete(thread_name, f"跳过: 找不到原版 bank")
                return

            orig_path = os.path.join(target_folder, orig)
            rebank_path = os.path.join(mod_folder, stem + ".rebank")
            if os.path.isfile(rebank_path) and _rebank_rule_outdated(rebank_path):
                # 旧版只比时长，会漏掉"换了音频但长度一样"的文件；有源 bank 就直接重建
                logging.warning("差分 %s 由旧判定规则生成，丢弃并用源 bank 重新生成", os.path.basename(rebank_path))
                try:
                    os.remove(rebank_path)
                except OSError as e:
                    logging.warning("删除旧差分 %s 失败: %s", os.path.basename(rebank_path), e)

            if os.path.isfile(rebank_path):
                logging.info("已存在差分 %s，跳过生成，直接复用", os.path.basename(rebank_path))
                progress.stage(5, "复用差分: %s" % os.path.basename(rebank_path))
                _record_rebank_build(mod_folder, rebank_path, mod_bank, "rebank")
                _remove_legacy_stamp(mod_folder, stem)
            else:
                try:
                    logging.info("生成差分: %s 对照 %s", base, orig)
                    progress.stage(5, "生成差分: %s" % base)
                    if use_multithread:
                        progress.thread_update(thread_name, "生成差分", f"对照 {orig}")
                    _compare_to_rebank(dlls, orig_path, mod_bank, rebank_path, stem, thread_name if use_multithread else None)
                except Exception as e:
                    logging.warning("生成差分失败 %s -> %s: %s", base, orig, e)
                    with compare_lock:
                        stats["skipped"].append(base)
                    if use_multithread:
                        progress.thread_error(thread_name, str(e))
                    return
                if not os.path.isfile(rebank_path):
                    logging.warning("跳过 %s: 与原版音频完全一致，无需差分", base)
                    with compare_lock:
                        stats["skipped"].append(base)
                    # 记录已处理版本：启动器下次不会再重复复制这个 bank
                    _record_rebank_build(mod_folder, rebank_path, mod_bank, "same")
                    _remove_legacy_stamp(mod_folder, stem)
                    if use_multithread:
                        progress.thread_complete(thread_name, "无差异")
                    return
                # 先记标记再删源 bank（标记 = 该版本的源文件指纹）
                _record_rebank_build(mod_folder, rebank_path, mod_bank, "rebank")
                _remove_legacy_stamp(mod_folder, stem)
                try:
                    os.remove(mod_bank)
                    logging.info("已删除已转换的 bank: %s", base)
                    _drop_manifest_entry(mod_folder, os.path.basename(mod_bank))
                except OSError as e:
                    logging.warning("删除已转换 bank %s 失败: %s", base, e)

            with compare_lock:
                if rebank_path not in applied:
                    applied.add(rebank_path)
                    # rank: 2 = 启动器登记的 mod, 1 = 本次新转换的 bank, 0 = 未登记的残留文件
                    if manifest and (base in manifest or os.path.basename(rebank_path) in manifest):
                        rank = 2
                    else:
                        rank = 1
                    rebanks_by_target.setdefault(orig, []).append((suffix_number(stem), rebank_path, base, rank))

            if use_multithread:
                progress.thread_complete(thread_name, f"已生成 {os.path.basename(rebank_path)}")
        finally:
            if use_multithread:
                semaphore.release()

    if use_multithread:
        logging.info("使用 %d 个线程并行处理 bank 差分生成", max_threads)
        for mod_bank in banks:
            t = threading.Thread(target=_process_one_bank, args=(mod_bank,), daemon=True)
            t.start()
            compare_threads.append(t)
        for t in compare_threads:
            t.join()
    else:
        for mod_bank in banks:
            _process_one_bank(mod_bank)

    # ) 已存在的 .rebank -> 直接应用
    for rebank_path in rebanks:
        if rebank_path in applied:
            continue
        name = os.path.basename(rebank_path)
        stem = name[:-len(".rebank")] if name.lower().endswith(".rebank") else name
        orig = resolve_original_bank(game_path, name, rebank_path)
        cfg = _rebank_config_info(rebank_path)
        base_declared = str(cfg.get("base_bank") or "").strip()
        rule = str(cfg.get("rule") or "").strip()
        count = cfg.get("count", "?")
        if orig is None:
            logging.warning(
                "[音效] 跳过差分 %s: 游戏音效目录找不到对应原版 bank（base_bank=%s）",
                name, base_declared or "未声明")
            stats["skipped"].append(name)
            continue
        logging.info(
            "[音效] 解析差分 %s -> 原版 %s（base_bank=%s，音频 %s 项，规则=%s）",
            name, orig, base_declared or "未声明", count, rule or "未标记")
        if cfg and rule != rebank.RULE_VERSION:
            logging.warning("%s 没有规则标记（可能是旧版工具生成的差分），存在漏掉「等长替换」音频的风险；"
                            "若 mod 包里还有源 .bank，删掉这个差分即可让加载器重新生成", name)
        progress.stage(5, "应用差分: %s" % name)
        applied.add(rebank_path)
        rank = 2 if (manifest and name in manifest) else 0
        rebanks_by_target.setdefault(orig, []).append((suffix_number(stem), rebank_path, name, rank))

    # ) 应用差分: 每个目标 bank 一个任务，任务之间互不相干(不同 bank 文件) -> 可并行
    #    （同一目标 bank 的多个差分必须按顺序串行叠加，所以按 bank 分组而不是按 mod 分组）
    jobs = []
    for orig, items in rebanks_by_target.items():
        if manifest is None:
            # 没有清单（旧版启动器）：保持原有顺序
            items.sort(key=lambda t: t[0])
        else:
            # 先应用未登记的残留文件, 再应用启动器登记的 mod（后写覆盖先写）
            items.sort(key=lambda t: (t[3], t[0], t[2]))
            unmanaged = [t[2] for t in items if t[3] == 0]
            if unmanaged:
                logging.warning("以下文件未在启动器登记（可能是已删除 mod 的残留），按较低优先级应用: %s",
                                ", ".join(unmanaged))
        jobs.append((orig, [t[1] for t in items], [t[2] for t in items]))

    if not jobs:
        logging.info("[音效] 没有可应用的音效差分（跳过 %d 个）", len(stats["skipped"]))
        stats["ok"] = not stats["skipped"]
        return stats

    def _apply_one(job, thread_name=None):
        orig, rebank_paths, names = job
        progress.stage(5, "应用差分: %s" % orig)
        logging.info("应用顺序 %s -> %s", orig, " -> ".join(names))
        if thread_name:
            progress.thread_update(thread_name, "应用差分", orig)
        ok = _apply_patch(dlls, orig, rebank_paths, target_folder, mod_folder, thread_name)
        if thread_name:
            if ok:
                progress.thread_complete(thread_name, "完成: %s" % orig)
            else:
                progress.thread_error(thread_name, "应用差分失败: %s" % orig)
        return ok

    if not use_multithread or len(jobs) <= 1:
        # 串行：单个 bank 直接全套编码线程跑，最快
        applied_count, failed = _report_apply_result(
            len(jobs), [j[0] for j in jobs if not _apply_one(j)])
        stats.update(targets=len(jobs), applied=applied_count, failed=failed)
        stats["ok"] = not failed and not stats["skipped"]
        return stats

    # 并行：拆包/替换/IO 等阶段并行；FSBank 编码在 fmodbank 里已自动排队(它是进程级全局单例)，
    # 所以每个 bank 都给整套编码线程 —— 不要按并发数去分：分了只会变慢,
    # 而且并发 FSBank_Init 会互相顶掉，导致某个 bank 的差分静默失效。
    logging.info("使用 %d 个线程并行应用 %d 个 bank 的差分（编码阶段自动排队, 每个 bank 编码 %d 线程）",
                 max_threads, len(jobs), default_cpu_threads())
    apply_semaphore = threading.Semaphore(max_threads)
    apply_threads = []
    failed = []
    for i, job in enumerate(jobs):
        thread_name = "rebank-apply-%d-%s" % (i + 1, job[0])

        def worker(item=job, name=thread_name):
            # 进入 worker 才注册线程：保证 GUI 看到的是真正在跑的线程
            progress.thread_start(name, "应用差分 %s" % item[0])
            apply_semaphore.acquire()
            try:
                if not _apply_one(item, name):
                    failed.append(item[0])      # list.append 在 GIL 下是原子的
            finally:
                apply_semaphore.release()

        t = threading.Thread(target=worker, name=thread_name, daemon=True)
        t.start()
        apply_threads.append(t)

    for t in apply_threads:
        t.join()
    applied_count, failed = _report_apply_result(len(jobs), failed)
    stats.update(targets=len(jobs), applied=applied_count, failed=failed)
    stats["ok"] = not failed and not stats["skipped"]
    return stats


def _report_apply_result(total, failed):
    """差分应用结果汇总

    有失败时用 ERROR 级别报出来: 这些 bank 的 mod 本次不会生效
    (以前只打一行普通错误, 容易被当成无关紧要的噪音忽略)。
    返回 (成功数, 失败 bank 列表)。
    """
    if not failed:
        logging.info("[音效] 差分应用完成: %d 个 bank 全部成功", total)
        return total, []
    logging.error("[音效] 有 %d/%d 个 bank 的差分未能应用（对应 mod 本次不生效）: %s",
                  len(failed), total, ", ".join(failed))
    return max(0, total - len(failed)), list(failed)


def _apply_patch(dlls, orig_name, rebank_paths, target_folder, mod_folder, thread_name=None):
    """应用差分到原版 bank：先备份原版，再 patch 覆盖游戏内文件

    thread_name: 多线程模式下的进度线程名
    返回 True 表示修补成功。

    注意: 重打包(FMOD FSBANK)的编码线程数固定走 fmodbank.default_cpu_threads(),
    因为 FSBank 是进程级全局单例、编码阶段在 fmodbank 里已自动排队, 不需要(也不能)
    按并发 bank 数去分摊线程。
    """
    orig_path = os.path.join(target_folder, orig_name)

    problem = bank_integrity_problem(orig_path)
    if problem:
        logging.error(
            "原版 bank 已损坏，跳过修补 %s: %s\n"
            "  为避免把损坏文件备份下来，本次不写入 .orig。"
            "请在 Steam 里「验证游戏文件完整性」修复后再启动。",
            orig_name, problem)
        return False

    backup = os.path.join(mod_folder, orig_name[:-5] + ORIG_SUFFIX)
    if os.path.isfile(backup):
        backup_problem = bank_integrity_problem(backup)
        if backup_problem:
            logging.warning("已有备份 %s 已损坏（%s），改用当前完好的原版重新备份",
                            os.path.basename(backup), backup_problem)
            try:
                os.remove(backup)
            except OSError as e:
                logging.error("删除损坏备份 %s 失败: %s", os.path.basename(backup), e)
                return False
    if not os.path.isfile(backup):
        try:
            _atomic_copy(orig_path, backup)
            logging.info("备份原版 bank: %s -> %s", orig_name, os.path.basename(backup))
        except OSError as e:
            logging.error("备份原版 bank %s 失败: %s", orig_name, e)
            return False

    work = tempfile.mkdtemp(prefix="rebank_patch_")
    log = _make_log(thread_name)
    try:
        args = Namespace(
            inputs=[orig_path], mod=rebank_paths, out_dir=work,
            password=None, quality=92, threads=default_cpu_threads(),
            work_dir=None, log=None, dll_dir=None,
        )
        logging.info("应用差分到 %s: %s", orig_name, ", ".join(os.path.basename(p) for p in rebank_paths))
        rebank.cmd_patch(args, dlls, log)
        patched = os.path.join(work, orig_name)
        if not os.path.isfile(patched):
            raise RuntimeError("patch 未生成输出文件 %s" % orig_name)
        patched_problem = bank_integrity_problem(patched)
        if patched_problem:
            raise RuntimeError("重打包结果不完整，取消覆盖原文件: %s" % patched_problem)
        _atomic_copy(patched, orig_path)
        logging.info("\033[92m* 修补完成: %s (应用 %d 个差分)\033[0m", orig_name, len(rebank_paths))
        return True
    except Exception as e:
        logging.error("应用差分失败 %s: %s", orig_name, e)
        return False
    finally:
        log.close()
        shutil.rmtree(work, ignore_errors=True)


def restore_sound(mod_folder: str, game_path: str):
    """恢复：用备份的原版 bank 覆盖被修改的 bank

    恢复前先校验备份，损坏的备份一律不覆盖游戏文件（否则会把好文件截断）。
    """
    target_folder = sound_folder(game_path)
    if not os.path.isdir(target_folder):
        logging.info("[音效] 找不到游戏音效目录，跳过音效恢复: %s", target_folder)
        return
    backups = sorted(glob.glob(os.path.join(mod_folder, "*" + ORIG_SUFFIX)))
    if not backups:
        logging.info("[音效] 没有需要恢复的原版 bank 备份")
        return
    logging.info("[音效] 开始恢复原版音效: 发现 %d 个备份", len(backups))
    restored = 0
    failed = 0
    for backup in backups:
        orig_name = os.path.basename(backup)[:-len(ORIG_SUFFIX)] + ".bank"
        target = os.path.join(target_folder, orig_name)
        progress.stage(1, "恢复原版音效")
        problem = bank_integrity_problem(backup)
        if problem:
            logging.error(
                "备份 %s 已损坏，跳过恢复（不会覆盖游戏文件）: %s\n"
                "  请用 Steam「验证游戏文件完整性」修复 %s，并删除这个损坏的 .orig。",
                os.path.basename(backup), problem, orig_name)
            failed += 1
            continue
        try:
            _atomic_copy(backup, target)
            logging.info("已恢复原版 bank: %s", orig_name)
            restored += 1
        except OSError as e:
            logging.error("恢复 %s 失败: %s", orig_name, e)
            failed += 1
            continue
        try:
            os.remove(backup)
        except OSError:
            pass
    logging.info("[音效] 原版音效恢复完成: 成功 %d，失败 %d", restored, failed)


def package_sounds(mod_folder: str, game_path: str = "", max_threads: int = None,
                   sound_dir: str = None):
    """只打包: 把 .bank 转换成 .rebank 差分, 不修改游戏目录、不启动游戏。

    与原版 bank 的对照来源:
      · sound_dir 直接指定 FMODBuilds/Desktop
      · 否则用 game_path 拼出游戏音效目录
    成功后删除源 .bank（和"bank 变成 rebank"的语义一致）。
    """
    target_folder = sound_dir or (sound_folder(game_path) if game_path else "")
    if (not target_folder or not os.path.isdir(target_folder)) and game_path \
            and os.path.isdir(game_path) and glob.glob(os.path.join(game_path, "*.bank")):
        # 使用方把音效目录本身填成了游戏路径（--game-path …/FMODBuilds/Desktop）：
        # 这个目录里就是原版 bank，直接拿它当对照目录，别再去拼子路径
        logging.info("game_path 本身就是音效目录, 直接用作原版 bank 对照: %s", game_path)
        target_folder = game_path
    if not target_folder or not os.path.isdir(target_folder):
        raise RuntimeError("找不到原版音效目录, 无法把 bank 转成 rebank: %s"
                           % (target_folder or "(未指定, 请传 --game-path 或 --sound-dir)"))

    banks = []
    for mod_bank in sorted(glob.glob(os.path.join(mod_folder, "*.bank"))):
        if _adopt_zip_bank(mod_bank):
            continue
        banks.append(mod_bank)
    if not banks:
        logging.info("未找到需要转换的 .bank 文件, 跳过 rebank 转换")
        return

    dlls = FmodDlls()
    use_multithread = max_threads is not None and max_threads > 1
    semaphore = threading.Semaphore(max_threads) if use_multithread else None
    threads = []
    stats_lock = threading.Lock()
    stats = {"ok": 0, "skip": 0, "fail": 0}

    def _bump(key):
        with stats_lock:
            stats[key] += 1

    def _one(mod_bank):
        base = os.path.basename(mod_bank)
        stem = base[:-5] if base.lower().endswith(".bank") else base
        thread_name = "package-rebank-%s" % stem
        if use_multithread:
            progress.thread_start(thread_name, "转换 %s" % base)
            semaphore.acquire()
        try:
            orig = resolve_original_bank(game_path or "", base, mod_bank,
                                         sound_dir=target_folder)
            if orig is None:
                logging.error("失败 %s: 游戏音效目录找不到对应原版 bank", base)
                _bump("fail")
                if use_multithread:
                    progress.thread_error(thread_name, "找不到对应原版 bank")
                return

            orig_path = os.path.join(target_folder, orig)
            rebank_path = os.path.join(mod_folder, stem + ".rebank")
            if os.path.isfile(rebank_path) and _rebank_rule_outdated(rebank_path):
                logging.warning("差分 %s 由旧判定规则生成, 丢弃并重新生成", os.path.basename(rebank_path))
                try:
                    os.remove(rebank_path)
                except OSError as e:
                    logging.warning("删除旧差分 %s 失败: %s", os.path.basename(rebank_path), e)

            if os.path.isfile(rebank_path):
                logging.info("已存在差分 %s, 跳过转换", os.path.basename(rebank_path))
                _record_rebank_build(mod_folder, rebank_path, mod_bank, "rebank")
                _remove_legacy_stamp(mod_folder, stem)
                _bump("skip")
                if use_multithread:
                    progress.thread_complete(thread_name, "已存在差分")
                return

            logging.info("生成差分: %s 对照 %s", base, orig)
            if use_multithread:
                progress.thread_update(thread_name, "生成差分", "对照 %s" % orig)
            _compare_to_rebank(dlls, orig_path, mod_bank, rebank_path, stem,
                               thread_name if use_multithread else None)

            if not os.path.isfile(rebank_path):
                logging.warning("跳过 %s: 与原版音频完全一致, 无需差分", base)
                _record_rebank_build(mod_folder, rebank_path, mod_bank, "same")
                _remove_legacy_stamp(mod_folder, stem)
                _bump("skip")
                if use_multithread:
                    progress.thread_complete(thread_name, "无差异")
                return

            _record_rebank_build(mod_folder, rebank_path, mod_bank, "rebank")
            _remove_legacy_stamp(mod_folder, stem)
            try:
                os.remove(mod_bank)
                logging.info("已删除已转换的 bank: %s", base)
                _drop_manifest_entry(mod_folder, os.path.basename(mod_bank))
            except OSError as e:
                logging.warning("删除已转换 bank %s 失败: %s", base, e)
            _bump("ok")
            if use_multithread:
                progress.thread_complete(thread_name, "已生成 %s" % os.path.basename(rebank_path))
        except Exception as e:
            logging.error("转换 bank 失败 %s: %s", base, e)
            _bump("fail")
            if use_multithread:
                progress.thread_error(thread_name, str(e))
        finally:
            if use_multithread:
                semaphore.release()

    if use_multithread:
        logging.info("使用 %d 个线程并行转换 %d 个 bank", max_threads, len(banks))
        for mod_bank in banks:
            t = threading.Thread(target=_one, args=(mod_bank,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()
    else:
        for mod_bank in banks:
            _one(mod_bank)

    logging.info("bank 转换完成: 成功 %d, 跳过 %d, 失败 %d",
                 stats["ok"], stats["skip"], stats["fail"])
    if stats["fail"]:
        raise RuntimeError("有 %d 个 bank 转换失败" % stats["fail"])


def replace_sound(mod_folder: str, game_path: str, max_threads: int = None):
    """替换音效：运行时把所有 mod bank 转 rebank 并对原版 bank 应用修补

    max_threads: 同时处理的最大线程数，None 表示串行
    返回处理统计字典；原生库缺失等致命错误会向上抛出，避免调用方误报完成。
    """
    if not any(f.lower().endswith((".bank", ".rebank")) for f in os.listdir(mod_folder)):
        logging.info("[音效] 投放目录没有 .bank/.rebank 文件，跳过音效处理。")
        return {"ok": True, "applied": 0, "failed": [], "skipped": []}
    try:
        logging.info("[音效] 加载 FMOD/FSBANK 原生库...")
        dlls = FmodDlls()
        logging.info("[音效] 原生库就绪: %s", dlls.dir)
        return process_sounds(mod_folder, game_path, dlls, max_threads)
    except Exception as e:
        logging.error("[音效] 音效处理失败: %s", e)
        logging.error(
            "[音效] 请确认 fmod64.dll / fsbank64.dll / libfsbvorbis64.dll 位于程序 _internal、"
            "tools/third_party/fmod 或 FMOD_DLL_DIR 指定的目录")
        raise