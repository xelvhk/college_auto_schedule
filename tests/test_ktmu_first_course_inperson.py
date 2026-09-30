import copy
import unittest

from scripts.repair_ktmu_first_course_inperson import (
    is_future_first_course_remote,
    repair_first_course_inperson,
)
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


class FirstCourseInPersonTests(unittest.TestCase):
    def fixture(self):
        return {
            'config': {
                'semesterStart': '2026-09-01',
                'semesterEnd': '2026-09-20',
                'activeDays': [True, True, True, True, True, True],
                'periodsPerDay': 2,
                'periodTimes': ['08:00–09:30', '09:40–11:10'],
            },
            'groups': [
                {'id': 'g1', 'name': '1-ТЕСТ-1', 'curriculumSemester': 1,
                 'students': 20, 'subgroupCount': 2, 'dayOff': 6},
                {'id': 'g2', 'name': '2-ТЕСТ-1', 'curriculumSemester': 3,
                 'students': 20, 'subgroupCount': 2, 'dayOff': 6},
            ],
            'teachers': [{'id': 't1', 'name': 'Teacher'}],
            'subjects': [{'id': 's1', 'name': 'Subject'}],
            'loads': [
                {'id': 'l1', 'groupId': 'g1', 'subgroup': 0},
                {'id': 'l2', 'groupId': 'g2', 'subgroup': 0},
            ],
            'rooms': [{'id': 'r1', 'name': '101', 'capacity': 25}],
            'schedule': {
                'instances': [{
                    'instId': 'lesson__MANDO_1', 'loadId': 'l1', 'groupId': 'g1',
                    'teacherId': 't1', 'subjectId': 's1', 'subgroup': 0,
                    'format': 'remote', 'weekPattern': 'custom', 'customWeeks': [2],
                    'position': 'any', 'pairing': 'none', 'blockSize': 1,
                    'requiredCapacity': 20,
                }],
                'assignment': {
                    'lesson__MANDO_1': {'day': 0, 'period': 0, 'roomId': None},
                },
                'unplaced': [],
                'locked': [],
            },
        }

    def test_converts_safe_future_first_course_lesson_at_same_time(self):
        data = self.fixture()
        before_conflicts = actual_conflicts(TimeRepair(copy.deepcopy(data)))

        result = repair_first_course_inperson(data, limit=10)

        self.assertEqual(result['converted_count'], 1)
        new_id = 'lesson__MANDO_1__INPERSON_MANUAL'
        instance = next(row for row in data['schedule']['instances'] if row['instId'] == new_id)
        self.assertEqual(instance['format'], 'inperson')
        self.assertTrue(instance['manualSplit'])
        self.assertTrue(instance['userManualSplit'])
        self.assertEqual(instance['splitFromInstId'], 'lesson__MANDO_1')
        self.assertEqual(data['schedule']['assignment'][new_id],
                         {'day': 0, 'period': 0, 'roomId': 'r1'})
        self.assertNotIn('lesson__MANDO_1', data['schedule']['assignment'])
        self.assertIn(new_id, data['schedule']['locked'])
        self.assertEqual(actual_conflicts(TimeRepair(data)), before_conflicts)

    def test_scope_excludes_week_one_and_later_courses(self):
        data = self.fixture()
        groups = {row['id']: row for row in data['groups']}
        loads = {row['id']: row for row in data['loads']}
        instance = data['schedule']['instances'][0]
        self.assertTrue(is_future_first_course_remote(instance, groups, loads))
        self.assertFalse(is_future_first_course_remote(
            {**instance, 'customWeeks': [1, 2]}, groups, loads))
        self.assertFalse(is_future_first_course_remote(
            {**instance, 'groupId': 'g2', 'loadId': 'l2'}, groups, loads))

    def test_keeps_remote_when_no_room_has_enough_capacity(self):
        data = self.fixture()
        data['rooms'][0]['capacity'] = 10

        result = repair_first_course_inperson(data, limit=10)

        self.assertEqual(result['converted_count'], 0)
        self.assertEqual(data['schedule']['instances'][0]['format'], 'remote')
        self.assertEqual(data['schedule']['assignment']['lesson__MANDO_1']['roomId'], None)


if __name__ == '__main__':
    unittest.main()
