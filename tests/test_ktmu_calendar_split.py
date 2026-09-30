import copy
import unittest

from scripts.stabilize_ktmu_import import split_invalid_calendar_tails
from scripts.compare_ktmu_triage import event_counter
from tests.test_ktmu_time_repair import fixture


class CalendarSplitTests(unittest.TestCase):
    def test_last_partial_week_does_not_remove_valid_prior_weeks(self):
        data = fixture()
        data['config']['semesterEnd'] = '2026-09-21'
        data['schedule']['instances'][0]['customWeeks'] = [2, 3, 4]
        data['schedule']['assignment']['a']['day'] = 2
        before = copy.deepcopy(data)
        changes = split_invalid_calendar_tails(data)
        self.assertEqual(len(changes), 1)
        self.assertEqual(data['schedule']['instances'][0]['customWeeks'], [2, 3])
        tail = data['schedule']['instances'][1]
        self.assertEqual(tail['customWeeks'], [4])
        self.assertTrue(tail['manualSplit'])
        self.assertEqual(tail['splitFromInstId'], 'a')
        self.assertIn(tail['instId'], data['schedule']['unplaced'])
        self.assertNotIn(tail['instId'], data['schedule']['assignment'])
        self.assertEqual(event_counter(before), event_counter(data))

    def test_protected_or_fully_invalid_blocks_fail_without_partial_edits(self):
        for locked, weeks in [(True, [2, 3, 4]), (False, [1, 4]), (False, [4])]:
            data = fixture()
            data['config']['semesterEnd'] = '2026-09-21'
            data['schedule']['instances'][0]['customWeeks'] = weeks
            data['schedule']['assignment']['a']['day'] = 2
            data['schedule']['locked'] = ['a'] if locked else []
            before = copy.deepcopy(data)
            with self.subTest(locked=locked, weeks=weeks), self.assertRaises(ValueError):
                split_invalid_calendar_tails(data)
            self.assertEqual(data, before)
