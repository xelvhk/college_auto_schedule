"""Joint room-only repair of a KTMU export, preserving week one and all times.

Every lesson can keep its original room as an explicit legacy exception. Every
new choice must meet all known room rules. No new room collision is permitted.
Existing collisions are not a licence to increase room occupancy. Independent
weekday/period models include every occurrence of the corresponding lessons.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from itertools import combinations
from pathlib import Path

from ortools.sat.python import cp_model

from scripts.audit_ktmu_db import (
    audit, lesson_dates, occurrences, participants, read_db, room_ids,
    room_issues, write_changes_csv,
)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def first_week_ids(data):
    parity = data['config'].get('weekParityOverrides', {}).get('1', 'odd')
    return {i['instId'] for i in data['schedule']['instances']
            if (1 in i.get('customWeeks', []) if i.get('weekPattern') == 'custom'
                else i.get('weekPattern', 'all') in ('all', '', parity))}


def week_one_fingerprint(data):
    ids = first_week_ids(data)
    schedule = data['schedule']
    # Include all records sharing these IDs, not just the last duplicate.
    return digest({
        'instances': [i for i in schedule['instances'] if i['instId'] in ids],
        'assignment': {k: v for k, v in schedule['assignment'].items() if k in ids},
        'locked': [i for i in schedule.get('locked', []) if i in ids],
        'unplaced': [i for i in schedule.get('unplaced', []) if i in ids],
        'substitutions': [s for s in data.get('substitutions', []) if s.get('instId') in ids],
    })


def verify_room_only_change(before, after):
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    for key in before.keys() | after.keys():
        if key != 'schedule' and before.get(key) != after.get(key):
            raise ValueError(f'Non-schedule data changed: {key}')
    old, new = before['schedule'], after['schedule']
    for key in old.keys() | new.keys():
        if key != 'assignment' and old.get(key) != new.get(key):
            raise ValueError(f'Schedule metadata/instances changed: {key}')
    if old['assignment'].keys() != new['assignment'].keys():
        raise ValueError('Assignments added or removed')
    for iid, a in new['assignment'].items():
        if {k: v for k, v in a.items() if k != 'roomId'} != {
                k: v for k, v in old['assignment'][iid].items() if k != 'roomId'}:
            raise ValueError(f'Non-room assignment change: {iid}')


def campus(room):
    # Preserve the previous conservative distinction between external buildings.
    return str(room.get('name', '')).split('-')[0] if room.get('isExternal') else 'internal'


def bell_interval(config, group, day, period, dt):
    start = date.fromisoformat(config['semesterStart'])
    monday = start - timedelta(days=start.weekday())
    week = (date.fromisoformat(dt) - monday).days // 7 + 1
    parity = config.get('weekParityOverrides', {}).get(str(week), 'odd' if week % 2 else 'even')
    base = config.get('periodTimes', [])
    custom = group.get('dayPeriodTimesByParity', {}).get(parity, {}).get(str(day), [])
    if not any(str(x or '').strip() for x in custom):
        custom = group.get('dayPeriodTimes', {}).get(str(day), [])
    times = custom if any(str(x or '').strip() for x in custom) else base
    get = lambda values: values[period] if 0 <= period < len(values) else ''
    value = get(times) or get(base)
    if dt in config.get('shortenedDates', []):
        value = get(config.get('shortenedPeriodTimes', [])) or value
    match = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})\s*', value)
    if not match:
        raise ValueError(f'Unknown bell interval: {dt}, period {period}, {value!r}')
    h1, m1, h2, m2 = map(int, match.groups())
    begin, end = h1 * 60 + m1, h2 * 60 + m2
    if not (0 <= h1 < 24 and 0 <= h2 < 24 and 0 <= m1 < 60 and 0 <= m2 < 60 and begin < end):
        raise ValueError('Invalid bell interval')
    return begin, end


def physical_room_collisions(data):
    groups = {g['id']: g for g in data.get('groups', [])}
    loads = {l['id']: l for l in data.get('loads', [])}
    buckets = defaultdict(list)
    for dt, inst, a in occurrences(data):
        if inst.get('format') == 'remote':
            continue
        intervals = [bell_interval(data['config'], groups.get(gid, {}), a['day'], a['period'], dt)
                     for gid in participants(inst, loads)]
        begin = min(x[0] for x in intervals)
        end = max(x[1] for x in intervals)
        for rid in room_ids(a):
            buckets[(dt, rid)].append((begin, end, inst['instId']))
    result = set()
    for (dt, rid), entries in buckets.items():
        ordered = sorted(entries)
        for index, (begin, end, iid) in enumerate(ordered):
            for next_begin, _, other in ordered[index + 1:]:
                if next_begin >= end:
                    break
                if iid != other:
                    result.add((dt, rid, *sorted((iid, other))))
    return result


def binding_room_issues(room, subject, inst, load, teacher, *, override=False):
    """A scoped manual exception removes bindings, never physical requirements.

    The website persists this exception as assignment + locked, not by changing
    the teacher/load or adding invented database fields. Callers record consent.
    """
    effective = {**inst, 'dedicatedRoomId': '', 'allowedRoomIds': []} if override else inst
    issues = room_issues(room, subject, effective)
    if not override:
        if load.get('allowedRoomIds') and room.get('id') not in load['allowedRoomIds']:
            issues.append('ограничение аудитории в нагрузке')
        if teacher.get('dedicatedRoomId') and room.get('id') != teacher['dedicatedRoomId']:
            issues.append('закреплённая аудитория преподавателя')
    return issues


def optimize_rooms(data, *, seconds_per_slot=8, progress=None, binding_override_ids=()):
    schedule = data['schedule']
    maps = {key: {r['id']: r for r in data.get(key, [])}
            for key in ('groups', 'rooms', 'subjects', 'teachers', 'loads')}
    rooms, loads = maps['rooms'], maps['loads']
    protected = first_week_ids(data) | set(schedule.get('locked', []))
    duplicate = {i for i, n in Counter(i['instId'] for i in schedule['instances']).items() if n > 1}
    substituted = {s.get('instId') for s in data.get('substitutions', [])}
    dates_by_id = defaultdict(set)
    special_groups = {g['id'] for g in maps['groups'].values()
                      if g.get('dayPeriodTimes') or g.get('dayPeriodTimesByParity')}
    special_ids, special_room_dates, teacher_slots = set(), set(), defaultdict(set)
    for dt, inst, placement in occurrences(data):
        dates_by_id[inst['instId']].add(dt)
        if special_groups & participants(inst, loads).keys():
            special_ids.add(inst['instId'])
            if inst.get('format') != 'remote':
                special_room_dates.update((rid, dt) for rid in room_ids(placement))
        if inst.get('teacherId') and not inst.get('isVacancyTeacher'):
            teacher_slots[(dt, placement['period'], inst['teacherId'])].add(inst['instId'])
    parallel_teacher_ids = set().union(*(ids for ids in teacher_slots.values() if len(ids) > 1))
    blocked_rooms = defaultdict(set)
    for practice in data.get('practices', []):
        for rid in ({practice.get('roomId')} | {b.get('roomId') for b in practice.get('roomBookings', [])}) - {None, ''}:
            blocked_rooms[rid].add((practice.get('dateStart', 'z'), practice.get('dateEnd', '')))

    slots, skipped, no_domain, rows = defaultdict(dict), Counter(), [], {}
    for inst in schedule['instances']:
        iid = inst['instId']
        a = schedule['assignment'].get(iid)
        if not a or inst.get('format') == 'remote' or iid in rows:
            continue
        dates = sorted(dates_by_id[iid])
        gids = participants(inst, loads)
        old = rooms.get(a.get('roomId'), {})
        frozen = any(f.get('groupId') in gids and f.get('date') in dates
                     for f in data.get('groupDayFreezes', [])) or any(
                         f.get('groupId') in gids for f in data.get('groupScheduleFreezes', []))
        reason = ('week_one_or_locked' if iid in protected else
                  'duplicate_id' if iid in duplicate else 'frozen' if frozen else
                  'parallel_teacher' if iid in parallel_teacher_ids else
                  'custom_bells' if iid in special_ids else
                  'substitution' if iid in substituted else
                  'multi_room' if inst.get('twoRooms') or a.get('extraRoomId') else
                  'unknown_original_room' if not old else 'no_occurrences' if not dates else '')
        # A stale requiredCapacity must never reduce the real student count.
        need = 0
        for gid, subgroups in gids.items():
            group = maps['groups'].get(gid, {})
            size = int(group.get('students') or 0)
            count = max(1, int(group.get('subgroupCount') or 2))
            need += size if 0 in subgroups else min(size, math.ceil(size / count) * len(subgroups))
        effective = {**inst, 'requiredCapacity': max(need, inst.get('requiredCapacity') or 0)}
        subject = maps['subjects'].get(inst['subjectId'], {})
        load = loads.get(inst.get('loadId'), {})
        teacher = maps['teachers'].get(inst.get('teacherId'), {})

        def requirements(r):
            return binding_room_issues(r, subject, effective, load, teacher,
                                       override=iid in binding_override_ids)

        allowed, global_allowed = [], []
        old_issues = requirements(old)
        if reason:
            skipped[reason] += 1
        else:
            global_allowed = [r['id'] for r in rooms.values() if not requirements(r)]
            allowed = [rid for rid in global_allowed if campus(rooms[rid]) == campus(old)
                       and not (str(rooms[rid].get('name', '')).startswith(('В-', 'С-')) and not rooms[rid].get('isExternal'))
                       and not any((rid, dt) in special_room_dates for dt in dates)
                       and not any(start <= dt <= end for start, end in blocked_rooms[rid] for dt in dates)]
            if not global_allowed:
                no_domain.append({'instance': iid, 'groupId': inst['groupId'],
                                  'subjectId': inst['subjectId'], 'requiredCapacity': effective['requiredCapacity'],
                                  'oldRoom': old.get('name'), 'reasons': old_issues})
        options = sorted(set(allowed) | {a.get('roomId')})
        row = {'inst': inst, 'placement': a, 'dates': dates, 'options': options,
               'old_issues': old_issues, 'allowed': set(allowed), 'frozen_reason': reason}
        rows[iid] = row
        slots[(a['day'], a['period'])][iid] = row

    changes, solver_stats = [], []
    for slot, entries in sorted(slots.items()):
        model = cp_model.CpModel()
        choices, occupancy, objectives = {}, defaultdict(dict), []
        # Lexicographic objective: fix weighted invalid occurrences, then avoid
        # unnecessary swaps. Even all changed choices cost less than one error.
        penalty = len(entries) + 1
        for iid, row in entries.items():
            a = row['placement']
            options = row['options']
            for rid in options:
                var = model.new_bool_var(f'{iid}:{rid}') if len(options) > 1 else 1
                choices[(iid, rid)] = var
                if len(options) > 1:
                    model.add_hint(var, int(rid == a.get('roomId')))
                    cost = (penalty * max(1, len(row['dates'])) if rid == a.get('roomId') and row['old_issues'] else 0)
                    cost += int(rid != a.get('roomId'))
                    objectives.append(var * cost)
                for dt in row['dates']:
                    occupancy[(rid, dt)][iid] = var
            if len(options) > 1:
                model.add_exactly_one(choices[(iid, rid)] for rid in options)
            # A skipped two-room lesson still reserves its second room.
            if a.get('extraRoomId') and a['extraRoomId'] != a.get('roomId'):
                for dt in row['dates']:
                    occupancy[(a['extraRoomId'], dt)][iid] = 1
        seen = set()
        for (rid, _), occupants in occupancy.items():
            signature = (rid, tuple(sorted(occupants)))
            if signature in seen:
                continue
            seen.add(signature)
            old_occupants = {iid for iid in occupants if rid in room_ids(entries[iid]['placement'])}
            if len(old_occupants) <= 1:
                model.add(sum(occupants.values()) <= 1)
            else:
                for left, right in combinations(occupants, 2):
                    if not {left, right} <= old_occupants:
                        model.add(occupants[left] + occupants[right] <= 1)
        if not objectives:
            continue
        model.minimize(sum(objectives))
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = seconds_per_slot
        solver.parameters.num_search_workers = 4
        solver.parameters.random_seed = 17
        status = solver.solve(model)
        stats = {'day': slot[0], 'period': slot[1], 'status': solver.status_name(status),
                 'seconds': round(solver.wall_time, 3), 'changed': 0}
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            stats.update(objective=solver.objective_value, bound=solver.best_objective_bound)
            for iid, row in entries.items():
                a = row['placement']
                rid = next(r for r in row['options'] if solver.value(choices[(iid, r)]))
                if rid == a.get('roomId'):
                    continue
                if row['frozen_reason'] or rid not in row['allowed']:
                    raise ValueError(f'Unsafe choice: {iid}')
                before = copy.deepcopy(a)
                a['roomId'] = rid
                changes.append({'instance': iid, 'groupId': row['inst']['groupId'],
                                'subjectId': row['inst']['subjectId'], 'dates': row['dates'],
                                'before': before, 'after': copy.deepcopy(a),
                                'oldRoom': rooms.get(before.get('roomId'), {}).get('name'),
                                'newRoom': rooms[rid].get('name')})
                stats['changed'] += 1
        solver_stats.append(stats)
        if progress:
            progress(stats)
    return {'room_changes': changes, 'skipped': dict(skipped),
            'no_compatible_room': no_domain, 'solver': solver_stats}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--seconds-per-slot', type=float, default=8)
    args = parser.parse_args()
    if any(p.exists() for p in (args.output, args.report, args.report.with_suffix('.csv'))):
        raise FileExistsError('Refusing to overwrite database or reports')
    data, source_hash = read_db(args.source)
    baseline, baseline_hash = read_db(args.baseline)
    verify_room_only_change(baseline, data)
    original = copy.deepcopy(data)
    before = audit(data)
    result = optimize_rooms(data, seconds_per_slot=args.seconds_per_slot,
                            progress=lambda s: print(json.dumps(s), flush=True))
    verify_room_only_change(original, data)
    verify_room_only_change(baseline, data)
    after = audit(data)
    physical_before, physical_after = physical_room_collisions(original), physical_room_collisions(data)
    if physical_after - physical_before:
        raise ValueError('New room collision in actual bell times')
    if physical_after - physical_room_collisions(baseline):
        raise ValueError('New room collision relative to baseline in actual bell times')
    for key in before['details'].keys() | after['details'].keys():
        if key not in ('room_center', 'room_missing', 'room_overlap') and before['details'].get(key) != after['details'].get(key):
            raise ValueError(f'Non-room audit changed: {key}')
    old_collisions = {digest(r) for r in before['details'].get('room_overlap', [])}
    if any(digest(r) not in old_collisions for r in after['details'].get('room_overlap', [])):
        raise ValueError('New room overlap')
    for key in ('room_center', 'room_missing'):
        if len(after['details'].get(key, [])) > len(before['details'].get(key, [])):
            raise ValueError(f'Room audit worsened: {key}')
    if read_db(args.source)[1] != source_hash or read_db(args.baseline)[1] != baseline_hash:
        raise ValueError('Input changed while solving')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents a race from overwriting another candidate.
    with args.output.open('xb'):
        pass
    with sqlite3.connect(args.source.resolve().as_uri() + '?mode=ro', uri=True) as source:
        with sqlite3.connect(args.output) as dest:
            source.backup(dest)
            dest.execute('UPDATE kv_store SET value_json=?, updated_at=? WHERE key=?',
                         (json.dumps(data, ensure_ascii=False), time.time(), 'schedule-data-v2'))
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite integrity check failed')
    if read_db(args.output)[0] != data:
        raise ValueError('Database read-back differs')
    protected = first_week_ids(baseline)
    report = {**result, 'source': str(args.source.resolve()), 'source_sha256': source_hash,
              'baseline': str(args.baseline.resolve()), 'baseline_sha256': baseline_hash,
              'output': str(args.output.resolve()), 'before': before, 'after': after,
              'physical_room_collisions': {'before': len(physical_before), 'after': len(physical_after),
                                           'new': 0, 'conservative_full_pair_intervals': True},
              'week_one': {'sha256_before': week_one_fingerprint(baseline),
                           'sha256_after': week_one_fingerprint(data), 'ids': len(protected),
                           'assignments': len(protected & data['schedule']['assignment'].keys()),
                           'unchanged': True},
              'scope': 'room-only; no time/format/load/instance/reference/publication changes'}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    write_changes_csv(report, data, args.report.with_suffix('.csv'))
    print(json.dumps({'before': before['summary'], 'after': after['summary'],
                      'changes': len(result['room_changes']), 'week_one': report['week_one']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
