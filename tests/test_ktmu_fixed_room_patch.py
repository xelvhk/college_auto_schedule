import copy
import unittest

from scripts.repair_ktmu_stand_rooms import fixed_room_patch


class FixedRoomPatchTests(unittest.TestCase):
    def fixture(self):
        data = {'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-09-13',
                          'periodTimes': ['08:00–09:30'], 'periodsPerDay': 1},
                'groups': [{'id': 'a', 'students': 20}, {'id': 'b', 'students': 10}],
                'teachers': [{'id': 'ta'}, {'id': 'tb'}],
                'subjects': [{'id': 's', 'requiresArtRoom': True}],
                'loads': [{'id': g, 'groupId': g, 'subgroup': 0} for g in ['a', 'b']],
                'rooms': [{'id': 'small', 'name': 'Small', 'capacity': 10, 'isArtRoom': True},
                          {'id': 'large', 'name': 'Large', 'capacity': 20, 'isArtRoom': True}],
                'schedule': {'instances': [
                    {'instId': g, 'loadId': g, 'groupId': g, 'teacherId': 't'+g, 'subjectId': 's',
                     'format': 'inperson', 'weekPattern': 'custom', 'customWeeks': [2],
                     'requiredCapacity': size} for g, size in [('a', 20), ('b', 10)]],
                    'assignment': {'a': {'day': 0, 'period': 0, 'roomId': 'small'},
                                   'b': {'day': 0, 'period': 0, 'roomId': 'large'}},
                    'unplaced': [], 'locked': []}}
        return data

    def test_moves_blocker_to_freed_room_without_changing_time_or_input(self):
        data = self.fixture()
        before = copy.deepcopy(data)
        patch = fixed_room_patch(data, {'a': 'large'})
        self.assertEqual(patch, {'a': {'day': 0, 'period': 0, 'roomId': 'large'},
                                 'b': {'day': 0, 'period': 0, 'roomId': 'small'}})
        self.assertEqual(data, before)

    def test_refuses_first_week_and_protected_blockers(self):
        data = self.fixture()
        data['schedule']['instances'][0]['customWeeks'] = [1, 2]
        with self.assertRaisesRegex(ValueError, 'Protected'):
            fixed_room_patch(data, {'a': 'large'})
        data = self.fixture()
        data['schedule']['locked'] = ['b']
        with self.assertRaisesRegex(ValueError, 'Protected'):
            fixed_room_patch(data, {'a': 'large'})

    def test_refuses_frozen_group_or_date_and_reserved_room(self):
        for field, entry in [('groupScheduleFreezes', {'groupId': 'a'}),
                             ('groupDayFreezes', {'groupId': 'a', 'date': '2026-09-07'})]:
            data = self.fixture()
            data[field] = [entry]
            with self.assertRaisesRegex(ValueError, 'Frozen'):
                fixed_room_patch(data, {'a': 'large'})
        data = self.fixture()
        data['practices'] = [{'roomId': 'large', 'dateStart': '2026-09-07', 'dateEnd': '2026-09-07'}]
        with self.assertRaisesRegex(ValueError, 'No fixed-time room domain'):
            fixed_room_patch(data, {'a': 'large'})

    def test_two_hop_exchange_keeps_all_weeks(self):
        data = self.fixture()
        data['config']['semesterEnd'] = '2026-09-20'
        data['groups'][1]['students'] = 16
        data['schedule']['instances'][1].update(requiredCapacity=16, customWeeks=[2, 3])
        data['rooms'][0]['capacity'] = 17
        data['rooms'].append({'id': 'tiny', 'capacity': 12, 'isArtRoom': True})
        data['groups'].append({'id': 'c', 'students': 12})
        data['teachers'].append({'id': 'tc'})
        data['loads'].append({'id': 'c', 'groupId': 'c', 'subgroup': 0})
        data['schedule']['instances'].append({**data['schedule']['instances'][0],
            'instId': 'c', 'groupId': 'c', 'loadId': 'c', 'teacherId': 'tc',
            'requiredCapacity': 12, 'customWeeks': [3]})
        data['schedule']['assignment']['c'] = {'day': 0, 'period': 0, 'roomId': 'small'}
        before = copy.deepcopy(data)
        patch = fixed_room_patch(data, {'a': 'large', 'b': 'small'})
        self.assertEqual(patch['a']['roomId'], 'large')
        self.assertEqual(patch['b']['roomId'], 'small')
        self.assertIn(patch['c']['roomId'], ['large', 'tiny'])
        self.assertEqual(data, before)


if __name__ == '__main__':
    unittest.main()
