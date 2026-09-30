"""Local week-by-week repair using the site's persistent manual-split format."""
import copy
import time
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from scripts.audit_ktmu_db import lesson_dates, participants
from scripts.repair_ktmu_real_time_overlaps import OverlapRepair
from scripts.repair_ktmu_real_time_overlaps import conflict_week, future_conflicts
from scripts.repair_ktmu_remote_pending import can_offer_remote, group_course, pair_units
from scripts.audit_ktmu_db import audit
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


def demand_signature(data):
    """Exact weekly educational demand, independent of placement and format."""
    loads = {row['id']: row for row in data['loads']}
    result = Counter()
    for inst in data['schedule']['instances']:
        for week in inst.get('customWeeks') or []:
            for gid, subgroups in participants(inst, loads).items():
                result[(inst.get('loadId'), inst.get('teacherId'), inst.get('subjectId'),
                        inst.get('typeId'), gid, tuple(sorted(subgroups)), int(week),
                        bool(inst.get('halfPair')))] += 1
    return result


class WeeklyRepair(OverlapRepair):
    def __init__(self, data):
        super().__init__(data)
        self.conflict_ids = set()

    def structurally_eligible(self, iid):
        return (super().structurally_eligible(iid)
                and not self.insts[iid].get('manualRecurringSplit'))

    def can_detach(self, iid, week):
        if (iid not in self.insts or not self.structurally_eligible(iid)
                or week <= 1 or week not in self.insts[iid]['customWeeks']):
            return False
        # A frozen occurrence must retain its original ID, placement and facts.
        # Other weeks may be split off without weakening the whole-template gate.
        return not any((gid, row['date']) in self.day_freezes
                       for row in self.by_id[iid]
                       if conflict_week(self.cfg, (None, None, row['date'])) == week
                       for gid in self.parts[iid])

    def _remove_node(self, iid):
        for row in self.by_id.pop(iid, []):
            for kind, owner in self.owners(row):
                self.by_owner[(kind, owner, row['date'])].pop(iid, None)
        self.insts.pop(iid, None)
        self.parts.pop(iid, None)
        self.s['assignment'].pop(iid, None)
        self.room_domains.pop(iid, None)
        self.primary_cache.pop(iid, None)
        self.static_cache.clear()

    def _add_node(self, inst, assignment):
        iid = inst['instId']
        self.insts[iid] = inst
        self.parts[iid] = participants(inst, self.maps['loads'])
        if assignment is not None:
            self.s['assignment'][iid] = copy.deepcopy(assignment)
            for dt in lesson_dates(self.cfg, inst, assignment):
                self.add_event(self.event(inst, self.s['assignment'][iid], dt))

    def detach(self, iid, week):
        """Detach one eligible future occurrence, with an exact pre-commit undo."""
        if not self.can_detach(iid, week):
            raise ValueError('Protected or complex instance')
        original = self.insts[iid]
        if week not in original['customWeeks']:
            raise ValueError('Week not in instance')
        child_id = f'{iid}__WEEKLY_{week}'
        if child_id in self.insts:
            raise ValueError('Child ID already exists')
        index = self.s['instances'].index(original)
        old_assignment = copy.deepcopy(self.s['assignment'].get(iid))
        old_unplaced = list(self.s['unplaced'])
        remaining = copy.deepcopy(original)
        remaining['customWeeks'] = [w for w in original['customWeeks'] if w != week]
        child = {**copy.deepcopy(original), 'instId': child_id,
                 'weekPattern': 'custom', 'customWeeks': [week],
                 'manualSplit': True, 'userManualSplit': True,
                 'splitFromInstId': original.get('splitFromInstId') or iid,
                 'blockId': '', 'blockIndex': 0, 'blockSize': 1, 'blockMode': ''}
        self._remove_node(iid)
        replacements = ([remaining] if remaining['customWeeks'] else []) + [child]
        self.s['instances'][index:index+1] = replacements
        for inst in replacements:
            self._add_node(inst, old_assignment)
        self.s['unplaced'] = [j for j in old_unplaced if j != iid]
        if iid in old_unplaced:
            position = old_unplaced.index(iid)
            self.s['unplaced'][position:position] = [i['instId'] for i in replacements]

        def undo():
            for inst in replacements:
                self._remove_node(inst['instId'])
            self.s['instances'][index:index+len(replacements)] = [original]
            self._add_node(original, old_assignment)
            self.s['unplaced'] = old_unplaced

        return child_id, undo

    def find_weekly_patch(self, iid, *, max_displaced=2, max_seconds=2):
        """Search a chain, detaching blockers only in the target week.

        Failure rolls back every split. Success retains the exact split graph
        for the caller to commit the returned, already validated patch.
        """
        if max_displaced not in (0, 1, 2, 3) or len(self.insts[iid]['customWeeks']) != 1:
            raise ValueError('Expected a single week and depth 0–3')
        week = self.insts[iid]['customWeeks'][0]
        deadline = time.monotonic() + max_seconds
        self.search_stats = {'nodes': 0, 'limited': False}

        def expired():
            stop = time.monotonic() >= deadline or self.search_stats['nodes'] >= 15000
            self.search_stats['limited'] |= stop
            return stop

        def search(pending, patch, replacements, aliases):
            if expired(): return None
            if not pending:
                return (copy.deepcopy(patch), dict(aliases)) if self.validate_patch(patch) is not None else None
            target, *rest = pending
            old = self.s['assignment'].get(target)
            removed = set(pending) | patch.keys()
            options = []
            for day in sorted(range(len(self.cfg['activeDays'])), key=lambda d: (bool(old) and d != old['day'], d)):
                for period in range(self.cfg['periodsPerDay']):
                    for rid in self.domains(target):
                        if expired(): return None
                        static = self.static_candidate(target, day, period, rid)
                        if not static or static[0] == old: continue
                        a, rows = static
                        blocked = self.blockers(target, rows, removed, replacements)
                        if (blocked & patch.keys() or len(aliases)+len(blocked) > max_displaced
                                or any(not self.can_detach(b, week) for b in blocked)):
                            continue
                        options.append((len(blocked), a, rows, blocked))
            options.sort(key=lambda row: row[0])
            for _, a, rows, blocked in options:
                if expired(): return None
                self.search_stats['nodes'] += 1
                undos, children, added_aliases = [], [], {}
                found = None
                try:
                    for blocker in sorted(blocked):
                        child, undo = self.detach(blocker, week)
                        undos.append(undo)
                        children.append(child)
                        added_aliases[child] = blocker
                    found = search(rest+children, {**patch, target:a},
                                   {**replacements, target:rows}, {**aliases, **added_aliases})
                    if found is not None: return found
                finally:
                    if found is None:
                        for undo in reversed(undos): undo()
            return None

        return search([iid], {}, {}, {})


