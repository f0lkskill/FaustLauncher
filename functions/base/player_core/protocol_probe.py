"""协议接入前置诊断。不登录、不读取或输出账号凭据、不访问游戏服务。"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MAX_BYTES = 512 * 1024
MATERIALS = {
    "profile": ("profile", ("profile_id", "game_version",
                           "synchronous_data_version", "content_hash", "packet_ids")),
    "codec-literals": ("literals", ("content_hash", "xor_source", "base64_source")),
}


def inspect_material(kind, envelope):
    """只返回字段有效性，不返回常量值或其他响应内容。"""
    wrapper, fields = MATERIALS[kind]
    data = envelope.get(wrapper, envelope) if isinstance(envelope, dict) else {}
    if not isinstance(data, dict):
        data = {}
    invalid = [name for name in fields if name not in data]
    for name in fields:
        if name not in data:
            continue
        value = data[name]
        if name == "synchronous_data_version":
            valid = type(value) is int and value > 0
        elif name == "packet_ids":
            valid = isinstance(value, dict) and bool(value)
            if valid:
                for pair in value.values():
                    numbers = (pair.get("request"), pair.get("response")) if isinstance(
                        pair, dict) else pair
                    if not (isinstance(numbers, (list, tuple)) and len(numbers) == 2
                            and all(type(n) is int and n >= 0 for n in numbers)):
                        valid = False
                        break
        else:
            valid = isinstance(value, str) and bool(value.strip())
            if name == "base64_source" and valid:
                try:
                    valid = bool(base64.b64decode(value, validate=True))
                except (ValueError, binascii.Error):
                    valid = False
        if not valid:
            invalid.append(name)
    return {"status": "shape_valid" if not invalid else "invalid",
            "invalid_fields": invalid,
            "integrity_verified": False,
            "version_matched": False}


def fetch_material(kind):
    # 只查询用户指定部署的公开材料接口；不使用浏览器登录态或认证头。
    request = Request("https://som.lcta.top/api/v1/protocol/" + kind,
                      headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            if response.geturl() != request.full_url:
                return {"status": "redirected"}
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {"status": "too_large"}
        return inspect_material(kind, json.loads(raw))
    except HTTPError as exc:
        return {"status": "http_error", "http_status": exc.code}
    except (OSError, URLError, ValueError):
        return {"status": "unavailable"}


def diagnose(directory=None, remote=False):
    results = {}
    for kind in MATERIALS:
        if remote:
            results[kind] = fetch_material(kind)
        elif directory is None:
            results[kind] = {"status": "not_supplied"}
        else:
            path = Path(directory) / (kind + ".json")
            try:
                if path.stat().st_size > MAX_BYTES:
                    raise ValueError("too large")
                results[kind] = inspect_material(kind, json.loads(path.read_text("utf-8-sig")))
            except (OSError, ValueError):
                results[kind] = {"status": "missing_or_invalid"}
    return {
        "materials": results,
        "game_login_attempted": False,
        "personal_credentials_read": False,
        "ready_for_game_request": False,
        "remaining": [
            "协议材料完整性校验",
            "协议材料与本机游戏版本匹配",
            "本地 Steam 身份验证提供器",
            "游戏登录与单次资料传输实现",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--materials-dir")
    parser.add_argument("--remote", action="store_true",
                        help="单次查询 SOM 的两个公开材料接口，不登录")
    args = parser.parse_args()
    print(json.dumps(diagnose(args.materials_dir, args.remote), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
