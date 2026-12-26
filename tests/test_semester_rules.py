from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from rasp.application.timetable import (
    TimetableError, apply_rules, edit_lessons, generate_lessons, initial_lessons,
    placement_options, schedule_catalog, schedule_issues, suggest_weekly_hours, weekly_report,
)
from rasp.application.timetable_rules import ScheduleRules
from rasp.domain.models import CalendarException, LessonType
from rasp.benchmarks.synthetic import SyntheticCollegeScale, build_synthetic_college
from rasp.online import run_next_job
from rasp.storage.online import OnlineStore, ROLES
from rasp.web.online import create_online_app

YEAR, SEMESTER = "2026/2027", 1
MONDAY, NEXT = "2026-08-31", "2026-09-07"

def fixture():
    scale = SyntheticCollegeScale(group_count=2, teacher_count=5, room_count=3,
                                  disciplines_per_group=2, events_per_workload=2,
                                  students_per_group=12, teaching_week_count=2)
    batch = build_synthetic_college(scale)
    first, second, third, fourth = batch.workloads
    first = first.model_copy(update={"subgroup": "1"})
    second = second.model_copy(update={"subgroup": "2"})
    third = third.model_copy(update={"teacher_code": first.teacher_code, "subgroup": "1"})
    fourth = fourth.model_copy(update={"lesson_type": LessonType.EXAM})
    disciplines = batch.disciplines
    exam = disciplines[1].model_copy(update={"lesson_type": LessonType.EXAM})
    # The second group's curriculum uses the exam form for its second subject.
    g1, g2 = batch.groups
    curriculum = batch.curricula[0].model_copy(update={"curriculum_code": "CURR-EXAM"})
    g2 = g2.model_copy(update={"curriculum_code": "CURR-EXAM"})
    other = tuple(row.model_copy(update={"curriculum_code": "CURR-EXAM"}) for row in (disciplines[0], exam))
    batch = batch.model_copy(update={"workloads": (first, second, third, fourth), "groups": (g1, g2),
                                    "curricula": (*batch.curricula, curriculum),
                                    "disciplines": (*disciplines, *other)})
    rules = {
        "weekly": {row.workload_row_code: [{"week": MONDAY, "hours": 1}, {"week": NEXT, "hours": 1}]
                   for row in batch.workloads},
        "in_person": [{"workloads": [first.workload_row_code, second.workload_row_code]}],
        "remote": [{"workloads": [first.workload_row_code, third.workload_row_code], "percent": 50}],
        "daily": [{"course": 1, "program_base": "9", "min_pairs": 0.5, "max_pairs": 1}],
        "assessments": [{"workload": fourth.workload_row_code, "committee": ["T-005"]}],
    }
    return type(batch).model_validate(batch.model_dump()), rules

