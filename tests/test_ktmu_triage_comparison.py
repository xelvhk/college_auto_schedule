import copy
import unittest


class TriageComparisonTests(unittest.TestCase):
    def test_materializes_readonly_candidate_without_changing_source(self):
        from scripts.compare_ktmu_triage import build_candidate
        source = {'schedule': {'instances': [{'instId': 'a'}, {'instId': 'b'}],
                               'assignment': {'a': {'period': 0}}, 'unplaced': ['b']}}
        proposal = {'addedAssignment': {'b': {'period': 1}}, 'remainingUnplaced': [],
                    'assignmentAfterDryRun': {'a': {'period': 0}, 'b': {'period': 1}}}
        old = copy.deepcopy(source)
        result = build_candidate(source, proposal)
        self.assertEqual(source, old)
        self.assertEqual(len(result['schedule']['assignment']), 2)

    def test_rejects_proposal_that_silently_loses_existing_assignment(self):
        from scripts.compare_ktmu_triage import build_candidate
        source = {'schedule': {'instances': [{'instId': 'a'}], 'assignment': {'a': {}}, 'unplaced': []}}
        proposal = {'addedAssignment': {}, 'remainingUnplaced': ['a'], 'assignmentAfterDryRun': {}}
        with self.assertRaises(ValueError): build_candidate(source, proposal)

    def test_rejects_orphan_ids(self):
        from scripts.compare_ktmu_triage import build_candidate
        source = {'schedule': {'instances': [], 'assignment': {}, 'unplaced': []}}
        proposal = {'addedAssignment': {'unknown': {}}, 'remainingUnplaced': [], 'assignmentAfterDryRun': {'unknown': {}}}
        with self.assertRaises(ValueError): build_candidate(source, proposal)
