import unittest

from scripts.analyze_ktmu_residuals import canonical_load_hours


def load(iid, group, peers=(), stream='', weeks=None, subgroup=0):
    return {'id': iid, 'groupId': group, 'subjectId': 's', 'typeId': 'lecture',
            'teacherId': 't', 'streamGroupIds': list(peers), 'streamId': stream,
            'subgroup': subgroup, 'weeklyPairs': {'2': 8} if weeks is None else weeks}


class LoadHoursTests(unittest.TestCase):
    def test_symmetric_stream_not_counted_twice_per_group(self):
        hours = canonical_load_hours([load('a', 'g1', ['g2'], 'stream'),
                                      load('b', 'g2', ['g1'], 'stream')])
        self.assertEqual(hours[('g1', 's', 'lecture')], 16)
        self.assertEqual(hours[('g2', 's', 'lecture')], 16)

    def test_stream_without_own_row_still_counts_for_participant(self):
        hours = canonical_load_hours([load('a', 'g1', ['g2'], 'stream')])
        self.assertEqual(hours[('g2', 's', 'lecture')], 16)

    def test_separate_stream_and_own_solo_load_are_additive(self):
        hours = canonical_load_hours([load('a', 'g1', ['g2'], 'stream'), load('b', 'g2')])
        self.assertEqual(hours[('g2', 's', 'lecture')], 32)

    def test_own_week_counts_override_other_stream_members(self):
        hours = canonical_load_hours([load('a', 'g1', ['g2'], 'stream', {'2': 8}),
                                      load('b', 'g2', ['g1'], 'stream', {'2': 6})])
        self.assertEqual(hours[('g1', 's', 'lecture')], 16)
        self.assertEqual(hours[('g2', 's', 'lecture')], 12)

    def test_explicit_empty_graph_does_not_inherit_other_groups_hours(self):
        hours = canonical_load_hours([load('a', 'g1', ['g2'], 'stream', {'2': 7}),
                                      load('b', 'g2', ['g1'], 'stream', {})])
        self.assertEqual(hours[('g1', 's', 'lecture')], 14)
        self.assertEqual(hours[('g2', 's', 'lecture')], 0)


if __name__ == '__main__':
    unittest.main()
