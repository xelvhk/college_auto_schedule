from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from rasp.domain.models import WeeklyEventCount
from rasp.imports.excel import read_import_workbook
from rasp.solver import (
    CpSatScheduleSolver,
    DiagnosticSeverity,
    LessonDemand,
    PlacementOption,
    SolverMode,
    SolverOptions,
    SolverProblem,
    SolverStatus,
    TwoStageScheduleSolver,
    WorkloadPlacementDomain,
    build_solver_problem,
    estimate_solver_complexity,
    find_assignment_conflicts,
    solve_schedule_batch,
)


FIXTURES = Path(__file__).parent / "fixtures"


def demand(code: str, workload: str, teacher: str = "T-001") -> LessonDemand:
    return LessonDemand(
        demand_code=code,
        workload_row_code=workload,
        academic_year="2026/2027",
        semester=1,
        discipline_code="D-001",
        group_code="G-001",
        teacher_code=teacher,
        lesson_type="lecture",
        duration_academic_hours=2,
        eligible_week_starts=(date(2026, 8, 31),),
    )


def option(day: str, room: str = "R-001", *slots: str) -> PlacementOption:
    return PlacementOption(
        lesson_date=day,
        teaching_week_start="2026-08-31",
        slot_codes=slots or ("S-01",),
        room_code=room,
        teacher_code="T-001",
    )


