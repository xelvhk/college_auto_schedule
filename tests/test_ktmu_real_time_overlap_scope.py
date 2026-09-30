import unittest

from scripts.repair_ktmu_real_time_overlaps import build_parser, conflict_week, future_conflicts


class RealTimeOverlapScopeTests(unittest.TestCase):
    def test_week_scope_starts_from_semester_monday(self):
        config = {'semesterStart': '2026-09-01'}
        self.assertEqual(conflict_week(config, ('room', 'r', '2026-09-05', 'a', 'b')), 1)
        self.assertEqual(conflict_week(config, ('room', 'r', '2026-09-07', 'a', 'b')), 2)

    def test_future_filter_preserves_history(self):
        class Engine:
            cfg = {'semesterStart': '2026-09-01'}
        rows = {('room', 'r', '2026-09-05', 'a', 'b'),
                ('room', 'r', '2026-09-07', 'a', 'c')}
        self.assertEqual(future_conflicts(Engine(), rows), {('room', 'r', '2026-09-07', 'a', 'c')})

    def test_cli_accepts_bounded_search_budget(self):
        args = build_parser().parse_args([
            '--storage', 'storage.json', '--report', 'report.json',
            '--candidate', 'candidate.json', '--source', 'App.jsx',
            '--passes', '8', '--max-seconds', '2', '--max-nodes', '5000',
        ])
        self.assertEqual((args.passes, args.max_seconds, args.max_nodes), (8, 2.0, 5000))


if __name__ == '__main__':
    unittest.main()
