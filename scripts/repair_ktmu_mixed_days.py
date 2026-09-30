"""Harmonize future group/teacher dates without deleting educational demand."""
import copy
import time
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_real_time_overlaps import conflict_week
from scripts.repair_ktmu_remote_pending import can_offer_remote, group_course
from scripts.repair_ktmu_weekly import WeeklyRepair, validate_candidate


def mixed_days(engine):
    return {key for key, rows in engine.by_owner.items()
            if key[0] != 'room' and conflict_week(engine.cfg, key) > 1
            and len({r['i'].get('format', 'inperson') for r in rows.values()}) > 1}


class MixedTimeRepair(WeeklyRepair):
    def structurally_eligible(self, iid):
        # First-course remote lessons need an in-person conversion, not a move
        # that consolidates them into a new remote-only day.
        return super().structurally_eligible(iid) and not (
            self.insts[iid].get('format') == 'remote' and any(
                group_course(self.maps['groups'][g]) <= 1 for g in self.parts[iid]))

    def validate_patch(self, patch):
        score = super().validate_patch(patch)
        if score is None:
            return None
        additions = {iid: self.static_candidate(iid, a['day'], a['period'], a.get('roomId'))[1]
                     for iid, a in patch.items()}
        keys = {(kind, owner, row['date']) for iid in patch
                for row in self.by_id[iid] + additions[iid]
                for kind, owner in self.owners(row) if kind != 'room'}
        resolved = 0
        for kind, owner, dt in keys:
            old = list(self.by_owner[(kind, owner, dt)].values())
            new = [r for r in old if r['i']['instId'] not in patch]
            new += [r for rows in additions.values() for r in rows
                    if r['date'] == dt and (kind, owner) in self.owners(r)]
            before_formats = {r['i'].get('format', 'inperson') for r in old}
            after_formats = {r['i'].get('format', 'inperson') for r in new}
            if len(after_formats) > 1 and len(before_formats) <= 1:
                return None
            if (kind == 'group' and group_course(self.maps['groups'][owner]) <= 1
                    and after_formats == {'remote'} and before_formats != {'remote'}):
                return None
            resolved += len(before_formats) > 1 and len(after_formats) <= 1
        return score + resolved * 100 if resolved else None


def repair_mixed_times(data, *, limit=80, max_seconds=180, per_search_seconds=.8,
                       max_depth=1, progress=None):
    engine = MixedTimeRepair(data)
    before = mixed_days(engine)
    deadline = time.monotonic() + max_seconds
    targets = set()
    for key in before:
        rows = engine.by_owner[key]
        for fmt in ('inperson', 'remote'):
            minority = [i for i,r in rows.items() if r['i'].get('format', 'inperson') != fmt]
            if len(minority) == 1:
                targets.add((minority[0], conflict_week(engine.cfg, key)))
    transactions, aliases, attempts, limited = [], {}, 0, 0
    for iid, week in sorted(targets):
        if len(transactions) >= limit or time.monotonic() >= deadline:
            break
        if not engine.can_detach(iid, week):
            continue
        child, undo = engine.detach(iid, week)
        engine.conflict_ids = {child}
        attempts += 1
        found = engine.find_weekly_patch(child, max_displaced=max_depth,
            max_seconds=min(per_search_seconds, max(.001, deadline-time.monotonic())))
        limited += engine.search_stats['limited']
        if found is None:
            undo()
            continue
        patch, blocker_aliases = found
        result = engine.commit(patch)
        engine.protected.update(patch)
        aliases.update({child: iid, **blocker_aliases})
        transactions.append({'origin': iid, 'week': week, **result})
        if progress and len(transactions) % 10 == 0:
            progress({'transactions': len(transactions), 'mixed_remaining': len(mixed_days(engine))})
    engine.s['locked'] = list(engine.s.get('locked', [])) + sorted(set(aliases) - set(engine.s.get('locked', [])))
    after = mixed_days(engine)
    if after - before:
        raise ValueError('New mixed dates after time repair')
    return {'transactions': transactions, 'aliases': aliases, 'attempts': attempts,
            'search_limited': limited, 'time_limited': time.monotonic() >= deadline,
            'mixed_before': dict(Counter(k[0] for k in before)),
            'mixed_after': dict(Counter(k[0] for k in after)), 'fully_uniform': not after}


