from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import quote

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from rasp.application.timetable import (
    TimetableError, change_retake, edit_lessons, generate_lessons,
    initial_lessons, placement_options, practice_calendar, schedule_issues,
)
from rasp.application.timetable_operations import Retake
from rasp.application.timetable_rules import ScheduleRules
from rasp.benchmarks.synthetic import SyntheticCollegeScale, build_synthetic_college
from rasp.domain.models import AcademicCycle, CalendarException, CalendarPeriod
from rasp.storage.online import OnlineStore, ROLES
from rasp.web.online import create_online_app

YEAR, SEMESTER = "2026/2027", 1
TERM = YEAR, SEMESTER
MONDAY, TUESDAY, FRIDAY, SECOND = "2026-08-31", "2026-09-01", "2026-09-04", "2026-09-07"
MAKEUP = "2026-09-09"
GROUP_ONE, GROUP_TWO = "W-0001", "W-0002"
MISSED = f"{GROUP_ONE}#001"
ORIGIN = "http://testserver"


def fixture():
    scale = SyntheticCollegeScale(group_count=2, teacher_count=2, room_count=2, disciplines_per_group=1,
                                  events_per_workload=3, teaching_week_count=2, students_per_group=12)
    return build_synthetic_college(scale), {
        "weekly": {GROUP_ONE: [{"week": MONDAY, "hours": 2}, {"week": SECOND, "hours": 1}],
                   GROUP_TWO: [{"week": MONDAY, "hours": 3}]},
        "practices": [
            {"group": "G-001", "kind": "training", "title": "Учебная мастерская", "place": "Центр практики",
             "starts_on": TUESDAY, "ends_on": "2026-09-02", "hours_per_day": 4},
            {"group": "G-002", "kind": "industrial", "title": "Практика на предприятии", "place": "Учебное предприятие",
             "starts_on": SECOND, "ends_on": "2026-09-13", "hours_per_day": 6},
        ],
    }


def appointment(day, slot="S-01", room="R-001"):
    return {"date": day, "slot": slot, "room": room}


def retake(day, slot="S-01", room="R-001", teacher="T-001", workload=GROUP_TWO):
    return Retake.model_validate({"workload": workload, "date": day, "slot": slot,
                                  "room": room, "teacher": teacher, "hours": 1})


def assigned_rows():
    return [
        (MISSED, appointment(MONDAY)), (f"{GROUP_ONE}#002", appointment(FRIDAY)),
        (f"{GROUP_ONE}#003", appointment("2026-09-08")),
        (f"{GROUP_TWO}#001", appointment(MONDAY, "S-02", "R-002")),
        (f"{GROUP_TWO}#002", appointment(TUESDAY, "S-02", "R-002")),
        (f"{GROUP_TWO}#003", appointment("2026-09-03", "S-02", "R-002")),
    ]


