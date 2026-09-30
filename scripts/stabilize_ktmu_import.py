"""Preserve valid recurring dates when the last semester week is partial."""
import copy
from datetime import date, timedelta

from scripts.compare_ktmu_triage import event_counter
from scripts.optimize_ktmu_rooms import first_week_ids, week_one_fingerprint


def split_invalid_calendar_tails(data):
    result = copy.deepcopy(data)
    s = result['schedule']
    start, end = (date.fromisoformat(data['config'][k]) for k in ('semesterStart', 'semesterEnd'))
    monday = start - timedelta(days=start.weekday())
    protected = first_week_ids(data) | set(s.get('locked', []))
    protected |= {x.get('instId') for x in data.get('substitutions', [])}
    ids = {i['instId'] for i in s['instances']}
    if len(ids) != len(s['instances']):
        raise ValueError('Duplicate instance IDs')
    changes, additions = [], []
    for inst in s['instances']:
        iid, weeks = inst['instId'], inst.get('customWeeks', [])
        a = s['assignment'].get(iid)
        if not a:
            continue
        if inst.get('weekPattern') != 'custom':
            raise ValueError('Only explicit weeks supported')
        valid = [w for w in weeks if start <= monday + timedelta(days=7*(w-1)+a['day']) <= end]
        invalid = [w for w in weeks if w not in valid]
        if not invalid:
            continue
        if iid in protected or not valid or inst.get('manualSplit'):
            raise ValueError(f'Calendar split requires manual review: {iid}')
        tail_id = iid + '__CALENDAR_' + '-'.join(map(str, invalid))
        if tail_id in ids:
            raise ValueError('Calendar split ID already exists')
        tail = {**copy.deepcopy(inst), 'instId': tail_id, 'customWeeks': invalid,
                'manualSplit': True, 'userManualSplit': True, 'splitFromInstId': iid}
        inst['customWeeks'] = valid
        additions.append(tail)
        s['unplaced'].append(tail_id)
        ids.add(tail_id)
        changes.append({'instance': iid, 'preserved_weeks': valid, 'unplaced_weeks': invalid, 'tail': tail_id})
    s['instances'].extend(additions)
    if event_counter(data) != event_counter(result) or week_one_fingerprint(data) != week_one_fingerprint(result):
        raise ValueError('Calendar split changed actual dated lessons')
    data.clear()
    data.update(result)
    return changes
