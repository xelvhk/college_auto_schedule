import unittest

from scripts.audit_ktmu_db import participants, room_issues, lesson_dates, repair_rooms, teacher_unavailable


class AuditRulesTests(unittest.TestCase):
    def test_teacher_availability_uses_separate_even_odd_lists(self):
        teacher = {'availabilityByParity': True, 'unavailable': [],
                   'unavailableEven': ['0_0'], 'unavailableOdd': ['1_0']}
        config = {'semesterStart': '2026-09-01', 'weekParityOverrides': {'2': 'odd'}}
        # The site's availability function uses the numeric week, not the
        # timetable parity override (which applies to bells/lesson patterns).
        self.assertTrue(teacher_unavailable(teacher, config, '2026-09-07', {'day': 0, 'period': 0}))
        self.assertFalse(teacher_unavailable(teacher, config, '2026-09-14', {'day': 0, 'period': 0}))

    def test_room_type_uses_actual_database_field(self):
        room = {'id': 'r', 'typeId': 'ordinary', 'capacity': 30}
        self.assertIn('тип аудитории', room_issues(room, {'requiredRoomTypeId': 'computer'}, {}))

    def test_capacity_is_checked_even_when_subject_has_no_requirements(self):
        self.assertIn('вместимость 15 < 20', room_issues({'capacity': 15}, {}, {'requiredCapacity': 20}))

    def test_unknown_capacity_is_not_assumed_sufficient(self):
        self.assertIn('вместимость неизвестна', room_issues({'capacity': 0}, {}, {'requiredCapacity': 20}))

    def test_explicit_stream_keeps_primary_group_and_authoritative_subgroup(self):
        inst = {'groupId': 'a', 'loadId': 'l', 'subgroup': 0,
                'streamParticipants': [{'groupId': 'b', 'subgroup': 2}]}
        self.assertEqual(participants(inst, {'l': {'groupId': 'a', 'subgroup': 1}}), {'a': {1}, 'b': {2}})

    def test_weeks_start_on_monday_and_holidays_are_retained_for_audit(self):
        config = {'semesterStart': '2026-09-01', 'semesterEnd': '2026-12-21'}
        inst = {'weekPattern': 'custom', 'customWeeks': [1, 2]}
        self.assertEqual(lesson_dates(config, inst, {'day': 1}), ['2026-09-01', '2026-09-08'])

    def test_repair_preserves_locked_and_reserves_every_week(self):
        data = {'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-09-30'},
                'groups': [], 'teachers': [], 'loads': [], 'subjects': [{'id': 's'}],
                'rooms': [{'id': 'small', 'capacity': 10}, {'id': 'big', 'capacity': 30},
                          {'id': 'free', 'capacity': 25}],
                'schedule': {'locked': ['locked'], 'unplaced': [], 'instances': [], 'assignment': {}}}
        for iid, weeks, room in [('target', [2, 3], 'small'), ('busy', [3], 'big'), ('locked', [4], 'small')]:
            data['schedule']['instances'].append({'instId': iid, 'groupId': iid, 'subjectId': 's',
                'weekPattern': 'custom', 'customWeeks': weeks, 'requiredCapacity': 20})
            data['schedule']['assignment'][iid] = {'day': 0, 'period': 0, 'roomId': room}
        changed, skipped = repair_rooms(data)
        self.assertEqual(data['schedule']['assignment']['target']['roomId'], 'free')
        self.assertEqual(data['schedule']['assignment']['locked']['roomId'], 'small')
        self.assertEqual(len(changed), 1)
        self.assertEqual(skipped['locked_or_frozen'], 1)


if __name__ == '__main__':
    unittest.main()
