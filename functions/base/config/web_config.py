"""云端相关配置的统一读取入口。

配置来源有两处：exe 同目录的 ``config/web_config.json``（本地文件，用户可
改）和打包时嵌入的 ``web_config_data.EMBEDDED_CONFIG``（内置兜底）。本地
文件存在时优先用它；两份文件的笔记地址不一致时会打印提醒，避免用户拿旧
配置连到失效的笔记。结果缓存在进程内，进程重启才会重读。
"""

import json
import os
import sys
from functions.base.common.json_io import read_json

EMBEDDED_CONFIG = None
try:
    from web_config_data import EMBEDDED_CONFIG  # type: ignore
except ImportError:
    pass

if getattr(sys, "frozen", False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

CONFIG_PATH = os.path.join(_PROJECT_ROOT, "config", "web_config.json")

_config_cache = None
_config_source = ""

def _embedded_dict() -> dict:
    """把内嵌配置字符串解析成字典；没有或格式错误时返回空字典。"""
    if not EMBEDDED_CONFIG:
        return {}
    try:
        data = json.loads(EMBEDDED_CONFIG)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

WEBNOTE_NOTE_TYPES = ("data", "note")

def _compose_webnote_ref(item) -> str:
    """把 ``webnote`` 条目合成为带路由前缀的地址。

    新格式为 ``{"address": "FaustLauncher", "type": "note"}``：
    ``type`` 是 ``data`` / ``note`` 时自动合成 ``data/地址`` / ``note/地址``，
    交给 Webnote 直接选择 SQLite 数据库接口或传统笔记接口。旧格式（字符串、
    不带 type、地址自身已带前缀）继续兼容；``url`` / ``key`` 等其他 type
    直接返回地址，不参与笔记路由。
    """
    if isinstance(item, dict):
        address = str(item.get("address") or "").strip()
        if not address:
            return ""
        route = str(item.get("type") or "").strip().lower()
        if route in WEBNOTE_NOTE_TYPES:
            old_route, name = split_note_address(address)
            if old_route:
                address = name
            return f"{route}/{address}" if address else ""
        return address
    if isinstance(item, str):
        return item.strip()
    return ""

def _warn_if_webnote_differs(local: dict, embedded: dict) -> None:
    """本地与内嵌配置的笔记地址/访问类型不一致时打印提醒（只做诊断，不改配置）。"""
    try:
        a = (local.get("webnote") or {})
        b = (embedded.get("webnote") or {})
        if not isinstance(a, dict) or not isinstance(b, dict):
            return
        diffs = []
        for k in b:
            va = _compose_webnote_ref(a.get(k))
            vb = _compose_webnote_ref(b.get(k))
            if va and vb and va != vb:
                diffs.append(f"{k}: 本地 {va} / 内嵌 {vb}")
        if diffs:
            print("[Cloud] 本地 config/web_config.json 与内嵌配置的笔记地址或访问类型不一致: " + " | ".join(diffs))
            print("[Cloud] 若本地配置是旧版本残留, 建议删除 exe 同目录的 config/web_config.json (将自动改用内嵌配置)")
    except Exception:
        pass

def get_web_config() -> dict:
    """取云端配置：本地文件优先，损坏/缺失时用内嵌配置，结果进程内缓存。

    Returns:
        dict: 配置字典；两边都拿不到时为空字典。
    """
    global _config_cache, _config_source
    if _config_cache is not None:
        return _config_cache
    data = None
    embedded = _embedded_dict()
    try:
        data = read_json(CONFIG_PATH)
        _config_source = "本地文件"
        if embedded:
            _warn_if_webnote_differs(data if isinstance(data, dict) else {}, embedded)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[Warning] 读取 {CONFIG_PATH} 失败: {e} (相关云端功能将不可用)")
    if data is None and embedded:
        data = embedded
        _config_source = "内嵌配置"
    _config_cache = data if isinstance(data, dict) else {}
    return _config_cache

def get_config_source() -> str:
    """返回当前配置来源（``本地文件`` / ``内嵌配置`` / ``未知``），供排障。"""
    get_web_config()
    return _config_source or "未知"

def get_embedded_webnote_address(key: str) -> str:
    """只从内嵌配置里取某个笔记的地址（已合成路由前缀），忽略本地文件。"""
    item = (_embedded_dict().get("webnote") or {}).get(key)
    return _compose_webnote_ref(item)

def _get_webnote_item(key: str):
    """从当前生效配置里取某个 webnote 条目（可能是字符串或字典）。"""
    data = get_web_config().get('webnote', {})
    if not isinstance(data, dict):
        return None
    return data.get(key)

def get_webnote_address(key: str) -> str:
    """取某个笔记的地址（已按配置 type 合成 data/ 或 note/ 前缀）。"""
    return _compose_webnote_ref(_get_webnote_item(key))

def split_note_address(value) -> tuple[str, str]:
    """拆出笔记地址里的路由前缀。

    ``web_config.json`` 的 ``webnote`` 条目用 ``type`` 声明访问链路
    （``"type": "data"`` → ``/api/data/{key}``，``"type": "note"`` →
    ``/note/{key}``），``get_webnote`` 会把它合成为 ``data/笔记名`` 或
    ``note/笔记名`` 再交给 Webnote。这里同时直接解析这种前缀写法，兼容旧
    配置或调用方手动传入 ``data/笔记名`` 的情况。

    没有前缀时返回 ``("", 原值)``，继续保持逐模板自动回退。前缀不区分
    大小写，URL（如 ``font`` 的蓝奏链接）不受影响。
    """
    text = str(value or "").strip()
    if not text:
        return "", ""
    lowered = text.lower()
    for route in ("data", "note"):
        prefix = route + "/"
        if lowered.startswith(prefix):
            name = text[len(prefix):].strip()
            return (route, name) if name else ("", text)
    return "", text

def get_webnote(key: str) -> tuple[str, str]:
    """取某个笔记的 ``(带路由前缀的地址, 提取码)``。

    条目是字符串或没有 ``type`` 的旧配置时原样返回地址；``font`` 等 URL
    条目和 ``simplenote_api_key`` 等其他类型也原样返回。
    """
    item = _get_webnote_item(key)
    if isinstance(item, dict):
        return (_compose_webnote_ref(item), item.get('pwd', '') or '')
    if isinstance(item, str):
        return (item.strip(), '')
    return ('', '')

def get_api_base() -> str:
    """取站点根地址：环境变量 FAUST_API_BASE → 配置 api_base → webnote_bases。"""
    env_base = os.environ.get('FAUST_API_BASE', '').strip()
    if env_base.startswith(('http://', 'https://')):
        return env_base.rstrip('/')
    data = get_web_config()
    base = data.get('api_base')
    if isinstance(base, str) and base.strip():
        return base.strip().rstrip('/')
    bases = data.get('webnote_bases')
    if isinstance(bases, str):
        bases = [bases]
    if isinstance(bases, (list, tuple)):
        from urllib.parse import urlsplit
        for item in bases:
            text = str(item or '').strip()
            if not text:
                continue
            try:
                parts = urlsplit(text)
            except Exception:
                continue
            if parts.scheme and parts.netloc:
                return f"{parts.scheme}://{parts.netloc}"
    return ''

def get_lanzou_config() -> dict:
    """取蓝奏云相关配置（限流参数、缓存 TTL、上传凭据等），缺省返回空字典。"""
    data = get_web_config().get('lanzou', {})
    return data if isinstance(data, dict) else {}


def get_config_section(name: str) -> dict:
    """取 web_config.json 中某个顶层配置段，缺省或类型错误返回空字典。"""
    data = get_web_config().get(str(name or ''), {})
    return data if isinstance(data, dict) else {}


def get_user_api_config() -> dict:
    """取账号 API 客户端配置（超时、头像上限等）。"""
    return get_config_section('user_api')


def get_official_api_config() -> dict:
    """取官方游戏接口配置（域名、路由、超时、上限、UA 等）。"""
    return get_config_section('official_api')
