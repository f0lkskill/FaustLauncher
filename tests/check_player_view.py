"""玩家只读视图的离线回归：不联网、不读取真实账号。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core.player_view import format_player_overview
from functions.base.player_core.user_player import PlayerProfile, PlayerSnapshot


def main():
    empty = format_player_overview(None, enabled=True)
    assert empty == {"ok": True, "available": False, "enabled": True}
    disabled = format_player_overview(None, enabled=False)
    assert disabled["available"] is False and disabled["enabled"] is False

    snapshot = PlayerSnapshot(
        PlayerProfile("tester", ("a", "b"), 7200, 1,
                      level=12, game_uid=99, exp=345),
        "2026-12-17T00:00:00+00:00",
        identities=(1, 2, 3),
        egos=(4, 5),
        resources=(
            ("lunacy", 30),
            ("modules", 7),
            ("stamina", 11),
            ("item:1", 5),
            ("item:2", 30),
            ("item:11", 7),
            ("item:201", 9),
            ("item:999", 2),
        ),
        game_updated_at="2026-12-17T01:00:00+00:00",
        current_story_node=1234,
        stamina_recover_at="2026-12-17T02:00:00Z",
    )
    data = format_player_overview(snapshot, enabled=True,
                                  item_names={1: "付费狂气", 201: "纺锤"})
    assert data["available"] and data["has_game_data"]
    assert data["profile"]["level"] == 12
    assert data["profile"]["game_uid"] == 99
    assert data["profile"]["achievements"] == 2
    assert data["identities"] == 3 and data["egos"] == 2
    assert data["core_resources"] == [
        {"key": "stamina", "name": "体力", "count": 11},
        {"key": "lunacy", "name": "狂气", "count": 30},
        {"key": "modules", "name": "脑啡肽模块", "count": 7},
    ]
    assert data["items"] == [
        {"id": 1, "name": "付费狂气", "count": 5},
        {"id": 201, "name": "纺锤", "count": 9},
        {"id": 999, "name": "物品 #999", "count": 2},
    ]
    assert data["current_story_node"] == 1234
    assert data["stamina_recover_at"] == "2026-12-17T02:00:00Z"

    legacy = PlayerSnapshot(PlayerProfile("old", (), None, 0), "t0")
    old = format_player_overview(legacy, enabled=True)
    assert old["available"] and not old["has_game_data"]
    assert old["core_resources"] == [] and old["items"] == []
    assert old["identities"] is None and old["egos"] is None

    # 已确认的空集合应保留为 0，不能退化成未知。
    zero = PlayerSnapshot(PlayerProfile("new", (), None, 0), "t0",
                          identities=(), egos=(), resources=())
    empty_game = format_player_overview(zero, enabled=True)
    assert empty_game["identities"] == 0 and empty_game["egos"] == 0
    assert empty_game["has_game_data"] and empty_game["items"] == []
    print("Passed player view checks")


if __name__ == "__main__":
    main()
