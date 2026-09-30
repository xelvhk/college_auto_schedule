import copy
import unittest

from scripts.repair_ktmu_weekly import WeeklyRepair, demand_signature, repair_weekly, validate_candidate
from tests.test_ktmu_time_repair import fixture
from tests.test_ktmu_bounded_repair import chain_fixture


class WeeklyRepairTests(unittest.TestCase):
    def test_detach_preserves_demand_and_assignment_and_can_rollback_exactly(self):
        data = fixture()
        original = copy.deepcopy(data)
        engine = WeeklyRepair(data)
        child, undo = engine.detach('a', 2)
        self.assertEqual(engine.insts[child]['customWeeks'], [2])
        self.assertEqual(engine.insts['a']['customWeeks'], [3])
        self.assertEqual(demand_signature(data), demand_signature(original))
        self.assertEqual(engine.s['assignment'][child], original['schedule']['assignment']['a'])
        undo()
        self.assertEqual(data, original)
        self.assertEqual(len(engine.by_id['a']), 2)
        self.assertNotIn(child, engine.insts)

    def test_unplaced_weeks_can_use_different_slots(self):
        data = fixture()
        data['schedule']['assignment'] = {}
        data['schedule']['unplaced'] = ['a']
        data['teachers'][0].update(availabilityByParity=True,
            unavailableEven=[f'{d}_{p}' for d in range(6) for p in range(3) if (d,p)!=(0,1)],
            unavailableOdd=[f'{d}_{p}' for d in range(6) for p in range(3) if (d,p)!=(0,2)])
        engine = WeeklyRepair(data)
        self.assertIsNone(engine.find_patch('a', max_displaced=0))
        child, _ = engine.detach('a', 2)
        patch = engine.find_patch(child, max_displaced=0)
        engine.commit(patch)
        self.assertEqual(engine.s['assignment'][child]['period'], 1)
        self.assertEqual(engine.s['unplaced'], ['a'])
        self.assertEqual(engine.insts['a']['customWeeks'], [3])

    def test_protected_or_complex_instance_cannot_be_detached(self):
        for flag in ('locked', 'week1', 'halfPair', 'manualRecurringSplit', 'freeze'):
            data = fixture()
            if flag == 'locked': data['schedule']['locked'] = ['a']
            elif flag == 'week1': data['schedule']['instances'][0]['customWeeks'] = [1,2]
            elif flag == 'freeze': data['groupDayFreezes'] = [{'groupId':'g', 'date':'2026-09-07'}]
            else: data['schedule']['instances'][0][flag] = True
            before = copy.deepcopy(data)
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                WeeklyRepair(data).detach('a', 2)
            self.assertEqual(data, before)

    def test_child_of_child_references_original_graph_root(self):
        data = fixture()
        data['schedule']['instances'][0].update(manualSplit=True, splitFromInstId='graph-root')
        engine = WeeklyRepair(data)
        child, _ = engine.detach('a', 2)
        self.assertEqual(engine.insts[child]['splitFromInstId'], 'graph-root')

    def test_unfrozen_week_can_detach_while_frozen_occurrence_stays_exact(self):
        data = fixture()
        data['groupDayFreezes'] = [{'groupId': 'g', 'date': '2026-09-07'}]
        before = copy.deepcopy(data)
        engine = WeeklyRepair(data)
        self.assertFalse(engine.eligible('a'))  # Whole-template move is unsafe.
        child, undo = engine.detach('a', 3)
        self.assertEqual(engine.insts['a']['customWeeks'], [2])
        self.assertEqual(engine.s['assignment']['a'], before['schedule']['assignment']['a'])
        patch = engine.find_patch(child, max_displaced=0)
        self.assertIsNotNone(patch)
        self.assertEqual(engine.by_id['a'][0]['date'], '2026-09-07')
        undo()
        self.assertEqual(data, before)

    def test_weekly_chain_can_detach_blocker_with_other_week_frozen(self):
        data = chain_fixture()
        data['groupDayFreezes'] = [{'groupId': 'g', 'date': '2026-09-14'}]
        engine = WeeklyRepair(data)
        child, _ = engine.detach('a', 2)
        found = engine.find_weekly_patch(child, max_displaced=2, max_seconds=2)
        self.assertIsNotNone(found)
        engine.commit(found[0])
        for iid, period in [('b', 0), ('c', 1)]:
            self.assertEqual(engine.insts[iid]['customWeeks'], [3])
            self.assertEqual(engine.s['assignment'][iid]['period'], period)

    def test_candidate_validation_rejects_frozen_event_move(self):
        before = fixture()
        before['groupDayFreezes'] = [{'groupId': 'g', 'date': '2026-09-07'}]
        after = copy.deepcopy(before)
        after['schedule']['assignment']['a']['period'] = 1
        with self.assertRaisesRegex(ValueError, 'Frozen events changed'):
            validate_candidate(before, after, {})

    def test_validation_accepts_only_unfrozen_week_change(self):
        before = fixture()
        before['groupDayFreezes'] = [{'groupId': 'g', 'date': '2026-09-07'}]
        after = copy.deepcopy(before)
        engine = WeeklyRepair(after)
        child, _ = engine.detach('a', 3)
        engine.commit(engine.find_patch(child, max_displaced=0))
        result = validate_candidate(before, after, {child: 'a'})
        self.assertEqual(result['new_real_time_conflicts'], 0)

    def test_three_blocker_chain_requires_explicit_larger_budget(self):
        data = chain_fixture()
        data['config'].update(periodsPerDay=4,
            periodTimes=['8:30–10:00', '10:10–11:40', '11:50–13:20', '13:30–15:00'])
        data['config']['dailyLoadRules'][0]['maxPairs'] = 4
        data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId': 'd', 'teacherId': 'd'})
        data['schedule']['assignment']['d'] = {'day': 0, 'period': 2, 'roomId': 'r'}
        data['teachers'].append({'id': 'd'})
        for teacher, allowed in zip(data['teachers'], [{0}, {0,1}, {1,2}, {2,3}]):
            teacher['unavailable'] = [f'{d}_{p}' for d in range(6) for p in range(4) if d != 0 or p not in allowed]
        engine = WeeklyRepair(data)
        child, _ = engine.detach('a', 2)
        before = copy.deepcopy(data)
        self.assertIsNone(engine.find_weekly_patch(child, max_displaced=2, max_seconds=2))
        self.assertEqual(data, before)
        found = engine.find_weekly_patch(child, max_displaced=3, max_seconds=2)
        self.assertIsNotNone(found)
        engine.commit(found[0])
        self.assertEqual(set(found[1].values()), {'b', 'c', 'd'})
        for iid in ('b', 'c', 'd'):
            self.assertEqual(engine.insts[iid]['customWeeks'], [3])

    def test_single_week_detach_removes_parent_and_rollback_restores_order(self):
        data = fixture()
        data['schedule']['instances'][0]['customWeeks'] = [2]
        data['schedule']['assignment'] = {}
        data['schedule']['unplaced'] = ['a']
        before = copy.deepcopy(data)
        engine = WeeklyRepair(data)
        child, undo = engine.detach('a', 2)
        self.assertNotIn('a', engine.insts)
        self.assertEqual(engine.s['unplaced'], [child])
        undo()
        self.assertEqual(data, before)

    def test_repair_places_both_weeks_without_changing_demand(self):
        data = fixture()
        data['schedule']['assignment'] = {}
        data['schedule']['unplaced'] = ['a']
        before = demand_signature(data)
        report = repair_weekly(data, max_depth=0, max_seconds=5)
        self.assertEqual(data['schedule']['unplaced'], [])
        self.assertEqual(len(report['transactions']), 2)
        self.assertEqual(demand_signature(data), before)

    def test_failed_search_is_exactly_non_mutating(self):
        data = fixture()
        data['groups'][0].update(name='1-Test', curriculumSemester=1)
        data['rooms'][0]['capacity'] = 1
        data['schedule']['assignment'] = {}
        data['schedule']['unplaced'] = ['a']
        before = copy.deepcopy(data)
        report = repair_weekly(data, max_depth=0, max_seconds=5)
        self.assertEqual(report['transactions'], [])
        self.assertEqual(data, before)

    def test_weekly_blocker_chain_preserves_other_weeks(self):
        data = chain_fixture()
        engine = WeeklyRepair(data)
        child, _ = engine.detach('a', 2)
        before = demand_signature(data)
        found = engine.find_weekly_patch(child, max_displaced=2, max_seconds=2)
        self.assertIsNotNone(found)
        patch, aliases = found
        self.assertEqual(set(aliases.values()), {'b', 'c'})
        engine.commit(patch)
        self.assertEqual(engine.insts['b']['customWeeks'], [3])
        self.assertEqual(engine.s['assignment']['b']['period'], 0)
        self.assertEqual(demand_signature(data), before)

    def test_failed_weekly_blocker_chain_rolls_back_all_detachments(self):
        data = chain_fixture()
        data['config']['dailyLoadRules'][0]['maxPairs'] = 2
        engine = WeeklyRepair(data)
        child, _ = engine.detach('a', 2)
        before = copy.deepcopy(data)
        self.assertIsNone(engine.find_weekly_patch(child, max_displaced=2, max_seconds=2))
        self.assertEqual(data, before)

    def test_validation_rejects_new_first_course_remote(self):
        before = fixture()
        before['groups'][0].update(name='1-Test', curriculumSemester=1)
        after = copy.deepcopy(before)
        after['schedule']['instances'][0]['format'] = 'remote'
        with self.assertRaisesRegex(ValueError, 'first-course remote'):
            validate_candidate(before, after, {})

    def test_validation_rejects_removing_existing_placement(self):
        before = fixture()
        after = copy.deepcopy(before)
        after['schedule']['assignment'] = {}
        after['schedule']['unplaced'] = ['a']
        with self.assertRaisesRegex(ValueError, 'placed demand'):
            validate_candidate(before, after, {})
