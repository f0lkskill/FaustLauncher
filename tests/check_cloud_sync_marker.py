"""云端完整上传标记的离线回归：临时用户目录，不联网。"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core import user_status, user_system


def main():
    old_dir = user_status.status_dir
    old_player = user_system._has_player_data
    with tempfile.TemporaryDirectory() as tmp:
        user_status.status_dir = lambda: tmp
        state = {"has_player": False}
        user_system._has_player_data = lambda: state["has_player"]
        try:
            # 通用上传标记不存在：即使还没有玩家数据也要补一次。
            assert user_system.cloud_sync_pending() is True

            # 已有标记且有玩家数据：不再重复上传。
            user_system.mark_cloud_synced()
            assert user_status.get_section("cloud_sync") is not None
            state["has_player"] = True
            assert user_system.cloud_sync_pending() is False

            # 有标记但当前没有玩家数据：再走一遍完整上传通路。
            state["has_player"] = False
            assert user_system.cloud_sync_pending() is True
        finally:
            user_status.status_dir = old_dir
            user_system._has_player_data = old_player
    print("Passed cloud sync marker checks")


if __name__ == "__main__":
    main()
