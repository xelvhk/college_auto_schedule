"""Adopt the approved future-week basis without replacing local auth/history."""
import argparse
import copy
import json
import sqlite3
import subprocess
import time
from pathlib import Path

from scripts.align_ktmu_public import align_public
from scripts.audit_ktmu_db import audit, read_db
from scripts.compare_ktmu_triage import build_candidate
from scripts.optimize_ktmu_rooms import week_one_fingerprint


def compose_seed(current, aligned):
    for key in ('config', 'groups', 'teachers', 'subjects', 'rooms', 'loads', 'lessonTypes',
                'practices', 'curriculumPlan', 'substitutions', 'groupDayBlocks',
                'groupSlotBlocks', 'groupDayFreezes', 'groupScheduleFreezes'):
        if current.get(key) != aligned.get(key):
            raise ValueError(f'Unapproved reference change: {key}')
    if week_one_fingerprint(current) != week_one_fingerprint(aligned):
        raise ValueError('Public first week changed')
    return {**copy.deepcopy(current), 'schedule': copy.deepcopy(aligned['schedule'])}


def save_draft(source, target, data, expected_source_hash):
    if read_db(source)[1] != expected_source_hash:
        raise ValueError('Source changed during preparation')
    with target.open('xb'):
        pass
    with sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True) as src:
        with sqlite3.connect(target) as dest:
            src.backup(dest)
            dest.execute('UPDATE kv_store SET value_json=?, updated_at=? WHERE key=?',
                         (json.dumps(data, ensure_ascii=False), time.time(), 'schedule-data-v2'))
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite integrity failure')
    if read_db(target)[0] != data:
        raise ValueError('Read-back mismatch')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('current', 'storage', 'proposal', 'publication', 'scheduler_source', 'output', 'report'):
        parser.add_argument('--' + key.replace('_', '-'), type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.report.exists():
        raise FileExistsError('Output exists')
    current, source_hash = read_db(args.current)
    storage = json.loads(args.storage.read_text())['schedule-data-v2']
    proposal = json.loads(args.proposal.read_text())
    publication = json.loads(args.publication.read_text())
    aligned = build_candidate(storage, proposal)
    generator_input = {**aligned, 'loads': publication['data']['loads'], 'rooms': publication['data']['rooms']}
    generated = subprocess.run(['node', str(Path(__file__).with_name('ktmu_instance_skeleton.mjs')),
                                str(args.scheduler_source)], input=json.dumps(generator_input),
                               capture_output=True, text=True, check=True, timeout=45)
    skeleton = json.loads(generated.stdout)
    alignment = align_public(aligned, publication, skeleton['instances'])
    result = compose_seed(current, aligned)
    report = {'source': str(args.current.resolve()), 'source_sha256': source_hash,
              'output': str(args.output.resolve()), 'alignment': alignment,
              'audit': audit(result), 'week_one_sha256': week_one_fingerprint(result),
              'future_locks_source': 'Approved new JSON; qrkjsul9 week 3 Tuesday period 5 confirmed by user.',
              'warning': 'Offline seed, known conflicts and normalization losses; not import-ready. Local history retained.'}
    save_draft(args.current, args.output, result, source_hash)
    with args.report.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    print(json.dumps({'output': report['output'], 'audit': report['audit']['summary'],
                      'week_one_sha256': report['week_one_sha256']}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