class SemesterRuleTests(unittest.TestCase):
    def test_test_semester_combines_four_rules(self):
        batch, raw = fixture()
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        planned, diagnostics = generate_lessons(batch, YEAR, SEMESTER, lessons, rules=rules, time_limit=4)
        self.assertEqual(len([r for r in planned if r["date"]]), 8, diagnostics)
        self.assertFalse([i for i in schedule_issues(batch, YEAR, SEMESTER, planned, rules=rules) if i["severity"]=="error"])
        for code in raw["weekly"]:
            self.assertEqual({r["teaching_week"] for r in planned if r["workload_code"] == code}, {MONDAY, NEXT})
        remote = [r for r in planned if r.get("mode") == "remote"]
        self.assertEqual(len(remote), 2)
        self.assertEqual(len({(r["date"], r["slot"], r["teacher"]) for r in remote}), 1)
        self.assertTrue(all(r["room"] is None for r in remote))
        live = [r for r in planned if r.get("link_type") == "in_person"]
        self.assertEqual(len(live), 2)
        self.assertEqual(len({(r["date"], r["slot"]) for r in live}), 1)
        self.assertEqual(len({r["room"] for r in live}), 2)
        for exam in (row for row in planned if row["kind"] == "exam"):
            self.assertNotEqual(exam["room"], exam["room2"])
            self.assertEqual(exam["committee"], ["T-005"])

    def test_wrong_week_omitted_from_options(self):
        batch, raw = fixture()
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        options = placement_options(batch, YEAR, SEMESTER, lessons, lessons[0]["id"],
                                    rules=rules, day=date(2026, 9, 8))
        self.assertEqual(options, [])
        with self.assertRaises(TimetableError) as error:
            edit_lessons(batch, YEAR, SEMESTER, lessons, lessons[0]["id"],
                         {"date": "2026-09-08", "slot": "S-01", "room": None}, rules=rules)
        self.assertEqual(error.exception.issues[0]["code"], "weekly_plan_mismatch")

    def test_graph_suggestion_and_total_validation(self):
        batch, raw = fixture()
        code = batch.workloads[0].workload_row_code
        self.assertEqual(suggest_weekly_hours(batch, YEAR, SEMESTER, code),
                         [{"week": MONDAY, "hours": 1}, {"week": NEXT, "hours": 1}])
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        raw["weekly"][code] = [{"week": MONDAY, "hours": 1}]
        with self.assertRaisesRegex(TimetableError, "сумма часов по неделям"):
            apply_rules(batch, YEAR, SEMESTER, lessons, ScheduleRules.model_validate(raw))

    def test_remote_count_cannot_exceed_common_week_layers(self):
        batch, raw = fixture()
        raw["weekly"][batch.workloads[2].workload_row_code] = [{"week": NEXT, "hours": 2}]
        raw["remote"][0] = {"workloads": raw["remote"][0]["workloads"], "meetings": 2}
        with self.assertRaisesRegex(TimetableError, "только 1 совпадающих"):
            apply_rules(batch, YEAR, SEMESTER, initial_lessons(batch, YEAR, SEMESTER),
                        ScheduleRules.model_validate(raw))

    def test_in_person_move_preserves_both_participants(self):
        batch, raw = fixture()
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        target_id = lessons[1]["id"]
        options = placement_options(batch, YEAR, SEMESTER, lessons, target_id,
                                    rules=rules, day=date(2026, 9, 8))
        chosen = {key: value for key, value in options[0].items() if key != "linked"}
        self.assertEqual(len(options[0]["linked"]), 1)
        result = edit_lessons(batch, YEAR, SEMESTER, lessons, target_id, chosen | {"pinned": True}, rules=rules)
        placed = [row for row in result if row["date"]]
        self.assertEqual(len(placed), 2)
        self.assertTrue(all(row["pinned"] for row in placed))
        self.assertEqual({row["teacher"] for row in placed}, {"T-001", "T-002"})
        self.assertEqual(len({row["room"] for row in placed}), 2)

    def test_daily_override_requires_reason_and_automatic_schedule_respects_slot_budget(self):
        batch, _ = fixture()
        rules = ScheduleRules.model_validate({"daily": [
            {"course": 1, "program_base": "9", "min_pairs": 0.5, "max_pairs": 0.5},
        ]})
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        first, second = lessons[:2]
        day = "2026-08-31"
        first_place = {"date": day, "slot": "S-01", "room": "R-001"}
        second_place = {"date": day, "slot": "S-02", "room": "R-001"}
        edited = edit_lessons(batch, YEAR, SEMESTER, lessons, first["id"], first_place | {"pinned": True}, rules=rules)
        with self.assertRaises(TimetableError) as error:
            edit_lessons(batch, YEAR, SEMESTER, edited, second["id"], second_place, rules=rules)
        self.assertEqual(error.exception.issues[0]["code"], "group_day_limit")
        with self.assertRaisesRegex(TimetableError, "причину"):
            edit_lessons(batch, YEAR, SEMESTER, edited, second["id"], second_place,
                         rules=rules, allow_daily_overload=True)
        allowed = edit_lessons(batch, YEAR, SEMESTER, edited, second["id"], second_place |
                               {"reason": "Согласовано учебной частью", "pinned": True},
                               rules=rules, allow_daily_overload=True)
        warnings = [i for i in schedule_issues(batch, YEAR, SEMESTER, allowed, rules=rules)
                    if i["code"] == "group_day_limit"]
        self.assertEqual([i["severity"] for i in warnings], ["warning"])
        result, diagnostics = generate_lessons(batch, YEAR, SEMESTER, allowed, rules=rules, time_limit=4)
        self.assertTrue(all(row["date"] for row in result), diagnostics)
        self.assertEqual(result[:2], allowed[:2])
        self.assertFalse([i for i in schedule_issues(batch, YEAR, SEMESTER, result, rules=rules)
                          if i["severity"] == "error"])

    def test_both_assessment_rooms_and_commission_are_busy(self):
        batch, raw = fixture()
        raw["assessments"][0]["committee"] = ["T-002"]
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        exam = next(row for row in lessons if row["kind"] == "exam")
        other_room = lessons[0]
        committee_member = lessons[2]
        date_slot = {"date": MONDAY, "slot": "S-01"}
        placed = edit_lessons(batch, YEAR, SEMESTER, lessons, exam["id"],
                              date_slot | {"room": "R-001", "room2": "R-002"}, rules=rules)
        cases = [(other_room, {"room": "R-002"}, "room_double_booking"),
                 (committee_member, {"room": "R-003"}, "teacher_double_booking"),
                 (exam, {"room": "R-001", "room2": "R-001"}, "assessment_placement_invalid")]
        # Keep the second case independent of the configured subgroup links.
        neutral = ScheduleRules.model_validate({"assessments": raw["assessments"]})
        for row, rooms, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(TimetableError) as error:
                    edit_lessons(batch, YEAR, SEMESTER, placed, row["id"], date_slot | rooms,
                                 rules=neutral)
                self.assertIn(code, {item["code"] for item in error.exception.issues})

    def test_transferred_day_counts_for_its_original_teaching_week(self):
        batch, _ = fixture()
        code = batch.workloads[0].workload_row_code
        transfer = CalendarException(exception_code="MOVE", academic_year=YEAR, exception_type="transferred_day",
                                     exception_date=date(2026, 8, 31), transferred_to=date(2026, 9, 7))
        batch = batch.model_copy(update={"calendar_exceptions": (transfer,)})
        rules = ScheduleRules.model_validate({"weekly": {code: [{"week": MONDAY, "hours": 2}]}})
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        first = lessons[0]
        picks = placement_options(batch, YEAR, SEMESTER, lessons, first["id"],
                                  rules=rules, day=date(2026, 9, 7))
        self.assertTrue(picks)
        placed = edit_lessons(batch, YEAR, SEMESTER, lessons, first["id"], picks[0], rules=rules)[0]
        self.assertEqual(placed["date"], NEXT)
        self.assertEqual(placed["teaching_week"], MONDAY)

    def test_physical_education_can_add_one_pair_to_daily_maximum(self):
        batch, _ = fixture()
        row = batch.workloads[0]
        raw = {"physical_education_subjects": [row.discipline_code],
               "daily": [{"course": 1, "program_base": "9", "max_pairs": 0.5, "physical_education_extra": True}]}
        rules = ScheduleRules.model_validate(raw)
        lessons = initial_lessons(batch, YEAR, SEMESTER)
        first, second = lessons[:2]
        placed = edit_lessons(batch, YEAR, SEMESTER, lessons, first["id"],
                              {"date": MONDAY, "slot": "S-01", "room": "R-001"}, rules=rules)
        placed = edit_lessons(batch, YEAR, SEMESTER, placed, second["id"],
                              {"date": MONDAY, "slot": "S-02", "room": "R-001"}, rules=rules)
        self.assertEqual([row["date"] for row in placed[:2]], [MONDAY, MONDAY])
        self.assertFalse(any(item["code"] == "group_day_limit"
                             for item in schedule_issues(batch, YEAR, SEMESTER, placed, rules=rules)))

    def test_api_round_trip_preserves_rules_and_publishes_both_rooms(self):
        batch, rules = fixture()
        with TemporaryDirectory() as temp:
            store = OnlineStore(Path(temp) / "rules.sqlite3")
            store.initialize()
            store.activate_import(batch, source_name="synthetic", source_sha256="b" * 64)
            password = "temporary-test-password"
            store.create_user("test-admin", password, ROLES, bootstrap=True)
            origin = "http://testserver"
            api = "/api/online"
            with TestClient(create_online_app(store, origin), base_url=origin, headers={"Origin": origin}) as client:
                self.assertEqual(client.post(f"{api}/login",
                                             json={"username": "test-admin", "password": password}).status_code, 200)
                draft = client.post(f"{api}/drafts", json={"year": YEAR, "semester": SEMESTER,
                                                          "title": "Проверка правил"}).json()
                path = f"{api}/drafts/{draft['id']}"
                suggested = client.get(f"{path}/week-suggestion",
                                       params={"workload": batch.workloads[0].workload_row_code})
                self.assertEqual(suggested.status_code, 200, suggested.text)
                rule_response = client.patch(f"{path}/rules", json={"revision": draft["revision"], "rules": rules})
                self.assertEqual(rule_response.status_code, 200, rule_response.text)
                configured = rule_response.json()
                self.assertEqual(client.patch(f"{path}/rules", json={
                    "revision": draft["revision"], "rules": rules,
                }).status_code, 409)
                self.assertEqual(client.post(f"{path}/generate", json={"revision": configured["revision"]}).status_code, 202)
                self.assertTrue(run_next_job(store))
                job = client.get(f"{api}/jobs").json()["jobs"][0]
                self.assertEqual(job["state"], "succeeded", job)
                generated_path = f"{api}/drafts/{job['result_id']}"
                result = client.get(generated_path).json()
                self.assertEqual(result["rules"], configured["rules"])
                review = client.get(f"{generated_path}/review").json()
                self.assertEqual(review["scheduled_hours"], 8)
                self.assertEqual(len(review["weekly"]["workloads"]), 8)
                self.assertEqual(review["weekly"], weekly_report(result["lessons"], schedule_catalog(batch, YEAR, SEMESTER)))
                g1_first = next(item for item in review["weekly"]["groups"]
                                if item["group"] == "G-001" and item["week"] == MONDAY)
                self.assertEqual(g1_first["planned"], 1.0)
                self.assertEqual(g1_first["scheduled"], 1.0)
                response = client.post(f"{generated_path}/publish", json={"revision": result["revision"]})
                self.assertEqual(response.status_code, 201, response.text)
                public_path = f"{api}/public/{response.json()['id']}"
                client.post(f"{api}/logout")
                public = client.get(public_path).json()
                self.assertNotIn("rules", public)
                self.assertEqual(sum(row["mode"] == "remote" for row in public["lessons"]), 2)
                exam = next(row for row in public["lessons"] if row["kind"] == "exam")
                self.assertIn(exam["room2"], public["catalog"]["rooms"])
                self.assertEqual(exam["committee"], ["T-005"])
                book = load_workbook(BytesIO(client.get(f"{public_path}/export.xlsx").content), read_only=True)
                self.addCleanup(book.close)
                records = list(book.active.iter_rows(min_row=2, values_only=True))
                second_room = records[0].index("Вторая аудитория")
                self.assertEqual(sum(bool(row[second_room]) for row in records[1:]), 2)

if __name__ == "__main__":
    unittest.main()
