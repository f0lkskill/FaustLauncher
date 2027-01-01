"""版本包暂存、复用与更新后清理。

下载的压缩包、解压出的新版本目录、更新日志、更新脚本副本以及事务工作区统一放在
``%APPDATA%/FaustLauncher/versions/<安装目录标识>/`` 下，不再占用安装目录。
这样即使更新写回失败，启动器再次触发更新时也可以直接复用已经下载/解压好的
新版本，而不是重新下载，也不会把安装目录里的临时文件一起锁住。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from functions.base.common.json_io import read_json, write_json
from functions.base.common.path_utils import get_launcher_data_dir

APP_DIR_NAME = "FaustLauncher"
STAGING_DIR_NAME = "versions"
READY_MARKER = ".faust_ready"

PHASE_DOWNLOADED = "downloaded"
PHASE_EXTRACTED = "extracted"
PHASE_WRITEBACK = "writeback_started"
PHASE_INSTALLED = "installed"
PHASE_FAILED = "failed"

#: 同一目标版本累计尝试写回达到该次数仍未成功时，删除本地已有包并重新完整下载。
MAX_UPDATE_ATTEMPTS = 3


class UpdateError(RuntimeError):
    """更新准备阶段的可展示错误。``clear_url`` 表示需要让下次重试刷新下载地址。"""

    def __init__(self, message, *, clear_url=False):
        super().__init__(message)
        self.clear_url = bool(clear_url)


class StagingPaths:
    """一次版本更新对应的暂存路径集合。"""

    def __init__(self, install_root, version, versions_base=None):
        self.install_root = os.path.abspath(install_root)
        self.version = str(version or "").strip() or "latest"
        self.safe_version = _safe_version(self.version)
        self.versions_base = os.path.abspath(
            versions_base or get_versions_base_dir())
        self.root = os.path.join(
            self.versions_base, _install_key(self.install_root))
        self.packages_dir = os.path.join(self.root, "packages")
        self.work_dir = os.path.join(self.root, "work")
        self.logs_dir = os.path.join(self.root, "logs")
        self.archive = os.path.join(
            self.packages_dir,
            "FaustLauncher_%s.zip" % self.safe_version.replace(" ", "_"))
        self.part = self.archive + ".part"
        self.extract_root = os.path.join(self.work_dir, self.safe_version)
        self.marker = os.path.join(self.extract_root, READY_MARKER)
        self.default_new_dir = os.path.join(self.extract_root, APP_DIR_NAME)
        self.state_file = os.path.join(self.root, "state.json")
        self.result_file = os.path.join(self.root, "updater_result.txt")
        self.log_file = os.path.join(self.logs_dir, "updater.log")
        # 更新器事务区与脚本副本也统一放在 versions 工作区内。
        self.update_tmp_dir = os.path.join(self.root, "update_tmp")
        self.update_bak_dir = os.path.join(self.root, "update_bak")
        self.updater_dir = os.path.join(self.root, "updater")

    def ensure_dirs(self):
        """创建暂存所需目录。"""
        for path in (self.root, self.packages_dir, self.work_dir,
                     self.logs_dir, self.updater_dir):
            os.makedirs(path, exist_ok=True)


def get_install_root():
    """返回当前安装目录（冻结版为 exe 所在目录，源码运行时为项目根目录）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))


def get_versions_base_dir():
    """返回本地版本工作区总目录：``%APPDATA%/FaustLauncher/versions``。"""
    return get_launcher_data_dir(STAGING_DIR_NAME)


def _safe_version(version):
    """把版本号转成可安全用作目录/文件名的字符串。"""
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(version or "").strip())
    return text.strip("._") or "latest"


def _install_key(install_root):
    """按安装目录生成稳定标识，避免同一台机器上多份安装共用暂存状态。"""
    normalized = os.path.normcase(os.path.abspath(install_root))
    digest = hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()[:12]
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.basename(normalized)) or APP_DIR_NAME
    return "%s-%s" % (name, digest)


def paths_for(version, install_root=None, versions_base=None):
    """返回指定版本在暂存目录中的路径集合。"""
    return StagingPaths(install_root or get_install_root(), version, versions_base)


def load_state(paths):
    """读取暂存状态；文件不存在或损坏时返回空字典。"""
    try:
        data = read_json(paths.state_file)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(paths, state):
    """原子写入暂存状态。"""
    os.makedirs(paths.root, exist_ok=True)
    data = dict(state or {})
    data["updated_at"] = time.time()
    write_json(paths.state_file, data, indent=2, ensure_ascii=False)
    return data


