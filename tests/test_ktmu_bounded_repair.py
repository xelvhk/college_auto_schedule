import copy
import unittest

from scripts.repair_ktmu_bounded import BoundedRepair
from tests.test_ktmu_time_repair import fixture


def chain_fixture():
    data = fixture()
    data['schedule']['assignment'] = {}
    data['schedule']['unplaced'] = ['a']
    data['teachers'] = [{'id': 't', 'unavailable': [f'{d}_{p}' for d in range(6) for p in range(3) if (d,p)!=(0,0)]}]
    for iid, period in [('b', 0), ('c', 1)]:
        data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId': iid, 'teacherId': iid})
        data['schedule']['assignment'][iid] = {'day': 0, 'period': period, 'roomId': 'r'}
        allowed = {(0,period), (0,period+1)}
        data['teachers'].append({'id': iid, 'unavailable': [f'{d}_{p}' for d in range(6) for p in range(3) if (d,p) not in allowed]})
    return data


class BoundedRepairTests(unittest.TestCase):
    def test_two_displaced_lessons_are_committed_atomically(self):
        data = chain_fixture()
        before = copy.deepcopy(data)
        engine = BoundedRepair(data)
        patch = engine.find_patch('a', max_displaced=2, max_nodes=1000)
        self.assertIsNotNone(patch)
        self.assertEqual(data, before, 'Search must not mutate the draft')
        self.assertEqual({i:a['period'] for i,a in patch.items()}, {'a':0, 'b':1, 'c':2})
        engine.commit(patch)
        self.assertEqual(data['schedule']['unplaced'], [])
        self.assertEqual(data['schedule']['instances'], before['schedule']['instances'])

    def test_insufficient_budget_or_locked_blocker_leaves_data_untouched(self):
        for locked, budget in [(False, 1), (True, 2)]:
            data = chain_fixture()
            data['schedule']['locked'] = ['c'] if locked else []
            before = copy.deepcopy(data)
            self.assertIsNone(BoundedRepair(data).find_patch('a', max_displaced=budget, max_nodes=1000))
            self.assertEqual(data, before)

    def test_first_means_start_of_group_day_not_period_zero(self):
        data = fixture()
        data['schedule']['instances'][0]['position'] = 'first'
        data['schedule']['unplaced'] = ['a']
        data['schedule']['assignment'] = {}
        engine = BoundedRepair(data)
        patch = engine.find_patch('a', max_displaced=0)
        self.assertIsNotNone(patch)
        self.assertEqual(patch['a']['day'], 0)
        self.assertEqual(patch['a']['period'], 1)

    def test_daily_max_cannot_be_softened_by_placing_one_more_lesson(self):
        data = chain_fixture()
        data['config']['dailyLoadRules'][0]['maxPairs'] = 2
        self.assertIsNone(BoundedRepair(data).find_patch('a', max_displaced=2, max_nodes=1000))

    def test_invalid_patch_is_rejected_before_any_write(self):
        data = chain_fixture()
        before = copy.deepcopy(data)
        with self.assertRaises(ValueError):
            BoundedRepair(data).commit({'a': {'day': 0, 'period': 0, 'roomId': 'r'}})
        self.assertEqual(data, before)

    def test_hard_calendar_capacity_and_freeze_constraints_apply_to_unplaced(self):
        for change in ('capacity', 'practice', 'freeze', 'holiday', 'outside', 'parity', 'week1', 'twoRooms'):
            data = fixture()
            data['schedule']['assignment'] = {}
            data['schedule']['unplaced'] = ['a']
            if change == 'capacity':
                data['rooms'][0]['capacity'] = 10
            elif change == 'practice':
                data['practices'] = [{'groupId':'g', 'dateStart':'2026-09-07', 'dateEnd':'2026-09-07'}]
            elif change == 'freeze':
                data['groupDayFreezes'] = [{'groupId':'g', 'date':'2026-09-07'}]
            elif change == 'holiday':
                data['config']['holidays'] = ['2026-09-07']
            elif change == 'outside':
                data['config']['semesterEnd'] = '2026-09-10'
            elif change == 'parity':
                data['teachers'][0].update(availabilityByParity=True, unavailableEven=['0_1'], unavailableOdd=[])
            elif change == 'week1':
                data['schedule']['instances'][0]['customWeeks'] = [1,2]
            else:
                data['schedule']['instances'][0]['twoRooms'] = True
            with self.subTest(change=change):
                self.assertIsNone(BoundedRepair(data).static_candidate('a',0,1,'r'))

    def test_real_bells_and_existing_first_position_reserve_the_target(self):
        data = fixture()
        data['schedule']['assignment'] = {}
        data['schedule']['unplaced'] = ['a']
        data['groups'].append({'id':'other', 'students':10, 'dayPeriodTimes': {'0':['10:20–11:50']}})
        data['schedule']['instances'].append({**data['schedule']['instances'][0], 'instId':'busy', 'groupId':'other'})
        data['schedule']['assignment']['busy'] = {'day':0, 'period':0, 'roomId':'r'}
        engine = BoundedRepair(data)
        self.assertIsNone(engine.validate_patch({'a':{'day':0,'period':1,'roomId':'r'}}))
        data['schedule']['instances'][1].update(groupId='g', teacherId='other', position='first')
        data['schedule']['assignment']['busy']['period'] = 2
        self.assertIsNone(BoundedRepair(data).validate_patch({'a':{'day':0,'period':1,'roomId':'r'}}))

    def test_zero_node_budget_never_changes_data(self):
        data = chain_fixture()
        before = copy.deepcopy(data)
        engine = BoundedRepair(data)
        self.assertIsNone(engine.find_patch('a', max_nodes=0))
        self.assertTrue(engine.search_stats['limited'])
        self.assertEqual(data, before)
