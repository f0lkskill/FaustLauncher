"""成就官方数据初始化的离线回归：临时 player.db，不读真实账号。"""
import hashlib
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.achievement import official_seed
from functions.achievement.achievements import achievements
from functions.base.player_core import user_system
from functions.base.player_core.user_player import PlayerProfile, PlayerSnapshot

UID = "TEST-USER"


def _achievement(ach_id):
    return next(a for a in achievements if a.id == ach_id)


def main():
    old_load_user = user_system.load_user
    old_user_dir = user_system.user_dir
    with tempfile.TemporaryDirectory() as tmp:
        user_system.load_user = lambda: {"user_id": UID}
        user_system.user_dir = lambda: tmp
        try:
            # 没有任何缓存时读取为空。
            assert official_seed.read_official_seed() == {}

            snapshot = PlayerSnapshot(
                PlayerProfile("tester", (), 0, 1, level=50),
                "2026-12-17T00:00:00+00:00",
                resources=(("stamina", 100),),
                stamina_recover_at=datetime.now(timezone.utc).isoformat(),
                story_subchapter_id=110,
                story_cleared_nodes=4,
                story_total_nodes=4,
            )
            path = Path(tmp) / "player.db"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE profiles "
                           "(account TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                key = hashlib.sha256(UID.encode()).hexdigest()
                db.execute("INSERT INTO profiles VALUES (?, ?)",
                           (key, json.dumps(asdict(snapshot))))

            seed = official_seed.read_official_seed()
            assert seed == {"enkephalin": 100, "story_subchapter_id": 110}, seed

            # 未达阈值时不解锁（先复位，避免真实账号的完成记录干扰）。
            for ach_id in ("ach_enkephalin_100", "ach_story_10_4"):
                _achievement(ach_id).unlocked = False
            assert official_seed.apply_official_seed(
                {"enkephalin": 99, "story_subchapter_id": 109}) == []
            assert not _achievement("ach_enkephalin_100").unlocked
            assert not _achievement("ach_story_10_4").unlocked

            unlocked = official_seed.apply_official_seed(seed)
            assert {a.id for a in unlocked} == {"ach_enkephalin_100", "ach_story_10_4"}
            assert _achievement("ach_enkephalin_100").unlocked
            assert _achievement("ach_story_10_4").unlocked
            # 已解锁的不重复返回。
            assert official_seed.apply_official_seed(seed) == []
        finally:
            user_system.load_user = old_load_user
            user_system.user_dir = old_user_dir
    print("Passed achievement official seed checks")


if __name__ == "__main__":
    main()
