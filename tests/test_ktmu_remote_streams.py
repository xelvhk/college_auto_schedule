import copy
import unittest

from scripts.repair_ktmu_remote_streams import (
    candidate_clusters,
    compatible_stream_member,
    extract_remote_stream_rows,
    graft_candidates,
    link_remote_cluster,
    occurrence_keys,
    stream_study_stage,
)


class RemoteStreamRepairTests(unittest.TestCase):
    def setUp(self):
        self.groups = {
            'g2a': {'id': 'g2a', 'name': '2-A', 'curriculumSemester': 3,
                    'educationBase': '9', 'programSemesters': 8},
            'g2b': {'id': 'g2b', 'name': '2-B', 'curriculumSemester': 3,
                    'educationBase': '9', 'programSemesters': 8},
            'g1': {'id': 'g1', 'name': '1-A', 'curriculumSemester': 1,
                   'educationBase': '9', 'programSemesters': 8},
            'g3': {'id': 'g3', 'name': '3-A', 'curriculumSemester': 5,
                   'educationBase': '9', 'programSemesters': 8},
            'g11': {'id': 'g11', 'name': '1-Б11', 'curriculumSemester': 1,
                    'educationBase': '11', 'programSemesters': 6},
        }
        self.subjects = {
            's': {'id': 's', 'name': 'История'},
            's2': {'id': 's2', 'name': 'Литература'},
            'physical': {'id': 'physical', 'name': 'Графика',
                         'requiresComputerRoom': True},
        }
        self.teachers = {
            't': {'id': 't', 'name': 'Преподаватель'},
            'vacancy': {'id': 'vacancy', 'name': 'Вакансия', 'isVacancy': True},
        }
        self.lesson_types = {
            'lecture': {'id': 'lecture', 'name': 'Лекция'},
            'practice': {'id': 'practice', 'name': 'Пр'},
        }

    def load(self, ident, group='g2a', **patch):
        row = {
            'id': ident, 'groupId': group, 'subjectId': 's', 'teacherId': 't',
            'typeId': 'lecture', 'subgroup': 0, 'canBeRemote': True,
            'format': 'remote', 'weeklyPairs': {'2': 1, '3': 1},
            'remoteSubgroupLoadIds': [],
        }
        row.update(patch)
        return row

    def compatible(self, anchor, other):
        return compatible_stream_member(
            anchor, other, groups=self.groups, subjects=self.subjects,
            teachers=self.teachers, lesson_types=self.lesson_types,
        )

    def test_equivalent_study_stage_accounts_for_education_base(self):
        self.assertEqual(stream_study_stage(self.groups['g2a']), 2)
        self.assertEqual(stream_study_stage(self.groups['g11']), 2)

    def test_occurrence_keys_keep_layers_and_subgroup_half_pair(self):
        whole = self.load('a', weeklyPairs={'2': 2.5})
        subgroup = self.load('b', subgroup=1, weeklyPairs={'2': 2.5})
        self.assertEqual(occurrence_keys(whole), {'2:1', '2:2'})
        self.assertEqual(occurrence_keys(subgroup), {'2:1', '2:2', '2:H'})

    def test_compatible_member_requires_safe_exact_semantics(self):
        anchor = self.load('a')
        self.assertTrue(self.compatible(anchor, self.load('b', group='g2b')))
        self.assertTrue(self.compatible(
            self.load('pa', typeId='practice', requiredRoomTypeId='ordinary'),
            self.load('pb', group='g2b', typeId='practice', requiredRoomTypeId='ordinary'),
        ))
        self.assertFalse(self.compatible(anchor, self.load('b', group='g11')))
        self.assertFalse(self.compatible(anchor, self.load('b', group='g3')))
        self.assertFalse(self.compatible(anchor, self.load('b', group='g1')))
        self.assertFalse(self.compatible(anchor, self.load('b', group='g2b', typeId='other')))
        self.assertFalse(self.compatible(anchor, self.load('b', group='g2b', subgroup=1)))
        self.assertFalse(self.compatible(anchor, self.load('b', group='g2b', teacherId='vacancy')))
        self.assertFalse(self.compatible(
            self.load('a', subjectId='physical'),
            self.load('b', group='g2b', subjectId='physical'),
        ))

    def test_link_remote_cluster_is_symmetric_and_detaches_old_cluster(self):
        loads = [
            self.load('a', remoteSubgroupLoadIds=['old']),
            self.load('b', group='g2b'),
            self.load('old', group='g3', remoteSubgroupLoadIds=['a']),
            self.load('unrelated', group='g3'),
        ]
        before = copy.deepcopy(loads[-1])

        link_remote_cluster(loads, ['a', 'b'])

        by_id = {row['id']: row for row in loads}
        self.assertEqual(by_id['a']['remoteSubgroupLoadIds'], ['b'])
        self.assertEqual(by_id['b']['remoteSubgroupLoadIds'], ['a'])
        self.assertEqual(by_id['old']['remoteSubgroupLoadIds'], [])
        for ident in ('a', 'b'):
            self.assertEqual(by_id[ident]['format'], 'remote')
            self.assertEqual(by_id[ident]['remotePercent'], 100)
            self.assertTrue(by_id[ident]['canBeRemote'])
        self.assertEqual(by_id['unrelated'], before)

    def test_link_remote_cluster_supports_canonical_half_remote_mode(self):
        loads = [self.load('a', format='inperson'),
                 self.load('b', group='g2b', format='inperson')]

        link_remote_cluster(loads, ['a', 'b'], mode='auto')

        for row in loads:
            self.assertEqual(row['format'], 'auto')
            self.assertEqual(row['remotePercent'], 50)
            self.assertEqual(row['mandatoryRemoteAssemblies'], 0)

    def test_candidates_require_future_unplaced_overlap_without_week_one_change(self):
        loads = [
            self.load('a', weeklyPairs={'2': 1, '3': 1}),
            self.load('b', group='g2b', weeklyPairs={'2': 1}),
            self.load('different-week', group='g2b', weeklyPairs={'4': 1}),
            self.load('week-one-a', subjectId='s2', weeklyPairs={'1': 1, '2': 1}),
            self.load('week-one-b', group='g2b', subjectId='s2', weeklyPairs={'1': 1, '2': 1}),
        ]
        data = {
            'groups': list(self.groups.values()), 'subjects': list(self.subjects.values()),
            'teachers': list(self.teachers.values()),
            'lessonTypes': list(self.lesson_types.values()), 'loads': loads,
            'schedule': {
                'instances': [
                    {'instId': 'a__L1', 'loadId': 'a', 'customWeeks': [2]},
                    {'instId': 'week-one-a__L1', 'loadId': 'week-one-a',
                     'customWeeks': [2]},
                ],
                'unplaced': ['a__L1', 'week-one-a__L1'],
            },
        }

        result = candidate_clusters(data)

        self.assertEqual([row['load_ids'] for row in result], [['a', 'b']])
        self.assertEqual(result[0]['common_future_keys'], ['2:1'])

    def test_candidate_analysis_can_enable_remote_for_later_courses(self):
        a = self.load('a', canBeRemote=False, format='inperson')
        b = self.load('b', group='g2b', canBeRemote=False, format='inperson')
        data = {
            'groups': list(self.groups.values()), 'subjects': list(self.subjects.values()),
            'teachers': list(self.teachers.values()),
            'lessonTypes': list(self.lesson_types.values()), 'loads': [a, b],
            'schedule': {
                'instances': [{'instId': 'a__L1', 'loadId': 'a', 'customWeeks': [2]}],
                'unplaced': ['a__L1'],
            },
        }

        self.assertEqual(candidate_clusters(data), [])
        self.assertEqual(candidate_clusters(data, allow_enable_remote=True)[0]['load_ids'],
                         ['a', 'b'])

    def test_extracts_only_selected_future_layer_and_conserves_weekly_pairs(self):
        loads = [
            self.load('target', weeklyPairs={'1': 1, '2': 2, '3': 1}),
            self.load('donor', group='g2b', weeklyPairs={'1': 1, '2': 2, '3': 1}),
        ]
        data = {'loads': loads}

        result = extract_remote_stream_rows(
            data, target_load_id='target', donor_load_id='donor',
            weeks=[2], stream_tag='case1', units=1,
        )

        by_id = {row['id']: row for row in data['loads']}
        self.assertEqual(by_id['target']['weeklyPairs'], {'1': 1, '2': 1, '3': 1})
        self.assertEqual(by_id['donor']['weeklyPairs'], {'1': 1, '2': 1, '3': 1})
        target_clone = by_id[result['target_clone_id']]
        donor_clone = by_id[result['donor_clone_id']]
        self.assertEqual(target_clone['weeklyPairs'], {'2': 1})
        self.assertEqual(donor_clone['weeklyPairs'], {'2': 1})
        self.assertEqual(target_clone['remoteSubgroupLoadIds'], [donor_clone['id']])
        self.assertEqual(donor_clone['remoteSubgroupLoadIds'], [target_clone['id']])
        self.assertEqual(sum(row['weeklyPairs'].get('2', 0) for row in (by_id['target'], target_clone)), 2)
        self.assertEqual(sum(row['weeklyPairs'].get('2', 0) for row in (by_id['donor'], donor_clone)), 2)
        self.assertEqual(by_id['target']['weeklyPairs']['1'], 1)

    def test_extract_rejects_history(self):
        data = {'loads': [self.load('a'), self.load('b', group='g2b')]}
        with self.assertRaisesRegex(ValueError, 'week 1'):
            extract_remote_stream_rows(
                data, target_load_id='a', donor_load_id='b', weeks=[1],
                stream_tag='bad', units=1,
            )

    def test_graft_candidate_uses_placed_highest_layer_for_unplaced_group(self):
        target = self.load('target', weeklyPairs={'2': 1})
        donor = self.load('donor', group='g2b', weeklyPairs={'2': 1})
        data = {
            'groups': list(self.groups.values()), 'subjects': list(self.subjects.values()),
            'teachers': list(self.teachers.values()),
            'lessonTypes': list(self.lesson_types.values()), 'loads': [target, donor],
            'schedule': {
                'instances': [
                    {'instId': 'target__L1', 'loadId': 'target', 'groupId': 'g2a',
                     'subjectId': 's', 'teacherId': 't', 'typeId': 'lecture',
                     'subgroup': 0, 'customWeeks': [2]},
                    {'instId': 'donor__L1', 'loadId': 'donor', 'groupId': 'g2b',
                     'subjectId': 's', 'teacherId': 't', 'typeId': 'lecture',
                     'subgroup': 0, 'customWeeks': [2]},
                ],
                'assignment': {'donor__L1': {'day': 2, 'period': 3, 'roomId': 'r'}},
                'unplaced': ['target__L1'],
            },
        }

        result = graft_candidates(data)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['target_instance'], 'target__L1')
        self.assertEqual(result[0]['donor_instance'], 'donor__L1')
        self.assertEqual(result[0]['weeks'], [2])
        self.assertEqual(result[0]['donor_assignment']['period'], 3)


if __name__ == '__main__':
    unittest.main()