def _parse_result_text(raw):
    """把 updater.vbs 结果文件的原始字节解析成 ``key=value`` 字典。"""
    text = ""
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode("utf-8", "replace")
    result = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def read_updater_result(paths):
    """读取 updater.vbs 写回的简单 ``key=value`` 结果文件。"""
    try:
        with open(paths.result_file, "rb") as stream:
            raw = stream.read()
    except OSError:
        return {}
    return _parse_result_text(raw)


#: 更新器失败阶段 → 面向用户的简明提示。
_UPDATE_FAILURE_HINTS = {
    "validate": "更新包结构不完整",
    "wait": "等待启动器退出超时",
    "stage": "准备更新文件失败",
    "commit": "写入新版本失败，已回滚到当前版本",
    "launch": "重新启动新版本失败",
    "relaunch": "重新启动新版本失败",
}


def format_update_failure(result):
    """把一次更新失败整理成简明提示和带原始错误的文案。

    Returns:
        tuple[str, str]: ``(简明提示, 完整弹窗文案)``。
    """
    result = result if isinstance(result, dict) else {}
    stage = str(result.get("stage") or "").strip()
    hint = _UPDATE_FAILURE_HINTS.get(stage, "更新未完成")
    if stage:
        hint = f"{hint}（阶段：{stage}）"
    raw_error = str(result.get("error") or "").strip() or "未知错误"
    body = hint + "\n\n错误：" + raw_error
    return hint, body


def take_update_failure(install_root=None, versions_base=None):
    """读取并消费上一次更新器写回的失败结果。

    读取到 ``status=failed`` 后会删除结果文件，保证同一次失败只提示一次；
    下一位更新器写回新结果时才会再次提示。

    Returns:
        dict: 含 ``version/stage/error/time``；没有失败时返回 ``{}``。
    """
    root = os.path.abspath(install_root or get_install_root())
    stage_root = _install_stage_root(root, versions_base)
    result_path = os.path.join(stage_root, "updater_result.txt")
    try:
        with open(result_path, "rb") as stream:
            raw = stream.read()
    except OSError:
        return {}
    result = _parse_result_text(raw)
    if result.get("status") != "failed":
        return {}
    try:
        os.remove(result_path)
    except OSError:
        pass
    return result


def notify_update_failure(result):
    """用系统消息框弹出更新失败提示（简明提示 + 原始错误）。

    Returns:
        tuple[str, str]: ``(简明提示, 弹窗文案)``；没有失败结果时返回 ``("", "")``。
    """
    if not result:
        return "", ""
    hint, body = format_update_failure(result)
    print(f"[Update] {hint} | 原始错误: {result.get('error', '')}")
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, body, "更新失败", 0x10)
    except Exception as exc:  # noqa: BLE001 - 提示失败不影响启动
        print(f"[Update] 弹出更新失败提示失败: {type(exc).__name__}: {exc}")
    return hint, body


def report_pending_update_failure(install_root=None, versions_base=None):
    """启动时若上次更新器失败，消费结果并弹出错误提示。

    Returns:
        dict: 被消费的失败结果；没有失败返回 ``{}``。
    """
    result = take_update_failure(
        install_root=install_root, versions_base=versions_base)
    if result:
        notify_update_failure(result)
    return result


def _rmtree_retry(path, attempts=20, delay=0.25):
    """带重试地删除目录树；不存在视为成功。"""
    if not path or not os.path.exists(path):
        return True
    last_error = None
    for _ in range(max(1, int(attempts))):
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            if not os.path.exists(path):
                return True
        except OSError as exc:
            last_error = exc
        time.sleep(delay)
    print(f"[Update] 删除暂存残留失败: {path}: {last_error}")
    return not os.path.exists(path)


def _remove_file(path):
    """尽量删除普通文件。"""
    try:
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError as exc:
        print(f"[Update] 删除文件失败: {path}: {exc}")
    return not os.path.exists(path)


def _find_new_dir(extract_root):
    """在新版本解压根目录下定位包含 FaustLauncher.exe 的目录。"""
    candidate = os.path.join(extract_root, APP_DIR_NAME)
    if os.path.isdir(candidate) and os.path.isfile(
            os.path.join(candidate, "FaustLauncher.exe")):
        return candidate
    try:
        subdirs = [
            os.path.join(extract_root, name)
            for name in os.listdir(extract_root)
            if os.path.isdir(os.path.join(extract_root, name))
        ]
    except OSError:
        return ""
    if len(subdirs) == 1:
        only = subdirs[0]
        if os.path.isfile(os.path.join(only, "FaustLauncher.exe")):
            return only
    return ""


