from datetime import date, time, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import quote

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from rasp.application.timetable import (
    TimetableError, apply_rules, edit_lessons, generate_lessons, initial_lessons,
    placement_options, schedule_issues,
)
from rasp.application.timetable_rules import ScheduleRules
from rasp.benchmarks.synthetic import SyntheticCollegeScale, build_synthetic_college
from rasp.domain.models import BellSlot, Building, LessonType, ResourceUnavailability, RoomType
from rasp.online import run_next_job
from rasp.storage.online import OnlineStore, ROLES
from rasp.web.online import create_online_app

YEAR, SEMESTER = "2026/2027", 1
TERM = YEAR, SEMESTER
MONDAY, TUESDAY, EVEN_MONDAY = "2026-08-31", "2026-09-01", "2026-09-07"
FROZEN_ID = "MAIN#001"
ORIGIN = "http://testserver"


def clock(minutes):
    return time(*divmod(minutes, 60))


def combined_fixture():
    batch = build_synthetic_college(SyntheticCollegeScale(
        group_count=2, teacher_count=2, room_count=2, disciplines_per_group=1,
        events_per_workload=2, students_per_group=12, teaching_week_count=2,
    ))
    g1, g2 = batch.groups
    teacher1, teacher2 = batch.teachers
    load1, load2 = batch.workloads
    main = load1.model_copy(update={"workload_row_code": "MAIN", "lesson_type": LessonType.LECTURE,
                                    "total_academic_hours": 1})
    practice = load1.model_copy(update={"workload_row_code": "PRACTICE", "teacher_code": teacher2.teacher_code,
                                        "total_academic_hours": 1})
    annex = load2.model_copy(update={"workload_row_code": "ANNEX", "teacher_code": teacher1.teacher_code,
                                     "room_type": "ANNEX-TYPE"})
    shared_subject = batch.disciplines[0]
    curricula = (*batch.curricula, batch.curricula[0].model_copy(update={"curriculum_code": "CURR-ANNEX"}))
    disciplines = (shared_subject.model_copy(update={"planned_hours": 1}),
                   shared_subject.model_copy(update={"planned_hours": 1, "lesson_type": LessonType.LECTURE}),
                   shared_subject.model_copy(update={"curriculum_code": "CURR-ANNEX"}))
    alternate_slots = tuple(
        BellSlot(slot_code=f"{shift}-{ordinal:02d}", academic_year=YEAR, shift_code=shift,
                 lesson_number=ordinal, starts_at=clock(start + (ordinal - 1) * 55),
                 ends_at=clock(start + (ordinal - 1) * 55 + 45))
        for shift, start in (("ANN", 500), ("ANN-EVEN", 515))
        for ordinal in range(1, 9)
    )
    batch = batch.model_copy(update={
        "buildings": (*batch.buildings, Building(building_code="ANNEX", building_name="Второй корпус")),
        "groups": (g1, g2.model_copy(update={"curriculum_code": "CURR-ANNEX", "primary_building_code": "ANNEX"})),
        "rooms": (batch.rooms[0], batch.rooms[1].model_copy(update={"building_code": "ANNEX", "room_type_code": "ANNEX-TYPE"})),
        "room_types": (*batch.room_types, RoomType(room_type_code="ANNEX-TYPE", room_type_name="Кабинет второго корпуса")),
        "bell_slots": (*batch.bell_slots, *alternate_slots),
        "workloads": (main, practice, annex), "curricula": curricula, "disciplines": disciplines,
    })
    return batch, {
        "bells": [{"building": "MAIN", "shift": "DAY"}, {"building": "ANNEX", "shift": "ANN"},
                  {"building": "ANNEX", "shift": "ANN-EVEN", "weekday": 0, "parity": "even"}],
        "default_shift": "DAY", "no_group_windows": True, "lecture_before_practice": True,
        "weekly": {"ANNEX": [{"week": MONDAY, "hours": 1}, {"week": EVEN_MONDAY, "hours": 1}]},
        "days": [{"group": "G-001", "day": MONDAY, "mode": "closed"},
                 {"group": "G-001", "day": TUESDAY, "mode": "frozen"}],
    }


def only_first_day(batch, teacher_code, *, starts_at=None, ends_at=None):
    restriction = ResourceUnavailability(
        unavailability_code=f"LIMIT-{teacher_code}", resource_type="teacher", resource_code=teacher_code,
        academic_year=YEAR, starts_on=date.fromisoformat(MONDAY), ends_on=date.fromisoformat(MONDAY),
        starts_at=starts_at, ends_at=ends_at,
    )
    return batch.model_copy(update={"resource_unavailability": (*batch.resource_unavailability, restriction)})


