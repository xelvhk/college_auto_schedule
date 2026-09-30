"""Audit a KTMU SQLite export; optionally repair rooms in a separate DB copy.

No networking, no generation, no changes to loads or curriculum. A room change
must satisfy both subject and instance requirements for every occurrence.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path


def participants(inst, loads):
    parts = [{'groupId': inst.get('groupId'), 'subgroup': inst.get('subgroup', 0),
              'loadId': inst.get('loadId')}]
    explicit = inst.get('streamParticipants') or []
    parts += explicit or [{'groupId': g, 'subgroup': inst.get('subgroup', 0)}
                         for g in inst.get('streamGroupIds', [])]
    authoritative, fallback = defaultdict(set), defaultdict(set)
    for p in parts:
        gid = p.get('groupId')
        if not gid:
            continue
        load = loads.get(p.get('loadId'), {})
        if load and load.get('groupId') == gid:
            authoritative[gid].add(int(load.get('subgroup') or 0))
        else:
            fallback[gid].add(int(p.get('subgroup') or 0))
    return {g: authoritative[g] or (fallback[g] - {0}) or {0}
            for g in authoritative.keys() | fallback.keys()}


def lesson_dates(config, inst, placement):
    start, end = (date.fromisoformat(config[k]) for k in ('semesterStart', 'semesterEnd'))
    monday = start - timedelta(days=start.weekday())
    pattern = inst.get('weekPattern') or 'all'
    result = []
    for w in range(1, (end - monday).days // 7 + 2):
        parity = config.get('weekParityOverrides', {}).get(str(w), 'odd' if w % 2 else 'even')
        if pattern == 'custom' and w not in inst.get('customWeeks', []):
            continue
        if pattern in ('odd', 'even') and pattern != parity:
            continue
        dt = monday + timedelta(days=(w - 1) * 7 + placement['day'])
        if start <= dt <= end:
            result.append(dt.isoformat())
    return result


def room_issues(room, subject, inst, *, capacity=True, instance_rules=True):
    if not room:
        return ['аудитория отсутствует']
    reasons = []
    if (subject.get('requiresComputerRoom') or (instance_rules and inst.get('requiresComputer'))) and not room.get('hasComputers'):
        reasons.append('нужны компьютеры')
    if (subject.get('requiresArtRoom') or (instance_rules and inst.get('requiresArt'))) and not room.get('isArtRoom'):
        reasons.append('нужен художественный кабинет')
    required_types = {subject.get('requiredRoomTypeId')}
    if instance_rules:
        required_types.add(inst.get('requiredRoomTypeId'))
    if any(t and t != room.get('typeId') for t in required_types):
        reasons.append('тип аудитории')
    need = max(inst.get('requiredCapacity') or 0, inst.get('minRoomCapacity') or 0)
    if capacity and need:
        if not room.get('capacity'):
            reasons.append('вместимость неизвестна')
        elif room['capacity'] < need:
            reasons.append(f"вместимость {room['capacity']} < {need}")
    if instance_rules:
        allowed = inst.get('allowedRoomIds') or []
        if allowed and room.get('id') not in allowed:
            reasons.append('вне разрешённого списка')
        if inst.get('dedicatedRoomId') and inst['dedicatedRoomId'] != room.get('id'):
            reasons.append('другая закреплённая аудитория')
        tags = lambda s: {t.strip().lower() for t in str(s or '').replace(';', ',').split(',') if t.strip()}
        if tags(inst.get('requiredEquipment')) - tags(room.get('equipment')):
            reasons.append('не подтверждено оборудование')
    return reasons


def room_ids(placement):
    return {placement[k] for k in ('roomId', 'extraRoomId') if placement.get(k)}


def read_db(path):
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as conn:
        integrity = conn.execute('PRAGMA quick_check').fetchone()[0]
        if integrity != 'ok':
            raise ValueError(f'SQLite integrity: {integrity}')
        row = conn.execute('SELECT value_json FROM kv_store WHERE key=?', ('schedule-data-v2',)).fetchone()
        return json.loads(row[0]), hashlib.sha256(row[0].encode()).hexdigest()


def occurrences(data):
    """Keep duplicate instance IDs visible; do not silently overwrite their weeks."""
    cancelled = {(s['instId'], s['date']) for s in data.get('substitutions', [])
                 if s.get('type') in ('cancel', 'cancel_assignment', 'pending_move', 'moved')}
    unsupported = [s for s in data.get('substitutions', [])
                   if s.get('type') not in ('cancel', 'cancel_assignment', 'pending_move')]
    if unsupported:
        raise ValueError('Substitution overlays/moves need explicit handling before this audit can run')
    result = []
    for inst in data['schedule']['instances']:
        a = data['schedule']['assignment'].get(inst['instId'])
        if a:
            for dt in lesson_dates(data['config'], inst, a):
                if (inst['instId'], dt) not in cancelled:
                    result.append((dt, inst, a))
    return result


def teacher_unavailable(teacher, config, dt, placement):
    field = 'unavailable'
    if teacher.get('availabilityByParity'):
        start = date.fromisoformat(config['semesterStart'])
        monday = start - timedelta(days=start.weekday())
        week = (date.fromisoformat(dt) - monday).days // 7 + 1
        field = 'unavailableOdd' if week % 2 else 'unavailableEven'
    return f"{placement['day']}_{placement['period']}" in teacher.get(field, [])


def audit(data):
    lookups = {k: {r['id']: r for r in data.get(k, [])}
               for k in ('groups', 'subjects', 'teachers', 'rooms', 'loads', 'lessonTypes')}
    groups, subjects, teachers, rooms, loads = (lookups[k] for k in ('groups', 'subjects', 'teachers', 'rooms', 'loads'))
    s, cfg = data['schedule'], data['config']
    details = defaultdict(list)
    counts = Counter(i['instId'] for i in s['instances'])
    details['duplicate_ids'] = [{'instance': iid, 'count': n} for iid, n in counts.items() if n > 1]
    details['assignment_and_unplaced'] = sorted(set(s['assignment']) & set(s['unplaced']))
    details['orphan_assignments'] = sorted(set(s['assignment']) - set(counts))
    parts = {id(i): participants(i, loads) for i in s['instances']}
    by_slot, group_days, teacher_days = defaultdict(list), defaultdict(list), defaultdict(list)
    holidays = set(cfg.get('holidays', [])) | {x['date'] for x in data.get('calendarExceptions', []) + cfg.get('calendarExceptions', []) if x.get('noClasses')}
    all_occ = occurrences(data)
    for dt, inst, a in all_occ:
        label = {'instance': inst['instId'], 'date': dt, 'pair': a['period'] + 1,
                 'group': groups.get(inst['groupId'], {}).get('name'),
                 'subject': subjects.get(inst['subjectId'], {}).get('name')}
        if dt in holidays or not cfg['activeDays'][a['day']]:
            details['calendar'].append(label)
        if a['period'] < 0 or a['period'] >= cfg['periodsPerDay']:
            details['period_range'].append(label)
        subject = subjects.get(inst['subjectId'], {})
        if inst.get('format') != 'remote':
            selected = [rooms.get(r, {}) for r in room_ids(a)]
            bad = [e for r in selected for e in room_issues(r, subject, inst, capacity=False, instance_rules=False)]
            cap = sum(r.get('capacity') or 0 for r in selected)
            if inst.get('requiredCapacity') and cap and cap < inst['requiredCapacity']:
                bad.append(f"вместимость {cap} < {inst['requiredCapacity']}")
            if bad:
                details['room_center'].append({**label, 'rooms': [r.get('name') for r in selected], 'reasons': sorted(set(bad))})
            if not selected:
                details['room_missing'].append(label)
        teacher = teachers.get(inst.get('teacherId'), {})
        if teacher_unavailable(teacher, cfg, dt, a):
            details['teacher_unavailable'].append(label)
        for gid in parts[id(inst)]:
            group_days[(gid, dt)].append((inst, a))
            if any(p.get('groupId') == gid and p.get('dateStart', 'z') <= dt <= p.get('dateEnd', '') for p in data.get('practices', [])):
                details['practice'].append({**label, 'group': groups.get(gid, {}).get('name')})
            if any(b.get('groupId') == gid and b.get('date') == dt for b in data.get('groupDayBlocks', [])):
                details['group_block'].append(label)
            if any(b.get('groupId') == gid and b.get('period') == a['period'] and (b.get('allSemester') or b.get('date') in (dt, '*')) for b in data.get('groupSlotBlocks', [])):
                details['group_slot_block'].append(label)
        if inst.get('teacherId') and not inst.get('isVacancyTeacher'):
            teacher_days[(inst['teacherId'], dt)].append((inst, a))
        if dt not in holidays:
            by_slot[(dt, a['period'])].append((inst, a))
    for (dt, period), rows in by_slot.items():
        for ix, (a, ap) in enumerate(rows):
            for b, bp in rows[ix + 1:]:
                if a['instId'] == b['instId'] or (ap.get('half') is not None and bp.get('half') is not None and ap['half'] != bp['half']):
                    continue
                pa, pb = parts[id(a)], parts[id(b)]
                label = {'date': dt, 'pair': period + 1, 'left': a['instId'], 'right': b['instId']}
                for gid in pa.keys() & pb.keys():
                    if 0 in pa[gid] or 0 in pb[gid] or pa[gid] & pb[gid]:
                        details['group_overlap'].append({**label, 'group': groups.get(gid, {}).get('name')})
                sibling = (a.get('teacherId') == b.get('teacherId') and bool(a.get('teacherId'))
                           and all(a.get(k) == b.get(k) for k in ('subjectId', 'typeId', 'format'))
                           and len(pa) == len(pb) == 1 and pa.keys() == pb.keys()
                           and a.get('subgroup', 0) > 0 and b.get('subgroup', 0) > 0 and a['subgroup'] != b['subgroup'])
                if a.get('teacherId') and a.get('teacherId') == b.get('teacherId') and not (a.get('isVacancyTeacher') or b.get('isVacancyTeacher') or sibling or ap.get('manualTeacherMultiRoom') or bp.get('manualTeacherMultiRoom')):
                    details['teacher_overlap'].append(label)
                if a.get('format') != 'remote' and b.get('format') != 'remote' and not (sibling or ap.get('manualMultiGroupRoom') or bp.get('manualMultiGroupRoom')):
                    for rid in room_ids(ap) & room_ids(bp):
                        details['room_overlap'].append({**label, 'room': rooms.get(rid, {}).get('name')})
    for (gid, dt), rows in group_days.items():
        g = groups[gid]
        course = (int(g.get('curriculumSemester') or 1) + 1) // 2
        rule = next((r for r in cfg['dailyLoadRules'] if r['course'] == course and r['educationBase'] == g.get('educationBase', '9')), None)
        if rule:
            has_pe = any('физическ' in subjects.get(i['subjectId'], {}).get('name', '').lower() and 'культур' in subjects.get(i['subjectId'], {}).get('name', '').lower() for i, _ in rows)
            limit = min(5, rule['maxPairs'] + int(has_pe and cfg.get('peExtraPairAllowed', False)))
            # Check each student's subgroup separately; parallel subgroups are not additive.
            for sg in range(1, max(2, int(g.get('subgroupCount') or 2)) + 1):
                occupied = {}
                for i, a in rows:
                    if 0 in parts[id(i)][gid] or sg in parts[id(i)][gid]:
                        occupied[a['period']] = min(1, occupied.get(a['period'], 0) + (0.5 if i.get('halfPair') else 1))
                n = sum(occupied.values())
                if n > limit:
                    details['daily_max'].append({'group': g['name'], 'subgroup': sg, 'date': dt, 'pairs': n, 'limit': limit})
                elif 0 < n < rule['minPairs']:
                    details['daily_min'].append({'group': g['name'], 'subgroup': sg, 'date': dt, 'pairs': n})
    for kind, days in [('group_mixed', group_days), ('teacher_mixed', teacher_days)]:
        for (owner, dt), rows in days.items():
            if len({i.get('format', 'inperson') for i, _ in rows}) > 1:
                details[kind].append({'owner': owner, 'date': dt, 'manual_exception': any(a.get('manualMixedDayFormat') for _, a in rows)})
    load_totals = defaultdict(float)
    for load in loads.values():
        weight = 0.5 if load.get('subgroup') in (1, 2) else (1 if not load.get('subgroup') else 0)
        for gid in participants(load, {}):
            load_totals[(gid, load['subjectId'], load['typeId'])] += 2 * weight * sum(float(x or 0) for x in load.get('weeklyPairs', {}).values())
    for g in groups.values():
        for p in data.get('curriculumPlan', []):
            if p.get('specialtyId') != g.get('specialtyId') or p.get('educationBase', '9') != g.get('educationBase', '9') or int(p['semesterNumber']) != int(g.get('curriculumSemester') or 1):
                continue
            assigned = load_totals[(g['id'], p['subjectId'], p['lessonTypeId'])]
            delta = assigned - p['totalHours']
            if delta:
                details['hours'].append({'group': g['name'], 'subject': subjects.get(p['subjectId'], {}).get('name'),
                    'type': lookups['lessonTypes'].get(p['lessonTypeId'], {}).get('name'),
                    'plan_id': p['id'], 'planned': p['totalHours'], 'loads': assigned, 'delta': delta})
    summary = {k: len(v) for k, v in details.items()}
    summary.update(instances=len(s['instances']), unique_instances=len(counts), assignments=len(s['assignment']),
                   unplaced_instances=len(s['unplaced']), occurrence_rows=len(all_occ),
                   occurrence_pairs=sum(0.5 if i.get('halfPair') else 1 for _, i, _ in all_occ))
    return {'summary': summary, 'details': dict(details)}


def repair_rooms(data):
    """Conservative, room-only repair. Preserve week 1, locks, and all time slots."""
    s = data['schedule']
    rooms = {r['id']: r for r in data['rooms']}
    subjects = {r['id']: r for r in data['subjects']}
    loads = {r['id']: r for r in data.get('loads', [])}
    teachers = {r['id']: r for r in data.get('teachers', [])}
    duplicate_ids = {iid for iid, n in Counter(i['instId'] for i in s['instances']).items() if n > 1}
    occupied = defaultdict(set)
    for dt, inst, a in occurrences(data):
        if inst.get('format') != 'remote':
            for rid in room_ids(a):
                occupied[(rid, dt, a['period'])].add(inst['instId'])
    changes, skipped = [], Counter()
    campus = lambda r: (str(r.get('name', '')).split('-')[0] if r.get('isExternal') else 'internal')
    for inst in sorted(s['instances'], key=lambda i: (-len(i.get('customWeeks', [])), i['instId'])):
        iid = inst['instId']
        a = s['assignment'].get(iid)
        if not a or inst.get('format') == 'remote':
            continue
        subject, old_room = subjects.get(inst['subjectId'], {}), rooms.get(a.get('roomId'), {})
        if not room_issues(old_room, subject, inst, instance_rules=False):
            continue
        if iid in duplicate_ids:
            skipped['ambiguous_duplicate_id'] += 1
            continue
        dates = lesson_dates(data['config'], inst, a)
        gids = participants(inst, loads)
        frozen = any(f.get('groupId') in gids and f.get('date') in dates for f in data.get('groupDayFreezes', []))
        if iid in s.get('locked', []) or frozen or any(f.get('groupId') in gids for f in data.get('groupScheduleFreezes', [])):
            skipped['locked_or_frozen'] += 1
            continue
        if 1 in inst.get('customWeeks', []):
            skipped['preserve_week_1'] += 1
            continue
        if a.get('extraRoomId') or inst.get('twoRooms') or any(x.get('instId') == iid for x in data.get('substitutions', [])):
            skipped['multi_room_or_substitution'] += 1
            continue
        candidates = []
        for r in rooms.values():
            if campus(r) != campus(old_room) or room_issues(r, subject, inst):
                continue
            load, teacher = loads.get(inst.get('loadId'), {}), teachers.get(inst.get('teacherId'), {})
            if load.get('allowedRoomIds') and r['id'] not in load['allowedRoomIds']:
                continue
            if teacher.get('dedicatedRoomId') and r['id'] != teacher['dedicatedRoomId']:
                continue
            if any(occupied[(r['id'], dt, a['period'])] - {iid} for dt in dates):
                continue
            if any((p.get('roomId') == r['id'] or any(b.get('roomId') == r['id'] for b in p.get('roomBookings', []))) and any(p.get('dateStart', 'z') <= dt <= p.get('dateEnd', '') for dt in dates) for p in data.get('practices', [])):
                continue
            candidates.append(r)
        if not candidates:
            skipped['no_free_compatible_room_for_all_dates'] += 1
            continue
        r = min(candidates, key=lambda r: (r['id'] not in inst.get('preferredRoomIds', []), r.get('capacity', 0), r['id']))
        old = copy.deepcopy(a)
        a['roomId'] = r['id']
        for dt in dates:
            occupied[(old.get('roomId'), dt, a['period'])].discard(iid)
            occupied[(r['id'], dt, a['period'])].add(iid)
        changes.append({'instance': iid, 'groupId': inst['groupId'], 'subjectId': inst['subjectId'],
                        'dates': dates, 'before': old, 'after': copy.deepcopy(a),
                        'oldRoom': old_room.get('name'), 'newRoom': r.get('name')})
    return changes, dict(skipped)


def write_changes_csv(report, data, path):
    groups = {r['id']: r['name'] for r in data['groups']}
    subjects = {r['id']: r['name'] for r in data['subjects']}
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle, delimiter=';')
        writer.writerow(['ID занятия', 'Группа', 'Дисциплина', 'Даты', 'Номер пары', 'Было: аудитория', 'Стало: аудитория'])
        for row in report.get('room_changes', []):
            writer.writerow([row['instance'], groups.get(row['groupId']), subjects.get(row['subjectId']),
                             ', '.join(row['dates']), row['after']['period'] + 1, row['oldRoom'], row['newRoom']])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--repaired-copy', type=Path)
    args = parser.parse_args()
    data, fingerprint = read_db(args.database)
    before = audit(data)
    report = {'source': str(args.database.resolve()), 'source_value_sha256': fingerprint, 'before': before}
    if args.repaired_copy:
        if args.repaired_copy.exists():
            raise FileExistsError('Refusing to overwrite a database')
        original = copy.deepcopy(data)
        changes, skipped = repair_rooms(data)
        after = audit(data)
        for key in set(before['details']) | set(after['details']):
            if key not in ('room_center', 'room_missing', 'room_overlap'):
                assert before['details'].get(key) == after['details'].get(key), key
        old_overlaps = {json.dumps(r, sort_keys=True) for r in before['details'].get('room_overlap', [])}
        assert all(json.dumps(r, sort_keys=True) in old_overlaps for r in after['details'].get('room_overlap', []))
        for key in data:
            if key != 'schedule':
                assert data[key] == original[key], key
        for key in data['schedule']:
            if key != 'assignment':
                assert data['schedule'][key] == original['schedule'][key], key
        for iid, a in data['schedule']['assignment'].items():
            assert {k: v for k, v in a.items() if k != 'roomId'} == {k: v for k, v in original['schedule']['assignment'][iid].items() if k != 'roomId'}
        assert read_db(args.database)[1] == fingerprint, 'Source changed during audit'
        args.repaired_copy.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True) as source:
            with sqlite3.connect(args.repaired_copy) as dest:
                source.backup(dest)
                dest.execute('UPDATE kv_store SET value_json=?, updated_at=? WHERE key=?',
                             (json.dumps(data, ensure_ascii=False), time.time(), 'schedule-data-v2'))
                assert dest.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert read_db(args.repaired_copy)[0] == data
        report.update(after=after, room_changes=changes, skipped=skipped, repaired_copy=str(args.repaired_copy.resolve()))
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    if report.get('room_changes'):
        write_changes_csv(report, data, args.report.with_suffix('.csv'))
    print(json.dumps({k: v['summary'] for k, v in report.items() if k in ('before', 'after')}, ensure_ascii=False, indent=2))
    print('Room changes:', len(report.get('room_changes', [])), 'Skipped:', report.get('skipped', {}))


if __name__ == '__main__':
    main()
