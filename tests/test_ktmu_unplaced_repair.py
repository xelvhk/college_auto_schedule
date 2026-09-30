import copy
import unittest

from scripts.repair_ktmu_unplaced import repair_future_unplaced
from tests.test_ktmu_bounded_repair import chain_fixture


class FutureUnplacedRepairTests(unittest.TestCase):
    def test_places_a_future_target_with_an_atomic_two_move_chain(self):
        data = chain_fixture()

        result = repair_future_unplaced(
            data, limit=1, max_depth=2, max_seconds=5,
            per_search_seconds=1, max_nodes=1000,
        )

        self.assertEqual(result['placed_targets'], ['a'])
        self.assertNotIn('a', data['schedule']['unplaced'])
        self.assertEqual(set(result['changed_ids']), {'a', 'b', 'c'})
        self.assertTrue(set(result['changed_ids']) <= set(data['schedule']['locked']))

    def test_never_places_or_mutates_a_template_touching_week_one(self):
        data = chain_fixture()
        data['schedule']['instances'][0]['customWeeks'] = [1, 2]
        before = copy.deepcopy(data)

        result = repair_future_unplaced(data, limit=1, max_seconds=1)

        self.assertEqual(result['placed_targets'], [])
        self.assertEqual(data, before)

    def test_zero_limit_is_rejected_without_mutation(self):
        data = chain_fixture()
        before = copy.deepcopy(data)

        with self.assertRaises(ValueError):
            repair_future_unplaced(data, limit=0)

        self.assertEqual(data, before)


if __name__ == '__main__':
    unittest.main()
