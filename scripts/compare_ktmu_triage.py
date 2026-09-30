"""Read-only comparison of the attached storage, emergency proposal and draft."""
import argparse
import copy
import hashlib
import json
import subprocess
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from scripts.audit_ktmu_db import audit, occurrences, participants, read_db, room_ids
from scripts.optimize_ktmu_rooms import first_week_ids, week_one_fingerprint
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts
from scripts.ktmu_site_runtime import normalize_schedule


def build_candidate(source, proposal):
    old = source['schedule']['assignment']
    after = proposal['assignmentAfterDryRun']
    added = proposal['addedAssignment']
    ids = {i['instId'] for i in source['schedule']['instances']}
    if old.keys() & added.keys() or {**old, **added} != after:
        raise ValueError('Proposal overwrites or loses existing assignments')
    if after.keys() - ids or ids - after.keys() != set(proposal['remainingUnplaced']):
        raise ValueError('Proposal has orphan IDs or inconsistent remainder')
    result = copy.deepcopy(source)
    result['schedule']['assignment'] = copy.deepcopy(after)
    result['schedule']['unplaced'] = list(proposal['remainingUnplaced'])
    return result


def dimensions(data):
    s = data['schedule']
    week1 = first_week_ids(data)
    return {**{k: len(data[k]) for k in ('groups', 'teachers', 'rooms', 'loads', 'curriculumPlan')},
            **{k: len(s[k]) for k in ('instances', 'assignment', 'unplaced', 'locked')},
            'week_one_assignments': len(week1 & s['assignment'].keys()),
            'week_one_sha256': week_one_fingerprint(data)}


def compare(storage, proposal, current, original):
    emergency = build_candidate(storage, proposal)
    additions = proposal['addedAssignment']
    sa, ea, ca = audit(storage), audit(emergency), audit(current)
    reference_diff = {}
    for key in ('config', 'groups', 'teachers', 'subjects', 'lessonTypes', 'rooms', 'loads', 'curriculumPlan',
                'practices', 'substitutions', 'groupDayBlocks', 'groupSlotBlocks', 'groupDayFreezes', 'groupScheduleFreezes'):
        a, b = storage.get(key), current.get(key)
        row = {'equal_current': a == b, 'equal_original': a == original.get(key)}
        if isinstance(a, list) and a and isinstance(a[0], dict) and 'id' in a[0]:
            left, right = {r['id']: r for r in a}, {r['id']: r for r in b or []}
            row.update(only_storage=sorted(left.keys() - right.keys()), only_current=sorted(right.keys() - left.keys()),
                       changed_ids=sorted(k for k in left.keys() & right.keys() if left[k] != right[k]))
        reference_diff[key] = row
    old_actual, new_actual = actual_conflicts(TimeRepair(storage)), actual_conflicts(TimeRepair(emergency))
    insts = {i['instId']: i for i in storage['schedule']['instances']}
    start, end = date.fromisoformat(storage['config']['semesterStart']), date.fromisoformat(storage['config']['semesterEnd'])
    monday = start - timedelta(days=start.weekday())
    outside = []
    for iid, a in additions.items():
        for week in insts[iid]['customWeeks']:
            dt = monday + timedelta(days=(week - 1) * 7 + a['day'])
            if not start <= dt <= end:
                outside.append({'instance': iid, 'date': dt.isoformat()})
    return {'dimensions': {k: dimensions(v) for k, v in [('storage', storage), ('emergency', emergency), ('current', current)]},
            'reference_diff': reference_diff, 'audit': {'storage': sa['summary'], 'emergency': ea['summary'], 'current': ca['summary']},
            'proposal_added': len(additions), 'proposal_remaining': len(proposal['remainingUnplaced']),
            'proposal_added_week_one': sorted(first_week_ids(storage) & additions.keys()),
            'violations_on_added_assignments': {k: [r for r in ea['details'].get(k, []) if r.get('instance') in additions]
                for k in ('calendar', 'practice', 'teacher_unavailable', 'room_center', 'group_block', 'group_slot_block')},
            'added_outside_semester': outside,
            'new_actual_time_conflicts': [list(r) for r in sorted(new_actual - old_actual)],
            'new_actual_time_conflict_counts': dict(Counter(r[0] for r in new_actual - old_actual)),
            'half_pair_without_half': [i for i, a in additions.items() if insts[i].get('halfPair') and a.get('half') is None],
            'two_rooms_without_extra': [i for i, a in additions.items() if insts[i].get('twoRooms') and not a.get('extraRoomId')],
            'warning': 'No proposal applied; attached script was read, not executed. Actual-time comparison is conservative for half-pairs/manual sharing.'}


