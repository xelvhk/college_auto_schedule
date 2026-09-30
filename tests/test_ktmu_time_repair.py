import copy
import unittest

from scripts.repair_ktmu_times import TimeRepair
from scripts.optimize_ktmu_rooms import week_one_fingerprint


def fixture():
    return {'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-09-30',
                      'activeDays': [True, True, True, True, True, True, False],
                      'periodsPerDay': 3, 'periodTimes': ['8:30–10:00', '10:10–11:40', '11:50–13:20'],
                      'dailyLoadRules': [{'course': 1, 'educationBase': '9', 'minPairs': 1, 'maxPairs': 3}]},
            'groups': [{'id': 'g', 'name': 'Group', 'students': 20, 'subgroupCount': 2}],
            'teachers': [{'id': 't', 'unavailable': ['0_0']}],
            'subjects': [{'id': 's', 'name': 'Subject'}], 'loads': [],
            'rooms': [{'id': 'r', 'name': '101', 'capacity': 30}],
            'schedule': {'instances': [{'instId': 'a', 'groupId': 'g', 'teacherId': 't',
                                      'subjectId': 's', 'format': 'inperson', 'requiredCapacity': 20,
                                      'weekPattern': 'custom', 'customWeeks': [2, 3]}],
                         'assignment': {'a': {'day': 0, 'period': 0, 'roomId': 'r'}},
                         'locked': [], 'unplaced': []}}


class TimeRepairTests(unittest.TestCase):
    def test_moves_unavailable_lesson_without_changing_weeks_or_loads(self):
        data = fixture()
        before = copy.deepcopy(data)
        result = TimeRepair(data).run(passes=1)
        self.assertEqual(len(result), 1)
        self.assertEqual(data['schedule']['assignment']['a']['day'], 0)
        self.assertIn(data['schedule']['assignment']['a']['period'], (1, 2))
        self.assertEqual(data['schedule']['instances'], before['schedule']['instances'])
        self.assertEqual(data['loads'], before['loads'])

    def test_first_week_and_locked_ids_never_move(self):
        for locked, weeks in [(True, [2, 3]), (False, [1, 2])]:
            with self.subTest(locked=locked, weeks=weeks):
                data = fixture()
                data['schedule']['locked'] = ['a'] if locked else []
                data['schedule']['instances'][0]['customWeeks'] = weeks
                before = copy.deepcopy(data)
                TimeRepair(data).run(passes=1)
                self.assertEqual(data, before)
                self.assertEqual(week_one_fingerprint(data), week_one_fingerprint(before))

    def test_unavailable_destination_is_rejected_for_any_repeated_week(self):
        data = fixture()
        data['teachers'][0].update(availabilityByParity=True,
                                   unavailableEven=['0_1'], unavailableOdd=[])
        self.assertIsNone(TimeRepair(data).candidate('a', 0, 1, 'r'))

    def test_new_singleton_day_is_not_created(self):
        data = fixture()
        data['config']['dailyLoadRules'][0]['minPairs'] = 2
        self.assertIsNone(TimeRepair(data).candidate('a', 1, 0, 'r'))

    def test_singleton_cannot_be_transferred_between_subgroups(self):
        data = fixture()
        data['config']['dailyLoadRules'][0]['minPairs'] = 2
        for iid, day, period, subgroup in [('sg1', 0, 1, 1), ('target_day', 1, 0, 0)]:
            data['schedule']['instances'].append({**data['schedule']['instances'][0],
                                                  'instId': iid, 'teacherId': iid, 'subgroup': subgroup})
            data['schedule']['assignment'][iid] = {'day': day, 'period': period, 'roomId': 'r'}
        # Before: subgroup 1 has two lessons; subgroup 2 has one. Removing
        # the whole-group lesson would merely move the singleton to subgroup 1.
        self.assertIsNone(TimeRepair(data).candidate('a', 1, 1, 'r'))

    def test_frozen_destination_and_practice_are_rejected(self):
        for key, rows in [('groupDayFreezes', [{'groupId': 'g', 'date': '2026-09-08'}]),
                          ('practices', [{'groupId': 'g', 'dateStart': '2026-09-08', 'dateEnd': '2026-09-09'}])]:
            with self.subTest(key=key):
                data = fixture()
                data[key] = rows
                self.assertIsNone(TimeRepair(data).candidate('a', 1, 0, 'r'))

    def test_room_capacity_is_not_relaxed_to_fix_availability(self):
        data = fixture()
        data['rooms'][0]['capacity'] = 10
        before = copy.deepcopy(data)
        TimeRepair(data).run(passes=1)
        self.assertEqual(data, before)

    def test_real_time_overlap_across_different_period_numbers_is_rejected(self):
        data = fixture()
        data['groups'].append({'id': 'other', 'students': 10,
                               'dayPeriodTimes': {'0': ['10:20–11:50', '12:00–13:30']}})
        data['schedule']['instances'].append({**data['schedule']['instances'][0],
                                              'instId': 'busy', 'groupId': 'other', 'teacherId': 'other'})
        data['schedule']['assignment']['busy'] = {'day': 0, 'period': 0, 'roomId': 'r'}
        self.assertIsNone(TimeRepair(data).candidate('a', 0, 1, 'r'))

    def test_first_position_of_other_subgroup_is_respected(self):
        data = fixture()
        data['schedule']['instances'][0]['subgroup'] = 1
        data['schedule']['instances'].append({**data['schedule']['instances'][0],
            'instId':'sg2', 'subgroup':2, 'teacherId':'other', 'position':'first'})
        data['schedule']['assignment']['sg2'] = {'day':1, 'period':2, 'roomId':'r'}
        self.assertIsNone(TimeRepair(data).candidate('a',1,1,'r'))

    def test_existing_half_pair_must_not_become_interior(self):
        data = fixture()
        data['schedule']['assignment']['a']['day'] = 1
        data['teachers'][0]['unavailable'] = ['1_0']
        for iid, period, half in [('half',1,True),('end',2,False)]:
            data['schedule']['instances'].append({**data['schedule']['instances'][0],
                'instId':iid, 'teacherId':iid, 'halfPair':half})
            data['schedule']['assignment'][iid] = {'day':0,'period':period,'roomId':'r'}
        self.assertIsNone(TimeRepair(data).candidate('a',0,0,'r'))

    def test_campus_mixing_is_checked_across_different_subgroups(self):
        data = fixture()
        data['schedule']['instances'][0]['subgroup'] = 1
        data['rooms'].append({'id':'external','name':'В-481','capacity':30,'isExternal':True})
        data['schedule']['instances'].append({**data['schedule']['instances'][0],
            'instId':'sg2','subgroup':2,'teacherId':'other'})
        data['schedule']['assignment']['sg2'] = {'day':1,'period':2,'roomId':'external'}
        self.assertIsNone(TimeRepair(data).candidate('a',1,1,'r'))


if __name__ == '__main__':
    unittest.main()
