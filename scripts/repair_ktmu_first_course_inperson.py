"""Convert a bounded batch of safe future first-course remote lessons in place."""
import argparse
import copy
import hashlib
import json
from pathlib import Path

from scripts.audit_ktmu_db import audit, participants
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_bounded import BoundedRepair
from scripts.repair_ktmu_remote_pending import group_course, pair_units
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


def is_future_first_course_remote(inst, groups, loads):
    weeks = inst.get('customWeeks') or []
    parts = participants(inst, loads)
    return (inst.get('format') == 'remote' and bool(parts) and bool(weeks) and 1 not in weeks
            and any(group_course(groups.get(gid, {})) == 1 for gid in parts))


def mixed_format_safe(engine, iid):
    """Avoid creating a new mixed-format day for any group or teacher."""
    for row in engine.by_id[iid]:
        for kind, owner in engine.owners(row):
            if kind == 'room':
                continue
            others = [other for oid, other in engine.by_owner[(kind, owner, row['date'])].items()
                      if oid != iid]
            formats = {other['i'].get('format', 'inperson') for other in others}
            if formats == {'remote'}:
                return False
    return True


def repair_first_course_inperson(data, *, limit=25):
    if limit < 1:
        raise ValueError('Conversion limit must be positive')
    engine = BoundedRepair(data)
    groups, loads, rooms = engine.maps['groups'], engine.maps['loads'], engine.maps['rooms']
    candidates = [inst for inst in engine.s['instances']
                  if is_future_first_course_remote(inst, groups, loads)]
    candidates.sort(key=lambda inst: (len(inst.get('customWeeks') or []),
                                      int(inst.get('requiredCapacity') or 0), inst['instId']))
    changes, renames = [], {}
    skipped = {'ineligible': 0, 'mixed_day': 0, 'no_same_time_room': 0}
    for inst in candidates:
        if len(changes) >= limit:
            break
        iid = inst['instId']
        old_assignment = copy.deepcopy(engine.s['assignment'].get(iid))
        if not old_assignment or not engine.eligible(iid):
            skipped['ineligible'] += 1
            continue
        if not mixed_format_safe(engine, iid):
            skipped['mixed_day'] += 1
            continue

        original = copy.deepcopy(inst)
        inst.update(format='inperson', manualFormatOverride='inperson')
        engine.room_domains.pop(iid, None)
        engine.static_cache.clear()
        ordered_rooms = sorted(engine.domains(iid), key=lambda rid: (
            bool(rooms[rid].get('isExternal')), int(rooms[rid].get('capacity') or 0),
            rooms[rid].get('name', ''), rid))
        chosen = None
        for rid in ordered_rooms:
            static = engine.static_candidate(iid, old_assignment['day'],
                                             old_assignment['period'], rid)
            if static and not engine.blockers(iid, static[1]):
                chosen = copy.deepcopy(static[0])
                break
        if chosen is None:
            inst.clear()
            inst.update(original)
            engine.room_domains.pop(iid, None)
            engine.static_cache.clear()
            skipped['no_same_time_room'] += 1
            continue

        # Remove the old remote events before changing their owner set, then add
        # the same dates and times back with a physical room owner.
        inst.clear()
        inst.update(original)
        old_rows = list(engine.by_id[iid])
        for row in old_rows:
            for kind, owner in engine.owners(row):
                engine.by_owner[(kind, owner, row['date'])].pop(iid, None)
        engine.by_id[iid] = []
        inst.update(format='inperson', manualFormatOverride='inperson',
                    manualSplit=True, userManualSplit=True,
                    blockId='', blockIndex=0, blockSize=1, blockMode='')
        engine.s['assignment'][iid] = chosen
        engine.s['unplaced'] = [value for value in engine.s.get('unplaced', []) if value != iid]
        for row in old_rows:
            engine.add_event(engine.event(inst, chosen, row['date']))
        engine.primary_cache.pop(iid, None)
        engine.room_domains.pop(iid, None)
        engine.static_cache.clear()

        persistent_child = (original.get('manualSplit') and original.get('splitFromInstId')
                            and iid != original['splitFromInstId'])
        new_id = iid if persistent_child else f'{iid}__INPERSON_MANUAL'
        if new_id != iid:
            if new_id in engine.insts:
                raise ValueError(f'In-person child ID exists: {new_id}')
            renames[iid] = new_id
        changes.append({'old_id': iid, 'new_id': new_id,
                        'weeks': list(inst.get('customWeeks') or []),
                        'day': chosen['day'], 'period': chosen['period'],
                        'room_id': chosen['roomId']})

    for old_id, new_id in renames.items():
        inst = engine.insts[old_id]
        inst.update(instId=new_id, splitFromInstId=old_id)
        engine.s['assignment'][new_id] = engine.s['assignment'].pop(old_id)
        engine.s['unplaced'] = [new_id if value == old_id else value
                                for value in engine.s.get('unplaced', [])]
    converted_ids = [row['new_id'] for row in changes]
    locked = set(engine.s.get('locked', []))
    locked.update(converted_ids)
    locked.difference_update(renames)
    engine.s['locked'] = list(dict.fromkeys(engine.s.get('locked', [])
                                            + sorted(locked - set(engine.s.get('locked', [])))))
    return {'converted_count': len(changes), 'changes': changes,
            'converted_ids': converted_ids, 'skipped': skipped}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=25)
    args = parser.parse_args()
    if args.report.exists() or args.candidate.exists():
        raise FileExistsError('Output already exists')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after = copy.deepcopy(before)
    before_conflicts = actual_conflicts(TimeRepair(before))
    before_audit = audit(before)
    groups = {row['id']: row for row in before['groups']}
    loads = {row['id']: row for row in before['loads']}
    first_remote_before = [inst for inst in before['schedule']['instances']
                           if is_future_first_course_remote(inst, groups, loads)]

    result = repair_first_course_inperson(after, limit=args.limit)
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    conflicts_after_plan = actual_conflicts(TimeRepair(after))
    if conflicts_after_plan - before_conflicts:
        raise ValueError('New real-time conflict before normalization')
    after_audit = audit(after)
    guarded = ('practice', 'room_center', 'teacher_unavailable', 'teacher_overlap',
               'room_overlap', 'daily_max', 'daily_min', 'group_mixed', 'teacher_mixed')
    regressions = {key: (before_audit['summary'][key], after_audit['summary'][key])
                   for key in guarded
                   if after_audit['summary'][key] > before_audit['summary'][key]}
    if regressions:
        raise ValueError(f'Audit regression: {regressions}')
    if after_audit['summary']['occurrence_pairs'] != before_audit['summary']['occurrence_pairs']:
        raise ValueError('Dated lesson hours changed')

    normalized = normalize_schedule(after, args.source)
    normalized_again = normalize_schedule(normalized, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized_again['schedule'][field] != normalized['schedule'][field]:
            raise ValueError(f'Site normalizer is not idempotent for candidate {field}')
    after['schedule'] = normalized['schedule']
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed during normalization')
    final_conflicts = actual_conflicts(TimeRepair(after))
    if final_conflicts - before_conflicts:
        raise ValueError('New real-time conflict after normalization')
    final_groups = {row['id']: row for row in after['groups']}
    final_loads = {row['id']: row for row in after['loads']}
    first_remote_after = [inst for inst in after['schedule']['instances']
                          if is_future_first_course_remote(inst, final_groups, final_loads)]
    if len(first_remote_before) - len(first_remote_after) != result['converted_count']:
        raise ValueError('Site normalizer did not preserve every in-person conversion')

    room_names = {row['id']: row['name'] for row in after['rooms']}
    group_names = {row['id']: row['name'] for row in after['groups']}
    final_instances = {row['instId']: row for row in after['schedule']['instances']}
    report = {
        'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
        'week_one_sha256': week_one_fingerprint(after),
        'normalization_schedule_stable': True,
        'new_real_time_conflicts': 0,
        'before_audit': before_audit['summary'], 'after_audit': audit(after)['summary'],
        'first_course_remote_before': {
            'instances': len(first_remote_before),
            'pair_units': sum(pair_units(inst, loads) for inst in first_remote_before),
        },
        'first_course_remote_after': {
            'instances': len(first_remote_after),
            'pair_units': sum(pair_units(inst, final_loads) for inst in first_remote_after),
        },
        'converted_count': result['converted_count'],
        'skipped': result['skipped'],
        'changes': [{**row,
                     'groups': [group_names[gid] for gid in participants(
                         final_instances[row['new_id']], final_loads)],
                     'room': room_names[row['room_id']],
                     'period': row['period'] + 1}
                    for row in result['changes']],
        'scope': ('Local future weeks only. Time and dates are unchanged; only lessons with '
                  'a conflict-free suitable room and no new mixed-format day are converted.'),
        'applied_to_site': False,
    }
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({key: value for key, value in report.items() if key != 'changes'},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
