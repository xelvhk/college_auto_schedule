"""Prepare the precisely authorized future repair scope; never infer user locks."""
import argparse
import copy
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from scripts.optimize_ktmu_rooms import first_week_ids, week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write


def placement_key(a):
    return tuple(a.get(k) for k in ('day', 'period', 'roomId', 'extraRoomId', 'half'))


def release_authorized_protections(data, initial_locks, evidence, approved_freeze):
    protected = set(initial_locks) | first_week_ids(data)
    released = sorted(i for i in data['schedule']['locked'] if i not in protected
                      and i in data['schedule']['assignment']
                      and any(placement_key(a) == placement_key(data['schedule']['assignment'][i])
                              for a in evidence.get(i, [])))
    if approved_freeze is not None and (
            data.get('groupDayFreezes', []).count(approved_freeze) != 1
            or approved_freeze.get('addedLockedIds')):
        raise ValueError('The explicitly approved freeze changed')
    after = copy.deepcopy(data)
    after['schedule']['locked'] = [i for i in data['schedule']['locked'] if i not in set(released)]
    if approved_freeze is not None:
        after['groupDayFreezes'] = [r for r in data['groupDayFreezes'] if r != approved_freeze]
    if week_one_fingerprint(after) != week_one_fingerprint(data):
        raise ValueError('Historical week changed')
    return after, {'released_lock_ids': released, 'removed_freeze': approved_freeze,
                   'initial_locks_preserved': True, 'placements_unchanged': True}


def collect_evidence(paths, data):
    """Read only known, explicitly listed repair reports, never arbitrary files."""
    evidence = defaultdict(list)
    rooms = {r['name']: r['id'] for r in data['rooms']}
    for path in paths:
        report = json.loads(path.read_text())
        for iid, a in report.get('patch', {}).get('assignmentSet', {}).items():
            evidence[iid].append(a)
        rows = report.get('assignment_changes', []) + report.get('changes', [])
        rows += [row for tx in report.get('transactions', []) for row in tx.get('changes', [])]
        for row in rows:
            if row.get('instance') and isinstance(row.get('after'), dict):
                evidence[row['instance']].append(row['after'])
            elif row.get('new_id') and 'room_id' in row:
                evidence[row['new_id']].append({'day': row['day'], 'period': row['period']-1,
                                                'roomId': row['room_id']})
            elif row.get('instance') and row.get('new_room') in rooms:
                evidence[row['instance']].append({'day': row['day'], 'period': row['period']-1,
                                                  'roomId': rooms[row['new_room']]})
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('storage', 'initial', 'manifest', 'candidate', 'report'):
        parser.add_argument('--'+name, required=True, type=Path)
    args = parser.parse_args()
    if args.candidate.exists() or args.report.exists():
        raise FileExistsError('Outputs already exist')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    data = store['schedule-data-v2']
    initial = json.loads(args.initial.read_text())['schedule-data-v2']
    manifest = json.loads(args.manifest.read_text())
    paths = [Path(p) for p in manifest['repair_reports']]
    evidence = collect_evidence(paths, data)
    after, result = release_authorized_protections(data, set(initial['schedule']['locked']),
                                                  evidence, manifest.get('approved_freeze'))
    result.update(before_storage_sha256=hashlib.sha256(raw).hexdigest(),
                  provenance={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
                  week_one_sha256=week_one_fingerprint(after), applied_to_site=False)
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps({'released_auto_locks': len(result['released_lock_ids']),
                      'approved_freeze_removed': bool(result['removed_freeze'])}))


if __name__ == '__main__':
    main()
