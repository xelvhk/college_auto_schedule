"""Place a bounded batch of future unplaced lessons with atomic short chains."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import time
from collections import Counter
from pathlib import Path

from scripts.audit_ktmu_db import audit, participants
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_bounded import BoundedRepair
from scripts.repair_ktmu_remote_pending import group_course, pair_units
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts
from scripts.run_ktmu_emergency_repair import validate_extension


def repair_future_unplaced(
        data, *, limit=10, max_depth=2, max_seconds=120,
        per_search_seconds=.75, max_nodes=2500):
    """Mutate ``data`` only through fully validated depth-0..2 transactions."""
    if limit < 1:
        raise ValueError('Placement limit must be positive')
    if max_depth not in (0, 1, 2):
        raise ValueError('Only depths 0–2 are supported')
    if max_seconds <= 0 or per_search_seconds <= 0 or max_nodes < 1:
        raise ValueError('Search budgets must be positive')

    engine = BoundedRepair(data)
    loads = engine.maps['loads']
    pending = [iid for iid in engine.s.get('unplaced', [])
               if iid in engine.insts
               and 1 not in (engine.insts[iid].get('customWeeks') or [])]
    pending.sort(key=lambda iid: (-pair_units(engine.insts[iid], loads), iid))
    deadline = time.monotonic() + max_seconds
    attempts = Counter()
    transactions = []

    for depth in range(max_depth + 1):
        for iid in pending:
            if len(transactions) >= limit or time.monotonic() >= deadline:
                break
            if iid not in engine.s.get('unplaced', []) or not engine.eligible(iid):
                continue
            attempts[f'attempted_depth_{depth}'] += 1
            remaining = deadline - time.monotonic()
            patch = engine.find_patch(
                iid, max_displaced=depth, max_nodes=max_nodes,
                max_seconds=min(per_search_seconds, max(.001, remaining)),
            )
            attempts[f'limited_depth_{depth}'] += int(
                bool(engine.search_stats.get('limited')))
            if not patch:
                continue
            result = engine.commit(patch)
            changed = sorted(patch)
            # Freeze every accepted transaction before searching for the next
            # one, so later successes cannot silently rewrite earlier ones.
            engine.protected.update(changed)
            attempts[f'placed_depth_{depth}'] += 1
            transactions.append({
                'target': iid,
                'depth': depth,
                'score': result['score'],
                'changes': result['changes'],
            })
        if len(transactions) >= limit or time.monotonic() >= deadline:
            break

    changed_ids = sorted({row['instance'] for transaction in transactions
                          for row in transaction['changes']})
    locked = list(engine.s.get('locked', []))
    engine.s['locked'] = locked + sorted(set(changed_ids) - set(locked))
    return {
        'placed_targets': [row['target'] for row in transactions],
        'changed_ids': changed_ids,
        'transactions': transactions,
        'search': dict(attempts),
        'time_limited': time.monotonic() >= deadline,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--max-depth', type=int, choices=(0, 1, 2), default=2)
    parser.add_argument('--max-seconds', type=float, default=120)
    parser.add_argument('--per-search-seconds', type=float, default=.75)
    parser.add_argument('--max-nodes', type=int, default=2500)
    return parser


def main():
    args = build_parser().parse_args()
    if args.report.exists() or args.candidate.exists():
        raise FileExistsError('Output already exists')

    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after = copy.deepcopy(before)
    before_audit = audit(before)
    before_conflicts = actual_conflicts(TimeRepair(before))
    before_assignments = set(before['schedule']['assignment'])
    before_unplaced = list(before['schedule']['unplaced'])

    result = repair_future_unplaced(
        after, limit=args.limit, max_depth=args.max_depth,
        max_seconds=args.max_seconds,
        per_search_seconds=args.per_search_seconds,
        max_nodes=args.max_nodes,
    )
    placed = set(result['placed_targets'])
    if not placed:
        raise ValueError('Search found no safe future placement')

    # The shared validator expects locks to be unchanged. Validate an otherwise
    # identical view first, then separately require the new locks below.
    validation_view = copy.deepcopy(after)
    validation_view['schedule']['locked'] = copy.deepcopy(
        before['schedule'].get('locked', []))
    validation = validate_extension(before, validation_view)
    if set(after['schedule']['assignment']) - before_assignments != placed:
        raise ValueError('Unexpected assignment set before normalization')
    if after['schedule']['unplaced'] != [iid for iid in before_unplaced
                                         if iid not in placed]:
        raise ValueError('Unexpected unplaced ledger before normalization')
    if not set(result['changed_ids']) <= set(after['schedule'].get('locked', [])):
        raise ValueError('Changed transaction is not locked')

    normalized = normalize_schedule(after, args.source)
    normalized_again = normalize_schedule(normalized, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized_again['schedule'][field] != normalized['schedule'][field]:
            raise ValueError(f'Site normalizer is not idempotent for {field}')
    after['schedule'] = normalized['schedule']

    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed during site normalization')
    if set(after['schedule']['assignment']) - before_assignments != placed:
        raise ValueError('Site normalizer changed the placement set')
    if after['schedule']['unplaced'] != [iid for iid in before_unplaced
                                         if iid not in placed]:
        raise ValueError('Site normalizer changed the unplaced ledger')
    for transaction in result['transactions']:
        for change in transaction['changes']:
            iid = change['instance']
            if after['schedule']['assignment'].get(iid) != change['after']:
                raise ValueError(f'Site normalizer changed assignment {iid}')
    if not set(result['changed_ids']) <= set(after['schedule'].get('locked', [])):
        raise ValueError('Site normalizer removed a transaction lock')

    final_conflicts = actual_conflicts(TimeRepair(after))
    if final_conflicts - before_conflicts:
        raise ValueError('New real-time conflict after normalization')
    after_audit = audit(after)
    guarded = ('practice', 'room_center', 'teacher_unavailable',
               'teacher_overlap', 'room_overlap', 'daily_max', 'daily_min',
               'group_mixed', 'teacher_mixed', 'hours')
    regressions = {
        key: (before_audit['summary'][key], after_audit['summary'][key])
        for key in guarded
        if after_audit['summary'][key] > before_audit['summary'][key]
    }
    if regressions:
        raise ValueError(f'Audit regression after normalization: {regressions}')

    groups = {row['id']: row for row in after['groups']}
    loads = {row['id']: row for row in after['loads']}
    subjects = {row['id']: row['name'] for row in after['subjects']}
    rooms = {row['id']: row['name'] for row in after['rooms']}
    insts = {row['instId']: row for row in after['schedule']['instances']}
    target_rows = []
    for transaction in result['transactions']:
        inst = insts[transaction['target']]
        assignment = after['schedule']['assignment'][transaction['target']]
        target_rows.append({
            'instance': transaction['target'],
            'depth': transaction['depth'],
            'subject': subjects[inst['subjectId']],
            'groups': [groups[gid]['name'] for gid in participants(inst, loads)],
            'courses': sorted({group_course(groups[gid])
                               for gid in participants(inst, loads)}),
            'format': inst.get('format', 'inperson'),
            'weeks': inst.get('customWeeks') or [],
            'pair_units': pair_units(inst, loads),
            'day': assignment['day'] + 1,
            'period': assignment['period'] + 1,
            'room': rooms.get(assignment.get('roomId')),
        })

    report = {
        'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
        'week_one_sha256': week_one_fingerprint(after),
        'normalization_schedule_stable': True,
        'new_real_time_conflicts': 0,
        'before_audit': before_audit['summary'],
        'after_audit': after_audit['summary'],
        'unplaced_before': len(before_unplaced),
        'unplaced_after': len(after['schedule']['unplaced']),
        'placed_target_count': len(placed),
        'placed_group_pair_units': sum(row['pair_units'] for row in target_rows),
        'targets': target_rows,
        'transactions': result['transactions'],
        'search': result['search'],
        'time_limited': result['time_limited'],
        'validation': {
            'added_assignments': validation['added_assignments'],
            'added_dated_pairs': validation['added_dated_pairs'],
            'actual_before': validation['actual_before'],
            'actual_after': validation['actual_after'],
        },
        'scope': ('Local future weeks only. Formats, loads, references and first week '
                  'are unchanged; each accepted chain moves at most two blockers.'),
        'applied_to_site': False,
    }
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({key: value for key, value in report.items()
                      if key not in ('transactions',)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
