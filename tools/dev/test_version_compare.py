# -*- coding: utf-8 -*-
"""版本比较回归测试：主版本、预发布、fix / hotfix 后缀必须正确排序。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from functions.base.config.version_compare import (
    is_newer_version, lookup_version_entry, parse_version_key,
)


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

    def test_prerelease_number_beats_fix_on_older_prerelease(self):
        current = 'V1.0.0-pre.3.fix.2'
        self.assertTrue(is_newer_version('V1.0.0-pre.4', current))
        self.assertTrue(is_newer_version('V1.0.0-pre.4.fix.1', current))
        self.assertFalse(is_newer_version('V1.0.0-pre.3.fix.2', current))

    def test_release_is_newer_than_prerelease_fix(self):
        current = 'V1.0.0-pre.3.fix.2'
        self.assertTrue(is_newer_version('V1.0.0-release', current))
        self.assertTrue(is_newer_version('V1.0.0-release.fix.1', current))
        self.assertTrue(is_newer_version('V1.0.0', current))

    def test_prerelease_names_are_ordered(self):
        self.assertTrue(is_newer_version('V1.0.0-beta', 'V1.0.0-alpha'))
        self.assertTrue(is_newer_version('V1.0.0-rc.1', 'V1.0.0-beta.9'))
        self.assertTrue(is_newer_version('V1.0.0-test.2', 'V1.0.0-dev.99'))

    def test_existing_version_orders_still_work(self):
        self.assertTrue(is_newer_version('V0.9.10', 'V0.9.9'))
        self.assertTrue(is_newer_version('V1.0.0', 'V0.9.99'))
        self.assertTrue(is_newer_version('V0.9.9-release', 'V0.9.9-rc1'))
        self.assertFalse(is_newer_version('', 'V0.9.9'))

    def test_parse_key_contains_all_segments(self):
        self.assertEqual(parse_version_key('V0.9.9-release.fix.1.h3'),
                         ((0, 9, 9), 6, 0, 1, 3))
        self.assertEqual(parse_version_key('V0.9.9-release.fix.2'),
                         ((0, 9, 9), 6, 0, 2, 0))
        self.assertEqual(parse_version_key('V1.0.0-pre.3.fix.2'),
                         ((1, 0, 0), 5, 3, 2, 0))

    def test_release_1_0_1_triggers_update_from_current(self):
        self.assertTrue(is_newer_version('1.0.1-release', 'V1.0.0-pre.3.fix.2'))
        self.assertTrue(is_newer_version('V1.0.1-release', 'V1.0.0-pre.3.fix.2'))

    def test_lookup_version_entry_accepts_v_prefix_mismatch(self):
        versions = {
            'V1.0.0-pre.3.fix.2': {'url': 'https://old'},
            'V1.0.1-release': {'url': 'https://new'},
        }
        entry = lookup_version_entry(versions, '1.0.1-release')
        self.assertEqual(entry.get('url'), 'https://new')
        entry = lookup_version_entry(versions, 'V1.0.1-release')
        self.assertEqual(entry.get('url'), 'https://new')
        versions2 = {'1.0.1-release': {'url': 'https://new2'}}
        self.assertEqual(
            lookup_version_entry(versions2, 'V1.0.1-release').get('url'),
            'https://new2')
        self.assertEqual(lookup_version_entry(versions, '9.9.9-release'), {})
        self.assertEqual(lookup_version_entry(None, '1.0.1-release'), {})


if __name__ == '__main__':
    unittest.main()
