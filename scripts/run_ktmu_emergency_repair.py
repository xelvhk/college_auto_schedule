"""Offline calendar protection + bounded repair, with independent final gates."""
import argparse
import copy
import json
import time
from collections import Counter
from pathlib import Path

from scripts.audit_ktmu_db import audit, lesson_dates, read_db
from scripts.optimize_ktmu_rooms import digest, week_one_fingerprint
from scripts.prepare_ktmu_emergency import save_draft
from scripts.repair_ktmu_bounded import BoundedRepair
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts
from scripts.stabilize_ktmu_import import split_invalid_calendar_tails


def validate_extension(before, after):
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('Protected first week changed')
    if {k:v for k,v in before.items() if k!='schedule'} != {k:v for k,v in after.items() if k!='schedule'}:
        raise ValueError('Reference data changed')
    old, new = before['schedule'], after['schedule']
    if {k:v for k,v in old.items() if k not in ('assignment','unplaced')} != {
            k:v for k,v in new.items() if k not in ('assignment','unplaced')}:
        raise ValueError('Instances/graph/locks changed')
    if old['assignment'].keys() - new['assignment'].keys():
        raise ValueError('Existing assignment removed')
    added = new['assignment'].keys() - old['assignment'].keys()
    if new['unplaced'] != [i for i in old['unplaced'] if i not in added] or added - set(old['unplaced']):
        raise ValueError('Unplaced ledger mismatch')
    patch = {i:a for i,a in new['assignment'].items() if old['assignment'].get(i) != a}
    engine = BoundedRepair(before)
    if patch and engine.validate_patch(patch) is None:
        raise ValueError('Final transaction violates constraints: ' + json.dumps(engine.validation_failure))
    original_audit, final_audit = audit(before), audit(after)
    expected = sum(len(lesson_dates(after['config'], engine.insts[i], new['assignment'][i])) *
                   (.5 if engine.insts[i].get('halfPair') else 1) for i in added)
    if final_audit['summary']['occurrence_pairs'] - original_audit['summary']['occurrence_pairs'] != expected:
        raise ValueError('Dated lesson volume changed unexpectedly')
    for key, rows in final_audit['details'].items():
        previous = original_audit['details'].get(key, [])
        if key in ('daily_max', 'daily_min'):
            signature = lambda r: (r['group'], r['subgroup'], r['date'])
        elif key in ('group_mixed', 'teacher_mixed'):
            signature = lambda r: (r['owner'], r['date'])
        elif key in ('group_overlap', 'teacher_overlap', 'room_overlap'):
            signature = digest
        elif key in ('teacher_unavailable', 'practice', 'group_slot_block', 'group_block', 'room_center', 'room_missing', 'calendar', 'period_range'):
            signature = lambda r: (r['instance'], r['date'])
        else:
            continue
        if len(rows) > len(previous) or set(map(signature, rows)) - set(map(signature, previous)):
            raise ValueError(f'Independent audit regression: {key}')
    old_actual = actual_conflicts(TimeRepair(before))
    new_actual = actual_conflicts(TimeRepair(after))
    if new_actual - old_actual:
        raise ValueError('New overlap in actual bell intervals')
    return {'added_assignments': len(added), 'added_dated_pairs': expected,
            'new_actual_conflicts': 0, 'actual_before': dict(Counter(r[0] for r in old_actual)),
            'actual_after': dict(Counter(r[0] for r in new_actual)),
            'before': original_audit, 'after': final_audit}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--max-seconds', type=float, default=240)
    parser.add_argument('--hold-instance', action='append', default=[])
    args = parser.parse_args()
    if args.output.exists() or args.report.exists():
        raise FileExistsError('Output exists')
    data, source_hash = read_db(args.database)
    original = copy.deepcopy(data)
    calendar_changes = split_invalid_calendar_tails(data)
    baseline = copy.deepcopy(data)
    log = lambda row: print(json.dumps(row, ensure_ascii=False), flush=True)
    log({'calendar_splits': calendar_changes})
    simple = TimeRepair(data)
    simple.protected.update(args.hold_instance)
    moves = simple.run(passes=2, max_seconds=args.max_seconds/3, progress=log)
    log({'simple_moves': len(moves)})
    engine = BoundedRepair(data)
    engine.protected.update(args.hold_instance)
    transactions, attempts = [], []
    for depth in (0, 1, 2):
        deadline = time.monotonic() + args.max_seconds * 2/9
        ids = list(data['schedule']['unplaced'])
        ids += sorted((i for i in data['schedule']['assignment'] if engine.eligible(i) and engine.primary_errors(i)),
                      key=lambda i: (-engine.primary_errors(i), i))
        count, last_log = 0, time.monotonic()
        for iid in ids:
            if time.monotonic() >= deadline:
                break
            if iid in args.hold_instance:
                continue
            patch = engine.find_patch(iid, max_displaced=depth, max_nodes=1000,
                                      max_seconds=min(1.5, max(.001, deadline-time.monotonic())))
            attempt = {'instance': iid, 'depth': depth, **engine.search_stats, 'found': patch is not None}
            attempts.append(attempt)
            if patch:
                transactions.append({'target': iid, 'depth': depth, **engine.commit(patch)})
                count += 1
            if time.monotonic() - last_log > 15:
                log({'depth': depth, 'transactions': count, 'total': len(transactions),
                     'remaining': len(data['schedule']['unplaced'])})
                last_log = time.monotonic()
        log({'depth': depth, 'transactions': count, 'total': len(transactions),
             'remaining': len(data['schedule']['unplaced']), 'stage_done': True})
    for iid in args.hold_instance:
        if (next(i for i in original['schedule']['instances'] if i['instId']==iid) != engine.insts[iid]
                or original['schedule']['assignment'].get(iid) != data['schedule']['assignment'].get(iid)):
            raise ValueError(f'Explicitly held instance changed: {iid}')
    try:
        validation = validate_extension(baseline, data)
    except ValueError as error:
        rejected = args.report.with_name(args.report.stem + '.rejected.json')
        with rejected.open('x', encoding='utf-8') as handle:
            json.dump({'rejected': True, 'error': str(error), 'calendar_splits': calendar_changes,
                       'simple_moves': moves, 'transactions': transactions, 'attempts': attempts,
                       'candidate_schedule': data['schedule']}, handle, ensure_ascii=False)
        raise
    report = {'source': str(args.database.resolve()), 'source_sha256': source_hash,
              'output': str(args.output.resolve()), 'calendar_splits': calendar_changes,
              'simple_moves': moves, 'transactions': transactions, 'attempts': attempts,
              'held_instances': args.hold_instance, 'validation': validation,
              'week_one_sha256': week_one_fingerprint(data),
              'warning': 'Local draft only; the held remote assembly remains incompatible with site normalization.'}
    save_draft(args.database, args.output, data, source_hash)
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    log({'output': report['output'], 'simple_moves': len(moves), 'transactions': len(transactions),
         'added_assignments': validation['added_assignments'], 'before': validation['before']['summary'],
         'after': validation['after']['summary'], 'new_actual_conflicts': validation['new_actual_conflicts']})


if __name__ == '__main__':
    main()
