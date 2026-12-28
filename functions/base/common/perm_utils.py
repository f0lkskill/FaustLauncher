"""Windows ACL 归一化工具：保证写入游戏目录的汉化/资源目录可被游戏读取。

背景
----
启动器把汉化包复制到游戏目录（``LimbusCompany_Data/Lang/<包名>``）时，目标
目录会继承父目录（游戏 ``Lang`` 目录）的 ACL。若该父目录曾由管理员安装、
提权进程创建或从其他机器复制而来，带有“仅管理员可访问”的 ACL 或外部属主
（表现为“无所有者 / 打开需要管理员权限”），那么以普通用户权限经 Steam 启动
的游戏进程将无法读取汉化文件，最终汉化静默失败。

本模块在复制/写回后对目标目录做一次幂等的 ACL 归一化：关闭继承（避免继续
继承上层可能损坏的 ACL），显式授予当前用户/Users/Everyone 读取权限、
Administrators/SYSTEM 完全控制，并把属主改回当前用户（尽力而为）。这样无论
游戏由哪个本地用户启动都能读到汉化文件，且启动器自身仍能继续写入。

所有函数都是“尽力而为”：失败只返回 False/记录日志，绝不抛出异常打断启动。
"""

from __future__ import annotations

import os
import subprocess

#: 目标 ACL（icacls 每个 ACE 必须是独立参数）：Users=修改(供启动器继续写)，
#: Everyone=读(供游戏读)，Administrators/SYSTEM=完全控制。``(OI)(CI)`` 表示
#: 向下传播给子项。
_GRANT_ACES = [
    "*S-1-5-32-545:(OI)(CI)M",      # BUILTIN\Users -> 修改
    "*S-1-1-0:(OI)(CI)RX",          # Everyone      -> 读取+执行
    "*S-1-5-32-544:(OI)(CI)F",      # Administrators-> 完全控制
    "*S-1-5-18:(OI)(CI)F",          # SYSTEM        -> 完全控制
]


def _run_icacls(args: list[str]) -> bool:
    """执行一次 ``icacls`` 并返回是否成功；非 Windows/异常返回 False。"""
    if os.name != "nt":
        return False
    try:
        result = subprocess.run(
            ["icacls.exe", *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
            timeout=180,
        )
        return result.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def ensure_readable_tree(path: str) -> bool:
    """让 ``path`` 及其子树对普通用户可读，且属主尽量恢复为当前用户。

    Args:
        path: 已写入游戏目录的目标目录（如 ``.../Lang/LLC_zh-CN``）。

    Returns:
        是否至少成功授予读取权限；失败返回 False 但不抛出。
    """
    if not path or not os.path.isdir(path):
        return False

    # 先授予权限，再处理属主与继承：
    #   - 若先关闭继承，OWNER RIGHTS 这类“仅继承”ACE 会被转成不作用于自身的
    #     形态，导致调用方（哪怕是属主）立刻失去写入 DACL 的能力，后续授权失败。
    #   - 复制刚完成时启动器仍是目录属主/创建者，此时授予读取权限必然成功。
    # 显式授予读取/修改/完全控制，并向下传播（含未来新建子项）。
    ok = _run_icacls([path, "/grant:r", *_GRANT_ACES, "/T", "/C", "/Q"])

    # 关闭继承：上层（可能损坏的）ACL 不再继续传播到本目录，已继承的 ACE
    # 会保留为显式 ACE；这一步放在授权之后，避免调用方失去修改 DACL 的能力。
    _run_icacls([path, "/inheritance:d", "/T", "/C", "/Q"])
    try:
        import getpass

        owner = (getpass.getuser() or "").strip()
        if owner:
            _run_icacls([path, "/setowner", owner, "/T", "/C", "/Q"])
    except Exception:  # noqa: BLE001
        pass

    if not ok:
        print(f"[Perm] 无法为汉化目录授予读取权限: {path}")
    return ok


def _acl_grants_read(path: str) -> bool:
    """判断 ``path`` 的 ACL 是否已对普通用户/Everyone 授予读取权限。"""
    if not path or not os.path.isdir(path):
        return False
    try:
        result = subprocess.run(
            ["icacls.exe", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
            timeout=60,
        )
        out = result.stdout.decode("gb18030", "replace")
        # Everyone 或 BUILTIN\Users 带读/改/完全控制权限即可。
        for token in ("Everyone:", "BUILTIN\\Users:"):
            if token in out:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


#: 会话内已尝试提权修复，避免每次游戏启动都弹 UAC。
_elevated_repair_attempted = False


def _repair_elevated(path: str) -> bool:
    """通过一次性 UAC 提权 icacls 修复 ``path`` 的 ACL（仅普通修复失败时）。"""
    global _elevated_repair_attempted
    if os.name != "nt" or _elevated_repair_attempted:
        return False
    _elevated_repair_attempted = True
    try:
        import ctypes
        import getpass
        import time

        owner = (getpass.getuser() or "").strip()
        params = '"{}" /grant:r {} /T /C /Q'.format(path, " ".join(_GRANT_ACES))
        if owner:
            params += ' /setowner "{}" /T /C /Q'.format(owner)
        # runas 提权运行 icacls；ShellExecuteW 返回 >32 表示已启动提权进程。
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "icacls.exe", params, None, 0)
        if result <= 32:
            return False
        # 提权进程异步运行，轮询等待目录变为可读（上限 30 秒）。
        deadline = time.time() + 30
        while time.time() < deadline:
            if _acl_grants_read(path):
                return True
            time.sleep(0.5)
        return _acl_grants_read(path)
    except Exception:  # noqa: BLE001
        return False


def repair_readable_tree(path: str) -> bool:
    """确保 ``path`` 对普通用户可读；普通修复失败时尝试一次性提权修复。

    Args:
        path: 目标目录（游戏 ``Lang/<包名>`` 或启动器 ``lang/<包名>``）。

    Returns:
        最终是否可读；失败返回 False 但不抛出。
    """
    if not path or not os.path.isdir(path):
        return False
    if ensure_readable_tree(path) and _acl_grants_read(path):
        return True
    if _repair_elevated(path):
        return True
    # 提权后再次尝试普通归一化（刷新属主/继承），并确认最终可读。
    ensure_readable_tree(path)
    return _acl_grants_read(path)

