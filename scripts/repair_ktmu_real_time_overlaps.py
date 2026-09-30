"""Repair a bounded subset of future cross-period bell-time overlaps."""
import argparse
import copy
import hashlib
import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from scripts.audit_ktmu_db import audit
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_bounded import BoundedRepair
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


def conflict_week(config, conflict):
    start = date.fromisoformat(config['semesterStart'])
    monday = start - timedelta(days=start.weekday())
    return (date.fromisoformat(conflict[2]) - monday).days // 7 + 1


def future_conflicts(engine, rows=None):
    rows = actual_conflicts(engine) if rows is None else rows
    return {row for row in rows if conflict_week(engine.cfg, row) > 1}


class OverlapRepair(BoundedRepair):
    def validate_patch(self, patch):
        score = super().validate_patch(patch)
        if score is not None:
            return score
        # The base validator already rejected every constraint regression. A
        # score-neutral move is useful when it removes a real-time overlap.
        if self.validation_failure is None and set(patch) & self.conflict_ids:
            return 1
        return None


def repair_overlaps(data, *, passes=4, max_seconds=.15, max_nodes=400):
    engine = OverlapRepair(data)
    original = future_conflicts(engine)
    changes = []
    for _ in range(passes):
        current = future_conflicts(engine)
        degree = Counter(iid for row in current for iid in row[3:])
        engine.conflict_ids = set(degree)
        progressed = False
        for iid, _ in degree.most_common():
            if not engine.eligible(iid):
                continue
            patch = engine.find_patch(iid, max_displaced=2, max_nodes=max_nodes,
                                      max_seconds=max_seconds)
            if not patch:
                continue
            before = len(future_conflicts(engine))
            result = engine.commit(patch)
            after = len(future_conflicts(engine))
            if after >= before:
                raise ValueError('Accepted overlap patch did not improve the target')
            changes.extend(result['changes'])
            progressed = True
        if not progressed:
            break
    changed_ids = {row['instance'] for row in changes}
    engine.s['locked'] = list(engine.s.get('locked', [])) + sorted(
        changed_ids - set(engine.s.get('locked', [])))
    remaining = future_conflicts(engine)
    return {'changes': changes, 'before': original, 'after': remaining}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--passes', type=int, default=4)
    parser.add_argument('--max-seconds', type=float, default=.15)
    parser.add_argument('--max-nodes', type=int, default=400)
    return parser


def main():
    args = build_parser().parse_args()
    if args.report.exists() or args.candidate.exists():
        raise FileExistsError('Output already exists')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after = copy.deepcopy(before)
    before_all = actual_conflicts(TimeRepair(before))
    result = repair_overlaps(after, passes=args.passes,
                             max_seconds=args.max_seconds,
                             max_nodes=args.max_nodes)
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    after_all = actual_conflicts(TimeRepair(after))
    if after_all - before_all:
        raise ValueError('New real-time conflict')
    normalized = normalize_schedule(after, args.source)
    normalized_again = normalize_schedule(normalized, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized_again['schedule'][field] != normalized['schedule'][field]:
            raise ValueError(f'Site normalizer is not idempotent for candidate {field}')
    after['schedule'] = normalized['schedule']
    final_all = actual_conflicts(TimeRepair(after))
    if final_all - before_all or week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('Normalization regressed protected constraints')
    report = {
        'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
        'week_one_sha256': week_one_fingerprint(after),
        'future_real_time_conflicts_before': len(result['before']),
        'future_real_time_conflicts_after': len(future_conflicts(TimeRepair(after), final_all)),
        'all_real_time_conflicts_before': len(before_all),
        'all_real_time_conflicts_after': len(final_all),
        'new_real_time_conflicts': 0,
        'normalization_schedule_stable': True,
        'search_budget': {
            'passes': args.passes,
            'max_seconds_per_search': args.max_seconds,
            'max_nodes_per_search': args.max_nodes,
        },
        'before_audit': audit(before)['summary'], 'after_audit': audit(after)['summary'],
        'assignment_changes': result['changes'],
        'applied_to_site': False,
    }
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != 'assignment_changes'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
