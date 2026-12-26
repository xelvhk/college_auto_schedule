"""Common definitions for academic windows and course sequencing."""
from __future__ import annotations

from collections import defaultdict

LECTURE = "lecture"
FOLLOWING = frozenset({"practice", "lab"})


def window_keys(checks, row):
    day = row["date"]
    if checks.plan.rules.no_group_windows:
        for cohort in checks.plan.group_projections(row):
            yield "group", row["group"], cohort, day
    if checks.plan.rules.no_teacher_windows:
        for teacher in checks.teachers(row):
            yield "teacher", teacher, "", day


def missing_periods(periods):
    return set(range(min(periods), max(periods) + 1)) - periods if periods else set()


def window_positions(checks, rows):
    periods = defaultdict(set)
    ids = defaultdict(set)
    for row in rows:
        if not row["date"] or row["cancelled"] or not row["occupied_slots"]:
            continue
        for key in window_keys(checks, row):
            periods[key].update(checks.period_numbers(row))
            ids[key].add(row["id"])
    return periods, ids


def lecture_keys(checks, row):
    for cohort in checks.plan.group_projections(row):
        yield row["group"], cohort, row["subject"]


def lesson_times(checks, row):
    intervals = checks.intervals(row)
    day = row["date"]
    return (day, intervals[0][0]), (day, intervals[-1][1])


def planned_lectures(checks, rows):
    return {key for row in rows if row["kind"] == LECTURE for key in lecture_keys(checks, row)}
