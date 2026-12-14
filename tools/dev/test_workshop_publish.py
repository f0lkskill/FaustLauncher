"""验证审核提交携带依赖等元数据，而不是只发基础字段。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from functions.tools import post_extension_tools as pet


class WorkshopPublishTest(unittest.TestCase):
    def test_submit_payload_keeps_requires_and_related_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'addon_info.json').write_text(json.dumps({
                'name': 'Demo', 'version': '1.2.3', 'desc': 'demo',
                'authors': {'a': 'https://example.com'},
                'requires': ['WarpHook', 'PaneLib'],
                'permanent': True,
                'provides': ['demo.ns'],
                'tags': ['工具'],
                'tags_style': {'工具': '#123456'},
            }, ensure_ascii=False), encoding='utf-8')
            captured = {}

            def submit(payload, log=None):
                captured.update(payload)
                return True, '已提交'

            with patch.object(pet, '_workshop_check', lambda log=None: (True, '')), \
                    patch.object(pet, 'upload_extension_to_lanzou',
                                 lambda *a, **k: {'dowload_url': 'url', 'icon_url': 'icon'}), \
                    patch.object(pet, '_workshop_submit', submit):
                ok, _msg = pet.publish_extension(
                    'addon', str(folder), log=lambda *a, **k: None)

            self.assertTrue(ok)
            self.assertEqual(captured['requires'], ['WarpHook', 'PaneLib'])
            self.assertTrue(captured['permanent'])
            self.assertEqual(captured['provides'], ['demo.ns'])
            self.assertEqual(captured['tags'], ['工具'])
            self.assertEqual(captured['tags_style']['工具'], '#123456')


if __name__ == '__main__':
    unittest.main()