class OperationsDomainTests(unittest.TestCase):
    def test_partial_weeks_keep_available_dates_and_full_practice_days_are_blocked(self):
        batch, raw = fixture()
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, *TERM)
        self.assertEqual(placement_options(batch, *TERM, lessons, MISSED, rules=rules,
                                           day=date.fromisoformat(TUESDAY)), [])
        self.assertTrue(placement_options(batch, *TERM, lessons, MISSED, rules=rules,
                                          day=date.fromisoformat(FRIDAY)))
        periods = practice_calendar(batch, *TERM, rules)
        self.assertEqual([row["date"] for row in periods if row["kind"] == "training"], [TUESDAY, "2026-09-02"])
        self.assertEqual(len([row for row in periods if row["kind"] == "industrial"]), 5)
        self.assertEqual(sum(row["hours"] for row in periods), 38)
        result, diagnostics = generate_lessons(batch, *TERM, lessons, rules=rules, time_limit=4)
        allowed = {MONDAY, "2026-09-03", FRIDAY}
        self.assertTrue(all(row["date"] for row in result), diagnostics)
        self.assertTrue(all(row["date"] in allowed for row in result
                            if row["group"] == "G-001" and row["teaching_week"] == MONDAY))
        self.assertTrue(all(row["teaching_week"] == MONDAY for row in result if row["group"] == "G-002"))
        self.assertFalse([issue for issue in schedule_issues(batch, *TERM, result, rules=rules, publication=True)
                          if issue["severity"] == "error"])

    def test_practice_affects_its_subgroup_and_honors_holidays(self):
        batch, raw = fixture()
        raw["practices"][0]["subgroup"] = "1"
        holiday = CalendarException(exception_code="DAY-OFF", academic_year=YEAR, exception_type="holiday",
                                    exception_date=date(2026, 9, 2))
        batch = batch.model_copy(update={"calendar_exceptions": (holiday,)})
        rules = ScheduleRules.model_validate(raw)
        self.assertTrue(all(row["date"] != "2026-09-02" for row in practice_calendar(batch, *TERM, rules)))
        for subgroup, enabled in ((None, False), ("1", False), ("2", True)):
            with self.subTest(subgroup=subgroup):
                workload = batch.workloads[0].model_copy(update={"subgroup": subgroup})
                scenario = batch.model_copy(update={"workloads": (workload, batch.workloads[1])})
                lessons = initial_lessons(scenario, *TERM)
                self.assertEqual(bool(placement_options(scenario, *TERM, lessons, MISSED, rules=rules,
                                                        day=date.fromisoformat(TUESDAY))), enabled)

    def test_excursion_releases_room_and_teacher_but_occupies_group(self):
        batch, raw = fixture()
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, *TERM)
        lessons = edit_lessons(batch, *TERM, lessons, MISSED, appointment(MONDAY), rules=rules)
        cancelled = edit_lessons(batch, *TERM, lessons, MISSED, {
            "cancelled": True, "reason": "Выезд", "excursion": {"title": "Музей", "place": None},
        }, rules=rules)
        # Another group can reserve the exact original resources.
        result = change_retake(batch, *TERM, cancelled, (), "event", retake(MONDAY), rules=rules)
        self.assertEqual(result[0]["room"], "R-001")
        with self.assertRaises(TimetableError) as error:
            change_retake(batch, *TERM, cancelled, (), "own", retake(MONDAY, workload=GROUP_ONE), rules=rules)
        self.assertIn("group_double_booking", {entry["code"] for entry in error.exception.issues})

    def test_makeup_can_cross_weeks_and_cycle_while_preserving_original_date(self):
        batch, raw = fixture()
        cycle = AcademicCycle(cycle_code="ODD", academic_year=YEAR, cycle_name="Числитель",
                              cycle_length_weeks=2, anchor_date=date.fromisoformat(MONDAY))
        workload = batch.workloads[0].model_copy(update={"cycle_code": "ODD", "cycle_week_numbers": (1,)})
        batch = batch.model_copy(update={"academic_cycles": (cycle,), "workloads": (workload, batch.workloads[1])})
        raw["weekly"][GROUP_ONE] = [{"week": MONDAY, "hours": 3}]
        rules = ScheduleRules.model_validate(raw)
        initial = edit_lessons(batch, *TERM, initial_lessons(batch, *TERM), MISSED, appointment(MONDAY, "S-02"), rules=rules)
        cancelled = edit_lessons(batch, *TERM, initial, MISSED, {"cancelled": True, "reason": "Отмена"}, rules=rules)
        with self.assertRaises(TimetableError):
            edit_lessons(batch, *TERM, cancelled, MISSED, appointment(MAKEUP) | {"cancelled": False}, rules=rules)
        with self.assertRaises(TimetableError) as error:
            edit_lessons(batch, *TERM, cancelled, MISSED, appointment(MONDAY) | {"cancelled": False},
                         rules=rules, makeup=True)
        self.assertEqual(error.exception.issues[0]["code"], "makeup_before_cancelled")
        self.assertTrue(placement_options(batch, *TERM, cancelled, MISSED, day=date.fromisoformat(MAKEUP),
                                          rules=rules, makeup=True))
        moved = edit_lessons(batch, *TERM, cancelled, MISSED, appointment(MAKEUP) | {"cancelled": False},
                             rules=rules, makeup=True)
        row = next(item for item in moved if item["id"] == MISSED)
        self.assertEqual((row["date"], row["planned_week"], row["teaching_week"]), (MAKEUP, MONDAY, SECOND))
        self.assertEqual([item["date"] for item in row["cancellations"]], [MONDAY])
        self.assertEqual(sum(item["hours"] for item in moved if item["date"] and not item["cancelled"]), 1)

    def test_a_second_cancellation_preserves_history_without_duplicate_hours(self):
        batch, raw = fixture()
        rules = ScheduleRules.model_validate(raw)
        lessons = edit_lessons(batch, *TERM, initial_lessons(batch, *TERM), MISSED, appointment(MONDAY), rules=rules)
        for day in (MAKEUP, "2026-09-10"):
            lessons = edit_lessons(batch, *TERM, lessons, MISSED, {"cancelled": True, "reason": "Отмена"}, rules=rules)
            lessons = edit_lessons(batch, *TERM, lessons, MISSED, appointment(day) | {"cancelled": False},
                                   rules=rules, makeup=True)
        row = next(item for item in lessons if item["id"] == MISSED)
        self.assertEqual([item["date"] for item in row["cancellations"]], [MONDAY, MAKEUP])
        self.assertEqual(sum(item["hours"] for item in lessons if item["date"] and not item["cancelled"]), 1)

    def test_retake_can_use_exam_period_and_blocks_regular_generation(self):
        batch, raw = fixture()
        exam = CalendarPeriod(period_code="EXAMS", academic_year=YEAR, period_name="Сессия",
                              period_type="exam_session", starts_on=date(2026, 9, 14),
                              ends_on=date(2026, 9, 18), semester=SEMESTER)
        batch = batch.model_copy(update={"calendar_periods": (*batch.calendar_periods, exam)})
        rules = ScheduleRules.model_validate(raw)
        initial = initial_lessons(batch, *TERM)
        extras = change_retake(batch, *TERM, initial, (), "exam", retake("2026-09-14"), rules=rules)
        extras = change_retake(batch, *TERM, initial, extras, "collision", retake(MONDAY), rules=rules)
        result, diagnostics = generate_lessons(batch, *TERM, initial, rules=rules, retakes=extras, time_limit=4)
        self.assertTrue(all(row["date"] for row in result), diagnostics)
        self.assertFalse(any(row["date"] == MONDAY and row["slot"] == "S-01" and
                             (row["teacher"] == "T-001" or row["room"] == "R-001" or row["group"] == "G-002")
                             for row in result))
        self.assertFalse([i for i in schedule_issues(batch, *TERM, result, rules=rules, retakes=extras) if i["severity"] == "error"])


class OperationsWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = OnlineStore(Path(temp.name) / "operations.sqlite3")
        self.store.initialize()
        batch, self.rules = fixture()
        self.store.activate_import(batch, source_name="Тестовый набор", source_sha256="b" * 64)
        self.store.create_user("test-admin", "test-password-123", ROLES, bootstrap=True)
        self.client = TestClient(create_online_app(self.store, ORIGIN), base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.addCleanup(self.client.close)
        self.client.post("/api/online/login", json={"username": "test-admin", "password": "test-password-123"})
        self.draft = self.client.post("/api/online/drafts", json={"year": YEAR, "semester": SEMESTER,
                                                                "title": "Практики и отработки"}).json()

    def patch_lesson(self, identity, changes, **args):
        path = f"/api/online/drafts/{self.draft['id']}/lessons/{quote(identity, safe='')}"
        return self.client.patch(path, json={"revision": self.draft["revision"], "changes": changes, **args})

    def accept(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        self.draft = response.json()

    def rules_at(self, rules):
        return self.client.patch(f"/api/online/drafts/{self.draft['id']}/rules",
                                 json={"revision": self.draft["revision"], "rules": rules})

    def publish(self):
        response = self.client.post(f"/api/online/drafts/{self.draft['id']}/publish",
                                    json={"revision": self.draft["revision"]})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def amend(self, identity):
        self.accept(self.client.post(f"/api/online/publications/{identity}/amend"), 201)

    def report(self):
        return self.client.get(f"/api/online/drafts/{self.draft['id']}/review").json()

    def public(self, identity):
        return self.client.get(f"/api/online/public/{identity}").json()

    def test_excursion_to_makeup_across_publications_counts_hours_once(self):
        self.accept(self.rules_at(self.rules))
        for identity, changes in assigned_rows():
            self.accept(self.patch_lesson(identity, changes))
        base = self.publish()
        original = self.public(base)
        self.amend(base)
        self.accept(self.patch_lesson(MISSED, {"cancelled": True, "excursion": {
            "title": "Музей техники", "place": "Учебный музей",
        }}, reason="Внутренняя причина"))
        retakes = f"/api/online/drafts/{self.draft['id']}/retakes"
        proposed = self.client.get(retakes + "/options", params={
            "workload": GROUP_TWO, "date": MONDAY, "teacher": "T-001", "room": "R-001",
        }).json()["options"]
        self.assertIn("S-01", {row["slot"] for row in proposed})
        self.accept(self.client.post(retakes, json={"revision": self.draft["revision"],
                                                    "retake": retake(MONDAY).model_dump(mode="json")}), 201)
        duplicate = self.client.post(retakes, json={"revision": self.draft["revision"],
                                                     "retake": retake(MONDAY).model_dump(mode="json")})
        self.assertEqual(duplicate.status_code, 422)
        report = self.report()
        self.assertEqual((report["scheduled_hours"], report["pending_makeup_hours"], report["retake_hours"]), (5, 1, 1))
        excursion_version = self.publish()
        self.assertFalse(next(row for row in original["lessons"] if row["id"] == MISSED)["cancelled"])
        self.amend(excursion_version)
        self.accept(self.patch_lesson(MISSED, appointment(MAKEUP, "S-02") | {"cancelled": False},
                                      reason="Отработка", makeup=True))
        report = self.report()
        self.assertEqual((report["scheduled_hours"], report["pending_makeup_hours"],
                          report["makeup_hours"], report["retake_hours"], report["practice_hours"]), (6, 0, 1, 1, 38))
        self.assertEqual(next(row["scheduled"] for row in report["weekly"]["workloads"]
                              if row["workload"] == GROUP_ONE and row["week"] == SECOND), 2)
        final_id = self.publish()
        public = self.public(final_id)
        active = next(row for row in public["lessons"] if row["id"] == MISSED)
        marker = next(row for row in public["lessons"] if row["id"].startswith(MISSED + "@cancelled-"))
        self.assertEqual(active["makeup_date"], MONDAY)
        self.assertEqual(active["date"], MAKEUP)
        self.assertTrue(marker["cancelled"])
        self.assertEqual(marker["hours"], 0)
        self.assertEqual(marker["excursion"]["title"], "Музей техники")
        self.assertNotIn("Внутренняя причина", str(public))
        self.assertEqual(self.public(base), original)
        workbook = load_workbook(BytesIO(self.client.get(f"/api/online/public/{final_id}/export.xlsx").content),
                                 read_only=True)
        self.addCleanup(workbook.close)
        timetable = list(workbook["Расписание"].values)[2:]
        schema = list(workbook["Расписание"].values)[1]
        status = schema.index("Статус")
        self.assertEqual(sum(row[7] for row in timetable if row[status] != "Пересдача"), 6)
        self.assertEqual(sum(row[7] for row in timetable if row[status] == "Пересдача"), 1)
        self.assertEqual(sum(row[-1] for row in list(workbook["Практика"].values)[1:]), 38)

    def test_practice_only_and_retake_only_amendments_are_publishable(self):
        self.accept(self.rules_at(self.rules))
        for identity, changes in assigned_rows():
            self.accept(self.patch_lesson(identity, changes))
        base = self.publish()
        self.amend(base)
        practices = [*self.rules["practices"], {"group": "G-002", "kind": "training", "title": "Итоговый выезд",
                                              "starts_on": FRIDAY, "ends_on": FRIDAY}]
        self.accept(self.rules_at(self.rules | {"practices": practices}))
        self.assertTrue(self.report()["practice_changes"])
        only_practice = self.publish()
        self.amend(only_practice)
        retakes = f"/api/online/drafts/{self.draft['id']}/retakes"
        self.accept(self.client.post(retakes, json={"revision": self.draft["revision"],
                                                    "retake": retake(MONDAY, "S-04").model_dump(mode="json")}), 201)
        item_id = self.draft["retakes"][0]["id"]
        self.accept(self.client.patch(f"{retakes}/{item_id}", json={"revision": self.draft["revision"],
                                                                     "retake": retake(MONDAY, "S-05").model_dump(mode="json")}))
        self.assertEqual(self.draft["retakes"][0]["slot"], "S-05")
        self.assertTrue(self.report()["retake_changes"])
        only_retake = self.publish()
        self.amend(only_retake)
        retakes = f"/api/online/drafts/{self.draft['id']}/retakes"
        self.accept(self.client.request("DELETE", f"{retakes}/{item_id}", json={"revision": self.draft["revision"]}))
        removed = self.publish()
        self.assertFalse(any(row["kind"] == "retake" for row in self.public(removed)["lessons"]))


if __name__ == "__main__":
    unittest.main()
