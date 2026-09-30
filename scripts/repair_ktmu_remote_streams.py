"""Build safe future-only remote streams in a local KTMU preview copy."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from scripts.analyze_ktmu_residuals import canonical_load_hours
from scripts.audit_ktmu_db import audit, participants
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.optimize_ktmu_rooms import week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_remote_pending import pair_units
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts


def group_course(group):
    semester = int(group.get('curriculumSemester') or 0)
    if semester:
        return (semester + 1) // 2
    try:
        return int(str(group.get('name', '')).split('-', 1)[0])
    except ValueError:
        return 0


def stream_study_stage(group):
    course = group_course(group)
    if not course:
        return 0
    base = str(group.get('educationBase') or '')
    semesters = int(group.get('programSemesters') or 0)
    is_eleven = base == '11' or (semesters and semesters <= 6)
    return course + int(is_eleven)


def occurrence_keys(load):
    result = set()
    if (load.get('weekPattern') or 'perWeek') != 'perWeek':
        return result
    subgroup = int(load.get('subgroup') or 0)
    for week_raw, count_raw in (load.get('weeklyPairs') or {}).items():
        week = int(week_raw)
        count = max(0.0, float(count_raw or 0))
        whole = int(count + 1e-9)
        result.update(f'{week}:{layer}' for layer in range(1, whole + 1))
        if subgroup > 0 and count - whole >= .49:
            result.add(f'{week}:H')
    return result


def _is_remote_lesson_type(lesson_type):
    name = str(lesson_type.get('name') or '').strip().lower()
    return (name == 'лек' or name.startswith('лек ') or name.startswith('лек.')
            or name.startswith('лекц') or name == 'пр' or name.startswith('пр ')
            or name.startswith('пр.') or name.startswith('практич'))


def _has_physical_requirement(load, subject):
    keys = ('requiresComputerRoom', 'requiresArtRoom', 'requiresComputer',
            'requiresArt', 'requiredEquipment')
    return any(load.get(key) or subject.get(key) for key in keys)


def _eligible_stream_load(load, *, groups, subjects, teachers, lesson_types,
                          allow_enable_remote=False):
    group = groups.get(load.get('groupId'), {})
    teacher = teachers.get(load.get('teacherId'), {})
    lesson_type = lesson_types.get(load.get('typeId'), {})
    subject = subjects.get(load.get('subjectId'), {})
    return (
        group_course(group) > 1
        and not group.get('preferInPerson')
        and (bool(load.get('canBeRemote')) or allow_enable_remote)
        and bool(teacher) and not teacher.get('isVacancy')
        and _is_remote_lesson_type(lesson_type)
        and not _has_physical_requirement(load, subject)
    )


def compatible_stream_member(anchor, other, *, groups, subjects, teachers,
                             lesson_types):
    if not anchor or not other or anchor.get('id') == other.get('id'):
        return False
    if anchor.get('groupId') == other.get('groupId'):
        return False
    exact = ('subjectId', 'teacherId', 'typeId')
    if any(anchor.get(key) != other.get(key) for key in exact):
        return False
    if int(anchor.get('subgroup') or 0) != int(other.get('subgroup') or 0):
        return False
    if not _eligible_stream_load(anchor, groups=groups, subjects=subjects,
                                 teachers=teachers, lesson_types=lesson_types):
        return False
    if not _eligible_stream_load(other, groups=groups, subjects=subjects,
                                 teachers=teachers, lesson_types=lesson_types):
        return False
    group_a, group_b = groups.get(anchor.get('groupId'), {}), groups.get(other.get('groupId'), {})
    if stream_study_stage(group_a) != stream_study_stage(group_b):
        return False
    return True


def candidate_clusters(data, *, allow_enable_remote=False):
    maps = {name: {row['id']: row for row in data.get(name, [])}
            for name in ('groups', 'subjects', 'teachers', 'lessonTypes')}
    unplaced = set(data.get('schedule', {}).get('unplaced', []))
    target_load_ids = {
        inst.get('loadId')
        for inst in data.get('schedule', {}).get('instances', [])
        if inst.get('instId') in unplaced
        and any(int(week) > 1 for week in inst.get('customWeeks') or [])
    }
    buckets = defaultdict(list)
    keys_by_id = {}
    for load in data.get('loads', []):
        if load.get('remoteSubgroupLoadIds'):
            continue
        if not _eligible_stream_load(load, groups=maps['groups'],
                                     subjects=maps['subjects'], teachers=maps['teachers'],
                                     lesson_types=maps['lessonTypes'],
                                     allow_enable_remote=allow_enable_remote):
            continue
        keys = occurrence_keys(load)
        if not keys:
            continue
        # A format conversion would alter history even when week 1 is not a
        # common streamed layer. Existing remote rows can safely keep solo history.
        if (load.get('format') or 'inperson') != 'remote' and any(
                key.startswith('1:') for key in keys):
            continue
        stage = stream_study_stage(maps['groups'][load['groupId']])
        bucket = (load.get('subjectId'), load.get('teacherId'), load.get('typeId'),
                  int(load.get('subgroup') or 0), stage)
        buckets[bucket].append(load)
        keys_by_id[load['id']] = keys

    unique = {}
    for rows in buckets.values():
        future_keys = sorted({key for row in rows for key in keys_by_id[row['id']]
                              if not key.startswith('1:')})
        for key in future_keys:
            members = [row for row in rows if key in keys_by_id[row['id']]]
            if len(members) < 2 or not any(row['id'] in target_load_ids for row in members):
                continue
            common = set.intersection(*(keys_by_id[row['id']] for row in members))
            if any(value.startswith('1:') for value in common):
                continue
            ids = tuple(sorted(row['id'] for row in members))
            unique[ids] = {
                'load_ids': list(ids),
                'common_future_keys': sorted(value for value in common
                                             if not value.startswith('1:')),
                'unplaced_load_ids': sorted(set(ids) & target_load_ids),
            }
    return sorted(unique.values(), key=lambda row: (-len(row['load_ids']),
                                                     -len(row['common_future_keys']),
                                                     row['load_ids']))


def link_remote_cluster(loads, selected_ids, *, mode='remote'):
    selected = list(dict.fromkeys(selected_ids))
    if len(selected) < 2:
        raise ValueError('A remote stream needs at least two load rows')
    if mode not in ('remote', 'auto'):
        raise ValueError('Remote stream mode must be remote or auto')
    selected_set = set(selected)
    by_id = {row.get('id'): row for row in loads}
    if any(ident not in by_id for ident in selected):
        raise KeyError('Unknown load in remote stream')
    affected = set(selected)
    for ident in selected:
        affected.update(by_id[ident].get('remoteSubgroupLoadIds') or [])
    for row in loads:
        row['remoteSubgroupLoadIds'] = [ident for ident in row.get('remoteSubgroupLoadIds') or []
                                             if ident not in affected]
    for ident in selected:
        row = by_id[ident]
        row.update(format=mode, canBeRemote=True,
                   remotePercent=100 if mode == 'remote' else 50,
                   mandatoryRemoteAssemblies=0,
                   remoteSubgroupLoadIds=[other for other in selected if other != ident])


def extract_remote_stream_rows(data, *, target_load_id, donor_load_id, weeks,
                               stream_tag, units=1):
    selected_weeks = sorted({int(week) for week in weeks})
    if not selected_weeks or any(week <= 1 for week in selected_weeks):
        raise ValueError('Remote stream extraction cannot include week 1')
    units = float(units)
    if units <= 0:
        raise ValueError('Extracted pair units must be positive')
    loads = data.get('loads', [])
    by_id = {row.get('id'): row for row in loads}
    if target_load_id not in by_id or donor_load_id not in by_id:
        raise KeyError('Unknown source load for remote stream extraction')
    if target_load_id == donor_load_id:
        raise ValueError('Target and donor loads must differ')
    sources = [by_id[donor_load_id], by_id[target_load_id]]
    if any(any(row.get(key) for key in ('streamId', 'streamGroupIds',
                                        'coScheduleId', 'remoteSubgroupLoadIds'))
           for row in sources):
        raise ValueError('Source load already belongs to another relation')

    clone_ids = {
        donor_load_id: f'{donor_load_id}__REMOTE_STREAM_{stream_tag}',
        target_load_id: f'{target_load_id}__REMOTE_STREAM_{stream_tag}',
    }
    if any(ident in by_id for ident in clone_ids.values()):
        raise ValueError('Remote stream clone ID already exists')
    clones = []
    for source in sources:
        weekly = source.get('weeklyPairs') or {}
        extracted = {}
        for week in selected_weeks:
            key = str(week)
            available = float(weekly.get(key, 0) or 0)
            if available + 1e-9 < units:
                raise ValueError(f'Insufficient weekly pairs in {source["id"]}, week {week}')
            remaining = available - units
            if remaining > 1e-9:
                weekly[key] = int(remaining) if remaining.is_integer() else remaining
            else:
                weekly.pop(key, None)
            extracted[key] = int(units) if units.is_integer() else units
        clone = copy.deepcopy(source)
        clone.update(
            id=clone_ids[source['id']], weekPattern='perWeek', customWeeks=[],
            weeklyPairs=extracted, format='remote', canBeRemote=True,
            remotePercent=100, mandatoryRemoteAssemblies=0,
            streamId='', streamGroupIds=[], coScheduleId='',
            remoteStreamSplitFromLoadId=source['id'],
            remoteStreamTag=str(stream_tag),
        )
        clones.append(clone)
    donor_clone, target_clone = clones
    donor_clone['remoteSubgroupLoadIds'] = [target_clone['id']]
    target_clone['remoteSubgroupLoadIds'] = [donor_clone['id']]
    loads.extend(clones)
    return {
        'donor_clone_id': donor_clone['id'],
        'target_clone_id': target_clone['id'],
        'stream_instance_id': f'{donor_clone["id"]}__MANDO_1',
        'weeks': selected_weeks,
        'units': units,
    }


def instance_layer(inst):
    if inst.get('halfPair') or str(inst.get('instId') or '').endswith('__H'):
        return 'H'
    match = re.search(r'__L(\d+)(?:__|$)', str(inst.get('instId') or ''))
    return int(match.group(1)) if match else None


def highest_layer_for_week(load, week, layer):
    count = float((load.get('weeklyPairs') or {}).get(str(week), 0) or 0)
    if layer == 'H':
        return count - int(count) >= .49
    return layer is not None and int(count + 1e-9) == layer


def graft_candidates(data):
    maps = {name: {row['id']: row for row in data.get(name, [])}
            for name in ('groups', 'subjects', 'teachers', 'lessonTypes', 'loads')}
    schedule = data.get('schedule', {})
    instances = {row['instId']: row for row in schedule.get('instances', [])}

    def eligible(load):
        if not load or any(load.get(key) for key in (
                'streamId', 'streamGroupIds', 'coScheduleId',
                'remoteSubgroupLoadIds')):
            return False
        return _eligible_stream_load(
            load, groups=maps['groups'], subjects=maps['subjects'],
            teachers=maps['teachers'], lesson_types=maps['lessonTypes'],
            allow_enable_remote=True,
        )

    def semantic_bucket(inst):
        load = maps['loads'].get(inst.get('loadId'), {})
        group = maps['groups'].get(load.get('groupId'), {})
        return (load.get('subjectId'), load.get('teacherId'), load.get('typeId'),
                int(load.get('subgroup') or 0), stream_study_stage(group))

    assigned_by_bucket = defaultdict(list)
    for inst_id in schedule.get('assignment', {}):
        inst = instances.get(inst_id)
        if inst and eligible(maps['loads'].get(inst.get('loadId'))):
            assigned_by_bucket[semantic_bucket(inst)].append(inst)

    occupied = defaultdict(set)
    for inst_id, assignment in schedule.get('assignment', {}).items():
        inst = instances.get(inst_id)
        if not inst or not assignment:
            continue
        for group_id in participants(inst, maps['loads']):
            for week in inst.get('customWeeks') or []:
                occupied[(group_id, int(week))].add((
                    int(assignment['day']), int(assignment['period']), inst_id))

    result = []
    for target_id in schedule.get('unplaced', []):
        target = instances.get(target_id)
        target_load = maps['loads'].get(target.get('loadId') if target else None)
        target_layer = instance_layer(target or {})
        if not target or target_layer == 'H' or not eligible(target_load):
            continue
        target_weeks = {
            int(week) for week in target.get('customWeeks') or []
            if int(week) > 1
            and highest_layer_for_week(target_load, int(week), target_layer)
        }
        if not target_weeks:
            continue
        target_groups = set(participants(target, maps['loads']))
        for donor in assigned_by_bucket[semantic_bucket(target)]:
            donor_load = maps['loads'][donor['loadId']]
            donor_layer = instance_layer(donor)
            if donor_layer == 'H' or donor['loadId'] == target['loadId']:
                continue
            if donor.get('groupId') == target.get('groupId'):
                continue
            assignment = schedule['assignment'][donor['instId']]
            weeks = []
            for week in sorted(target_weeks & {int(value) for value in donor.get('customWeeks') or []}):
                if not highest_layer_for_week(donor_load, week, donor_layer):
                    continue
                if any(any((day, period) == (int(assignment['day']), int(assignment['period']))
                               for day, period, _ in occupied[(group_id, week)])
                       for group_id in target_groups):
                    continue
                weeks.append(week)
            if weeks:
                result.append({
                    'target_instance': target_id,
                    'donor_instance': donor['instId'],
                    'target_load_id': target['loadId'],
                    'donor_load_id': donor['loadId'],
                    'weeks': weeks,
                    'donor_assignment': copy.deepcopy(assignment),
                })
    return sorted(result, key=lambda row: (-len(row['weeks']),
                                           row['target_instance'],
                                           row['donor_instance']))


def future_unplaced_pair_units(data):
    loads = {row['id']: row for row in data.get('loads', [])}
    instances = {row['instId']: row for row in data.get('schedule', {}).get('instances', [])}
    return sum(
        pair_units(instances[inst_id], loads)
        for inst_id in data.get('schedule', {}).get('unplaced', [])
        if inst_id in instances
        and 1 not in (instances[inst_id].get('customWeeks') or [])
    )


def remote_share(data):
    loads = {row['id']: row for row in data.get('loads', [])}
    schedule = data.get('schedule', {})
    total = sum(pair_units(inst, loads) for inst in schedule.get('instances', []))
    remote = sum(
        pair_units(inst, loads)
        for inst in schedule.get('instances', [])
        if inst.get('format') == 'remote'
        and inst.get('instId') in schedule.get('assignment', {})
    )
    return round(remote * 100 / total) if total else 0


def _apply_graft(data, proposal, source_path, tag):
    donor_assignment = copy.deepcopy(proposal['donor_assignment'])
    meta = extract_remote_stream_rows(
        data,
        target_load_id=proposal['target_load_id'],
        donor_load_id=proposal['donor_load_id'],
        weeks=proposal['weeks'],
        stream_tag=tag,
    )
    normalized = normalize_schedule(data, source_path)
    instances = {row['instId']: row for row in normalized['schedule']['instances']}
    stream = instances.get(meta['stream_instance_id'])
    if not stream:
        raise ValueError('Site normalizer did not create the remote stream instance')
    if sorted(stream.get('customWeeks') or []) != sorted(proposal['weeks']):
        raise ValueError('Site normalizer changed remote stream weeks')
    lineage = {stream.get('loadId'), *(part.get('loadId') for part in
                                      stream.get('streamParticipants') or [])}
    expected = {meta['donor_clone_id'], meta['target_clone_id']}
    if not expected <= lineage:
        raise ValueError('Site normalizer lost a remote stream participant')
    placement = {**donor_assignment, 'roomId': None, 'extraRoomId': None}
    normalized['schedule']['assignment'][meta['stream_instance_id']] = placement
    normalized['schedule']['unplaced'] = [
        inst_id for inst_id in normalized['schedule']['unplaced']
        if inst_id != meta['stream_instance_id']
    ]
    normalized['schedule']['locked'] = list(dict.fromkeys([
        *normalized['schedule'].get('locked', []), meta['stream_instance_id']]))
    normalized = normalize_schedule(normalized, source_path)
    if normalized['schedule']['assignment'].get(meta['stream_instance_id']) != placement:
        raise ValueError('Remote stream placement did not survive normalization')
    return normalized, meta


PROTECTED_AUDIT_FIELDS = (
    'duplicate_ids', 'assignment_and_unplaced', 'orphan_assignments',
    'practice', 'room_center', 'teacher_unavailable', 'teacher_overlap',
    'room_overlap', 'daily_max', 'daily_min', 'hours',
)


def repair_remote_stream_grafts(data, source_path, *, limit=10,
                                max_attempts_per_round=30,
                                max_group_mixed_increase=12,
                                max_teacher_mixed_increase=24):
    if limit < 1 or max_attempts_per_round < 1:
        raise ValueError('Search limits must be positive')
    original = copy.deepcopy(data)
    original_week_one = week_one_fingerprint(original)
    original_hours = canonical_load_hours(original['loads'])
    original_conflicts = actual_conflicts(TimeRepair(original))
    original_audit = audit(original)['summary']
    current = copy.deepcopy(original)
    accepted = []
    rejection_counts = Counter()
    attempted = 0

    for round_index in range(limit):
        proposals = graft_candidates(current)
        if not proposals:
            break
        winner = None
        for proposal_index, base_proposal in enumerate(proposals[:max_attempts_per_round]):
            variants = [base_proposal]
            if len(base_proposal['weeks']) > 1:
                variants.extend({**base_proposal, 'weeks': [week]}
                                for week in base_proposal['weeks'])
            for variant_index, proposal in enumerate(variants):
                attempted += 1
                tag = f'b{round_index + 1}p{proposal_index + 1}v{variant_index + 1}'
                try:
                    trial, meta = _apply_graft(copy.deepcopy(current), proposal,
                                               source_path, tag)
                    before_units = future_unplaced_pair_units(current)
                    after_units = future_unplaced_pair_units(trial)
                    if after_units >= before_units:
                        raise ValueError('future_unplaced_not_improved')
                    if week_one_fingerprint(trial) != original_week_one:
                        raise ValueError('week_one_changed')
                    if canonical_load_hours(trial['loads']) != original_hours:
                        raise ValueError('load_hours_changed')
                    new_conflicts = actual_conflicts(TimeRepair(trial)) - original_conflicts
                    if new_conflicts:
                        raise ValueError('new_real_time_conflict')
                    trial_audit = audit(trial)['summary']
                    protected = {
                        field: (original_audit[field], trial_audit[field])
                        for field in PROTECTED_AUDIT_FIELDS
                        if trial_audit[field] > original_audit[field]
                    }
                    if protected:
                        raise ValueError('protected_audit_regression')
                    group_mixed_delta = trial_audit['group_mixed'] - original_audit['group_mixed']
                    teacher_mixed_delta = trial_audit['teacher_mixed'] - original_audit['teacher_mixed']
                    if group_mixed_delta > max_group_mixed_increase:
                        raise ValueError('group_mixed_budget')
                    if teacher_mixed_delta > max_teacher_mixed_increase:
                        raise ValueError('teacher_mixed_budget')
                    verify = normalize_schedule(trial, source_path)
                    for field in ('instances', 'assignment', 'unplaced', 'locked'):
                        if verify['schedule'][field] != trial['schedule'][field]:
                            raise ValueError(f'normalization_not_idempotent:{field}')
                    winner = {
                        'data': trial,
                        'record': {
                            **proposal,
                            **meta,
                            'future_unplaced_before': before_units,
                            'future_unplaced_after': after_units,
                            'group_mixed_delta_from_start': group_mixed_delta,
                            'teacher_mixed_delta_from_start': teacher_mixed_delta,
                        },
                    }
                    break
                except Exception as exc:
                    rejection_counts[str(exc)] += 1
            if winner:
                break
        if not winner:
            break
        current = winner['data']
        accepted.append(winner['record'])
        print(json.dumps({
            'accepted': len(accepted),
            'target': winner['record']['target_instance'],
            'donor': winner['record']['donor_instance'],
            'weeks': winner['record']['weeks'],
            'future_unplaced': winner['record']['future_unplaced_after'],
            'group_mixed_delta': winner['record']['group_mixed_delta_from_start'],
            'teacher_mixed_delta': winner['record']['teacher_mixed_delta_from_start'],
        }, ensure_ascii=False), flush=True)

    final_audit = audit(current)['summary']
    return current, {
        'accepted': accepted,
        'accepted_count': len(accepted),
        'attempted_variants': attempted,
        'rejections': dict(rejection_counts),
        'future_unplaced_before': future_unplaced_pair_units(original),
        'future_unplaced_after': future_unplaced_pair_units(current),
        'unplaced_templates_before': len(original['schedule']['unplaced']),
        'unplaced_templates_after': len(current['schedule']['unplaced']),
        'assignments_before': len(original['schedule']['assignment']),
        'assignments_after': len(current['schedule']['assignment']),
        'remote_share_before': remote_share(original),
        'remote_share_after': remote_share(current),
        'before_audit': original_audit,
        'after_audit': final_audit,
        'week_one_sha256': original_week_one,
        'normalization_schedule_stable': True,
        'load_hours_preserved': canonical_load_hours(current['loads']) == original_hours,
        'new_real_time_conflicts': len(actual_conflicts(TimeRepair(current)) - original_conflicts),
        'mixed_budgets': {
            'group': max_group_mixed_increase,
            'teacher': max_teacher_mixed_increase,
        },
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--max-attempts-per-round', type=int, default=30)
    parser.add_argument('--max-group-mixed-increase', type=int, default=12)
    parser.add_argument('--max-teacher-mixed-increase', type=int, default=24)
    return parser


def main():
    args = build_parser().parse_args()
    if args.report.exists() or args.candidate.exists():
        raise FileExistsError('Output already exists')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    after, report = repair_remote_stream_grafts(
        before, args.source, limit=args.limit,
        max_attempts_per_round=args.max_attempts_per_round,
        max_group_mixed_increase=args.max_group_mixed_increase,
        max_teacher_mixed_increase=args.max_teacher_mixed_increase,
    )
    if not report['accepted_count']:
        raise ValueError(f'No safe stream graft found: {report["rejections"]}')
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    report.update({
        'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
        'scope': ('Local future weeks only. Remote streams use split load rows; '
                  'week 1 and per-group weekly hours are preserved.'),
        'applied_to_site': False,
    })
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({key: value for key, value in report.items()
                      if key not in ('accepted', 'before_audit', 'after_audit')},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
