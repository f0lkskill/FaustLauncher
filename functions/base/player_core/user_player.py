"""启动器账号隔离的本地玩家快照（PlayerCore）。

本模块负责把官方 ``LoadUserDataAll`` 全量响应解析成只读快照，按启动器
账号哈希隔离保存到本地 SQLite（WAL），并通过刷新标签管理官方数据获取：
- 游戏启动：只标记 ``dirty``，不立即取票；
- 游戏退出：必定刷新一次，同时结算游戏日志新增的启动次数；
- 启动器初始化：根据 ``dirty`` / 旧快照缺好友码 / 超过一天未同步决定
  是否补取；游戏运行中只读缓存并保留待刷新标签，避免顶掉游戏登录态；
- 手动强制刷新：供用户页「同步云端」前先刷新本地官方数据；游戏运行中跳过。

模块本身不直接访问网络：官方取数由注入的 ``fetch_official`` 提供器完成，
便于离线测试与失败时保留旧快照。
"""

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

from functions.base.config.settings_manager import get_settings_manager
from functions.base.game.game_log import game_launched_since, latest_log_activity
from functions.base.player_core import steam_playtime, user_system


# ============================================================================
# 一、快照数据结构
# ============================================================================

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
    """一次成功解析后的玩家只读快照；``None`` 表示未知，``()`` 表示已确认空。"""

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
        """返回用于日志输出的脱敏摘要（只含数量与关键数值）。"""
        # resources = dict(self.resources) if self.resources is not None else {}
        return {
            # "level": self.profile.level,
            # "exp": self.profile.exp,
            "game_updated_at": self.game_updated_at,
            # "achievements": len(self.profile.achievements),
            # "game_launches": self.profile.game_launches,
            # "steam_seconds": self.profile.steam_seconds,
            "steam_accounts": self.profile.steam_accounts,
            # "identities": (None if self.identities is None
                        #    else len(self.identities)),
            # "egos": None if self.egos is None else len(self.egos),
            # "stamina": resources.get("stamina"),
            # "lunacy": resources.get("lunacy"),
            # "modules": resources.get("modules"),
        }


# ============================================================================
# 二、基础设置、账号隔离与 SQLite 缓存
# ============================================================================

def _enabled():
    """本地玩家数据功能是否开启（默认开启）。"""
    return get_settings_manager().get_setting("enable_local_player") is not False


def _account(user):
    """把启动器用户 ID 转成用于 SQLite 分区键的稳定哈希。"""
    uid = user_system._value(user, "user_id", "")
    if not uid:
        raise ValueError("missing account")
    return hashlib.sha256(str(uid).encode()).hexdigest()


def _cache(db, key):
    """读取指定账号的 SQLite 快照；损坏或旧结构不完整时返回 None。"""
    row = db.execute("SELECT payload FROM profiles WHERE account=?",
                     (key,)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row[0])
        data = {
            k: v for k, v in data.items()
            if k in PlayerSnapshot.__dataclass_fields__
        }
        profile = {
            k: v for k, v in data["profile"].items()
            if k in PlayerProfile.__dataclass_fields__
        }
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


def read_cached_snapshot(*, user=None):
    """读取当前账号在 player.db 中缓存的官方快照（只读，不触发网络请求）。

    成就监听等子进程与主进程共享同一份落库数据，初始化时可以直接读，
    不必再次向官方接口取数。没有缓存或数据损坏时返回 None。

    Returns:
        PlayerSnapshot | None: 最近一次落库的玩家快照。
    """
    try:
        if user is None:
            user = user_system.load_user()
        key = _account(user)
        path = Path(user_system.user_dir()) / "player.db"
        if not path.exists():
            return None
        with closing(sqlite3.connect(path)) as db:
            return _cache(db, key)
    except Exception:
        return None


