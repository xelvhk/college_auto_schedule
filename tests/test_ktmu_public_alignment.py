import copy
import unittest

from scripts.align_ktmu_public import align_public
from scripts.optimize_ktmu_rooms import week_one_fingerprint


def lesson(iid, weeks, load='l'):
    return {'instId': iid, 'customWeeks': weeks, 'weekPattern': 'custom',
            'loadId': load, 'groupId': 'g', 'subjectId': 's', 'teacherId': 't',
            'typeId': 'pr', 'subgroup': 0, 'format': 'inperson'}


def fixture():
    d = {'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-12-21'},
         'groups': [{'id': 'g'}], 'teachers': [{'id': 't'}], 'subjects': [{'id': 's'}],
         'lessonTypes': [{'id': 'pr'}], 'practices': [], 'rooms': [{'id': 'r'}],
         'loads': [{'id': 'l', 'groupId': 'g', 'subjectId': 's', 'teacherId': 't',
                    'typeId': 'pr', 'weeklyPairs': {'1': 1, '2': 1}}],
         'schedule': {'instances': [lesson('a', [1]), lesson('a', [2])],
                      'assignment': {'a': {'day': 1, 'period': 0, 'roomId': 'r'}},
                      'locked': ['a'], 'unplaced': []}, 'substitutions': [], 'graphState': {}}
    public = copy.deepcopy(d)
    public['schedule']['instances'] = [lesson('a', [1])]
    public['schedule']['assignment']['a']['period'] = 2
    return d, {'data': public, 'publicationStatus': 'published', 'publishedAt': '2026-09-04T07:48:11.405Z'}


class PublicAlignmentTests(unittest.TestCase):
    def test_public_week_replaces_old_week_without_moving_shared_future(self):
        data, public = fixture()
        result = align_public(data, public, [])
        self.assertEqual(week_one_fingerprint(data), week_one_fingerprint(public['data']))
        future = [i for i in data['schedule']['instances'] if 2 in i['customWeeks']][0]
        self.assertNotEqual(future['instId'], 'a')
        self.assertEqual(data['schedule']['assignment'][future['instId']]['period'], 0)
        self.assertIn(future['instId'], data['schedule']['locked'])
        self.assertEqual(len(result['renamed_future_ids']), 1)

    def test_new_graph_weeks_are_unplaced_not_inherited_blindly(self):
        data, public = fixture()
        public['data']['loads'][0]['weeklyPairs']['3'] = 1
        align_public(data, public, [lesson('generated', [1, 2, 3])])
        future = [i for i in data['schedule']['instances'] if 1 not in i['customWeeks']]
        assigned = [i for i in future if i['instId'] in data['schedule']['assignment']]
        unplaced = [i for i in future if i['instId'] in data['schedule']['unplaced']]
        self.assertEqual([i['customWeeks'] for i in assigned], [[2]])
        self.assertEqual([i['customWeeks'] for i in unplaced], [[3]])
        self.assertEqual(week_one_fingerprint(data), week_one_fingerprint(public['data']))

    def test_removed_graph_week_does_not_survive_as_phantom_assignment(self):
        data, public = fixture()
        public['data']['loads'][0]['weeklyPairs'] = {'1': 1, '3': 1}
        align_public(data, public, [lesson('generated', [1, 3])])
        self.assertFalse(any(2 in i['customWeeks'] for i in data['schedule']['instances']))
        self.assertEqual(len(data['schedule']['assignment']), 1)

    def test_unexpected_reference_change_fails_closed(self):
        data, public = fixture()
        public['data']['config']['semesterEnd'] = '2027-01-01'
        before = copy.deepcopy(data)
        with self.assertRaises(ValueError):
            align_public(data, public, [])
        self.assertEqual(data, before)


if __name__ == '__main__':
    unittest.main()
