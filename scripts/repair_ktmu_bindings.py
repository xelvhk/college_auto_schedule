"""Apply explicitly approved future room-binding exceptions, in an offline copy."""
from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import sqlite3
import time
from collections import Counter
from pathlib import Path

from scripts.analyze_ktmu_residuals import residuals
from scripts.audit_ktmu_db import audit, participants, read_db
from scripts.optimize_ktmu_rooms import binding_room_issues, campus, first_week_ids, optimize_rooms, week_one_fingerprint
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts, validate


def finalize_manual_exceptions(before, after, approved):
    """Use the site's existing manual assignment + lock representation."""
    maps = {key: {r['id']: r for r in before.get(key, [])}
            for key in ('groups', 'rooms', 'teachers', 'subjects', 'loads')}
    protected = first_week_ids(before) | set(before['schedule'].get('locked', []))
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    applied = []
    for inst in after['schedule']['instances']:
        iid = inst['instId']
        old = before['schedule']['assignment'].get(iid)
        new = after['schedule']['assignment'].get(iid)
        if old == new:
            continue
        if not old or not new or iid in protected:
            raise ValueError('Protected, new or missing placement')
        if inst.get('format') == 'remote':
            continue
        room = maps['rooms'].get(new.get('roomId'))
        if not room or campus(room) != campus(maps['rooms'].get(old.get('roomId'), {})):
            raise ValueError('Unknown room or changed campus')
        if str(room.get('name', '')).startswith(('В-', 'С-')) and not room.get('isExternal'):
            raise ValueError('Ambiguous building')
        capacity = 0
        for gid, sgs in participants(inst, maps['loads']).items():
            group = maps['groups'].get(gid, {})
            size, count = int(group.get('students') or 0), max(1, int(group.get('subgroupCount') or 2))
            capacity += size if 0 in sgs else min(size, math.ceil(size / count) * len(sgs))
        effective = {**inst, 'requiredCapacity': max(capacity, inst.get('requiredCapacity') or 0)}
        args = (room, maps['subjects'].get(inst['subjectId'], {}), effective,
                maps['loads'].get(inst.get('loadId'), {}), maps['teachers'].get(inst.get('teacherId'), {}))
        if binding_room_issues(*args, override=iid in approved):
            raise ValueError(f'Room requirements violated: {iid}')
        if binding_room_issues(*args):
            applied.append(iid)
    applied.sort()
    after['schedule']['locked'] = list(before['schedule'].get('locked', [])) + applied
    return applied


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--approve-conflicting-bindings', action='store_true', required=True)
    parser.add_argument('--max-seconds', type=float, default=180)
    args = parser.parse_args()
    if any(p.exists() for p in (args.output, args.report, args.report.with_suffix('.csv'))):
        raise FileExistsError('Output exists')
    data, source_hash = read_db(args.database)
    original = copy.deepcopy(data)
    before = audit(data)
    diagnosis = residuals(data)
    approved = {r['instance'] for r in diagnosis['room_input_blockers']
                if r['cause'] == 'binding_conflicts_with_subject_or_capacity'}
    print(json.dumps({'approved_ids': len(approved)}), flush=True)
    old_actual = actual_conflicts(TimeRepair(data))
    rooms = optimize_rooms(data, seconds_per_slot=4, binding_override_ids=approved,
                           progress=lambda r: print(json.dumps({'rooms': r}), flush=True))
    engine = TimeRepair(data, binding_override_ids=approved)
    moves = engine.run(passes=10, max_seconds=args.max_seconds,
                       progress=lambda r: print(json.dumps({'times': r}), flush=True))
    after = audit(data)
    validate(original, data, before, after)
    new_actual = actual_conflicts(TimeRepair(data))
    if new_actual - old_actual:
        raise ValueError('New actual-time conflict')
    applied = finalize_manual_exceptions(original, data, approved)
    if week_one_fingerprint(original) != week_one_fingerprint(data):
        raise ValueError('First week changed while adding manual locks')
    changed = [i for i in data['schedule']['instances'] if data['schedule']['assignment'].get(i['instId'])
               != original['schedule']['assignment'].get(i['instId'])]
    if read_db(args.database)[1] != source_hash:
        raise ValueError('Source changed')
    with args.output.open('xb'):
        pass
    with sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True) as source:
        with sqlite3.connect(args.output) as dest:
            source.backup(dest)
            dest.execute('UPDATE kv_store SET value_json=?, updated_at=? WHERE key=?',
                         (json.dumps(data, ensure_ascii=False), time.time(), 'schedule-data-v2'))
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite integrity error')
    if read_db(args.output)[0] != data:
        raise ValueError('Read-back mismatch')
    report = {'source': str(args.database.resolve()), 'source_sha256': source_hash,
              'output': str(args.output.resolve()), 'approved_binding_ids': sorted(approved),
              'manual_binding_exception_ids': applied, 'before': before, 'after': after,
              'room_solver': rooms, 'time_moves': moves, 'unique_changed': len(changed),
              'week_one_sha256': week_one_fingerprint(data),
              'actual_conflicts': {'before': dict(Counter(r[0] for r in old_actual)),
                                   'after': dict(Counter(r[0] for r in new_actual)), 'new': 0},
              'scope': 'User-approved weeks 2+ binding exceptions only. No global binding, room fact, subject, load, week or hour changes. Existing manual assignment + lock storage.',
              'warning': 'Offline draft. Production publication metadata and import normalization still need verification.'}
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    room_names = {r['id']: r['name'] for r in data['rooms']}
    group_names = {r['id']: r['name'] for r in data['groups']}
    subjects = {r['id']: r['name'] for r in data['subjects']}
    with args.report.with_suffix('.csv').open('x', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle, delimiter=';')
        writer.writerow(['ID', 'Группа', 'Предмет', 'Недели', 'Было: день/пара/кабинет',
                         'Стало: день/пара/кабинет', 'Ручное исключение закрепления'])
        label = lambda a: f"{a['day'] + 1}/{a['period'] + 1}/{room_names.get(a.get('roomId'), 'ДО')}"
        for inst in changed:
            iid = inst['instId']
            writer.writerow([iid, group_names[inst['groupId']], subjects[inst['subjectId']],
                             ','.join(map(str, inst['customWeeks'])), label(original['schedule']['assignment'][iid]),
                             label(data['schedule']['assignment'][iid]), 'да' if iid in applied else 'нет'])
    print(json.dumps({'before': before['summary'], 'after': after['summary'], 'unique_changed': len(changed),
                      'manual_exceptions': len(applied), 'actual_conflicts': report['actual_conflicts']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
