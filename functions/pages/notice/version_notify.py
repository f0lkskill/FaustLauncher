"""版本检查与更新提示的统一出口。

负责从云端版本笔记收集信息、与普通/强制更新策略比较、把结果推给 Web 端弹窗，
以及在用户点“更新”后后台下载并安装新包（进度通过 push 回调写给前端）。
"""

#! 版本更新提示统一出口

import json
import os
import re
import sys
import time
from threading import Lock, Thread

if getattr(sys, "frozen", False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

_WEB_PUSHER = None

_LAST_SHOWN = {"t": 0.0, "forced": False}
_DEDUPE_SECONDS = 8.0

_DOWNLOAD_LOCK = Lock()
_DOWNLOAD_STATE = {"running": False}

_MEM = {"info": None, "payload": None, "text": None, "t": 0.0}

#: 保护 ``version_info`` 的读取：并发调用（首页更新内容、启动更新检查、版本弹窗）
#: 只让一个线程走网络，其余等待并复用刚拿到的最新内容。
_VERSION_NOTE_LOCK = Lock()


def load_version_info_text(cache_only=False, allow_refresh=False):
    """读取云端 ``version_info`` 笔记原文。

    默认路径（启动更新检查等）从云端获取；``cache_only=True`` 只读进程内内存
    备忘录，不读磁盘缓存也不发起网络请求，供主页版本弹窗和更新内容展示使用。
    并发调用串行化，避免启动时多个入口重复请求。

    Returns:
        tuple[str, bool]: ``(笔记原文, 是否来自本地缓存)``。
    """
    from functions.base.config.web_config import get_webnote
    from functions.webFunc.Webnote import Note

    with _VERSION_NOTE_LOCK:
        if cache_only:
            cached = _MEM.get("text")
            if isinstance(cached, str) and cached.strip():
                return cached, True
        note = Note("version_info", get_webnote("version_info")[0])
        if cache_only:
            note.read_memory_note_info()
        else:
            note.fetch_note_info(allow_refresh=bool(allow_refresh))
        text = str(note.note_content or "")
        if text.strip() and not cache_only:
            # 首次初始化或显式刷新后记住原文，后续首页只读这份内存数据。
            _MEM["text"] = text
            _MEM["t"] = time.time()
        return text, bool(getattr(note, "used_cache", False))


def ensure_version_info_text():
    """主页冷配置初始化：首次读取云端 version_info，成功后只读进程内原文。

    初始化成功后再调用不会重新访问网络，前端拿到内容后自行持有；只有首次
    数据尚未就绪时才等待加载，失败返回空串交给前端展示初始化失败占位。

    Returns:
        tuple[str, bool]: ``(笔记原文, 是否来自本地缓存)``。
    """
    cached = _MEM.get("text")
    if isinstance(cached, str) and cached.strip():
        return cached, True
    text, used_cache = load_version_info_text(cache_only=False, allow_refresh=False)
    if text.strip():
        _MEM["text"] = text
        _MEM["t"] = time.time()
    return text, used_cache

def remember_version_info(info):
    """把最近一次版本信息放进进程内缓存。"""
    if not isinstance(info, dict):
        return
    _MEM["info"] = dict(info)
    _MEM["t"] = time.time()

def remember_version_payload(payload):
    """把最近一次推送给前端的版本弹窗数据缓存起来。"""
    if not isinstance(payload, dict):
        return
    _MEM["payload"] = dict(payload)
    _MEM["t"] = time.time()

def cached_version_info():
    """取缓存的版本信息副本；没有返回 None。"""
    info = _MEM.get("info")
    return dict(info) if isinstance(info, dict) else None

def cached_version_payload():
    """取缓存的弹窗数据副本；没有返回 None。"""
    payload = _MEM.get("payload")
    return dict(payload) if isinstance(payload, dict) else None

def forget_version_cache(clear_info=True):
    """清掉内存中的版本信息/弹窗数据，避免失败 URL 被后续重试继续复用。"""
    _MEM["payload"] = None
    if clear_info:
        _MEM["info"] = None
        _MEM["text"] = None

def _invalidate_download_url(url):
    """下载失败时同时清理蓝奏直链缓存、版本笔记缓存和版本弹窗缓存。"""
    try:
        from functions.web_update.lanzou_utils import InvalidateDirectLink
        InvalidateDirectLink(url)
    except Exception:
        pass
    try:
        from functions.base.config.web_config import (
            get_embedded_webnote_address, get_webnote,
        )
        from functions.webFunc.Webnote import cache_write, memo_clear
        keys = []
        try:
            address = get_webnote("version_info")[0]
            if address:
                keys.append(address)
        except Exception:
            pass
        try:
            embedded = get_embedded_webnote_address("version_info")
            if embedded and embedded not in keys:
                keys.append(embedded)
        except Exception:
            pass
        for key in keys:
            cache_write(key, "")
        memo_clear()
    except Exception:
        pass
    forget_version_cache(clear_info=True)

def register_web_pusher(pusher):
    """注册 Web 端版本弹窗推送函数。"""
    global _WEB_PUSHER
    _WEB_PUSHER = pusher

def unregister_web_pusher():
    """注销 Web 端推送函数。"""
    global _WEB_PUSHER
    _WEB_PUSHER = None

def get_web_pusher():
    """取当前注册的推送函数；没有返回 None。"""
    return _WEB_PUSHER

def _render_markdown_html(description):
    """把版本说明 Markdown 渲染成安全 HTML，失败时退化为纯文本。"""
    text = description or ""
    if not text.strip():
        return ""
    try:
        from functions.base.common.markdown_render import md_to_html
        return md_to_html(text)
    except Exception as e:
        print(f"[Update] Markdown 渲染失败: {e}")
        import html as _html
        return "<p>" + _html.escape(text) + "</p>"

def collect_version_info(allow_refresh=False, cache_only=False):
    """读版本信息并与本地版本比较，返回结构化结果。

    Args:
        allow_refresh: True 时跳过 memo 强制走网络；失败仍会回退磁盘缓存。
        cache_only: True 时只读本地 memo/磁盘缓存，绝不发起网络请求。
    """
    from functions.base.config.settings_manager import get_settings_manager
    current = str(get_settings_manager().get_setting("version_info") or "")
    result = {"current": current, "latest": "", "has_update": False, "entry": {}, "error": None}
    try:
        from json import loads

        text, used_cache = load_version_info_text(
            cache_only=cache_only, allow_refresh=bool(allow_refresh))
        if not text.strip():
            result["error"] = (
                "内存中没有缓存的版本信息" if cache_only
                else "未配置版本信息 (云端不可用)"
            )
            return result
        info = loads(text)
        latest = str(info.get("latest_release_version") or "").strip()
        from functions.base.config.version_compare import (
            is_newer_version, lookup_version_entry,
        )
        entry = lookup_version_entry(info.get("versions"), latest) if latest else {}
        result["latest"] = latest
        result["entry"] = entry if isinstance(entry, dict) else {}
        result["used_cache"] = bool(used_cache)
        result["has_update"] = bool(latest and is_newer_version(latest, current))
        remember_version_info(result)
    except Exception as e:
        result["error"] = str(e)
    return result

def _fmt_date(value):
    """把日期对象/字符串统一成 ``YYYY-MM-DD HH:MM:SS``。"""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    text = str(value or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}:\d{2}", text):
        text = text[:10] + " " + text[11:]
    return text

def build_payload(current_version, latest_info, info="发现新版本",
                  has_new_version=False, forced=False):
    """把版本信息拼成前端弹窗需要的 payload。"""
    latest_info = latest_info or {}
    description = latest_info.get("description") or latest_info.get("version_description") or ""
    url = latest_info.get("bilibili_url") or latest_info.get("url") or ""
    date = latest_info.get("date") or latest_info.get("data") or latest_info.get("created_at")

    can_update = bool(url)
    has_update = bool(has_new_version and can_update)
    if has_update:
        title = "发现新版本"
        forced = bool(forced)
    else:
        title = info or "已是最新版本"
        forced = False

    return {
        "title": title,
        "current": str(current_version or ""),
        "latest": str(latest_info.get("version_name") or ""),
        "date": _fmt_date(date),
        "url": str(url or ""),
        "html": _render_markdown_html(description),
        "has_update": has_update,
        "forced": bool(forced and has_update),
        "can_update": can_update,
        "auto_start": bool(forced and has_update),
    }

def notify_version(current_version, latest_info, info="发现新版本", root=None,
                   has_new_version=False, forced=False):
    """推送版本弹窗；8 秒内去重，强制更新可打断普通弹窗。"""
    pusher = _WEB_PUSHER
    if pusher is None:
        return False

    payload = build_payload(current_version, latest_info, info,
                            has_new_version=has_new_version, forced=forced)
    now = time.time()
    if now - _LAST_SHOWN["t"] < _DEDUPE_SECONDS:
        if (not payload["forced"]) or _LAST_SHOWN["forced"]:
            return True

    remember_version_payload(payload)
    try:
        ok = bool(pusher(payload))
    except Exception as e:
        print(f"[Update] 推送应用内模态窗口失败: {e}")
        return False
    if ok:
        _LAST_SHOWN["t"] = now
        _LAST_SHOWN["forced"] = payload["forced"]
    return ok

class _TextVar:

    """给下载 GUI 用的极简字符串变量，set 时回调前端。"""
    def __init__(self, on_set, initial=""):
        """保存初始值或初始化推送回调与任务名。"""
        self._value = initial
        self._on_set = on_set

    def set(self, value):
        """设置文本并回调前端。"""
        self._value = str(value)
        try:
            self._on_set(self._value)
        except Exception:
            pass

    def get(self):
        """返回当前文本。"""
        return self._value

class _ProgressGui:

    """把下载进度适配成 zeroasso_download 需要的 GUI 接口。"""
    def __init__(self, push, task="版本更新"):
        """保存初始值或初始化推送回调与任务名。"""
        self.push = push
        self.task = task
        self.is_downloading = True
        self.current_file_var = _TextVar(lambda t: push({"stage": "status", "text": t}))

    def update_progress(self, percent, downloaded, total, speed):
        """把进度事件推给前端。"""
        try:
            percent = round(float(percent), 1)
        except Exception:
            percent = 0
        self.push({
            "stage": "progress",
            "percent": percent,
            "downloaded": downloaded,
            "total": total,
            "speed": speed,
        })

def is_downloading():
    """当前是否有版本包正在下载。"""
    with _DOWNLOAD_LOCK:
        return bool(_DOWNLOAD_STATE["running"])

def start_version_download(version_name, url, push):
    """后台启动版本包下载与安装；同一时刻只允许一个任务。"""
    with _DOWNLOAD_LOCK:
        if _DOWNLOAD_STATE["running"]:
            push({"stage": "error", "text": "更新包正在下载中, 请稍候"})
            return False
        _DOWNLOAD_STATE["running"] = True

    def _run():
        """后台线程体：下载安装并把成功/失败推给前端。"""
        try:
            _download_and_install(version_name, url, push)
        except Exception as e:
            import traceback
            print(f"[Update] 下载安装失败: {e}")
            print(traceback.format_exc())
            _invalidate_download_url(url)
            push({"stage": "error", "text": f"更新失败: {e}"})
        finally:
            with _DOWNLOAD_LOCK:
                _DOWNLOAD_STATE["running"] = False

    Thread(target=_run, daemon=True).start()
    return True

def _download_and_install(version_name, url, push):
    """通过 APPDATA 的 versions 工作区下载/复用更新包、同步设置并启动更新器。"""
    from functions.update.version_staging import (
        UpdateError, get_install_root, install_version,
    )

    version_name = str(version_name or "").strip() or "latest"

    def fail(text, *, clear_url=True):
        """推送失败状态并让下一次重试重新获取云端最新下载地址。"""
        if clear_url:
            _invalidate_download_url(url)
        push({"stage": "error", "text": text})

    def status(text):
        push({"stage": "status", "text": text})

    print(f"[Update] 开始处理新版本 {version_name}: {url}", flush=True)
    push({"stage": "status", "text": f"正在准备 {version_name} 安装包…"})

    gui = _ProgressGui(push)
    try:
        install_version(
            version_name,
            url,
            install_root=get_install_root(),
            gui=gui,
            on_status=status,
            logger=print,
        )
    except UpdateError as exc:
        fail(str(exc), clear_url=bool(getattr(exc, "clear_url", False)))
        return
    except Exception as exc:
        from functions.update.version_staging import UpdateError as _UE
        fail(f"更新失败: {exc}", clear_url=not isinstance(exc, _UE))
        return

    push({"stage": "ready", "percent": 100, "text": "更新准备完成, 即将重启并安装新版本…"})
    time.sleep(1.2)
    os._exit(0)

def manual_payload(refresh=False):
    """用户手动点“版本信息”时用的 payload。

    这里只读进程内缓存，绝不重新请求云端，也不读取磁盘缓存；``refresh``
    仅为兼容旧调用保留并忽略。
    """
    info = cached_version_info()
    payload = cached_version_payload()
    has_info = bool(info and not (info.get("error") and not info.get("latest")))
    if not has_info and payload:
        result = dict(payload)
        result["forced"] = False
        result["auto_start"] = False
        return result
    if not info:
        info = collect_version_info(cache_only=True)
    if info.get("error") and not info.get("latest"):
        return {
            "error": info.get("error") or "内存中没有缓存的版本信息",
            "current": str(info.get("current") or ""),
            "latest": "",
            "has_update": False,
            "can_update": False,
            "forced": False,
            "auto_start": False,
        }
    entry = dict(info.get("entry") or {})
    entry["version_name"] = info.get("latest") or ""
    title = "发现新版本" if info.get("has_update") else "已是最新版本"
    return build_payload(info.get("current"), entry, title,
                         has_new_version=info.get("has_update"), forced=False)
