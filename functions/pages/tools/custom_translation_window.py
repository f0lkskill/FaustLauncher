"""自定义翻译工具窗口：导入/编辑/发布翻译资源的 Tk 界面。"""

#! 自定义汉化工具窗口 (HTML webview 版)

import base64
import json
import os
import re
import subprocess
import sys

if getattr(sys, "frozen", False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from functions.base.common.path_utils import get_web_root
from functions.base.common.translation_patches import apply_patch as _recursive_apply, compute_diff as _compute_diff
from functions.base.common.json_io import read_json as _read_json, read_text as _read_text, write_json
from functions.base.ui.skin_theme import window_background
from functions.base.ui.window_chrome import (
    WindowChromeBridge,
    apply_window_chrome,
    child_window_size,
    window_icon_path,
)

HTML_PATH = get_web_root("custom_translation", "index.html")

CHANGES_PATTERN = re.compile(r"^changes(_[^/\\]+)?\.json$", re.IGNORECASE)
LAYER_STATE_FILE = "changes_layers.json"
_MAIN_LAYER_COLOR = "#f59e0b"
_LAYER_COLORS = ["#f97316", "#eab308", "#22c55e", "#06b6d4",
                 "#3b82f6", "#8b5cf6", "#ec4899", "#f43f5e"]

def _is_changes_file(fname: str) -> bool:
    """内部判断changes文件。"""
    return bool(CHANGES_PATTERN.match(fname))

def _is_layer_changes_file(fname: str) -> bool:
    """内部判断layerchanges文件。"""
    return _is_changes_file(fname) and fname.lower() != LAYER_STATE_FILE
HIDDEN_KEYS = {"id", "usage", "personalityid", "voicefile"}
_ILLEGAL_MARKER = set('\\/:*?"<>|')
PAGE_SIZE = 500

def _safe_marker(marker: str) -> str:
    """内部safemarker相关处理。"""
    marker = (marker or "").strip()
    if not marker:
        return "标记不能为空"
    if marker.lower() == LAYER_STATE_FILE.replace(".json", "") or marker.lower() == "layers":
        return "标记名不能为 layers"
    if any(ch in _ILLEGAL_MARKER for ch in marker):
        return "标记不能包含 \\ / : * ? \" < > | 字符"
    if marker.lower() == "changes":
        return "标记不能为 changes"
    return ""

def _deep_copy(data):
    """内部deepcopy相关处理。"""
    if isinstance(data, dict):
        return {k: _deep_copy(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_deep_copy(v) for v in data]
    return data

def _normalize_path(path: str) -> str:
    """内部规范化路径。"""
    return path.replace("\\", "/")


def _validate_custom_structure(original, modified, path=()):
    """校验自定义键只能存字符串，且原版键/数组结构不被删除。

    返回错误文本；没有问题时返回 None。自定义键由“原版里不存在、修改数据里存在”
    判定，这条规则与 changes.json 里记录的补丁一致。
    """
    def join(parts):
        return "/".join(str(p) for p in parts) or "root"

    if isinstance(original, dict):
        if not isinstance(modified, dict):
            return "原版字典结构不可改变: %s" % join(path)
        for key in original:
            if key not in modified:
                return "原版键不可删除: %s" % join((*path, key))
        for key, value in modified.items():
            if key not in original:
                if not isinstance(value, str):
                    return "自定义键的值只能是字符串: %s" % join((*path, key))
                continue
            err = _validate_custom_structure(original[key], value, (*path, key))
            if err:
                return err
        return None
    if isinstance(original, list):
        if not isinstance(modified, list):
            return "原版数组结构不可改变: %s" % join(path)
        if len(original) == len(modified):
            for index, (orig_item, mod_item) in enumerate(zip(original, modified)):
                err = _validate_custom_structure(orig_item, mod_item, (*path, f"[{index}]"))
                if err:
                    return err
        return None
    return None

def _coerce_value(original, raw):
    """内部coerce值相关处理。"""
    if isinstance(original, bool):
        lower = str(raw).strip().lower()
        if lower not in ("true", "false"):
            raise ValueError("布尔值必须为 true 或 false")
        return lower == "true"
    if isinstance(original, int):
        return int(str(raw).strip())
    if isinstance(original, float):
        return float(str(raw).strip())
    return str(raw)

def _resolve_parts(container, path_str):
    """内部解析parts。"""
    if isinstance(container, dict):
        if path_str in container:
            return [path_str], True
        if "/" in path_str:
            head, rest = path_str.split("/", 1)
            if head in container:
                sub, ok = _resolve_parts(container[head], rest)
                if ok:
                    return [head] + sub, True
        return [], False
    if isinstance(container, list):
        if path_str.startswith("[") and "]" in path_str:
            end = path_str.index("]")
            idx_str = path_str[1:end]
            rest = path_str[end + 1:]
            if rest.startswith("/"):
                rest = rest[1:]
            if not idx_str.isdigit():
                return [], False
            idx = int(idx_str)
            if 0 <= idx < len(container):
                if not rest:
                    return [f"[{idx}]"], True
                sub, ok = _resolve_parts(container[idx], rest)
                if ok:
                    return [f"[{idx}]"] + sub, True
    return [], False

def _diff_has_path(diff, original, parts):
    _, hit = _diff_remove_aligned(diff, original, parts, remove=False)
    return hit

def _patch_has_value(patch, kw):
    """内部patchhas值相关处理。"""
    if isinstance(patch, dict):
        if "action" in patch and isinstance(patch.get("changes"), dict):
            action = patch.get("action")
            if action in ("added", "deleted", "replaced"):
                for k, v in patch.items():
                    if k == "changes":
                        if _patch_has_value(v, kw):
                            return True
                    elif k != "action" and not isinstance(v, (dict, list)):
                        if kw in str(v).lower():
                            return True
                return False
            if action == "modified":
                return _patch_has_value(patch.get("changes") or {}, kw)
            return False
        for v in patch.values():
            if isinstance(v, (dict, list)):
                if _patch_has_value(v, kw):
                    return True
            elif kw in str(v).lower():
                return True
    elif isinstance(patch, list):
        for it in patch:
            if isinstance(it, (dict, list)):
                if _patch_has_value(it, kw):
                    return True
            elif kw in str(it).lower():
                return True
    return False

def _replace_in_data(data, kw, replacement, count):
    """内部replacein数据相关处理。"""
    if isinstance(data, dict):
        for k, v in list(data.items()):
            if isinstance(v, (dict, list)):
                _replace_in_data(v, kw, replacement, count)
            elif isinstance(v, str) and kw in v.lower():
                data[k] = re.sub(re.escape(kw), lambda m: replacement, v, flags=re.IGNORECASE)
                count[0] += 1
    elif isinstance(data, list):
        for i, it in enumerate(data):
            if isinstance(it, (dict, list)):
                _replace_in_data(it, kw, replacement, count)
            elif isinstance(it, str) and kw in it.lower():
                data[i] = re.sub(re.escape(kw), lambda m: replacement, it, flags=re.IGNORECASE)
                count[0] += 1

def _diff_remove_aligned(diff, original, parts, remove=True):
    """内部diffremovealigned相关处理。"""
    if not parts:
        return None, True
    part = parts[0]
    rest = parts[1:]
    if isinstance(diff, dict):
        if part in diff:
            sub_orig, _ = _navigate_get(original, [part])
            sub, hit = _diff_remove_aligned(diff[part], sub_orig, rest, remove)
            if not hit or not remove:
                return diff, hit
            out = dict(diff)
            if sub is None or not sub:
                out.pop(part, None)
            else:
                out[part] = sub
            return (out or None), True
        return diff, False
    if isinstance(diff, list) and part.startswith("[") and part.endswith("]"):
        idx = int(part[1:-1])
        sub_orig = original[idx] if isinstance(original, list) and idx < len(original) else None
        for entry_index, item in enumerate(diff):
            if _id_entry(item):
                if isinstance(sub_orig, dict) and str(sub_orig.get("id")) == str(item["id"]):
                    sub, hit = _diff_remove_aligned(item["changes"], sub_orig, rest, remove)
                    if not hit or not remove:
                        return diff, hit
                    out = list(diff)
                    if sub is None:
                        out.pop(entry_index)
                    else:
                        out[entry_index] = dict(item, changes=sub)
                    return out or None, True
            elif entry_index == idx:
                if not remove:
                    _, hit = _diff_remove_aligned(item, sub_orig, rest, remove=False)
                    return diff, hit
                return _diff_remove_aligned(_positional_patch(diff, original), original, parts)
    return diff, False

def _id_entry(item):
    return isinstance(item, dict) and "id" in item and "changes" in item

def _positional_patch(diff, original):
    if not isinstance(diff, list):
        return diff
    out = {}
    for idx, item in enumerate(diff):
        if _id_entry(item):
            idx = next((i for i, row in enumerate(original or [])
                        if isinstance(row, dict) and str(row.get("id")) == str(item["id"])), None)
            if idx is None:
                continue
            item = item["changes"]
        out[f"[{idx}]"] = item
    return out

def _diff_leaf_paths(diff, original, path=()):
    if isinstance(diff, dict):
        for key, value in diff.items():
            item, exists = _navigate_get(original, [key])
            if exists:
                yield from _diff_leaf_paths(value, item, (*path, key))
            else:
                # 原版不存在的键是自定义新增，叶子路径同样要返回，否则保存时会被丢掉。
                yield (*path, key)
    elif isinstance(diff, list) and isinstance(original, list):
        indices_by_id = {str(row["id"]): idx for idx, row in enumerate(original)
                         if isinstance(row, dict) and "id" in row}
        for idx, entry in enumerate(diff):
            if _id_entry(entry):
                idx = indices_by_id.get(str(entry["id"]), len(original))
                entry = entry["changes"]
            if idx < len(original):
                yield from _diff_leaf_paths(entry, original[idx], (*path, f"[{idx}]"))
    elif path:
        yield path

def _diff_as_id_items(diff, original):
    """把位置格式的 patch 转成 id 格式，供混合格式合并使用。

    原数据带 id 时，两套补丁必须先统一成同一种表示：位置数组按原数据的下标
    找回 id，原本就是 id 条目的保持不变。无法定位的条目会被忽略（它们本来
    就无法应用），绝不能像旧实现那样把另一半补丁整个丢掉。
    """
    rows = original if isinstance(original, list) else []
    if not any(isinstance(row, dict) and "id" in row for row in rows):
        return None
    if isinstance(diff, dict):
        # 旧格式：{"[0]": {...}} 稀疏位置字典。
        out = []
        for key, value in diff.items():
            if not (key.startswith("[") and key.endswith("]") and key[1:-1].isdecimal()):
                continue
            index = int(key[1:-1])
            row = rows[index] if index < len(rows) else None
            if isinstance(row, dict) and "id" in row:
                out.append({"id": row["id"], "changes": value})
        return out
    if not isinstance(diff, list):
        return None
    out = []
    for index, item in enumerate(diff or []):
        if _id_entry(item):
            out.append(item)
            continue
        row = rows[index] if index < len(rows) else None
        if isinstance(row, dict) and "id" in row:
            out.append({"id": row["id"], "changes": item})
    return out


def _diff_union(a, b, original):
    """合并两层补丁，并强制兼容旧的“位置数组/稀疏位置字典”格式。"""
    if b is None:
        return a
    if a is None:
        return b
    if isinstance(original, list):
        # 有 id 的行统一成 id 条目；无 id 的行统一成稀疏位置字典。
        # 任一格式混用都不能丢掉另一边的补丁。
        a_items = _diff_as_id_items(a, original)
        b_items = _diff_as_id_items(b, original)
        if a_items is not None and b_items is not None:
            a, b = a_items, b_items
        else:
            if isinstance(a, list):
                a = _positional_patch(a, original)
            if isinstance(b, list):
                b = _positional_patch(b, original)
    if isinstance(a, dict) and isinstance(b, dict):
        out = {}
        for k in dict.fromkeys(list(a.keys()) + list(b.keys())):
            if k in a and k in b:
                sub_orig, _ = _navigate_get(original, [k])
                m = _diff_union(a[k], b[k], sub_orig)
                if m is not None:
                    out[k] = m
            elif k in a:
                out[k] = a[k]
            else:
                out[k] = b[k]
        return out or None
    if isinstance(a, list) and isinstance(b, list):
        by_id_a = {str(it["id"]): it for it in a if _id_entry(it)}
        by_id_b = {str(it["id"]): it for it in b if _id_entry(it)}
        if by_id_a or by_id_b:
            out = []
            for iid in dict.fromkeys(list(by_id_a.keys()) + list(by_id_b.keys())):
                ia, ib = by_id_a.get(iid), by_id_b.get(iid)
                if ia and ib:
                    sub_orig = next((row for row in original or [] if isinstance(row, dict)
                                     and str(row.get("id")) == str(iid)), None)
                    changes = _diff_union(ia["changes"], ib["changes"], sub_orig)
                    out.append(dict(ib, changes=changes))
                elif ia:
                    out.append(ia)
                else:
                    out.append(ib)
            return out or None
        return b
    return b

def _navigate_and_delete(data, path_parts):
    """内部navigateanddelete相关处理。"""
    if not path_parts:
        return False
    parent = data
    for part in path_parts[:-1]:
        if part.startswith("[") and part.endswith("]"):
            idx = int(part[1:-1])
            if isinstance(parent, list) and 0 <= idx < len(parent):
                parent = parent[idx]
            else:
                return False
        else:
            if isinstance(parent, dict) and part in parent:
                parent = parent[part]
            else:
                return False
    last = path_parts[-1]
    if last.startswith("[") and last.endswith("]"):
        idx = int(last[1:-1])
        if isinstance(parent, list) and 0 <= idx < len(parent):
            parent.pop(idx)
            return True
        return False
    if isinstance(parent, dict) and last in parent:
        parent.pop(last)
        return True
    return False

def _navigate_get(data, path_parts):
    """内部navigateget相关处理。"""
    if not path_parts:
        return None, False
    cur = data
    for part in path_parts:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.startswith("[") and part.endswith("]"):
            index = part[1:-1]
            if not index.isdecimal() or int(index) >= len(cur):
                return None, False
            cur = cur[int(index)]
        else:
            return None, False
    return cur, True

def _navigate_and_set(data, path_parts, value):
    """内部navigateandset相关处理。"""
    if not path_parts:
        return False
    parent = data
    for part in path_parts[:-1]:
        if part.startswith("[") and part.endswith("]"):
            idx_str = part[1:-1]
            try:
                idx = int(idx_str)
                if isinstance(parent, list) and 0 <= idx < len(parent):
                    parent = parent[idx]
                else:
                    return False
            except ValueError:
                if isinstance(parent, list):
                    found = None
                    for item in parent:
                        if isinstance(item, dict) and str(item.get("id")) == idx_str:
                            found = item
                            break
                    if found is not None:
                        parent = found
                    else:
                        return False
                else:
                    return False
        else:
            if isinstance(parent, dict) and part in parent:
                parent = parent[part]
            else:
                return False
    last = path_parts[-1]
    if last.startswith("[") and last.endswith("]"):
        idx_str = last[1:-1]
        try:
            idx = int(idx_str)
            if isinstance(parent, list) and 0 <= idx < len(parent):
                parent[idx] = value
                return True
        except ValueError:
            return False
    elif isinstance(parent, dict):
        parent[last] = value
        return True
    return False

class TranslationEngine:

    """翻译Engine类。"""
    def __init__(self, lang_dir: str = "lang"):
        """初始化对象状态。"""
        self.lang_dir = lang_dir
        os.makedirs(self.lang_dir, exist_ok=True)
        self._layers = None
        self._layer_files = {}
        #: 最近一次写盘失败原因；保存接口据此返回失败，避免提示“已写入”
        #: 但文件其实没变。
        self._last_persist_error = None
        self._state = {}
        self._active = ""
        self.current_relative = None
        self.original_data = None
        self.modified_data = None
        self.saved_view = None
        self._flat_cache = None
        self._search_cache = None
        self._filters = {"keyword": "", "only_modified": False,
                         "show_hidden": False, "hidden_layers": [],
                         "collapsed": []}
        self._load_state()
        self._load_layers()
        self._ensure_layer_colors()

    def _load_state(self):
        """内部加载状态。"""
        self._state = {}
        self._active = ""
        try:
            path = os.path.join(self.lang_dir, LAYER_STATE_FILE)
            if os.path.exists(path):
                data = _read_json(path)
                if isinstance(data, dict):
                    for m, v in data.items():
                        if isinstance(v, dict):
                            self._state[m] = {
                                "disabled": bool(v.get("disabled", False)),
                                "color": v.get("color"),
                            }
                        elif isinstance(v, bool):
                            self._state[m] = {"disabled": v, "color": None}
                    self._active = data.get("active", "") if isinstance(data.get("active"), str) else ""
        except Exception as e:
            print(f"[CustomLocale] 加载修改记录状态失败: {e}")

    def _save_state(self):
        """内部保存状态。"""
        try:
            data = {m: {"disabled": bool(s.get("disabled", False)),
                        "color": s.get("color")} for m, s in self._state.items()}
            data["active"] = self._active
            write_json(os.path.join(self.lang_dir, LAYER_STATE_FILE), data, indent=4, fsync=True)
            return True
        except (OSError, ValueError, TypeError) as e:
            self._last_persist_error = f"保存修改记录状态失败: {e}"
            print(f"[CustomLocale] {self._last_persist_error}")
            return False

    def _layer_color(self, marker: str) -> str:
        """内部layer颜色相关处理。"""
        return (self._state.get(marker) or {}).get("color") or _MAIN_LAYER_COLOR

    def _assign_layer_color(self, marker: str):
        """内部assignlayer颜色相关处理。"""
        st = self._state.setdefault(marker, {})
        if marker == "":
            st["color"] = _MAIN_LAYER_COLOR
            return
        if st.get("color"):
            return
        used = {self._state.get(m, {}).get("color") for m in self._state if m != marker}
        for c in _LAYER_COLORS:
            if c not in used:
                st["color"] = c
                return
        st["color"] = _LAYER_COLORS[len(self._layers) % len(_LAYER_COLORS)]

    def _ensure_layer_colors(self):
        """内部确保layercolors。"""
        previous = _deep_copy(self._state)
        for marker in self._layers:
            self._assign_layer_color(marker)
        if self._active not in self._layers:
            self._active = ""
        if previous != self._state:
            self._save_state()

    def _load_layers(self):
        """内部加载layers。"""
        self._layers = {}
        self._layer_files = {}
        try:
            if not os.path.isdir(self.lang_dir):
                return
            for fname in sorted(os.listdir(self.lang_dir)):
                if not _is_layer_changes_file(fname):
                    continue
                m = CHANGES_PATTERN.match(fname)
                marker = m.group(1)[1:] if m.group(1) else ""
                path = os.path.join(self.lang_dir, fname)
                self._layer_files[marker] = path
                try:
                    text, _meta = _read_text(path)
                    if not text.strip():
                        # 空文件通常是上次保存被中断留下的，按空记录加载。
                        print(f"[CustomLocale] 图层文件 {fname} 为空，按空记录加载")
                        self._layers[marker] = {}
                        continue
                    data = _read_json(path)
                    if isinstance(data, dict):
                        self._layers[marker] = data
                    else:
                        print(f"[CustomLocale] 跳过非对象图层文件: {fname}")
                        self._layers[marker] = {}
                except Exception as e:
                    # changes.json 是工具生成的，坏了就从空记录重建，
                    # 不阻塞后续保存。
                    print(f"[CustomLocale] 解析图层文件失败 {fname}，按空记录加载: {e}")
                    self._layers[marker] = {}
            for m in list(self._state.keys()):
                if m not in self._layer_files:
                    del self._state[m]
            self._layers.setdefault("", {})
            self._layer_files.setdefault("", self._layer_path(""))
        except Exception as e:
            print(f"[CustomLocale] 加载图层失败: {e}")

    def _layer_path(self, marker: str) -> str:
        """内部layer路径相关处理。"""
        fname = "changes.json" if marker == "" else f"changes_{marker}.json"
        return os.path.join(self.lang_dir, fname)

    def _persist_layer(self, marker: str) -> bool:
        """把修改记录层写回磁盘，返回是否成功。

        先写同目录临时文件再 ``os.replace`` 原子替换：游戏启动或另一个窗口
        恰好在读 ``changes.json`` 时，不能看到被截断的空文件（否则补丁加载
        会报 ``Expecting value: line 1 column 1``）。

        Args:
            marker: 图层标记，空串表示默认的 ``changes.json``。

        Returns:
            bool: 是否成功写回；写盘失败时返回 False。
        """
        path = self._layer_path(marker)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write_json(path, self._layers.get(marker, {}), indent=4, fsync=True)
            return True
        except (OSError, ValueError, TypeError) as e:
            self._last_persist_error = f"写回 {os.path.basename(path)} 失败: {e}"
            print(f"[CustomLocale] {self._last_persist_error}")
            return False

    def _persist_all_layers(self) -> bool:
        """写回全部图层，返回是否全部成功。"""
        ok = True
        for marker in self._layers:
            if not self._persist_layer(marker):
                ok = False
        return ok

    def layer_order(self):
        """layerorder相关处理。"""
        markers = [m for m in self._layers if m == ""] + \
                  sorted(m for m in self._layers if m != "")
        return markers

    def is_disabled(self, marker: str) -> bool:
        """判断disabled。"""
        return bool(self._state.get(marker, {}).get("disabled", False))

    def list_layers(self):
        """列表layers相关处理。"""
        result = []
        for marker in self.layer_order():
            name = "默认 (changes.json)" if marker == "" else f"changes_{marker}.json"
            count = 0
            for rel, patch in (self._layers.get(marker) or {}).items():
                if patch:
                    count += 1
            result.append({"marker": marker, "name": name,
                           "disabled": self.is_disabled(marker),
                           "active": marker == self._active,
                           "count": count,
                           "color": self._layer_color(marker)})
        return result

    def create_layer(self, marker: str):
        """创建layer。"""
        err = _safe_marker(marker)
        if err:
            return {"ok": False, "msg": err}
        if marker in self._layers:
            return {"ok": False, "msg": f"重名警告: changes_{marker}.json 已存在"}
        if os.path.exists(self._layer_path(marker)):
            return {"ok": False, "msg": f"重名警告: changes_{marker}.json 已存在"}
        previous = self._active
        self._layers[marker] = {}
        self._layer_files[marker] = self._layer_path(marker)
        self._assign_layer_color(marker)
        self._active = marker
        created = self._persist_layer(marker)
        # 先确保空图层文件已落盘，再保存全局状态；任一步失败都撤销内存与新建文件。
        if not created or not self._save_state():
            self._active = previous
            self._layers.pop(marker)
            self._layer_files.pop(marker)
            self._state.pop(marker, None)
            if created:
                try:
                    os.remove(self._layer_path(marker))
                except OSError as exc:
                    return {
                        "ok": False,
                        "msg": f"{self._last_persist_error}，请检查新建的空图层: {exc}",
                    }
            return {"ok": False, "msg": self._last_persist_error}
        return {"ok": True, "msg": f"已创建 changes_{marker}.json，并设为编辑目标"}

    def rename_layer(self, old_marker: str, new_marker: str):
        """renamelayer相关处理。"""
        if old_marker == "":
            return {"ok": False, "msg": "默认 changes.json 不允许重命名"}
        err = _safe_marker(new_marker)
        if err:
            return {"ok": False, "msg": err}
        if old_marker not in self._layers:
            return {"ok": False, "msg": f"修改记录文件不存在: {old_marker}"}
        if new_marker in self._layers:
            return {"ok": False, "msg": f"重名警告: changes_{new_marker}.json 已存在"}
        if os.path.exists(self._layer_path(new_marker)):
            return {"ok": False, "msg": f"重名警告: changes_{new_marker}.json 已存在"}
        old_path = self._layer_path(old_marker)
        new_path = self._layer_path(new_marker)
        try:
            if os.path.exists(old_path):
                os.rename(old_path, new_path)
            self._layers[new_marker] = self._layers.pop(old_marker)
            self._layer_files.pop(old_marker, None)
            self._layer_files[new_marker] = new_path
            if self._state.get(old_marker):
                self._state[new_marker] = self._state.pop(old_marker)
            if self._active == old_marker:
                self._active = new_marker
            # 磁盘文件先改名，再保存图层状态；状态保存失败时把文件改回原名并重新加载。
            if not self._save_state():
                if os.path.exists(new_path):
                    os.rename(new_path, old_path)
                self._load_state()
                self._load_layers()
                return {"ok": False, "msg": self._last_persist_error}
            return {"ok": True, "msg": f"已重命名为 changes_{new_marker}.json"}
        except Exception as e:
            return {"ok": False, "msg": f"重命名失败: {e}"}

    def delete_layer(self, marker: str):
        """删除layer。"""
        if marker == "":
            return {"ok": False, "msg": "默认 changes.json 不允许删除"}
        if marker not in self._layers:
            return {"ok": False, "msg": f"修改记录文件不存在: {marker}"}
        previous = self._active
        state = self._state.pop(marker, None)
        if self._active == marker:
            self._active = ""
        # 先从状态中移除并落盘，成功后再删磁盘文件；任一步失败都恢复原状态。
        if not self._save_state():
            self._active = previous
            if state is not None:
                self._state[marker] = state
            return {"ok": False, "msg": self._last_persist_error}
        try:
            path = self._layer_path(marker)
            if os.path.exists(path):
                os.remove(path)
        except OSError as exc:
            self._active = previous
            if state is not None:
                self._state[marker] = state
            self._save_state()
            return {"ok": False, "msg": f"删除失败: {exc}"}
        self._layers.pop(marker)
        self._layer_files.pop(marker, None)
        return {"ok": True, "msg": f"已删除 changes_{marker}.json"}

    def set_layer_disabled(self, marker: str, disabled: bool):
        """设置layerdisabled。"""
        if marker not in self._layers:
            return {"ok": False, "msg": f"修改记录不存在: {marker}"}
        s = self._state.setdefault(marker, {})
        previous = s.copy()
        s["disabled"] = bool(disabled)
        # 状态写盘失败时恢复原标记，避免内存显示已启用/禁用但磁盘仍是旧值。
        if not self._save_state():
            self._state[marker] = previous
            return {"ok": False, "msg": self._last_persist_error}
        self._remerge_current()
        if self.modified_data is not None:
            self.saved_view = _deep_copy(self.modified_data)
        return {"ok": True, "disabled": bool(disabled)}

    def set_active_layer(self, marker: str):
        """设置activelayer。"""
        if marker not in self._layers:
            return {"ok": False, "msg": f"修改记录文件不存在: {marker}"}
        previous = self._active
        self._active = marker
        # 切换编辑目标同样需要落盘；失败时退回原来的活动图层。
        if not self._save_state():
            self._active = previous
            return {"ok": False, "msg": self._last_persist_error}
        return {"ok": True}

    def _merge_relative(self, relative: str, skip_layer: str = None):
        """内部mergerelative相关处理。"""
        result = _deep_copy(self.original_data)
        for marker in self.layer_order():
            if marker == skip_layer:
                continue
            if self.is_disabled(marker):
                continue
            patch = (self._layers.get(marker) or {}).get(relative)
            if patch:
                _recursive_apply(result, patch)
        return result

    def _changes_colors_for_relative(self, relative: str):
        """内部changescolorsforrelative相关处理。"""
        colors = []
        for marker in self.layer_order():
            if self.is_disabled(marker):
                continue
            patches = (self._layers or {}).get(marker) or {}
            if patches.get(relative):
                colors.append(self._layer_color(marker))
        return colors

    def _has_changes_for_relative(self, relative: str) -> bool:
        """内部haschangesforrelative相关处理。"""
        for marker, patches in (self._layers or {}).items():
            if patches.get(relative):
                return True
        return False

    def open_file(self, relative: str):
        """打开文件。"""
        relative = _normalize_path(relative)
        full = os.path.abspath(os.path.join(self.lang_dir, relative))
        lang_abs = os.path.abspath(self.lang_dir)
        if os.path.commonpath([full, lang_abs]) != lang_abs or not os.path.isfile(full):
            return {"ok": False, "msg": f"文件不存在: {relative}"}
        try:
            loaded = _read_json(full)
        except Exception as e:
            return {"ok": False, "msg": f"解析失败: {e}"}
        if not isinstance(loaded, (dict, list)):
            return {"ok": False, "msg": "文件顶层必须是对象或数组"}
        self.original_data = loaded
        self.current_relative = relative
        self.modified_data = _deep_copy(loaded)
        for marker in self.layer_order():
            if self.is_disabled(marker):
                continue
            patch = (self._layers.get(marker) or {}).get(relative)
            if patch:
                _recursive_apply(self.modified_data, patch)
        self.saved_view = _deep_copy(self.modified_data)
        self._invalidate_flat()
        return {"ok": True, "relative": relative}

    @staticmethod
    def _strip_nav_root(path):
        nav_path = path or ""
        if nav_path == "root":
            nav_path = ""
        elif nav_path.startswith("root/"):
            nav_path = nav_path[len("root/"):]
        return nav_path

    def add_custom_key(self, path: str, key: str, value):
        """在指定字典末尾追加一个自定义键，并立即写入当前修改记录层。

        自定义键只能存在于原版不存在的键位、值只能是字符串；原版已有键不能覆盖。
        """
        if self.current_relative is None or self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        if not isinstance(value, str):
            return {"ok": False, "msg": "自定义键的值只能是字符串"}
        key = "" if key is None else str(key)
        if not key.strip():
            return {"ok": False, "msg": "键名不能为空"}
        marker = self._active
        if self.is_disabled(marker):
            return {"ok": False, "msg": "当前修改记录层已禁用，请先启用后再添加自定义键"}
        nav = self._strip_nav_root(path)
        if nav:
            parts, ok = _resolve_parts(self.modified_data, nav)
        else:
            parts, ok = [], True
        if not ok:
            return {"ok": False, "msg": "无法定位目标字典，请重新加载文件"}
        target = _navigate_get(self.modified_data, parts)[0] if parts else self.modified_data
        if not isinstance(target, dict):
            return {"ok": False, "msg": "只能在字典（对象）下添加自定义键"}

        # 检查原版和所有图层（含禁用层）避免重名：重名会变成覆盖原版键或旧自定义键。
        all_data = _deep_copy(self.original_data)
        for layer in self.layer_order():
            patch = (self._layers.get(layer) or {}).get(self.current_relative)
            if patch:
                _recursive_apply(all_data, patch)
        all_parts, all_ok = (_resolve_parts(all_data, nav) if nav else ([], True))
        if not all_ok:
            return {"ok": False, "msg": "无法定位目标字典，请重新加载文件"}
        all_target = _navigate_get(all_data, all_parts)[0] if all_parts else all_data
        if isinstance(all_target, dict) and key in all_target:
            return {"ok": False, "msg": f"键已存在: {key}（原版键或已添加的自定义键）"}

        relative = self.current_relative
        pending, _ = _compute_diff(self.saved_view, self.modified_data)
        base = self._merge_relative(relative, skip_layer=marker)
        new_base = _deep_copy(base)
        if not _navigate_and_set(new_base, parts + [key], value):
            return {"ok": False, "msg": "无法定位目标字典，请重新加载文件"}
        diff, _ = _compute_diff(base, new_base)
        if not diff:
            return {"ok": False, "msg": "新增内容为空，未写入"}
        patches = self._layers.setdefault(marker, {})
        old_patch = patches.get(relative)
        updated = _diff_union(_deep_copy(old_patch) if old_patch else None,
                              diff, self.original_data)
        if not updated:
            return {"ok": False, "msg": "无法生成自定义键的修改记录"}
        self._last_persist_error = None
        patches[relative] = updated
        if not self._persist_layer(marker):
            if old_patch is None:
                patches.pop(relative, None)
            else:
                patches[relative] = old_patch
            return {"ok": False, "msg": f"保存失败: {self._last_persist_error or '写盘失败'}"}

        # 保留当前尚未保存的临时编辑，只把新增键落入修改记录。
        self._remerge_current()
        self.saved_view = _deep_copy(self.modified_data)
        if pending:
            _recursive_apply(self.modified_data, pending)
        self._invalidate_flat()
        return {"ok": True,
                "msg": f"已添加自定义键 '{key}' 并写入 {self._layer_name(marker)}"}

    def remove_custom_key(self, path: str):
        """删除一个自定义键（从所有修改记录层移除）；原版已有键拒绝删除。"""
        if self.current_relative is None or self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        nav = self._strip_nav_root(path)
        if not nav:
            return {"ok": False, "msg": "无效路径"}
        parts, ok = _resolve_parts(self.modified_data, nav)
        if not ok or not parts:
            return {"ok": False, "msg": "无法定位该自定义键，请重新加载文件"}
        _orig_value, orig_exists = _navigate_get(self.original_data, parts)
        if orig_exists:
            return {"ok": False,
                    "msg": "原版键不可删除；如需还原译文，请使用撤销修改"}
        leaf = parts[-1]
        if leaf.startswith("[") and leaf.endswith("]"):
            return {"ok": False, "msg": "只能删除字典中的自定义键"}

        relative = self.current_relative
        pending, _ = _compute_diff(self.saved_view, self.modified_data)
        pending, _ = _diff_remove_aligned(pending, self.original_data, parts)
        snapshot = _deep_copy(self._layers)
        changed = []
        self._last_persist_error = None
        for marker in self.layer_order():
            patches = self._layers.get(marker) or {}
            patch = patches.get(relative)
            if not patch:
                continue
            new_patch, hit = _diff_remove_aligned(_deep_copy(patch), self.original_data, parts)
            if not hit:
                continue
            changed.append(marker)
            if new_patch:
                patches[relative] = new_patch
            else:
                patches.pop(relative, None)
            if not self._persist_layer(marker):
                self._layers = snapshot
                for previous in changed:
                    self._persist_layer(previous)
                return {"ok": False, "msg": f"保存失败: {self._last_persist_error or '写盘失败'}"}
        if not changed:
            return {"ok": False, "msg": "未找到该自定义键的修改记录"}

        self._remerge_current()
        self.saved_view = _deep_copy(self.modified_data)
        if pending:
            _recursive_apply(self.modified_data, pending)
        self._invalidate_flat()
        return {"ok": True, "msg": f"已删除自定义键 '{leaf}'"}

    def _remerge_current(self):
        """内部remergecurrent相关处理。"""
        if self.current_relative is None or self.original_data is None:
            return
        self.modified_data = self._merge_relative(self.current_relative)
        self._invalidate_flat()

    def _invalidate_flat(self):
        """内部invalidateflat相关处理。"""
        self._flat_cache = None

    def _flatten(self):
        """内部flatten相关处理。"""
        entries = []
        collapsed = set(self._filters.get("collapsed") or [])
        keyword = (self._filters.get("keyword") or "").strip().lower()
        only_modified = bool(self._filters.get("only_modified"))
        show_hidden = bool(self._filters.get("show_hidden"))
        hidden_layers = set(self._filters.get("hidden_layers") or [])
        saved = self.saved_view

        def hidden_only_source(path):
            """hiddenonly来源相关处理。"""
            if not hidden_layers:
                return False
            nav = path[5:] if path.startswith("root/") else path
            parts, ok = _resolve_parts(self.original_data, nav)
            if not ok:
                return False
            sources = []
            for marker in self.layer_order():
                if self.is_disabled(marker):
                    continue
                patch = (self._layers.get(marker) or {}).get(self.current_relative)
                if patch and _diff_has_path(patch, self.original_data, parts):
                    sources.append(marker)
            if not sources:
                return False
            return all(m in hidden_layers for m in sources)

        def walk(current, original, saved_v, title, depth, path, dict_key=None,
                 list_index=None, id_value=None, is_root=False, is_custom=False):
            """walk相关处理。"""
            is_container = isinstance(current, (dict, list))
            if not is_container and dict_key is not None:
                if not show_hidden and dict_key in HIDDEN_KEYS:
                    return
            if not is_container:
                is_modified = (original != current)
                if only_modified and not is_modified:
                    return
                text_to_search = " ".join([
                    str(dict_key) if dict_key is not None else "",
                    str(current),
                    str(id_value) if id_value is not None else "",
                ]).lower()
                if keyword and keyword not in text_to_search:
                    return

            expanded = path not in collapsed
            entry = {
                "p": path,
                "t": title,
                "d": depth,
                "c": 1 if is_container else 0,
                "e": 1 if expanded else 0,
                "m": 1 if (not is_container and original != current) else 0,
                "u": 1 if (not is_container and saved_v != current) else 0,
                "i": 1 if (dict_key == "id") else 0,
                "x": 1 if (not is_container and is_custom) else 0,
            }
            if not is_container and entry["m"]:
                entry["h"] = 1 if hidden_only_source(path) else 0
            if not is_container and (entry["m"] or entry["u"]):
                entry["o"] = str(original)
            if is_container:
                entry["n"] = len(current)
                entries.append(entry)
                force_expand = bool(keyword) or only_modified
                if not force_expand and not expanded and not is_root:
                    return
                has_visible_child = False
                if isinstance(current, dict):
                    for k, v in current.items():
                        if not show_hidden and k in HIDDEN_KEYS and not isinstance(v, (dict, list)):
                            continue
                        orig_v = original.get(k) if isinstance(original, dict) else None
                        child_custom = not (isinstance(original, dict) and k in original)
                        child_saved = saved_v.get(k) if isinstance(saved_v, dict) else None
                        before = len(entries)
                        walk(v, orig_v, child_saved, str(k), depth + 1, path + "/" + str(k),
                             dict_key=k, id_value=(v if k == "id" else None),
                             is_custom=child_custom)
                        if len(entries) > before:
                            has_visible_child = True
                else:
                    for i, item in enumerate(current):
                        orig_item = original[i] if (isinstance(original, list)
                                                    and i < len(original)) else None
                        saved_item = saved_v[i] if (isinstance(saved_v, list)
                                                  and i < len(saved_v)) else None
                        sub_id = None
                        if isinstance(item, dict) and "id" in item:
                            sub_id = str(item["id"])
                        if isinstance(item, dict) and sub_id is not None:
                            sub_title = f"[{i + 1}] id = {sub_id}"
                        elif isinstance(item, dict):
                            keys = ", ".join(list(item.keys())[:4])
                            if len(item) > 4:
                                keys += "..."
                            sub_title = f"[{i + 1}] {{ {keys} }}"
                        elif isinstance(item, list):
                            sub_title = f"[{i + 1}] [ ... {len(item)} 项 ]"
                        else:
                            sub_title = f"[{i + 1}] {str(item)[:50]}"
                        before = len(entries)
                        walk(item, orig_item, saved_item, sub_title, depth + 1,
                             path + f"/[{i}]", list_index=i, id_value=sub_id)
                        if len(entries) > before:
                            has_visible_child = True
                if not has_visible_child and not is_root:
                    entries.pop()
                elif isinstance(current, dict):
                    # 每个展开的字典末尾放一行“＋”，交互添加自定义键并立即写入当前层。
                    entries.append({
                        "p": "@add:" + path,
                        "t": "＋ 添加自定义键",
                        "d": depth + 1,
                        "c": 0,
                        "e": 0,
                        "m": 0,
                        "u": 0,
                        "i": 0,
                        "x": 0,
                        "a": 1,
                        "target": path,
                        "v": "写入当前修改记录",
                    })
            else:
                entry["v"] = str(current)
                entries.append(entry)

        if self.current_relative is not None and isinstance(self.modified_data, (dict, list)):
            walk(self.modified_data, self.original_data, saved, "JSON 内容", 0, "root", is_root=True)
        return entries

    def get_entries(self, start: int, count: int, filters: dict = None):
        """获取entries。"""
        if filters is not None:
            self._filters = {
                "keyword": (filters.get("keyword") or "").strip().lower(),
                "only_modified": bool(filters.get("only_modified")),
                "show_hidden": bool(filters.get("show_hidden")),
                "hidden_layers": filters.get("hidden_layers") or [],
                "collapsed": filters.get("collapsed") or [],
            }
            self._invalidate_flat()
        if self._flat_cache is None:
            self._flat_cache = self._flatten()
            self._flat_cache_total_modified = sum(1 for e in self._flat_cache if e.get("m"))
            self._flat_cache_total_unsaved = sum(1 for e in self._flat_cache if e.get("u"))
        total = len(self._flat_cache)
        start = max(0, int(start))
        count = max(1, int(count))
        return {
            "entries": self._flat_cache[start:start + count],
            "total": total,
            "modified_count": getattr(self, "_flat_cache_total_modified", 0),
            "unsaved_count": getattr(self, "_flat_cache_total_unsaved", 0),
        }

    def unsaved_count(self):
        """unsaved计数相关处理。"""
        if self.current_relative is None or self.saved_view is None:
            return {"count": 0}
        saved_filters = self._filters
        self._filters = {"keyword": "", "only_modified": False,
                         "show_hidden": False, "collapsed": []}
        try:
            self._flat_cache = None
            entries = self._flatten()
            return {"count": sum(1 for e in entries if e.get("u"))}
        finally:
            self._filters = saved_filters
            self._invalidate_flat()

    def all_container_paths(self):
        """全部containerpaths相关处理。"""
        saved = self._filters
        self._filters = dict(saved, collapsed=[])
        try:
            self._flat_cache = None
            entries = self._flatten()
            return [e["p"] for e in entries if e.get("c")]
        finally:
            self._filters = saved
            self._invalidate_flat()

    def set_value(self, path: str, raw):
        """设置值。"""
        if self.current_relative is None or self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        nav_path = path
        if nav_path == "root":
            nav_path = ""
        elif nav_path.startswith("root/"):
            nav_path = nav_path[len("root/"):]
        if not nav_path:
            return {"ok": False, "msg": "无效路径"}
        parts, ok = _resolve_parts(self.modified_data, nav_path)
        if not ok or not parts:
            return {"ok": False, "msg": "无法定位字段，请重新加载文件"}
        current = self.modified_data
        for part in parts:
            if part.startswith("[") and part.endswith("]"):
                current = current[int(part[1:-1])]
            else:
                current = current[part]
        try:
            value = _coerce_value(current, raw)
        except ValueError as e:
            return {"ok": False, "msg": str(e)}
        if not _navigate_and_set(self.modified_data, parts, value):
            return {"ok": False, "msg": "无法定位到要修改的字段，请尝试重新加载文件"}
        self._invalidate_flat()
        return {"ok": True, "path": path}

    def remove_field(self, path: str):
        """移除字段。"""
        if self.current_relative is None or self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        nav_path = path
        if nav_path == "root":
            nav_path = ""
        elif nav_path.startswith("root/"):
            nav_path = nav_path[len("root/"):]
        if not nav_path:
            return {"ok": False, "msg": "无效路径"}
        parts, ok = _resolve_parts(self.original_data, nav_path)
        orig_ref = self.original_data
        if not ok or not parts:
            parts, ok = _resolve_parts(self.modified_data, nav_path)
            orig_ref = None
        if not ok or not parts:
            return {"ok": False, "msg": "无法定位该字段的路径，请尝试重新加载文件"}
        pending, _ = _compute_diff(self.saved_view, self.modified_data)
        pending, had_unsaved = _diff_remove_aligned(pending, orig_ref, parts)
        removed = []
        for marker in self.layer_order():
            patches = self._layers.get(marker) or {}
            patch = patches.get(self.current_relative)
            if not patch:
                continue
            new_patch, hit = _diff_remove_aligned(patch, orig_ref, parts)
            if not hit:
                continue
            if new_patch is None or not new_patch:
                patches.pop(self.current_relative, None)
            else:
                patches[self.current_relative] = new_patch
            if not self._persist_layer(marker):
                self._load_layers()
                return {"ok": False, "msg": self._last_persist_error}
            removed.append(self._layer_name(marker))
        self._remerge_current()
        self.saved_view = _deep_copy(self.modified_data)
        if pending:
            _recursive_apply(self.modified_data, pending)
        if had_unsaved:
            removed.append("临时修改")
        if not removed:
            return {"ok": False, "msg": "该字段没有可撤销的修改"}
        self._invalidate_flat()
        return {"ok": True, "msg": f"已撤销字段 '{path}' 的修改 ({', '.join(removed)})"}

    def _save_edited_values(self, relative, marker, previous, modified):
        count = [0]
        edits, _ = _compute_diff(previous, modified, count)
        if edits is None:
            return 0
        original = self.original_data
        base = self._merge_relative(relative, skip_layer=marker)
        target = _deep_copy(original)
        # 先从当前图层移除改动，只有其他图层的旧值也需要覆盖时才移动字段。
        pending = {}
        for parts in _diff_leaf_paths(edits, original):
            value, _ = _navigate_get(modified, parts)
            base_value, _ = _navigate_get(base, parts)
            pending.setdefault(marker, []).append(parts)
            if value == base_value:
                continue
            _navigate_and_set(target, parts, value)
            for other in self.layer_order():
                if other != marker and not self.is_disabled(other):
                    pending.setdefault(other, []).append(parts)

        for layer, paths in pending.items():
            patches = self._layers.setdefault(layer, {})
            old = patches.get(relative)
            updated = old
            for parts in paths:
                updated, _ = _diff_remove_aligned(updated, original, parts)
            if layer == marker:
                diff, _ = _compute_diff(original, target)
                updated = _diff_union(updated, diff, original)
            if updated != old:
                if updated:
                    patches[relative] = updated
                else:
                    patches.pop(relative, None)
            # 即使内存里的补丁没变也要落盘：磁盘文件可能被外部清空或损坏，
            # 保存按钮必须保证编辑目标与内存一致。
            if not self._persist_layer(layer):
                # 目标层写入失败时重新加载磁盘内容，避免误删其他图层的覆盖项。
                self._load_layers()
                break
        return count[0]

    def _compute_and_save(self, relative: str, marker: str):
        return self._save_edited_values(relative, marker, self.saved_view, self.modified_data)

    def _save_active(self, relative, marker):
        """计算修改并确保编辑目标真正落盘。

        Returns:
            dict: ``{'ok', 'msg', 'count'}``；写盘失败时 ``ok`` 为 False，
            不会更新 ``saved_view``，用户可以原地重试。
        """
        self._last_persist_error = None
        n = self._save_edited_values(relative, marker, self.saved_view, self.modified_data)
        # 有改动时目标层已经写入，无改动时仍可通过保存修复被清空的文件。
        if self._last_persist_error or (not n and not self._persist_layer(marker)):
            return {"ok": False, "count": n,
                    "msg": f"保存失败: {self._last_persist_error or '写盘失败'}"}
        self._remerge_current()
        self.saved_view = _deep_copy(self.modified_data)
        name = self._layer_name(marker)
        if n <= 0:
            return {"ok": True,
                    "msg": f"没有需要写入的修改（{name} 已是最新）",
                    "count": 0}
        return {"ok": True,
                "msg": f"已写入编辑目标 {name} ({n} 处修改)", "count": n}

    def compute_and_save(self):
        """保存当前文件到活动修改记录层。"""
        if self.current_relative is None or self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        return self._save_active(self.current_relative, self._active)

    def save_all(self):
        """保存全部。"""
        if self.current_relative is None or self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        result = self._save_active(self.current_relative, self._active)
        result.pop("count", None)
        return result

    def reset_current(self):
        """重置current。"""
        if self.current_relative is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        self._last_persist_error = None
        for marker in self._layers:
            self._layers[marker].pop(self.current_relative, None)
        if not self._persist_all_layers():
            return {"ok": False, "msg": f"保存失败: {self._last_persist_error or '写盘失败'}"}
        if self.original_data is not None:
            self.modified_data = _deep_copy(self.original_data)
            self.saved_view = _deep_copy(self.modified_data)
            self._invalidate_flat()
        return {"ok": True, "msg": "当前文件的修改已撤销"}

    def reset_all(self):
        """重置全部。"""
        self._last_persist_error = None
        for marker in self._layers:
            self._layers[marker] = {}
        if not self._persist_all_layers():
            return {"ok": False, "msg": f"保存失败: {self._last_persist_error or '写盘失败'}"}
        if self.original_data is not None:
            self.modified_data = _deep_copy(self.original_data)
            self.saved_view = _deep_copy(self.modified_data)
            self._invalidate_flat()
        return {"ok": True, "msg": "所有修改记录已清空"}

    def _layer_name(self, marker: str) -> str:
        """内部layer名称相关处理。"""
        return "changes.json" if marker == "" else f"changes_{marker}.json"

    def get_tree(self):
        """获取tree。"""
        nodes = []

        def build(rel_dir):
            """构建相关操作。"""
            try:
                items = sorted(os.listdir(rel_dir), key=lambda x: x.lower())
            except OSError:
                return []
            result = []
            dirs = []
            files = []
            for item in items:
                if item.startswith("_"):
                    continue
                item_path = os.path.join(rel_dir, item)
                if os.path.isdir(item_path):
                    dirs.append(item)
                elif item.lower().endswith(".json") and not _is_changes_file(item):
                    files.append(item)
            for d in dirs:
                children = build(os.path.join(rel_dir, d))
                rel_path = _normalize_path(os.path.relpath(os.path.join(rel_dir, d), self.lang_dir))
                result.append({"name": d, "type": "dir", "path": rel_path, "children": children})
            for f in files:
                relative = _normalize_path(os.path.relpath(os.path.join(rel_dir, f), self.lang_dir))
                colors = self._changes_colors_for_relative(relative)
                result.append({"name": f, "type": "file", "path": relative,
                               "has_changes": len(colors) > 0,
                               "colors": colors})
            return result

        return {"root": "lang", "nodes": build(self.lang_dir)}

    def search_values(self, keyword: str):
        """搜索values。"""
        kw = (keyword or "").strip().lower()
        if not kw:
            return {"ok": True, "paths": []}
        matches = set()
        if self._search_cache is None:
            cache = {}
            for root, dirs, files in os.walk(self.lang_dir):
                dirs[:] = [d for d in dirs if not d.startswith("_")]
                for fn in files:
                    if not fn.lower().endswith(".json") or _is_changes_file(fn):
                        continue
                    rel = _normalize_path(os.path.relpath(os.path.join(root, fn), self.lang_dir))
                    try:
                        text, _meta = _read_text(os.path.join(root, fn))
                        cache[rel] = text.lower()
                    except Exception:
                        continue
            self._search_cache = cache
        for rel, text in self._search_cache.items():
            if kw in text:
                matches.add(rel)
        for patches in (self._layers or {}).values():
            for relative, patch in patches.items():
                if relative not in matches and _patch_has_value(patch, kw):
                    matches.add(relative)
        return {"ok": True, "paths": sorted(matches)}

    def _replace_in_relative(self, relative, kw, replacement):
        """内部replaceinrelative相关处理。"""
        full = os.path.join(self.lang_dir, *relative.split("/"))
        try:
            original = _read_json(full)
        except Exception:
            return 0
        if not isinstance(original, (dict, list)):
            return 0
        self.original_data = original
        self.current_relative = relative
        base = self._merge_relative(relative)
        new_data = _deep_copy(base)
        count = [0]
        _replace_in_data(new_data, kw, replacement, count)
        if count[0] == 0:
            return 0
        self._save_edited_values(relative, self._active, base, new_data)
        return count[0]

    def _clear_current_state(self):
        """内部清空current状态。"""
        self.original_data = None
        self.current_relative = None
        self.modified_data = None
        self.saved_view = None
        self._invalidate_flat()

    def replace_values(self, keyword, replacement):
        """replacevalues相关处理。"""
        kw = (keyword or "").strip().lower()
        if not kw:
            return {"ok": False, "msg": "请先进行值搜索"}
        if not isinstance(replacement, str):
            replacement = str(replacement or "")
        paths = self.search_values(kw)["paths"]
        if not paths:
            return {"ok": True, "msg": "没有匹配的文件", "count": 0, "files": 0}
        total = 0
        files = 0
        self._last_persist_error = None
        for relative in paths:
            n = self._replace_in_relative(relative, kw, replacement)
            if n > 0:
                total += n
                files += 1
        self._clear_current_state()
        if self._last_persist_error:
            return {"ok": False,
                    "msg": f"替换完成但保存失败: {self._last_persist_error}",
                    "count": total, "files": files}
        return {"ok": True, "msg": f"已替换 {total} 处 (涉及 {files} 个文件)",
                "count": total, "files": files}

    def replace_current_values(self, keyword, replacement):
        """replacecurrentvalues相关处理。"""
        kw = (keyword or "").strip().lower()
        if not kw:
            return {"ok": False, "msg": "请输入待替换值"}
        if not isinstance(replacement, str):
            replacement = str(replacement or "")
        if self.current_relative is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        relative = self.current_relative
        n = self._replace_in_relative(relative, kw, replacement)
        self._clear_current_state()
        return {"ok": True, "msg": f"已替换 {n} 处" if n else "当前文件中没有匹配的内容",
                "count": n}

    def get_raw_json(self):
        """获取rawjson。"""
        if self.modified_data is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        return {"ok": True, "text": json.dumps(self.modified_data, ensure_ascii=False, indent=2)}

    def apply_raw_json(self, text):
        """应用rawjson。"""
        if self.current_relative is None:
            return {"ok": False, "msg": "请先打开一个文件"}
        try:
            data = json.loads(text)
        except Exception as e:
            return {"ok": False, "msg": f"JSON 解析失败: {e}"}
        if not isinstance(data, (dict, list)):
            return {"ok": False, "msg": "JSON 顶层必须是对象或数组"}
        err = _validate_custom_structure(self.original_data, data)
        if err:
            return {"ok": False, "msg": err}
        self.modified_data = data
        self._invalidate_flat()
        return {"ok": True, "msg": "JSON 已应用"}

    def open_changes_dir(self):
        """打开changes目录。"""
        try:
            os.startfile(os.path.abspath(self.lang_dir))  # type: ignore
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": f"打开目录失败: {e}"}

class CustomTranslationApi(WindowChromeBridge):

    """Custom翻译Api类。"""
    def __init__(self):
        """初始化对象状态。"""
        self.engine = TranslationEngine()

    def assets(self):
        """assets相关处理。"""
        try:
            icon_path = os.path.join(_PROJECT_ROOT, "assets", "images", "icon", "icon.png")
            with open(icon_path, "rb") as f:
                return {"bg": "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")}
        except Exception:
            return {"bg": None}

    def get_tree(self):
        """获取tree。"""
        try:
            return self.engine.get_tree()
        except Exception as e:
            return {"root": "lang", "nodes": [], "error": str(e)}

    def search_values(self, keyword):
        """搜索values。"""
        try:
            return self.engine.search_values(keyword)
        except Exception as e:
            return {"ok": False, "paths": [], "error": str(e)}

    def replace_values(self, keyword, replacement):
        """replacevalues相关处理。"""
        try:
            return self.engine.replace_values(keyword, replacement)
        except Exception as e:
            return {"ok": False, "msg": f"替换失败: {e}"}

    def replace_current_values(self, keyword, replacement):
        """replacecurrentvalues相关处理。"""
        try:
            return self.engine.replace_current_values(keyword, replacement)
        except Exception as e:
            return {"ok": False, "msg": f"替换失败: {e}"}

    def list_layers(self):
        """列表layers相关处理。"""
        try:
            return {"layers": self.engine.list_layers()}
        except Exception as e:
            return {"layers": [], "error": str(e)}

    def create_layer(self, marker):
        """创建layer。"""
        try:
            return self.engine.create_layer(marker or "")
        except Exception as e:
            return {"ok": False, "msg": f"创建失败: {e}"}

    def rename_layer(self, old_marker, new_marker):
        """renamelayer相关处理。"""
        try:
            return self.engine.rename_layer(old_marker or "", new_marker or "")
        except Exception as e:
            return {"ok": False, "msg": f"重命名失败: {e}"}

    def delete_layer(self, marker):
        """删除layer。"""
        try:
            return self.engine.delete_layer(marker or "")
        except Exception as e:
            return {"ok": False, "msg": f"删除失败: {e}"}

    def set_layer_disabled(self, marker, disabled):
        """设置layerdisabled。"""
        try:
            return self.engine.set_layer_disabled(marker or "", bool(disabled))
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_active_layer(self, marker):
        """设置activelayer。"""
        try:
            return self.engine.set_active_layer(marker or "")
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def open_file(self, relative):
        """打开文件。"""
        try:
            return self.engine.open_file(relative or "")
        except Exception as e:
            return {"ok": False, "msg": f"打开失败: {e}"}

    def get_entries(self, start, count, filters=None):
        """获取entries。"""
        try:
            return self.engine.get_entries(start or 0, count or 200, filters)
        except Exception as e:
            return {"entries": [], "total": 0, "modified_count": 0, "error": str(e)}

    def all_container_paths(self):
        """全部containerpaths相关处理。"""
        try:
            return {"paths": self.engine.all_container_paths()}
        except Exception as e:
            return {"paths": [], "error": str(e)}

    def set_value(self, path, raw):
        """设置值。"""
        try:
            return self.engine.set_value(path or "", raw)
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def remove_field(self, path):
        """移除字段。"""
        try:
            return self.engine.remove_field(path or "")
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def add_custom_key(self, path, key, value):
        """在指定字典末尾添加自定义键（仅字符串，写入当前修改记录）。"""
        try:
            return self.engine.add_custom_key(path or "", key, value)
        except Exception as e:
            return {"ok": False, "msg": f"添加自定义键失败: {e}"}

    def remove_custom_key(self, path):
        """删除自定义键；原版键会被拒绝。"""
        try:
            return self.engine.remove_custom_key(path or "")
        except Exception as e:
            return {"ok": False, "msg": f"删除自定义键失败: {e}"}

    def compute_and_save(self):
        """computeandsave相关处理。"""
        try:
            return self.engine.compute_and_save()
        except Exception as e:
            return {"ok": False, "msg": f"保存失败: {e}"}

    def save_all(self):
        """保存全部。"""
        try:
            return self.engine.save_all()
        except Exception as e:
            return {"ok": False, "msg": f"保存失败: {e}"}

    def reset_current(self):
        """重置current。"""
        try:
            return self.engine.reset_current()
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def reset_all(self):
        """重置全部。"""
        try:
            return self.engine.reset_all()
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def unsaved_count(self):
        """unsaved计数相关处理。"""
        try:
            return self.engine.unsaved_count()
        except Exception as e:
            return {"count": 0, "error": str(e)}

    def get_raw_json(self):
        """获取rawjson。"""
        try:
            return self.engine.get_raw_json()
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def apply_raw_json(self, text):
        """应用rawjson。"""
        try:
            return self.engine.apply_raw_json(text or "")
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def open_changes_dir(self):
        """打开changes目录。"""
        try:
            return self.engine.open_changes_dir()
        except Exception as e:
            return {"ok": False, "msg": str(e)}

def _center_xy(width, height):
    """内部centerxy相关处理。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        screen_w = u.GetSystemMetrics(0)
        screen_h = u.GetSystemMetrics(1)
        return max((screen_w - width) // 2, 0), max((screen_h - height) // 2, 0)
    except Exception:
        return None, None

def _error_dialog(title, text):
    """内部错误dialog相关处理。"""
    import ctypes
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        pass

def _write_error_log(exc_info):
    """内部写入错误日志。"""
    try:
        with open(os.path.join(_PROJECT_ROOT, "custom_translation_window_error.log"),
                  "a", encoding="utf-8") as f:
            f.write(exc_info)
    except Exception:
        pass

def run_custom_translation_window(debug: bool = False):
    """执行custom翻译窗口。"""
    try:
        import webview
    except BaseException as e:
        import traceback
        _write_error_log("import webview failed:\n" + traceback.format_exc())
        _error_dialog("自定义汉化", f"未安装 pywebview 依赖:\n{type(e).__name__}: {e}")
        raise SystemExit(1)

    if not os.path.exists(HTML_PATH):
        _error_dialog("自定义汉化", f"找不到页面文件:\n{HTML_PATH}")
        raise SystemExit(1)

    width, height = child_window_size(1280, 800)
    min_w, min_h = child_window_size(960, 640)
    window_kwargs = dict(
        title="自定义汉化工具",
        url=HTML_PATH,
        js_api=CustomTranslationApi(),
        width=width,
        height=height,
        min_size=(min_w, min_h),
        background_color=window_background("#060f22"),
        frameless=True,
        easy_drag=False,
        shadow=False,
        hidden=True,
    )
    x, y = _center_xy(width, height)
    if x is not None and y is not None:
        window_kwargs["x"] = x
        window_kwargs["y"] = y

    try:
        _win = webview.create_window(**window_kwargs)
        apply_window_chrome(_win, show_when_ready=True)
        webview.start(debug=debug, icon=window_icon_path())
    except BaseException as e:
        import traceback
        _write_error_log(traceback.format_exc())
        _error_dialog("自定义汉化", f"无法启动窗口:\n{type(e).__name__}: {e}")
        raise SystemExit(1)

def open_custom_translation_window(root=None):
    """打开custom翻译窗口。"""
    if getattr(sys, "frozen", False):
        cmd = [os.path.abspath(sys.executable), "--custom-translation-window"]
    else:
        script = os.path.join(_PROJECT_ROOT, "functions", "pages", "tools",
                              "custom_translation_window.py")
        if not os.path.exists(script):
            print("[CustomLocale] 找不到窗口脚本, 已跳过")
            return None
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(pythonw):
            pythonw = sys.executable
        cmd = [pythonw, script]

    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(cmd, cwd=_PROJECT_ROOT, creationflags=flags)
    except Exception as e:
        print(f"[CustomLocale] 无法启动窗口进程: {e}")
        return None
    return True

if __name__ == "__main__":
    run_custom_translation_window(debug="--debug" in sys.argv)
