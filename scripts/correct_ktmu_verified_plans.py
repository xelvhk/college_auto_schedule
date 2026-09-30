"""Remove explicitly reviewed wrong-program/semester plan rows on a local copy."""
import argparse
import copy
import hashlib
import json
from pathlib import Path

from scripts.analyze_ktmu_residuals import canonical_load_hours
from scripts.ktmu_site_runtime import normalize_schedule
from scripts.prepare_ktmu_local_preview import private_write


def remove_verified_plan_rows(data, cases):
    plans = {p['id']: p for p in data['curriculumPlan']}
    if len(plans) != len(data['curriculumPlan']):
        raise ValueError('Duplicate plan IDs')
    hours = canonical_load_hours(data['loads'])
    selected = set()
    for case in cases:
        scope = case['scope']
        ids = set(case['rows'])
        if (len(ids) != len(case['rows']) or ids & selected or not ids <= plans.keys()
                or not case.get('sourceUrl') or len(case.get('sourceSha256', '')) != 64):
            raise ValueError('Invalid or already applied reviewed correction')
        rows = [plans[i] for i in ids]
        if any(any(p.get(k) != v for k,v in scope.items()) for p in rows):
            raise ValueError('Plan scope changed')
        if sum(p['totalHours'] for p in rows) != case['expectedHours']:
            raise ValueError('Reviewed hours changed')
        consumers = {g['id'] for g in data['groups']
                     if g.get('specialtyId') == scope['specialtyId']
                     and g.get('educationBase', '9') == scope['educationBase']
                     and g.get('curriculumSemester', 1) == scope['semesterNumber']}
        if consumers != set(case['groups']):
            raise ValueError('Affected groups changed; review their cohort plans first')
        if any(hours[(g, p['subjectId'], p['lessonTypeId'])] for g in consumers for p in rows):
            raise ValueError('Reviewed absent subjects now have current load hours')
        selected.update(ids)
    after = copy.deepcopy(data)
    removed = [p for p in data['curriculumPlan'] if p['id'] in selected]
    after['curriculumPlan'] = [p for p in after['curriculumPlan'] if p['id'] not in selected]
    return after, removed


def assert_plan_normalization_unchanged(expected, normalized):
    # The inspected site updates this timestamp on every normalization. It is
    # not a placement or a curriculum change; no other field is exempted.
    def stable(data):
        return {**data, 'schedule': {k:v for k,v in data['schedule'].items() if k != 'graphSyncedAt'}}
    if stable(expected) != stable(normalized):
        raise ValueError('Plan-only correction changed during normalization')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('storage', 'manifest', 'candidate', 'report', 'source'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    if args.candidate.exists() or args.report.exists():
        raise FileExistsError('Outputs already exist')
    raw = args.storage.read_bytes()
    store = json.loads(raw)
    before = store['schedule-data-v2']
    cases = json.loads(args.manifest.read_text())['cases']
    for case in cases:
        if hashlib.sha256(Path(case['sourceFile']).read_bytes()).hexdigest() != case['sourceSha256']:
            raise ValueError('Reviewed official PDF changed')
    after, removed = remove_verified_plan_rows(before, cases)
    normalized = normalize_schedule(after, args.source)
    again = normalize_schedule(normalized, args.source)
    assert_plan_normalization_unchanged(after, normalized)
    assert_plan_normalization_unchanged(after, again)
    if {k:v for k,v in before.items() if k != 'curriculumPlan'} != {
            k:v for k,v in after.items() if k != 'curriculumPlan'}:
        raise ValueError('Unexpected non-plan change')
    if args.storage.read_bytes() != raw:
        raise ValueError('Source changed')
    store['schedule-data-v2'] = after
    report = {'cases': cases, 'removed_plan_rows': removed,
              'before_storage_sha256': hashlib.sha256(raw).hexdigest(),
              'schedule_and_loads_unchanged': True, 'normalization_stable': True,
              'applied_to_site': False}
    private_write(args.candidate, json.dumps(store, ensure_ascii=False))
    private_write(args.report, json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({'removed_plan_rows': len(removed), 'schedule_and_loads_unchanged': True}))


if __name__ == '__main__':
    main()