def repair_weekly(data, *, max_depth=0, max_seconds=240, per_search_seconds=.3,
                  limit=200, progress=None, only_conflicts=False):
    if max_depth not in (0,1,2,3) or min(max_seconds, per_search_seconds, limit) <= 0:
        raise ValueError('Expected positive budgets and depth 0–3')
    engine = WeeklyRepair(data)
    deadline = time.monotonic() + max_seconds
    transactions, aliases, stats = [], {}, Counter()
    conflicts = future_conflicts(engine)
    degree = Counter(i for c in conflicts for i in c[3:])
    targets = [(iid, w, True) for iid, _ in degree.most_common()
               for w in sorted({conflict_week(engine.cfg, c) for c in conflicts if iid in c[3:]})]
    pending = [] if only_conflicts else sorted(engine.s['unplaced'], key=lambda i: (-pair_units(engine.insts[i], engine.maps['loads']), i))
    targets += [(iid, w, False) for iid in pending
                for w in sorted(engine.insts[iid].get('customWeeks') or []) if w > 1]
    for iid, week, critical in targets:
        if time.monotonic() >= deadline or len(transactions) >= limit:
            break
        if not engine.can_detach(iid, week):
            stats['protected_or_complex'] += 1
            continue
        if critical and not any(iid in c[3:] and conflict_week(engine.cfg, c) == week
                                for c in future_conflicts(engine)):
            continue
        original = engine.insts[iid]
        formats = [original.get('format', 'inperson')]
        if not critical:
            courses = {group_course(engine.maps['groups'][gid]) for gid in engine.parts[iid]}
            if not courses or min(courses) <= 1:
                formats = ['inperson']
            elif can_offer_remote(original, engine.maps['groups'], engine.maps['subjects'], engine.maps['loads']):
                formats = list(dict.fromkeys(formats + ['remote']))
        for fmt in formats:
            child, undo = engine.detach(iid, week)
            inst = engine.insts[child]
            if not critical and fmt != inst.get('format', 'inperson'):
                inst.update(format=fmt, manualFormatOverride=fmt)
                engine.room_domains.pop(child, None)
            engine.conflict_ids = {child} if critical else set()
            stats['attempted'] += 1
            budget = min(per_search_seconds, max(.001, deadline-time.monotonic()))
            blocker_aliases = {}
            if max_depth:
                found = engine.find_weekly_patch(child, max_displaced=max_depth, max_seconds=budget)
                patch = found[0] if found else None
                blocker_aliases = found[1] if found else {}
            else:
                patch = engine.find_patch(child, max_displaced=0, max_nodes=15000, max_seconds=budget)
            stats['limited'] += bool(engine.search_stats.get('limited'))
            if patch is None:
                undo()
                continue
            result = engine.commit(patch)
            aliases[child] = iid
            aliases.update(blocker_aliases)
            engine.protected.update(patch)
            transactions.append({'origin': iid, 'child': child, 'week': week,
                                 'critical': critical, 'format': fmt, **result})
            stats['critical_moves' if critical else 'placed_occurrences'] += 1
            if progress and (critical or len(transactions) % 10 == 0):
                progress(dict(stats))
            break
    changed = {row['instance'] for tx in transactions for row in tx['changes']}
    engine.s['locked'] = list(engine.s.get('locked', [])) + sorted(changed-set(engine.s.get('locked', [])))
    return {'transactions': transactions, 'aliases': aliases, 'search': dict(stats),
            'time_limited': time.monotonic() >= deadline}


