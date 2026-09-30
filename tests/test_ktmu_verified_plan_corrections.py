import copy
import unittest

from scripts.correct_ktmu_verified_plans import remove_verified_plan_rows, assert_plan_normalization_unchanged


def fixture():
    scope = {'specialtyId': 's', 'educationBase': '11', 'semesterNumber': 1}
    row = {**scope, 'id': 'bad', 'subjectId': 'subject', 'lessonTypeId': 'lecture', 'totalHours': 14}
    data = {'curriculumPlan': [row, {**row, 'id': 'keep', 'semesterNumber': 3}],
            'groups': [{'id': 'g', 'specialtyId': 's', 'educationBase': '11', 'curriculumSemester': 1}],
            'loads': [], 'schedule': {'instances': [], 'locked': []}}
    cases = [{'scope': scope, 'groups': ['g'], 'rows': ['bad'], 'expectedHours': 14,
              'sourceUrl': 'https://example.test/approved.pdf', 'sourceSha256': 'a'*64}]
    return data, cases


class VerifiedPlanTests(unittest.TestCase):
    def test_normalizer_may_change_only_graph_sync_timestamp(self):
        data, _ = fixture()
        normalized = copy.deepcopy(data)
        normalized['schedule']['graphSyncedAt'] = '2026-09-06T00:00:00Z'
        assert_plan_normalization_unchanged(data, normalized)
        normalized['schedule']['locked'] = ['a']
        with self.assertRaises(ValueError):
            assert_plan_normalization_unchanged(data, normalized)

    def test_only_verified_rows_are_removed_and_input_is_unchanged(self):
        data, cases = fixture()
        before = copy.deepcopy(data)
        after, removed = remove_verified_plan_rows(data, cases)
        self.assertEqual(data, before)
        self.assertEqual([p['id'] for p in after['curriculumPlan']], ['keep'])
        self.assertEqual(removed, [data['curriculumPlan'][0]])
        self.assertEqual(after['schedule'], before['schedule'])

    def test_changed_target_hours_scope_or_consumers_fail_closed(self):
        for flag in ('hours', 'scope', 'consumers', 'missing', 'duplicate'):
            data, cases = fixture()
            if flag == 'hours': data['curriculumPlan'][0]['totalHours'] = 16
            elif flag == 'scope': data['curriculumPlan'][0]['educationBase'] = '9'
            elif flag == 'consumers': data['groups'].append({**data['groups'][0], 'id': 'new'})
            elif flag == 'missing': cases[0]['rows'] = ['unknown']
            else: data['curriculumPlan'].append(copy.deepcopy(data['curriculumPlan'][0]))
            before = copy.deepcopy(data)
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                remove_verified_plan_rows(data, cases)
            self.assertEqual(data, before)

    def test_cannot_remove_plan_row_with_current_load_hours(self):
        data, cases = fixture()
        data['loads'] = [{'id': 'l', 'groupId': 'g', 'subjectId': 'subject',
                          'typeId': 'lecture', 'weeklyPairs': {'2': 7}}]
        with self.assertRaises(ValueError):
            remove_verified_plan_rows(data, cases)
