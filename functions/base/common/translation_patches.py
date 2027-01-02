"""Shared patch format for custom translation editors and game application."""


def positional_entries(changes, length):
    """Yield valid indices from a sparse array patch while ignoring other keys."""
    for key, value in changes.items():
        if key.startswith("[") and key.endswith("]") and key[1:-1].isdecimal():
            index = int(key[1:-1])
            if index < length:
                yield index, value


def apply_patch(original, changes):
    """Apply a translation patch in place."""
    if isinstance(original, dict) and isinstance(changes, dict):
        for k, v in changes.items():
            if k in original:
                if isinstance(original[k], (dict, list)) and isinstance(v, (dict, list)):
                    apply_patch(original[k], v)
                else:
                    original[k] = v
            elif isinstance(v, str):
                # 自定义键：只允许字符串，追加到字典末尾（不覆盖原版已有键）。
                original[k] = v
    elif isinstance(original, list) and isinstance(changes, dict):
        for idx, change in positional_entries(changes, len(original)):
            if change is None:
                # 旧版稠密数组常用 null 占位表示"这一行没改"；别把原文抹成 null。
                continue
            if isinstance(original[idx], (dict, list)) and isinstance(change, (dict, list)):
                apply_patch(original[idx], change)
            else:
                original[idx] = change
    elif isinstance(original, list) and isinstance(changes, list):
        id_map = {}
        for idx, item in enumerate(original):
            if isinstance(item, dict) and "id" in item:
                id_map[item["id"]] = idx
        for key, value in list(id_map.items()):
            id_map[str(key)] = value
        for idx, change in enumerate(changes):
            if change is None:
                continue
            if isinstance(change, dict) and "id" in change and "changes" in change:
                target_id = change["id"]
                change_data = change.get("changes", {})
                target_idx = id_map.get(target_id, id_map.get(str(target_id)))
                if target_idx is not None:
                    orig_item = original[target_idx]
                    if isinstance(orig_item, (dict, list)) and isinstance(change_data, (dict, list)):
                        apply_patch(orig_item, change_data)
                    else:
                        original[target_idx] = change_data
            elif idx < len(original):
                if isinstance(original[idx], (dict, list)) and isinstance(change, (dict, list)):
                    apply_patch(original[idx], change)
                else:
                    original[idx] = change

def compute_diff(original, modified, _count=None):
    """Record only changed values, using IDs or indices for array entries."""
    if isinstance(original, dict) and isinstance(modified, dict):
        changes = {}
        for k, v in modified.items():
            if k in original:
                sub, n = compute_diff(original[k], v, _count)
                if sub is not None:
                    changes[k] = sub
            else:
                changes[k] = v
                if _count is not None:
                    _count[0] += 1
        return (changes if changes else None, _count[0] if _count is not None else -1)
    elif isinstance(original, list) and isinstance(modified, list):
        has_ids = all(isinstance(it, dict) and "id" in it for it in original)
        if has_ids:
            id_to_orig = {item["id"]: item for item in original}
            changes_list = []
            for item in modified:
                if not isinstance(item, dict) or "id" not in item:
                    continue
                item_id = item["id"]
                if item_id in id_to_orig:
                    sub, n = compute_diff(id_to_orig[item_id], item, _count)
                    if sub is not None:
                        changes_list.append({"id": item_id, "changes": sub, "action": "modified"})
            return (changes_list if changes_list else None, _count[0] if _count is not None else -1)
        else:
            positions = {}
            min_len = min(len(original), len(modified))
            for i in range(min_len):
                sub, n = compute_diff(original[i], modified[i], _count)
                if sub is not None:
                    positions[f"[{i}]"] = sub
            return (positions or None, _count[0] if _count is not None else -1)
    else:
        if original != modified:
            if _count is not None:
                _count[0] += 1
            return (modified, _count[0] if _count is not None else -1)
        return (None, _count[0] if _count is not None else -1)

