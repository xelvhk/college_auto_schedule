from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from rasp.domain.models import ImportBatch, WeeklyEventCount
from rasp.imports.excel import read_import_workbook
from rasp.solver import (
    DiagnosticSeverity,
    ScheduleAssignment,
    build_solver_problem,
    find_assignment_conflicts,
    measure_schedule_quality,
)


FIXTURES = Path(__file__).parent / "fixtures"


class SolverProblemTests(unittest.TestCase):
    def setUp(self) -> None:
        self.batch = read_import_workbook(FIXTURES / "valid-import.xlsx")

    def test_canonical_workload_expands_into_deterministic_lesson_demands(self) -> None:
        first = build_solver_problem(self.batch)
        second = build_solver_problem(self.batch)

        self.assertEqual(first, second)
        self.assertTrue(first.is_ready)
        self.assertEqual(len(first.demands), 36)
        self.assertEqual(first.demands[0].demand_code, "W-001#001")
        self.assertEqual(first.demands[-1].demand_code, "W-001#036")
        self.assertEqual(
            first.demands[0].eligible_week_starts,
            (
                date(2026, 8, 31),
                date(2026, 9, 14),
                date(2026, 9, 28),
                date(2026, 10, 12),
                date(2026, 10, 26),
                date(2026, 11, 9),
                date(2026, 11, 23),
                date(2026, 12, 7),
                date(2026, 12, 21),
            ),
        )

    def test_workload_without_eligible_teaching_week_is_blocking(self) -> None:
        batch = ImportBatch(
            **(
                self.batch.model_dump()
                | {
                    "calendar_periods": tuple(
                        period.model_copy(update={"semester": 2})
                        for period in self.batch.calendar_periods
                    )
                }
            )
        )

        problem = build_solver_problem(batch)

        self.assertFalse(problem.is_ready)
        self.assertEqual(len(problem.demands), 36)
        self.assertEqual(problem.demands[0].eligible_week_starts, ())
        self.assertIn(
            "no_eligible_teaching_weeks",
            {diagnostic.code for diagnostic in problem.diagnostics},
        )

    def test_oversized_problem_is_rejected_before_demands_are_materialized(self) -> None:
        workload = self.batch.workloads[0].model_copy(
            update={"total_academic_hours": 6, "event_duration_hours": 2}
        )
        batch = self.batch.model_copy(update={"workloads": (workload,)})

        with patch("rasp.solver.preparation.MAX_LESSON_DEMANDS", 2):
            problem = build_solver_problem(batch)

        self.assertFalse(problem.is_ready)
        self.assertEqual(problem.source_workload_count, 1)
        self.assertEqual(problem.demands, ())
        self.assertIn(
            "lesson_demand_limit_exceeded",
            {diagnostic.code for diagnostic in problem.diagnostics},
        )

    def test_large_problem_defers_semester_placement_domains(self) -> None:
        with patch("rasp.solver.preparation.TWO_STAGE_DEMAND_THRESHOLD", 35):
            problem = build_solver_problem(self.batch)

        self.assertEqual(len(problem.demands), 36)
        self.assertEqual(problem.placement_domains, ())
        self.assertTrue(problem.is_ready)
        self.assertIn(
            "two_stage_solver_required",
            {item.code for item in problem.diagnostics},
        )

    def test_explicit_weekly_event_counts_preserve_exact_weeks(self) -> None:
        workload = self.batch.workloads[0].model_copy(
            update={
                "total_academic_hours": 6,
                "event_duration_hours": 2,
                "weekly_event_counts": (
                    WeeklyEventCount(
                        teaching_week_number=1,
                        event_count=1,
                    ),
                    WeeklyEventCount(
                        teaching_week_number=2,
                        event_count=2,
                    ),
                ),
            }
        )
        batch = self.batch.model_copy(update={"workloads": (workload,)})

        problem = build_solver_problem(batch, defer_placement_domains=True)

        self.assertTrue(problem.is_ready)
        self.assertEqual(len(problem.demands), 3)
        self.assertEqual(
            [item.duration_academic_hours for item in problem.demands],
            [2, 2, 2],
        )
        self.assertEqual(
            [item.eligible_week_starts for item in problem.demands],
            [
                (date(2026, 8, 31),),
                (date(2026, 9, 7),),
                (date(2026, 9, 7),),
            ],
        )

    def test_explicit_weekly_event_counts_must_match_total_hours(self) -> None:
        with self.assertRaisesRegex(ValidationError, "weekly event count hours"):
            type(self.batch.workloads[0]).model_validate(
                self.batch.workloads[0].model_dump()
                | {
                    "total_academic_hours": 6,
                    "weekly_event_counts": (
                        WeeklyEventCount(
                            teaching_week_number=1,
                            event_count=1,
                        ),
                    ),
                },
            )


