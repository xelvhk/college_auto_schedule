from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Sequence

from rasp.solver.contracts import (
    DiagnosticSeverity,
    ScheduleAssignment,
    SolverDiagnostic,
)


def find_assignment_conflicts(
    assignments: Sequence[ScheduleAssignment],
) -> tuple[SolverDiagnostic, ...]:
    """Return deterministic hard conflicts for already placed lessons."""

    resources = (
        (
            "group",
            "group_code",
            "group_double_booking",
            "Учебная группа назначена на два занятия одновременно",
        ),
        (
            "teacher",
            "teacher_code",
            "teacher_double_booking",
            "Преподаватель назначен на два занятия одновременно",
        ),
    )
    conflicts: list[SolverDiagnostic] = []
    for section, attribute, code, message in resources:
        placements: defaultdict[tuple[date, str, str], list[str]] = defaultdict(list)
        for assignment in assignments:
            occupied_slots = assignment.occupied_slot_codes or (
                assignment.slot_code,
            )
            for slot_code in occupied_slots:
                if attribute == "group_code":
                    resource_codes = assignment.participant_group_codes or (
                        assignment.group_code,
                    )
                else:
                    resource_codes = (getattr(assignment, attribute),)
                for resource_code in resource_codes:
                    key = (
                        assignment.lesson_date,
                        slot_code,
                        resource_code,
                    )
                    placements[key].append(assignment.demand_code)
        for (lesson_date, slot_code, object_code), demand_codes in placements.items():
            if len(demand_codes) < 2:
                continue
            conflicts.append(
                SolverDiagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    code=code,
                    message=message,
                    section=section,
                    object_code=object_code,
                    lesson_date=lesson_date,
                    slot_code=slot_code,
                    demand_codes=tuple(sorted(demand_codes)),
                    remediation="Перенесите одно из занятий в другой интервал.",
                )
            )

    room_placements: defaultdict[
        tuple[date, str, str], list[ScheduleAssignment]
    ] = defaultdict(list)
    for assignment in assignments:
        if assignment.is_remote:
            continue
        for slot_code in assignment.occupied_slot_codes or (assignment.slot_code,):
            room_placements[
                (assignment.lesson_date, slot_code, assignment.room_code)
            ].append(assignment)
    for (lesson_date, slot_code, room_code), placed in room_placements.items():
        if len(placed) < 2:
            continue
        capacities = {
            item.room_capacity
            for item in placed
            if item.room_capacity is not None
        }
        shareable_without_overflow = (
            all(item.room_shareable for item in placed)
            and all(item.room_capacity is not None for item in placed)
            and len(capacities) == 1
            and sum(item.required_room_capacity or 1 for item in placed)
            <= next(iter(capacities))
        )
        if shareable_without_overflow:
            continue
        conflicts.append(
            SolverDiagnostic(
                severity=DiagnosticSeverity.ERROR,
                code="room_double_booking",
                message="Аудитория назначена на два занятия одновременно",
                section="room",
                object_code=room_code,
                lesson_date=lesson_date,
                slot_code=slot_code,
                demand_codes=tuple(sorted(item.demand_code for item in placed)),
                remediation=(
                    "Перенесите занятие или проверьте суммарную вместимость "
                    "совместно используемого помещения."
                ),
            )
        )
    conflicts.sort(
        key=lambda item: (
            item.code,
            item.lesson_date or date.min,
            item.slot_code or "",
            item.object_code or "",
        )
    )
    return tuple(conflicts)
