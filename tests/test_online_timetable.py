from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import quote
from unittest.mock import patch
from types import SimpleNamespace

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from rasp.application.timetable import (
    PlacementChecks, TimetableError, edit_lessons, generate_lessons, initial_lessons, placement_options, schedule_issues,
)
from rasp.benchmarks.synthetic import SyntheticCollegeScale, build_synthetic_college
from rasp.imports.excel import read_import_workbook
from rasp.online import run_next_job
from rasp.storage.online import ConflictError, OnlineStore, ROLES
from rasp.storage.sqlite import SqliteImportRepository
from rasp.web.online import create_online_app

ORIGIN = "http://testserver"
PASSWORD = "example-test-password"
FIXTURE = Path(__file__).parent / "fixtures" / "valid-import.xlsx"


class OnlineTimetableTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = OnlineStore(Path(temp.name) / "schedule.db")
        self.store.initialize()
        self.store.create_user("test-admin", PASSWORD, ROLES, bootstrap=True)
        self.store.create_user("test-editor", PASSWORD, ["editor"])
        app = create_online_app(self.store, ORIGIN)
        self.leader = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.editor = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.public = TestClient(app, base_url=ORIGIN)
        for client, name in [(self.leader, "test-admin"), (self.editor, "test-editor")]:
            response = client.post("/api/online/login", json={"username": name, "password": PASSWORD})
            self.assertEqual(response.status_code, 200, response.text)
            self.addCleanup(client.close)
        self.addCleanup(self.public.close)

    def draft(self):
        response = self.editor.post("/api/imports/activate", files={"file": (FIXTURE.name, FIXTURE.read_bytes())})
        self.assertEqual(response.status_code, 201, response.text)
        term = self.editor.get("/api/online/terms").json()["terms"][0]
        response = self.editor.post("/api/online/drafts", json=term | {"title": "Пилот"})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def generate(self, draft):
        response = self.editor.post(f"/api/online/drafts/{draft['id']}/generate", json={"revision": draft["revision"]})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(run_next_job(OnlineStore(self.store.location)))
        job = self.editor.get("/api/online/jobs").json()["jobs"][0]
        self.assertEqual(job["state"], "succeeded", job)
        return self.editor.get(f"/api/online/drafts/{job['result_id']}").json()

    def publish(self, client, draft):
        return client.post(f"/api/online/drafts/{draft['id']}/publish", json={"revision": draft["revision"]})

    def test_workbook_rules_preview_commit_conflict_and_transfer(self):
        draft = self.draft()
        batch = self.store.get_batch(draft["source_version_id"])
        workload = batch.workloads[0]
        weeks = sorted(PlacementChecks(batch).lookup.teaching_weeks(workload.workload_row_code))
        route = f"/api/online/drafts/{draft['id']}/rules-import"

        def book(hours):
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Часы по неделям"
            sheet.append(["Код нагрузки", "Понедельник недели", "Академические часы"])
            sheet.append([workload.workload_row_code, weeks[0], hours])
            binary = BytesIO()
            workbook.save(binary)
            return binary.getvalue()

        invalid = self.editor.post(route + "/preview?revision=1", content=book(1))
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(invalid.json()["issues"][0]["row"], 2)
        raw = book(workload.total_academic_hours)
        preview = self.editor.post(route + "/preview?revision=1", content=raw)
        self.assertEqual(preview.status_code, 200, preview.text)
        digest = preview.json()["digest"]
        self.assertEqual(self.editor.get(f"/api/online/drafts/{draft['id']}/revision").json()["revision"], 1)
        apply = route + "/commit?revision=1&digest=" + digest
        self.assertEqual(self.editor.post(apply, content=book(1)).status_code, 409)
        result = self.editor.post(apply, content=raw)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["revision"], 2)
        self.assertEqual(self.editor.post(apply, content=raw).status_code, 409)
        package = self.editor.get(f"/api/online/drafts/{draft['id']}/semester-package")
        self.assertEqual(package.json()["rules"]["weekly"], result.json()["rules"]["weekly"])
        imported = self.editor.post("/api/online/semester-import/preview", content=package.content)
        self.assertEqual(imported.status_code, 200, imported.text)

    def test_deadline_bounds_subgroup_fallback(self):
        term = "2026/2027", 1
        batch = build_synthetic_college(SyntheticCollegeScale(
            group_count=2, teacher_count=2, room_count=2, disciplines_per_group=1,
            events_per_workload=2, teaching_week_count=1, students_per_group=12,
        ))
        batch = batch.model_copy(update={
            "groups": tuple(group.model_copy(update={"subgroup_count": 2}) for group in batch.groups),
            "workloads": tuple(item.model_copy(update={"subgroup": "1"}) for item in batch.workloads),
        })
        draft = initial_lessons(batch, *term)
        with (patch("rasp.application.timetable.monotonic", side_effect=[0, *([2] * len(draft))]),
              patch("rasp.application.timetable.solve_schedule_batch",
                    return_value=(None, SimpleNamespace(assignments=(), diagnostics=())))):
            generated, diagnostics = generate_lessons(batch, *term, draft, time_limit=1)
        self.assertEqual(generated, draft)
        self.assertEqual(diagnostics[0]["code"], "generation_deadline")

    def test_legacy_migration_preserves_import_identity_and_active_version(self):
        with TemporaryDirectory() as temp:
            source = SqliteImportRepository(Path(temp) / "legacy.sqlite3")
            source.initialize()
            batch = read_import_workbook(FIXTURE)
            first = source.activate_import(batch, source_name="old.xlsx", source_sha256="a" * 64)
            second = source.activate_import(batch, source_name="new.xlsx", source_sha256="b" * 64)
            source.activate_version(first.version_id)
            self.assertEqual(self.store.migrate_inputs(source), 2)
            self.assertEqual(source.list_versions(), self.store.list_versions())
            self.assertEqual(self.store.get_batch(second.version_id), batch)
            self.assertEqual(self.store.active_input()[0], first.version_id)
            with self.assertRaises(ConflictError):
                self.store.migrate_inputs(source)

    def test_staff_data_and_mutations_are_protected(self):
        for route in ["/api/status", "/api/readiness", "/api/online/drafts", "/staff/data"]:
            self.assertEqual(self.public.get(route).status_code, 401, route)
        self.assertEqual(self.editor.get("/api/online/users").status_code, 403)
        self.assertEqual(self.editor.post("/api/online/logout", headers={"Origin": "https://other.invalid"}).status_code, 403)
        self.assertEqual(self.editor.get("/api/online/session").json()["user"]["username"], "test-editor")
        response = self.leader.patch("/api/online/users/test-editor", json={"enabled": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(self.editor.get("/api/online/session").json()["user"])
        self.assertEqual(self.leader.patch("/api/online/users/test-admin", json={"enabled": False}).status_code, 409)

    def test_concurrent_edits_keep_one_revision_and_generation_preserves_pins(self):
        draft = self.draft()
        first, second = draft["lessons"][:2]
        route = f"/api/online/drafts/{draft['id']}/options/"
        placement = self.editor.get(route + quote(first["id"], safe="")).json()["options"][0]
        def place(client, lesson):
            edit = f"/api/online/drafts/{draft['id']}/lessons/{quote(lesson['id'], safe='')}"
            return client.patch(edit, json={"revision": 1, "changes": placement | {"pinned": True}})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [pool.submit(place, self.leader, first), pool.submit(place, self.editor, second)]
            responses = [future.result() for future in responses]
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409], [r.text for r in responses])
        winning = next(r.json() for r in responses if r.status_code == 200)
        pinned = next(row for row in winning["lessons"] if row["pinned"])
        self.assertEqual(self.editor.get(f"/api/online/drafts/{draft['id']}").json()["revision"], 2)
        generated = self.generate(winning)
        self.assertNotEqual(generated["id"], draft["id"])
        self.assertEqual(pinned, next(row for row in generated["lessons"] if row["id"] == pinned["id"]))

    def test_semester_publication_and_date_change_are_independent(self):
        draft = self.draft()
        self.assertEqual(self.publish(self.leader, draft).status_code, 422)
        self.assertEqual(self.public.get("/api/online/public").json()["publications"], [])
        generated = self.generate(draft)
        self.assertEqual(self.publish(self.editor, generated).status_code, 403)
        released = self.publish(self.leader, generated)
        self.assertEqual(released.status_code, 201, released.text)
        base_id = released.json()["id"]
        frozen = self.editor.get(f"/api/online/drafts/{generated['id']}").json()
        self.assertEqual(frozen["published_id"], base_id)
        retry = self.publish(self.leader, generated)
        self.assertEqual(retry.json()["id"], base_id)
        edit_url = f"/api/online/drafts/{generated['id']}/lessons/{quote(generated['lessons'][0]['id'], safe='')}"
        self.assertEqual(self.editor.patch(edit_url, json={
            "revision": generated["revision"], "changes": {"pinned": True},
        }).status_code, 409)
        public_route = f"/api/online/public/{base_id}"
        base = self.public.get(public_route).json()
        self.assertEqual(len(base["lessons"]), 36)
        amend_url = f"/api/online/publications/{base_id}/amend"
        amend = self.editor.post(amend_url, json={}).json()
        second_amend = self.editor.post(amend_url, json={}).json()
        for candidate in (amend, second_amend):
            lesson = candidate["lessons"][0]
            response = self.editor.patch(
                f"/api/online/drafts/{candidate['id']}/lessons/{quote(lesson['id'], safe='')}",
                json={"revision": candidate["revision"], "changes": {"cancelled": True},
                      "reason": "Внутреннее примечание учебной части"})
            self.assertEqual(response.status_code, 200, response.text)
            candidate.update(response.json())
        self.assertFalse(self.public.get(public_route).json()["lessons"][0]["cancelled"])
        rereleased = self.publish(self.leader, amend)
        self.assertEqual(rereleased.status_code, 201, rereleased.text)
        public_list = self.public.get("/api/online/public").json()["publications"]
        self.assertEqual([row["id"] for row in public_list], [rereleased.json()["id"]])
        self.assertEqual(self.publish(self.leader, second_amend).status_code, 409)
        updated_url = f"/api/online/public/{rereleased.json()['id']}"
        updated = self.public.get(updated_url).json()
        self.assertTrue(updated["lessons"][0]["cancelled"])
        self.assertTrue(updated["lessons"][0]["changed"])
        self.assertEqual(updated["lessons"][1:], base["lessons"][1:])
        self.assertIsNone(updated["lessons"][0].get("reason"))
        self.assertEqual(self.public.get(public_route).json(), base)
        exported = self.public.get(updated_url + "/export.xlsx")
        self.assertEqual(exported.status_code, 200)
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        statuses = [row[-1] for row in workbook.active.iter_rows(min_row=3, values_only=True)]
        workbook.close()
        self.assertEqual(statuses.count("Отменено"), 1)



