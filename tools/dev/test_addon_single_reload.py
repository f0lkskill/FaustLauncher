"""验证单插件重载只影响目标插件及其依赖者。"""
from pathlib import Path
import json
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from functions.extension.addon.addon_utils import AddonManager


class SingleAddonReloadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addons = self.root / 'addons'
        self.addons.mkdir()
        self.log = self.root / 'events.log'
        # A <- C 表示 C 依赖 A；B、D 与它们无关。
        self._make_addon('A', provides='a_ns')
        self._make_addon('B', provides='b_ns')
        self._make_addon('C', requires='A')
        self._make_addon('D')
        self.manager = AddonManager()
        self.manager.addons_dir = str(self.addons)
        self.manager.scan_addons()

    def tearDown(self):
        self._tmp.cleanup()

    def _make_addon(self, name, requires=None, provides=None):
        folder = self.addons / name
        folder.mkdir()
        info = {'name': name, 'settings': {'enable': True}}
        if requires:
            info['requires'] = [requires]
        (folder / 'addon_info.json').write_text(
            json.dumps(info, ensure_ascii=False), encoding='utf-8')
        lines = [
            'import io',
            f'LOG = {str(self.log)!r}',
            f'NAME = {name!r}',
            'def _log(event):',
            "    with io.open(LOG, 'a', encoding='utf-8') as f:",
            "        f.write(event + ':' + NAME + '\\n')",
            '_log("load")',
            'MANAGER = ADDON_ARG["AddonManager"]  # noqa: F821',
            'MANAGER.menu_items.append("menu-" + NAME)',
        ]
        if provides:
            lines += [
                'NS = ADDON_ARG["Namespaces"]  # noqa: F821',
                f'NS.provide({provides!r}, fn=lambda: NAME)',
            ]
        lines += [
            'def on_unload():',
            '    _log("unload")',
        ]
        (folder / 'scr.py').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def _load_all(self):
        order, skipped = self.manager.resolve_load_order()
        self.assertEqual(skipped, {})
        for name in order:
            self.assertTrue(self.manager.run_addon(name, {}))

    def _events(self):
        if not self.log.exists():
            return []
        return self.log.read_text(encoding='utf-8').splitlines()

    def _reset(self):
        self.log.write_text('', encoding='utf-8')

    def test_reload_only_plugin_itself(self):
        self._load_all()
        self._reset()
        self.assertTrue(self.manager.reload_addon('B'))
        self.assertEqual(self._events(), ['unload:B', 'load:B'])

    def test_reload_includes_dependents(self):
        self._load_all()
        self._reset()
        self.assertTrue(self.manager.reload_addon('A'))
        self.assertEqual(
            self._events(), ['unload:C', 'unload:A', 'load:A', 'load:C'])

    def test_extra_files_are_copied_into_game_language_dir(self):
        game = self.root / 'game'
        target = game / 'LimbusCompany_Data' / 'lang' / 'LLC_zh-CN'
        target.mkdir(parents=True)
        source = self.addons / 'A' / 'extra_files'
        source.mkdir()
        (source / 'addon_text.json').write_text('{"demo": 1}', encoding='utf-8')
        settings = SimpleNamespace(get_setting=lambda key: str(game))
        with patch('functions.base.config.settings_manager.get_settings_manager',
                   return_value=settings), \
                patch('functions.extension.mod.mod_utils._translation_dir_name',
                      return_value='LLC_zh-CN'):
            self.manager.copy_all_extra_files()
        self.assertEqual((target / 'addon_text.json').read_text(encoding='utf-8'),
                         '{"demo": 1}')

    def test_disabled_dependency_skips_enabled_dependent(self):
        info_path = self.addons / 'A' / 'addon_info.json'
        info = json.loads(info_path.read_text(encoding='utf-8'))
        info['settings']['enable'] = False
        info_path.write_text(json.dumps(info), encoding='utf-8')
        order, _ = self.manager.resolve_load_order()
        for name in order:
            self.manager.run_addon(name, {})
        self.assertNotIn('A', self.manager.loaded_modules)
        self.assertNotIn('C', self.manager.loaded_modules)
        self.assertIn('依赖未载入', self.manager.dep_skipped.get('C', ''))

    def test_unload_purges_plugin_modules_and_sys_path(self):
        module_path = self.addons / 'A' / 'temp_addon_module.py'
        module_path.write_text('VALUE = 1\n', encoding='utf-8')
        module = type(sys)('temp_addon_module')
        module.__file__ = str(module_path)
        sys.modules['temp_addon_module'] = module
        sys.path.append(str(self.addons / 'A'))
        self.manager.unload_addon('A')
        self.assertNotIn('temp_addon_module', sys.modules)
        self.assertNotIn(str(self.addons / 'A'), sys.path)

    def test_failed_load_rolls_back_registered_side_effects(self):
        folder = self.addons / 'Broken'
        folder.mkdir()
        (folder / 'addon_info.json').write_text(
            json.dumps({'name': 'Broken', 'settings': {'enable': True}}),
            encoding='utf-8')
        script = "\n".join([
            'MANAGER = ADDON_ARG["AddonManager"]  # noqa: F821',
            'MANAGER.menu_items.append("menu-Broken")',
            'MANAGER.gamestart_funcs.append(lambda: None)',
            'raise RuntimeError("boom")',
        ])
        (folder / 'scr.py').write_text(script, encoding='utf-8')
        self.manager.scan_addons()
        self._reset()
        self.assertFalse(self.manager.run_addon('Broken', {}))
        self.assertNotIn('Broken', self.manager.loaded_modules)
        self.assertNotIn('menu-Broken', self.manager.menu_items)
        self.assertIn('载入失败', self.manager.dep_skipped.get('Broken', ''))

    def test_delete_addon_only_unloads_target(self):
        self._load_all()
        self._reset()
        self.assertTrue(self.manager.delete_addon('A'))
        self.assertEqual(self._events(), ['unload:A'])
        self.assertFalse((self.addons / 'A').exists())
        self.assertNotIn('A', self.manager.loaded_modules)
        self.assertFalse(self.manager.namespaces.has('a_ns'))
        for name in ('B', 'C', 'D'):
            self.assertIn(name, self.manager.loaded_modules)

    def test_disable_removes_own_side_effects_and_keeps_others(self):
        self._load_all()
        self.assertTrue(self.manager.namespaces.has('a_ns'))
        self.assertTrue(self.manager.namespaces.has('b_ns'))
        info_path = self.addons / 'B' / 'addon_info.json'
        info = json.loads(info_path.read_text(encoding='utf-8'))
        info['settings']['enable'] = False
        info_path.write_text(json.dumps(info), encoding='utf-8')
        self._reset()

        self.assertTrue(self.manager.reload_addon('B'))

        self.assertEqual(self._events(), ['unload:B'])
        self.assertFalse(self.manager.namespaces.has('b_ns'))
        self.assertTrue(self.manager.namespaces.has('a_ns'))
        self.assertNotIn('menu-B', self.manager.menu_items)
        self.assertIn('menu-A', self.manager.menu_items)
        self.assertNotIn('B', self.manager.loaded_modules)


if __name__ == '__main__':
    unittest.main()
