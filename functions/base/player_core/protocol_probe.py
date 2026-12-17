"""协议接入前置诊断。不登录、不读取或输出账号凭据、不访问游戏服务。"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MAX_BYTES = 512 * 1024
DEFAULT_BASE_URL = "https://mirror.lcta.top"
# som.lcta.top 是网页前端，任意未知路径都会回退为 HTML，不是 API 主机。
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
MATERIALS = {
    "profile": ("profile", ("profile_id", "game_version",
                           "synchronous_data_version", "content_hash", "packet_ids")),
    "codec-literals": ("literals", ("content_hash", "xor_source", "base64_source")),
}


def _sha256_canonical(value):
    canonical = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _integrity_ok(kind, data):
    """按协议材料的公开规范化规则复算 content_hash。"""
    try:
        if kind == "profile":
            pairs = {}
            for key, pair in data["packet_ids"].items():
                if isinstance(pair, dict):
                    pairs[key] = [pair["request"], pair["response"]]
                elif isinstance(pair, (list, tuple)) and len(pair) == 2:
                    pairs[key] = [pair[0], pair[1]]
                else:
                    return False
            expected = _sha256_canonical({
                "profile_id": data["profile_id"],
                "game_version": data["game_version"],
                "synchronous_data_version": data["synchronous_data_version"],
                "packet_ids": {key: pairs[key] for key in sorted(pairs)},
            })
        else:
            expected = _sha256_canonical({
                "xor_source": data["xor_source"],
                "base64_source": data["base64_source"],
            })
    except (KeyError, TypeError):
        return False
    return expected == data["content_hash"]


def inspect_material(kind, envelope, local_game_version=None):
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
    verified = not invalid and _integrity_ok(kind, data)
    version_matched = False
    if (kind == "profile" and not invalid and local_game_version
            and isinstance(data.get("game_version"), str)):
        version_matched = data["game_version"] == str(local_game_version)
    return {"status": "shape_valid" if not invalid else "invalid",
            "invalid_fields": invalid,
            "integrity_verified": verified,
            "version_matched": version_matched}


def fetch_material(kind, base_url=DEFAULT_BASE_URL, local_game_version=None):
    # 只查询用户指定部署的公开材料接口；不使用浏览器登录态或认证头。
    url = base_url.rstrip("/") + "/api/v1/protocol/" + kind
    request = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=10) as response:
            if response.geturl() != url:
                return {"status": "redirected"}
            if response.headers.get_content_type() == "text/html":
                return {"status": "frontend_html"}
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {"status": "too_large"}
        return inspect_material(kind, json.loads(raw), local_game_version)
    except HTTPError as exc:
        return {"status": "http_error", "http_status": exc.code}
    except (OSError, URLError, ValueError):
        return {"status": "unavailable"}


def diagnose(directory=None, remote=False, base_url=DEFAULT_BASE_URL, local_game_version=None):
    results = {}
    for kind in MATERIALS:
        if remote:
            results[kind] = fetch_material(kind, base_url, local_game_version)
        elif directory is None:
            results[kind] = {"status": "not_supplied"}
        else:
            path = Path(directory) / (kind + ".json")
            try:
                if path.stat().st_size > MAX_BYTES:
                    raise ValueError("too large")
                results[kind] = inspect_material(
                    kind, json.loads(path.read_text("utf-8-sig")), local_game_version)
            except (OSError, ValueError):
                results[kind] = {"status": "missing_or_invalid"}
    profile = results["profile"]
    materials_ready = all(
        item.get("status") == "shape_valid" and item.get("integrity_verified")
        for item in results.values())
    version_matched = profile.get("version_matched", False)
    return {
        "base_url": base_url,
        "materials": results,
        "materials_ready": materials_ready,
        "game_version_matched": version_matched,
        "game_login_attempted": False,
        "personal_credentials_read": False,
        "ready_for_game_request": materials_ready and version_matched,
        "remaining": [
            item for item, missing in (
                ("协议材料获取与完整性校验", not materials_ready),
                ("协议材料与本机游戏版本匹配", not version_matched),
                ("本地 Steam 身份验证提供器", True),
                ("游戏登录与单次资料传输实现", True),
            ) if missing
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--materials-dir")
    parser.add_argument("--remote", action="store_true",
                        help="单次查询部署的公开材料接口，不登录")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help="API 主机，默认 %(default)s（网页前端不是 API 主机）")
    parser.add_argument("--game-version", help="用于比较的本机游戏版本，例如 1.121.1")
    args = parser.parse_args()
    print(json.dumps(diagnose(args.materials_dir, args.remote, args.base_url,
                              args.game_version), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
