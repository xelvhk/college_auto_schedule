"""Export a read-only SQLite draft into an isolated local site data directory."""
import argparse
import copy
import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from pathlib import Path

from scripts.audit_ktmu_db import read_db
from scripts.optimize_ktmu_rooms import week_one_fingerprint


def local_admin_copy(data):
    if any(str(u.get('login', '')).lower() == 'local-preview' for u in data.get('users', [])):
        raise ValueError('Local login already exists; refusing to overwrite')
    result = copy.deepcopy(data)
    password = secrets.token_urlsafe(24)
    result.setdefault('users', []).append({'id': str(uuid.uuid4()), 'name': 'Локальная проверка',
        'login': 'local-preview', 'passwordHash': hashlib.sha256(password.encode()).hexdigest(), 'role': 'admin'})
    return result, password


def private_write(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--create-local-admin', action='store_true')
    args = parser.parse_args()
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    data, source_hash = read_db(args.database)
    with sqlite3.connect(args.database.resolve().as_uri()+'?mode=ro', uri=True) as conn:
        store = {key: json.loads(value) for key, value in conn.execute('SELECT key,value_json FROM kv_store')}
    if store['schedule-data-v2'] != data:
        raise ValueError('Export differs from checked SQLite snapshot')
    private_write(args.data_dir/'source-export.json', json.dumps(store, ensure_ascii=False))
    if args.create_local_admin:
        local, password = local_admin_copy(data)
        store['schedule-data-v2'] = local
        private_write(args.data_dir/'local-admin-access.txt',
                      'Only for http://127.0.0.1:5088\nLogin: local-preview\nPassword: '+password+'\n')
    encoded = json.dumps(store, ensure_ascii=False)
    for name in ('storage.initial.json', 'storage.json'):
        private_write(args.data_dir/name, encoded)
    if store['schedule-data-v2']['schedule'] != data['schedule'] or read_db(args.database)[1] != source_hash:
        raise ValueError('Schedule or source changed')
    manifest = {'source': str(args.database.resolve()), 'source_json_sha256': source_hash,
                'data_dir': str(args.data_dir.resolve()), 'week_one_sha256': week_one_fingerprint(data),
                'schedule_exact': True, 'local_admin_added': args.create_local_admin,
                'sqlite_history_retained_in_source_only': True}
    private_write(args.data_dir/'manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == '__main__':
    main()
