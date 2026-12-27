"""启动版本更新器，并在需要时请求管理员权限。

更新器脚本位于 ``cache/new_version/FaustLauncher/updater.vbs``。启动器在
退出前拉起它；若安装目录不可写（例如安装在 Program Files 下），则先通过
``ShellExecute`` 的 ``runas`` 动词以管理员权限启动更新器，避免更新器因
权限不足无法替换文件。普通便携目录仍以普通权限运行，不额外弹 UAC。
"""

from __future__ import annotations

import os
import subprocess
import tempfile


def install_root_from_new_dir(new_dir):
    """由 ``.../cache/new_version/FaustLauncher`` 推回安装根目录。"""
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
    if not _can_write_dir(root):
        return True
    cache_dir = os.path.join(root, "cache")
    if os.path.isdir(cache_dir) and not _can_write_dir(cache_dir):
        return True
    return False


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
                   allow_elevation=True, logger=None):
    """启动 ``updater.vbs``。

    Args:
        updater_vbs: 更新器脚本绝对路径。
        cwd: 更新器工作目录（新版本解压目录）。
        pid: 当前启动器 PID，供更新器等待退出。
        install_root: 安装根目录；默认由 ``cwd`` 推导。
        allow_elevation: 是否允许在目录不可写时请求管理员权限。
        logger: 可选的日志输出函数。

    Returns:
        tuple[bool, bool, str]: ``(是否启动成功, 是否以提权方式启动, 错误说明)``。
    """
    updater = os.path.abspath(str(updater_vbs))
    new_dir = os.path.abspath(str(cwd))
    root = os.path.abspath(install_root) if install_root else install_root_from_new_dir(new_dir)
    pid_text = str(int(pid))

    if os.name == "nt" and allow_elevation and needs_elevation(new_dir, root):
        params = f'"{updater}" {pid_text} elevated'
        ok, error = _launch_elevated("wscript.exe", params, new_dir)
        if ok:
            if logger:
                logger("[Update] 检测到安装目录不可写，已请求管理员权限启动更新器")
            return True, True, ""
        if logger:
            logger(f"[Update] {error}")
        return False, False, error

    try:
        subprocess.Popen(
            ["wscript.exe", updater, pid_text, "normal"],
            cwd=new_dir,
            close_fds=True,
        )
        return True, False, ""
    except OSError as exc:
        error = f"启动更新器失败: {type(exc).__name__}: {exc}"
        if logger:
            logger(f"[Update] {error}")
        return False, False, error
