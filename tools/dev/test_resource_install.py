"""Isolate launcher installation from the GUI, network and live game."""
import ast
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[2]


def read_json(path):
    return json.loads(Path(path).read_bytes())


def launcher_api():
    methods = {
        '_cached_resource', 'prepare_reinstall', '_reinstall_local',
        '_archive_stage_name', '_extract_archive', '_find_manifest_dir',
        '_install_from_archive', '_iter_cloud_addons', '_cloud_addon_item',
        '_install_addon_sync', '_install_mod_sync', '_install_cloud_archive',
        '_install_staged_resource', '_resource_package', '_resource_download_url',
        '_copy_user_resource_files', '_merge_resource_settings', '_cache_temp_dir',
        '_cleanup_asset_info',
    }
    namespace = dict(globals())
    for file, names in (
        ('functions/extension/addon/addon_utils.py', {
            'validate_addon_dir', 'is_valid_addon_dir_name',
            '_INVALID_DIR_CHARS', '_RESERVED_DIR_NAMES',
        }),
        ('functions/pages/app/app_web.py',
         {'_normalize_requires', '_find_local_dep', '_safe_resource_dir_name'}),
    ):
        source = ROOT / file
        nodes = ast.parse(source.read_bytes()).body
        selected = [node for node in nodes if getattr(node, 'name', None) in names
                    or (isinstance(node, ast.Assign) and
                        any(isinstance(t, ast.Name) and t.id in names for t in node.targets))]
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), namespace)
    source = ROOT / 'functions/pages/app/app_web.py'
    app = next(node for node in ast.parse(source.read_bytes()).body
               if isinstance(node, ast.ClassDef) and node.name == 'AppApi')
    app.body = [node for node in app.body if getattr(node, 'name', None) in methods
                or (isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == '_resource_install_lock'
                    for target in node.targets))]
    exec(compile(ast.Module(body=[app], type_ignores=[]), str(source), 'exec'), namespace)
    return namespace['AppApi'](), namespace


