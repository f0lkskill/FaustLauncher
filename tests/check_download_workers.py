"""Exercise resource-download workers without network or an installed launcher."""
import ast
import threading
from pathlib import Path
from queue import Queue

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'functions/pages/app/app_web.py'
METHODS = {
    '_dl_register', '_dl_release', '_dl_was_cancelled', 'cancel_download',
    '_queue_resource_download', 'download_addon', 'download_mod', '_skin_pusher',
}
api_node = next(node for node in ast.parse(SOURCE.read_text(encoding='utf-8')).body
                if isinstance(node, ast.ClassDef) and node.name == 'AppApi')
scope = {'threading': threading}
nodes = [node for node in api_node.body if getattr(node, 'name', '') in METHODS]
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), 'exec'), scope)


class WorkerApi(type('WorkerMethods', (), {name: scope[name] for name in METHODS})):
    def __init__(self):
        self._dl_lock = threading.Lock()
        self._dl_guis = {}
        self._dl_cancelled = set()
        self.addon_started = threading.Event()
        self.mod_started = threading.Event()
        self.resume = threading.Event()
        self.installed = []
        self.events = Queue()

    def _get_cached_list(self, kind):
        return [kind]

    def _install_addon_sync(self, name, url, pages, *, local_dir, download_task, log):
        class Gui:
            is_downloading = True

        gui = Gui()
        gui.download_task = download_task
        self._dl_register(gui)
        self.addon_started.set()
        try:
            assert self.resume.wait(5)
            if not gui.is_downloading:
                return False
            if url == 'broken':
                log('archive extraction failed')
                return False
            self.installed.append((local_dir, download_task))
            return True
        finally:
            self._dl_release(gui)

    def _install_mod_sync(self, name, url, addons, mods, *, local_dir, download_task, log):
        assert addons == ['addon'] and mods == ['mod']
        self._push_event('progress', dict(download_id=download_task[2], percent=100))
        self.mod_started.set()
        assert self.resume.wait(5)
        assert not self._dl_was_cancelled(download_task)
        self.installed.append((local_dir, download_task))
        return True

    def _notify_res_changed(self, kind):
        assert any(task[0] == kind for _, task in self.installed)

    def _push_event(self, event, data):
        self.events.put((event, data))


api = WorkerApi()
assert api.download_addon('Shared', 'fixture', 'addon-dir', '1')
assert api.download_mod('Shared', 'fixture', 'mod-dir', '2')
assert api.addon_started.wait(5) and api.mod_started.wait(5)
assert api.events.get(timeout=5) == ('progress', {'download_id': '2', 'percent': 100})
assert api.events.empty() and not api.installed
assert not api.download_addon('Shared', 'fixture', None, '3')
assert api.cancel_download('addon', 'Shared', '1')
api.resume.set()
terminal = dict(api.events.get(timeout=5) for _ in range(2))
assert set(terminal) == {'cancelled', 'completed'}, terminal
assert terminal['cancelled']['download_id'] == '1'
assert terminal['completed']['download_id'] == '2'
assert api.installed == [('mod-dir', ('mod', 'Shared', '2'))]
assert not api.cancel_download('addon', 'Shared', '1')
assert api.download_addon('Shared', 'broken', 'addon-dir', '4')
event, data = api.events.get(timeout=5)
assert (event, data['download_id'], data['text']) == ('failed', '4', 'archive extraction failed')
assert api.download_addon('Shared', 'fixture', 'addon-dir', '5')
event, data = api.events.get(timeout=5)
assert (event, data['download_id']) == ('completed', '5')
assert api.installed[-1] == ('addon-dir', ('addon', 'Shared', '5'))

# Cancellation is recorded before a byte is downloaded and observed on registration.
api = WorkerApi()
catalog_requested = threading.Event()

def blocked_catalog(kind):
    catalog_requested.set()
    assert api.resume.wait(5)
    return [kind]

api._get_cached_list = blocked_catalog
assert api.download_addon('Shared', 'fixture', None, '6')
assert catalog_requested.wait(5)
assert api.cancel_download('addon', 'Shared', '6')
api.resume.set()
assert api.events.get(timeout=5)[0] == 'cancelled'
assert not api.installed

skin_progress = api._skin_pusher('skin-key', '7')
skin_progress({'event': 'progress', 'task': 'Shared', 'percent': 100})
assert api.events.get(timeout=5) == ('progress', {
    'event': 'progress', 'task': 'Shared', 'percent': 100,
    'download_kind': 'skin', 'skin_id': 'skin-key', 'download_id': '7',
})
print('Download workers and skin progress routing passed')