def _validate_new_dir(new_dir):
    """校验新版本目录是否包含安装所需的关键文件。"""
    if not new_dir or not os.path.isdir(new_dir):
        return False
    if not os.path.isfile(os.path.join(new_dir, "FaustLauncher.exe")):
        return False
    if not os.path.isfile(os.path.join(new_dir, "updater.vbs")):
        return False
    if not os.path.isfile(os.path.join(new_dir, "config", "settings.json")):
        return False
    return any(
        os.path.isfile(os.path.join(new_dir, *parts))
        for parts in (
            ("_internal", "web", "app", "index.html"),
            ("web", "app", "index.html"),
        )
    )


def _write_ready_marker(paths, version):
    """写入解压完成标记，标记内容带版本号用于复用校验。"""
    os.makedirs(paths.extract_root, exist_ok=True)
    with open(paths.marker, "w", encoding="utf-8") as stream:
        stream.write(str(version))


def _read_ready_marker(paths):
    """读取解压完成标记；不存在或损坏返回空字符串。"""
    try:
        with open(paths.marker, "r", encoding="utf-8") as stream:
            return stream.read().strip()
    except OSError:
        return ""


def _extracted_ready(paths, state):
    """判断暂存目录中是否已有完整可复用的新版本解压目录。"""
    if str((state or {}).get("target_version") or "") != paths.version:
        return False, ""
    if _read_ready_marker(paths) != paths.version:
        return False, ""
    new_dir = str((state or {}).get("new_dir") or paths.default_new_dir)
    if not os.path.isabs(new_dir):
        new_dir = os.path.join(paths.root, new_dir)
    if not _validate_new_dir(new_dir):
        return False, ""
    return True, os.path.abspath(new_dir)


def _find_7zip():
    """查找用于完整性校验的 7z.exe。"""
    root_7z = os.path.join(
        get_install_root(), "resources", "7-zip", "7z.exe")
    candidates = [root_7z]
    try:
        from functions.web_update.zeroasso_download import _find_7zip_executable
        found = _find_7zip_executable()
        if found is not None:
            candidates.append(str(found))
    except Exception:
        pass
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return ""


