import copy
import unittest

from scripts.authorize_ktmu_future_repair import release_authorized_protections
from tests.test_ktmu_time_repair import fixture


class FutureAuthorizationTests(unittest.TestCase):
    def test_only_proven_auto_lock_and_exact_freeze_are_released(self):
        data = fixture()
        data['schedule']['locked'] = ['a', 'manual', 'unknown']
        freeze = {'id': 'approved', 'groupId': 'g', 'date': '2026-09-07', 'addedLockedIds': []}
        other = {**freeze, 'id': 'keep', 'date': '2026-09-08'}
        data['groupDayFreezes'] = [freeze, other]
        before = copy.deepcopy(data)
        after, report = release_authorized_protections(data, {'manual'},
            {'a': [data['schedule']['assignment']['a']]}, freeze)
        self.assertEqual(data, before)
        self.assertEqual(after['schedule']['locked'], ['manual', 'unknown'])
        self.assertEqual(after['groupDayFreezes'], [other])
        self.assertEqual(report['released_lock_ids'], ['a'])
        self.assertEqual(after['schedule']['instances'], before['schedule']['instances'])

    def test_initial_lock_history_or_later_changed_placement_cannot_be_released(self):
        for flag in ('initial', 'week1', 'changed'):
            data = fixture()
            data['schedule']['locked'] = ['a']
            evidence = {'a': [copy.deepcopy(data['schedule']['assignment']['a'])]}
            original = {'a'} if flag == 'initial' else set()
            if flag == 'week1': data['schedule']['instances'][0]['customWeeks'] = [1, 2]
            if flag == 'changed': data['schedule']['assignment']['a']['period'] = 2
            after, report = release_authorized_protections(data, original, evidence, None)
            self.assertEqual(after, data)
            self.assertEqual(report['released_lock_ids'], [])

    def test_changed_freeze_metadata_fails_closed(self):
        data = fixture()
        expected = {'id': 'f', 'groupId': 'g', 'date': '2026-09-07', 'addedLockedIds': []}
        data['groupDayFreezes'] = [{**expected, 'addedLockedIds': ['a']}]
        with self.assertRaises(ValueError):
            release_authorized_protections(data, set(), {}, expected)
