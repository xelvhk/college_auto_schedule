"""Offer remote format only to safe, future, later-course unplaced lessons."""
import argparse
import copy
import hashlib
import json
from collections import Counter
from pathlib import Path

from scripts.audit_ktmu_db import audit, participants
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_bounded import BoundedRepair
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


def group_course(group):
    semester = int(group.get('curriculumSemester') or 0)
    if semester:
        return (semester + 1) // 2
    try:
        return int(str(group.get('name', '')).split('-', 1)[0])
    except ValueError:
        return 0


def can_offer_remote(inst, groups, subjects, loads):
    parts = participants(inst, loads)
    weeks = inst.get('customWeeks') or []
    if not parts or not weeks or 1 in weeks:
        return False
    if any(group_course(groups.get(gid, {})) <= 1 or groups.get(gid, {}).get('preferInPerson')
           for gid in parts):
        return False
    subject = subjects.get(inst.get('subjectId'), {})
    physical = ('requiresComputerRoom', 'requiresArtRoom', 'requiresComputer',
                'requiresArt', 'requiredEquipment')
    return not any(subject.get(key) or inst.get(key) for key in physical)


def pair_units(inst, loads):
    weight = sum(.5 if 0 not in sgs and len(sgs) == 1 else 1
                 for sgs in participants(inst, loads).values())
    return weight * (.5 if inst.get('halfPair') else 1) * len(inst.get('customWeeks') or [])


def repair_remote_pending(data, *, max_seconds=.25, max_nodes=500):
    engine = BoundedRepair(data)
    groups, subjects = engine.maps['groups'], engine.maps['subjects']
    loads = engine.maps['loads']
    pending = [engine.insts[iid] for iid in engine.s['unplaced'] if iid in engine.insts]
    pending.sort(key=lambda inst: (-pair_units(inst, loads), inst['instId']))
    changes, converted, placed_targets, search, renames = [], [], [], Counter(), {}
    for inst in pending:
        iid, previous_format = inst['instId'], inst.get('format', 'inperson')
        previous_inst = copy.deepcopy(inst)
        converting = previous_format != 'remote'
        if converting and not can_offer_remote(inst, groups, subjects, loads):
            continue
        if not converting:
            parts = participants(inst, loads)
            if not parts or 1 in (inst.get('customWeeks') or []) or any(
                    group_course(groups.get(gid, {})) <= 1 for gid in parts):
                continue
        if converting:
            inst['format'] = 'remote'
            # normalizeStoredData regenerates graph-owned instances. These existing
            # site flags are the supported representation of a per-instance choice.
            inst['manualSplit'] = True
            inst['userManualSplit'] = True
            engine.room_domains.pop(iid, None)
            engine.static_cache.clear()
        patch = engine.find_patch(iid, max_displaced=2, max_nodes=max_nodes, max_seconds=max_seconds)
        search['attempted'] += 1
        search['limited'] += bool(engine.search_stats.get('limited'))
        if not patch:
            if converting:
                inst.clear()
                inst.update(previous_inst)
                engine.room_domains.pop(iid, None)
                engine.static_cache.clear()
            continue
        result = engine.commit(patch)
        changes.extend(result['changes'])
        placed_targets.append(iid)
        if converting:
            converted.append(iid)
            if not (inst.get('manualSplit') and inst.get('splitFromInstId')
                    and inst['instId'] != inst['splitFromInstId']):
                new_id = iid + '__REMOTE_MANUAL'
                if new_id in engine.insts:
                    raise ValueError(f'Remote child ID exists: {new_id}')
                renames[iid] = new_id
    for old_id, new_id in renames.items():
        inst = engine.insts[old_id]
        inst.update(instId=new_id, manualSplit=True, userManualSplit=True,
                    splitFromInstId=old_id, blockId='', blockIndex=0,
                    blockSize=1, blockMode='')
        engine.s['assignment'][new_id] = engine.s['assignment'].pop(old_id)
    for row in changes:
        if row['instance'] in renames:
            row['instance'] = renames[row['instance']]
    converted = [renames.get(iid, iid) for iid in converted]
    placed_targets = [renames.get(iid, iid) for iid in placed_targets]
    changed_ids = {row['instance'] for row in changes}
    engine.s['locked'] = list(engine.s.get('locked', [])) + sorted(
        changed_ids - set(engine.s.get('locked', [])))
    return {'changes': changes, 'converted': converted, 'placed_targets': placed_targets,
            'search': dict(search), 'renames': renames}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--max-seconds', type=float, default=.25)
    parser.add_argument('--max-nodes', type=int, default=500)
    return parser


def main():
    args = build_parser().parse_args()
    if args.report.exists() or args.candidate.exists():
        raise FileExistsError('Output already exists')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after = copy.deepcopy(before)
    before_conflicts = actual_conflicts(TimeRepair(before))
    result = repair_remote_pending(after, max_seconds=args.max_seconds,
                                   max_nodes=args.max_nodes)
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    extra = actual_conflicts(TimeRepair(after)) - before_conflicts
    if extra:
        raise ValueError(f'New actual-time conflicts: {len(extra)}')
    normalized = normalize_schedule(after, args.source)
    normalized_again = normalize_schedule(normalized, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized_again['schedule'][field] != normalized['schedule'][field]:
            raise ValueError(f'Site normalizer is not idempotent for candidate {field}')
    after['schedule'] = normalized['schedule']
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed during site normalization')
    extra = actual_conflicts(TimeRepair(after)) - before_conflicts
    if extra:
        raise ValueError(f'New actual-time conflicts after normalization: {len(extra)}')
    groups = {x['id']: x for x in after['groups']}
    loads = {x['id']: x for x in after['loads']}
    insts = {x['instId']: x for x in after['schedule']['instances']}
    first_remote = [i for i in after['schedule']['instances'] if i.get('format') == 'remote'
                    and 1 not in (i.get('customWeeks') or []) and any(
                        group_course(groups.get(gid, {})) == 1 for gid in participants(i, loads))]
    report = {
        'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
        'week_one_sha256': week_one_fingerprint(after),
        'normalization_schedule_stable': True,
        'new_actual_time_conflicts': 0,
        'before_audit': audit(before)['summary'], 'after_audit': audit(after)['summary'],
        'placed_target_count': len(result['placed_targets']),
        'placed_pair_units': sum(pair_units(insts[iid], loads) for iid in result['placed_targets']),
        'converted_to_remote_count': len(result['converted']),
        'converted_to_remote_ids': result['converted'],
        'assignment_changes': result['changes'], 'search': result['search'],
        'search_budget': {
            'max_seconds_per_search': args.max_seconds,
            'max_nodes_per_search': args.max_nodes,
        },
        'first_course_new_remote_ids': sorted(set(result['converted']) & {i['instId'] for i in first_remote}),
        'existing_future_first_course_remote': {
            'instances': len(first_remote), 'pair_units': sum(pair_units(i, loads) for i in first_remote)},
        'scope': 'Local future weeks only. No new remote lessons for first course. Physical room/equipment requirements excluded.',
        'applied_to_site': False,
    }
    if report['first_course_new_remote_ids']:
        raise ValueError('First course was converted to remote')
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k not in ('assignment_changes', 'converted_to_remote_ids')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
