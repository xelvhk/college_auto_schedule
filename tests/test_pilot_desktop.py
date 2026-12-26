import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from fastapi.testclient import TestClient

from rasp.imports.excel import read_import_workbook
from rasp.storage.online import OnlineStore, ROLES
from rasp.storage.sqlite import SqliteImportRepository
from rasp.web.online import create_online_app

ORIGIN = "http://127.0.0.1:18800"
API = "/api/online"
TOKEN = "test-setup-key"
CREDENTIALS = {"username": "pilot-admin", "password": "example-test-password"}


class PilotDesktopTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = OnlineStore(self.directory / "schedule-pilot.sqlite3")
        self.store.initialize()

    def client(self, **options):
        return TestClient(create_online_app(self.store, ORIGIN, **options), base_url=ORIGIN,
                          headers={"Origin": ORIGIN})

    def test_setup_requires_launch_token_and_creates_first_admin_only_once(self):
        with self.client(desktop_setup_token=TOKEN) as client:
            self.assertTrue(client.get(API + "/session").json()["desktop_setup_needed"])
            self.assertEqual(client.post(API + "/desktop-setup", json=CREDENTIALS | {"token": "wrong"}).status_code, 403)
            self.assertEqual(client.post(API + "/desktop-setup", json=CREDENTIALS | {"token": "неверно"}).status_code, 403)
            self.assertEqual(client.post(API + "/desktop-setup", headers={"Origin": "https://other.invalid"},
                                         json=CREDENTIALS | {"token": TOKEN}).status_code, 403)
            self.assertEqual(self.store.list_users(), [])
            response = client.post(API + "/desktop-setup", json=CREDENTIALS | {"token": TOKEN})
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(set(response.json()["user"]["roles"]), ROLES)
            self.assertIn("HttpOnly", response.headers["Set-Cookie"])
            self.assertEqual(client.get(API + "/session").json()["user"]["username"], CREDENTIALS["username"])
            self.assertFalse(client.get(API + "/session").json()["desktop_setup_needed"])
            self.assertEqual(client.post(API + "/desktop-setup", json=CREDENTIALS | {"token": TOKEN}).status_code, 409)

    def test_server_edition_never_allows_desktop_actions(self):
        with self.client() as client:
            self.assertEqual(client.get(API + "/session").json(), {"user": None})
            self.assertEqual(client.post(API + "/desktop-setup", json=CREDENTIALS | {"token": TOKEN}).status_code, 404)
            self.assertEqual(client.post(API + "/desktop-stop").status_code, 404)

    def test_only_admin_can_stop_local_program(self):
        stop = Mock()
        self.store.create_user(**CREDENTIALS, roles=ROLES, bootstrap=True)
        self.store.create_user("editor", CREDENTIALS["password"], ["editor"])
        with self.client(desktop_stop=stop) as client:
            self.assertEqual(client.post(API + "/desktop-stop").status_code, 401)
            client.post(API + "/login", json=CREDENTIALS | {"username": "editor"})
            self.assertEqual(client.post(API + "/desktop-stop").status_code, 403)
            stop.assert_not_called()
            client.post(API + "/login", json=CREDENTIALS)
            self.assertEqual(client.post(API + "/desktop-stop").status_code, 204)
            stop.assert_called_once_with()

    def test_legacy_import_is_copied_without_writing_source(self):
        from rasp.pilot_desktop import _copy_legacy_inputs

        source = self.directory / "rasp.sqlite3"
        repo = SqliteImportRepository(source)
        repo.initialize()
        fixture = Path(__file__).parent / "fixtures" / "valid-import.xlsx"
        batch = read_import_workbook(fixture)
        version = repo.activate_import(batch, source_name="test.xlsx", source_sha256="a" * 64)
        with closing(sqlite3.connect(source)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
        original = source.read_bytes()
        _copy_legacy_inputs(self.store, source)
        _copy_legacy_inputs(self.store, source)
        self.assertEqual(self.store.active_input()[0], version.version_id)
        self.assertEqual(self.store.get_batch(version.version_id), batch)
        self.assertEqual(source.read_bytes(), original)
