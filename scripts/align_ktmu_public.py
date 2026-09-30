"""Align a local draft to an explicitly approved public reference, offline only."""
from __future__ import annotations

import copy
import argparse
import json
import sqlite3
import subprocess
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from scripts.audit_ktmu_db import audit, read_db
from scripts.optimize_ktmu_rooms import digest, week_one_fingerprint


def lineage(inst):
    return {v for v in [inst.get('loadId'), *(p.get('loadId') for p in inst.get('streamParticipants', []))] if v}


def core(inst):
    return digest({k: inst.get(k) or default for k, default in (
        ('subjectId', ''), ('teacherId', ''), ('typeId', ''), ('subgroup', 0),
        ('format', 'inperson'), ('halfPair', False))} | {
            'loads': sorted(lineage(inst)),
            'groups': sorted({inst['groupId'], *inst.get('streamGroupIds', []),
                              *(p['groupId'] for p in inst.get('streamParticipants', []))}),
        })


def align_public(data, payload, skeleton):
    public = payload['data']
    if payload.get('publicationStatus') != 'published':
        raise ValueError('Reference is not a published snapshot')
    for key in ('config', 'groups', 'teachers', 'subjects', 'lessonTypes', 'practices'):
        if data.get(key) != public.get(key):
            raise ValueError(f'Unapproved change in reference: {key}')
    p = public['schedule']
    if any(i.get('weekPattern') != 'custom' or i.get('customWeeks') != [1] for i in p['instances']):
        raise ValueError('Expected an explicit week-one-only publication')
    old_loads = {l['id']: l for l in data['loads']}
    new_loads = {l['id']: l for l in public['loads']}
    if old_loads.keys() != new_loads.keys():
        raise ValueError('Load IDs changed; manual review required')
    changed = {lid for lid in old_loads if old_loads[lid] != new_loads[lid]}
    allowed_fields = {'weeklyPairs', 'graphMode', 'graphLocked', 'remoteSubgroupLoadIds'}
    for lid in changed:
        if any(old_loads[lid].get(k) != new_loads[lid].get(k)
               for k in (old_loads[lid].keys() | new_loads[lid].keys()) - allowed_fields):
            raise ValueError(f'Unreviewed load field: {lid}')
    schedule = data['schedule']
    future = []
    for inst in schedule['instances']:
        if inst.get('weekPattern') != 'custom':
            raise ValueError('Non-custom weeks need explicit migration')
        weeks = [w for w in inst['customWeeks'] if w > 1]
        if weeks:
            future.append({**copy.deepcopy(inst), 'customWeeks': weeks})
    affected = set(changed)
    while True:
        expanded = affected | set().union(*(lineage(i) for i in future + skeleton if lineage(i) & affected))
        if expanded == affected:
            break
        affected = expanded
    selected = [i for i in skeleton if lineage(i) & affected]
    expected = set().union(*(lineage(i) for i in selected))
    for lid in affected:
        if any(int(w) > 1 and float(n or 0) > 0 for w, n in new_loads[lid].get('weeklyPairs', {}).items()) and lid not in expected:
            raise ValueError(f'Generator omitted an affected load: {lid}')

    instances = copy.deepcopy(p['instances'])
    assignments = copy.deepcopy(p['assignment'])
    locked = list(p.get('locked', []))
    unplaced = list(p.get('unplaced', []))
    used = {i['instId'] for i in instances}
    if len(used) != len(instances) or assignments.keys() - used:
        raise ValueError('Ambiguous public IDs')
    renamed = {}
    old_locked = set(schedule.get('locked', []))

    def append(inst, placement, is_locked=False):
        row = copy.deepcopy(inst)
        base = row['instId']
        if base in used:
            candidate = f'{base}__FUTURE_' + '-'.join(map(str, row['customWeeks']))
            suffix = 2
            while candidate in used:
                candidate = f'{base}__FUTURE_{suffix}'
                suffix += 1
            row.update(instId=candidate, manualSplit=True, splitFromInstId=base)
            renamed.setdefault(base, []).append(candidate)
        used.add(row['instId'])
        instances.append(row)
        if placement is None:
            unplaced.append(row['instId'])
        else:
            assignments[row['instId']] = copy.deepcopy(placement)
            if is_locked:
                locked.append(row['instId'])

    pool = defaultdict(list)
    for inst in future:
        iid = inst['instId']
        if not lineage(inst) & affected:
            append(inst, schedule['assignment'].get(iid), iid in old_locked)
        else:
            for week in inst['customWeeks']:
                pool[(core(inst), week)].append((iid, schedule['assignment'].get(iid), iid in old_locked))
    preserved_occurrences = new_occurrences = 0
    for inst in selected:
        if inst.get('weekPattern') != 'custom':
            raise ValueError('Generator returned unsupported pattern')
        buckets = {}
        for week in inst.get('customWeeks', []):
            if week <= 1:
                continue
            candidates = pool[(core(inst), week)]
            match = candidates.pop(0) if candidates else (None, None, False)
            _, placement, is_locked = match
            key = digest([placement, is_locked])
            buckets.setdefault(key, {'weeks': [], 'placement': placement, 'locked': is_locked})['weeks'].append(week)
            if placement is None:
                new_occurrences += 1
            else:
                preserved_occurrences += 1
        for bucket in buckets.values():
            append({**inst, 'customWeeks': bucket['weeks']}, bucket['placement'], bucket['locked'])
    result = copy.deepcopy(data)
    result['loads'] = copy.deepcopy(public['loads'])
    result['rooms'] = copy.deepcopy(public['rooms'])
    for lid in changed:
        load = new_loads[lid]
        entry = {k: copy.deepcopy(load.get(k, default)) for k, default in (
            ('weeklyPairs', {}), ('weekPattern', 'perWeek'), ('graphMode', 'manual'), ('graphLocked', False))}
        signature = '|'.join(str(load.get(k) or default) for k, default in (
            ('groupId', ''), ('subgroup', 0), ('subjectId', ''), ('teacherId', ''), ('typeId', ''), ('format', 'inperson')))
        result.setdefault('graphState', {})[lid] = entry
        result['graphState']['sig:' + signature] = copy.deepcopy(entry)
    result['schedule'].update(instances=instances, assignment=assignments, locked=locked, unplaced=unplaced)
    # Week-one overlays from the old draft must not alter the approved public week.
    start = date.fromisoformat(data['config']['semesterStart'])
    week_one_end = (start + timedelta(days=6 - start.weekday())).isoformat()
    result['substitutions'] = [s for s in data.get('substitutions', []) if s.get('date', '') > week_one_end] + copy.deepcopy(public.get('substitutions', []))
    if week_one_fingerprint(result) != week_one_fingerprint(public):
        raise ValueError('Public week-one invariant failed')
    if len(instances) != len({i['instId'] for i in instances}):
        raise ValueError('Duplicate ID after alignment')
    data.clear()
    data.update(result)
    return {'changed_load_ids': sorted(changed), 'affected_load_ids': sorted(affected),
            'renamed_future_ids': renamed, 'preserved_affected_occurrences': preserved_occurrences,
            'unplaced_affected_occurrences': new_occurrences,
            'public_week_one_sha256': week_one_fingerprint(public),
            'publication_at': payload['publishedAt']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--publication', type=Path, required=True)
    parser.add_argument('--scheduler-source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.report.exists():
        raise FileExistsError('Output already exists')
    data, source_hash = read_db(args.database)
    payload = json.loads(args.publication.read_text())
    before = audit(data)
    generator_input = {**data, 'rooms': payload['data']['rooms'], 'loads': payload['data']['loads']}
    generated = subprocess.run(
        ['node', str(Path(__file__).with_name('ktmu_instance_skeleton.mjs')), str(args.scheduler_source)],
        input=json.dumps(generator_input), text=True, capture_output=True, check=True, timeout=45)
    skeleton = json.loads(generated.stdout)
    result = align_public(data, payload, skeleton['instances'])
    after = audit(data)
    if read_db(args.database)[1] != source_hash:
        raise ValueError('Source changed')
    with args.output.open('xb'):
        pass
    with sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True) as source:
        with sqlite3.connect(args.output) as dest:
            source.backup(dest)
            dest.execute('UPDATE kv_store SET value_json=?, updated_at=? WHERE key=?',
                         (json.dumps(data, ensure_ascii=False), time.time(), 'schedule-data-v2'))
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite integrity check failed')
    if read_db(args.output)[0] != data:
        raise ValueError('Read-back mismatch')
    report = {**result, 'source': str(args.database.resolve()), 'source_sha256': source_hash,
              'public_reference': str(args.publication.resolve()), 'public_payload_sha256': digest(payload),
              'generator_source_sha256': skeleton['sourceSha256'], 'output': str(args.output.resolve()),
              'before': before, 'after': after, 'publication_history_unchanged': True,
              'warning': 'Draft only; old local publication metadata/history retained, not a production replacement.'}
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    print(json.dumps({'alignment': result, 'before': before['summary'], 'after': after['summary']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