def hours_for(day, slot, room="R-001"):
    return {"date": day, "slot": slot, "room": room}


def freeze_and_close_fixture(batch, config):
    lessons = initial_lessons(batch, *TERM)
    lessons = edit_lessons(batch, *TERM, lessons, FROZEN_ID, hours_for(TUESDAY, "S-02"))
    lessons = edit_lessons(batch, *TERM, lessons, "PRACTICE#001", hours_for(MONDAY, "S-02"))
    rules = ScheduleRules.model_validate(config)
    return apply_rules(batch, *TERM, lessons, rules), rules


class TimingRuleTests(unittest.TestCase):
    def test_combined_timing_rules_preserve_frozen_lesson_and_move_closed_practice(self):
        batch, config = combined_fixture()
        initial, rules = freeze_and_close_fixture(batch, config)
        generated, diagnostics = generate_lessons(batch, *TERM, initial, rules=rules, time_limit=5)
        rows = {row["id"]: row for row in generated}
        self.assertTrue(all(row["date"] for row in rows.values()), diagnostics)
        original = next(row for row in initial if row["id"] == FROZEN_ID)
        self.assertFalse(original["pinned"])
        self.assertEqual(rows[FROZEN_ID], original)
        practice = rows["PRACTICE#001"]
        self.assertNotIn(practice["date"], {MONDAY, TUESDAY})
        self.assertGreater((practice["date"], practice["starts_at"]), (TUESDAY, original["ends_at"]))
        self.assertFalse([i for i in schedule_issues(batch, *TERM, generated, rules=rules, publication=True)
                          if i["code"] in {"schedule_window", "practice_before_lecture"} or i["severity"] == "error"])

    def test_bell_override_applies_by_room_weekday_and_week_parity(self):
        batch, config = combined_fixture()
        lessons = initial_lessons(batch, *TERM)
        rules = ScheduleRules.model_validate(config)
        for identity, day, prefix, start in (
            ("ANNEX#001", MONDAY, "ANN-", "08:20"),
            ("ANNEX#002", EVEN_MONDAY, "ANN-EVEN-", "08:35"),
            ("ANNEX#002", "2026-09-08", "ANN-", "08:20"),
        ):
            with self.subTest(day=day):
                offered = placement_options(batch, *TERM, lessons, identity, rules=rules, day=date.fromisoformat(day))
                self.assertTrue(offered)
                self.assertEqual({row["room"] for row in offered}, {"R-002"})
                self.assertTrue(all(option["slot"].startswith(prefix) for option in offered))
                self.assertTrue(offered[0]["slot"].endswith("-01"))
                edited = edit_lessons(batch, *TERM, lessons, identity, offered[0], rules=rules)
                self.assertEqual(next(row["starts_at"] for row in edited if row["id"] == identity), start)
        with self.assertRaises(TimetableError) as error:
            edit_lessons(batch, *TERM, lessons, "ANNEX#002", hours_for(EVEN_MONDAY, "S-01", "R-002"), rules=rules)
        self.assertEqual(error.exception.issues[0]["code"], "building_bell_mismatch")

    def test_differently_numbered_bells_use_real_teacher_overlap(self):
        batch, config = combined_fixture()
        rules = ScheduleRules.model_validate(config)
        lessons = initial_lessons(batch, *TERM)
        initial = edit_lessons(batch, *TERM, lessons, FROZEN_ID, hours_for(MONDAY, "S-02"), rules=rules)
        with self.assertRaises(TimetableError) as error:
            edit_lessons(batch, *TERM, initial, "ANNEX#001", hours_for(MONDAY, "ANN-01", "R-002"), rules=rules)
        self.assertEqual(error.exception.issues[0]["code"], "teacher_double_booking")
        # A normal break and a non-overlapping bell from another building are both valid.
        accepted = edit_lessons(batch, *TERM, initial, "ANNEX#001", hours_for(MONDAY, "ANN-03", "R-002"), rules=rules)
        self.assertTrue(any(row["slot"] == "ANN-03" for row in accepted))

    def test_day_modes_hide_suggestions_but_allow_intentional_manual_editing(self):
        batch, config = combined_fixture()
        initial, rules = freeze_and_close_fixture(batch, config)
        for raw in (MONDAY, TUESDAY):
            day = date.fromisoformat(raw)
            self.assertEqual(placement_options(batch, *TERM, initial, "PRACTICE#001", day=day, rules=rules), [])
            permitted = placement_options(batch, *TERM, initial, "PRACTICE#001", day=day, rules=rules,
                                          include_restricted=True)
            self.assertTrue(permitted)
            picked = {key: value for key, value in permitted[0].items() if key != "day_modes"}
            moved = edit_lessons(batch, *TERM, initial, "PRACTICE#001", picked, rules=rules)
            self.assertEqual(next(row["date"] for row in moved if row["id"] == "PRACTICE#001"), raw)

    def test_practice_cannot_be_generated_before_a_fixed_lecture(self):
        batch, config = combined_fixture()
        load = next(row for row in batch.workloads if row.workload_row_code == "PRACTICE")
        batch = only_first_day(batch, load.teacher_code, starts_at=time(8, 45), ends_at=time(23, 0))
        data = {"lecture_before_practice": True,
                "days": [{"group": "G-001", "day": (date.fromisoformat(MONDAY) + timedelta(days=index)).isoformat(),
                          "mode": "closed"} for index in range(1, 14)]}
        rules = ScheduleRules.model_validate(data)
        lessons = initial_lessons(batch, *TERM)
        lessons = edit_lessons(batch, *TERM, lessons, FROZEN_ID, hours_for(MONDAY, "S-02") | {"pinned": True}, rules=rules)
        generated, _ = generate_lessons(batch, *TERM, lessons, rules=rules, time_limit=4)
        self.assertIsNone(next(row["date"] for row in generated if row["id"] == "PRACTICE#001"))
        manual = edit_lessons(batch, *TERM, generated, "PRACTICE#001", hours_for(MONDAY, "S-01"), rules=rules)
        check = schedule_issues(batch, *TERM, manual, rules=rules)
        self.assertEqual([i["severity"] for i in check if i["code"] == "practice_before_lecture"], ["warning"])

    def test_no_new_group_windows_even_when_a_lesson_cannot_be_placed(self):
        batch, _ = combined_fixture()
        batch = only_first_day(batch, "T-002", starts_at=time(0, 0), ends_at=time(9, 50))
        batch = only_first_day(batch, "T-002", starts_at=time(10, 35), ends_at=time(23, 0))
        # Unavailability codes must also be distinct when periods share the same teacher.
        blocks = tuple(row.model_copy(update={"unavailability_code": f"LIMIT-{index}"})
                       for index, row in enumerate(batch.resource_unavailability))
        batch = batch.model_copy(update={"resource_unavailability": blocks})
        days = [{"group": "G-001", "day": (date.fromisoformat(MONDAY) + timedelta(days=index)).isoformat(),
                 "mode": "closed"} for index in range(1, 14)]
        initial = initial_lessons(batch, *TERM)
        initial = edit_lessons(batch, *TERM, initial, FROZEN_ID, hours_for(MONDAY, "S-01") | {"pinned": True})
        for enforce in (True, False):
            with self.subTest(enforce=enforce):
                rules = ScheduleRules.model_validate({"no_group_windows": enforce, "days": days})
                generated, _ = generate_lessons(batch, *TERM, initial, rules=rules, time_limit=4)
                row = next(row for row in generated if row["id"] == "PRACTICE#001")
                self.assertEqual(row["slot"], None if enforce else "S-03")

    def test_existing_gap_from_pins_is_repaired_when_possible(self):
        batch, _ = combined_fixture()
        middle = batch.workloads[1].model_copy(update={"workload_row_code": "MIDDLE"})
        batch = batch.model_copy(update={"workloads": (*batch.workloads, middle)})
        rules = ScheduleRules.model_validate({
            "no_group_windows": True, "default_shift": "DAY",
            "days": [{"group": "G-001", "day": (date.fromisoformat(MONDAY) + timedelta(days=index)).isoformat(),
                      "mode": "closed"} for index in range(1, 14)],
        })
        lessons = initial_lessons(batch, *TERM)
        pinned = edit_lessons(batch, *TERM, lessons, FROZEN_ID,
                              hours_for(MONDAY, "S-01") | {"pinned": True}, rules=rules)
        pinned = edit_lessons(batch, *TERM, pinned, "PRACTICE#001",
                              hours_for(MONDAY, "S-03") | {"pinned": True}, rules=rules)
        self.assertTrue(any(item["code"] == "schedule_window"
                            for item in schedule_issues(batch, *TERM, pinned, rules=rules)))
        generated, diagnostics = generate_lessons(batch, *TERM, pinned, rules=rules, time_limit=4)
        rows = {row["id"]: row for row in generated}
        self.assertEqual(rows["MIDDLE#001"]["slot"], "S-02", diagnostics)
        self.assertEqual(rows[FROZEN_ID]["slot"], "S-01")
        self.assertEqual(rows["PRACTICE#001"]["slot"], "S-03")

    def test_optionally_avoid_teacher_windows_across_different_groups(self):
        batch, _ = combined_fixture()
        annex = batch.workloads[2].model_copy(update={"total_academic_hours": 1})
        original_slot = batch.bell_slots[0]
        third = batch.bell_slots[2]
        cutoff = ResourceUnavailability(unavailability_code="MID", resource_type="teacher",
                                        resource_code="T-001", academic_year=YEAR,
                                        starts_on=date.fromisoformat(MONDAY), ends_on=date.fromisoformat(MONDAY),
                                        starts_at=original_slot.ends_at, ends_at=third.starts_at)
        after = cutoff.model_copy(update={"unavailability_code": "LATE", "starts_at": third.ends_at,
                                          "ends_at": time(23)})
        batch = batch.model_copy(update={"workloads": (batch.workloads[0], annex),
                                        "bell_slots": tuple(slot for slot in batch.bell_slots if slot.shift_code == "DAY"),
                                        "resource_unavailability": (cutoff, after)})
        days = [{"group": "G-002", "day": (date.fromisoformat(MONDAY) + timedelta(days=index)).isoformat(),
                 "mode": "closed"} for index in range(1, 14)]
        initial = initial_lessons(batch, *TERM)
        initial = edit_lessons(batch, *TERM, initial, FROZEN_ID, hours_for(MONDAY, "S-01") | {"pinned": True})
        for enforce in (True, False):
            rules = ScheduleRules.model_validate({"no_teacher_windows": enforce, "days": days})
            generated, _ = generate_lessons(batch, *TERM, initial, rules=rules, time_limit=4)
            self.assertEqual(next(row for row in generated if row["id"] == "ANNEX#001")["slot"],
                             None if enforce else "S-03")

    def test_review_and_export_show_selected_campus_times(self):
        batch, config = combined_fixture()
        with TemporaryDirectory() as temp:
            store = OnlineStore(Path(temp) / "timing.sqlite3")
            store.initialize()
            store.activate_import(batch, source_name="synthetic", source_sha256="b" * 64)
            password = "temporary-test-password"
            store.create_user("test-admin", password, ROLES, bootstrap=True)
            with TestClient(create_online_app(store, ORIGIN), base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
                self.assertEqual(client.post("/api/online/login", json={
                    "username": "test-admin", "password": password}).status_code, 200)
                draft = client.post("/api/online/drafts", json={"year": YEAR, "semester": SEMESTER,
                                                                "title": "Проверка времени"}).json()
                path = f"/api/online/drafts/{draft['id']}"
                placed = client.patch(f"{path}/lessons/{quote(FROZEN_ID, safe='')}", json={
                    "revision": draft["revision"], "changes": hours_for(TUESDAY, "S-02")}).json()
                self.assertIn("revision", placed, placed)
                rules = client.patch(f"{path}/rules", json={"revision": placed["revision"], "rules": config})
                self.assertEqual(rules.status_code, 200, rules.text)
                queued = client.post(f"{path}/generate", json={"revision": rules.json()["revision"]})
                self.assertEqual(queued.status_code, 202, queued.text)
                self.assertTrue(run_next_job(store))
                job = client.get("/api/online/jobs").json()["jobs"][0]
                self.assertEqual(job["state"], "succeeded", job)
                result = f"/api/online/drafts/{job['result_id']}"
                check = client.get(f"{result}/review").json()
                self.assertEqual(check["scheduled_hours"], 4)
                publication = client.post(f"{result}/publish", json={"revision": check["revision"]})
                self.assertEqual(publication.status_code, 201, publication.text)
                pub_url = f"/api/online/public/{publication.json()['id']}"
                public = client.get(pub_url).json()
                self.assertNotIn("rules", public)
                self.assertTrue(all(row["starts_at"] and row["ends_at"] for row in public["lessons"]))
                excel = load_workbook(BytesIO(client.get(pub_url + "/export.xlsx").content), read_only=True)
                exported = list(excel.active.values)[2:]
                excel.close()
                self.assertEqual({(row[0], row[1]) for row in exported}, {
                    (row["date"], f"{row['starts_at']}–{row['ends_at']}") for row in public["lessons"]
                })


if __name__ == "__main__":
    unittest.main()
