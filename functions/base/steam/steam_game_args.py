"""把「高级启动项」设置合成为 Steam LaunchOptions 并写入。

写进 Steam 的格式是 ``%command% <参数...>``：``%command%`` 是 Steam 对
游戏本体启动命令的占位符，后面的参数由 Steam 原样追加给游戏。参数为空且
没开 D3D11 时写入**空文本**，不会留下孤零零的 ``%command%``。

两个设置项的分工：

* ``steam_launch_args``：用户自己写的额外参数，空格分隔，不需要写
  ``%command%``。
* ``steam_force_d3d11``：只控制是否把 ``-force-d3d11`` 追加到参数末尾，
  不写回设置文本 —— 关掉开关时能干净地把它去掉。

写入动作沿用 :mod:`functions.base.steam.steam_launch_options` 的完整流程：
强杀 Steam → 写 localconfig.vdf → 重新拉起 Steam。已经与目标一致时直接
返回，不关 Steam 也不碰文件。
"""

from __future__ import annotations

from functions.base.steam import steam_launch_options as _slo
from functions.base.config.settings_manager import get_settings_manager

COMMAND_TOKEN = "%command%"
D3D11_FLAG = "-force-d3d11"
ARGS_KEY = "steam_launch_args"
D3D11_KEY = "steam_force_d3d11"

__all__ = [
    "COMMAND_TOKEN",
    "D3D11_FLAG",
    "ARGS_KEY",
    "D3D11_KEY",
    "normalize_args",
    "build_launch_options",
    "sync_from_settings",
]


def normalize_args(text) -> str:
    """把用户写的一行参数压成以单空格分隔的字符串。

    Args:
        text: 设置项里的原始文本，也可能是 None。

    Returns:
        str: 去掉首尾与重复空白后的参数串；没有参数时返回空串。
    """

    return " ".join(str(text or "").split())


def build_launch_options(args, force_d3d11: bool) -> str:
    """拼出要写进 LaunchOptions 的完整字符串。

    Args:
        args: 用户参数（未含 ``%command%``），空格分隔。
        force_d3d11: 是否追加 ``-force-d3d11``。

    Returns:
        str: ``%command% <args>`` 形式；参数为空且没开 D3D11 时返回空串
        （等价于清空启动项）。
    """

    parts = normalize_args(args).split()
    if force_d3d11 and D3D11_FLAG not in {part.lower() for part in parts}:
        parts.append(D3D11_FLAG)
    if not parts:
        return ""
    return " ".join([COMMAND_TOKEN, *parts])


def _norm(text) -> str:
    """把启动项压成可直接比较的形式（Steam 会改写大小写和空白）。"""

    return " ".join(str(text or "").split()).lower()


def _current_value():
    """读当前已登录账号的 LaunchOptions；读失败返回 None。"""

    got = _slo.get_launch_options()
    if not got.get("ok"):
        return None
    return str(got.get("value") or "")


def sync_from_settings(manager=None, *, all_accounts: bool = True,
                       restart_steam: bool = True,
                       kill_timeout: float = 20.0) -> dict:
    """按当前设置写入 Steam 高级启动项。

    Args:
        manager: 设置管理器；None 时取全局单例。
        all_accounts: 是否写给 userdata 下所有 Steam 账号。
        restart_steam: 写完是否重新拉起 Steam。
        kill_timeout: 强杀 Steam 的最长等待秒数。

    Returns:
        dict: ``ok`` / ``changed`` / ``value`` / ``previous`` / ``steps`` /
        ``message`` / ``error``。已经处于目标状态时不关 Steam。
    """

    manager = manager or get_settings_manager()
    args = normalize_args(manager.get_setting(ARGS_KEY))
    force = bool(manager.get_setting(D3D11_KEY))
    current = _current_value()
    if current is None:
        return {
            "ok": False, "changed": False, "value": "", "previous": "",
            "steps": [], "message": "",
            "error": "读取 Steam 启动项失败（找不到 localconfig.vdf）",
        }

    target = build_launch_options(args, force)
    current_tokens = current.split()
    if not target and current and not args and (
            not current_tokens or current_tokens[0] != COMMAND_TOKEN):
        # 目标为空、但 VDF 里不是我们写的 %command% 形式（别家绑定/用户手写）：
        # 不替用户清空。
        return {
            "ok": True, "changed": False, "value": current, "previous": current,
            "steps": [], "message": "Steam 启动项里是自定义内容，未做改动",
            "error": "",
        }

    if _norm(current) == _norm(target):
        return {
            "ok": True, "changed": False, "value": current, "previous": current,
            "steps": [], "message": "Steam 高级启动项已经是目标状态，无需改动",
            "error": "",
        }

    written = _slo.apply_launch_options(
        target, all_accounts=all_accounts, restart_steam=restart_steam,
        kill_timeout=kill_timeout)
    write_step = next((step for step in written.get("steps", [])
                       if step.get("step") == "write"), {})
    return {
        "ok": bool(written.get("ok")),
        "changed": True,
        "value": target,
        "previous": current,
        "steps": written.get("steps", []),
        "message": write_step.get("detail") or ("已写入 Steam 高级启动项" if written.get("ok") else ""),
        "error": written.get("error", ""),
    }
