import copy
import unittest

from scripts.run_ktmu_emergency_repair import validate_extension
from scripts.repair_ktmu_bounded import BoundedRepair
from tests.test_ktmu_bounded_repair import chain_fixture


class EmergencyValidationTests(unittest.TestCase):
    def test_accepts_full_valid_chain_with_new_assignment(self):
        before = chain_fixture()
        after = copy.deepcopy(before)
        engine = BoundedRepair(after)
        engine.commit(engine.find_patch('a'))
        result = validate_extension(before, after)
        self.assertEqual(result['added_assignments'], 1)
        self.assertEqual(result['new_actual_conflicts'], 0)

    def test_rejects_lost_assignment_changed_graph_or_fake_unplaced_list(self):
        before = chain_fixture()
        for change in ('assignment', 'weeks', 'unplaced'):
            after = copy.deepcopy(before)
            if change == 'assignment':
                del after['schedule']['assignment']['b']
            elif change == 'weeks':
                after['schedule']['instances'][0]['customWeeks'] = [2]
            else:
                after['schedule']['unplaced'] = []
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_extension(before, after)
