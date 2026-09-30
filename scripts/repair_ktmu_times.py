"""Monotone local repair: move whole recurring instances, never delete lessons."""
from __future__ import annotations

import copy
import argparse
import csv
import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from scripts.audit_ktmu_db import audit, read_db, lesson_dates, occurrences, participants, room_ids, room_issues, teacher_unavailable
from scripts.optimize_ktmu_rooms import bell_interval, binding_room_issues, campus, digest, first_week_ids, week_one_fingerprint


def gaps(rows):
    periods = {r['a']['period'] for r in rows}
    return max(periods) - min(periods) + 1 - len(periods) if periods else 0


def interior_halves(rows):
    if not rows:
        return set()
    lo, hi = min(r['a']['period'] for r in rows), max(r['a']['period'] for r in rows)
    return {r['i']['instId'] for r in rows if r['i'].get('halfPair') and lo < r['a']['period'] < hi}


class TimeRepair:
    def __init__(self, data, *, binding_override_ids=()):
        self.data, self.s, self.cfg = data, data['schedule'], data['config']
        self.binding_override_ids = frozenset(binding_override_ids)
        self.maps = {key: {r['id']: r for r in data.get(key, [])}
                     for key in ('groups', 'teachers', 'rooms', 'subjects', 'loads')}
        self.insts = {i['instId']: i for i in self.s['instances']}
        self.parts = {iid: participants(i, self.maps['loads']) for iid, i in self.insts.items()}
        self.protected = first_week_ids(data) | set(self.s.get('locked', []))
        self.protected |= {iid for iid, n in Counter(i['instId'] for i in self.s['instances']).items() if n > 1}
        self.protected |= {s.get('instId') for s in data.get('substitutions', [])}
        self.by_id = defaultdict(list)
        self.by_owner = defaultdict(dict)
        self.room_domains = {}
        self.primary_cache, self.date_cache, self.bell_cache = {}, {}, {}
        self.time_rejects = set()
        self.day_freezes = {(x['groupId'], x['date']) for x in data.get('groupDayFreezes', [])}
        self.frozen_groups = {x['groupId'] for x in data.get('groupScheduleFreezes', [])}
        self.day_blocks = {(x['groupId'], x['date']) for x in data.get('groupDayBlocks', [])}
        self.holidays = set(self.cfg.get('holidays', [])) | {
            x['date'] for x in data.get('calendarExceptions', []) + self.cfg.get('calendarExceptions', []) if x.get('noClasses')}
        self.related_loads = {l['id'] for l in data.get('loads', []) if l.get('coScheduleId')}
        self.related_loads |= {l['coScheduleId'] for l in data.get('loads', []) if l.get('coScheduleId')}
        for dt, inst, a in occurrences(data):
            self.add_event(self.event(inst, a, dt))

    def event(self, inst, a, dt):
        intervals = []
        for gid in self.parts[inst['instId']]:
            key = gid, a['day'], a['period'], dt
            if key not in self.bell_cache:
                self.bell_cache[key] = bell_interval(self.cfg, self.maps['groups'].get(gid, {}), a['day'], a['period'], dt)
            intervals.append(self.bell_cache[key])
        return {'i': inst, 'a': a, 'date': dt, 'start': min(x[0] for x in intervals),
                'end': max(x[1] for x in intervals)}

    def owners(self, row):
        inst = row['i']
        result = [('group', gid) for gid in self.parts[inst['instId']]]
        if inst.get('teacherId') and not inst.get('isVacancyTeacher'):
            result.append(('teacher', inst['teacherId']))
        if inst.get('format') != 'remote':
            result += [('room', rid) for rid in room_ids(row['a'])]
        return result

    def add_event(self, row):
        iid = row['i']['instId']
        self.by_id[iid].append(row)
        for kind, owner in self.owners(row):
            self.by_owner[(kind, owner, row['date'])][iid] = row

    def eligible(self, iid):
        inst, a = self.insts[iid], self.s['assignment'].get(iid)
        if not a or iid in self.protected or not self.by_id[iid]:
            return False
        if (inst.get('pairing', 'none') != 'none' or int(inst.get('blockSize') or 1) > 1
                or inst.get('position', 'any') != 'any' or inst.get('twoRooms') or a.get('extraRoomId')
                or inst.get('halfPair') or a.get('half') is not None
                or inst.get('loadId') in self.related_loads or inst.get('coScheduleId')
                or any(a.get(k) for k in ('manualTeacherMultiRoom', 'manualMultiGroupRoom', 'manualMixedDayFormat'))):
            return False
        gids = self.parts[iid]
        return not (gids.keys() & self.frozen_groups) and not any(
            (gid, r['date']) in self.day_freezes for gid in gids for r in self.by_id[iid])

    def domains(self, iid):
        if iid in self.room_domains:
            return self.room_domains[iid]
        inst, a = self.insts[iid], self.s['assignment'][iid]
        if inst.get('format') == 'remote':
            return [None]
        rooms = self.maps['rooms']
        old = rooms.get(a.get('roomId'))
        if not old:
            return []
        need = 0
        for gid, subgroups in self.parts[iid].items():
            group = self.maps['groups'][gid]
            size, count = int(group.get('students') or 0), max(1, int(group.get('subgroupCount') or 2))
            need += size if 0 in subgroups else min(size, math.ceil(size / count) * len(subgroups))
        effective = {**inst, 'requiredCapacity': max(need, inst.get('requiredCapacity') or 0)}
        teacher = self.maps['teachers'].get(inst.get('teacherId'), {})
        load = self.maps['loads'].get(inst.get('loadId'), {})
        result = []
        for rid, room in rooms.items():
            if campus(room) != campus(old) or binding_room_issues(
                    room, self.maps['subjects'].get(inst['subjectId'], {}), effective, load, teacher,
                    override=iid in self.binding_override_ids):
                continue
            # A newly published В-408 is labelled internal despite its name;
            # exclude ambiguous buildings from automatic moves until confirmed.
            if str(room.get('name', '')).startswith(('В-', 'С-')) and not room.get('isExternal'):
                continue
            result.append(rid)
        self.room_domains[iid] = sorted(result, key=lambda rid: (rid != a.get('roomId'), rid))
        return self.room_domains[iid]

    def metrics(self, gid, rows):
        group = self.maps['groups'][gid]
        course = (int(group.get('curriculumSemester') or 1) + 1) // 2
        rule = next((r for r in self.cfg['dailyLoadRules'] if r['course'] == course and r['educationBase'] == group.get('educationBase', '9')), None)
        if not rule:
            raise ValueError(f'Missing daily load rule: {gid}')
        has_pe = any('физическ' in self.maps['subjects'].get(r['i']['subjectId'], {}).get('name', '').lower()
                     and 'культур' in self.maps['subjects'].get(r['i']['subjectId'], {}).get('name', '').lower() for r in rows)
        limit = min(5, rule['maxPairs'] + int(has_pe and self.cfg.get('peExtraPairAllowed', False)))
        metrics = []
        for subgroup in range(1, max(2, int(group.get('subgroupCount') or 2)) + 1):
            relevant = [r for r in rows if 0 in self.parts[r['i']['instId']][gid] or subgroup in self.parts[r['i']['instId']][gid]]
            periods = defaultdict(float)
            for r in relevant:
                periods[r['a']['period']] = min(1, periods[r['a']['period']] + (.5 if r['i'].get('halfPair') else 1))
            count = sum(periods.values())
            metrics.extend((max(0, count - limit), int(0 < count < rule['minPairs']), gaps(relevant)))
        mixed = int(len({r['i'].get('format', 'inperson') for r in rows}) > 1)
        return (*metrics, mixed)

    def primary_errors(self, iid):
        if iid in self.primary_cache:
            return self.primary_cache[iid]
        inst = self.insts[iid]
        teacher = self.maps['teachers'].get(inst.get('teacherId'), {})
        score = 0
        for row in self.by_id[iid]:
            a, dt = row['a'], row['date']
            score += int(teacher_unavailable(teacher, self.cfg, dt, a))
            for gid in self.parts[iid]:
                score += int((gid, dt) in self.day_blocks)
                score += int(any(p.get('groupId') == gid and p.get('dateStart', 'z') <= dt <= p.get('dateEnd', '') for p in self.data.get('practices', [])))
                score += int(any(b.get('groupId') == gid and b.get('period') == a['period'] and (b.get('allSemester') or b.get('date') in (dt, '*')) for b in self.data.get('groupSlotBlocks', [])))
            if inst.get('format') != 'remote':
                score += int(bool(binding_room_issues(
                    self.maps['rooms'].get(a.get('roomId'), {}), self.maps['subjects'].get(inst['subjectId'], {}), inst,
                    self.maps['loads'].get(inst.get('loadId'), {}), teacher,
                    override=iid in self.binding_override_ids)))
        self.primary_cache[iid] = score
        return score

    def reject_time(self, iid, day, period):
        self.time_rejects.add((iid, day, period))
        return None

    def candidate(self, iid, day, period, rid):
        if (iid, day, period) in self.time_rejects:
            return None
        if not self.eligible(iid) or not self.cfg['activeDays'][day] or rid not in self.domains(iid):
            return None
        inst, old = self.insts[iid], self.s['assignment'][iid]
        proposed = {**old, 'day': day, 'period': period, 'roomId': rid}
        if proposed == old:
            return None
        if (iid, day) not in self.date_cache:
            self.date_cache[(iid, day)] = lesson_dates(self.cfg, inst, proposed)
        dates = self.date_cache[(iid, day)]
        if len(dates) != len(self.by_id[iid]) or len(dates) != len(inst.get('customWeeks', [])):
            return self.reject_time(iid, day, period)
        teacher = self.maps['teachers'].get(inst.get('teacherId'), {})
        additions = {}
        for dt in dates:
            if dt in self.holidays or teacher_unavailable(teacher, self.cfg, dt, proposed):
                return self.reject_time(iid, day, period)
            for gid in self.parts[iid]:
                group = self.maps['groups'][gid]
                if int(group.get('dayOff', 6)) == day or (gid, dt) in self.day_blocks | self.day_freezes:
                    return self.reject_time(iid, day, period)
                if any(b.get('groupId') == gid and b.get('period') == period and (b.get('allSemester') or b.get('date') in (dt, '*')) for b in self.data.get('groupSlotBlocks', [])):
                    return self.reject_time(iid, day, period)
            for p in self.data.get('practices', []):
                if not p.get('dateStart', 'z') <= dt <= p.get('dateEnd', ''):
                    continue
                if p.get('groupId') in self.parts[iid] or (inst.get('teacherId') and p.get('teacherId') == inst['teacherId']):
                    return self.reject_time(iid, day, period)
                if rid and (p.get('roomId') == rid or any(b.get('roomId') == rid for b in p.get('roomBookings', []))):
                    return None
            try:
                row = self.event(inst, proposed, dt)
            except ValueError:
                return self.reject_time(iid, day, period)
            additions[dt] = row
            for kind, owner in self.owners(row):
                for other_id, other in self.by_owner[(kind, owner, dt)].items():
                    if other_id == iid:
                        continue
                    # Day edges and campus constraints apply to the whole group,
                    # even when the two lessons involve different subgroups.
                    if kind == 'group' and ((other['i'].get('position') == 'first' and period < other['a']['period']) or
                                            (other['i'].get('position') == 'last' and period > other['a']['period'])):
                        return self.reject_time(iid, day, period)
                    if kind in ('group', 'teacher') and rid and other['i'].get('format') != 'remote':
                        if any(campus(self.maps['rooms'].get(r, {})) != campus(self.maps['rooms'][rid]) for r in room_ids(other['a'])):
                            return self.reject_time(iid, day, period)
                    if kind == 'group':
                        left, right = self.parts[iid][owner], self.parts[other_id][owner]
                        shared_students = 0 in left or 0 in right or bool(left & right)
                        if not shared_students:
                            continue
                    if period == other['a']['period'] or max(row['start'], other['start']) < min(row['end'], other['end']):
                        return None if kind == 'room' else self.reject_time(iid, day, period)
        score = self.primary_errors(iid) * 1000
        affected_dates = set(additions) | {r['date'] for r in self.by_id[iid]}
        for gid in self.parts[iid]:
            for dt in affected_dates:
                before = list(self.by_owner[('group', gid, dt)].values())
                after = [r for r in before if r['i']['instId'] != iid] + ([additions[dt]] if dt in additions else [])
                if interior_halves(after) - interior_halves(before):
                    return self.reject_time(iid, day, period)
                old_metrics, new_metrics = self.metrics(gid, before), self.metrics(gid, after)
                if any(n > o for n, o in zip(new_metrics, old_metrics)):
                    return self.reject_time(iid, day, period)
                weights = (100, 10, 1) * ((len(old_metrics) - 1) // 3) + (20,)
                score += sum((o - n) * weight for o, n, weight in zip(old_metrics, new_metrics, weights))
        tid = inst.get('teacherId')
        if tid and not inst.get('isVacancyTeacher'):
            for dt in affected_dates:
                before = list(self.by_owner[('teacher', tid, dt)].values())
                after = [r for r in before if r['i']['instId'] != iid] + ([additions[dt]] if dt in additions else [])
                old_mixed = int(len({r['i'].get('format') for r in before}) > 1)
                new_mixed = int(len({r['i'].get('format') for r in after}) > 1)
                if new_mixed > old_mixed or gaps(after) > gaps(before):
                    return self.reject_time(iid, day, period)
                score += 20 * (old_mixed - new_mixed) + gaps(before) - gaps(after)
        return (score, proposed, list(additions.values())) if score > 0 else None

    def run(self, passes=2, progress=None, max_seconds=240):
        changes = []
        deadline = time.monotonic() + max_seconds
        for pass_number in range(passes):
            count = 0
            ids = sorted(self.s['assignment'], key=lambda iid: (-self.primary_errors(iid), iid))
            for iid in ids:
                if time.monotonic() >= deadline:
                    if progress:
                        progress({'time_limit': True, 'total': len(changes)})
                    return changes
                if not self.eligible(iid):
                    continue
                self.time_rejects.clear()
                old = self.s['assignment'][iid]
                best = None
                days = sorted(range(6), key=lambda d: (d != old['day'], d))
                for day in days:
                    for period in range(self.cfg['periodsPerDay']):
                        for rid in self.domains(iid):
                            result = self.candidate(iid, day, period, rid)
                            if result and (best is None or result[0] > best[0]):
                                best = result
                            if result:
                                break  # Score is room-independent within the same campus.
                if best is None:
                    continue
                score, proposed, additions = best
                before_dates = [r['date'] for r in self.by_id[iid]]
                for row in self.by_id[iid]:
                    for kind, owner in self.owners(row):
                        self.by_owner[(kind, owner, row['date'])].pop(iid, None)
                self.by_id[iid] = []
                self.s['assignment'][iid] = proposed
                self.primary_cache.pop(iid, None)
                for row in additions:
                    self.add_event(row)
                changes.append({'instance': iid, 'before': old, 'after': copy.deepcopy(proposed),
                                'dates_before': before_dates, 'dates_after': [r['date'] for r in additions],
                                'score': score, 'pass': pass_number + 1})
                count += 1
                if progress and count % 25 == 0:
                    progress({'pass': pass_number + 1, 'changes': count, 'total': len(changes)})
            if progress:
                progress({'pass': pass_number + 1, 'changes': count, 'total': len(changes), 'done': True})
            if not count:
                break
        return changes


def actual_conflicts(engine):
    """Independent interval comparison, including different nominal periods."""
    result = set()
    for (kind, owner, dt), values in engine.by_owner.items():
        rows = sorted(values.values(), key=lambda row: row['start'])
        for index, row in enumerate(rows):
            iid = row['i']['instId']
            for other in rows[index + 1:]:
                if other['start'] >= row['end']:
                    break
                oid = other['i']['instId']
                if kind == 'group':
                    left, right = engine.parts[iid][owner], engine.parts[oid][owner]
                    if not (0 in left or 0 in right or left & right):
                        continue
                result.add((kind, owner, dt, *sorted((iid, oid))))
    return result


def validate(before, after, before_audit, after_audit):
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    if {k: v for k, v in before.items() if k != 'schedule'} != {k: v for k, v in after.items() if k != 'schedule'}:
        raise ValueError('References/loads/publication metadata changed')
    old, new = before['schedule'], after['schedule']
    if {k: v for k, v in old.items() if k != 'assignment'} != {k: v for k, v in new.items() if k != 'assignment'}:
        raise ValueError('Instances, requirements, locks or unplaced changed')
    if old['assignment'].keys() != new['assignment'].keys():
        raise ValueError('Lessons added/removed')
    for iid, a in new['assignment'].items():
        if iid in old.get('locked', []) and a != old['assignment'][iid]:
            raise ValueError('Locked lesson changed')
        ignore = {'day', 'period', 'roomId'}
        if {k: v for k, v in a.items() if k not in ignore} != {k: v for k, v in old['assignment'][iid].items() if k not in ignore}:
            raise ValueError('Assignment metadata changed')
    for key, rows in after_audit['details'].items():
        previous = before_audit['details'].get(key, [])
        if len(rows) > len(previous):
            raise ValueError(f'Audit regression: {key}')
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
        if set(map(signature, rows)) - set(map(signature, previous)):
            raise ValueError(f'New violation: {key}')
    if before_audit['summary']['occurrence_pairs'] != after_audit['summary']['occurrence_pairs']:
        raise ValueError('Dated lesson hours changed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--max-seconds', type=float, default=240)
    parser.add_argument('--passes', type=int, default=2)
    args = parser.parse_args()
    if any(p.exists() for p in (args.output, args.report, args.report.with_suffix('.csv'))):
        raise FileExistsError('Output exists')
    data, source_hash = read_db(args.database)
    original = copy.deepcopy(data)
    before = audit(data)
    engine = TimeRepair(data)
    old_actual = actual_conflicts(engine)
    changes = engine.run(passes=args.passes, max_seconds=args.max_seconds,
                         progress=lambda row: print(json.dumps(row), flush=True))
    after = audit(data)
    validate(original, data, before, after)
    # Rebuild the index from the final data, rather than trusting incremental state.
    new_actual = actual_conflicts(TimeRepair(data))
    if new_actual - old_actual:
        raise ValueError('New conflict in actual bell times')
    if read_db(args.database)[1] != source_hash:
        raise ValueError('Input changed')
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
              'output': str(args.output.resolve()), 'changes': changes, 'before': before, 'after': after,
              'week_one_sha256': week_one_fingerprint(data),
              'actual_conflicts': {'before': dict(Counter(r[0] for r in old_actual)),
                                   'after': dict(Counter(r[0] for r in new_actual)), 'new': 0}}
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    with args.report.with_suffix('.csv').open('x', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle, delimiter=';')
        writer.writerow(['ID', 'Группа', 'Предмет', 'Было: даты', 'Было: пара', 'Было: аудитория',
                         'Стало: даты', 'Стало: пара', 'Стало: аудитория'])
        for change in changes:
            inst = engine.insts[change['instance']]
            writer.writerow([change['instance'], engine.maps['groups'][inst['groupId']]['name'],
                             engine.maps['subjects'][inst['subjectId']]['name'],
                             ', '.join(change['dates_before']), change['before']['period'] + 1,
                             engine.maps['rooms'].get(change['before'].get('roomId'), {}).get('name', 'ДО'),
                             ', '.join(change['dates_after']), change['after']['period'] + 1,
                             engine.maps['rooms'].get(change['after'].get('roomId'), {}).get('name', 'ДО')])
    print(json.dumps({'before': before['summary'], 'after': after['summary'],
                      'changes': len(changes), 'actual_conflicts': report['actual_conflicts']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
