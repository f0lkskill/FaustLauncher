"""单次验证 Steam 社区公开资料：python -m functions.base.player_core.steam_profile"""

import hashlib
from dataclasses import dataclass
from math import isfinite
from urllib.parse import urlsplit
from urllib.request import urlopen
from xml.etree import ElementTree

#: SteamID64 = 76561197960265728 + 32 位账号 ID
STEAM_ID64_BASE = 76561197960265728
#: 脱敏标识的版本前缀与固定盐；服务器只保存不可逆的摘要，不保存原始 SteamID。
STEAM_MASK_PREFIX = "st1-"
STEAM_MASK_SALT = "FaustLauncher.steam.v1"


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


def local_steam_id():
    """读取本机当前登录的 Steam 账号 SteamID64（只读注册表，不联网）。

    Returns:
        int | None: Steam 已登录时返回 SteamID64，否则返回 None。
    """
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Valve\Steam\ActiveProcess") as key:
            account = winreg.QueryValueEx(key, "ActiveUser")[0]
    except OSError:
        return None
    if not isinstance(account, int) or not 0 < account <= 0xffffffff:
        return None
    return STEAM_ID64_BASE + account


def mask_steam_id(steam_id) -> str:
    """把 SteamID64 转成不可逆的稳定脱敏标识。

    服务器只用这个摘要做「同一 Steam 身份」匹配，拿不到也无法还原原始
    SteamID；同一账号在任何机器上算出的值都相同，才能用于找回旧账号。
    """
    try:
        raw = str(int(steam_id))
    except (TypeError, ValueError):
        return ""
    digest = hashlib.sha256(
        (STEAM_MASK_SALT + ":" + raw).encode("utf-8")).hexdigest()
    return STEAM_MASK_PREFIX + digest[:32]


def masked_local_steam_id() -> str:
    """本机当前 Steam 账号的脱敏标识；没有登录 Steam 时返回空串。"""
    return mask_steam_id(local_steam_id())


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
