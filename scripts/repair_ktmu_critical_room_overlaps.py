"""Prepare a bounded room-only repair for repeated future bell-time overlaps."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from collections import Counter
from pathlib import Path

from scripts.audit_ktmu_db import audit
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import verify_room_only_change, week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_real_time_overlaps import future_conflicts
from scripts.repair_ktmu_stand_rooms import fixed_room_patch
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


def parse_forced_room(value: str) -> tuple[str, str]:
    instance_id, separator, room_id = value.partition('=')
    if not separator or not instance_id or not room_id:
        raise argparse.ArgumentTypeError('Expected INSTANCE_ID=ROOM_ID')
    return instance_id, room_id


def build_candidate(data: dict, forced_rooms: dict[str, str], source: Path) -> tuple[dict, dict]:
    before = copy.deepcopy(data)
    before_engine = TimeRepair(before)
    before_all = actual_conflicts(before_engine)
    before_future = future_conflicts(before_engine, before_all)

    after = copy.deepcopy(before)
    patch = fixed_room_patch(after, forced_rooms)
    if not patch:
        raise ValueError('Room repair produced no changes')
    after['schedule']['assignment'].update(patch)
    verify_room_only_change(before, after)
    after['schedule']['locked'] = list(after['schedule'].get('locked', [])) + sorted(
        set(patch) - set(after['schedule'].get('locked', []))
    )

    after_engine = TimeRepair(after)
    after_all = actual_conflicts(after_engine)
    after_future = future_conflicts(after_engine, after_all)
    if after_all - before_all:
        raise ValueError('Room repair creates a new real-time conflict')
    if len(after_future) >= len(before_future):
        raise ValueError('Room repair does not reduce future real-time conflicts')

    normalized = normalize_schedule(after, source)
    normalized_again = normalize_schedule(normalized, source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized['schedule'][field] != after['schedule'][field]:
            raise ValueError(f'Site normalizer changes candidate {field}')
        if normalized_again['schedule'][field] != normalized['schedule'][field]:
            raise ValueError(f'Site normalizer is not idempotent for candidate {field}')
    after['schedule'] = normalized['schedule']

    final_engine = TimeRepair(after)
    final_all = actual_conflicts(final_engine)
    final_future = future_conflicts(final_engine, final_all)
    if final_all - before_all or len(final_future) >= len(before_future):
        raise ValueError('Normalization regressed the room repair')
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')

    before_audit = audit(before)
    after_audit = audit(after)
    for key, rows in after_audit['details'].items():
        if len(rows) > len(before_audit['details'].get(key, [])):
            raise ValueError(f'Audit regression: {key}')

    maps = {
        key: {row['id']: row for row in before.get(key, [])}
        for key in ('groups', 'subjects', 'rooms')
    }
    instances = {row['instId']: row for row in before['schedule']['instances']}
    report = {
        'scope': 'Local room-only repair; future weeks only; no time, format, load or reference changes.',
        'forced_rooms': forced_rooms,
        'changes': [
            {
                'instance': iid,
                'group': maps['groups'].get(instances[iid].get('groupId'), {}).get('name', ''),
                'subject': maps['subjects'].get(instances[iid].get('subjectId'), {}).get('name', ''),
                'weeks': instances[iid].get('customWeeks', []),
                'old_room': maps['rooms'].get(before['schedule']['assignment'][iid].get('roomId'), {}).get('name', ''),
                'new_room': maps['rooms'].get(assignment.get('roomId'), {}).get('name', ''),
                'day': assignment.get('day'),
                'period': int(assignment.get('period', 0)) + 1,
            }
            for iid, assignment in sorted(patch.items())
        ],
        'future_real_time_conflicts_before': len(before_future),
        'future_real_time_conflicts_after': len(final_future),
        'all_real_time_conflicts_before': len(before_all),
        'all_real_time_conflicts_after': len(final_all),
        'removed_by_kind': dict(Counter(row[0] for row in before_all - final_all)),
        'new_real_time_conflicts': 0,
        'week_one_sha256': week_one_fingerprint(after),
        'normalization_schedule_stable': True,
        'before_audit': before_audit['summary'],
        'after_audit': after_audit['summary'],
        'applied_to_site': False,
    }
    return after, report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--force', action='append', type=parse_forced_room, required=True,
                        metavar='INSTANCE_ID=ROOM_ID')
    args = parser.parse_args()
    if args.candidate.exists() or args.report.exists():
        raise FileExistsError('Output already exists')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    forced_rooms = dict(args.force)
    if len(forced_rooms) != len(args.force):
        raise ValueError('Duplicate forced instance')
    after, report = build_candidate(store['schedule-data-v2'], forced_rooms, args.source)
    report['before_storage_sha256'] = hashlib.sha256(raw).hexdigest()
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({key: value for key, value in report.items() if key not in ('before_audit', 'after_audit')},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