def frozen_event_signature(engine):
    """Exact frozen dated events; allow only removal of unrelated repeat weeks."""
    result = Counter()
    for iid, rows in engine.by_id.items():
        for row in rows:
            if not (engine.parts[iid].keys() & engine.frozen_groups) and not any(
                    (gid, row['date']) in engine.day_freezes for gid in engine.parts[iid]):
                continue
            event = {'date': row['date'], 'assignment': row['a'],
                     'instance': {k:v for k,v in row['i'].items() if k != 'customWeeks'}}
            result[json.dumps(event, sort_keys=True, ensure_ascii=False)] += 1
    return result


def validate_candidate(before, after, aliases):
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    if demand_signature(before) != demand_signature(after):
        raise ValueError('Weekly demand changed')
    def placed_demand(data, *, first_remote_only=False):
        selected = [i for i in data['schedule']['instances'] if i['instId'] in data['schedule']['assignment']]
        if first_remote_only:
            groups = {g['id']:g for g in data['groups']}
            loads = {l['id']:l for l in data['loads']}
            selected = [i for i in selected if i.get('format') == 'remote' and any(
                group_course(groups[g]) <= 1 for g in participants(i, loads))]
        return demand_signature({**data, 'schedule': {'instances': selected}})
    if placed_demand(before) - placed_demand(after):
        raise ValueError('Existing placed demand was removed')
    if placed_demand(after, first_remote_only=True) - placed_demand(before, first_remote_only=True):
        raise ValueError('New first-course remote placement')
    schedule = after['schedule']
    ids = [i['instId'] for i in schedule['instances']]
    assigned, pending = set(schedule['assignment']), set(schedule['unplaced'])
    if len(ids) != len(set(ids)) or assigned & pending or assigned | pending != set(ids):
        raise ValueError('Invalid assignment/unplaced partition')
    if {k:v for k,v in before.items() if k != 'schedule'} != {k:v for k,v in after.items() if k != 'schedule'}:
        raise ValueError('Reference data changed')
    before_insts = {i['instId']: i for i in before['schedule']['instances']}
    after_insts = {i['instId']: i for i in after['schedule']['instances']}
    for iid in before['schedule']['locked']:
        if (before_insts.get(iid) != after_insts.get(iid)
                or before['schedule']['assignment'].get(iid) != after['schedule']['assignment'].get(iid)
                or iid not in after['schedule']['locked']):
            raise ValueError(f'Original lock changed: {iid}')
    before_engine, after_engine = TimeRepair(before), TimeRepair(after)
    if frozen_event_signature(before_engine) != frozen_event_signature(after_engine):
        raise ValueError('Frozen events changed')
    original_conflicts = actual_conflicts(before_engine)
    new_conflicts = actual_conflicts(after_engine)
    canonical = {(*c[:3], *sorted(aliases.get(i,i) for i in c[3:])) for c in new_conflicts}
    if canonical - original_conflicts:
        raise ValueError('New real-time conflicts')
    # Counter identities change when weeks are detached; compare exact demand
    # above and aggregate audit only after actual-time edges pass independently.
    old_audit, new_audit = audit(before)['summary'], audit(after)['summary']
    guarded = ('practice','room_center','teacher_unavailable','teacher_overlap','room_overlap',
               'daily_max','daily_min','group_mixed','teacher_mixed','hours')
    regressions = {k:(old_audit.get(k, 0),new_audit.get(k, 0)) for k in guarded
                   if new_audit.get(k, 0) > old_audit.get(k, 0)}
    if regressions:
        raise ValueError(f'Audit regression: {regressions}')
    return {'before_audit': old_audit, 'after_audit': new_audit,
            'future_conflicts_before': len(future_conflicts(TimeRepair(before), original_conflicts)),
            'future_conflicts_after': len(future_conflicts(TimeRepair(after), new_conflicts)),
            'new_real_time_conflicts': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('storage', 'candidate', 'report', 'source'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--max-depth', type=int, choices=(0,1,2,3), default=0)
    parser.add_argument('--max-seconds', type=float, default=240)
    parser.add_argument('--per-search-seconds', type=float, default=.3)
    parser.add_argument('--limit', type=int, default=200)
    parser.add_argument('--only-conflicts', action='store_true')
    args = parser.parse_args()
    if args.candidate.exists() or args.report.exists():
        raise FileExistsError('Outputs already exist')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after = copy.deepcopy(before)
    result = repair_weekly(after, max_depth=args.max_depth, max_seconds=args.max_seconds,
                           per_search_seconds=args.per_search_seconds, limit=args.limit,
                           only_conflicts=args.only_conflicts,
                           progress=lambda stats: print(json.dumps(stats), flush=True))
    if not result['transactions']:
        print(json.dumps(result)); return
    validate_candidate(before, after, result['aliases'])
    normalized = normalize_schedule(after, args.source)
    normalized_again = normalize_schedule(normalized, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized['schedule'][field] != normalized_again['schedule'][field]:
            raise ValueError(f'Unstable normalization: {field}')
    validation = validate_candidate(before, normalized, result['aliases'])
    # Normalization must preserve every chosen placement, not just totals.
    for tx in result['transactions']:
        for row in tx['changes']:
            if normalized['schedule']['assignment'].get(row['instance']) != row['after']:
                raise ValueError('Normalizer changed an accepted assignment')
    report = {**result, **validation, 'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
              'week_one_sha256': week_one_fingerprint(normalized),
              'normalization_schedule_stable': True, 'weekly_demand_exact': True,
              'applied_to_site': False}
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during search')
    store['schedule-data-v2'] = normalized
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k:v for k,v in report.items() if k not in ('transactions','aliases')}), flush=True)


if __name__ == '__main__':
    main()
