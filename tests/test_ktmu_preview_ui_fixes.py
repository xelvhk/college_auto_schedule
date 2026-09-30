import json
import subprocess
import unittest
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1]/'tmp/ktmu-local-interface/frontend/src/App.jsx'


@unittest.skipUnless(FRONTEND.exists(), 'Optional local frontend checkout')
class PreviewUIFixTests(unittest.TestCase):
    def call(self, expression, data):
        program = '''const fs=require('fs'),vm=require('vm');
const p=JSON.parse(fs.readFileSync(0,'utf8')), source=fs.readFileSync(p.source,'utf8');
const a=source.indexOf('const uid ='),b=source.indexOf('/* ============================== generic table');
const ctx=vm.createContext({data:p.data,performance});
vm.runInContext(source.slice(a,b),ctx);
process.stdout.write(JSON.stringify(vm.runInContext(p.expression,ctx)));'''
        result = subprocess.run(['node', '-e', program], input=json.dumps(
            {'source': str(FRONTEND), 'expression': expression, 'data': data}),
            text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_weight_uses_actual_instance_not_global_stream_members(self):
        data = {'loads': [{'id': 'l1', 'groupId': 'g1', 'subgroup': 1,
                           'streamGroupIds': ['g2'], 'streamId': 'shared'},
                          {'id': 'l2', 'groupId': 'g2', 'subgroup': 0, 'streamId': 'shared'}],
                'inst': {'loadId': 'l1', 'groupId': 'g1', 'subgroup': 0}}
        self.assertEqual(self.call('diagnosticPairWeight(data,data.inst)', data), .5)

    def test_two_subgroups_are_one_group_and_half_pair_keeps_duration(self):
        data = {'loads': [], 'inst': {'groupId': 'g1', 'subgroup': 1, 'halfPair': True,
            'streamParticipants': [{'groupId': 'g1', 'subgroup': 2}, {'groupId': 'g2', 'subgroup': 0}]}}
        self.assertEqual(self.call('diagnosticPairWeight(data,data.inst)', data), 1)

    def test_first_week_is_separate_history_not_removed(self):
        data = {'config': {'semesterStart': '2026-09-01', 'semesterEnd': '2026-12-21'},
                'rows': [{'date': '2026-09-05', 'severity': 'critical'},
                         {'date': '2026-09-07', 'severity': 'critical'},
                         {'severity': 'warning'}]}
        result = self.call('partitionDiagnosticConflicts(data.config,data.rows)', data)
        self.assertEqual(result['archived'], data['rows'][:1])
        self.assertEqual(result['active'], data['rows'][1:])

    def test_conflict_interval_uses_real_group_bells(self):
        data = {'config': {'semesterStart': '2026-09-01',
                           'periodTimes': ['08:30–10:00', '10:10–11:40']},
                'groups': [{'id': 'g', 'dayPeriodTimes': {'0': ['09:00–10:30', '10:40–12:10']}}],
                'loads': [],
                'o': {'date': '2026-09-07', 'a': {'day': 0, 'period': 0},
                      'inst': {'groupId': 'g'}}}
        self.assertEqual(self.call('diagnosticOccurrenceInterval(data,data.o)', data),
                         {'start': 540, 'end': 630, 'label': '09:00–10:30'})

    def test_no_unqualified_all_good_claim_in_schedule(self):
        self.assertFalse('Все пары размещены без накладок.' in FRONTEND.read_text(),
                         'An empty view selection must not certify the timetable')

    def test_curriculum_hours_count_each_stream_graph_once_per_group(self):
        data = {
            'groups': [
                {'id': 'g1', 'specialtyId': 'spec', 'educationBase': '9', 'curriculumSemester': 1},
                {'id': 'g2', 'specialtyId': 'spec', 'educationBase': '9', 'curriculumSemester': 1},
            ],
            'curriculumPlan': [{
                'id': 'plan', 'specialtyId': 'spec', 'educationBase': '9',
                'semesterNumber': 1, 'subjectId': 'subject', 'lessonTypeId': 'type',
                'totalHours': 16,
            }],
            'loads': [
                {'id': 'l1', 'groupId': 'g1', 'subjectId': 'subject', 'typeId': 'type',
                 'teacherId': 'teacher', 'format': 'inperson', 'subgroup': 0,
                 'streamId': 'shared', 'streamGroupIds': ['g2'],
                 'weeklyPairs': {'2': 1, '4': 1, '6': 1, '8': 1, '10': 1, '12': 1}},
                {'id': 'l2', 'groupId': 'g2', 'subjectId': 'subject', 'typeId': 'type',
                 'teacherId': 'teacher', 'format': 'inperson', 'subgroup': 0,
                 'streamId': 'shared', 'streamGroupIds': ['g1'],
                 'weeklyPairs': {'2': 1, '4': 1, '6': 1, '8': 1, '10': 1, '12': 1,
                                 '14': 1, '16': 1}},
            ],
        }
        result = self.call(
            '["g1","g2"].map((group)=>canonicalGroupPlanLoadHours(data,group,"subject","type"))',
            data,
        )
        self.assertEqual(result, [12, 16])


if __name__ == '__main__':
    unittest.main()
