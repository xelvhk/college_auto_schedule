"""Bounded, transactional repair of simple future-week timetable instances."""
import copy
import math
import time
from scripts.audit_ktmu_db import lesson_dates, room_ids, teacher_unavailable
from scripts.optimize_ktmu_rooms import binding_room_issues, campus
from scripts.repair_ktmu_times import TimeRepair, gaps, interior_halves


class BoundedRepair(TimeRepair):
    def __init__(self, data):
        super().__init__(data)
        self.static_cache = {}

    def structurally_eligible(self, iid):
        """Protection independent of the dates selected for a weekly split."""
        inst = self.insts[iid]
        a = self.s['assignment'].get(iid, {})
        if iid in self.protected or inst.get('weekPattern') != 'custom' or not inst.get('customWeeks'):
            return False
        if (inst.get('pairing', 'none') != 'none' or int(inst.get('blockSize') or 1) > 1
                or inst.get('twoRooms') or a.get('extraRoomId') or inst.get('halfPair') or a.get('half') is not None
                or inst.get('loadId') in self.related_loads or inst.get('coScheduleId')
                or any(a.get(k) for k in ('manualTeacherMultiRoom', 'manualMultiGroupRoom', 'manualMixedDayFormat'))):
            return False
        return not (self.parts[iid].keys() & self.frozen_groups)

    def eligible(self, iid):
        return self.structurally_eligible(iid) and not any(
            (gid, row['date']) in self.day_freezes for gid in self.parts[iid] for row in self.by_id[iid])

    def domains(self, iid):
        if iid in self.room_domains:
            return self.room_domains[iid]
        inst, a = self.insts[iid], self.s['assignment'].get(iid, {})
        if inst.get('format') == 'remote':
            return [None]
        need = 0
        for gid, sgs in self.parts[iid].items():
            g = self.maps['groups'][gid]
            size, count = int(g.get('students') or 0), max(1, int(g.get('subgroupCount') or 2))
            need += size if 0 in sgs else min(size, math.ceil(size / count) * len(sgs))
        effective = {**inst, 'requiredCapacity': max(need, inst.get('requiredCapacity') or 0)}
        old_room = self.maps['rooms'].get(a.get('roomId'))
        rooms = []
        for rid, room in self.maps['rooms'].items():
            if old_room and campus(old_room) != campus(room):
                continue
            if str(room.get('name', '')).startswith(('В-', 'С-')) and not room.get('isExternal'):
                continue
            if not binding_room_issues(room, self.maps['subjects'].get(inst['subjectId'], {}), effective,
                                      self.maps['loads'].get(inst.get('loadId'), {}),
                                      self.maps['teachers'].get(inst.get('teacherId'), {})):
                rooms.append(rid)
        self.room_domains[iid] = sorted(rooms, key=lambda r: (r != a.get('roomId'), r))
        return self.room_domains[iid]

    def static_candidate(self, iid, day, period, rid):
        key = iid, day, period, rid
        if key in self.static_cache:
            return self.static_cache[key]
        self.static_cache[key] = None
        if (not self.eligible(iid) or not 0 <= day < len(self.cfg['activeDays'])
                or not self.cfg['activeDays'][day] or not 0 <= period < self.cfg['periodsPerDay']
                or rid not in self.domains(iid)):
            return None
        inst = self.insts[iid]
        a = {**self.s['assignment'].get(iid, {}), 'day': day, 'period': period, 'roomId': rid}
        dates = lesson_dates(self.cfg, inst, a)
        if len(dates) != len(inst['customWeeks']):
            return None
        rows = []
        for dt in dates:
            if dt in self.holidays or teacher_unavailable(self.maps['teachers'].get(inst.get('teacherId'), {}), self.cfg, dt, a):
                return None
            for gid in self.parts[iid]:
                if (int(self.maps['groups'][gid].get('dayOff', 6)) == day
                        or (gid, dt) in self.day_blocks | self.day_freezes):
                    return None
                if any(b.get('groupId') == gid and b.get('period') == period and
                       (b.get('allSemester') or b.get('date') in (dt, '*')) for b in self.data.get('groupSlotBlocks', [])):
                    return None
            for p in self.data.get('practices', []):
                if p.get('dateStart', 'z') <= dt <= p.get('dateEnd', '') and (
                    p.get('groupId') in self.parts[iid] or (inst.get('teacherId') and p.get('teacherId') == inst['teacherId'])
                    or (rid and (p.get('roomId') == rid or any(b.get('roomId') == rid for b in p.get('roomBookings', []))))):
                    return None
            try:
                rows.append(self.event(inst, a, dt))
            except ValueError:
                return None
        self.static_cache[key] = (a, rows)
        return a, rows

    def incompatible(self, row, other, kind, owner):
        i, j = row['i']['instId'], other['i']['instId']
        p, q = row['a']['period'], other['a']['period']
        if kind == 'group':
            if ((row['i'].get('position') == 'first' and p > q)
                    or (row['i'].get('position') == 'last' and p < q)
                    or (other['i'].get('position') == 'first' and q > p)
                    or (other['i'].get('position') == 'last' and q < p)):
                return True
            left, right = self.parts[i][owner], self.parts[j][owner]
            shared = 0 in left or 0 in right or bool(left & right)
        else:
            shared = True
        if shared and (p == q or max(row['start'], other['start']) < min(row['end'], other['end'])):
            return True
        if kind in ('group', 'teacher') and row['i'].get('format') != 'remote' and other['i'].get('format') != 'remote':
            rooms = self.maps['rooms']
            return any(campus(rooms.get(a, {})) != campus(rooms.get(b, {}))
                       for a in room_ids(row['a']) for b in room_ids(other['a']))
        return False

    def blockers(self, iid, rows, removed=(), replacements=None):
        removed = set(removed) | {iid}
        result = set()
        for row in rows:
            for kind, owner in self.owners(row):
                existing = [r for oid, r in self.by_owner[(kind, owner, row['date'])].items() if oid not in removed]
                existing += [r for oid, rr in (replacements or {}).items() if oid != iid for r in rr
                             if r['date'] == row['date'] and (kind, owner) in self.owners(r)]
                for other in existing:
                    if self.incompatible(row, other, kind, owner):
                        result.add(other['i']['instId'])
        return result

    def validate_patch(self, patch):
        self.validation_failure = None

        def reject(reason, **context):
            self.validation_failure = {'reason': reason, **context}
            return None

        if not patch or any(i not in self.insts for i in patch):
            return reject('invalid_ids')
        additions, affected = {}, set()
        score = 0
        for iid, a in patch.items():
            static = self.static_candidate(iid, a['day'], a['period'], a.get('roomId'))
            if not static or static[0] != a:
                return reject('static_constraint', instance=iid)
            additions[iid] = static[1]
            score += 10000 if iid not in self.s['assignment'] else self.primary_errors(iid) * 1000
            for row in self.by_id[iid] + additions[iid]:
                affected.update((kind, owner, row['date']) for kind, owner in self.owners(row) if kind != 'room')
        for i, rows in additions.items():
            blocked = self.blockers(i, rows, patch, additions)
            if blocked:
                return reject('occupancy_edge_or_campus', instance=i, blockers=sorted(blocked))
        for kind, owner, dt in affected:
            before = list(self.by_owner[(kind, owner, dt)].values())
            after = [r for r in before if r['i']['instId'] not in patch]
            after += [r for rr in additions.values() for r in rr if r['date'] == dt and (kind, owner) in self.owners(r)]
            if kind == 'group':
                old, new = self.metrics(owner, before), self.metrics(owner, after)
                # An existing half-pair must remain at an edge of the actual day.
                if interior_halves(after) - interior_halves(before):
                    return reject('half_pair_edge', owner=owner, date=dt)
            else:
                metric = lambda rows: (int(len({r['i'].get('format', 'inperson') for r in rows}) > 1), gaps(rows))
                old, new = metric(before), metric(after)
            if any(n > o for n, o in zip(new, old)):
                return reject('day_metrics', kind=kind, owner=owner, date=dt, before=old, after=new)
            score += sum(o - n for o, n in zip(old, new))
        return score if score > 0 else None

    def find_patch(self, iid, *, max_displaced=2, max_nodes=1500, max_seconds=3):
        if max_displaced not in (0, 1, 2):
            raise ValueError('Only depths 0–2 are supported')
        self.search_stats = {'nodes': 0, 'limited': False, 'eligible': self.eligible(iid)}
        if not self.search_stats['eligible']:
            return None
        deadline = time.monotonic() + max_seconds

        def expired():
            limited = time.monotonic() >= deadline or self.search_stats['nodes'] >= max_nodes
            self.search_stats['limited'] |= limited
            return limited

        def search(pending, patch, replacements):
            if expired():
                return None
            if not pending:
                return copy.deepcopy(patch) if self.validate_patch(patch) is not None else None
            target, *rest = pending
            old = self.s['assignment'].get(target)
            options = []
            removed = set(pending) | patch.keys()
            for day in sorted(range(len(self.cfg['activeDays'])), key=lambda d: (bool(old) and d != old['day'], d)):
                for period in range(self.cfg['periodsPerDay']):
                    for rid in self.domains(target):
                        if expired():
                            return None
                        static = self.static_candidate(target, day, period, rid)
                        if not static or static[0] == old:
                            continue
                        a, rows = static
                        blocked = self.blockers(target, rows, removed, replacements)
                        if blocked & patch.keys() or any(not self.eligible(b) for b in blocked):
                            continue
                        displaced = (removed | blocked) - {iid}
                        if len(displaced) > max_displaced:
                            continue
                        options.append((len(blocked), a, rows, blocked))
            options.sort(key=lambda entry: entry[0])
            for _, a, rows, blocked in options:
                if expired():
                    return None
                self.search_stats['nodes'] += 1
                next_pending = rest + sorted(blocked - set(rest))
                result = search(next_pending, {**patch, target: a}, {**replacements, target: rows})
                if result is not None:
                    return result
            return None

        return search([iid], {}, {})

    def commit(self, patch):
        score = self.validate_patch(patch)
        if score is None:
            raise ValueError('Invalid or stale repair transaction')
        rows = {iid: self.static_candidate(iid, a['day'], a['period'], a.get('roomId'))[1] for iid, a in patch.items()}
        changes = [{'instance': iid, 'before': copy.deepcopy(self.s['assignment'].get(iid)),
                    'after': copy.deepcopy(a)} for iid, a in patch.items()]
        # Nothing above this point changes the draft; every member passed validation.
        for iid in patch:
            for row in self.by_id[iid]:
                for kind, owner in self.owners(row):
                    self.by_owner[(kind, owner, row['date'])].pop(iid, None)
            self.by_id[iid] = []
        self.s['assignment'].update(copy.deepcopy(patch))
        self.s['unplaced'] = [i for i in self.s['unplaced'] if i not in patch]
        for iid in patch:
            for row in rows[iid]:
                self.add_event(row)
            self.primary_cache.pop(iid, None)
        self.static_cache.clear()
        return {'changes': changes, 'score': score}
