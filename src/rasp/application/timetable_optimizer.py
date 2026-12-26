"""Constraint solver for schedules with configured semester rules."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from time import monotonic

from ortools.sat.python import cp_model

from rasp.application.timetable import (
    _daily_issues, _operational_issues, _placement_failure, _timing_issues, _unit_choices, issue,
    schedule_bookings,
)
from rasp.application.timetable_operations import excursion_bookings
from rasp.application.timetable_timing import (
    FOLLOWING, LECTURE, lecture_keys, lesson_times, missing_periods, planned_lectures, window_keys, window_positions,
)

MAX_CANDIDATES = 160_000
MAX_RESOURCE_ENTRIES = 3_000_000


def _index_candidate(candidate, variable, checks, segments, usage, teacher_days, group_days):
    teacher_hours = {}
    room_slots = set()
    group_slots = set()
    for row in candidate:
        day = row["date"]
        intervals = {index for start, end in checks.intervals(row)
                     for index in range(segments[start], segments[end])}
        for teacher in checks.teachers(row):
            current = teacher_hours.setdefault((teacher, day), [0, set()])
            current[0] = max(current[0], row["hours"])
            current[1].update(intervals)
        for room in checks.rooms(row):
            room_slots.update(("room", room, day, span) for span in intervals)
        limit = checks.plan.limit(row)
        for cohort in checks.plan.group_projections(row):
            group = (row["group"], cohort)
            group_slots.update(("group", group, day, span) for span in intervals)
            if limit and row["kind"] != "excursion":
                physical = row["subject"] in checks.plan.physical_education
                group_days[group, day, limit].append((variable, row["hours"], physical))
    for (teacher, day), (hours, intervals) in teacher_hours.items():
        teacher_days[teacher, day].append((variable, hours))
        for span in intervals:
            usage["teacher", teacher, day, span].add(variable)
    for key in group_slots | room_slots:
        usage[key].add(variable)
    return sum(len(intervals) for _, intervals in teacher_hours.values()) + len(room_slots) + len(group_slots)


def _constrain_teacher_days(model, checks, daily):
    weeks = defaultdict(list)
    for (teacher, day), terms in daily.items():
        max_hours, max_days = checks.teacher_limits[teacher]
        if max_hours is not None:
            model.add(sum(variable * hours for variable, hours in terms) <= max_hours)
        if max_days is not None:
            actual = date.fromisoformat(day)
            week = actual - timedelta(days=actual.weekday())
            used = model.new_bool_var("")
            model.add_max_equality(used, list({variable for variable, _ in terms}))
            weeks[teacher, week, max_days].append(used)
    for (_, _, maximum), used in weeks.items():
        model.add(sum(used) <= maximum)


def _constrain_group_days(model, group_days, fixed_overrides):
    penalties = []
    for (group, day, limit), terms in group_days.items():
        maximum = int(limit.max_pairs * 2)
        minimum = int(limit.min_pairs * 2)
        total_hours = sum(variable * hours for variable, hours, _ in terms)
        physical = {var for var, _, present in terms if present}
        if fixed_max := fixed_overrides.get((group, day)):
            model.add(total_hours <= fixed_max)
        elif limit.physical_education_extra and physical:
            bonus = model.new_bool_var("")
            model.add_max_equality(bonus, list(physical))
            model.add(total_hours <= maximum + min(2, 10 - maximum) * bonus)
        else:
            model.add(total_hours <= maximum)
        if minimum:
            active = model.new_bool_var("")
            model.add_max_equality(active, list({variable for variable, _, _ in terms}))
            deficit = model.new_int_var(0, minimum, "")
            model.add(deficit >= minimum * active - total_hours)
            penalties.append((deficit, minimum))
    return penalties


def _clear(row):
    return row | {"date": None, "slot": None, "room": None, "room2": None,
                  "occupied_slots": [], "teaching_week": None, "starts_at": None, "ends_at": None}


def _any_selected(model, variables, previous=None):
    indexed = {variable.index: variable for variable in variables}
    if previous is not None:
        indexed[previous.index] = previous
    variables = [indexed[index] for index in sorted(indexed)]
    if not variables:
        return None
    if len(variables) == 1:
        return variables[0]
    present = model.new_bool_var("")
    model.add_max_equality(present, variables)
    return present


def _constrain_windows(model, occupancy, fixed):
    penalties = []
    for key, positions in occupancy.items():
        if len(positions) < 2:
            continue
        # A normal break has no academic period number and therefore cannot be a window.
        allowed = missing_periods(fixed.get(key, set()))
        numbers = range(min(positions), max(positions) + 1)
        used = {number: _any_selected(model, variables) for number, variables in positions.items()}
        suffix = {}
        after = None
        for number in reversed(numbers):
            suffix[number] = after
            if number in used:
                after = _any_selected(model, [used[number]], after)
        before = None
        for number in numbers:
            current = used.get(number)
            if before is not None and suffix[number] is not None:
                if number in allowed:
                    if current is not None:
                        penalties.append((current.Not(), 1))
                else:
                    consequent = [current] if current is not None else []
                    model.add_bool_or([before.Not(), suffix[number].Not(), *consequent])
            if current is not None:
                before = _any_selected(model, [current], before)
    return penalties


def _constrain_order(model, lecturing, practicing):
    penalties = []
    for key, practices in practicing.items():
        lectures = lecturing[key]
        earlier = None
        for moment in sorted(set(lectures) | set(practices)):
            earlier = _any_selected(model, lectures.get(moment, ()), earlier)
            for variable, fixed in practices.get(moment, ()):
                if fixed and earlier is not None:
                    penalties.append((earlier.Not(), 1))
                elif not fixed and earlier is not None:
                    model.add_implication(variable, earlier)
                elif not fixed:
                    model.add(variable == 0)
    return penalties


def _index_timing(checks, candidate, variable, fixed, occupancy, lecturing, practicing, lecture_scopes):
    timing_entries = 0
    for row in candidate:
        positions = checks.period_numbers(row)
        for key in window_keys(checks, row):
            for period in positions:
                if variable not in occupancy[key][period]:
                    timing_entries += 1
                    occupancy[key][period].add(variable)
        if checks.plan.rules.lecture_before_practice and (row["kind"] == LECTURE or row["kind"] in FOLLOWING):
            start, end = lesson_times(checks, row)
            for key in lecture_keys(checks, row):
                if key not in lecture_scopes:
                    continue
                if row["kind"] == LECTURE:
                    lecturing[key][end].add(variable)
                else:
                    practicing[key][start].add((variable, fixed))
                timing_entries += 1
    return timing_entries


def optimize_with_rules(checks, lessons, *, seed, time_limit, deadline=None):
    if deadline is None:
        deadline = monotonic() + time_limit

    def expired():
        return monotonic() >= deadline - min(2, time_limit / 3)

    model = cp_model.CpModel()
    placements = {}
    usage = defaultdict(set)
    teacher_days = defaultdict(list)
    group_days = defaultdict(list)
    occupancy = defaultdict(lambda: defaultdict(set))
    lecturing = defaultdict(lambda: defaultdict(set))
    practicing = defaultdict(lambda: defaultdict(set))
    lecture_scopes = planned_lectures(checks, lessons) if checks.plan.rules.lecture_before_practice else set()
    edges = sorted({point for slot in checks.slots.values() for point in (slot.starts_at, slot.ends_at)})
    segments = {time: index for index, time in enumerate(edges)}
    units = checks.stream_units(lessons)
    events = [*checks.retakes, *excursion_bookings(lessons)]
    pinned = [*events, *(row for unit in units if checks.plan.fixed(unit) for row in unit)]
    fixed_windows, _ = window_positions(checks, pinned)
    fixed_overrides = {((entry["group"], entry["cohort"]), entry["date"]): entry["hours"]
                       for entry in _daily_issues(checks, pinned) if entry["severity"] == "warning"}
    # Pin constraints enter the model even if the remaining search budget is exhausted.
    units.sort(key=lambda unit: (
        not checks.plan.fixed(unit),
        -len(unit), not unit[0].get("two_rooms"), not bool(unit[0].get("planned_week")), unit[0]["id"],
    ))
    quota = max(1, MAX_CANDIDATES // max(1, len(units)))
    objective = []
    diagnostics = []
    incomplete_search = False
    resource_entries = 0
    for event in events:
        variable = model.new_bool_var("")
        model.add(variable == 1)
        resource_entries += _index_candidate([event], variable, checks, segments, usage, teacher_days, group_days)
        if checks.plan.rules.timing:
            resource_entries += _index_timing(checks, [event], variable, True, occupancy,
                                              lecturing, practicing, lecture_scopes)
    for unit in units:
        if all(row["cancelled"] for row in unit):
            continue
        fixed = checks.plan.fixed(unit)
        if fixed:
            for row in unit:
                if not checks.option(row):
                    return lessons, [_placement_failure(checks, row)]
        if not fixed and (expired() or len(placements) >= MAX_CANDIDATES or resource_entries >= MAX_RESOURCE_ENTRIES):
            incomplete_search = True
            continue
        choices = (unit,) if fixed else _unit_choices(checks, unit, clock=expired)
        candidates = []
        for candidate in choices:
            if not fixed and any(checks.plan.day_mode(row) for row in candidate):
                continue
            if not fixed and (len(candidates) >= quota or resource_entries >= MAX_RESOURCE_ENTRIES):
                incomplete_search = True
                break
            variable = model.new_bool_var("")
            candidates.append(variable)
            placements[variable] = candidate
            resource_entries += _index_candidate(candidate, variable, checks, segments,
                                                 usage, teacher_days, group_days)
            if checks.plan.rules.timing:
                resource_entries += _index_timing(checks, candidate, variable, fixed, occupancy,
                                                  lecturing, practicing, lecture_scopes)
            objective.append(variable * sum(row["hours"] for row in candidate))
        if fixed:
            model.add_exactly_one(candidates)
        elif candidates:
            model.add_at_most_one(candidates)
        else:
            diagnostics.append(issue("configured_no_placement", "Для занятия нет допустимого размещения с учётом правил",
                                     *(row["id"] for row in unit), severity="warning"))
    for variables in usage.values():
        if len(variables) > 1:
            model.add_at_most_one(list(variables))
    _constrain_teacher_days(model, checks, teacher_days)
    penalties = _constrain_group_days(model, group_days, fixed_overrides)
    penalties.extend(_constrain_windows(model, occupancy, fixed_windows))
    penalties.extend(_constrain_order(model, lecturing, practicing))
    multiplier = sum(bound for _, bound in penalties) + 1
    model.maximize(multiplier * sum(objective) - sum(variable for variable, _ in penalties))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.1, deadline - monotonic())
    solver.parameters.random_seed = seed
    solver.parameters.num_search_workers = 1
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return lessons, [*diagnostics, issue(
            "configured_solver_no_result",
            "Расчёт не нашёл варианта с учётом закреплений и правил за отведённое время",
        )]

    selected = {row["id"]: row for variable, candidate in placements.items()
                if solver.boolean_value(variable) for row in candidate}
    result = [selected.get(row["id"], row if row["cancelled"] else _clear(row)) for row in lessons]
    conflicts = _operational_issues(checks, result)
    bookings = schedule_bookings(checks, result)
    conflicts.extend(entry for entry in _daily_issues(checks, bookings) if entry["severity"] == "error")
    if conflicts:
        return lessons, conflicts
    diagnostics.extend(_timing_issues(checks, [row for row in bookings if row["date"] and not row["cancelled"]], lessons))
    if incomplete_search or status == cp_model.FEASIBLE:
        diagnostics.append(issue("configured_solver_bounded",
                                 "Поиск ограничен размером задачи или временем", severity="warning"))
    return result, diagnostics
