"""Generate large drafts with shared resource occupancy across all groups."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from time import monotonic

from rasp.application.timetable import (
    _daily_issues, _operational_issues, _placement_failure, _resource_issues, _timing_issues,
    _unit_choices, _usage, issue, schedule_bookings, with_placement,
)
from rasp.application.timetable_operations import excursion_bookings
from rasp.application.timetable_timing import (
    FOLLOWING, LECTURE, lecture_keys, lesson_times, missing_periods, planned_lectures, window_positions,
)


def _clear(row):
    return row | {"date": None, "slot": None, "room": None, "room2": None, "occupied_slots": [],
                  "starts_at": None, "ends_at": None, "teaching_week": None}


class Bookings:
    def __init__(self, checks, lessons):
        self.checks = checks
        self.resources = defaultdict(list)
        self.occupied = defaultdict(int)
        edges = sorted({time for slot in checks.slots.values() for time in (slot.starts_at, slot.ends_at)})
        ranks = {time: index for index, time in enumerate(edges)}
        self.slot_bits = {code: (1 << ranks[slot.ends_at]) - (1 << ranks[slot.starts_at])
                          for code, slot in checks.slots.items()}
        self.teacher_days = defaultdict(set)
        self.windows = defaultdict(set)
        self.window_rules = checks.plan.rules.no_group_windows or checks.plan.rules.no_teacher_windows
        self.lectures = {}
        self.planned = (planned_lectures(checks, lessons)
                        if checks.plan.rules.lecture_before_practice else set())

    def add(self, rows):
        if self.window_rules:
            windows, _ = window_positions(self.checks, rows)
            for key, positions in windows.items():
                self.windows[key].update(positions)
        for row in rows:
            day = date.fromisoformat(row["date"])
            week = day - timedelta(days=day.weekday())
            for resource in _usage(self.checks, row):
                self.resources[day, resource].append(row)
                if resource[0] == "teacher":
                    self.teacher_days[week, resource[1]].add(day)
            resources = [("teacher", code) for code in self.checks.teachers(row)]
            resources += [("room", code) for code in self.checks.rooms(row)]
            resources += [("cohort", (row["group"], subgroup))
                          for subgroup in self.checks.plan.group_projections(row)]
            bits = self.bits(row["occupied_slots"])
            for resource in resources:
                self.occupied[day, resource] |= bits
            if self.planned and row["kind"] == LECTURE:
                _, end = lesson_times(self.checks, row)
                for key in lecture_keys(self.checks, row):
                    self.lectures[key] = min(self.lectures.get(key, end), end)

    def bits(self, slots):
        occupied = 0
        for code in slots:
            occupied |= self.slot_bits[code]
        return occupied

    def allows(self, rows, day):
        week = day - timedelta(days=day.weekday())
        teachers = {teacher for row in rows for teacher in self.checks.teachers(row)}
        for teacher in teachers:
            limit = self.checks.teacher_limits[teacher][1]
            days = self.teacher_days.get((week, teacher), ())
            if limit is not None and day not in days and len(days) >= limit:
                return False
        for row in rows:
            if self.planned and row["kind"] in FOLLOWING:
                start, _ = lesson_times(self.checks, row)
                if any(key in self.planned and (key not in self.lectures or self.lectures[key] > start)
                       for key in lecture_keys(self.checks, row)):
                    return False
        if self.window_rules:
            windows, _ = window_positions(self.checks, rows)
            for key, additions in windows.items():
                existing = self.windows[key]
                if missing_periods(existing | additions) - missing_periods(existing):
                    return False
        related = {
            existing["id"]: existing
            for row in rows for resource in _usage(self.checks, row)
            for existing in self.resources.get((day, resource), ())
        }
        check = [*related.values(), *rows]
        if _resource_issues(self.checks, check):
            return False
        return not any(entry["severity"] == "error" for entry in _daily_issues(self.checks, check))


def _single_choices(checks, row, day, slots, rooms, bookings):
    code = row["workload_code"]
    teacher = checks.lookup.generation_teacher(code, day)
    week = checks.plan.week(row)
    remote = checks.plan.mode(row) == "remote"
    if teacher not in checks.active_teachers or checks.plan.on_practice(row["group"], row["subgroup"], day):
        return
    occupied = bookings.occupied.get((day, ("teacher", teacher)), 0)
    for subgroup in checks.plan.group_projections(row):
        occupied |= bookings.occupied.get((day, ("cohort", (row["group"], subgroup))), 0)
    for slot, interval_bits in slots:
        if occupied & interval_bits:
            continue
        for room in rooms:
            if room and bookings.occupied.get((day, ("room", room)), 0) & interval_bits:
                continue
            option = checks.lookup.check(code, day, slot, room, teacher, remote=remote, teaching_week=week,
                                         bell_filter=checks.bell_filter)
            if option:
                yield [with_placement(row, option, checks)]


def generate_large_schedule(checks, lessons, deadline):
    proposed = {row["id"]: row for row in lessons}
    units = checks.stream_units(lessons)
    fixed, movable = [], []
    for unit in units:
        (fixed if checks.plan.fixed(unit) else movable).append(unit)
    pinned = [row for unit in fixed for row in unit if row["date"] and not row["cancelled"]]
    if any(not checks.option(row) for row in pinned):
        return lessons, [_placement_failure(checks, row) for row in pinned if not checks.option(row)]
    initial = [*pinned, *checks.retakes, *excursion_bookings(lessons)]
    conflicts = _operational_issues(checks, [row for unit in fixed for row in unit])
    if conflicts:
        return lessons, conflicts
    bookings = Bookings(checks, lessons)
    bookings.add(initial)
    used_weeks = Counter()
    used_days = Counter()
    workload_weeks = Counter()
    domains = {}
    diagnostics = defaultdict(list)
    movable.sort(key=lambda unit: (
        checks.plan.rules.lecture_before_practice and any(row["kind"] != LECTURE for row in unit),
        checks.plan.week(unit[0]) or date.max, -len(unit), unit[0]["id"],
    ))
    for unit in movable:
        proposed.update((row["id"], _clear(row)) for row in unit)
        if monotonic() >= deadline:
            diagnostics["generation_deadline"].extend(row["id"] for row in unit)
            continue
        row = unit[0]
        code = row["workload_code"]
        if code not in domains:
            dates, slots, rooms = checks.lookup.generation_domain(code)
            intervals = tuple((slot, bookings.bits(item.slot_code for item in checks.lookup.slot_sequence(code, slot)))
                              for slot in slots)
            domains[code] = dates, intervals, rooms
        dates, slots, rooms = domains[code]
        if checks.plan.mode(row) == "remote":
            rooms = (None,)

        week = checks.plan.week(row)
        if not slots or not rooms:
            reason = "generation_no_slot" if not slots else "generation_no_room"
            diagnostics[reason].extend(item["id"] for item in unit)
            continue
        eligible = sorted(((target, day) for day, weeks in dates.items() for target in weeks
                           if (week is None or week == target)
                           and not any(checks.plan.day_modes.get((peer["group"], day.isoformat())) for peer in unit)),
                          key=lambda cell: (workload_weeks[code, cell[0]], used_weeks[cell[0]], used_days[cell[1]], cell))
        placed = False
        for target, day in eligible:
            if monotonic() >= deadline:
                break
            if len(unit) == 1 and checks.plan.assessment(row) is None:
                choices = _single_choices(checks, row, day, slots, rooms, bookings)
            else:
                choices = _unit_choices(checks, unit, day=day, clock=lambda: monotonic() >= deadline)
            for candidate in choices:
                if monotonic() >= deadline:
                    break
                if bookings.allows(candidate, day):
                    bookings.add(candidate)
                    proposed.update((item["id"], item) for item in candidate)
                    used_weeks[target] += len(candidate)
                    used_days[day] += len(candidate)
                    workload_weeks[code, target] += 1
                    placed = True
                    break
            if placed:
                break
        if not placed:
            reason = "generation_deadline" if monotonic() >= deadline else "generation_resource_conflict"
            diagnostics[reason].extend(item["id"] for item in unit)
    result = list(proposed.values())
    bookings_for_review = schedule_bookings(checks, result)
    issues = _operational_issues(checks, result)
    issues.extend(entry for entry in _daily_issues(checks, bookings_for_review) if entry["severity"] == "error")
    if issues:
        return [row if checks.plan.fixed((row,)) else _clear(row) for row in lessons], issues
    messages = {
        "generation_deadline": "Время расчёта истекло",
        "generation_no_slot": "В сетке нет интервала нужной длительности",
        "generation_no_room": "Нет подходящей аудитории",
        "generation_resource_conflict": "Не найден свободный интервал для всех ресурсов занятия",
    }
    placed = [row for row in bookings_for_review if row["date"] and not row["cancelled"]]
    warnings = _timing_issues(checks, placed, lessons)
    return result, [*(issue(code, f"{messages[code]} · {len(ids)} занятий", *ids, severity="warning")
                      for code, ids in diagnostics.items()), *warnings]