class OnlinePlacementTests(unittest.TestCase):
    def setUp(self):
        scale = SyntheticCollegeScale(group_count=2, teacher_count=1, room_count=1,
                                      disciplines_per_group=1, events_per_workload=2,
                                      students_per_group=12, teaching_week_count=2)
        batch = build_synthetic_college(scale)
        self.term = ("2026/2027", 1)
        self.batch = batch.model_copy(update={"workloads": tuple(
            row.model_copy(update={"stream": "FLOW"}) for row in batch.workloads
        )})
        self.rows = initial_lessons(self.batch, *self.term)

    def test_stream_is_one_shared_meeting_for_every_group(self):
        first = self.rows[0]
        options = placement_options(self.batch, *self.term, self.rows, first["id"], limit=1)
        edited = edit_lessons(self.batch, *self.term, self.rows, first["id"], options[0])
        placed = [row for row in edited if row["date"]]
        self.assertEqual(len(placed), 2)
        self.assertEqual(len({(row["date"], row["slot"], row["room"]) for row in placed}), 1)
        self.assertEqual(len({row["group"] for row in placed}), 2)
        generated, _ = generate_lessons(self.batch, *self.term, self.rows, time_limit=2)
        self.assertEqual(len([row for row in generated if row["date"]]), 4)
        issues = schedule_issues(self.batch, *self.term, generated, publication=True)
        self.assertFalse(any(item["severity"] == "error" for item in issues), issues)

    def test_stream_room_checks_combined_attendance(self):
        small_room = self.batch.rooms[0].model_copy(update={"capacity": 20})
        limited = self.batch.model_copy(update={"rooms": (small_room,)})
        first = self.rows[0]
        self.assertEqual(placement_options(limited, *self.term, self.rows, first["id"]), [])
        option = placement_options(self.batch, *self.term, self.rows, first["id"], limit=1)[0]
        with self.assertRaises(TimetableError) as error:
            edit_lessons(limited, *self.term, self.rows, first["id"], option)
        self.assertEqual(error.exception.issues[0]["code"], "stream_room_capacity")


if __name__ == "__main__":
    unittest.main()
