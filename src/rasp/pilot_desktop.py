"""Launch the timetable and its calculation worker on a single computer."""
from __future__ import annotations

import secrets
import sqlite3
import sys
import threading
import traceback
import webbrowser
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from rasp.desktop import InstanceLock, LOOPBACK_HOST, _open_browser_when_ready, reserve_loopback_socket, resolve_data_directory
from rasp.online import run_next_job
from rasp.storage.online import OnlineStore
from rasp.storage.sqlite import SqliteImportRepository
from rasp.web.online import create_online_app


def _copy_legacy_inputs(store: OnlineStore, source: Path) -> None:
    if not source.is_file() or store.list_versions():
        return
    with TemporaryDirectory() as directory:
        snapshot = Path(directory) / "legacy.sqlite3"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as legacy:
            with closing(sqlite3.connect(snapshot)) as backup:
                legacy.backup(backup)
        repository = SqliteImportRepository(snapshot)
        repository.initialize()
        store.migrate_inputs(repository)


def _work(store: OnlineStore, stopping: threading.Event) -> None:
    while not stopping.is_set():
        if not run_next_job(store):
            stopping.wait(0.5)


def _run(data_directory: Path) -> int:
    data_directory.mkdir(parents=True, exist_ok=True)
    listener, port = reserve_loopback_socket()
    origin = f"http://{LOOPBACK_HOST}:{port}"
    setup_token = secrets.token_urlsafe(32)
    lock = InstanceLock(data_directory / "pilot.lock", url=origin + "/staff#desktop-setup=" + setup_token)
    with closing(listener):
        if not lock.acquire():
            if url := lock.existing_url():
                webbrowser.open(url)
            return 0
        try:
            store = OnlineStore(data_directory / "schedule-pilot.sqlite3")
            store.initialize()
            _copy_legacy_inputs(store, data_directory / "rasp.sqlite3")
            needs_setup = not store.list_users()
            app = create_online_app(store, origin, desktop_setup_token=setup_token if needs_setup else None,
                                    desktop_stop=lambda: setattr(server, "should_exit", True))
            server = uvicorn.Server(uvicorn.Config(app, host=LOOPBACK_HOST, port=port, log_config=None, access_log=False))
            browser_url = lock.url if needs_setup else origin + "/staff"
            threading.Thread(target=_open_browser_when_ready, args=(server, browser_url), daemon=True).start()
            stopping = threading.Event()
            worker = threading.Thread(target=_work, args=(store, stopping))
            worker.start()
            try:
                server.run(sockets=[listener])
            finally:
                server.should_exit = True
                stopping.set()
                worker.join()
        finally:
            lock.release()
    return 0


def main() -> int:
    try:
        return _run(resolve_data_directory())
    except Exception:
        message = "Не удалось запустить расписание."
        try:
            log = resolve_data_directory() / "pilot-startup-error.log"
            log.write_text(traceback.format_exc(), encoding="utf-8")
            message += f" Подробности записаны в {log}."
        except (OSError, RuntimeError):
            pass
        if sys.platform == "win32":
            from ctypes import windll

            windll.user32.MessageBoxW(None, message, "Расписание колледжа", 0x10)
        else:
            print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
