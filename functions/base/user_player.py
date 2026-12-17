"""启动器账号隔离的本地玩家快照。无网络依赖。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from functions.base import steam_playtime, user_system
from functions.base.settings_manager import get_settings_manager


@dataclass(frozen=True)
class PlayerProfile:
    name: str
    achievements: tuple[str, ...]
    steam_seconds: int | None
    steam_accounts: int
    level: int | None = None


@dataclass(frozen=True)
class PlayerSnapshot:
    profile: PlayerProfile
    captured_at: str
    identities: tuple[int, ...] | None = None
    egos: tuple[int, ...] | None = None
    resources: tuple[tuple[str, int], ...] | None = None

    def summary(self):
        return {
            "level": self.profile.level,
            "achievements": len(self.profile.achievements),
            "steam_seconds": self.profile.steam_seconds,
            "steam_accounts": self.profile.steam_accounts,
            "identities": None if self.identities is None else len(self.identities),
            "egos": None if self.egos is None else len(self.egos),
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
    profile = PlayerProfile(
        str(get_settings_manager().get_setting("user_name") or ""),
        tuple(map(str, done)) if isinstance(done, list) else (),
        seconds, steam.get("accounts", 0),
        previous.profile.level if previous else None,
    )
    return PlayerSnapshot(profile, datetime.now(timezone.utc).isoformat(),
                          previous.identities if previous else None,
                          previous.egos if previous else None,
                          previous.resources if previous else None)


class PlayerReader:
    def __init__(self, owner):
        self._owner = owner

    def snapshot(self):
        return self._owner.snapshot()

    def summary(self):
        data = self.snapshot()
        return data.summary() if data else None


class PlayerManager:
    def __init__(self):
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
            if event == "account":
                self._generation += 1
                self._snapshot = None
            generation = self._generation
        if not _enabled():
            print("[Player] 本地玩家数据已关闭")
            return None
        return self._pool.submit(self._refresh, event, generation)

    def _refresh(self, event, generation):
        try:
            user = user_system.load_user()
            key = _account(user)
            path = Path(user_system.user_dir()) / "player.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            refresh = event != "startup" or get_settings_manager().get_setting(
                "refresh_player_on_start") is not False
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE IF NOT EXISTS profiles "
                           "(account TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                data = _cache(db, key)
                if refresh:
                    data = _collect(user, data)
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


manager = PlayerManager()
