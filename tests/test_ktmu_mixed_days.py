import copy
import unittest

from scripts.repair_ktmu_mixed_days import MixedDayRepair, MixedTimeRepair, mixed_days
from tests.test_ktmu_time_repair import fixture


def mixed_fixture():
    data = fixture()
    data['groups'][0].update(name='2-Test', curriculumSemester=3)
    data['config']['dailyLoadRules'] = [{'course': 2, 'educationBase': '9', 'minPairs': 1, 'maxPairs': 3}]
    data['teachers'] = [{'id': 't'}]
    data['schedule']['instances'][0]['customWeeks'] = [2, 3]
    data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId': 'b', 'format': 'remote'})
    data['schedule']['assignment']['b'] = {'day': 0, 'period': 1, 'roomId': None}
    return data


class MixedDayTests(unittest.TestCase):
    def test_format_chain_does_not_displace_existing_first_course_remote(self):
        data = mixed_fixture()
        data['config']['activeDays'] = [True, False, False, False, False, False]
        data['groups'].append({**data['groups'][0], 'id': 'other', 'curriculumSemester': 1})
        data['config']['dailyLoadRules'].append({**data['config']['dailyLoadRules'][0], 'course': 1})
        data['schedule']['instances'].append({**data['schedule']['instances'][1], 'instId': 'c', 'groupId': 'other'})
        data['schedule']['assignment']['c'] = {'day': 0, 'period': 1, 'roomId': None}
        original = copy.deepcopy(data)
        engine = MixedDayRepair(data)
        result = engine.harmonize(('group', 'g', '2026-09-07'), 'inperson',
                                  allow_moves=True, max_displaced=1)
        self.assertIsNone(result)
        self.assertEqual(data, original)

    def test_format_conversion_can_displace_a_room_blocker_atomically(self):
        data = mixed_fixture()
        data['config']['activeDays'] = [True, False, False, False, False, False]
        data['groups'].append({**data['groups'][0], 'id': 'other'})
        data['teachers'].append({'id': 't2'})
        data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId': 'c',
                                               'groupId': 'other', 'teacherId': 't2'})
        data['schedule']['assignment']['c'] = {'day': 0, 'period': 1, 'roomId': 'r'}
        engine = MixedDayRepair(data)
        key = ('group', 'g', '2026-09-07')
        original = copy.deepcopy(data)
        self.assertIsNone(engine.harmonize(key, 'inperson', allow_moves=True))
        self.assertEqual(data, original)
        tx = engine.harmonize(key, 'inperson', allow_moves=True, max_displaced=1)
        self.assertIsNotNone(tx)
        self.assertEqual(set(tx['aliases'].values()), {'b', 'c'})
        self.assertEqual(engine.s['assignment'][tx['children'][0]]['period'], 1)
        self.assertEqual(engine.s['assignment']['c__WEEKLY_2']['period'], 2)
        self.assertEqual(engine.insts['c']['customWeeks'], [3])
        self.assertNotIn(key, mixed_days(engine))

    def test_format_conversion_can_move_to_free_day_with_no_room_at_old_time(self):
        data = mixed_fixture()
        data['groups'][0].update(name='1-Test', curriculumSemester=1)
        data['config']['dailyLoadRules'][0]['course'] = 1
        data['groups'].append({**data['groups'][0], 'id': 'other'})
        data['teachers'].append({'id': 't2'})
        data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId': 'c',
                                               'groupId': 'other', 'teacherId': 't2'})
        data['schedule']['assignment']['c'] = {'day': 0, 'period': 1, 'roomId': 'r'}
        engine = MixedDayRepair(data)
        key = ('group', 'g', '2026-09-07')
        original = copy.deepcopy(data)
        self.assertIsNone(engine.harmonize(key, 'inperson'))
        self.assertEqual(data, original)
        before = mixed_days(engine)
        tx = engine.harmonize(key, 'inperson', allow_moves=True)
        self.assertIsNotNone(tx)
        child = tx['children'][0]
        self.assertEqual(engine.insts[child]['format'], 'inperson')
        self.assertNotEqual(engine.s['assignment'][child]['day'], 0)
        self.assertFalse(mixed_days(engine) - before)
        self.assertNotIn(key, mixed_days(engine))
        self.assertEqual(engine.insts['b']['customWeeks'], [3])

    def propagation_fixture(self):
        data = mixed_fixture()
        data['groups'].append({**data['groups'][0], 'id': 'other'})
        data['teachers'].append({'id': 't2'})
        data['schedule']['instances'][0]['teacherId'] = 't2'
        data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId': 'c', 'groupId': 'other'})
        data['schedule']['assignment']['c'] = {'day': 0, 'period': 2, 'roomId': 'r'}
        return data

    def test_expansion_harmonizes_connected_teacher_day_atomically(self):
        data = self.propagation_fixture()
        original = copy.deepcopy(data)
        engine = MixedDayRepair(data)
        key = ('group', 'g', '2026-09-07')
        self.assertIsNone(engine.harmonize(key, 'remote'))
        self.assertEqual(data, original)
        before = mixed_days(engine)
        tx = engine.harmonize(key, 'remote', expand=True)
        self.assertIsNotNone(tx)
        self.assertEqual(set(tx['aliases'].values()), {'a', 'c'})
        self.assertFalse(mixed_days(engine) - before)
        self.assertNotIn(key, mixed_days(engine))
        self.assertEqual(engine.insts['c']['customWeeks'], [3])

    def test_expansion_cannot_cross_first_course_or_lock_or_size_limit(self):
        for guard in ('first_course', 'lock', 'size', 'freeze'):
            data = self.propagation_fixture()
            if guard == 'first_course': data['groups'][1]['curriculumSemester'] = 1
            elif guard == 'lock': data['schedule']['locked'] = ['c']
            elif guard == 'freeze': data['groupDayFreezes'] = [{'groupId': 'other', 'date': '2026-09-07'}]
            before = copy.deepcopy(data)
            with self.subTest(guard=guard):
                result = MixedDayRepair(data).harmonize(('group', 'g', '2026-09-07'), 'remote',
                                                       expand=True, max_changes=1 if guard == 'size' else 4)
                self.assertIsNone(result)
                self.assertEqual(data, before)

    def test_time_repair_moves_minority_to_existing_same_format_day(self):
        data = mixed_fixture()
        data['schedule']['instances'].append({**data['schedule']['instances'][1], 'instId': 'c'})
        data['schedule']['assignment']['c'] = {'day': 1, 'period': 0, 'roomId': None}
        engine = MixedTimeRepair(data)
        child, _ = engine.detach('b', 2)
        engine.conflict_ids = {child}
        patch = engine.find_patch(child, max_displaced=0)
        self.assertIsNotNone(patch)
        self.assertEqual(patch[child]['day'], 1)
        engine.commit(patch)
        self.assertNotIn(('group', 'g', '2026-09-07'), mixed_days(engine))
        self.assertEqual(engine.insts['b']['customWeeks'], [3])

    def test_time_repair_rejects_pointless_move_inside_same_mixed_day(self):
        engine = MixedTimeRepair(mixed_fixture())
        child, _ = engine.detach('b', 2)
        engine.conflict_ids = {child}
        self.assertIsNone(engine.validate_patch({child: {'day': 0, 'period': 2, 'roomId': None}}))

    def test_time_repair_does_not_relocate_first_course_remote_as_solution(self):
        data = mixed_fixture()
        data['groups'][0].update(name='1-Test', curriculumSemester=1)
        self.assertFalse(MixedTimeRepair(data).can_detach('b', 2))

    def test_harmonizes_one_date_without_touching_other_weeks(self):
        data = mixed_fixture()
        engine = MixedDayRepair(data)
        before = mixed_days(engine)
        result = engine.harmonize(('group', 'g', '2026-09-07'), 'inperson')
        self.assertIsNotNone(result)
        self.assertEqual(len(before - mixed_days(engine)), 2)
        self.assertEqual(engine.insts['b']['customWeeks'], [3])
        self.assertEqual(engine.insts['b']['format'], 'remote')

    def test_remote_conversion_can_remove_two_mixed_days_for_senior_course(self):
        data = mixed_fixture()
        engine = MixedDayRepair(data)
        result = engine.harmonize(('group', 'g', '2026-09-07'), 'remote')
        self.assertIsNotNone(result)
        self.assertEqual(engine.insts[result['children'][0]]['format'], 'remote')
        self.assertIsNone(engine.s['assignment'][result['children'][0]]['roomId'])

    def test_first_course_cannot_be_converted_to_remote(self):
        data = mixed_fixture()
        data['groups'][0].update(name='1-Test', curriculumSemester=1)
        before = copy.deepcopy(data)
        self.assertIsNone(MixedDayRepair(data).harmonize(('group', 'g', '2026-09-07'), 'remote'))
        self.assertEqual(data, before)

    def test_conversion_cannot_create_mixed_teacher_day_elsewhere(self):
        data = mixed_fixture()
        data['groups'].append({'id': 'other', 'students': 20})
        data['teachers'].append({'id': 't2'})
        data['schedule']['instances'][1]['teacherId'] = 't2'
        data['schedule']['instances'].append({**data['schedule']['instances'][1], 'instId': 'c', 'groupId': 'other'})
        data['schedule']['assignment']['c'] = {'day': 0, 'period': 2, 'roomId': None}
        before = copy.deepcopy(data)
        self.assertIsNone(MixedDayRepair(data).harmonize(('group', 'g', '2026-09-07'), 'inperson'))
        self.assertEqual(data, before)

    def test_lock_or_frozen_date_or_insufficient_room_rolls_back_exactly(self):
        for flag in ('lock', 'freeze', 'capacity'):
            data = mixed_fixture()
            if flag == 'lock': data['schedule']['locked'] = ['b']
            elif flag == 'freeze': data['groupDayFreezes'] = [{'groupId': 'g', 'date': '2026-09-07'}]
            else: data['rooms'][0]['capacity'] = 1
            before = copy.deepcopy(data)
            with self.subTest(flag=flag):
                self.assertIsNone(MixedDayRepair(data).harmonize(('group', 'g', '2026-09-07'), 'inperson'))
                self.assertEqual(data, before)

    def test_week_one_is_excluded_from_mixed_repair(self):
        data = mixed_fixture()
        for i in data['schedule']['instances']: i['customWeeks'] = [1, 2]
        for a in data['schedule']['assignment'].values(): a['day'] = 1
        before = copy.deepcopy(data)
        self.assertIsNone(MixedDayRepair(data).harmonize(('group', 'g', '2026-09-01'), 'inperson'))
        self.assertEqual(data, before)