class MixedDayRepair(WeeklyRepair):
    def find_weekly_patch(self, iid, **options):
        # A first-course remote lesson may be converted to in-person, but must
        # not be relocated as a still-remote blocker to make another fix work.
        protected = self.protected
        self.protected = protected | {i for i, inst in self.insts.items()
            if inst.get('format') == 'remote' and any(
                group_course(self.maps['groups'][g]) <= 1 for g in self.parts[i])}
        try:
            return super().find_weekly_patch(iid, **options)
        finally:
            self.protected = protected

    def harmonize(self, key, target_format, *, max_changes=4, deadline=None, expand=False,
                  allow_moves=False, max_displaced=0):
        """Atomic format/room changes, optionally moved within the same week.

        This is an incremental repair: the target date becomes uniform, no new
        mixed resource dates appear, but unrelated old violations may remain.
        """
        if target_format not in ('inperson', 'remote') or key[0] == 'room':
            raise ValueError('Expected a group/teacher date and a known format')
        week = conflict_week(self.cfg, key)
        rows = self.by_owner.get(key, {})
        if week <= 1 or len({r['i'].get('format', 'inperson') for r in rows.values()}) < 2:
            return None
        targets = {iid for iid, r in rows.items() if r['i'].get('format', 'inperson') != target_format}
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            if not targets or len(targets) > max_changes or any(not self.can_detach(i, week) for i in targets):
                return None
            if target_format == 'remote' and any(not can_offer_remote(
                    self.insts[i], self.maps['groups'], self.maps['subjects'], self.maps['loads']) for i in targets):
                return None
            affected = {owner_key for i in targets for row in self.by_id[i] if row['date'] == key[2]
                        for owner_key in ((kind, owner, row['date']) for kind, owner in self.owners(row))
                        if owner_key[0] != 'room'}
            extra = set()
            if expand:
                for owner_key in affected:
                    neighbors = self.by_owner[owner_key]
                    formats = {r['i'].get('format', 'inperson') for r in neighbors.values()}
                    # Extend only when this conversion would create a NEW mixed
                    # day. Existing mixed neighbors may be repaired later.
                    if len(formats) == 1 and target_format not in formats:
                        extra.update(set(neighbors) - targets)
            if not extra:
                break
            targets.update(extra)
        targets = sorted(targets)

        def mixed_affected():
            return {k for k in affected if len({r['i'].get('format', 'inperson')
                    for r in self.by_owner[k].values()}) > 1}

        before_mixed = mixed_affected()
        children, aliases, undos = [], {}, []
        accepted = False
        old_conflict_ids = self.conflict_ids
        try:
            for iid in targets:
                child, undo = self.detach(iid, week)
                children.append(child)
                aliases[child] = iid
                undos.append(undo)
                inst = self.insts[child]
                assignment = copy.deepcopy(self.s['assignment'][child])
                # Remove events with their old owner set before changing format.
                self._remove_node(child)
                inst.update(format=target_format, manualFormatOverride=target_format)
                self._add_node(inst, assignment)
            after_mixed = mixed_affected()
            if key in after_mixed or after_mixed - before_mixed:
                return None
            self.conflict_ids = set(children)  # Admit constraint-safe score-neutral changes.

            def search(pending, patch, replacements):
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                if not pending:
                    return patch if self.validate_patch(patch) is not None else None
                iid, *rest = pending
                old = self.s['assignment'][iid]
                slots = [(old['day'], old['period'])]
                if allow_moves:
                    slots += [(d, p) for d in range(len(self.cfg['activeDays']))
                              for p in range(self.cfg['periodsPerDay']) if (d, p) not in slots]
                for day, period in slots:
                    for rid in self.domains(iid):
                        if deadline is not None and time.monotonic() >= deadline:
                            return None
                        static = self.static_candidate(iid, day, period, rid)
                        if not static or self.blockers(iid, static[1], children, replacements):
                            continue
                        found = search(rest, {**patch, iid: static[0]}, {**replacements, iid: static[1]})
                        if found is not None:
                            return found
                return None

            patch = search(children, {}, {})
            if patch is None and allow_moves and max_displaced and len(children) == 1:
                remaining = deadline-time.monotonic() if deadline is not None else 2
                if remaining > 0:
                    found = self.find_weekly_patch(children[0], max_displaced=max_displaced, max_seconds=remaining)
                    if found is not None:
                        patch, blocker_aliases = found
                        aliases.update(blocker_aliases)
            if patch is None:
                return None
            result = self.commit(patch)
            self.protected.update(patch)
            accepted = True
            return {'target': key, 'format': target_format, 'children': children,
                    'aliases': aliases, 'resolved_dates': sorted(before_mixed - after_mixed), **result}
        finally:
            self.conflict_ids = old_conflict_ids
            if not accepted:
                for undo in reversed(undos):
                    undo()


