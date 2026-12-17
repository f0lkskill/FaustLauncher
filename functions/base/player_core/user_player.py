"""启动器账号隔离的本地玩家快照。无网络依赖。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from functions.base.player_core import steam_playtime, user_system
from functions.base.config.settings_manager import get_settings_manager


@dataclass(frozen=True)
class PlayerProfile:
    """玩家基本信息：启动器本地资料与官方游戏账号概览。"""
    name: str
    achievements: tuple[str, ...]
    steam_seconds: int | None
    steam_accounts: int
    level: int | None = None
    game_uid: int | None = None
    exp: int | None = None


@dataclass(frozen=True)
class PlayerSnapshot:
    profile: PlayerProfile
    captured_at: str
    # 只保留已持有的人格 / E.G.O 编号用于计数，界面只显示数量。
    identities: tuple[int, ...] | None = None
    egos: tuple[int, ...] | None = None
    resources: tuple[tuple[str, int], ...] | None = None
    game_updated_at: str | None = None
    current_story_node: int | None = None
    stamina_recover_at: str | None = None

    def summary(self):
        resources = dict(self.resources) if self.resources is not None else {}
        return {
            "level": self.profile.level,
            "exp": self.profile.exp,
            "game_updated_at": self.game_updated_at,
            "achievements": len(self.profile.achievements),
            "steam_seconds": self.profile.steam_seconds,
            "steam_accounts": self.profile.steam_accounts,
            "identities": None if self.identities is None else len(self.identities),
            "egos": None if self.egos is None else len(self.egos),
            "stamina": resources.get("stamina"),
            "lunacy": resources.get("lunacy"),
            "modules": resources.get("modules"),
        }


def _enabled():
    return get_settings_manager().get_setting("enable_local_player") is not False


def _account(user):
    uid = user_system._value(user, "user_id", "")
    if not uid:
        raise ValueError("missing account")
    return hashlib.sha256(str(uid).encode()).hexdigest()


def _cache(db, key):
    row = db.execute("SELECT payload FROM profiles WHERE account=?", (key,)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row[0])
        profile = data["profile"]
        profile["achievements"] = tuple(profile["achievements"])
        data["profile"] = PlayerProfile(**profile)
        for field in ("identities", "egos"):
            if data.get(field) is not None:
                data[field] = tuple(data[field])
        if data.get("resources") is not None:
            data["resources"] = tuple(map(tuple, data["resources"]))
        return PlayerSnapshot(**data)
    except (KeyError, TypeError, ValueError):
        return None


def _collect(user, previous):
    # Steam 现有读取器取本机多个账号中的最大时长，不代表已绑定游戏账号。
    steam = steam_playtime.read_playtime()
    seconds = steam.get("seconds") if steam.get("ok") else None
    if seconds is None and previous:
        seconds = previous.profile.steam_seconds
    done = user_system._value(user, "completed_achievements", [])
    base = previous.profile if previous else PlayerProfile(
        "", (), None, 0)
    profile = replace(
        base,
        name=str(get_settings_manager().get_setting("user_name") or ""),
        achievements=tuple(map(str, done)) if isinstance(done, list) else (),
        steam_seconds=seconds,
        steam_accounts=steam.get("accounts", 0),
    )
    if previous:
        return replace(previous, profile=profile,
                       captured_at=datetime.now(timezone.utc).isoformat())
    return PlayerSnapshot(profile, datetime.now(timezone.utc).isoformat())


def parse_full_response(snapshot, response):
    """仅接受完整资源视图。缺失或损坏的数据不能把旧库存清零。"""
    def number(value, minimum=0):
        if type(value) is not int or value < minimum:
            raise ValueError("invalid player number")
        return value

    def optional_int(value, minimum=0):
        return value if type(value) is int and value >= minimum else None

    def optional_str(value):
        return value if isinstance(value, str) and value else None

    def collected_ids(rows, key):
        result = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("invalid collection row")
            identifier = number(row.get(key), 1)
            if identifier in seen:
                raise ValueError("duplicate collection id")
            seen.add(identifier)
            result.append(identifier)
        return tuple(sorted(result))

    updated = response.get("updated") if isinstance(response, dict) else None
    if not isinstance(updated, dict):
        raise ValueError("missing updated")
    info, rows = updated.get("userInfo"), updated.get("itemList")
    if not isinstance(info, dict) or not isinstance(rows, list):
        raise ValueError("incomplete player view")
    personality_rows = updated.get("personalityList")
    ego_rows = updated.get("egoList")
    if not isinstance(personality_rows, list) or not isinstance(ego_rows, list):
        raise ValueError("incomplete collection view")
    level = number(info.get("level"), 1)
    items = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid item")
        item = number(row.get("item_id"), 1)
        if item in items:
            raise ValueError("duplicate item")
        items[item] = number(row.get("num"))
    resources = {"stamina": number(info.get("stamina")),
                 "lunacy": items.get(2, 0), "modules": items.get(11, 0)}
    resources.update({f"item:{key}": value for key, value in items.items()})
    profile = replace(
        snapshot.profile,
        level=level,
        game_uid=optional_int(info.get("uid"), 1),
        exp=optional_int(info.get("exp")),
    )
    return replace(
        snapshot,
        profile=profile,
        identities=collected_ids(personality_rows, "personality_id"),
        egos=collected_ids(ego_rows, "ego_id"),
        resources=tuple(sorted(resources.items())),
        current_story_node=optional_int(info.get("current_storybattle_nodeid")),
        stamina_recover_at=optional_str(info.get("last_stamina_recover")),
        game_updated_at=datetime.now(timezone.utc).isoformat(),
    )


class PlayerReader:
    def __init__(self, owner):
        self._owner = owner

    def snapshot(self):
        return self._owner.snapshot()

    def summary(self):
        data = self.snapshot()
        return data.summary() if data else None

    def get_item(self, item_id):
        data = self.snapshot()
        if not data or data.resources is None:
            return None
        key = {2: "lunacy", 11: "modules"}.get(item_id, f"item:{item_id}")
        return dict(data.resources).get(key)


def _running():
    from functions.extension.addon.addon_host import game_running
    return game_running()


def _official_fetch(account_key, event):
    """官方提供器：每次事件只做一轮取票、登录和全量读取，失败直接抛出。"""
    from functions.base.player_core import official_login
    return official_login.fetch_profile_response()


def _check_binding(db, account_key, game_uid):
    """校验启动器账号与游戏 UID 的一对一绑定，首次见到时写入。"""
    if game_uid is None:
        return True
    db.execute("CREATE TABLE IF NOT EXISTS bindings "
               "(account TEXT PRIMARY KEY, game_uid INTEGER NOT NULL UNIQUE)")
    row = db.execute("SELECT game_uid FROM bindings WHERE account=?",
                     (account_key,)).fetchone()
    if row is not None:
        return row[0] == game_uid
    other = db.execute("SELECT account FROM bindings WHERE game_uid=?",
                       (game_uid,)).fetchone()
    if other is not None:
        return False
    db.execute("INSERT INTO bindings VALUES (?, ?)", (account_key, game_uid))
    return True


class PlayerManager:
    def __init__(self, *, fetch_official=None, game_running=_running):
        # 提供器只返回官方全量响应；账号绑定在落库前统一校验。
        self._fetch_official = fetch_official
        self._game_running = game_running
        self._playing = False
        self._started = False
        self._cycle = 0
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="player")
        self._lock = threading.Lock()
        self._generation = 0
        self._snapshot = None
        self.reader = PlayerReader(self)

    def snapshot(self):
        if _enabled():
            with self._lock:
                return self._snapshot
        return None

    def trigger(self, event):
        if event not in ("startup", "account", "game_start", "game_exit"):
            raise ValueError(event)
        with self._lock:
            if event == "startup":
                if self._started:
                    return None
                self._started = True
                print("[Player] 启动器初始化：触发玩家数据刷新")
            if event == "game_start":
                self._playing = True
                self._cycle += 1
                return None
            if event == "game_exit":
                if not self._playing:
                    return None
                self._playing = False
            cycle = self._cycle
            if event == "account":
                self._generation += 1
                self._snapshot = None
            generation = self._generation
        if not _enabled():
            print("[Player] 本地玩家数据已关闭")
            return None
        return self._pool.submit(self._refresh, event, generation, cycle)

    def _refresh(self, event, generation, cycle):
        try:
            with self._lock:
                if generation != self._generation or not _enabled():
                    return None
            user = user_system.load_user()
            key = _account(user)
            path = Path(user_system.user_dir()) / "player.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            refresh = event != "startup" or get_settings_manager().get_setting(
                "refresh_player_on_start") is not False
            response = None
            if refresh or event == "startup":
                running = self._game_running()
                with self._lock:
                    if generation != self._generation or cycle != self._cycle:
                        return None
                    if event == "startup" and running:
                        self._playing = True
                    refresh = refresh and not (running or self._playing)
            if refresh and self._fetch_official is not None:
                try:
                    response = self._fetch_official(key, event)
                except Exception as exc:
                    print(f"[Player] 官方资料获取失败: {type(exc).__name__}")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE IF NOT EXISTS profiles "
                           "(account TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                data = _cache(db, key)
                if refresh:
                    data = _collect(user, data)
                    if response is not None:
                        try:
                            candidate = parse_full_response(data, response)
                        except ValueError:
                            print("[Player] 全量资料无效，保留上次游戏数据")
                        else:
                            if _check_binding(db, key,
                                              candidate.profile.game_uid):
                                data = candidate
                            else:
                                print("[Player] 游戏账号与启动器账号绑定不一致，"
                                      "保留上次游戏数据")
                    db.execute("INSERT OR REPLACE INTO profiles VALUES (?, ?)",
                               (key, json.dumps(asdict(data))))
            with self._lock:
                if generation != self._generation:
                    return None
                self._snapshot = data
            print(f"[Player] {event} {'local' if refresh else 'cache'}: "
                  f"{data.summary() if data else 'empty'}")
            return data
        except Exception as exc:
            print(f"[Player] {event} 读取失败: {type(exc).__name__}")
            return None


manager = PlayerManager(fetch_official=_official_fetch)
