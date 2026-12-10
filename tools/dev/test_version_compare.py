# -*- coding: utf-8 -*-
"""版本比较回归测试：fix / hotfix 后缀必须能正确递增。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from functions.base.version_compare import is_newer_version, parse_version_key


class VersionCompareTest(unittest.TestCase):
    def test_hotfix_is_newer_than_base_fix(self):
        self.assertTrue(is_newer_version(
            'V0.9.9-release.fix.1.h1', 'V0.9.9-release.fix.1'))
        self.assertFalse(is_newer_version(
            'V0.9.9-release.fix.1', 'V0.9.9-release.fix.1.h1'))

    def test_hotfix_sequence_increases(self):
        self.assertTrue(is_newer_version(
            'V0.9.9-release.fix.1.h2', 'V0.9.9-release.fix.1.h1'))
        self.assertTrue(is_newer_version(
            'V0.9.9-release.fix.1.h10', 'V0.9.9-release.fix.1.h9'))

    def test_next_fix_is_newer_than_previous_hotfix(self):
        self.assertTrue(is_newer_version(
            'V0.9.9-release.fix.2', 'V0.9.9-release.fix.1.h1'))
        self.assertTrue(is_newer_version(
            'V0.9.9-release.fix.2.h1', 'V0.9.9-release.fix.2'))

    def test_prerelease_sequence_increases(self):
        self.assertTrue(is_newer_version('V1.0.0-pre.2', 'V1.0.0-pre.1'))
        self.assertFalse(is_newer_version('V1.0.0-pre.1', 'V1.0.0-pre.2'))
        self.assertTrue(is_newer_version('V1.0.0-pre.10', 'V1.0.0-pre.9'))
        self.assertTrue(is_newer_version('V1.0.0', 'V1.0.0-pre.9'))
        self.assertTrue(is_newer_version('V1.0.0-pre.1', 'V0.9.9-release.fix.3'))

    def test_existing_version_orders_still_work(self):
        self.assertTrue(is_newer_version('V0.9.10', 'V0.9.9'))
        self.assertTrue(is_newer_version('V1.0.0', 'V0.9.99'))
        self.assertTrue(is_newer_version('V0.9.9-release', 'V0.9.9-rc1'))
        self.assertFalse(is_newer_version('', 'V0.9.9'))

    def test_parse_key_contains_hotfix_segment(self):
        self.assertEqual(parse_version_key('V0.9.9-release.fix.1.h3'),
                         ((0, 9, 9), 2, 1, 3))
        self.assertEqual(parse_version_key('V0.9.9-release.fix.2'),
                         ((0, 9, 9), 2, 2, 0))


if __name__ == '__main__':
    unittest.main()
