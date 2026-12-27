"""皮肤主题桥接与 CSS 生成。"""

from __future__ import annotations

import json
import os
import re
import threading
import time

SKIN_SETTING_KEY = "skin"
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

THEME_STYLE_ID = "fl-theme"

def skins_root() -> str:
    """内置皮肤目录 (打包后是 ``exe/_internal/web/app_skins``)。

    下载的皮肤可能落在别的可写目录, 那种情况请用
    :func:`functions.base.ui.skin_store.local_skin_dir`, 它会合并所有根目录。
    """
    try:
        from functions.base.ui.skin_store import builtin_root
        return builtin_root()
    except Exception:
        return ""

def _read_json(path: str) -> dict:
    """内部读取json。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def skin_dir(skin_id) -> str:
    """皮肤目录的绝对路径 (内置目录 + 下载目录合并查找); 没有返回空串。"""
    sid = str(skin_id or "").strip()
    if not sid or sid in (".", "..") or os.path.basename(sid) != sid:
        return ""
    try:
        from functions.base.ui.skin_store import local_skin_dir
        return local_skin_dir(sid)
    except Exception:
        pass
    root = skins_root()
    if not root:
        return ""
    d = os.path.join(root, sid)
    return d if os.path.isdir(d) else ""

def skin_meta(skin_id) -> dict:
    """皮肤meta相关处理。"""
    sd = skin_dir(skin_id)
    if not sd:
        return {}
    p = os.path.join(sd, "config.json")
    return _read_json(p) if os.path.isfile(p) else {}

def skin_profile_file(skin_id) -> str:
    """皮肤profile文件相关处理。"""
    sd = skin_dir(skin_id)
    if not sd:
        return ""
    for n in ("profile.png", "profile.jpg", "profile.jpeg", "profile.webp"):
        p = os.path.join(sd, n)
        if os.path.isfile(p):
            return p
    return ""

_SETTINGS_STATE = {"path": "", "mtime": -1.0}

def refresh_settings() -> bool:
    """刷新设置。"""
    try:
        from functions.base.config.settings_manager import get_settings_manager
        mgr = get_settings_manager()
        path = os.path.abspath(mgr.config_path)
        mtime = os.path.getmtime(path)
    except Exception:
        return False
    if _SETTINGS_STATE["path"] == path and _SETTINGS_STATE["mtime"] == mtime:
        return False
    try:
        from functions.base.common.json_io import read_json
        fresh = read_json(path)
    except Exception:
        return False
    if not isinstance(fresh, dict) or not fresh:
        return False
    mgr.settings = fresh
    _SETTINGS_STATE["path"] = path
    _SETTINGS_STATE["mtime"] = mtime
    return True

def active_skin_id() -> str:
    """active皮肤id相关处理。"""
    refresh_settings()
    try:
        from functions.base.config.settings_manager import get_settings_manager
        sid = str(get_settings_manager().get_setting(SKIN_SETTING_KEY) or "").strip()
    except Exception:
        return ""
    if not sid:
        return ""
    # 皮肤包缺失就当作没启用: 构建版不随包带皮肤, 首次启动、更新后目录被换掉
    # 或用户手动删过时, 设置里可能还留着上次选的 id, 不能拿它去拼路径。
    if not skin_dir(sid):
        return ""
    try:
        from functions.base.player_core.user_system import load_user, _value as _user_value
        meta = skin_meta(sid)
        unlock = meta.get("unlock") if isinstance(meta.get("unlock"), dict) else {"type": "free"}
        if str(unlock.get("type") or "free").lower() == "free":
            return sid
        if sid in set(_user_value(load_user(), "unlocked_skins", [])):
            return sid
        print(f"[Skin] {sid} 尚未解锁, 本次回退默认皮肤")
        return ""
    except Exception:
        return sid

def skin_css(skin_id) -> str:
    """皮肤样式相关处理。"""
    sd = skin_dir(skin_id)
    if not sd:
        return ""
    for rel in (("css", "style.css"), ("css", "skin.css")):
        p = os.path.join(sd, *rel)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
            except Exception:
                return ""
    return ""

def active_skin_css() -> str:
    """active皮肤样式相关处理。"""
    try:
        return skin_css(active_skin_id())
    except Exception:
        return ""

def _is_css_color(value: str) -> bool:
    """内部判断样式颜色。"""
    v = str(value or "").strip()
    if not v:
        return False
    if v.startswith("#"):
        if len(v) not in (4, 7, 9):
            return False
        try:
            int(v[1:], 16)
        except ValueError:
            return False
        return True
    return bool(re.match(r"^(rgb|rgba|hsl|hsla)\([0-9.,%\s/]+\)$", v, re.I))

def window_background(fallback: str = "#0b0e14") -> str:
    """窗口background相关处理。"""
    try:
        sid = active_skin_id()
        if sid:
            tc = str(skin_meta(sid).get("theme_color") or "").strip()
            if _is_css_color(tc):
                return tc
    except Exception:
        pass
    return fallback

def shared_theme_css() -> str:
    """shared主题样式相关处理。"""
    try:
        from functions.base.common.path_utils import get_web_root
        p = get_web_root("shared", "theme.css")
        if p and os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    except Exception as e:
        print(f"[Theme] 读取共享主题层失败: {e}")
    return ""

def full_theme_css() -> str:
    """full主题样式相关处理。"""
    parts = [shared_theme_css()]
    sid = ""
    try:
        sid = active_skin_id()
    except Exception:
        sid = ""
    skin = skin_css(sid) if sid else ""
    if skin:
        parts.append(f"/* ===================== skin: {sid} ===================== */\n{skin}")
    return "\n".join(p for p in parts if p)

def _inject_js(css: str) -> str:
    """内部注入脚本。"""
    return (
        "(function(){var d=document,id=%s,s=d.getElementById(id);"
        "if(!s){s=d.createElement('style');s.id=id;(d.head||d.documentElement).appendChild(s);}"
        "s.textContent=%s;})();" % (json.dumps(THEME_STYLE_ID), json.dumps(css))
    )

def apply_theme_to_window(window, *, show_when_ready: bool = False,
                          fallback_ms: int = 8000, on_ready=None) -> bool:
    """应用主题to窗口。"""
    applied = {"done": False}
    apply_lock = threading.Lock()

    def _apply():
        """内部应用相关操作。"""
        with apply_lock:
            if applied["done"]:
                return
            applied["done"] = True
        css = full_theme_css()
        if css:
            try:
                window.evaluate_js(
                    _inject_js(css) +
                    "try{void document.documentElement.offsetHeight;}catch(e){}"
                )
            except Exception as e:
                print(f"[Theme] 注入失败: {e}")
        # 等样式重算/合成完成再显示，避免首帧还是默认 CSS。
        time.sleep(0.05)
        if callable(on_ready):
            try:
                on_ready()
            except Exception as e:
                print(f"[Theme] 就绪回调失败: {e}")
        if show_when_ready:
            _safe_show(window)

    ok = False
    try:
        window.events.loaded += lambda *a, **k: _apply()
        ok = True
    except Exception as e:
        print(f"[Theme] 无法监听 loaded 事件: {e}")
    if show_when_ready:
        t = threading.Timer(max(0.2, fallback_ms / 1000.0),
                            lambda: _safe_show(window))
        t.daemon = True
        t.start()
    return ok

def _safe_show(window):
    """内部safeshow相关处理。"""
    try:
        window.show()
    except Exception:
        pass

def list_skins() -> list[dict]:
    """皮肤列表 (默认皮肤 + 全部已安装皮肤)。

    只列本地已安装的皮肤: 云端未安装的条目由
    :func:`functions.base.ui.skin_store.entry_list` 提供给界面, 因为这里返回的
    ``profile`` 必须是真实文件路径。
    """
    out: list[dict] = [{
        "id": "", "name": "默认皮肤", "description": "启动器内置默认外观",
        "theme_color": "", "unlock": {"type": "free"}, "profile": "",
    }]
    try:
        from functions.base.ui.skin_store import entry_list
        entries = [item for item in entry_list() if item.get("installed")]
    except Exception:
        entries = []
    for item in entries:
        sid = str(item.get("id") or "")
        if not sid:
            continue
        out.append({
            "id": sid,
            "name": item.get("name") or sid,
            "description": item.get("description") or "",
            "theme_color": item.get("theme_color") or "",
            "unlock": item.get("unlock") if isinstance(item.get("unlock"), dict) else {"type": "free"},
            "profile": skin_profile_file(sid),
        })
    return out

def theme_payload() -> dict:
    """主题载荷相关处理。"""
    sid = ""
    try:
        sid = active_skin_id()
    except Exception:
        sid = ""
    meta = skin_meta(sid) if sid else {}
    return {
        "active_skin": sid,
        "name": (meta.get("name") or "默认皮肤") if sid else "默认皮肤",
        "theme_color": (meta.get("theme_color") or "") if sid else "",
        "css": active_skin_css(),
    }

class SkinBridge:

    """皮肤桥接器。"""
    def get_active_skin_css(self) -> str:
        """获取active皮肤样式。"""
        return active_skin_css()

    def get_theme(self) -> dict:
        """获取主题。"""
        return theme_payload()

    def get_full_theme_css(self) -> str:
        """获取full主题样式。"""
        return full_theme_css()

    def get_shared_theme_css(self) -> str:
        """获取shared主题样式。"""
        return shared_theme_css()

    def list_skins(self) -> list[dict]:
        """列表skins相关处理。"""
        return list_skins()
