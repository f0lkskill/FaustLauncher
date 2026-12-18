"""云端完整上传标记的离线回归：临时用户目录，不联网。"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core import user_system


def main():
    old_dir = user_system.user_dir
    old_load = user_system.load_user
    with tempfile.TemporaryDirectory() as tmp:
        user_system.user_dir = lambda: tmp
        state = {"user": {"user_id": "FL-TEST0000000000AA",
                          "completed_achievements": []}}
        user_system.load_user = lambda: dict(state["user"])
        try:
            # 空账号：不触发，避免凭空注册空号。
            assert user_system.cloud_sync_pending() is False

            # 有本地成就但没有任何「已上传」标记：触发一次完整上传。
            state["user"]["completed_achievements"] = ["ach_steam"]
            assert user_system.cloud_sync_pending() is True

            # 上传成功后写入标记，不再重复触发。
            user_system.mark_cloud_synced()
            assert os.path.isfile(user_system.cloud_sync_marker_file())
            assert user_system.cloud_sync_pending() is False

            # 切换到另一个账号：标记不属于它，需要重新上传。
            state["user"]["user_id"] = "FL-TEST0000000000BB"
            assert user_system.cloud_sync_pending() is True
        finally:
            user_system.user_dir = old_dir
            user_system.load_user = old_load
    print("Passed cloud sync marker checks")


if __name__ == "__main__":
    main()