def _collect(user, previous):
    """用本地用户记录更新快照中的本地字段，保留上次官方数据。"""
    # Steam 现有读取器取本机多个账号中的最大时长，不代表已绑定游戏账号。
    steam = steam_playtime.read_playtime()
    seconds = steam.get("seconds") if steam.get("ok") else None
    if seconds is None and previous:
        seconds = previous.profile.steam_seconds

    done = user_system._value(user, "completed_achievements", [])
    try:
        launches = max(
            0, int(user_system._value(user, "game_launches", 0) or 0)) # type: ignore
    except (TypeError, ValueError):
        launches = 0

    base = previous.profile if previous else PlayerProfile("", (), None, 0)
    profile = replace(
        base,
        name=str(get_settings_manager().get_setting("user_name") or ""),
        achievements=tuple(map(str, done)) if isinstance(done, list) else (),
        game_launches=launches,
        steam_seconds=seconds,
        steam_accounts=steam.get("accounts", 0),
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    if previous:
        return replace(previous, profile=profile, captured_at=now_iso)
    return PlayerSnapshot(profile, now_iso)


# ============================================================================
# 三、官方响应解析
# ============================================================================

def parse_story_progress(chapters):
    """从 mainChapterStateList 取最近有通关记录的主线章节（100 段）。

    Returns:
        ``(subchapter_id, cleared_nodes, total_nodes)``；没有符合条件的
        章节时返回 ``(None, None, None)``。
    """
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


def _number(value, minimum=0):
    """校验必填整数，不满足时抛 ``ValueError``。"""
    if type(value) is not int or value < minimum:
        raise ValueError("invalid player number")
    return value


def _optional_int(value, minimum=0):
    """可选整数：类型或范围不合法时返回 None。"""
    return value if type(value) is int and value >= minimum else None


def _optional_str(value):
    """可选非空字符串。"""
    return value if isinstance(value, str) and value else None


def _collected_ids(rows, key):
    """解析人格 / E.G.O 编号列表：排序去重，拒绝重复或非法 ID。"""
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid collection row")
        identifier = _number(row.get(key), 1)
        if identifier in seen:
            raise ValueError("duplicate collection id")
        seen.add(identifier)
        result.append(identifier)
    return tuple(sorted(result))


def parse_full_response(snapshot, response):
    """仅接受完整资源视图。缺失或损坏的数据不能把旧库存清零。"""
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

    level = _number(info.get("level"), 1)

    # 物品列表按 item_id 建表；重复或非法项都视为损坏响应该整体拒绝。
    items = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid item")
        item = _number(row.get("item_id"), 1)
        if item in items:
            raise ValueError("duplicate item")
        items[item] = _number(row.get("num"))

    resources = {
        "stamina": _number(info.get("stamina")),
        "lunacy": items.get(2, 0),
        "modules": items.get(11, 0),
    }
    resources.update({f"item:{key}": value for key, value in items.items()})

    friend_code = _optional_str(
        response.get("public_uid") if isinstance(response, dict) else None)
    profile = replace(
        snapshot.profile,
        level=level,
        game_uid=_optional_int(info.get("uid"), 1),
        exp=_optional_int(info.get("exp")),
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
        identities=_collected_ids(personality_rows, "personality_id"),
        egos=_collected_ids(ego_rows, "ego_id"),
        resources=tuple(sorted(resources.items())),
        current_story_node=_optional_int(
            info.get("current_storybattle_nodeid")),
        stamina_recover_at=_optional_str(info.get("last_stamina_recover")),
        game_updated_at=now_iso,
        story_subchapter_id=story_sub,
        story_cleared_nodes=story_cleared,
        story_total_nodes=story_total,
        mail_count=mail_count,
    )


# ============================================================================
# 四、只读读取器与运行时辅助
# ============================================================================

class PlayerReader:
    """面向插件/视图层的只读访问入口。"""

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
    """查询游戏进程当前是否运行；自检失败时按运行中处理（fail-closed）。"""
    try:
        from functions.extension.addon.addon_host import game_running
        return bool(game_running())
    except Exception:
        return True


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
    """确保每个账号的刷新标签表存在。"""
    db.execute("CREATE TABLE IF NOT EXISTS states "
               "(account TEXT PRIMARY KEY, dirty INTEGER NOT NULL DEFAULT 1)")


def _dirty(db, account_key):
    """未记录过的账号视为尚未获取，需要刷新。"""
    _ensure_state(db)
    row = db.execute("SELECT dirty FROM states WHERE account=?",
                     (account_key,)).fetchone()
    return True if row is None else bool(row[0])


def _set_dirty(db, account_key, dirty):
    """写入账号的刷新标签。"""
    _ensure_state(db)
    db.execute("INSERT INTO states VALUES (?, ?) "
               "ON CONFLICT(account) DO UPDATE SET dirty=excluded.dirty",
               (account_key, 1 if dirty else 0))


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


# ============================================================================
# 五、PlayerManager：事件驱动刷新
# ============================================================================

def _snapshot_signature(snapshot):
    """服务器公开展示数据的签名（用于判断官方刷新后是否真的有变化）。

    只比较服务器真正接受并展示的字段：等级、经验、好友码、人格 / EGO 数量、
    资源与物品数量、主线进度、邮件数。成就、Steam 时长和启动次数各有一条
    独立上传链路，不参与这里的变化判断；时间戳每次取数都会变，也不参与。
    """
    if snapshot is None:
        return None
    resources = (None if snapshot.resources is None
                 else tuple(sorted(dict(snapshot.resources).items())))
    return (
        snapshot.profile.level,
        snapshot.profile.exp,
        snapshot.profile.game_uid,
        snapshot.profile.friend_code,
        None if snapshot.identities is None else len(snapshot.identities),
        None if snapshot.egos is None else len(snapshot.egos),
        resources,
        snapshot.current_story_node,
        snapshot.stamina_recover_at,
        snapshot.story_subchapter_id,
        snapshot.story_cleared_nodes,
        snapshot.story_total_nodes,
        snapshot.mail_count,
    )


class PlayerManager:
    """管理启动器账号对应的玩家快照与单线程刷新队列。"""

    def __init__(self, *, fetch_official=None, game_running=_running):
        # 提供器只返回官方全量响应；账号绑定在落库前统一校验。
        self._fetch_official = fetch_official
        self._game_running = game_running
        self._playing = False
        self._started = False
        self._cycle = 0
        self._pool = ThreadPoolExecutor(max_workers=1,
                                        thread_name_prefix="player")
        self._lock = threading.Lock()
        self._generation = 0
        self._snapshot = None
        self._startup_task = None
        self._startup_launch_changed = False
        self.reader = PlayerReader(self)

    def snapshot(self):
        """返回当前账号的内存快照（功能关闭时返回 None）。"""
        if _enabled():
            with self._lock:
                return self._snapshot
        return None

    def _safe_game_running(self):
        """自检游戏是否运行；探针异常时按运行中处理（fail-closed）。"""
        try:
            return bool(self._game_running())
        except Exception as exc:
            print(f"[Player] 游戏运行状态自检失败，按运行中处理: "
                  f"{type(exc).__name__}")
            return True

    def trigger(self, event):
        """提交一个刷新事件。

        事件：
        - ``startup``：启动器初始化检查；
        - ``account``：切换启动器账号；
        - ``game_start``：游戏启动，仅标记 dirty；
        - ``game_exit``：游戏退出，必定刷新一次。
        """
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
        """等待初始化检查完成，返回是否检测到启动变化或待上传启动次数。"""
        with self._lock:
            task = self._startup_task
        if task is not None:
            try:
                task.result(timeout=timeout)
            except Exception as exc:
                print(f"[Player] 等待初始化检查失败: {type(exc).__name__}")
        return self.startup_launch_changed

    def force_refresh(self):
        """手动强制刷新一次；忽略刷新标签与初始化开关，游戏运行中跳过。"""
        if not _enabled():
            print("[Player] 本地玩家数据已关闭")
            return None
        with self._lock:
            if self._playing:
                print("[Player] 游戏运行中，跳过强制刷新")
                return None
        if self._safe_game_running():
            with self._lock:
                self._playing = True
            print("[Player] 游戏运行中，跳过强制刷新")
            return None
        with self._lock:
            generation = self._generation
            cycle = self._cycle
        return self._pool.submit(self._refresh, "manual",
                                 generation, cycle)

    def refresh_now(self, timeout=120):
        """等待手动强制刷新完成；失败时保留旧快照并返回 None。"""
        task = self.force_refresh()
        if task is None:
            return None
        try:
            return task.result(timeout=timeout)
        except Exception as exc:
            print(f"[Player] 强制刷新等待失败: {type(exc).__name__}")
            return None

    def _mark_dirty(self):
        """游戏启动即标记待刷新；即使启动器在退出前关闭也不会漏刷。"""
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
        """初始化时是否检测到新的启动变化（用于按需触发统一上传）。"""
        return bool(self._startup_launch_changed)

    def _record_launches(self, event):
        """从本地日志统计新增启动次数并写入用户记录。"""
        try:
            recorded = user_system.record_game_launches_from_logs()
        except Exception as exc:
            print(f"[Player] 记录游戏启动次数失败: "
                  f"{type(exc).__name__}: {exc}")
            return 0
        added = int(recorded.get("added") or 0)
        if added > 0:
            print(f"[Player] {event}：记录游戏新启动次数 {added} 次。")
        return added

    def _probe_startup_launches(self, db, key, data, running):
        """初始化时检测离线自行启动与日志新增启动。

        Returns:
            ``(launch_added, changed)``：本次新增启动次数与是否需要标记 dirty。
        """
        launched_offline = False
        if data is not None:
            # 启动器未运行时玩家自己开过游戏：日志时间晚于上次官方同步，
            # 说明快照可能已过期，按 dirty 处理并补取一次官方资料。
            stamp = data.game_updated_at or data.captured_at
            try:
                launched_offline = game_launched_since(stamp)
            except Exception:
                launched_offline = False

        launch_added = 0
        if not running:
            # 运行中的日志仍在写入，等退出时再统计，避免同一会话重复计数。
            launch_added = self._record_launches("启动器初始化")

        changed = bool(launched_offline or launch_added > 0)
        if changed:
            if data is not None:
                activity = latest_log_activity()
                print("[Player] 启动器初始化：检测到新的游戏启动记录"
                      f"（{activity.get('path') or 'Player.log'}），"
                      "标记待刷新并触发统一上传")
            _set_dirty(db, key, True)
        elif data is not None:
            print("[Player] 未发现隐式的游戏启动记录")

        try:
            pending = user_system.launches_upload_pending()
        except Exception:
            pending = False
        self._startup_launch_changed = bool(changed or pending)
        return launch_added, changed

    def _refresh(self, event, generation, cycle):
        """执行一次事件刷新：读缓存、按条件取官方数据、落库并替换内存快照。"""
        try:
            # 1. 进入磁盘操作前先确认账号代际和功能开关仍然有效。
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
                           "(account TEXT PRIMARY KEY, "
                           "payload TEXT NOT NULL)")

                dirty = _dirty(db, key)
                data = _cache(db, key)
                previous_signature = _snapshot_signature(data)

                # 游戏退出时无论标签如何都强制刷新一次。
                if event == "game_exit" and not dirty:
                    _set_dirty(db, key, True)
                    dirty = True

                running = self._safe_game_running()
                with self._lock:
                    if running:
                        self._playing = True
                    elif event == "game_exit":
                        self._playing = False
                    playing = self._playing
                blocked = running or playing

                launch_added = 0
                if event == "game_exit" and not blocked:
                    # 游戏已退出，日志已写完：顺带把这次启动记入玩家字段。
                    launch_added = self._record_launches("游戏退出")

                if event == "startup":
                    launch_added, startup_changed = (
                        self._probe_startup_launches(db, key, data, running))
                    if startup_changed:
                        dirty = True

                if launch_added > 0:
                    # 启动次数已落盘：重新读取用户数据，确保快照写入最新计数。
                    user = user_system.load_user()

                if event == "startup" and running:
                    # 启动器打开时游戏正在运行：标记待刷新，等游戏退出/下次启动再取。
                    _set_dirty(db, key, True)
                    dirty = True

                # 2. 判断本次事件是否需要向官方接口取数。
                refresh_start = (
                    get_settings_manager().get_setting(
                        "refresh_player_on_start") is not False)
                if event in ("game_exit", "manual"):
                    want_fetch = True
                elif event == "startup":
                    # 旧快照缺少后来新增的好友码时，初始化补取一次；
                    # 官方资料超过一天未同步时强制走完整链路刷新一次。
                    needs_friend_code = (
                        data is not None and data.resources is not None
                        and not data.profile.friend_code)
                    want_fetch = (
                        _stale_sync_due(data)
                        or (refresh_start and (dirty or needs_friend_code))
                    )
                else:  # account
                    want_fetch = dirty

                # 游戏运行中绝不取票/登录官方接口（会顶掉游戏登录态）：
                # 保留待刷新标签，等游戏退出或下次启动器初始化再补取。
                blocked_fetch = want_fetch and blocked
                if blocked_fetch:
                    want_fetch = False
                    _set_dirty(db, key, True)
                    print(f"[Player] 游戏运行中，跳过官方资料获取（{event}）")

                # 每日同步链路顺带刷新操作 packetId 记录：未满一天直接用
                # user_status.json 里的缓存，过期或缺失才向服务器拉取。
                if want_fetch:
                    try:
                        from functions.base.player_core import packet_ids
                        packet_ids.ensure_packet_ids()
                    except Exception:
                        pass

                # 3. 再次检查代际、轮次与游戏运行状态（准备阶段游戏可能已启动）。
                blocked_late = False
                with self._lock:
                    if generation != self._generation:
                        return None
                    if event != "startup" and cycle != self._cycle:
                        return None
                    if want_fetch and (self._playing
                                       or self._safe_game_running()):
                        self._playing = True
                        want_fetch = False
                        blocked_late = True
                if blocked_late:
                    _set_dirty(db, key, True)
                    print(f"[Player] 游戏运行中，跳过官方资料获取（{event}）")

                # 4. 通过提供器获取官方全量响应；失败时继续使用旧数据。
                response = None
                if want_fetch and self._fetch_official is not None:
                    try:
                        response = self._fetch_official(key, event)
                    except Exception as exc:
                        # 异常消息只含稳定原因码，不含凭据与响应体，直接打出来便于定位。
                        print(f"[Player] 官方资料获取失败: "
                              f"{type(exc).__name__}: {exc}")

                data = _collect(user, data)
                accepted = False
                if response is not None:
                    try:
                        candidate = parse_full_response(data, response)
                    except ValueError:
                        print("[Player] 全量资料无效，保留上次游戏数据")
                    else:
                        if _check_binding(db, key,
                                          candidate.profile.game_uid):
                            data = candidate
                            accepted = True
                        else:
                            print("[Player] 游戏账号与启动器账号绑定不一致，"
                                  "保留上次游戏数据")

                # 5. 只有官方响应被接受才清除 dirty；失败则保留待刷新标签。
                if accepted:
                    _set_dirty(db, key, False)
                elif want_fetch:
                    _set_dirty(db, key, True)

                db.execute(
                    "INSERT OR REPLACE INTO profiles VALUES (?, ?)",
                    (key, json.dumps(asdict(data))),
                )

            # 官方刷新后服务器展示的数据完全没变化、也没有新增/待上传的启动次数：
            # 本次启动不再触发统一上传（cloud_sync 缺失时仍由调用方强制补一次）。
            if (event == "startup" and self._startup_launch_changed
                    and not launch_added
                    and not user_system.launches_upload_pending()
                    and previous_signature is not None
                    and previous_signature == _snapshot_signature(data)):
                self._startup_launch_changed = False
                print("[Player] 官方资料无变化，跳过本次统一上传")

            # 6. 写库完成后原子替换内存快照，供只读视图读取。
            with self._lock:
                if generation != self._generation:
                    return None
                self._snapshot = data

            mode = ("official" if accepted
                    else ("local" if not want_fetch else "cache"))
            print(f"[debug] {event} {mode}: "
                  f"{data.summary() if data else 'empty'}")
            return data
        except Exception as exc:
            print(f"[Player] {event} 读取失败: {type(exc).__name__}")
            return None


manager = PlayerManager(fetch_official=_official_fetch)
