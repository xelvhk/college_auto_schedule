from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import quote

from fastapi.testclient import TestClient

from rasp.online import run_next_job
from rasp.storage.online import OnlineStore, ROLES
from rasp.web.online import create_online_app
from test_semester_rules import fixture as advanced_fixture
from test_timetable_operations import (
    FRIDAY, GROUP_TWO, MAKEUP, MISSED, MONDAY, TERM, assigned_rows, fixture,
)

API = "/api/online"
PREVIEW = API + "/semester-import/preview"
COMMIT = API + "/semester-import/commit"
PASSWORD = "test-transfer-password"
SOURCE_ORIGIN = "http://testserver"


class SemesterTransferTests(unittest.TestCase):
    def target_store(self, path):
        return OnlineStore(path)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.batch, self.rules = fixture()
        self.rules.update({"default_shift": self.batch.bell_slots[0].shift_code,
                           "days": [{"group": "G-001", "day": FRIDAY, "mode": "frozen"}]})
        self.source = OnlineStore(Path(temp.name) / "windows.sqlite3")
        self.target = self.target_store(Path(temp.name) / "server.sqlite3")
        self.target_origin = "https://testserver" if self.target.postgres else SOURCE_ORIGIN
        self.source.initialize()
        self.target.initialize()
        self.staff = self.client(self.source, SOURCE_ORIGIN, "source-leader", ROLES)
        self.leader = self.client(self.target, self.target_origin, "target-leader", ROLES)
        self.editor = self.client(self.target, self.target_origin, "target-editor", {"editor"})
        self.active_before = self.target.activate_import(self.batch, source_name="Данные сервера",
                                                          source_sha256="b" * 64).version_id
        self.source.activate_import(self.batch, source_name="Данные Windows", source_sha256="a" * 64)

    def client(self, store, origin, name, roles):
        store.create_user(name, PASSWORD, roles, bootstrap="admin" in roles)
        client = TestClient(create_online_app(store, origin), base_url=origin, headers={"Origin": origin})
        self.addCleanup(client.close)
        self.accept(client.post(API + "/login", json={"username": name, "password": PASSWORD}))
        return client

    def accept(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text[:300])
        return response.json()

    def create_draft(self, client):
        return self.accept(client.post(API + "/drafts", json={"title": "Семестр для переноса",
                           "year": TERM[0], "semester": TERM[1]}), 201)

    def change(self, draft, identity, changes, **extras):
        return self.accept(self.staff.patch(f"{API}/drafts/{draft['id']}/lessons/{quote(identity, safe='')}",
                           json={"revision": draft["revision"], "changes": changes, **extras}))

    def publish(self, client, draft):
        return client.post(f"{API}/drafts/{draft['id']}/publish", json={"revision": draft["revision"]})

    def test_round_trip_with_settings_and_manual_edits(self):
        draft = self.create_draft(self.staff)
        draft = self.accept(self.staff.patch(f"{API}/drafts/{draft['id']}/rules",
                            json={"revision": draft["revision"], "rules": self.rules}))
        for identity, changes in assigned_rows():
            draft = self.change(draft, identity, changes | {"pinned": identity.endswith("#002")})
        initial = self.accept(self.publish(self.staff, draft), 201)["id"]
        draft = self.accept(self.staff.post(f"{API}/publications/{initial}/amend"), 201)
        draft = self.change(draft, MISSED, {"cancelled": True, "excursion": {
            "title": "Тестовый музей", "place": "Выставочный зал",
        }}, reason="Учебная экскурсия")
        draft = self.change(draft, MISSED, {"date": MAKEUP, "room": "R-001", "slot": "S-01", "cancelled": False},
                            reason="Отработка", makeup=True)
        draft = self.change(draft, f"{GROUP_TWO}#002", {"cancelled": True}, reason="Ожидает отработки")
        retake = {"workload": GROUP_TWO, "date": MONDAY, "slot": "S-01", "teacher": "T-001", "room": "R-001"}
        draft = self.accept(self.staff.post(f"{API}/drafts/{draft['id']}/retakes", json={
                            "revision": draft["revision"], "retake": retake}), 201)
        publication = self.accept(self.publish(self.staff, draft), 201)["id"]

        response = self.staff.get(f"{API}/publications/{publication}/semester-package")
        self.assertEqual(response.status_code, 200, response.text[:300])
        self.assertIn("attachment", response.headers["content-disposition"])
        package = response.content
        document = json.loads(package)
        self.assertFalse(document["source"].get("students"))
        self.assertNotIn("source-leader", response.text)
        self.assertNotIn(PASSWORD, response.text)
        self.assertGreater(len(self.batch.students), 0)

        preview = self.accept(self.editor.post(PREVIEW, content=package))
        self.assertEqual(preview["digest"], sha256(package).hexdigest())
        self.assertEqual(preview["lesson_count"], 6)
        self.assertEqual(preview["retake_count"], 1)
        self.assertEqual(preview["practice_count"], 2)
        self.assertEqual(preview["error_count"], 0)
        self.assertEqual(self.target.list_drafts(), [])
        self.assertEqual(self.target.list_publications(), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.editor.post(COMMIT, content=package,
                                         params={"digest": preview["digest"]}), range(2)))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 201])
        imported = responses[0].json()
        self.assertEqual([result.json()["id"] for result in responses], [imported["id"]] * 2)
        self.assertEqual(len(self.target.list_drafts()), 1)
        self.assertEqual(self.target.active_input()[0], self.active_before)
        self.assertIsNone(self.target.get_draft(imported["id"])["payload"].get("base_publication_id"))
        self.assertEqual(self.target.list_publications(), [])

        imported = self.accept(self.leader.get(f"{API}/drafts/{imported['id']}"))
        by_id = lambda doc: {row["id"]: row for row in doc["lessons"]}
        self.assertEqual(imported["rules"], draft["rules"])
        self.assertEqual(imported["practice_schedule"], draft["practice_schedule"])
        self.assertEqual(imported["retakes"], draft["retakes"])
        self.assertEqual(by_id(imported), by_id(draft))
        report = self.accept(self.leader.get(f"{API}/drafts/{imported['id']}/review"))
        self.assertEqual((report["scheduled_hours"], report["pending_makeup_hours"], report["makeup_hours"]), (5, 1, 1))
        self.assertFalse([issue for issue in report["issues"] if issue["severity"] == "error"], report)
        self.assertEqual(self.publish(self.editor, imported).status_code, 403)
        target_pub = self.accept(self.publish(self.leader, imported), 201)["id"]
        source_doc = self.accept(self.staff.get(f"{API}/public/{publication}"))
        target_doc = self.accept(self.leader.get(f"{API}/public/{target_pub}"))
        self.assertEqual(target_doc["lessons"], source_doc["lessons"])
        self.assertEqual(target_doc["practices"], source_doc["practices"])

    def test_preview_and_digest_errors_leave_target_untouched(self):
        draft = self.create_draft(self.staff)
        downloaded = self.staff.get(f"{API}/drafts/{draft['id']}/semester-package")
        self.assertEqual(downloaded.status_code, 200)
        package = downloaded.content
        params = {"digest": sha256(package).hexdigest()}
        visitor = TestClient(create_online_app(self.target, self.target_origin), base_url=self.target_origin,
                             headers={"Origin": self.target_origin})
        self.addCleanup(visitor.close)
        self.assertEqual(visitor.get(f"{API}/drafts/{draft['id']}/semester-package").status_code, 401)
        self.assertEqual(visitor.post(PREVIEW, content=package).status_code, 401)
        self.assertEqual(self.editor.post(COMMIT, content=package+b" ", params=params).status_code, 409)
        self.assertEqual(self.editor.post(PREVIEW, content=b"invalid").status_code, 422)
        for key, value in (("version", 2), ("rules_version", "other"), ("lessons", [])):
            invalid = json.loads(package) | {key: value}
            self.assertIn(self.editor.post(PREVIEW, json=invalid).status_code, (409, 422))
        self.assertEqual(self.target.list_drafts(), [])
        self.assertEqual(len(self.target.list_versions()), 1)

    def test_links_two_room_attestation_and_replacing_publication(self):
        batch, rules = advanced_fixture()
        rules.update({"bells": [{"building": batch.buildings[0].building_code, "shift": batch.bell_slots[0].shift_code}],
                      "no_group_windows": True, "lecture_before_practice": True})
        self.source.activate_import(batch, source_name="Расписание Windows", source_sha256="c" * 64)
        self.target.activate_import(batch, source_name="Расписание сервера", source_sha256="d" * 64)

        def generate(client, store):
            seed = self.create_draft(client)
            path = f"{API}/drafts/{seed['id']}"
            draft = self.accept(client.patch(path + "/rules", json={"revision": seed["revision"], "rules": rules}))
            job = self.accept(client.post(path + "/generate", json={"revision": draft["revision"]}), 202)
            self.assertTrue(run_next_job(store))
            result = next(row for row in store.list_jobs() if row["id"] == job["id"])
            self.assertEqual(result["state"], "succeeded", result)
            return self.accept(client.get(f"{API}/drafts/{result['result_id']}"))

        existing = generate(self.leader, self.target)
        initial_pub = self.accept(self.publish(self.leader, existing), 201)["id"]
        original = self.accept(self.leader.get(f"{API}/public/{initial_pub}"))
        draft = generate(self.staff, self.source)
        response = self.staff.get(f"{API}/drafts/{draft['id']}/semester-package")
        self.assertEqual(response.status_code, 200, response.text[:300])
        package = response.content
        preview = self.accept(self.editor.post(PREVIEW, content=package))
        self.assertEqual(preview["current_publication_id"], initial_pub)
        imported = self.accept(self.editor.post(COMMIT, content=package, params={"digest": preview["digest"]}), 201)
        route = f"{API}/drafts/{imported['id']}"
        imported = self.accept(self.editor.get(route))
        self.assertEqual(imported["rules"], draft["rules"])
        self.assertEqual(imported["lessons"], draft["lessons"])
        self.assertEqual(sum(row.get("mode") == "remote" for row in imported["lessons"]), 2)
        self.assertEqual(sum(bool(row.get("room2")) for row in imported["lessons"]), 2)
        self.assertEqual(self.publish(self.leader, imported).status_code, 409)
        self.assertEqual(self.leader.post(route + "/publish", json={
            "revision": imported["revision"], "replace_publication_id": initial_pub + 1,
        }).status_code, 409)
        published = self.accept(self.leader.post(route + "/publish", json={
            "revision": imported["revision"], "replace_publication_id": initial_pub,
        }), 201)
        self.assertNotEqual(published["id"], initial_pub)
        self.assertEqual(self.accept(self.leader.get(f"{API}/public/{initial_pub}")), original)
        self.assertEqual(self.target.active_publication_id(*TERM), published["id"])

    def test_size_limit_and_invalid_slot_are_rejected(self):
        draft = self.create_draft(self.staff)
        draft = self.change(draft, MISSED, assigned_rows()[0][1])
        package = self.staff.get(f"{API}/drafts/{draft['id']}/semester-package").content
        with patch("rasp.web.online.MAX_PACKAGE_BYTES", len(package) - 1):
            self.assertEqual(self.editor.post(PREVIEW, content=package).status_code, 413)
        modified = json.loads(package)
        modified["lessons"][0]["occupied_slots"] = ["missing"]
        self.assertEqual(self.editor.post(PREVIEW, json=modified).status_code, 422)
        self.assertEqual(self.target.list_drafts(), [])
