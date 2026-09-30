import unittest

from scripts.repair_ktmu_remote_pending import build_parser, can_offer_remote, group_course


class RemotePolicyTests(unittest.TestCase):
    def fixture(self):
        return ({'g1': {'id': 'g1', 'curriculumSemester': 1},
                 'g2': {'id': 'g2', 'curriculumSemester': 3}},
                {'s': {'id': 's'}}, {'l1': {'id': 'l1', 'groupId': 'g1', 'subgroup': 0},
                                     'l2': {'id': 'l2', 'groupId': 'g2', 'subgroup': 0}})

    def test_course_uses_curriculum_semester(self):
        self.assertEqual(group_course({'curriculumSemester': 1}), 1)
        self.assertEqual(group_course({'curriculumSemester': 3}), 2)
        self.assertEqual(group_course({'name': '4-КДД-48'}), 4)

    def test_never_offers_remote_to_first_course_or_week_one(self):
        groups, subjects, loads = self.fixture()
        first = {'groupId': 'g1', 'loadId': 'l1', 'subjectId': 's', 'customWeeks': [2]}
        self.assertFalse(can_offer_remote(first, groups, subjects, loads))
        stream = {**first, 'groupId': 'g2', 'loadId': 'l2',
                  'streamParticipants': [{'groupId': 'g1', 'loadId': 'l1', 'subgroup': 0}]}
        self.assertFalse(can_offer_remote(stream, groups, subjects, loads))
        self.assertFalse(can_offer_remote({**first, 'groupId': 'g2', 'loadId': 'l2',
                                           'customWeeks': [1, 2]}, groups, subjects, loads))

    def test_allows_later_course_except_physical_requirements(self):
        groups, subjects, loads = self.fixture()
        inst = {'groupId': 'g2', 'loadId': 'l2', 'subjectId': 's', 'customWeeks': [2, 3]}
        self.assertTrue(can_offer_remote(inst, groups, subjects, loads))
        subjects['s']['requiresArtRoom'] = True
        self.assertFalse(can_offer_remote(inst, groups, subjects, loads))

    def test_cli_accepts_a_larger_bounded_search_budget(self):
        args = build_parser().parse_args([
            '--storage', 'storage.json', '--report', 'report.json',
            '--candidate', 'candidate.json', '--source', 'App.jsx',
            '--max-seconds', '2', '--max-nodes', '5000',
        ])
        self.assertEqual((args.max_seconds, args.max_nodes), (2.0, 5000))


if __name__ == '__main__':
    unittest.main()
