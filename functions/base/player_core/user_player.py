"""启动器账号隔离的本地玩家快照。无网络依赖。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from functions.base.player_core import steam_playtime, user_system
from functions.base.config.settings_manager import get_settings_manager
from functions.base.game.game_log import game_launched_since, latest_log_activity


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
    friend_code: str | None = None
    # 启动器按游戏日志累计的启动次数，与成就一样保存在本地玩家资料中。
    game_launches: int = 0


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
    # 主线进度取自 mainChapterStateList，current_story_node 只是当前战斗节点。
    story_subchapter_id: int | None = None
    story_cleared_nodes: int | None = None
    story_total_nodes: int | None = None
    # 邮箱中尚未领取的邮件数量；None 表示未知。
    mail_count: int | None = None

    def summary(self):
        resources = dict(self.resources) if self.resources is not None else {}
        return {
            "level": self.profile.level,
            "exp": self.profile.exp,
            "game_updated_at": self.game_updated_at,
            "achievements": len(self.profile.achievements),
            "game_launches": self.profile.game_launches,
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
        data = {k: v for k, v in data.items()
                if k in PlayerSnapshot.__dataclass_fields__}
        profile = {k: v for k, v in data["profile"].items()
                   if k in PlayerProfile.__dataclass_fields__}
        profile["achievements"] = tuple(profile.get("achievements") or ())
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
    try:
        launches = max(0, int(user_system._value(user, "game_launches", 0) or 0))
    except (TypeError, ValueError):
        launches = 0
    base = previous.profile if previous else PlayerProfile(
        "", (), None, 0)
    profile = replace(
        base,
        name=str(get_settings_manager().get_setting("user_name") or ""),
        achievements=tuple(map(str, done)) if isinstance(done, list) else (),
        game_launches=launches,
        steam_seconds=seconds,
        steam_accounts=steam.get("accounts", 0),
    )
    if previous:
        return replace(previous, profile=profile,
                       captured_at=datetime.now(timezone.utc).isoformat())
    return PlayerSnapshot(profile, datetime.now(timezone.utc).isoformat())


def parse_story_progress(chapters):
    """从 mainChapterStateList 取最近有通关记录的主线章节（100 段）。"""
    if not isinstance(chapters, list):
        return None, None, None
    best = None
    for chapter in chapters:
        if not isinstance(chapter, dict):
            continue
        subs = chapter.get("subcss")
        if not isinstance(subs, list):
            continue
        for sub in subs:
            if not isinstance(sub, dict):
                continue
            sub_id = sub.get("id")
            if type(sub_id) is not int or not (100 <= sub_id < 200):
                continue
            nodes = sub.get("nss")
            if not isinstance(nodes, list):
                continue
            total = 0
            cleared = 0
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                node_id = node.get("id")
                if type(node_id) is not int or node_id <= 0:
                    continue
                ct = node.get("ct")
                if ct == 3:  # NOTEXIST
                    continue
                total += 1
                if ct in (1, 2):  # CLEAR / EXCLEAR
                    cleared += 1
            if cleared <= 0:
                continue
            if best is None or sub_id > best[0]:
                best = (sub_id, cleared, total)
    if best is None:
        return None, None, None
    return best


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
    friend_code = optional_str(
        response.get("public_uid") if isinstance(response, dict) else None)
    profile = replace(
        snapshot.profile,
        level=level,
        game_uid=optional_int(info.get("uid"), 1),
        exp=optional_int(info.get("exp")),
        friend_code=friend_code or snapshot.profile.friend_code,
    )
    story_sub, story_cleared, story_total = parse_story_progress(
        updated.get("mainChapterStateList"))
    mail_rows = updated.get("mailList")
    # 已领取的邮件会从 mailList 删除，因此行数即未领取邮件数；
    # 字段缺失时保留上次有效数量，不把旧值清零。
    mail_count = (len(mail_rows) if isinstance(mail_rows, list)
                  else snapshot.mail_count)
    now_iso = datetime.now(timezone.utc).isoformat()
    return replace(
        snapshot,
        profile=profile,
        identities=collected_ids(personality_rows, "personality_id"),
        egos=collected_ids(ego_rows, "ego_id"),
        resources=tuple(sorted(resources.items())),
        current_story_node=optional_int(info.get("current_storybattle_nodeid")),
        stamina_recover_at=optional_str(info.get("last_stamina_recover")),
        game_updated_at=now_iso,
        story_subchapter_id=story_sub,
        story_cleared_nodes=story_cleared,
        story_total_nodes=story_total,
        mail_count=mail_count,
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


def _ensure_state(db):
    db.execute("CREATE TABLE IF NOT EXISTS states "
               "(account TEXT PRIMARY KEY, dirty INTEGER NOT NULL DEFAULT 1)")


def _dirty(db, account_key):
    """未记录过的账号视为尚未获取，需要刷新。"""
    _ensure_state(db)
    row = db.execute("SELECT dirty FROM states WHERE account=?",
                     (account_key,)).fetchone()
    return True if row is None else bool(row[0])


_STALE_SYNC_INTERVAL = timedelta(days=1)


def _stale_sync_due(data, now=None):
    """上次同步官方资料距今超过一天时强制同步一次。"""
    if data is None or data.resources is None:
        return False
    stamp = data.game_updated_at or data.captured_at
    if not isinstance(stamp, str) or not stamp:
        return True
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return current - when >= _STALE_SYNC_INTERVAL


def _set_dirty(db, account_key, dirty):
    _ensure_state(db)
    db.execute("INSERT INTO states VALUES (?, ?) "
               "ON CONFLICT(account) DO UPDATE SET dirty=excluded.dirty",
               (account_key, 1 if dirty else 0))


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
        self._startup_task = None
        self._startup_launch_changed = False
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
                print("[Player] 启动器初始化：检查玩家数据刷新标签")
            if event == "game_start":
                self._playing = True
                self._cycle += 1
                enabled = _enabled()
                task = None
                if enabled:
                    task = self._pool.submit(self._mark_dirty)
                return task
            if event == "game_exit":
                # 游戏退出必定刷新一次，即使启动器没有观察到启动事件。
                self._playing = False
            cycle = self._cycle
            if event == "account":
                self._generation += 1
                self._snapshot = None
            generation = self._generation
        if not _enabled():
            print("[Player] 本地玩家数据已关闭")
            return None
        task = self._pool.submit(self._refresh, event, generation, cycle)
        if event == "startup":
            with self._lock:
                self._startup_task = task
        return task

    def wait_startup(self, timeout=120):
        """等待启动器初始化检查完成，返回是否检测到启动变化。"""
        with self._lock:
            task = self._startup_task
        if task is not None:
            try:
                task.result(timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                print(f"[Player] 等待初始化检查失败: {type(exc).__name__}")
        return self.startup_launch_changed

    def force_refresh(self):
        """手动强制刷新一次；忽略待刷新标签与初始化开关，游戏运行中不取票。"""
        if not _enabled():
            print("[Player] 本地玩家数据已关闭")
            return None
        with self._lock:
            if self._playing:
                print("[Player] 游戏运行中，跳过强制刷新")
                return None
            generation = self._generation
            cycle = self._cycle
        return self._pool.submit(self._refresh, "manual", generation, cycle)

    def refresh_now(self, timeout=120):
        """等待手动强制刷新完成，失败时保留旧快照并返回 None。"""
        task = self.force_refresh()
        if task is None:
            return None
        try:
            return task.result(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            print(f"[Player] 强制刷新等待失败: {type(exc).__name__}")
            return None

    def _mark_dirty(self):
        """游戏启动即标记待刷新；即使启动器在游戏退出前关闭也不会漏刷。"""
        try:
            user = user_system.load_user()
            key = _account(user)
            path = Path(user_system.user_dir()) / "player.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                _set_dirty(db, key, True)
            print("[Player] 游戏启动：已标记玩家数据待刷新")
        except Exception as exc:
            print(f"[Player] 写入刷新标签失败: {type(exc).__name__}")
        return None

    @property
    def startup_launch_changed(self):
        """启动器初始化时是否检测到新的启动变化（用于按需触发统一上传）。"""
        return bool(self._startup_launch_changed)

    def _record_launches(self, event):
        try:
            recorded = user_system.record_game_launches_from_logs()
        except Exception as exc:  # noqa: BLE001
            print(f"[Player] 记录游戏启动次数失败: {type(exc).__name__}")
            return 0
        added = int(recorded.get("added") or 0)
        if added > 0:
            print(f"[Player] {event}：记录游戏启动 +{added} 次"
                  f"（累计 {recorded.get('count')} 次）")
        return added

    def _refresh(self, event, generation, cycle):
        try:
            with self._lock:
                if generation != self._generation or not _enabled():
                    return None
            if event == "startup":
                self._startup_launch_changed = False
            user = user_system.load_user()
            key = _account(user)
            path = Path(user_system.user_dir()) / "player.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE IF NOT EXISTS profiles "
                           "(account TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                dirty = _dirty(db, key)
                data = _cache(db, key)
                if event == "game_exit" and not dirty:
                    _set_dirty(db, key, True)
                    dirty = True
                running = self._game_running()
                launch_added = 0
                launched_offline = False
                if event == "game_exit":
                    # 游戏已退出，日志已写完：顺带把这次启动记入玩家字段。
                    launch_added = self._record_launches("游戏退出")
                if event == "startup":
                    if data is not None:
                        # 启动器未运行时玩家自己开过游戏：日志时间晚于上次官方同步，
                        # 说明快照可能已过期，按 dirty 处理并补取一次官方资料。
                        stamp = data.game_updated_at or data.captured_at
                        try:
                            launched_offline = game_launched_since(stamp)
                        except Exception:  # noqa: BLE001
                            launched_offline = False
                    if not running:
                        # 运行中的日志仍在写入，等退出时再统计，避免同一会话重复计数。
                        launch_added = self._record_launches("启动器初始化")
                    if launched_offline or launch_added > 0:
                        activity = latest_log_activity()
                        if data is not None:
                            print("[Player] 启动器初始化：检测到新的游戏启动记录"
                                  f"（{activity.get('path') or 'Player.log'}），"
                                  "标记待刷新并触发统一上传")
                        _set_dirty(db, key, True)
                        dirty = True
                    elif data is not None:
                        print("[Player] 启动器初始化：未发现启动器关闭期间的游戏启动记录")
                    try:
                        pending = user_system.launches_upload_pending()
                    except Exception:  # noqa: BLE001
                        pending = False
                    self._startup_launch_changed = bool(launched_offline
                                                        or launch_added > 0
                                                        or pending)
                if launch_added > 0:
                    # 启动次数已落盘：重新读取用户数据，确保快照写入最新计数。
                    user = user_system.load_user()
                refresh_start = get_settings_manager().get_setting(
                    "refresh_player_on_start") is not False
                if event in ("game_exit", "manual"):
                    want_fetch = True
                elif event == "startup":
                    # 旧快照缺少后来新增的好友码时，初始化补取一次；
                    # 官方资料超过一天未同步时强制走完整链路刷新一次。
                    needs_friend_code = (
                        data is not None and data.resources is not None
                        and not data.profile.friend_code)
                    want_fetch = (_stale_sync_due(data) or
                                  (refresh_start and (dirty or needs_friend_code)))
                else:  # account
                    want_fetch = dirty
                running = self._game_running()
                with self._lock:
                    if generation != self._generation:
                        return None
                    if event != "startup" and cycle != self._cycle:
                        return None
                    if event == "startup" and running:
                        self._playing = True
                    if event != "game_exit" and want_fetch and (running or self._playing):
                        want_fetch = False
                if event == "startup" and running:
                    # 启动器打开时游戏正在运行：标记待刷新，等游戏退出后获取。
                    _set_dirty(db, key, True)
                    dirty = True
                response = None
                if want_fetch and self._fetch_official is not None:
                    try:
                        response = self._fetch_official(key, event)
                    except Exception as exc:
                        print(f"[Player] 官方资料获取失败: {type(exc).__name__}")
                data = _collect(user, data)
                accepted = False
                if response is not None:
                    try:
                        candidate = parse_full_response(data, response)
                    except ValueError:
                        print("[Player] 全量资料无效，保留上次游戏数据")
                    else:
                        if _check_binding(db, key, candidate.profile.game_uid):
                            data = candidate
                            accepted = True
                        else:
                            print("[Player] 游戏账号与启动器账号绑定不一致，"
                                  "保留上次游戏数据")
                if accepted:
                    _set_dirty(db, key, False)
                elif want_fetch:
                    _set_dirty(db, key, True)
                db.execute("INSERT OR REPLACE INTO profiles VALUES (?, ?)",
                           (key, json.dumps(asdict(data))))
            with self._lock:
                if generation != self._generation:
                    return None
                self._snapshot = data
            mode = "official" if accepted else ("local" if not want_fetch else "cache")
            print(f"[Player] {event} {mode}: "
                  f"{data.summary() if data else 'empty'}")
            return data
        except Exception as exc:
            print(f"[Player] {event} 读取失败: {type(exc).__name__}")
            return None


manager = PlayerManager(fetch_official=_official_fetch)
