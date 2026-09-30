"""Compare dated group events before/after the site's read-only import routine."""
import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from scripts.audit_ktmu_db import occurrences, participants, read_db, room_ids
from scripts.compare_ktmu_triage import dimensions, event_counter
from scripts.ktmu_site_runtime import normalize_schedule


def compare_events(before, after):
    old, new = event_counter(before), event_counter(after)
    missing, added = old - new, new - old
    loads = {r['id']: r for r in before['loads']}
    affected = defaultdict(list)
    for dt, inst, a in occurrences(before):
        for gid, sgs in participants(inst, loads).items():
            key = (dt, gid, tuple(sorted(sgs)), inst['subjectId'], inst.get('typeId'),
                   inst.get('teacherId'), inst.get('format', 'inperson'), a['period'],
                   tuple(sorted(room_ids(a))), a.get('half'))
            if key in missing:
                affected[inst['instId']].append({'date': dt, 'group': gid})
    return {'missing_group_date_events': sum(missing.values()),
            'added_group_date_events': sum(added.values()), 'affected_instances': dict(affected),
            'missing': [{'event': list(k), 'count': v} for k, v in missing.items()],
            'added': [{'event': list(k), 'count': v} for k, v in added.items()]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--normalized-schedule', type=Path, required=True)
    args = parser.parse_args()
    if args.report.exists() or args.normalized_schedule.exists():
        raise FileExistsError('Diagnostic output exists')
    data, source_hash = read_db(args.database)
    normalized = normalize_schedule(data, args.source)
    result = {'database': str(args.database.resolve()), 'database_json_sha256': source_hash,
              'source_sha256': hashlib.sha256(args.source.read_bytes()).hexdigest(),
              'before': dimensions(data), 'after': dimensions(normalized),
              **compare_events(data, normalized), 'database_changed': False}
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    with args.normalized_schedule.open('x', encoding='utf-8') as handle:
        json.dump(normalized['schedule'], handle, ensure_ascii=False)
    print(json.dumps({k:v for k,v in result.items() if k not in ('missing', 'added')}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
