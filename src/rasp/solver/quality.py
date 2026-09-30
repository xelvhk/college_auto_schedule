from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
import re
from typing import Iterable, Sequence

from rasp.solver.contracts import ScheduleAssignment


_PAIR_SUBSLOT = re.compile(r"^P(\d+)-(\d+)$", re.IGNORECASE)
_TRAILING_NUMBER = re.compile(r"(\d+)$")


@dataclass(frozen=True, slots=True)
class ScheduleQualityMetrics:
    group_gap_count: int
    teacher_gap_count: int

    @property
    def total_gap_count(self) -> int:
        return self.group_gap_count + self.teacher_gap_count


def slot_position(slot_code: str) -> int:
    """Return a stable academic-slot ordinal for supported slot-code forms."""

    if match := _PAIR_SUBSLOT.fullmatch(slot_code):
        pair_number, subslot_number = map(int, match.groups())
        return (pair_number - 1) * 2 + subslot_number
    if match := _TRAILING_NUMBER.search(slot_code):
        return int(match.group(1))
    return sum((index + 1) * ord(char) for index, char in enumerate(slot_code))


def gap_count(positions: Iterable[int]) -> int:
    occupied = set(positions)
    if len(occupied) < 2:
        return 0
    return max(occupied) - min(occupied) + 1 - len(occupied)


def incremental_gap_count(
    occupied: Iterable[int],
    added: Iterable[int],
) -> int:
    current = set(occupied)
    return gap_count(current | set(added)) - gap_count(current)


def measure_schedule_quality(
    assignments: Sequence[ScheduleAssignment],
) -> ScheduleQualityMetrics:
    groups: defaultdict[tuple[str, date], set[int]] = defaultdict(set)
    teachers: defaultdict[tuple[str, date], set[int]] = defaultdict(set)
    for assignment in assignments:
        positions = {
            slot_position(slot_code)
            for slot_code in (
                assignment.occupied_slot_codes or (assignment.slot_code,)
            )
        }
        for group_code in (
            assignment.participant_group_codes or (assignment.group_code,)
        ):
            groups[(group_code, assignment.lesson_date)].update(positions)
        teachers[(assignment.teacher_code, assignment.lesson_date)].update(positions)
    return ScheduleQualityMetrics(
        group_gap_count=sum(gap_count(values) for values in groups.values()),
        teacher_gap_count=sum(gap_count(values) for values in teachers.values()),
    )
