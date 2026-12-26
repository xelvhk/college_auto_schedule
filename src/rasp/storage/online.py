"""Transactional storage for the shared service."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from rasp.domain.models import ImportBatch
from rasp.storage.sqlite import ImportReceipt, ImportVersion, StorageError, VersionNotFoundError

ROLES = frozenset({"admin", "leader", "editor"})
SESSION_TTL = 12 * 60 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS online_write_lock (id INTEGER PRIMARY KEY);
INSERT INTO online_write_lock (id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS online_inputs (
    id BIGINT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    created TEXT NOT NULL, active INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS online_active_input ON online_inputs (active) WHERE active=1;
CREATE TABLE IF NOT EXISTS online_users (
    username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, roles TEXT NOT NULL,
    enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS online_sessions (
    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES online_users (username),
    expires BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS online_login_attempts (
    bucket TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS online_drafts (
    id BIGINT PRIMARY KEY, revision BIGINT NOT NULL,
    source_version_id BIGINT NOT NULL REFERENCES online_inputs (id),
    payload TEXT NOT NULL, updated TEXT NOT NULL, actor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS online_semester_imports (
    digest TEXT PRIMARY KEY, draft_id BIGINT NOT NULL REFERENCES online_drafts (id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS online_publications (
    id BIGINT PRIMARY KEY, draft_id BIGINT NOT NULL REFERENCES online_drafts (id),
    revision BIGINT NOT NULL, source_version_id BIGINT NOT NULL REFERENCES online_inputs (id),
    year TEXT NOT NULL, semester INTEGER NOT NULL, created TEXT NOT NULL,
    payload TEXT NOT NULL, actor TEXT NOT NULL, UNIQUE (draft_id, revision)
);
CREATE INDEX IF NOT EXISTS online_public_term ON online_publications (year, semester, id);
CREATE TABLE IF NOT EXISTS online_jobs (
    id BIGINT PRIMARY KEY, draft_id BIGINT NOT NULL REFERENCES online_drafts (id),
    source_version_id BIGINT NOT NULL REFERENCES online_inputs (id),
    revision BIGINT NOT NULL, payload TEXT NOT NULL, actor TEXT NOT NULL, seed INTEGER NOT NULL,
    time_limit INTEGER NOT NULL, state TEXT NOT NULL, lease_until BIGINT, lease_token TEXT,
    result_id BIGINT REFERENCES online_drafts (id), error TEXT
);
CREATE TABLE IF NOT EXISTS online_audit (
    id BIGINT PRIMARY KEY, created TEXT NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, object_id BIGINT, revision BIGINT, details TEXT NOT NULL
);
"""


class ConflictError(StorageError):
    pass


