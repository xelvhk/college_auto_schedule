"""Explain remaining input contradictions; never change hours or room facts."""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

from scripts.audit_ktmu_db import audit, participants, read_db, room_issues
from scripts.optimize_ktmu_rooms import first_week_ids


def canonical_load_hours(loads):
    buckets = defaultdict(list)
    for load in loads:
        subgroup = int(load.get('subgroup') or 0)
        if subgroup not in (0, 1, 2):
            raise ValueError('More than two subgroups requires a group-specific weighting rule')
        members = tuple(sorted({load['groupId'], *load.get('streamGroupIds', [])}))
        stream = load.get('streamId') or (('implicit', members, load.get('teacherId'), load.get('format'))
                                        if load.get('streamGroupIds') else ('solo', load['id']))
        buckets[(stream, load['subjectId'], load['typeId'], subgroup)].append(load)
    result = defaultdict(float)
    for (_, subject, lesson_type, subgroup), rows in buckets.items():
        groups = {g for row in rows for g in (row['groupId'], *row.get('streamGroupIds', []))}
        for gid in groups:
            selected = [row for row in rows if row['groupId'] == gid]
            if not selected:
                patterns = {json.dumps(row.get('weeklyPairs', {}), sort_keys=True) for row in rows}
                if len(patterns) != 1:
                    raise ValueError(f'Unequal stream graphs without own load for group {gid}')
                selected = rows[:1]
            result[(gid, subject, lesson_type)] += sum(
                sum(float(n or 0) for n in row.get('weeklyPairs', {}).values()) * (1 if subgroup else 2)
                for row in selected)
    return result


def residuals(data):
    maps = {key: {r['id']: r for r in data.get(key, [])}
            for key in ('groups', 'teachers', 'subjects', 'loads', 'rooms', 'lessonTypes')}
    hours = canonical_load_hours(data['loads'])
    original_hours = audit(data)['details'].get('hours', [])
    corrected = []
    resolved = []
    for group in data['groups']:
        for plan in data['curriculumPlan']:
            if (plan['specialtyId'] != group['specialtyId'] or plan.get('educationBase', '9') != group.get('educationBase', '9')
                    or int(plan['semesterNumber']) != int(group.get('curriculumSemester') or 1)):
                continue
            total = hours[(group['id'], plan['subjectId'], plan['lessonTypeId'])]
            row = {'group': group['name'], 'subject': maps['subjects'][plan['subjectId']]['name'],
                   'type': maps['lessonTypes'][plan['lessonTypeId']]['name'], 'plan_id': plan['id'],
                   'planned': plan['totalHours'], 'loads': total, 'delta': total - plan['totalHours']}
            if row['delta']:
                corrected.append(row)
            elif any(old['group'] == row['group'] and old['plan_id'] == row['plan_id'] for old in original_hours):
                resolved.append(row)
    protected = first_week_ids(data)
    blocked = []
    for inst in data['schedule']['instances']:
        if inst['instId'] in protected or inst['instId'] not in data['schedule']['assignment'] or inst.get('format') == 'remote':
            continue
        if inst.get('twoRooms') or data['schedule']['assignment'][inst['instId']].get('extraRoomId'):
            continue
        load = maps['loads'].get(inst.get('loadId'), {})
        teacher = maps['teachers'].get(inst.get('teacherId'), {})
        capacity = 0
        for gid, sg in participants(inst, maps['loads']).items():
            group = maps['groups'][gid]
            size, count = int(group.get('students') or 0), max(1, int(group.get('subgroupCount') or 2))
            capacity += size if 0 in sg else min(size, math.ceil(size / count) * len(sg))
        effective = {**inst, 'requiredCapacity': max(capacity, inst.get('requiredCapacity') or 0)}
        subject = maps['subjects'][inst['subjectId']]
        strict = [r for r in data['rooms'] if not room_issues(r, subject, effective)
                  and (not load.get('allowedRoomIds') or r['id'] in load['allowedRoomIds'])
                  and (not teacher.get('dedicatedRoomId') or r['id'] == teacher['dedicatedRoomId'])]
        if strict:
            continue
        relaxed = {**effective, 'dedicatedRoomId': '', 'allowedRoomIds': []}
        alternatives = [r['name'] for r in data['rooms'] if not room_issues(r, subject, relaxed)]
        blocked.append({'instance': inst['instId'], 'group': maps['groups'][inst['groupId']]['name'],
                        'subject': subject['name'], 'capacity': effective['requiredCapacity'],
                        'dedicated': maps['rooms'].get(teacher.get('dedicatedRoomId') or inst.get('dedicatedRoomId'), {}).get('name', ''),
                        'allowed': [maps['rooms'].get(r, {}).get('name', r) for r in set(inst.get('allowedRoomIds', []) + load.get('allowedRoomIds', []))],
                        'alternatives_only_if_binding_approved': alternatives,
                        'cause': 'binding_conflicts_with_subject_or_capacity' if alternatives else 'no_room_meets_subject_and_capacity'})
    return {'hours_as_site_rows': len(original_hours), 'hours_stream_corrected_rows': len(corrected),
            'false_hours_warnings': resolved, 'remaining_hours': corrected,
            'room_input_blockers': blocked,
            'notice': 'Read-only diagnosis. Proposed room alternatives require approval; no restrictions were relaxed.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    if args.report.exists() or args.report.with_suffix('.csv').exists():
        raise FileExistsError('Report exists')
    data, fingerprint = read_db(args.database)
    result = residuals(data)
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump({'source': str(args.database.resolve()), 'source_sha256': fingerprint, **result}, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    with args.report.with_suffix('.csv').open('x', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle, delimiter=';')
        writer.writerow(['ID', 'Группа', 'Дисциплина', 'Нужно мест', 'Закреплённый кабинет', 'Разрешённые', 'Варианты при согласованном изменении закрепления', 'Причина'])
        for row in result['room_input_blockers']:
            writer.writerow([row['instance'], row['group'], row['subject'], row['capacity'], row['dedicated'],
                             ', '.join(row['allowed']), ', '.join(row['alternatives_only_if_binding_approved']), row['cause']])
    print(json.dumps({key: len(value) if isinstance(value, list) else value for key, value in result.items()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
