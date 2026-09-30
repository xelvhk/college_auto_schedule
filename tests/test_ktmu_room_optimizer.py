import copy
import unittest

from scripts.optimize_ktmu_rooms import (
    optimize_rooms, verify_room_only_change, week_one_fingerprint, physical_room_collisions,
)


def fixture():
    return {
        'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-09-30',
                   'periodTimes': ['8:30–10:00', '10:10–11:40']},
        'groups': [], 'teachers': [], 'loads': [], 'subjects': [{'id': 's'}],
        'rooms': [{'id': 'small', 'capacity': 10}, {'id': 'big', 'capacity': 30}],
        'schedule': {'locked': [], 'unplaced': [], 'instances': [], 'assignment': {}},
    }


def add(data, iid, room, need, weeks=(2,), **extra):
    data['schedule']['instances'].append({
        'instId': iid, 'groupId': iid, 'subjectId': 's', 'format': 'inperson',
        'weekPattern': 'custom', 'customWeeks': list(weeks), 'requiredCapacity': need,
        **extra,
    })
    data['schedule']['assignment'][iid] = {'day': 0, 'period': 0, 'roomId': room}


class RoomOptimizerTests(unittest.TestCase):
    def test_joint_swap_that_greedy_replacement_cannot_make(self):
        data = fixture()
        add(data, 'large_class', 'small', 25)
        add(data, 'small_class', 'big', 10)
        before = copy.deepcopy(data)
        result = optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['large_class']['roomId'], 'big')
        self.assertEqual(data['schedule']['assignment']['small_class']['roomId'], 'small')
        self.assertEqual(len(result['room_changes']), 2)
        verify_room_only_change(before, data)

    def test_week_one_id_protected_even_when_duplicate_last_record_is_later(self):
        data = fixture()
        add(data, 'shared', 'small', 25, weeks=(1,))
        add(data, 'shared', 'small', 25, weeks=(2,))
        original = copy.deepcopy(data)
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data, original)
        self.assertEqual(week_one_fingerprint(data), week_one_fingerprint(original))
        data['schedule']['assignment']['shared']['roomId'] = 'big'
        with self.assertRaises(ValueError):
            verify_room_only_change(original, data)

    def test_locked_occupant_cannot_be_displaced(self):
        data = fixture()
        add(data, 'large', 'small', 25)
        add(data, 'locked', 'big', 10)
        data['schedule']['locked'].append('locked')
        before = copy.deepcopy(data)
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data, before)

    def test_room_must_be_free_on_every_occurrence(self):
        data = fixture()
        add(data, 'large', 'small', 25, weeks=(2, 3))
        add(data, 'locked', 'big', 10, weeks=(3,))
        data['schedule']['locked'].append('locked')
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['large']['roomId'], 'small')

    def test_incompatible_dedicated_room_is_reported_not_relaxed(self):
        data = fixture()
        data['teachers'].append({'id': 't', 'dedicatedRoomId': 'small'})
        add(data, 'large', 'small', 25, teacherId='t')
        result = optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['large']['roomId'], 'small')
        self.assertEqual(result['no_compatible_room'][0]['instance'], 'large')

    def test_frozen_date_preserved(self):
        data = fixture()
        add(data, 'large', 'small', 25)
        data['groupDayFreezes'] = [{'groupId': 'large', 'date': '2026-09-07'}]
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['large']['roomId'], 'small')

    def test_practice_reserves_candidate_room(self):
        data = fixture()
        add(data, 'large', 'small', 25)
        data['practices'] = [{'roomId': 'big', 'dateStart': '2026-09-07', 'dateEnd': '2026-09-08'}]
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['large']['roomId'], 'small')

    def test_derived_group_capacity_not_weakened_by_stale_instance(self):
        data = fixture()
        data['groups'] = [{'id': 'large', 'students': 26, 'subgroupCount': 2}]
        add(data, 'large', 'small', 10)
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['large']['roomId'], 'big')

    def test_legacy_overlap_does_not_allow_new_collision(self):
        data = fixture()
        add(data, 'a', 'big', 25)
        add(data, 'b', 'big', 25)
        add(data, 'c', 'small', 25)
        data['schedule']['locked'] = ['a', 'b']
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['c']['roomId'], 'small')

    def test_validator_rejects_non_room_mutation_and_first_week_deletion(self):
        data = fixture()
        add(data, 'a', 'small', 25, weeks=(1, 2))
        before = copy.deepcopy(data)
        data['schedule']['instances'][0]['customWeeks'] = [2]
        with self.assertRaises(ValueError):
            verify_room_only_change(before, data)
        data = copy.deepcopy(before)
        data['schedule']['assignment']['a']['period'] = 1
        with self.assertRaises(ValueError):
            verify_room_only_change(before, data)

    def test_parallel_subgroups_with_one_teacher_are_not_separated(self):
        data = fixture()
        add(data, 'a', 'small', 25, subgroup=1, teacherId='t', typeId='pr')
        add(data, 'b', 'small', 25, subgroup=2, teacherId='t', typeId='pr')
        data['schedule']['instances'][1]['groupId'] = 'a'
        before = copy.deepcopy(data)
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data, before)

    def test_custom_bells_reserve_room_across_other_period_numbers(self):
        data = fixture()
        data['groups'] = [{'id': 'custom', 'students': 5,
                           'dayPeriodTimes': {'0': ['10:20–11:50', '12:00–13:30']}}]
        add(data, 'custom', 'big', 5)
        add(data, 'target', 'small', 25)
        data['schedule']['assignment']['target']['period'] = 1
        self.assertEqual(physical_room_collisions(data), set())
        optimize_rooms(data, seconds_per_slot=1)
        self.assertEqual(data['schedule']['assignment']['target']['roomId'], 'small')
        data['schedule']['assignment']['target']['roomId'] = 'big'
        self.assertEqual(len(physical_room_collisions(data)), 1)


if __name__ == '__main__':
    unittest.main()