class ResourceInstallTest(unittest.TestCase):
    def setUp(self):
        self.api, self.env = launcher_api()
        self.previous = os.getcwd()
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.addCleanup(os.chdir, self.previous)
        os.chdir(sandbox.name)
        self.api.core = SimpleNamespace(addon_manager=None)
        self.api._release_addon_dir = lambda *args: None
        self.api._reload_addons_async = lambda **kwargs: None
        self.api._notify_res_changed = lambda *args: None
        self.api._dl_register = self.api._dl_release = lambda gui: None
        self.api._dl_was_cancelled = lambda *args: False
        self.api.check_item_downloaded = lambda *args: {'downloaded': False}
        self.api._get_cached_list = lambda *args: []
        self.api._reload_addons_async = lambda **kwargs: self.reloads.append(kwargs)
        self.reloads = []
        self.stops = []
        self.api.core.addon_manager = SimpleNamespace(unload_addon=self.stops.append)
        self.downloads = []
        self.packages = {}
        self.env['HeadlessDownloadGUI'] = lambda *_args, **kwargs: SimpleNamespace(
            is_downloading=True, **kwargs)
        modules = {
            'functions.extension.addon.addon_utils': SimpleNamespace(
                validate_addon_dir=self.env['validate_addon_dir'],
                is_valid_addon_dir_name=self.env['is_valid_addon_dir_name']),
            'functions.extension.mod.mod_utils': SimpleNamespace(
                ModManager=lambda: SimpleNamespace(unload_mod=self.unload_mod)),
            'functions.web_update.zeroasso_download': SimpleNamespace(
                download_and_extract_mod=self.download_archive),
        }
        self.mod_unloads = []
        module_patch = patch.dict(sys.modules, modules)
        module_patch.start()
        self.addCleanup(module_patch.stop)

    def unload_mod(self, name, *, source_dir=None, run_bat=True):
        # 新版在替换前从原目录卸载；source_dir 仅保留给旧调用方。
        base = Path(source_dir) if source_dir is not None else Path('mods') / name
        self.mod_unloads.append((name, read_json(base / 'mod_info.json')))

    def download_archive(self, gui, directory, jobs):
        item, = jobs
        url = item['url']
        self.downloads.append((item['name'], url))
        self.assertNotIn(Path(directory).parent, (Path('addons').resolve(), Path('mods').resolve()))
        package = self.packages[url]
        if package is False:
            self.fixture(Path(directory) / 'partial', {'partial.dat': 'incomplete'})
            return False
        self.fixture(Path(directory) / item['name'], package)
        return True

    def fixture(self, path, files):
        directory = Path(path)
        directory.mkdir(parents=True)
        for name, content in files.items():
            member = directory / name
            member.parent.mkdir(parents=True, exist_ok=True)
            member.write_text(content, encoding='utf-8')
        return directory

    def test_cache_temp_dir_prunes_old_leftovers_only(self):
        old = Path('cache/download_tmp/.faust-download-old')
        old.mkdir(parents=True)
        stale = time.time() - 2 * 24 * 3600
        os.utime(old, (stale, stale))
        fresh = Path('cache/download_tmp/.faust-download-fresh')
        fresh.mkdir()
        self.api._cache_temp_dir('download_tmp')
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_prepare_keeps_existing_addon_and_reports_directory(self):
        prior = self.fixture('addons/LocalName', {
            'addon_info.json': '{"name":"CloudName"}', '外来外观/skin.bundle': 'look',
        })
        self.api._cloud_res_index = lambda kind: {'CloudName': {'name': 'CloudName', 'url': 'fixture'}}
        result = self.api.prepare_reinstall('addon', 'LocalName')
        self.assertTrue(result['ok'])
        self.assertTrue((prior / '外来外观/skin.bundle').exists())
        self.assertEqual(result['local_dir'], 'LocalName')

    def test_bad_local_mod_keeps_prior_files(self):
        prior = self.fixture('mods/DemoMod', {
            'mod_info.json': '{"name":"DemoMod"}', 'original.txt': 'old',
        })
        for contents in ('{', '[]'):
            with self.subTest(contents=contents), zipfile.ZipFile('demo.zip', 'w') as archive:
                archive.writestr('DemoMod/mod_info.json', contents)
            with self.subTest(contents=contents):
                self.assertFalse(self.api._install_from_archive('demo.zip', 'mod')['ok'])
                self.assertEqual((prior / 'original.txt').read_text(), 'old')

    def test_mod_with_non_list_file_names_still_installs(self):
        self.packages['ok'] = {
            'mod_info.json': '{"name":"DemoMod","file_names":"file.bundle"}',
            'original.txt': 'new',
        }
        self.assertTrue(self.api._install_mod_sync(
            'DemoMod', 'ok', [], [[{'name': 'DemoMod'}]]))

    def test_local_mod_supports_nested_files_and_installer_outputs(self):
        for name, files in (
            ('Nested', {'mod_info.json': '{"file_names":["packs/file.bundle"]}',
                        'packs/file.bundle': 'nested data'}),
            ('Generated', {'mod_info.json': '{"file_names":["generated.bundle"]}',
                           'Installer.bat': '@echo off'}),
        ):
            with self.subTest(name=name):
                with zipfile.ZipFile('demo.zip', 'w') as archive:
                    for member, content in files.items():
                        archive.writestr(f'{name}/{member}', content)
                self.assertTrue(self.api._install_from_archive('demo.zip', 'mod')['ok'])
                self.assertTrue(Path('mods', name, 'mod_info.json').is_file())

    def test_failed_cloud_archives_leave_local_resources_untouched(self):
        for kind, install in (
            ('addon', lambda url: self.api._install_addon_sync('CloudName', url, [], local_dir='Local')),
            ('mod', lambda url: self.api._install_mod_sync('CloudName', url, [], [], local_dir='Local')),
        ):
            with self.subTest(kind=kind):
                prior = self.fixture(f'{kind}s/Local', {
                    f'{kind}_info.json': '{"name":"CloudName","version":"1"}',
                    'custom.txt': 'user content',
                })
                self.packages = {'broken': False, 'malformed': {f'{kind}_info.json': '{'}}
                for url in self.packages:
                    self.assertFalse(install(url))
                    self.assertEqual((prior / 'custom.txt').read_text(), 'user content')
                    self.assertEqual(read_json(prior / f'{kind}_info.json')['version'], '1')
                self.assertEqual(sorted(path.name for path in prior.parent.iterdir()), ['Local'])
        self.assertEqual(self.stops, [])
        self.assertEqual(self.mod_unloads, [])

    def test_reinstall_keeps_user_files_but_uses_new_package_settings(self):
        addon = self.fixture('addons/Local', {
            'addon_info.json': '{"name":"CloudName","settings":{"enable":false,"custom":123}}',
            'scr.py': 'old code', '外来外观/skin.bundle': 'look',
            '外来外观/.mos-library.json': '{"id":"current"}',
            'configuration/presets.json': 'user presets',
        })
        self.api._cloud_res_index = lambda kind: {'CloudName': {'name': 'CloudName', 'url': 'ok'}}
        self.packages['ok'] = {
            'addon_info.json': '{"name":"CloudName","version":"2","settings":{"enable":true,"new":456}}',
            'scr.py': 'new code', '外来外观/.mos-library.json': '{"id":"upstream"}',
        }
        self.assertTrue(self.api._reinstall_local('addon', 'Local')['ok'])
        self.assertEqual((addon / 'scr.py').read_text(), 'new code')
        self.assertEqual((addon / '外来外观/skin.bundle').read_text(), 'look')
        self.assertEqual(read_json(addon / '外来外观/.mos-library.json')['id'], 'current')
        self.assertEqual((addon / 'configuration/presets.json').read_text(), 'user presets')
        self.assertEqual(read_json(addon / 'addon_info.json')['settings'],
                         {'enable': True, 'new': 456})
        self.assertFalse(Path('addons/CloudName').exists())
        self.assertEqual(self.stops, ['Local'])
        self.assertEqual(len(self.reloads), 1)

    def test_mod_commit_keeps_user_files_and_unloads_old_manifest(self):
        mod = self.fixture('mods/Renamed', {
            'mod_info.json': '{"name":"CloudName","file_names":["data/old.bundle"],"settings":{"enable":true}}',
            'data/old.bundle': 'old package', 'data/notes.txt': 'user notes',
        })
        self.packages['ok'] = {
            'mod_info.json': '{"name":"CloudName","file_names":["data/new.bundle"]}',
            'data/new.bundle': 'new package',
        }
        self.assertTrue(self.api._install_mod_sync('CloudName', 'ok', [], []))
        self.assertEqual(self.mod_unloads[0][0], 'Renamed')
        self.assertEqual(self.mod_unloads[0][1]['file_names'], ['data/old.bundle'])
        self.assertTrue((mod / 'data/new.bundle').is_file())
        self.assertFalse((mod / 'data/old.bundle').exists())
        self.assertEqual((mod / 'data/notes.txt').read_text(), 'user notes')
        # 新包的 mod_info.json 原样使用，不再把旧 settings 合并进来。
        self.assertNotIn('settings', read_json(mod / 'mod_info.json'))

    def test_addon_without_scr_is_installable(self):
        self.packages['ok'] = {
            'addon_info.json': '{"name":"NoScr","version":"1"}',
            'assets/data.txt': 'resource only',
        }
        self.assertTrue(self.api._install_addon_sync('NoScr', 'ok', []))
        installed = Path('addons/NoScr')
        self.assertTrue((installed / 'addon_info.json').is_file())
        self.assertTrue((installed / 'assets/data.txt').is_file())
        self.assertFalse((installed / 'scr.py').exists())

    def test_mod_install_cleans_asset_info_files(self):
        self.packages['ok'] = {
            'mod_info.json': '{"name":"Mod"}',
            'Assets/Installation/a/b/__info': 'cache',
            'Assets/Uninstallation/c/d/edit_info': 'cache',
        }
        self.assertTrue(self.api._install_mod_sync(
            'Mod', 'ok', [], [[{'name': 'Mod'}]]))
        mod = Path('mods/Mod')
        self.assertFalse((mod / 'Assets/Installation/a/b/__info').exists())
        self.assertFalse((mod / 'Assets/Uninstallation/c/d/edit_info').exists())

    def test_failed_directory_swap_restores_original(self):
        prior = self.fixture('addons/Local', {
            'addon_info.json': '{"name":"CloudName"}', 'scr.py': 'old code',
        })
        self.packages['ok'] = {'addon_info.json': '{"name":"CloudName"}', 'scr.py': 'new code'}
        replace = os.replace

        def simulate_locked_destination(source, destination):
            if Path(source).name == 'CloudName':
                raise OSError('simulated swap error')
            return replace(source, destination)

        with patch('os.replace', side_effect=simulate_locked_destination):
            self.assertFalse(self.api._install_addon_sync('CloudName', 'ok', [], local_dir='Local'))
        self.assertEqual((prior / 'scr.py').read_text(), 'old code')
        self.assertEqual(len(self.reloads), 1)
        self.assertFalse(list(Path.cwd().glob('.faust-*')))

    def test_cancellation_after_extract_and_before_commit_keeps_prior_addon(self):
        prior = self.fixture('addons/Local', {
            'addon_info.json': '{"name":"CloudName"}', 'scr.py': 'old code',
        })
        self.packages['ok'] = {'addon_info.json': '{"name":"CloudName"}', 'scr.py': 'new code'}
        self.api._release_addon_dir = lambda name: cancelled.append(name)
        cancelled = []
        self.assertFalse(self.api._install_cloud_archive(
            'addon', 'CloudName', 'ok', 'Local', None, print, cancel=lambda: bool(cancelled)))
        self.assertEqual((prior / 'scr.py').read_text(), 'old code')
        self.assertEqual(len(self.reloads), 1)
        self.assertFalse(list(Path.cwd().glob('.faust-*')))

    def test_auto_update_uses_actual_local_directory(self):
        source = ROOT / 'functions/pages/app/page_loader.py'
        nodes = ast.parse(source.read_bytes()).body
        wanted = {'is_cancel_requested', '_cloud_version_key',
                  '_loaded_plugin_dll', 'sync_cloud_resources'}
        selected = [
            node for node in nodes
            if getattr(node, 'name', None) in wanted
            or (isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in {
                    '_cloud_sync_cache', '_cloud_sync_lock', '_cancel_requested'}
                for target in node.targets))
        ]
        self.packages['ok'] = {
            'addon_info.json': '{"name":"CloudName","version":"2"}', 'scr.py': 'new code',
        }
        self.fixture('addons/Local', {'addon_info.json': '{"name":"CloudName"}', 'scr.py': 'old'})
        manager = self.api.core.addon_manager
        manager.get_all_addons = lambda: [{
            'name': 'Local', 'info': {'name': 'CloudName', 'version': '1'},
        }]
        manager.reload_addon = lambda *args: None
        modules = {
            'functions.pages.app.app_web': SimpleNamespace(
                AppApi=object, _find_local_dep=self.env['_find_local_dep'],
                notify_translate_source_changed=lambda: None),
            'functions.extension.addon.required_addons': SimpleNamespace(
                required_names=lambda: []),
            'functions.web_update.web_trigger': SimpleNamespace(
                WebTrigger=lambda: SimpleNamespace(
                    fetch_all_addon_info=lambda **_kwargs: [],
                    fetch_all_mod_info=lambda **_kwargs: [],
                    add_download_number_addon=lambda *_args: None,
                    add_download_number_mod=lambda *_args: None)),
        }
        context = dict(self.env)
        context.update(threading=threading, print=lambda *args: None)
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), context)
        context['_cloud_sync_cache'] = {
            'addon': [{'items': [{'name': 'CloudName', 'version': '2',
                                  'download_url': 'ok'}]}],
            'mod': [], 'ts': 0,
        }
        with patch.dict(sys.modules, modules):
            context['sync_cloud_resources'](
                obj=SimpleNamespace(core=self.api.core, resource_api=self.api))
        self.assertEqual((Path('addons/Local') / 'scr.py').read_text(), 'new code')
        self.assertFalse(Path('addons/CloudName').exists())

    def test_permanent_dependency_forces_cloud_refresh_and_install(self):
        source = ROOT / 'functions/pages/app/page_loader.py'
        nodes = ast.parse(source.read_bytes()).body
        wanted = {'is_cancel_requested', '_cloud_version_key',
                  '_loaded_plugin_dll', 'sync_cloud_resources'}
        selected = [
            node for node in nodes
            if getattr(node, 'name', None) in wanted
            or (isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in {
                    '_cloud_sync_cache', '_cloud_sync_lock', '_cancel_requested'}
                for target in node.targets))
        ]
        self.packages['ok'] = {
            'addon_info.json': '{"name":"WarpHook","version":"1.0.0"}',
            'scr.py': 'permanent code',
        }
        manager = self.api.core.addon_manager
        manager.get_all_addons = lambda: []
        manager.reload_addon = lambda *args: None
        fetch_calls = []

        def fetch_addons(**kwargs):
            fetch_calls.append(kwargs)
            return [{'items': [{
                'name': 'WarpHook', 'version': '1.0.0',
                'download_url': 'ok', 'permanent': True,
            }, {
                'name': 'Ordinary', 'version': '9.9.9',
                'download_url': 'missing',
            }]}]

        modules = {
            'functions.pages.app.app_web': SimpleNamespace(
                AppApi=object, _find_local_dep=self.env['_find_local_dep'],
                notify_translate_source_changed=lambda: None),
            'functions.extension.addon.required_addons': SimpleNamespace(
                required_names=lambda: []),
            'functions.web_update.web_trigger': SimpleNamespace(
                WebTrigger=lambda: SimpleNamespace(
                    fetch_all_addon_info=fetch_addons,
                    fetch_all_mod_info=lambda **_kwargs: [],
                    add_download_number_addon=lambda *_args: None,
                    add_download_number_mod=lambda *_args: None)),
        }
        context = dict(self.env)
        context.update(threading=threading, print=lambda *args: None)
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), context)
        context['_cloud_sync_cache'] = {'addon': None, 'mod': None, 'ts': 0}
        with patch.dict(sys.modules, modules):
            context['sync_cloud_resources'](
                obj=SimpleNamespace(core=self.api.core, resource_api=self.api),
                force_refresh=True, permanent_only=True)
        self.assertTrue(fetch_calls)
        self.assertTrue(fetch_calls[0].get('allow_refresh'))
        self.assertEqual((Path('addons/WarpHook') / 'scr.py').read_text(), 'permanent code')
        self.assertFalse(Path('addons/Ordinary').exists())

    def test_old_nested_mod_deployment_uses_backup_manifest(self):
        source = ROOT / 'functions/extension/mod/mod_utils.py'
        nodes = ast.parse(source.read_bytes()).body
        belongs = next(node for node in nodes if getattr(node, 'name', '') == '_target_belongs_to')
        manager = next(node for node in nodes if getattr(node, 'name', '') == 'ModManager')
        manager.body = [node for node in manager.body if getattr(node, 'name', '') == 'unload_mod']
        env = dict(os=os, read_json=read_json, STAMP_SUFFIX='.src')
        exec(compile(ast.Module(body=[belongs, manager], type_ignores=[]), str(source), 'exec'), env)
        backup = self.fixture('backup/Mod', {'mod_info.json': '{"file_names":["folder/old.bundle"]}'})
        deployed = self.fixture('deployed', {
            'Mod_folder/old.bundle': 'old', 'Mod_folder/other.bundle': 'other',
        })
        mgr = env['ModManager']()
        mgr.get_mod_directory = lambda: deployed
        self.assertEqual(mgr.unload_mod('Mod', source_dir=backup), 'Mod')
        self.assertFalse((deployed / 'Mod_folder/old.bundle').exists())
        self.assertTrue((deployed / 'Mod_folder/other.bundle').exists())

    def test_classic_download_updates_only_after_validation(self):
        source = ROOT / 'functions/pages/download/download_center.py'
        page = next(node for node in ast.parse(source.read_bytes()).body
                    if getattr(node, 'name', '') == 'DownloadCenterPage')
        page.body = [node for node in page.body if getattr(node, 'name', '') == '_download_resource']
        context = dict(threading=threading)
        exec(compile(ast.Module(body=[page], type_ignores=[]), str(source), 'exec'), context)
        widget = context['DownloadCenterPage']()
        widget.root = SimpleNamespace(core=self.api.core, root=None)
        widget.addon_data = []
        outcomes = []

        def show_dialog(_parent, *, auto_start, download_func):
            outcomes.append(download_func(SimpleNamespace(is_downloading=True), ''))

        # 缺 scr.py 现在允许安装；用损坏的 addon_info.json 验证安装前仍会拒绝。
        self.packages['bad'] = {'addon_info.json': '{bad json'}
        prior = self.fixture('addons/Renamed', {
            'addon_info.json': '{"name":"CloudName"}', 'scr.py': 'old code',
        })
        class AppApi:
            _resource_download_url = staticmethod(self.api._resource_download_url)

            def __new__(_cls, *_args, **_kwargs):
                return self.api

        modules = {
            'functions.pages.app.app_web': SimpleNamespace(AppApi=AppApi),
            'functions.web_update.zeroasso_download': SimpleNamespace(
                DownloadGUI=show_dialog, download_and_extract_mod=self.download_archive),
        }
        with patch.dict(sys.modules, modules):
            widget._download_resource('addon', {'name': 'CloudName', 'url': 'bad'}, False)
        self.assertEqual(outcomes, [False])
        self.assertEqual((prior / 'scr.py').read_text(), 'old code')

    def test_supported_dependency_url_aliases_install_before_parent(self):
        for key in ('dowload_url', 'download_url', 'url'):
            with self.subTest(key=key):
                name = f'Lib-{key}'
                pages = [{'items': [{'name': name, key: 'lib'}]}]
                self.packages = {
                    'lib': {'addon_info.json': json.dumps({'name': name}), 'scr.py': 'library'},
                    'main': {'mod_info.json': '{"name":"Mod"}'},
                }
                mod_pages = [[{'name': 'Mod', 'requires': [name]}]]
                self.assertTrue(self.api._install_mod_sync('Mod', 'main', pages, mod_pages))
                self.assertEqual(self.downloads[-2:], [(name, 'lib'), ('Mod', 'main')])