def verify_archive_file(archive_path):
    """校验更新包是否完整：优先 7z 测试，失败时回退 zip 完整性测试。"""
    if not archive_path or not os.path.isfile(archive_path):
        return False
    try:
        if os.path.getsize(archive_path) < 1000:
            print(f"[Update] 更新包过小，判定不完整: {archive_path}")
            return False
    except OSError:
        return False
    seven = _find_7zip()
    if seven:
        try:
            result = subprocess.run(
                [seven, "t", archive_path, "-y"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                check=False,
                timeout=180,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode == 0:
                return True
            print(f"[Update] 7z 完整性校验失败 ({result.returncode}): "
                  f"{(result.stderr or '')[:300]}")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[Update] 7z 完整性校验异常: {exc}")
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            bad = archive.testzip()
        return bad is None
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        print(f"[Update] zip 完整性校验失败: {exc}")
        return False


def _archive_matches_state(paths, state):
    """压缩包存在且通过校验时返回 True，并同步状态中的大小/校验标记。"""
    if not os.path.isfile(paths.archive):
        return False
    try:
        size = os.path.getsize(paths.archive)
    except OSError:
        return False
    if size < 1000:
        return False
    if not verify_archive_file(paths.archive):
        return False
    state["archive"] = os.path.relpath(paths.archive, paths.root).replace("\\", "/")
    state["archive_size"] = size
    state["archive_verified"] = True
    return True


class _NullGui:
    """没有前端进度界面时给下载函数使用的空实现。"""

    def __init__(self):
        self.is_downloading = True
        self.current_file_var = self._Var(self)

    class _Var:
        def __init__(self, owner):
            self.owner = owner
            self.value = ""

        def set(self, value):
            self.value = str(value)
            print(f"[Update] {self.value}")

    def update_progress(self, percent, downloaded, total, speed):
        pass


def _remove_other_entries(directory, keep_names):
    """删除目录下不属于当前版本的子项。"""
    if not os.path.isdir(directory):
        return
    keep = {name.lower() for name in keep_names}
    try:
        entries = os.listdir(directory)
    except OSError:
        return
    for name in entries:
        if name.lower() in keep:
            continue
        _rmtree_retry(os.path.join(directory, name), attempts=5)


def _clean_other_versions(paths):
    """只保留当前目标版本的压缩包与解压目录。"""
    keep_pkg = os.path.basename(paths.archive)
    keep_work = paths.safe_version
    _remove_other_entries(paths.packages_dir, {keep_pkg})
    _remove_other_entries(paths.work_dir, {keep_work})
    # 清理压缩包残留的 .part，但不删除当前已校验的压缩包。
    try:
        for name in os.listdir(paths.packages_dir):
            if name.lower().endswith(".part"):
                _remove_file(os.path.join(paths.packages_dir, name))
    except OSError:
        pass


def _attempt_count(state):
    """读取状态里的尝试次数，异常值按 0 处理。"""
    try:
        return max(0, int((state or {}).get("attempts") or 0))
    except (TypeError, ValueError):
        return 0


def _reset_staging_for_fresh_download(paths):
    """删除当前暂存目录并完全重置更新信息，供下一轮完整重新下载。

    清空压缩包、解压目录、结果/日志与 ``state.json``，把 ``attempts`` 归零；
    返回新的初始状态。随后正常流程会重新下载、校验、解压并写入新状态。
    """
    _rmtree_retry(paths.root, attempts=20)
    paths.ensure_dirs()
    state = {"target_version": paths.version, "attempts": 0}
    save_state(paths, state)
    return state


def _read_current_version(install_root):
    """从安装目录配置里读取当前版本号。"""
    try:
        data = read_json(os.path.join(install_root, "config", "settings.json"))
        if not isinstance(data, dict):
            return ""
        info = data.get("version_info")
        if isinstance(info, dict):
            return str(info.get("value") or "").strip()
        return str(info or "").strip()
    except Exception:
        return ""


def _install_stage_root(install_root, versions_base=None):
    base = os.path.abspath(versions_base or get_versions_base_dir())
    return os.path.join(base, _install_key(install_root))


def _cleanup_legacy_update_dirs(install_root):
    """清理旧版本更新器留在安装目录里的暂存目录。"""
    for name in ("new_version", "new_version_pkg"):
        path = os.path.join(install_root, "cache", name)
        if os.path.exists(path):
            _rmtree_retry(path, attempts=8)


def _cleanup_updater_dir(root, threshold):
    """清理指定 updater 目录下超过保留期的脚本副本。"""
    try:
        entries = os.listdir(root)
    except OSError:
        return
    for name in entries:
        if not name.startswith("FaustUpdater-"):
            continue
        path = os.path.join(root, name)
        try:
            if os.path.getmtime(path) > threshold:
                continue
        except OSError:
            continue
        _rmtree_retry(path, attempts=3)


def cleanup_temp_updaters(max_age_seconds=86400):
    """清理版本工作区（以及旧版系统临时目录）里已过期的 updater 脚本副本。"""
    threshold = time.time() - float(max_age_seconds)
    # 兼容清理以前定位在 %TEMP% 的脚本副本。
    _cleanup_updater_dir(tempfile.gettempdir(), threshold)
    versions_base = get_versions_base_dir()
    try:
        keys = os.listdir(versions_base)
    except OSError:
        return
    for key in keys:
        updater_root = os.path.join(versions_base, key, "updater")
        if os.path.isdir(updater_root):
            _cleanup_updater_dir(updater_root, threshold)


def cleanup_staging_on_startup(install_root=None, current_version=None,
                               versions_base=None):
    """启动时清理无用暂存。

    - 当前版本已经等于暂存目标版本：说明更新已落地，删除整个暂存目录和旧版
      更新器留下的安装目录缓存、versions 事务区；
    - 暂存目标版本比当前版本新：保留该版本的压缩包与解压目录，供旧版本启动后
      立即复用并重试写回；
    - 其他情况：清理整个暂存目录。
    """
    root = os.path.abspath(install_root or get_install_root())
    stage_root = _install_stage_root(root, versions_base)
    state = {}
    try:
        data = read_json(os.path.join(stage_root, "state.json"))
        if isinstance(data, dict):
            state = data
    except Exception:
        state = {}
    target = str(state.get("target_version") or "").strip()
    current = str(
        current_version if current_version is not None
        else _read_current_version(root)
    ).strip()

    pending_newer = False
    if target and target != current:
        try:
            from functions.base.config.version_compare import is_newer_version
            pending_newer = bool(is_newer_version(target, current))
        except Exception:
            pending_newer = True

    if pending_newer:
        paths = paths_for(target, root, versions_base=versions_base)
        if os.path.isdir(paths.root):
            _remove_other_entries(paths.packages_dir, {os.path.basename(paths.archive)})
            _remove_other_entries(paths.work_dir, {paths.safe_version})
            try:
                for name in os.listdir(paths.packages_dir):
                    if name.lower().endswith(".part"):
                        _remove_file(os.path.join(paths.packages_dir, name))
            except OSError:
                pass
        cleanup_temp_updaters()
        return {
            "action": "kept_pending",
            "stage_root": paths.root,
            "target_version": target,
            "current_version": current,
        }

    removed = False
    if os.path.exists(stage_root):
        removed = _rmtree_retry(stage_root, attempts=20)
    _cleanup_legacy_update_dirs(root)
    cleanup_temp_updaters()
    return {
        "action": "removed" if removed else "clean",
        "stage_root": stage_root,
        "target_version": target,
        "current_version": current,
        "removed": removed,
    }


def install_version(version_name, url, *, install_root=None, gui=None,
                    on_status=None, logger=print, versions_base=None):
    """下载或复用暂存包，解压并同步设置，然后启动 updater.vbs。

    Returns:
        dict: 包含版本、新版本目录、是否提权、结果文件等信息。调用方在返回后
        应尽快退出启动器，让 updater 完成写回。
    """
    from functions.web_update.zeroasso_download import (
        download_file_with_gui, extract_7z_file,
    )
    from functions.update.sync_setting import sync_settings
    from functions.update.updater_launcher import launch_updater

    version = str(version_name or "").strip() or "latest"
    root = os.path.abspath(install_root or get_install_root())
    paths = paths_for(version, root, versions_base=versions_base)
    paths.ensure_dirs()

    def status(text):
        logger(f"[Update] {text}")
        if on_status is not None:
            try:
                on_status(text)
            except Exception:
                pass

    state = load_state(paths)
    previous_result = read_updater_result(paths)
    if previous_result:
        logger(
            "[Update] 上次更新器结果: status=%s stage=%s error=%s"
            % (previous_result.get("status", "?"),
               previous_result.get("stage", "?"),
               previous_result.get("error", "")))

    same_target = str(state.get("target_version") or "") == version
    attempts = _attempt_count(state)
    if same_target and attempts >= MAX_UPDATE_ATTEMPTS:
        # 同一版本已经连续尝试 MAX_UPDATE_ATTEMPTS 次仍未成功：不再复用可能
        # 损坏的旧包，而是删除现有包、完全重置更新状态（attempts 归零）后触发
        # 一次完整重新下载；强制更新流程继续，不因失败次数而放弃。
        status(f"已连续 {attempts} 次更新未成功，删除本地更新包并重新完整下载…")
        state = _reset_staging_for_fresh_download(paths)
        previous_result = {}
    elif not same_target:
        _clean_other_versions(paths)
        state = {"target_version": version, "attempts": 0}
        save_state(paths, state)
    else:
        _clean_other_versions(paths)

    archive_ok = False
    try:
        extracted_ok, new_dir = _extracted_ready(paths, state)
    except Exception:
        extracted_ok, new_dir = False, ""

    if extracted_ok:
        status("检测到已下载并解压好的更新包，正在复用并重试安装…")
        archive_ok = os.path.isfile(paths.archive)
    else:
        archive_ok = _archive_matches_state(paths, state)
        if archive_ok:
            state["phase"] = PHASE_DOWNLOADED
            state["archive_verified"] = True
            save_state(paths, state)
            status("检测到已下载的更新包，跳过下载，正在解压…")
        else:
            # 压缩包不存在或已损坏：清理残留，重新下载完整包。
            _remove_file(paths.archive)
            _remove_file(paths.part)
            state["archive_verified"] = False
            state["archive_size"] = 0
            save_state(paths, state)
            if not str(url or "").strip():
                raise UpdateError("缺少更新包下载地址，请重试", clear_url=True)
            status(f"正在下载 {version} 安装包…")
            download_gui = gui if gui is not None else _NullGui()
            try:
                download_gui.is_downloading = True
            except Exception:
                pass
            ok = download_file_with_gui(
                url, str(paths.archive), download_gui, "正在下载更新包…")
            if ok is False or not os.path.isfile(paths.archive):
                _remove_file(paths.archive)
                _remove_file(paths.part)
                raise UpdateError("更新包下载失败, 请检查网络后重试", clear_url=True)
            if not verify_archive_file(paths.archive):
                _remove_file(paths.archive)
                _remove_file(paths.part)
                raise UpdateError("更新包不完整 (文件校验失败), 请重试", clear_url=True)
            state["archive"] = os.path.relpath(paths.archive, paths.root).replace("\\", "/")
            state["archive_size"] = os.path.getsize(paths.archive)
            state["archive_verified"] = True
            state["phase"] = PHASE_DOWNLOADED
            save_state(paths, state)
            status("下载完成, 正在解压安装包…")

        if not archive_ok:
            status("正在解压安装包…")
        _rmtree_retry(paths.extract_root, attempts=20)
        os.makedirs(paths.extract_root, exist_ok=True)
        if not extract_7z_file(str(paths.archive), paths.extract_root):
            _rmtree_retry(paths.extract_root, attempts=5)
            _remove_file(paths.archive)
            _remove_file(paths.part)
            raise UpdateError("更新包解压失败, 请重试", clear_url=True)
        new_dir = _find_new_dir(paths.extract_root)
        if not _validate_new_dir(new_dir):
            _rmtree_retry(paths.extract_root, attempts=5)
            _remove_file(paths.archive)
            _remove_file(paths.part)
            raise UpdateError("更新包结构异常或缺少关键文件, 请重试", clear_url=True)
        _write_ready_marker(paths, version)
        state["new_dir"] = os.path.abspath(new_dir)
        state["extract_root"] = os.path.relpath(paths.extract_root, paths.root).replace("\\", "/")
        state["phase"] = PHASE_EXTRACTED
        save_state(paths, state)

    new_dir = os.path.abspath(new_dir)
    status("正在同步设置并准备安装…")
    current_config = os.path.join(root, "config", "settings.json")
    target_config = os.path.join(new_dir, "config", "settings.json")
    if not sync_settings(current_config=current_config, target_config=target_config):
        state["phase"] = PHASE_FAILED
        state["last_error"] = "同步设置失败"
        save_state(paths, state)
        raise UpdateError("同步设置失败, 请重试", clear_url=False)

    # 设置同步绝不能把新包自己的版本号覆盖回旧值，这里再做一次最终确认。
    try:
        target_data = read_json(target_config)
        version_entry = target_data.get("version_info")
        target_version = (
            version_entry.get("value") if isinstance(version_entry, dict)
            else version_entry)
        if str(target_version or "").strip() != version:
            raise ValueError(
                f"新版本配置版本号不匹配: {target_version!r} != {version!r}")
    except Exception as exc:
        state["phase"] = PHASE_FAILED
        state["last_error"] = str(exc)
        save_state(paths, state)
        raise UpdateError(f"新版本设置校验失败: {exc}", clear_url=False)

    updater = os.path.join(new_dir, "updater.vbs")
    if not os.path.isfile(updater):
        raise UpdateError("更新包中未找到更新器 updater.vbs, 请重试", clear_url=True)

    _remove_file(paths.result_file)
    state.update({
        "target_version": version,
        "new_dir": new_dir,
        "phase": PHASE_WRITEBACK,
        "attempts": int(state.get("attempts") or 0) + 1,
        "last_error": "",
        "last_started_at": time.time(),
    })
    save_state(paths, state)

    logger("[Update] 新版本准备完成, 启动更新器并退出启动器", flush=True)
    launch_ok, elevated, error = launch_updater(
        updater, new_dir, os.getpid(),
        install_root=root,
        staging_root=paths.root,
        version=version,
        result_file=paths.result_file,
        log_file=paths.log_file,
        source_dir=new_dir,
        logger=logger,
    )
    if not launch_ok:
        state["phase"] = PHASE_EXTRACTED
        state["last_error"] = error or "启动更新器失败"
        save_state(paths, state)
        raise UpdateError(error or "启动更新器失败，请检查管理员权限", clear_url=False)

    return {
        "version": version,
        "new_dir": new_dir,
        "elevated": elevated,
        "result_file": paths.result_file,
        "state_file": paths.state_file,
        "archive": paths.archive,
        "stage_root": paths.root,
    }
