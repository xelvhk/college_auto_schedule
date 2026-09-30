"""Plan a small fixed-time room exchange; never write to a running site or DB."""
import argparse
import copy
import hashlib
import json
import math
import time
from pathlib import Path

from scripts.audit_ktmu_db import audit
from scripts.optimize_ktmu_rooms import binding_room_issues, campus, week_one_fingerprint
from scripts.prepare_ktmu_local_preview import private_write
from scripts.repair_ktmu_times import TimeRepair, actual_conflicts
from scripts.ktmu_site_runtime import normalize_schedule


def fixed_room_patch(data, forced_rooms, *, max_seconds=10):
    repair = TimeRepair(data)
    assignment = repair.s['assignment']
    selected = set(forced_rooms)

    def overlaps(left, right):
        return left['date'] == right['date'] and (
            left['a']['period'] == right['a']['period']
            or max(left['start'], right['start']) < min(left['end'], right['end']))

    for iid, rid in forced_rooms.items():
        if iid not in assignment or rid not in repair.maps['rooms']:
            raise ValueError('Unknown assigned instance or room')
        for row in repair.by_id[iid]:
            for other in repair.by_owner[('room', rid, row['date'])].values():
                if other['i']['instId'] != iid and overlaps(row, other):
                    selected.add(other['i']['instId'])
    # Preserve the room of an entire consecutive block, not just one of its pairs.
    blocks = {repair.insts[i].get('blockId') for i in selected} - {None, ''}
    selected |= {iid for iid in assignment if repair.insts[iid].get('blockId') in blocks}
    if selected & repair.protected:
        raise ValueError(f'Protected instances in exchange: {sorted(selected & repair.protected)}')
    if len(selected) > 25:
        raise ValueError('Exchange exceeds bounded scope')
    domains = {}
    for iid in sorted(selected):
        inst, old = repair.insts[iid], assignment[iid]
        if not repair.by_id[iid]:
            raise ValueError(f'No dated events: {iid}')
        if repair.parts[iid].keys() & repair.frozen_groups or any(
                (gid, row['date']) in repair.day_freezes
                for gid in repair.parts[iid] for row in repair.by_id[iid]):
            raise ValueError(f'Frozen group or date: {iid}')
        if inst.get('format') == 'remote' or old.get('extraRoomId') or old.get('half') is not None:
            raise ValueError('Two-room/remote/half-pair exchanges are not supported')
        need = 0
        for gid, sgs in repair.parts[iid].items():
            group = repair.maps['groups'][gid]
            size, count = int(group.get('students') or 0), max(1, int(group.get('subgroupCount') or 2))
            need += size if 0 in sgs else min(size, math.ceil(size/count)*len(sgs))
        effective = {**inst, 'requiredCapacity': max(need, inst.get('requiredCapacity') or 0)}
        candidates = [forced_rooms[iid]] if iid in forced_rooms else list(repair.maps['rooms'])
        allowed = []
        for rid in candidates:
            room = repair.maps['rooms'][rid]
            if campus(room) != campus(repair.maps['rooms'][old['roomId']]):
                continue
            if str(room.get('name', '')).startswith(('В-', 'С-')) and not room.get('isExternal'):
                continue
            # The user allowed per-instance binding exceptions, never capacity/type exceptions.
            if binding_room_issues(room, repair.maps['subjects'].get(inst['subjectId'], {}), effective,
                                   repair.maps['loads'].get(inst['loadId'], {}),
                                   repair.maps['teachers'].get(inst['teacherId'], {}), override=True):
                continue
            if any(other['i']['instId'] not in selected and overlaps(row, other)
                   for row in repair.by_id[iid]
                   for other in repair.by_owner[('room', rid, row['date'])].values()):
                continue
            if any(p.get('dateStart', 'z') <= row['date'] <= p.get('dateEnd', '')
                   and (p.get('roomId') == rid or any(b.get('roomId') == rid for b in p.get('roomBookings', [])))
                   for row in repair.by_id[iid] for p in data.get('practices', [])):
                continue
            allowed.append(rid)
        domains[iid] = sorted(allowed, key=lambda rid: (rid != old['roomId'], rid))
        if not allowed:
            raise ValueError(f'No fixed-time room domain: {iid}')
    ordered = sorted(selected, key=lambda iid: (len(domains[iid]), iid))
    deadline = time.monotonic() + max_seconds

    def search(chosen):
        if time.monotonic() > deadline:
            raise TimeoutError('Room exchange search limit')
        if len(chosen) == len(ordered):
            return chosen
        iid = ordered[len(chosen)]
        block = repair.insts[iid].get('blockId')
        for rid in domains[iid]:
            if any(block and block == repair.insts[other].get('blockId') and rid != other_room
                   for other, other_room in chosen.items()):
                continue
            if any(rid == other_room and any(overlaps(a, b) for a in repair.by_id[iid]
                                             for b in repair.by_id[other])
                   for other, other_room in chosen.items()):
                continue
            found = search({**chosen, iid: rid})
            if found:
                return found
        return None

    chosen = search({})
    if chosen is None:
        readable = {iid: [repair.maps['rooms'][rid]['name'] for rid in domains[iid]] for iid in ordered}
        raise ValueError(f'No joint fixed-time room exchange found; domains={readable}')
    return {iid: {**assignment[iid], 'roomId': rid} for iid, rid in chosen.items()
            if assignment[iid]['roomId'] != rid}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True, help='Exact frontend used by the local stand')
    args = parser.parse_args()
    if args.report.exists() or args.candidate.exists():
        raise FileExistsError('Output already exists')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    forced = {iid: 'g3mwo0nh' for iid in ['zath4gmb__L1', 'zath4gmb__L2', 'bvldbsmh__L1', 'bvldbsmh__L2']}
    # The 16-student drawing block needs room 42 Б across both week parities.
    # Include its odd-week occupants in the same exchange, keeping all dates.
    forced.update({iid: 's3x4e77v' for iid in ['0ixm2j05__L1', '0ixm2j05__L2']})
    patch = fixed_room_patch(before, forced)
    after = copy.deepcopy(before)
    after['schedule']['assignment'].update(patch)
    after['schedule']['locked'] = list(before['schedule']['locked']) + sorted(
        patch.keys() - set(before['schedule']['locked']))
    if week_one_fingerprint(before) != week_one_fingerprint(after):
        raise ValueError('First week changed')
    extra = actual_conflicts(TimeRepair(after)) - actual_conflicts(TimeRepair(before))
    if extra:
        raise ValueError(f'New actual-time conflicts: {len(extra)}')
    normalized = normalize_schedule(after, args.source)
    for field in ('instances', 'assignment', 'unplaced', 'locked'):
        if normalized['schedule'][field] != after['schedule'][field]:
            raise ValueError(f'Site normalizer changes candidate {field}')
    old_audit, new_audit = audit(before), audit(after)
    groups = {g['id']: g['name'] for g in before['groups']}
    rooms = {r['id']: r['name'] for r in before['rooms']}
    instances = {i['instId']: i for i in before['schedule']['instances']}
    report = {'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
              'week_one_sha256': week_one_fingerprint(after), 'new_actual_time_conflicts': 0,
              'normalization_schedule_stable': True,
              'before_audit': old_audit['summary'], 'after_audit': new_audit['summary'],
              'patch': {'assignmentSet': patch, 'lockedAdd': sorted(patch)},
              'changes': [{'id': iid, 'group': groups[instances[iid]['groupId']],
                           'weeks': instances[iid].get('customWeeks'),
                           'old_room': rooms[before['schedule']['assignment'][iid]['roomId']],
                           'new_room': rooms[a['roomId']], 'day': a['day'], 'period': a['period'] + 1}
                          for iid, a in patch.items()], 'applied_to_site': False}
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed during planning')
    store['schedule-data-v2'] = after
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != 'patch'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