class AssignmentConflictTests(unittest.TestCase):
    def assignment(self, demand_code: str, **changes: object) -> ScheduleAssignment:
        values: dict[str, object] = {
            "demand_code": demand_code,
            "teacher_code": "T-001",
            "group_code": "ИС-101",
            "room_code": "R-101",
            "lesson_date": "2026-09-01",
            "slot_code": "S1-01",
            "occupied_slot_codes": ("S1-01",),
        }
        if "slot_code" in changes and "occupied_slot_codes" not in changes:
            changes["occupied_slot_codes"] = (changes["slot_code"],)
        values.update(changes)
        return ScheduleAssignment(**values)

    def test_same_slot_reports_each_double_booked_resource(self) -> None:
        conflicts = find_assignment_conflicts(
            (self.assignment("W-001#001"), self.assignment("W-002#001"))
        )

        self.assertEqual(
            [conflict.code for conflict in conflicts],
            ["group_double_booking", "room_double_booking", "teacher_double_booking"],
        )
        self.assertTrue(
            all(conflict.severity is DiagnosticSeverity.ERROR for conflict in conflicts)
        )
        self.assertTrue(
            all(
                conflict.demand_codes == ("W-001#001", "W-002#001")
                for conflict in conflicts
            )
        )

    def test_different_date_or_slot_does_not_conflict(self) -> None:
        conflicts = find_assignment_conflicts(
            (
                self.assignment("W-001#001"),
                self.assignment("W-002#001", slot_code="S1-02"),
                self.assignment("W-003#001", lesson_date="2026-09-02"),
            )
        )

        self.assertEqual(conflicts, ())

    def test_later_occupied_slot_is_checked_for_conflicts(self) -> None:
        conflicts = find_assignment_conflicts(
            (
                self.assignment(
                    "W-001#001",
                    occupied_slot_codes=("S1-01", "S1-02"),
                ),
                self.assignment(
                    "W-002#001",
                    slot_code="S1-02",
                    occupied_slot_codes=("S1-02",),
                    room_code="R-102",
                    teacher_code="T-002",
                ),
            )
        )

        self.assertEqual([item.code for item in conflicts], ["group_double_booking"])

    def test_remote_lessons_do_not_double_book_a_physical_room(self) -> None:
        conflicts = find_assignment_conflicts(
            (
                self.assignment("W-001#001", is_remote=True),
                self.assignment(
                    "W-002#001",
                    is_remote=True,
                    group_code="ИС-102",
                    teacher_code="T-002",
                ),
            )
        )

        self.assertEqual(conflicts, ())

    def test_stream_conflicts_with_each_participant_group(self) -> None:
        conflicts = find_assignment_conflicts(
            (
                self.assignment(
                    "W-001#001",
                    group_code="ИС-101",
                    participant_group_codes=("ИС-101", "ИС-102"),
                ),
                self.assignment(
                    "W-002#001",
                    group_code="ИС-102",
                    teacher_code="T-002",
                    room_code="R-102",
                ),
            )
        )

        self.assertEqual([item.code for item in conflicts], ["group_double_booking"])
        self.assertEqual(conflicts[0].object_code, "ИС-102")

    def test_quality_counts_group_and_teacher_gaps_including_streams(self) -> None:
        assignments = (
            self.assignment(
                "W-001#001",
                group_code="G-001",
                participant_group_codes=("G-001", "G-002"),
                slot_code="S-01",
                occupied_slot_codes=("S-01",),
            ),
            self.assignment(
                "W-002#001",
                group_code="G-002",
                teacher_code="T-002",
                room_code="R-002",
                slot_code="S-03",
                occupied_slot_codes=("S-03",),
            ),
            self.assignment(
                "W-003#001",
                group_code="G-003",
                teacher_code="T-001",
                room_code="R-003",
                slot_code="S-04",
                occupied_slot_codes=("S-04",),
            ),
        )

        quality = measure_schedule_quality(assignments)

        self.assertEqual(quality.group_gap_count, 1)
        self.assertEqual(quality.teacher_gap_count, 2)
        self.assertEqual(quality.total_gap_count, 3)


if __name__ == "__main__":
    unittest.main()
