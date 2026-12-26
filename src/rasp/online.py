"""Command line management and background worker for the online edition."""
from __future__ import annotations

import argparse
import getpass
import logging
import time
from pathlib import Path

from rasp.application.timetable import RULES_VERSION, generate_lessons
from rasp.application.timetable_rules import ScheduleRules
from rasp.storage.online import OnlineStore, ROLES
from rasp.storage.sqlite import SqliteImportRepository, StorageError


def run_next_job(store):
    job = store.claim_job()
    if not job:
        return False
    try:
        data = job["payload"]
        if data["rules_version"] != RULES_VERSION:
            raise ValueError("Исходный черновик использует старые правила")
        batch = store.get_batch(job["source_version_id"])
        lessons, diagnostics = generate_lessons(batch, data["year"], data["semester"], data["lessons"],
                                                seed=job["seed"], time_limit=job["time_limit"],
                                                rules=ScheduleRules.model_validate(data.get("rules", {})),
                                                retakes=data.get("retakes", ()))
        result = data | {"lessons": lessons, "diagnostics": diagnostics,
                         "generated_from": job["draft_id"], "generation_id": job["id"]}
        store.finish_job(job["id"], job["lease_token"], result)
    except Exception as error:
        # Keep import contents and connection credentials out of worker logs.
        logging.error("Job %s failed (%s)", job["id"], type(error).__name__)
        store.finish_job(job["id"], job["lease_token"], error="Расчёт прерван. Проверьте данные и повторите запуск.")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    bootstrap = commands.add_parser("bootstrap", help="Create the first administrator")
    bootstrap.add_argument("username")
    worker = commands.add_parser("worker", help="Process durable solver jobs")
    worker.add_argument("--once", action="store_true")
    commands.add_parser("init", help="Initialize shared storage")
    migration = commands.add_parser("migrate-sqlite", help="Copy legacy input versions into empty online storage")
    migration.add_argument("backup", type=Path)
    args = parser.parse_args()
    store = OnlineStore.from_env()
    store.initialize()
    if args.command == "bootstrap":
        password = getpass.getpass("Пароль администратора: ")
        if password != getpass.getpass("Повторите пароль: "):
            parser.error("Пароли не совпадают")
        try:
            store.create_user(args.username, password, ROLES, bootstrap=True)
        except (ValueError, StorageError) as error:
            parser.error(str(error))
        print("Администратор создан")
    elif args.command == "migrate-sqlite":
        if not args.backup.is_file():
            parser.error("Укажите файл резервной копии SQLite")
        if not store.postgres and args.backup.resolve() == Path(store.location).resolve():
            parser.error("Источник и новое хранилище должны быть разными файлами")
        source = SqliteImportRepository(args.backup)
        source.initialize()
        try:
            count = store.migrate_inputs(source)
        except StorageError as error:
            parser.error(str(error))
        print(f"Перенесено версий исходных данных: {count}")
    elif args.command == "worker":
        if args.once:
            run_next_job(store)
            return
        while True:
            if not run_next_job(store):
                time.sleep(2)


if __name__ == "__main__":
    main()
