"""协议材料诊断回归：不联网、不包含真实凭据或协议常量。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core.protocol_probe import diagnose, inspect_material


def main():
    assert not diagnose()["ready_for_game_request"]
    assert inspect_material("profile", {})["status"] == "invalid"
    fake = {"profile_id": "synthetic", "game_version": "test",
            "synchronous_data_version": 1, "content_hash": "synthetic",
            "packet_ids": {"synthetic": {"request": 1, "response": 2}}}
    assert inspect_material("profile", {"profile": fake})["status"] == "shape_valid"
    fake["synchronous_data_version"] = True
    assert inspect_material("profile", fake)["status"] == "invalid"
    codec = {"content_hash": "synthetic", "xor_source": "synthetic", "base64_source": "%%"}
    result = inspect_material("codec-literals", codec)
    assert "base64_source" in result["invalid_fields"]
    assert "synthetic" not in str(result)
    print("Passed player protocol diagnostics")


if __name__ == "__main__":
    main()