class CpSatScheduleSolverTests(unittest.TestCase):
    def test_canonical_problem_produces_complete_conflict_free_schedule(self) -> None:
        batch = read_import_workbook(FIXTURES / "valid-import.xlsx")
        problem = build_solver_problem(batch)

        first = CpSatScheduleSolver().solve(problem, SolverOptions(seed=7))
        second = CpSatScheduleSolver().solve(problem, SolverOptions(seed=7))

        self.assertEqual(first.status, SolverStatus.FEASIBLE)
        self.assertEqual(len(first.assignments), 36)
        self.assertEqual(first.assignments, second.assignments)
        self.assertEqual(find_assignment_conflicts(first.assignments), ())
        self.assertTrue(all(item.occupied_slot_codes for item in first.assignments))

        domains = {
            domain.workload_row_code: set(domain.options)
            for domain in problem.placement_domains
        }
        demands = {item.demand_code: item for item in problem.demands}
        for assignment in first.assignments:
            item = demands[assignment.demand_code]
            self.assertIn(
                PlacementOption(
                    lesson_date=assignment.lesson_date,
                    teaching_week_start=next(
                        placement.teaching_week_start
                        for placement in domains[item.workload_row_code]
                        if placement.lesson_date == assignment.lesson_date
                        and placement.slot_codes == assignment.occupied_slot_codes
                        and placement.room_code == assignment.room_code
                    ),
                    slot_codes=assignment.occupied_slot_codes,
                    room_code=assignment.room_code,
                    teacher_code=assignment.teacher_code,
                    room_shareable=assignment.room_shareable,
                    room_capacity=assignment.room_capacity,
                ),
                domains[item.workload_row_code],
            )

    def test_resource_collision_makes_problem_infeasible(self) -> None:
        problem = SolverProblem(
            source_workload_count=2,
            demands=(demand("W-001#001", "W-001"), demand("W-002#001", "W-002")),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(option("2026-09-01"),),
                ),
                WorkloadPlacementDomain(
                    workload_row_code="W-002",
                    options=(option("2026-09-01"),),
                ),
            ),
        )

        result = CpSatScheduleSolver().solve(problem, SolverOptions())

        self.assertEqual(result.status, SolverStatus.INFEASIBLE)
        self.assertEqual(result.assignments, ())
        self.assertEqual(result.diagnostics[0].code, "schedule_infeasible")

    def test_second_occupied_slot_is_part_of_resource_constraints(self) -> None:
        problem = SolverProblem(
            source_workload_count=2,
            demands=(demand("W-001#001", "W-001"), demand("W-002#001", "W-002")),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(option("2026-09-01", "R-001", "S-01", "S-02"),),
                ),
                WorkloadPlacementDomain(
                    workload_row_code="W-002",
                    options=(option("2026-09-01", "R-002", "S-02"),),
                ),
            ),
        )

        result = CpSatScheduleSolver().solve(problem, SolverOptions())

        self.assertEqual(result.status, SolverStatus.INFEASIBLE)

    def test_shareable_room_uses_student_capacity_instead_of_exclusive_booking(self) -> None:
        first = demand("W-001#001", "W-001")
        second = demand("W-002#001", "W-002", teacher="T-002").model_copy(
            update={"group_code": "G-002", "required_room_capacity": 25}
        )
        first = first.model_copy(update={"required_room_capacity": 25})
        shared_option = option("2026-09-01").model_copy(
            update={"room_shareable": True, "room_capacity": 60}
        )
        problem = SolverProblem(
            source_workload_count=2,
            demands=(first, second),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(shared_option,),
                ),
                WorkloadPlacementDomain(
                    workload_row_code="W-002",
                    options=(
                        shared_option.model_copy(update={"teacher_code": "T-002"}),
                    ),
                ),
            ),
        )

        result = CpSatScheduleSolver().solve(problem, SolverOptions())

        self.assertEqual(result.status, SolverStatus.FEASIBLE)
        self.assertEqual(find_assignment_conflicts(result.assignments), ())

    def test_shareable_room_rejects_combined_capacity_overflow(self) -> None:
        first = demand("W-001#001", "W-001").model_copy(
            update={"required_room_capacity": 31}
        )
        second = demand("W-002#001", "W-002", teacher="T-002").model_copy(
            update={"group_code": "G-002", "required_room_capacity": 31}
        )
        shared_option = option("2026-09-01").model_copy(
            update={"room_shareable": True, "room_capacity": 60}
        )
        problem = SolverProblem(
            source_workload_count=2,
            demands=(first, second),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(shared_option,),
                ),
                WorkloadPlacementDomain(
                    workload_row_code="W-002",
                    options=(
                        shared_option.model_copy(update={"teacher_code": "T-002"}),
                    ),
                ),
            ),
        )

        result = CpSatScheduleSolver().solve(problem, SolverOptions())

        self.assertEqual(result.status, SolverStatus.INFEASIBLE)

    def test_remote_and_inperson_lessons_use_different_days(self) -> None:
        remote = demand("W-001#001", "W-001").model_copy(
            update={"is_remote": True}
        )
        inperson = demand("W-002#001", "W-002", teacher="T-002")
        remote_option = option("2026-09-01", "REMOTE", "S-01").model_copy(
            update={"is_remote": True}
        )
        problem = SolverProblem(
            source_workload_count=2,
            demands=(remote, inperson),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(remote_option,),
                ),
                WorkloadPlacementDomain(
                    workload_row_code="W-002",
                    options=(
                        option("2026-09-01", "R-001", "S-02").model_copy(
                            update={"teacher_code": "T-002"}
                        ),
                        option("2026-09-02", "R-001", "S-01").model_copy(
                            update={"teacher_code": "T-002"}
                        ),
                    ),
                ),
            ),
        )

        result = CpSatScheduleSolver().solve(problem, SolverOptions())

        self.assertEqual(result.status, SolverStatus.FEASIBLE)
        selected = {item.demand_code: item for item in result.assignments}
        self.assertEqual(selected["W-002#001"].lesson_date, date(2026, 9, 2))

    def test_two_stage_greedy_keeps_remote_and_inperson_days_separate(self) -> None:
        remote = demand("W-001#001", "W-001").model_copy(
            update={"is_remote": True}
        )
        inperson = demand("W-002#001", "W-002", teacher="T-002")
        placements = (
            WorkloadPlacementDomain(
                workload_row_code="W-001",
                options=(
                    option("2026-09-01", "REMOTE", "S-01").model_copy(
                        update={"is_remote": True}
                    ),
                ),
            ),
            WorkloadPlacementDomain(
                workload_row_code="W-002",
                options=(
                    option("2026-09-01", "R-001", "S-02").model_copy(
                        update={"teacher_code": "T-002"}
                    ),
                    option("2026-09-02", "R-001", "S-01").model_copy(
                        update={"teacher_code": "T-002"}
                    ),
                ),
            ),
        )

        result = TwoStageScheduleSolver._solve_week_greedily(
            (remote, inperson), placements, seed=0, attempt=0
        )

        self.assertIsNotNone(result)
        selected = {item.demand_code: item for item in result or ()}
        self.assertEqual(selected["W-002#001"].lesson_date, date(2026, 9, 2))

    def test_not_ready_and_unsupported_modes_are_not_started(self) -> None:
        not_ready = SolverProblem(
            source_workload_count=0,
            demands=(),
            diagnostics=(
                {
                    "severity": DiagnosticSeverity.ERROR,
                    "code": "source_invalid",
                    "message": "Некорректные данные",
                },
            ),
        )

        invalid_result = CpSatScheduleSolver().solve(not_ready, SolverOptions())
        mode_result = CpSatScheduleSolver().solve(
            SolverProblem(source_workload_count=0, demands=(), diagnostics=()),
            SolverOptions(mode=SolverMode.OPTIMIZE_ONLY),
        )

        self.assertEqual(invalid_result.status, SolverStatus.NOT_STARTED)
        self.assertEqual(invalid_result.diagnostics[-1].code, "solver_problem_not_ready")
        self.assertEqual(mode_result.status, SolverStatus.NOT_STARTED)
        self.assertEqual(mode_result.diagnostics[-1].code, "unsupported_solver_mode")

    def test_time_limit_is_validated_at_the_contract_boundary(self) -> None:
        for value in (0, 301):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                SolverOptions(time_limit_seconds=value)

    def test_seed_is_limited_to_the_cp_sat_integer_range(self) -> None:
        for value in (-1, 2_147_483_648):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                SolverOptions(seed=value)

    def test_search_workers_are_bounded_and_default_to_deterministic_one(self) -> None:
        self.assertEqual(SolverOptions().search_workers, 1)
        self.assertEqual(SolverOptions(search_workers=8).search_workers, 8)
        for value in (0, 17):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                SolverOptions(search_workers=value)

    def test_complexity_estimate_counts_future_boolean_variables(self) -> None:
        problem = SolverProblem(
            source_workload_count=1,
            demands=(
                demand("W-001#001", "W-001"),
                demand("W-001#002", "W-001"),
                demand("W-001#003", "W-001"),
            ),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(
                        option("2026-09-01", "R-001", "S-01", "S-02"),
                        option("2026-09-02", "R-001", "S-01", "S-02"),
                    ),
                ),
            ),
        )

        estimate = estimate_solver_complexity(problem)

        self.assertEqual(estimate.lesson_demand_count, 3)
        self.assertEqual(estimate.placement_option_count, 2)
        self.assertEqual(estimate.boolean_variable_count, 6)
        self.assertEqual(estimate.ordering_constraint_count, 2)
        self.assertEqual(estimate.resource_usage_reference_count, 36)

    def test_complexity_counts_every_stream_group_and_skips_remote_room(self) -> None:
        problem = SolverProblem(
            source_workload_count=1,
            demands=(
                demand("W-001#001", "W-001").model_copy(
                    update={
                        "participant_group_codes": ("IS-101", "IS-102"),
                        "is_remote": True,
                    }
                ),
            ),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(
                        option("2026-09-01", "REMOTE", "S-01", "S-02"),
                        option("2026-09-02", "REMOTE", "S-01", "S-02"),
                    ),
                ),
            ),
        )

        estimate = estimate_solver_complexity(problem)

        option_slot_count = sum(
            len(option.slot_codes)
            for option in problem.placement_domains[0].options
        )
        self.assertEqual(
            estimate.resource_usage_reference_count,
            option_slot_count * 3,
        )

    def test_excessive_boolean_variable_estimate_blocks_solver(self) -> None:
        problem = SolverProblem(
            source_workload_count=1,
            demands=(
                demand("W-001#001", "W-001"),
                demand("W-001#002", "W-001"),
                demand("W-001#003", "W-001"),
            ),
            diagnostics=(),
            placement_domains=(
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(
                        option("2026-09-01"),
                        option("2026-09-02"),
                    ),
                ),
            ),
        )

        with patch("rasp.solver.cp_sat.MAX_CP_SAT_BOOLEAN_VARIABLES", 5):
            result = CpSatScheduleSolver().solve(problem, SolverOptions())

        self.assertEqual(result.status, SolverStatus.NOT_STARTED)
        self.assertEqual(result.assignments, ())
        self.assertEqual(
            result.diagnostics[-1].code,
            "solver_variable_limit_exceeded",
        )

    def test_two_stage_solver_places_demands_week_by_week(self) -> None:
        batch = read_import_workbook(FIXTURES / "valid-import.xlsx")

        result = TwoStageScheduleSolver(room_candidate_limit=1).solve_batch(
            batch,
            SolverOptions(seed=3, time_limit_seconds=30),
        )

        self.assertEqual(result.status, SolverStatus.FEASIBLE)
        self.assertEqual(len(result.assignments), 36)
        self.assertEqual(find_assignment_conflicts(result.assignments), ())

    def test_two_stage_greedy_prefers_adjacent_slot_over_group_gap(self) -> None:
        first = demand("W-001#001", "W-001").model_copy(
            update={"duration_academic_hours": 1}
        )
        second = demand("W-002#001", "W-002").model_copy(
            update={"duration_academic_hours": 1}
        )
        assignments = TwoStageScheduleSolver._solve_week_greedily(
            (first, second),
            (
                WorkloadPlacementDomain(
                    workload_row_code="W-001",
                    options=(option("2026-09-01", "R-001", "S-01"),),
                ),
                WorkloadPlacementDomain(
                    workload_row_code="W-002",
                    options=(
                        option("2026-09-01", "R-002", "S-03"),
                        option("2026-09-01", "R-002", "S-02"),
                    ),
                ),
            ),
            seed=0,
            attempt=0,
        )

        self.assertIsNotNone(assignments)
        self.assertEqual(
            {item.slot_code for item in assignments or ()},
            {"S-01", "S-02"},
        )

    def test_two_stage_solver_honors_explicit_weekly_event_counts(self) -> None:
        batch = read_import_workbook(FIXTURES / "valid-import.xlsx")
        workload = type(batch.workloads[0]).model_validate(
            batch.workloads[0].model_dump()
            | {
                "cycle_code": None,
                "cycle_week_numbers": (),
                "weekly_event_counts": (
                    WeeklyEventCount(teaching_week_number=1, event_count=2),
                    WeeklyEventCount(teaching_week_number=2, event_count=3),
                    *tuple(
                        WeeklyEventCount(
                            teaching_week_number=week_number,
                            event_count=2,
                        )
                        for week_number in range(3, 18)
                    ),
                    WeeklyEventCount(teaching_week_number=18, event_count=1),
                ),
            }
        )
        exact_batch = batch.model_copy(update={"workloads": (workload,)})

        result = TwoStageScheduleSolver(room_candidate_limit=1).solve_batch(
            exact_batch,
            SolverOptions(seed=3, time_limit_seconds=30),
        )

        self.assertEqual(result.status, SolverStatus.FEASIBLE)
        week_counts: dict[date, int] = {}
        for assignment in result.assignments:
            week_start = assignment.lesson_date.fromordinal(
                assignment.lesson_date.toordinal() - assignment.lesson_date.weekday()
            )
            week_counts[week_start] = week_counts.get(week_start, 0) + 1
        self.assertEqual(
            list(week_counts.values()),
            [2, 3, *([2] * 15), 1],
        )

    def test_two_stage_solver_falls_back_to_cp_sat_when_greedy_stalls(self) -> None:
        batch = read_import_workbook(FIXTURES / "valid-import.xlsx")

        with patch.object(
            TwoStageScheduleSolver,
            "_solve_week_greedily",
            return_value=None,
        ):
            result = TwoStageScheduleSolver(room_candidate_limit=1).solve_batch(
                batch,
                SolverOptions(seed=3, time_limit_seconds=30),
            )

        self.assertEqual(result.status, SolverStatus.FEASIBLE)
        self.assertEqual(len(result.assignments), 36)
        self.assertEqual(find_assignment_conflicts(result.assignments), ())

    def test_solver_service_selects_two_stage_strategy_for_large_problem(self) -> None:
        batch = read_import_workbook(FIXTURES / "valid-import.xlsx")

        with patch("rasp.solver.preparation.TWO_STAGE_DEMAND_THRESHOLD", 35):
            problem, result = solve_schedule_batch(
                batch,
                SolverOptions(seed=3, time_limit_seconds=30),
            )

        self.assertIn(
            "two_stage_solver_required",
            {item.code for item in problem.diagnostics},
        )
        self.assertEqual(result.status, SolverStatus.FEASIBLE)
        self.assertEqual(len(result.assignments), 36)


if __name__ == "__main__":
    unittest.main()
