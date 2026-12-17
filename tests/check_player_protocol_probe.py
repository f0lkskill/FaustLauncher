"""协议材料诊断回归：不联网、不包含真实凭据或协议常量。"""
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.player_core.protocol_probe import diagnose, inspect_material


def canonical(value):
    return "sha256:" + hashlib.sha256(
        json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def main():
    assert not diagnose()["ready_for_game_request"]
    assert inspect_material("profile", {})["status"] == "invalid"

    profile = {"profile_id": "synthetic", "game_version": "9.9.9",
               "synchronous_data_version": 1, "content_hash": "sha256:bad",
               "packet_ids": {"synthetic": {"request": 1, "response": 2}}}
    result = inspect_material("profile", {"profile": profile})
    assert result["status"] == "shape_valid" and result["integrity_verified"] is False
    profile["content_hash"] = canonical({
        "profile_id": "synthetic", "game_version": "9.9.9",
        "synchronous_data_version": 1,
        "packet_ids": {"synthetic": [1, 2]}})
    result = inspect_material("profile", profile)
    assert result["integrity_verified"] is True and result["version_matched"] is False
    assert inspect_material("profile", profile, "9.9.9")["version_matched"] is True
    assert inspect_material("profile", profile, "9.9.8")["version_matched"] is False

    profile["synchronous_data_version"] = True
    assert inspect_material("profile", profile)["status"] == "invalid"

    literals = {"xor_source": "synthetic", "base64_source": "c3ludGg=", "content_hash": ""}
    literals["content_hash"] = canonical({
        "xor_source": literals["xor_source"], "base64_source": literals["base64_source"]})
    assert inspect_material("codec-literals", literals)["integrity_verified"] is True
    literals["base64_source"] = "%%"
    result = inspect_material("codec-literals", literals)
    assert "base64_source" in result["invalid_fields"] and not result["integrity_verified"]
    assert "synthetic" not in str(result)
    print("Passed player protocol diagnostics")


if __name__ == "__main__":
    main()
