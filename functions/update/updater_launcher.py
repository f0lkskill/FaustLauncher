"""启动版本更新器，并在需要时请求管理员权限。

``updater.vbs`` 会先复制到 ``%APPDATA%/FaustLauncher/versions`` 工作区再运行，
避免脚本自身占用安装目录或暂存目录。启动器退出前把安装根目录、暂存根目录、
新版本源目录、目标版本和结果文件路径显式传给更新器，兼容提权后环境变量变化的情况。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

from functions.base.common.path_utils import get_launcher_data_dir


def install_root_from_new_dir(new_dir):
    """由旧版 ``.../cache/new_version/FaustLauncher`` 推回安装根目录（兼容旧布局）。"""
    return os.path.abspath(os.path.join(os.path.abspath(new_dir), "..", "..", ".."))


def _can_write_dir(path):
    """通过创建并立即删除临时文件判断目录是否可写。"""
    try:
        if not os.path.isdir(path):
            return False
        fd, name = tempfile.mkstemp(prefix=".faust-update-write-", dir=path)
        os.close(fd)
        os.unlink(name)
        return True
    except OSError:
        return False


def needs_elevation(new_dir, install_root=None):
    """判断替换安装目录文件是否需要管理员权限。"""
    if os.name != "nt":
        return False
    root = os.path.abspath(install_root) if install_root else install_root_from_new_dir(new_dir)
    # 安装根目录仍需可写以替换文件；缓存事务区已迁移到 versions 工作区。
    if not _can_write_dir(root):
        return True
    versions_base = get_launcher_data_dir("versions")
    if os.path.isdir(versions_base) and not _can_write_dir(versions_base):
        return True
    return False


def _quote_arg(value):
    """按 Windows 命令行规则引用一个参数。"""
    text = str(value)
    if text and not any(ch.isspace() or ch == '"' for ch in text):
        return text
    # 结尾的反斜杠在引号前需要翻倍，否则会转义右引号。
    trailing = len(text) - len(text.rstrip("\\"))
    body = text[:-trailing] if trailing else text
    body = body.replace('"', '\\"')
    return '"' + body + ("\\" * (trailing * 2)) + '"'


def _stage_updater_script(updater_vbs, stage_base=None):
    """把更新器脚本复制到 versions 工作区，返回 ``(脚本路径, 临时目录)``。"""
    base = os.path.abspath(stage_base) if stage_base else get_launcher_data_dir("versions")
    updater_root = os.path.join(base, "updater")
    os.makedirs(updater_root, exist_ok=True)
    temp_dir = tempfile.mkdtemp(prefix="FaustUpdater-", dir=updater_root)
    target = os.path.join(temp_dir, "updater.vbs")
    shutil.copy2(updater_vbs, target)
    return target, temp_dir


def _build_params(updater, root, stage_base, source_dir, version, pid_text,
                  mode, result_file, log_file):
    parts = [
        _quote_arg(updater),
        "--root", _quote_arg(root),
        "--stage", _quote_arg(stage_base),
        "--source", _quote_arg(source_dir),
        "--version", _quote_arg(version or ""),
        "--pid", str(int(pid_text)),
        "--mode", str(mode),
        "--result", _quote_arg(result_file),
        "--log", _quote_arg(log_file),
    ]
    return " ".join(parts)


def _launch_elevated(executable, params, cwd):
    """通过 UAC 提权启动进程，返回 ``(ok, error)``。"""
    try:
        import ctypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        result = shell32.ShellExecuteW(
            None, "runas", executable, params, cwd, 1)
        value = int(result or 0)
        if value > 32:
            return True, ""
        error_code = ctypes.get_last_error()
        if error_code in (5, 1223):
            return False, "管理员授权已取消或拒绝"
        try:
            detail = ctypes.FormatError(error_code).strip()
        except (ValueError, OSError):
            detail = str(error_code)
        return False, f"发起管理员提权失败: {detail} (code={error_code})"
    except OSError as exc:
        return False, f"发起管理员提权失败: {type(exc).__name__}: {exc}"


def launch_updater(updater_vbs, cwd, pid, *, install_root=None,
                   allow_elevation=True, logger=None, staging_root=None,
                   version=None, result_file=None, log_file=None,
                   source_dir=None):
    """启动更新器脚本。

    Args:
        updater_vbs: 更新器脚本绝对路径（通常位于新版本解压目录）。
        cwd: 更新器工作目录（新版本解压目录）。
        pid: 当前启动器 PID，供更新器等待退出。
        install_root: 安装根目录；默认由 ``cwd`` 推导。
        allow_elevation: 是否允许在目录不可写时请求管理员权限。
        logger: 可选的日志输出函数。
        staging_root: 版本工作区目录；省略时使用 ``%APPDATA%/FaustLauncher/versions``。
        version: 目标版本号。
        result_file / log_file: 更新器结果文件和日志文件路径。
        source_dir: 新版本解压目录（默认等于 ``cwd``）。

    Returns:
        tuple[bool, bool, str]: ``(是否启动成功, 是否以提权方式启动, 错误说明)``。
    """
    updater = os.path.abspath(str(updater_vbs))
    new_dir = os.path.abspath(str(cwd))
    source = os.path.abspath(str(source_dir)) if source_dir else new_dir
    root = os.path.abspath(install_root) if install_root else install_root_from_new_dir(source)
    stage_base = (
        os.path.abspath(staging_root)
        if staging_root
        else get_launcher_data_dir("versions")
    )
    os.makedirs(stage_base, exist_ok=True)
    if result_file is None:
        result_file = os.path.join(stage_base, "updater_result.txt")
    if log_file is None:
        os.makedirs(os.path.join(stage_base, "logs"), exist_ok=True)
        log_file = os.path.join(stage_base, "logs", "updater.log")
    pid_text = str(int(pid))

    try:
        staged_updater, _temp_dir = _stage_updater_script(updater, stage_base)
    except OSError as exc:
        error = f"复制更新器脚本失败: {type(exc).__name__}: {exc}"
        if logger:
            logger(f"[Update] {error}")
        return False, False, error

    if os.name == "nt" and allow_elevation and needs_elevation(new_dir, root):
        params = _build_params(
            staged_updater, root, stage_base, source, version, pid_text,
            "elevated", result_file, log_file)
        ok, error = _launch_elevated("wscript.exe", params, source)
        if ok:
            if logger:
                logger("[Update] 检测到安装目录不可写，已请求管理员权限启动更新器")
            return True, True, ""
        if logger:
            logger(f"[Update] {error}")
        return False, False, error

    params = _build_params(
        staged_updater, root, stage_base, source, version, pid_text,
        "normal", result_file, log_file)
    try:
        subprocess.Popen(
            ["wscript.exe", staged_updater,
             "--root", root,
             "--stage", stage_base,
             "--source", source,
             "--version", str(version or ""),
             "--pid", pid_text,
             "--mode", "normal",
             "--result", result_file,
             "--log", log_file],
            cwd=source,
            close_fds=True,
        )
        return True, False, ""
    except OSError as exc:
        error = f"启动更新器失败: {type(exc).__name__}: {exc}"
        if logger:
            logger(f"[Update] {error}")
        return False, False, error