def event_counter(data, instance_ids=None):
    loads = {r['id']: r for r in data['loads']}
    result = Counter()
    for dt, inst, a in occurrences(data):
        if instance_ids is not None and inst['instId'] not in instance_ids:
            continue
        for gid, sgs in participants(inst, loads).items():
            result[(dt, gid, tuple(sorted(sgs)), inst['subjectId'], inst.get('typeId'), inst.get('teacherId'),
                    inst.get('format', 'inperson'), a['period'], tuple(sorted(room_ids(a))), a.get('half'))] += 1
    return result


def probe_normalization(data, source_path, exception_ids):
    normalized = normalize_schedule(data, source_path)
    old_events, new_events = event_counter(data), event_counter(normalized)
    missing, added = old_events - new_events, new_events - old_events
    start = date.fromisoformat(data['config']['semesterStart'])
    week1_end = (start + timedelta(days=6 - start.weekday())).isoformat()
    exceptions = []
    for iid in exception_ids:
        expected = event_counter(data, {iid})
        exceptions.append({'instance': iid, 'same_id_assignment_preserved': normalized['schedule']['assignment'].get(iid) == data['schedule']['assignment'][iid],
                           'same_id_locked': iid in normalized['schedule']['locked'],
                           'missing_group_date_events': sum((expected - new_events).values())})
    return {'source': str(source_path.resolve()), 'source_sha256': hashlib.sha256(source_path.read_bytes()).hexdigest(),
            'before': dimensions(data), 'after': dimensions(normalized),
            'missing_group_date_events': sum(missing.values()), 'added_group_date_events': sum(added.values()),
            'week_one_missing_events': sum(v for k, v in missing.items() if k[0] <= week1_end),
            'week_one_added_events': sum(v for k, v in added.items() if k[0] <= week1_end),
            'manual_exceptions': exceptions, 'no_database_written': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--proposal', type=Path, required=True)
    parser.add_argument('--current', type=Path, required=True)
    parser.add_argument('--original', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--frontend', type=Path)
    parser.add_argument('--binding-report', type=Path)
    args = parser.parse_args()
    if args.report.exists():
        raise FileExistsError('Report exists')
    storage = json.loads(args.storage.read_text())['schedule-data-v2']
    proposal = json.loads(args.proposal.read_text())
    current, current_hash = read_db(args.current)
    original, _ = read_db(args.original)
    result = compare(storage, proposal, current, original)
    result['sources'] = {key: {'path': str(path.resolve()), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                         for key, path in [('storage', args.storage), ('proposal', args.proposal)]}
    result['current_json_sha256'] = current_hash
    print(json.dumps({'audit': result['audit'], 'added_week_one': len(result['proposal_added_week_one']),
                      'new_actual_conflicts': result['new_actual_time_conflict_counts']}, ensure_ascii=False), flush=True)
    if args.frontend:
        exceptions = json.loads(args.binding_report.read_text())['manual_binding_exception_ids'] if args.binding_report else []
        try:
            result['normalization'] = probe_normalization(current, args.frontend, exceptions)
        except (subprocess.SubprocessError, ValueError) as exc:
            result['normalization'] = {'error': str(exc), 'no_database_written': True}
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    print(str(args.report.resolve()))


if __name__ == '__main__':
    main()