def repair_mixed_days(data, *, limit=120, max_seconds=240, progress=None, expand=False, max_changes=4,
                      allow_moves=False, per_search_seconds=.8, max_displaced=0):
    if limit <= 0 or max_seconds <= 0:
        raise ValueError('Expected positive limits')
    engine = MixedDayRepair(data)
    deadline = time.monotonic() + max_seconds
    before = mixed_days(engine)
    targets = []
    for key in sorted(before):
        counts = Counter(r['i'].get('format', 'inperson') for r in engine.by_owner[key].values())
        for fmt in ('inperson', 'remote'):
            targets.append((sum(n for f,n in counts.items() if f != fmt), key, fmt))
    targets.sort()
    transactions, aliases = [], {}
    attempts = 0
    for _, key, fmt in targets:
        if len(transactions) >= limit or time.monotonic() >= deadline:
            break
        attempts += 1
        target_deadline = min(deadline, time.monotonic() + per_search_seconds) if allow_moves else deadline
        result = engine.harmonize(key, fmt, deadline=target_deadline, expand=expand,
                                  max_changes=max_changes, allow_moves=allow_moves, max_displaced=max_displaced)
        if result is None:
            continue
        transactions.append(result)
        aliases.update(result['aliases'])
        if progress and len(transactions) % 20 == 0:
            progress({'transactions': len(transactions), 'mixed_remaining': len(mixed_days(engine))})
    changed = set(aliases)
    engine.s['locked'] = list(engine.s.get('locked', [])) + sorted(changed - set(engine.s.get('locked', [])))
    after = mixed_days(engine)
    if after - before:
        raise ValueError('New mixed days')
    return {'transactions': transactions, 'aliases': aliases, 'attempts': attempts,
            'mixed_before': dict(Counter(k[0] for k in before)),
            'mixed_after': dict(Counter(k[0] for k in after)),
            'time_limited': time.monotonic() >= deadline,
            'fully_uniform': not after}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('storage', 'candidate', 'report', 'source'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--limit', type=int, default=120)
    parser.add_argument('--max-seconds', type=float, default=240)
    parser.add_argument('--time-moves', action='store_true')
    parser.add_argument('--expand', action='store_true', help='Jointly harmonize affected participant dates')
    parser.add_argument('--move-formats', action='store_true', help='Allow format changes to find a new slot in the same week')
    parser.add_argument('--format-depth', type=int, choices=(0, 1, 2), default=0)
    parser.add_argument('--max-changes', type=int, default=4)
    parser.add_argument('--per-search-seconds', type=float, default=.8)
    parser.add_argument('--max-depth', type=int, choices=(0, 1, 2, 3), default=1)
    args = parser.parse_args()
    if args.candidate.exists() or args.report.exists():
        raise FileExistsError('Outputs already exist')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after = copy.deepcopy(before)
    repair = repair_mixed_times if args.time_moves else repair_mixed_days
    options = ({'per_search_seconds': args.per_search_seconds, 'max_depth': args.max_depth} if args.time_moves
               else {'expand': args.expand, 'max_changes': args.max_changes,
                     'allow_moves': args.move_formats, 'per_search_seconds': args.per_search_seconds,
                     'max_displaced': args.format_depth})
    result = repair(after, limit=args.limit, max_seconds=args.max_seconds,
                    progress=lambda row: print(json.dumps(row), flush=True), **options)
    if not result['transactions']:
        print(json.dumps(result), flush=True)
        return
    validate_candidate(before, after, result['aliases'])
    normalized = normalize_schedule(after, args.source)
    again = normalize_schedule(normalized, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized['schedule'][field] != again['schedule'][field]:
            raise ValueError(f'Unstable normalization: {field}')
    validation = validate_candidate(before, normalized, result['aliases'])
    before_mixed = mixed_days(WeeklyRepair(before))
    final_mixed = mixed_days(WeeklyRepair(normalized))
    if final_mixed != mixed_days(WeeklyRepair(after)) or final_mixed - before_mixed:
        raise ValueError('Normalizer changed mixed dates')
    for tx in result['transactions']:
        for change in tx['changes']:
            if normalized['schedule']['assignment'].get(change['instance']) != change['after']:
                raise ValueError('Normalizer changed a chosen assignment')
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during repair')
    report = {**result, **validation, 'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
              'week_one_sha256': week_one_fingerprint(normalized),
              'weekly_demand_exact': True, 'normalization_schedule_stable': True,
              'applied_to_site': False}
    store['schedule-data-v2'] = normalized
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k:v for k,v in report.items() if k not in ('transactions','aliases')}), flush=True)


if __name__ == '__main__':
    main()
