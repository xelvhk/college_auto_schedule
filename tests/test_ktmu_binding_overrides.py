import copy
import unittest

from scripts.optimize_ktmu_rooms import optimize_rooms, week_one_fingerprint
from scripts.repair_ktmu_times import TimeRepair
from tests.test_ktmu_room_optimizer import fixture, add
from tests.test_ktmu_time_repair import fixture as time_fixture


class BindingOverrideTests(unittest.TestCase):
    def test_approved_binding_exception_changes_only_future_assignment(self):
        data = fixture()
        data['teachers'] = [{'id': 't', 'dedicatedRoomId': 'small'}]
        data['loads'] = [{'id': 'load', 'groupId': 'future', 'allowedRoomIds': ['small']}]
        add(data, 'week1', 'small', 25, weeks=(1,), teacherId='t')
        add(data, 'future', 'small', 25, teacherId='t', loadId='load',
            dedicatedRoomId='small', allowedRoomIds=['small'])
        before = copy.deepcopy(data)
        result = optimize_rooms(data, seconds_per_slot=1, binding_override_ids={'future'})
        self.assertEqual(data['schedule']['assignment']['future']['roomId'], 'big')
        self.assertEqual(len(result['room_changes']), 1)
        self.assertEqual(data['teachers'], before['teachers'])
        self.assertEqual(data['loads'], before['loads'])
        self.assertEqual(data['schedule']['instances'], before['schedule']['instances'])
        self.assertEqual(week_one_fingerprint(data), week_one_fingerprint(before))

    def test_room_facts_and_subject_requirements_remain_hard(self):
        for patch in ({'requiredRoomTypeId': 'lab'}, {'requiresComputerRoom': True},
                      {'requiresArtRoom': True}):
            data = fixture()
            data['subjects'][0].update(patch)
            add(data, 'future', 'small', 25, dedicatedRoomId='small')
            before = copy.deepcopy(data)
            optimize_rooms(data, seconds_per_slot=1, binding_override_ids={'future'})
            self.assertEqual(data, before)

    def test_capacity_and_equipment_cannot_be_relaxed(self):
        for extra in ({'requiredCapacity': 40}, {'requiredEquipment': 'projector'}):
            data = fixture()
            add(data, 'future', 'small', extra.get('requiredCapacity', 25),
                dedicatedRoomId='small', **{k: v for k, v in extra.items() if k != 'requiredCapacity'})
            before = copy.deepcopy(data)
            optimize_rooms(data, seconds_per_slot=1, binding_override_ids={'future'})
            self.assertEqual(data, before)

    def test_override_never_moves_week_one_or_locked_or_frozen(self):
        for kind in ('week1', 'locked', 'frozen'):
            data = fixture()
            add(data, 'a', 'small', 25, weeks=(1,) if kind == 'week1' else (2,), dedicatedRoomId='small')
            if kind == 'locked': data['schedule']['locked'] = ['a']
            if kind == 'frozen': data['groupDayFreezes'] = [{'groupId': 'a', 'date': '2026-09-07'}]
            before = copy.deepcopy(data)
            optimize_rooms(data, seconds_per_slot=1, binding_override_ids={'a'})
            self.assertEqual(data, before)

    def test_unapproved_dedicated_binding_is_preserved(self):
        data = fixture()
        add(data, 'a', 'small', 25, dedicatedRoomId='small')
        before = copy.deepcopy(data)
        optimize_rooms(data, seconds_per_slot=1, binding_override_ids=set())
        self.assertEqual(data, before)

    def test_ambiguous_external_room_not_used_as_internal_alternative(self):
        data = fixture()
        data['rooms'][1].update(name='В-408', isExternal=False)
        add(data, 'a', 'small', 25, dedicatedRoomId='small')
        before = copy.deepcopy(data)
        optimize_rooms(data, seconds_per_slot=1, binding_override_ids={'a'})
        self.assertEqual(data, before)

    def test_time_repair_can_use_only_explicit_approved_room_exception(self):
        data = time_fixture()
        data['rooms'][0]['capacity'] = 10
        data['rooms'].append({'id': 'large', 'capacity': 30, 'name': '102'})
        data['teachers'][0]['dedicatedRoomId'] = 'r'
        data['schedule']['instances'][0].update(dedicatedRoomId='r', allowedRoomIds=['r'])
        before = copy.deepcopy(data)
        self.assertFalse(TimeRepair(copy.deepcopy(data)).run(passes=1))
        result = TimeRepair(data, binding_override_ids={'a'}).run(passes=1)
        self.assertEqual(len(result), 1)
        self.assertEqual(data['schedule']['assignment']['a']['roomId'], 'large')
        self.assertEqual(data['schedule']['instances'], before['schedule']['instances'])
        self.assertEqual(data['teachers'], before['teachers'])

    def test_manual_exception_is_persisted_as_lock_not_global_room_edit(self):
        from scripts.repair_ktmu_bindings import finalize_manual_exceptions
        before = fixture()
        before['teachers'] = [{'id': 't', 'dedicatedRoomId': 'small'}]
        add(before, 'a', 'small', 25, teacherId='t', dedicatedRoomId='small')
        after = copy.deepcopy(before)
        after['schedule']['assignment']['a']['roomId'] = 'big'
        applied = finalize_manual_exceptions(before, after, {'a'})
        self.assertEqual(applied, ['a'])
        self.assertEqual(after['schedule']['locked'], ['a'])
        self.assertEqual(after['teachers'], before['teachers'])
        self.assertEqual(after['schedule']['instances'], before['schedule']['instances'])

    def test_finalize_rejects_unapproved_room_binding_override(self):
        from scripts.repair_ktmu_bindings import finalize_manual_exceptions
        before = fixture()
        add(before, 'a', 'small', 25, dedicatedRoomId='small')
        after = copy.deepcopy(before)
        after['schedule']['assignment']['a']['roomId'] = 'big'
        with self.assertRaises(ValueError):
            finalize_manual_exceptions(before, after, set())


if __name__ == '__main__':
    unittest.main()