class WorkflowInfoTest(unittest.TestCase):
    def test_save_info_preserves_dependency_declaration(self):
        workflow_dir = str(ROOT / 'tools/workflow')
        sys.path.insert(0, workflow_dir)
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        self.addCleanup(sys.path.remove, workflow_dir)
        import core
        import package_publish

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / 'Demo'
            pkg.mkdir()
            (pkg / 'icon.png').write_bytes(b'\x89PNG\r\n\x1a\n')
            info_file = pkg / 'mod_info.json'
            info_file.write_text(json.dumps({
                'name': 'Demo', 'desc': 'old', 'version': '0.0.1', 'authors': {},
                'settings': {'enable': True}, 'requires': ['WarpHook', 'PaneLib'],
                'tags': ['test'], 'single_file': True, 'file_names': [],
            }, ensure_ascii=False), encoding='utf-8')
            with patch.object(core, 'package_dir', lambda name: pkg), \
                    patch.object(core, 'package_kind', lambda name: 'mod'), \
                    patch.object(core, 'package_info',
                                 lambda name: ('mod', read_json(info_file))):
                result = package_publish.save_info('Demo', {
                    'name': 'Demo', 'desc': 'new', 'version': '0.0.2', 'authors': {},
                })
            self.assertTrue(result['ok'])
            saved = read_json(info_file)
            self.assertEqual(saved['requires'], ['WarpHook', 'PaneLib'])
            self.assertEqual(saved['tags'], ['test'])
            self.assertEqual(saved['version'], '0.0.2')

    def test_workflow_cleans_asset_info_before_packaging(self):
        workflow_dir = str(ROOT / 'tools/workflow')
        sys.path.insert(0, workflow_dir)
        self.addCleanup(sys.path.remove, workflow_dir)
        import core

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / 'Demo'
            cache = pkg / 'Assets' / 'Installation' / 'a' / 'b'
            cache.mkdir(parents=True)
            (cache / '__info').write_text('cache', encoding='utf-8')
            (cache / 'keep.txt').write_text('keep', encoding='utf-8')
            self.assertEqual(core.clean_asset_info_files(pkg), 1)
            self.assertFalse((cache / '__info').exists())
            self.assertTrue((cache / 'keep.txt').exists())


if __name__ == '__main__':
    unittest.main()