class ThrottledError(StorageError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _password_hash(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024
    ).hex()


def _session_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _user(row):
    return {"username": row["username"], "roles": json.loads(row["roles"]), "enabled": bool(row["enabled"])}


def _record(row):
    if row is None:
        return None
    data = dict(row)
    data["payload"] = json.loads(data["payload"])
    return data


class OnlineStore:
    def __init__(self, location: str | Path):
        self.location = str(location)
        self.postgres = self.location.startswith(("postgresql://", "postgres://"))

    @classmethod
    def from_env(cls):
        url = os.environ.get("RASP_DATABASE_URL")
        if url:
            if not url.startswith(("postgresql://", "postgres://")):
                raise RuntimeError("RASP_DATABASE_URL must be a PostgreSQL connection URL")
            return cls(url)
        path = os.environ.get("RASP_LOCAL_DB")
        if path:
            return cls(path)
        raise RuntimeError("Set RASP_DATABASE_URL for the server or RASP_LOCAL_DB for loopback development")

    @contextmanager
    def _connection(self, write=False):
        if self.postgres:
            import psycopg
            from psycopg.rows import dict_row

            connection = psycopg.connect(self.location, row_factory=dict_row, connect_timeout=5)
        else:
            connection = sqlite3.connect(self.location, timeout=15)
            connection.row_factory = sqlite3.Row
        try:
            if not self.postgres:
                connection.execute("PRAGMA foreign_keys = ON")
                if write:
                    connection.execute("BEGIN IMMEDIATE")
            elif write:
                connection.execute("SELECT id FROM online_write_lock WHERE id=1 FOR UPDATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _sql(self, connection, query, *params):
        return connection.execute(query.replace("?", "%s") if self.postgres else query, params)

    def initialize(self):
        if not self.postgres:
            Path(self.location).parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            if self.postgres:
                db.execute("SELECT pg_advisory_xact_lock(23082601)")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)

    def _next(self, db, table):
        # Table identifiers are constants supplied by the methods below.
        return db.execute(f"SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM {table}").fetchone()["next_id"]

    def _audit(self, db, actor, action, object_id=None, revision=None, details=None):
        self._sql(db, "INSERT INTO online_audit VALUES (?, ?, ?, ?, ?, ?, ?)",
                  self._next(db, "online_audit"), _now(), actor, action, object_id, revision,
                  _json(details or {}))

    def history(self, draft_id):
        with self._connection() as db:
            rows = self._sql(db, """SELECT created, actor, action, revision, details FROM online_audit
                WHERE object_id=? AND action IN ('draft_created', 'draft_imported', 'draft_updated', 'published')
                ORDER BY id DESC LIMIT 100""", draft_id).fetchall()
        return [dict(row) | {"details": json.loads(row["details"])} for row in rows]

    def activate_import(self, batch, *, source_name, source_sha256):
        name = Path(source_name.replace("\\", "/")).name[:255]
        if not name or not re.fullmatch(r"[a-f0-9]{64}", source_sha256):
            raise ValueError("Invalid source name or digest")
        with self._connection(write=True) as db:
            row = self._sql(db, "SELECT id, created FROM online_inputs WHERE digest=?", source_sha256).fetchone()
            version_id = row["id"] if row else self._next(db, "online_inputs")
            created = row["created"] if row else _now()
            db.execute("UPDATE online_inputs SET active=0 WHERE active=1")
            if row:
                self._sql(db, "UPDATE online_inputs SET active=1 WHERE id=?", version_id)
            else:
                self._sql(db, "INSERT INTO online_inputs VALUES (?, ?, ?, ?, 1, ?)",
                          version_id, source_sha256, name, created, batch.model_dump_json())
        counters = {"teacher": "teachers", "group": "groups", "workload": "workloads",
                    "specialty": "specialties", "curriculum": "curricula", "discipline": "disciplines",
                    "student": "students", "building": "buildings", "room_type": "room_types",
                    "equipment": "equipment", "room": "rooms", "academic_year": "academic_years",
                    "calendar_period": "calendar_periods", "bell_slot": "bell_slots",
                    "calendar_exception": "calendar_exceptions",
                    "resource_unavailability": "resource_unavailability",
                    "academic_cycle": "academic_cycles", "cycle_commission": "cycle_commissions",
                    "teacher_replacement": "teacher_replacements"}
        return ImportReceipt(version_id, created, row is not None, **{
            f"{key}_count": len(getattr(batch, value)) for key, value in counters.items()
        })

    @staticmethod
    def _version(row):
        return ImportVersion(row["id"], row["name"], row["digest"], row["created"], bool(row["active"]))

    def list_versions(self):
        with self._connection() as db:
            rows = db.execute("SELECT id, digest, name, created, active FROM online_inputs ORDER BY id DESC").fetchall()
            return tuple(map(self._version, rows))

    def activate_version(self, version_id):
        with self._connection(write=True) as db:
            row = self._sql(db, "SELECT id, digest, name, created FROM online_inputs WHERE id=?", version_id).fetchone()
            if row is None:
                raise VersionNotFoundError("Версия данных не найдена")
            db.execute("UPDATE online_inputs SET active=0 WHERE active=1")
            self._sql(db, "UPDATE online_inputs SET active=1 WHERE id=?", version_id)
            return self._version(dict(row) | {"active": 1})

    def active_input(self):
        with self._connection() as db:
            row = db.execute("SELECT id, payload FROM online_inputs WHERE active=1").fetchone()
        return (row["id"], ImportBatch.model_validate_json(row["payload"])) if row else (None, None)

    def get_active_batch(self):
        return self.active_input()[1]

    def get_batch(self, version_id):
        with self._connection() as db:
            row = self._sql(db, "SELECT payload FROM online_inputs WHERE id=?", version_id).fetchone()
        if row is None:
            raise VersionNotFoundError("Версия данных не найдена")
        return ImportBatch.model_validate_json(row["payload"])

    def migrate_inputs(self, source):
        versions = source.list_versions()
        if not versions:
            return 0
        with self._connection(write=True) as db:
            if db.execute("SELECT id FROM online_inputs LIMIT 1").fetchone():
                raise ConflictError("Миграция предназначена для пустого хранилища исходных данных")
            for entry in versions:
                batch = source.get_batch(entry.version_id)
                self._sql(db, "INSERT INTO online_inputs VALUES (?, ?, ?, ?, ?, ?)",
                          entry.version_id, entry.source_sha256, entry.source_name, entry.created_at,
                          int(entry.is_active), batch.model_dump_json())
        return len(versions)

    def create_user(self, username, password, roles, *, bootstrap=False, actor=None):
        username = username.strip().casefold()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,63}", username):
            raise ValueError("Логин должен содержать 3–64 латинских буквы, цифры, точки или дефисы")
        roles = sorted(set(roles))
        if not roles or not set(roles) <= ROLES:
            raise ValueError("Назначьте хотя бы одну допустимую роль")
        encoded = self._encode_password(password)
        with self._connection(write=True) as db:
            exists = db.execute("SELECT 1 FROM online_users LIMIT 1").fetchone() if bootstrap else self._sql(
                db, "SELECT 1 FROM online_users WHERE username=?", username).fetchone()
            if exists:
                raise ConflictError("Учётная запись уже существует или первичная настройка завершена")
            self._sql(db, "INSERT INTO online_users VALUES (?, ?, ?, 1)", username, encoded, _json(roles))
            self._audit(db, actor or username, "user_created", details={"username": username, "roles": roles})
        return {"username": username, "roles": roles, "enabled": True}

    @staticmethod
    def _encode_password(password):
        if not 12 <= len(password) <= 256:
            raise ValueError("Пароль должен содержать от 12 до 256 символов")
        salt = secrets.token_bytes(16)
        return salt.hex() + ":" + _password_hash(password, salt)

    def list_users(self):
        with self._connection() as db:
            return [_user(row) for row in db.execute("SELECT username, roles, enabled FROM online_users ORDER BY username")]

    def update_user(self, username, *, actor, roles=None, password=None, enabled=None):
        username = username.strip().casefold()
        if roles is not None and (not roles or not set(roles) <= ROLES):
            raise ValueError("Назначьте хотя бы одну допустимую роль")
        encoded = self._encode_password(password) if password is not None else None
        with self._connection(write=True) as db:
            row = self._sql(db, "SELECT * FROM online_users WHERE username=?", username).fetchone()
            if row is None:
                return None
            before = _user(row)
            roles = sorted(set(roles)) if roles is not None else before["roles"]
            enabled = before["enabled"] if enabled is None else enabled
            if before["enabled"] and "admin" in before["roles"] and (not enabled or "admin" not in roles):
                others = self._sql(db, "SELECT roles FROM online_users WHERE enabled=1 AND username<>?", username)
                if not any("admin" in json.loads(other["roles"]) for other in others):
                    raise ConflictError("Сохраните хотя бы одного действующего администратора")
            self._sql(db, "UPDATE online_users SET roles=?, enabled=?, password_hash=? WHERE username=?",
                      _json(roles), int(enabled), encoded or row["password_hash"], username)
            self._sql(db, "DELETE FROM online_sessions WHERE username=?", username)
            self._audit(db, actor, "user_updated", details={"username": username, "roles": roles, "enabled": enabled})
        return {"username": username, "roles": roles, "enabled": enabled}

    def login(self, username, password, client):
        username = username.strip().casefold()
        now = int(time.time())
        buckets = [("user:" + username, 8), ("network:" + client, 60)]
        # Count before hashing and use a fake hash for unknown users.
        with self._connection(write=True) as db:
            self._sql(db, "DELETE FROM online_login_attempts WHERE expires<=?", now)
            for bucket, max_attempts in buckets:
                current = self._sql(db, "SELECT attempts FROM online_login_attempts WHERE bucket=?", bucket).fetchone()
                if current is not None and current["attempts"] >= max_attempts:
                    raise ThrottledError("Слишком много попыток. Попробуйте через несколько минут.")
            for bucket, _ in buckets:
                self._sql(db, """INSERT INTO online_login_attempts VALUES (?, 1, ?)
                          ON CONFLICT (bucket) DO UPDATE SET attempts=online_login_attempts.attempts+1""",
                          bucket, now + 300)
            row = self._sql(db, "SELECT * FROM online_users WHERE username=?", username).fetchone()
        salt, expected = row["password_hash"].split(":") if row else ("00" * 16, "00" * 64)
        valid = hmac.compare_digest(_password_hash(password, bytes.fromhex(salt)), expected)
        if not valid or not row or not row["enabled"]:
            return None
        token = secrets.token_urlsafe(32)
        with self._connection(write=True) as db:
            latest = self._sql(db, "SELECT * FROM online_users WHERE username=?", username).fetchone()
            if not latest or not latest["enabled"] or latest["password_hash"] != row["password_hash"]:
                return None
            self._sql(db, "DELETE FROM online_login_attempts WHERE bucket=?", buckets[0][0])
            self._sql(db, "UPDATE online_login_attempts SET attempts=attempts-1 WHERE bucket=? AND attempts>0", buckets[1][0])
            self._sql(db, "DELETE FROM online_sessions WHERE expires<=?", now)
            self._sql(db, "INSERT INTO online_sessions VALUES (?, ?, ?)", _session_hash(token), username, now + SESSION_TTL)
        return token, _user(latest)

    def session(self, token):
        if not token or len(token) != 43:
            return None
        with self._connection() as db:
            row = self._sql(db, """SELECT u.username, u.roles, u.enabled FROM online_sessions s
                JOIN online_users u ON u.username=s.username
                WHERE s.token_hash=? AND s.expires>? AND u.enabled=1""", _session_hash(token), int(time.time())).fetchone()
        return _user(row) if row else None

    def logout(self, token):
        if token:
            with self._connection(write=True) as db:
                self._sql(db, "DELETE FROM online_sessions WHERE token_hash=?", _session_hash(token))

    def _insert_draft(self, db, source_version_id, payload, actor):
        draft_id = self._next(db, "online_drafts")
        self._sql(db, "INSERT INTO online_drafts VALUES (?, 1, ?, ?, ?, ?)",
                  draft_id, source_version_id, _json(payload), _now(), actor)
        self._audit(db, actor, "draft_created", draft_id, 1)
        return _record(self._sql(db, "SELECT * FROM online_drafts WHERE id=?", draft_id).fetchone())

    def create_draft(self, source_version_id, payload, actor):
        with self._connection(write=True) as db:
            return self._insert_draft(db, source_version_id, payload, actor)

    def _active_publication_id(self, db, year, semester):
        return self._sql(db, "SELECT MAX(id) AS id FROM online_publications WHERE year=? AND semester=?",
                         year, semester).fetchone()["id"]

    def active_publication_id(self, year, semester):
        with self._connection() as db:
            return self._active_publication_id(db, year, semester)

    def import_semester(self, digest, batch, payload, actor):
        source_json = batch.model_dump_json()
        source_digest = hashlib.sha256(source_json.encode()).hexdigest()
        with self._connection(write=True) as db:
            existing = self._sql(db, """SELECT d.* FROM online_semester_imports i
                JOIN online_drafts d ON i.draft_id=d.id WHERE i.digest=?""", digest).fetchone()
            if existing is not None:
                return _record(existing), False
            source = self._sql(db, "SELECT id, payload FROM online_inputs WHERE digest=?", source_digest).fetchone()
            if source is not None:
                if ImportBatch.model_validate_json(source["payload"]) != batch:
                    raise ConflictError("Не удалось сопоставить исходные данные пакета")
                source_id = source["id"]
            else:
                source_id = self._next(db, "online_inputs")
                self._sql(db, "INSERT INTO online_inputs VALUES (?, ?, ?, ?, 0, ?)",
                          source_id, source_digest, "Пакет семестра", _now(), source_json)
            record = self._insert_draft(db, source_id, payload, actor)
            self._sql(db, "INSERT INTO online_semester_imports VALUES (?, ?)", digest, record["id"])
            self._audit(db, actor, "draft_imported", record["id"], 1)
            return record, True

    def get_draft(self, draft_id):
        with self._connection() as db:
            return _record(self._sql(db, "SELECT * FROM online_drafts WHERE id=?", draft_id).fetchone())

    def list_drafts(self):
        fields = ("title", "year", "semester", "base_publication_id", "generation_id")
        # Select metadata without transferring the full semester for each draft.
        columns = ", ".join(
            (f"CAST(payload AS jsonb)->>'{key}'" if self.postgres else f"json_extract(payload, '$.{key}')")
            + f" AS {key}" for key in fields
        )
        with self._connection() as db:
            rows = db.execute(f"SELECT id, revision, {columns} FROM online_drafts ORDER BY id DESC").fetchall()
        summaries = [dict(row) for row in rows]
        for summary in summaries:
            for key in ("semester", "base_publication_id", "generation_id"):
                if summary[key] is not None:
                    summary[key] = int(summary[key])
        return summaries

    def published_draft(self, draft_id):
        with self._connection() as db:
            row = self._sql(db, "SELECT MAX(id) AS id FROM online_publications WHERE draft_id=?", draft_id).fetchone()
            return row["id"]

    def draft_revision(self, draft_id):
        with self._connection() as db:
            row = self._sql(db, "SELECT revision FROM online_drafts WHERE id=?", draft_id).fetchone()
            return row["revision"] if row else None

    def save_draft(self, draft_id, revision, payload, actor, details):
        with self._connection(write=True) as db:
            if self._sql(db, "SELECT 1 FROM online_publications WHERE draft_id=?", draft_id).fetchone():
                raise ConflictError("Этот вариант уже опубликован. Создайте датированные правки из публикации.")
            changed = self._sql(db, """UPDATE online_drafts SET revision=revision+1, payload=?, updated=?, actor=?
                WHERE id=? AND revision=?""", _json(payload), _now(), actor, draft_id, revision)
            if changed.rowcount != 1:
                raise ConflictError("Черновик уже изменён. Обновите расписание и повторите правку.")
            self._audit(db, actor, "draft_updated", draft_id, revision + 1, details)
            return _record(self._sql(db, "SELECT * FROM online_drafts WHERE id=?", draft_id).fetchone())

    def get_publication(self, publication_id):
        with self._connection() as db:
            return _record(self._sql(db, "SELECT * FROM online_publications WHERE id=?", publication_id).fetchone())

    def list_publications(self):
        with self._connection() as db:
            rows = db.execute("""SELECT p.* FROM online_publications p
                JOIN (SELECT MAX(id) AS id FROM online_publications GROUP BY year, semester) latest ON latest.id=p.id
                ORDER BY p.year DESC, p.semester DESC""").fetchall()
        return list(map(_record, rows))

    def publish(self, draft_id, revision, actor, payload):
        with self._connection(write=True) as db:
            found = self._sql(db, "SELECT * FROM online_publications WHERE draft_id=? AND revision=?",
                              draft_id, revision).fetchone()
            if found:
                return _record(found)
            draft = self._sql(db, "SELECT source_version_id, revision FROM online_drafts WHERE id=?", draft_id).fetchone()
            if not draft or draft["revision"] != revision:
                raise ConflictError("Черновик изменился после проверки. Проверьте его повторно.")
            current = self._active_publication_id(db, payload["year"], payload["semester"])
            if current != (payload.get("base_publication_id") or payload.get("transfer_target_id")):
                raise ConflictError("Версия семестра уже обновилась. Создайте правки из действующей публикации.")
            publication_id = self._next(db, "online_publications")
            self._sql(db, "INSERT INTO online_publications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      publication_id, draft_id, revision, draft["source_version_id"], payload["year"],
                      payload["semester"], _now(), _json(payload), actor)
            self._audit(db, actor, "published", draft_id, revision, {"publication_id": publication_id})
            return _record(self._sql(db, "SELECT * FROM online_publications WHERE id=?", publication_id).fetchone())

    def enqueue_job(self, draft_id, revision, actor, seed, time_limit):
        with self._connection(write=True) as db:
            if self._sql(db, "SELECT 1 FROM online_publications WHERE draft_id=?", draft_id).fetchone():
                raise ConflictError("Этот вариант уже опубликован.")
            source = self._sql(db, "SELECT * FROM online_drafts WHERE id=? AND revision=?", draft_id, revision).fetchone()
            if source is None:
                raise ConflictError("Черновик изменился. Обновите расписание перед расчётом.")
            job = self._sql(db, """SELECT id, draft_id, revision, state, result_id, error FROM online_jobs
                WHERE draft_id=? AND revision=? AND seed=? AND time_limit=? AND state IN ('queued', 'running')
                ORDER BY id DESC LIMIT 1""", draft_id, revision, seed, time_limit).fetchone()
            if job:
                return dict(job)
            pending = db.execute("SELECT COUNT(*) AS n FROM online_jobs WHERE state IN ('queued', 'running')").fetchone()["n"]
            if pending >= 20:
                raise ConflictError("Очередь расчётов заполнена. Дождитесь завершения активных задач.")
            job_id = self._next(db, "online_jobs")
            self._sql(db, """INSERT INTO online_jobs
                (id, draft_id, source_version_id, revision, payload, actor, seed, time_limit, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')""", job_id, draft_id, source["source_version_id"],
                      revision, source["payload"], actor, seed, time_limit)
            return {"id": job_id, "draft_id": draft_id, "revision": revision,
                    "state": "queued", "result_id": None, "error": None}

    def list_jobs(self):
        with self._connection() as db:
            return [dict(row) for row in db.execute("""SELECT id, draft_id, revision, state, result_id, error
                FROM online_jobs ORDER BY id DESC LIMIT 50""")]

    def claim_job(self, lease_seconds=600):
        now = int(time.time())
        with self._connection(write=True) as db:
            if self._sql(db, "SELECT id FROM online_jobs WHERE state='running' AND lease_until>?", now).fetchone():
                return None
            job = self._sql(db, """SELECT * FROM online_jobs WHERE state='queued'
                OR (state='running' AND lease_until<=?) ORDER BY id LIMIT 1""", now).fetchone()
            if job is None:
                return None
            token = secrets.token_hex(16)
            self._sql(db, "UPDATE online_jobs SET state='running', lease_until=?, lease_token=? WHERE id=?",
                      now + lease_seconds, token, job["id"])
            return _record(job) | {"lease_token": token}

    def finish_job(self, job_id, token, payload=None, error=None):
        with self._connection(write=True) as db:
            row = self._sql(db, "SELECT * FROM online_jobs WHERE id=? AND state='running' AND lease_token=?",
                            job_id, token).fetchone()
            if not row:
                return
            result = self._insert_draft(db, row["source_version_id"], payload, row["actor"]) if payload else None
            self._sql(db, """UPDATE online_jobs SET state=?, result_id=?, error=?, lease_token=NULL, lease_until=NULL
                WHERE id=?""", "succeeded" if result else "failed", result["id"] if result else None, error, job_id)
