"""单次验证 Steam 社区公开资料：python -m functions.base.player_core.steam_profile"""

import os
from dataclasses import dataclass
from math import isfinite
from urllib.parse import urlsplit
from urllib.request import urlopen
from xml.etree import ElementTree

#: SteamID64 = 76561197960265728 + 32 位账号 ID
STEAM_ID64_BASE = 76561197960265728


@dataclass(frozen=True)
class SteamProfile:
    nickname: str
    avatar_url: str
    hours_total: float | None
    hours_2weeks: float | None


def _hours(value):
    if not value:
        return None
    try:
        hours = float(value.replace(",", ""))
    except ValueError:
        return None
    return hours if isfinite(hours) and hours >= 0 else None


def parse_profile(raw, steam_id):
    root = ElementTree.fromstring(raw)
    if root.tag != "profile" or root.findtext("steamID64") != str(steam_id):
        raise ValueError("Steam 账号不匹配")
    total = recent = None
    for game in root.findall("./mostPlayedGames/mostPlayedGame"):
        path = urlsplit(game.findtext("gameLink") or "").path
        if "1973530" in path.split("/") or game.findtext("gameName") == "Limbus Company":
            total = _hours(game.findtext("hoursOnRecord"))
            recent = _hours(game.findtext("hoursPlayed"))
            break
    return SteamProfile(root.findtext("steamID") or "", root.findtext("avatarFull") or "",
                        total, recent)


def _account_from_registry():
    """Steam 客户端运行时，从注册表读取当前登录账号的 32 位 ID。"""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Valve\Steam\ActiveProcess") as key:
            account = winreg.QueryValueEx(key, "ActiveUser")[0]
    except OSError:
        return None
    if not isinstance(account, int) or not 0 < account <= 0xffffffff:
        return None
    return account


def _account_from_userdata():
    """Steam 客户端未运行时，回退到 userdata/<账号ID>/config/localconfig.vdf。

    一台机器可能登录过多个 Steam 账号，取最近修改的那份配置对应的账号，
    通常就是当前正在使用的账号。
    """
    from functions.base.player_core.steam_playtime import localconfig_files

    best = None
    for path in localconfig_files():
        try:
            account = int(os.path.basename(
                os.path.dirname(os.path.dirname(path))))
            mtime = os.path.getmtime(path)
        except (TypeError, ValueError, OSError):
            continue
        if not 0 < account <= 0xffffffff:
            continue
        if best is None or mtime > best[0]:
            best = (mtime, account)
    return best[1] if best else None


def local_steam_id():
    """读取本机 Steam 账号 SteamID64（不联网，不依赖游戏运行）。

    优先读注册表的当前登录账号；Steam 客户端没开时用 userdata 目录回退。

    Returns:
        int | None: 能确定 Steam 账号时返回 SteamID64，否则返回 None。
    """
    account = _account_from_registry()
    if account is None:
        account = _account_from_userdata()
    if account is None:
        return None
    return STEAM_ID64_BASE + account


def local_steam_id_text() -> str:
    """本机当前 Steam 账号的 SteamID64 文本；没有登录 Steam 时返回空串。"""
    steam_id = local_steam_id()
    return str(steam_id) if steam_id is not None else ""


def fetch_once():
    from functions.extension.addon.addon_host import game_running

    if game_running():
        raise RuntimeError("游戏运行中，跳过查询")
    steam_id = local_steam_id()
    if steam_id is None:
        raise RuntimeError("Steam 未登录")
    with urlopen(f"https://steamcommunity.com/profiles/{steam_id}?xml=1", timeout=8) as response:
        raw = response.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise ValueError("响应过大")
    return parse_profile(raw, steam_id)


if __name__ == "__main__":
    try:
        profile = fetch_once()
    except (OSError, ValueError, RuntimeError, ElementTree.ParseError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__) from None
    print(f"nickname={bool(profile.nickname)} avatar={bool(profile.avatar_url)} "
          f"total_hours={profile.hours_total} recent_hours={profile.hours_2weeks}")
