import json
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / 'scripts/inspect_ktmu_stand.mjs'
FRONTEND = ROOT / 'tmp/ktmu-local-interface/frontend/src/App.jsx'


class StandDiagnosticTests(unittest.TestCase):
    def invoke(self, source, storage, output):
        return subprocess.run(['node', str(ADAPTER), str(source), str(storage), str(output)],
                              capture_output=True, text=True, timeout=30)

    def test_unknown_source_is_rejected_without_touching_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            source, storage, output = base/'App.jsx', base/'storage.json', base/'report.json'
            source.write_text('throw Error("UI entry must not execute");')
            storage.write_text('{"schedule-data-v2":{}}')
            before = storage.read_bytes()
            result = self.invoke(source, storage, output)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Unknown source boundary', result.stderr)
            self.assertEqual(storage.read_bytes(), before)
            self.assertFalse(output.exists())

    @unittest.skipUnless(FRONTEND.exists(), 'Local upstream checkout is optional')
    def test_counts_recurring_half_group_and_stream_units_without_mutation(self):
        def instance(iid, subgroup, weeks, **extra):
            return {'instId': iid, 'groupId': 'g1', 'subgroup': subgroup,
                    'weekPattern': 'custom', 'customWeeks': weeks, 'format': 'remote', **extra}

        data = {'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-09-20'},
                'groups': [{'id': x, 'name': x} for x in ['g1', 'g2', 'g3']],
                'loads': [], 'teachers': [], 'subjects': [], 'rooms': [], 'curriculumPlan': [],
                'users': [{'login': 'user-must-not-leak'}],
                'schedule': {'instances': [instance('a', 0, [1]), instance('b', 1, [1, 2, 3]),
                                          instance('c', 0, [1, 3], streamGroupIds=['g2', 'g3'])],
                             'assignment': {'a': {'day': 1, 'period': 0}},
                             'unplaced': ['b', 'c'], 'locked': []}}
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            storage, output = base/'storage.json', base/'report.json'
            storage.write_text(json.dumps({'schedule-data-v2': data}))
            before = storage.read_bytes()
            result = self.invoke(FRONTEND, storage, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            stdout = json.loads(result.stdout)
            self.assertEqual(stdout['critical'], 0)
            self.assertEqual(stdout['futureCritical'], 0)
            report = json.loads(output.read_text())
            self.assertEqual(report['summary'], {'total': 8.5, 'placed': 1, 'unplaced': 7.5,
                                                 'instances': 3, 'unplacedInstances': 2})
            self.assertEqual(report['byWeek']['2']['unplaced'], .5)
            self.assertEqual(sum(row['unplaced'] for row in report['byWeek'].values()), 7.5)
            self.assertEqual(storage.read_bytes(), before)
            self.assertNotIn('user-must-not-leak', output.read_text())
            second = self.invoke(FRONTEND, storage, output)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn('Report already exists', second.stderr)


if __name__ == '__main__':
    unittest.main()
