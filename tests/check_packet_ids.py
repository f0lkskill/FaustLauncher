"""packet_ids 客户端的离线回归：模拟服务器响应，不联网、不读真实状态。"""
import io
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core import packet_ids, user_status


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def main():
    old_dir = user_status.status_dir
    old_open = packet_ids.urlopen
    old_cfg = packet_ids._official_config
    calls = []

    def fake_open(request, timeout=None):
        calls.append(request.full_url)
        body = json.dumps({
            "game_version": "1.121.1",
            "synchronous_data_version": 1149,
            "packet_ids": {"LoadUserDataAll": {"req": 88954, "res": 2060667}},
        }).encode()
        return _Resp(body)

    with tempfile.TemporaryDirectory() as tmp:
        user_status.status_dir = lambda: tmp
        packet_ids.urlopen = fake_open
        packet_ids._official_config = lambda: {
            "materials_origin": "https://example.test",
            "packet_ids_path": "/api/v1/protocol/packet-ids",
            "packet_ids_section": "packet_ids",
            "load_user_data_operation": "LoadUserDataAll",
            "materials_user_agent": "test",
            "materials_timeout": 5,
            "packet_ids_ttl_seconds": 86400,
        }
        try:
            # 没有记录：从服务器拉取并写入 user_status.json。
            pair = packet_ids.get_operation_pair()
            assert pair == (88954, 2060667), pair
            assert calls == ["https://example.test/api/v1/protocol/packet-ids"], calls
            saved = json.loads((Path(tmp) / "user_status.json").read_text(
                encoding="utf-8"))
            assert saved["packet_ids"]["packet_ids"]["LoadUserDataAll"]["req"] == 88954

            # 未满一天：直接用缓存，不再请求。
            pair = packet_ids.get_operation_pair()
            assert pair == (88954, 2060667) and len(calls) == 1

            # 过期：重新拉取；拉取失败时沿用旧记录。
            section = user_status.get_section("packet_ids")
            section["fetched_at"] = time.time() - 2 * 86400
            user_status.set_section("packet_ids", section)
            packet_ids.urlopen = lambda request, timeout=None: (_ for _ in ()).throw(
                OSError("offline"))
            pair = packet_ids.get_operation_pair()
            assert pair == (88954, 2060667), pair
        finally:
            user_status.status_dir = old_dir
            packet_ids.urlopen = old_open
            packet_ids._official_config = old_cfg
    print("Passed packet ids client checks")


if __name__ == "__main__":
    main()
