"""Isolate the launcher worker scheduling and game handoff from real processes."""
import ast
import os
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]

def load_method(path, name, scope):
    tree = ast.parse((root / path).read_text(encoding="utf-8-sig"))
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), scope)
    return scope[name]

gap, resume, second = threading.Event(), threading.Event(), threading.Event()
class ScheduledLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.sections = 0
    def __enter__(self):
        self.lock.acquire()
    def __exit__(self, *args):
        if threading.current_thread().name == "faust-addon-reload":
            self.sections += 1
            pause = self.sections == 2
        else:
            pause = False
        self.lock.release()
        if pause:
            gap.set()
            assert resume.wait(5)

calls = []
def reload_once():
    calls.append(True)
    if len(calls) == 2:
        second.set()

state = dict(running=False, pending=False, notify=False)
api = SimpleNamespace(core=SimpleNamespace(_on_reload_addons=reload_once))
reload = load_method("functions/pages/app/app_web.py", "_reload_addons_async",
                     dict(threading=threading, _ADDON_RELOAD_LOCK=ScheduledLock(), _ADDON_RELOAD_STATE=state))
reload(api, False)
assert gap.wait(5)
try:
    reload(api, False)
finally:
    resume.set()
assert second.wait(5) and len(calls) == 2

with tempfile.TemporaryDirectory() as folder:
    def unexpected_sleep(_):
        raise AssertionError("Handoff host waited for an already exited game")
    watch = load_method("functions/extension/addon/addon_host.py", "_watch",
                        dict(os=os, sys=sys, _game_pids=lambda: [], _stop_file=lambda: os.path.join(folder, 'stop'),
                             time=SimpleNamespace(time=lambda: 0, sleep=unexpected_sleep), _POLL_SECONDS=2, _IDLE_LIMIT=1800))
    with patch.object(sys, "argv", ["launcher", "--addon-host", "--game-handoff"]):
        watch(None)
print("Passed concurrent reload and vanished-game handoff")
