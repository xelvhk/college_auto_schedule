from __future__ import annotations

from collections import defaultdict
from datetime import date

from rasp.solver.contracts import (
    DiagnosticSeverity,
    ScheduleAssignment,
    SolverDiagnostic,
    SolverMode,
    SolverOptions,
    SolverProblem,
    SolverResult,
    SolverStatus,
)
from rasp.solver.complexity import estimate_solver_complexity


MAX_CP_SAT_BOOLEAN_VARIABLES = 2_000_000


class CpSatScheduleSolver:
    """Select one exact placement for every demand using hard resource rules."""

    def solve(self, problem: SolverProblem, options: SolverOptions) -> SolverResult:
        if not problem.is_ready:
            return self._not_started(
                problem,
                options,
                "solver_problem_not_ready",
                "Расчёт не запущен: устраните ошибки готовности исходных данных.",
            )
        if options.mode is not SolverMode.COMPLETE:
            return self._not_started(
                problem,
                options,
                "unsupported_solver_mode",
                "В этой версии поддерживается только полный расчёт расписания.",
            )

        domains = {
            domain.workload_row_code: domain.options
            for domain in problem.placement_domains
        }
        missing = sorted(
            {
                demand.workload_row_code
                for demand in problem.demands
                if not domains.get(demand.workload_row_code)
            }
        )
        if missing:
            return self._not_started(
                problem,
                options,
                "missing_placement_domain",
                "Для части нагрузки отсутствуют допустимые размещения.",
            )

        complexity = estimate_solver_complexity(problem)
        if complexity.boolean_variable_count > MAX_CP_SAT_BOOLEAN_VARIABLES:
            return self._not_started(
                problem,
                options,
                "solver_variable_limit_exceeded",
                (
                    "Расчёт не запущен: полная модель потребовала бы "
                    f"{complexity.boolean_variable_count:,} булевых переменных "
                    f"при безопасном пределе {MAX_CP_SAT_BOOLEAN_VARIABLES:,}."
                ),
            )

        from ortools.sat.python import cp_model

        model = cp_model.CpModel()
        variables: dict[tuple[str, int], cp_model.IntVar] = {}
        resource_usage: defaultdict[
            tuple[str, str, date, str], list[cp_model.IntVar]
        ] = defaultdict(list)
        room_usage: defaultdict[
            tuple[str, date, str],
            list[tuple[cp_model.IntVar, int, bool, int]],
        ] = defaultdict(list)
        day_format_usage: defaultdict[
            tuple[str, str, date, bool], list[cp_model.IntVar]
        ] = defaultdict(list)

        for demand in sorted(problem.demands, key=lambda item: item.demand_code):
            placements = domains[demand.workload_row_code]
            demand_variables: list[cp_model.IntVar] = []
            for index, placement in enumerate(placements):
                variable = model.new_bool_var(f"place_{demand.demand_code}_{index}")
                variables[(demand.demand_code, index)] = variable
                demand_variables.append(variable)
                day_resources = [
                    ("group", group_code)
                    for group_code in (
                        demand.participant_group_codes or (demand.group_code,)
                    )
                ]
                day_resources.append(("teacher", placement.teacher_code))
                for resource_type, resource_code in day_resources:
                    day_format_usage[
                        (
                            resource_type,
                            resource_code,
                            placement.lesson_date,
                            placement.is_remote,
                        )
                    ].append(variable)
                for slot_code in placement.slot_codes:
                    resources = [
                        ("group", group_code)
                        for group_code in (
                            demand.participant_group_codes
                            or (demand.group_code,)
                        )
                    ]
                    resources.append(("teacher", placement.teacher_code))
                    for resource_type, resource_code in resources:
                        resource_usage[
                            (
                                resource_type,
                                resource_code,
                                placement.lesson_date,
                                slot_code,
                            )
                        ].append(variable)
                    if not placement.is_remote:
                        room_usage[
                            (placement.room_code, placement.lesson_date, slot_code)
                        ].append(
                            (
                                variable,
                                demand.required_room_capacity or 1,
                                placement.room_shareable,
                                placement.room_capacity or 1,
                            )
                        )
            model.add_exactly_one(demand_variables)

        demands_by_workload: defaultdict[str, list[str]] = defaultdict(list)
        for demand in sorted(problem.demands, key=lambda item: item.demand_code):
            demands_by_workload[demand.workload_row_code].append(demand.demand_code)
        for workload_code in sorted(demands_by_workload):
            demand_codes = demands_by_workload[workload_code]
            option_count = len(domains[workload_code])
            for previous, current in zip(demand_codes, demand_codes[1:]):
                previous_index = sum(
                    index * variables[(previous, index)]
                    for index in range(option_count)
                )
                current_index = sum(
                    index * variables[(current, index)]
                    for index in range(option_count)
                )
                model.add(previous_index < current_index)

        for key in sorted(resource_usage, key=lambda item: tuple(map(str, item))):
            used_variables = resource_usage[key]
            if len(used_variables) > 1:
                model.add_at_most_one(used_variables)
        for key in sorted(room_usage, key=lambda item: tuple(map(str, item))):
            usages = room_usage[key]
            if len(usages) <= 1:
                continue
            if all(shareable for _, _, shareable, _ in usages):
                room_capacities = {capacity for _, _, _, capacity in usages}
                if len(room_capacities) != 1:
                    return self._not_started(
                        problem,
                        options,
                        "inconsistent_room_capacity",
                        "Для помещения указана противоречивая вместимость.",
                    )
                model.add(
                    sum(variable * units for variable, units, _, _ in usages)
                    <= next(iter(room_capacities))
                )
            else:
                model.add_at_most_one(variable for variable, _, _, _ in usages)

        day_resource_keys = sorted(
            {(kind, code, lesson_date) for kind, code, lesson_date, _ in day_format_usage},
            key=lambda item: tuple(map(str, item)),
        )
        for resource_type, resource_code, lesson_date in day_resource_keys:
            remote = day_format_usage.get(
                (resource_type, resource_code, lesson_date, True), []
            )
            inperson = day_format_usage.get(
                (resource_type, resource_code, lesson_date, False), []
            )
            if not remote or not inperson:
                continue
            remote_day = model.new_bool_var(
                f"remote_day_{resource_type}_{resource_code}_{lesson_date}"
            )
            inperson_day = model.new_bool_var(
                f"inperson_day_{resource_type}_{resource_code}_{lesson_date}"
            )
            for variable in remote:
                model.add(variable <= remote_day)
            for variable in inperson:
                model.add(variable <= inperson_day)
            model.add_at_most_one(remote_day, inperson_day)

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = options.time_limit_seconds
        solver.parameters.random_seed = options.seed
        solver.parameters.num_search_workers = options.search_workers
        status = solver.solve(model)

        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            assignments: list[ScheduleAssignment] = []
            for demand in sorted(problem.demands, key=lambda item: item.demand_code):
                placements = domains[demand.workload_row_code]
                selected = next(
                    placement
                    for index, placement in enumerate(placements)
                    if solver.value(variables[(demand.demand_code, index)])
                )
                assignments.append(
                    ScheduleAssignment(
                        demand_code=demand.demand_code,
                        teacher_code=selected.teacher_code,
                        group_code=demand.group_code,
                        participant_group_codes=(
                            demand.participant_group_codes
                            or (demand.group_code,)
                        ),
                        room_code=selected.room_code,
                        lesson_date=selected.lesson_date,
                        slot_code=selected.slot_codes[0],
                        occupied_slot_codes=selected.slot_codes,
                        room_shareable=selected.room_shareable,
                        room_capacity=selected.room_capacity,
                        required_room_capacity=demand.required_room_capacity,
                        is_remote=selected.is_remote,
                    )
                )
            return SolverResult(
                status=SolverStatus.FEASIBLE,
                assignments=tuple(assignments),
                seed=options.seed,
            )

        if status == cp_model.INFEASIBLE:
            return SolverResult(
                status=SolverStatus.INFEASIBLE,
                diagnostics=(
                    SolverDiagnostic(
                        severity=DiagnosticSeverity.ERROR,
                        code="schedule_infeasible",
                        message="Расписание без пересечений для этих данных не найдено.",
                        section="solver",
                        remediation=(
                            "Добавьте доступные интервалы или аудитории и проверьте "
                            "ограничения преподавателей и групп."
                        ),
                    ),
                ),
                seed=options.seed,
            )

        model_invalid = status == cp_model.MODEL_INVALID
        return SolverResult(
            status=SolverStatus.UNKNOWN,
            diagnostics=(
                SolverDiagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    code=("solver_model_invalid" if model_invalid else "solver_timeout"),
                    message=(
                        "Внутренняя модель расчёта некорректна."
                        if model_invalid
                        else "За отведённое время допустимое расписание не найдено."
                    ),
                    section="solver",
                    remediation="Проверьте данные или увеличьте лимит времени.",
                ),
            ),
            seed=options.seed,
        )

    @staticmethod
    def _not_started(
        problem: SolverProblem,
        options: SolverOptions,
        code: str,
        message: str,
    ) -> SolverResult:
        return SolverResult(
            status=SolverStatus.NOT_STARTED,
            diagnostics=(
                *problem.diagnostics,
                SolverDiagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    code=code,
                    message=message,
                    section="solver",
                ),
            ),
            seed=options.seed,
        )
