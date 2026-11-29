import ast
import json
from pathlib import Path
from types import SimpleNamespace

root = Path(__file__).resolve().parents[1]
source = root / "functions/base/user_system.py"
tree = ast.parse(source.read_text(encoding="utf-8"))
wanted = {"pull_achievements_from_cloud", "push_achievements_to_cloud", "sync_achievements"}
defs = ast.Module(
    body=[node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in wanted],
    type_ignores=[],
)
calls = []

def record(name, value, result):
    calls.append((name, value))
    return result

environment = {
    "user_api": SimpleNamespace(
        me=lambda: record("me", None, {"ok": False, "error": "read failed"}),
        push_achievements=lambda ids: record("push", ids, {"ok": False, "error": "push rejected"}),
        overwrite_achievements=lambda ids, uid: record("overwrite", ids, {"ok": True}),
    ),
    "completed_achievements": lambda: ["ach_local"],
    "load_user": lambda: {"user_id": "test-user"},
    "_value": lambda data, key, default=None: data.get(key, default),
    "print": lambda *args: None,
}
exec(compile(defs, str(source), "exec"), environment)
result = environment["sync_achievements"]()
assert result["pull"] == {"ok": False, "error": "read failed"}
assert result["ok"] is False and result["push"]["skipped"]
assert calls == [("me", None)]
print(json.dumps({"calls": calls, "result": result}))

for invalid in ({}, {"achievements": None}, {"achievements": "ach_remote"}):
    environment["user_api"].me = lambda: {"ok": True, "data": invalid}
    calls.clear()
    assert not environment["sync_achievements"]()["ok"] and not calls

import threading
local = {"completed_achievements": {"value": ["ach_local"]}}
environment.update(_USER_LOCK=threading.Lock(), load_user=lambda: local,
                   _value=lambda obj, key, default: obj.get(key, {}).get("value", default),
                   _normalize=lambda obj: obj, save_user=lambda obj: None,
                   completed_achievements=lambda: local["completed_achievements"]["value"])
environment["user_api"].me = lambda: {"ok": True, "data": {"achievements": ["ach_remote"]}}
environment["user_api"].push_achievements = lambda ids: record("push", list(ids), {"ok": True})
assert environment["sync_achievements"]()["ok"] and calls == [("push", ["ach_local", "ach_remote"])]
