"""One set of placement and publication checks for online schedules."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import lru_cache
import hashlib
import json
from itertools import product
from time import monotonic

from rasp.application.readiness import analyze_schedule_readiness
from rasp.application.timetable_operations import (
    Retake, after_cancellation, excursion_bookings, prepare_makeup, retake_row,
)
from rasp.application.timetable_rules import RulePlan, TimetableError
from rasp.application.timetable_timing import (
    FOLLOWING, LECTURE, lecture_keys, lesson_times, missing_periods, planned_lectures, window_positions,
)
from rasp.solver import SolverOptions, solve_schedule_batch
from rasp.solver.placements import PlacementLookup, build_placement_domains

RULES_VERSION = "online-1"


def issue(code, message, *ids, severity="error"):
    return {"code": code, "message": message, "lesson_ids": list(ids), "severity": severity}


def term_batch(batch, year, semester):
    workloads = tuple(
        row for row in batch.workloads if (row.academic_year, row.semester) == (year, semester)
    )
    codes = {row.workload_row_code for row in workloads}
    replacements = tuple(row for row in batch.teacher_replacements
                         if row.academic_year == year and
                         (row.workload_row_code is None or row.workload_row_code in codes))
    return batch.model_copy(update={"workloads": workloads, "teacher_replacements": replacements})


def initial_lessons(batch, year, semester):
    selected = term_batch(batch, year, semester)
    count = sum(row.total_academic_hours // row.event_duration_hours for row in selected.workloads)
    if not 0 < count <= 100_000:
        raise TimetableError("Для семестра требуется от 1 до 100 000 занятий в учебной нагрузке")
    return [
        {"id": f"{row.workload_row_code}#{index:03d}", "workload_code": row.workload_row_code,
         "group": row.group_code, "subject": row.discipline_code, "subject_name": row.discipline_name,
         "teacher": row.teacher_code, "hours": row.event_duration_hours,
         "subgroup": row.subgroup, "stream": row.stream, "kind": row.lesson_type.value,
         "room": None, "date": None, "slot": None, "occupied_slots": [],
         "pinned": False, "cancelled": False, "reason": None}
        for row in sorted(selected.workloads, key=lambda row: row.workload_row_code)
        for index in range(1, row.total_academic_hours // row.event_duration_hours + 1)
    ]


def schedule_catalog(batch, year, semester):
    selected = term_batch(batch, year, semester)
    slots = [slot for slot in batch.bell_slots if slot.academic_year == year]
    periods = [p for p in batch.calendar_periods if (p.academic_year, p.semester) == (year, semester)]
    transferred = sorted({item.transferred_to.isoformat() for item in batch.calendar_exceptions
                          if item.academic_year == year and item.transferred_to is not None
                          and any(p.starts_on <= item.exception_date <= p.ends_on for p in periods)})
    return {
        "groups": {g.group_code: g.group_code for g in batch.groups},
        "group_subgroups": {g.group_code: g.subgroup_count for g in batch.groups},
        "workloads": {row.workload_row_code: {
            "group": row.group_code, "subgroup": row.subgroup, "subject": row.discipline_name,
            "hours": row.total_academic_hours, "duration": row.event_duration_hours, "kind": row.lesson_type.value,
        } for row in selected.workloads},
        "teachers": {t.teacher_code: t.full_name for t in batch.teachers if t.active},
        "rooms": {r.room_code: r.room_name for r in batch.rooms if r.active},
        "buildings": {b.building_code: b.building_name for b in batch.buildings if b.active},
        "shifts": sorted({s.shift_code for s in slots}),
        "transferred_days": transferred,
        "subjects": {row.discipline_code: row.discipline_name for row in selected.workloads},
        "slots": {s.slot_code: f"{s.starts_at:%H:%M}–{s.ends_at:%H:%M} · {s.lesson_number}" for s in slots},
        "start": min((p.starts_on.isoformat() for p in periods), default=None),
        "end": max((p.ends_on.isoformat() for p in periods), default=None),
    }


class PlacementChecks:
    def __init__(self, batch, rules=None, retakes=()):
        self.batch = batch
        self.slots = {slot.slot_code: slot for slot in batch.bell_slots}
        self.active_teachers = {t.teacher_code for t in batch.teachers if t.active}
        self.teacher_limits = {t.teacher_code: (t.max_hours_per_day, t.max_days_per_week)
                               for t in batch.teachers}
        self.workloads = {row.workload_row_code: row for row in batch.workloads}
        self.groups = {group.group_code: group for group in batch.groups}
        self.room_capacity = {room.room_code: room.capacity for room in batch.rooms}
        self.lookup = PlacementLookup(batch)
        self.plan = RulePlan(batch, rules, lookup=self.lookup)
        self.retakes = tuple(retakes)
        self.bell_filter = self.plan.bell_allows if self.plan.rules.bells or self.plan.rules.default_shift else None
        self.date_filter = self._practice_filter if self.plan.rules.practices else None
        self.options = lru_cache(maxsize=256)(self._options)

    def _practice_filter(self, workload, day):
        return not self.plan.on_practice(workload.group_code, workload.subgroup, day)

    def _options(self, code, day, teacher=None, week=None, remote=False, makeup=False):
        if teacher and teacher not in self.active_teachers:
            return ()
        domains, _ = build_placement_domains(
            self.batch.model_copy(update={"workloads": (self.workloads[code],)}),
            dates={day} if day is not None else None,
            teacher_override=teacher, teaching_week_starts={week} if week else None, remote=remote,
            bell_filter=self.bell_filter, date_filter=self.date_filter, ignore_cycle=makeup,
        )
        return domains[0].options if domains else ()

    def option(self, row):
        remote = self.plan.mode(row) == "remote"
        if not (row["date"] and row["slot"] and row["teacher"]):
            return None
        day = date.fromisoformat(row["date"])
        if self.plan.on_practice(row["group"], row["subgroup"], day):
            return None
        makeup = bool(row.get("cancellations"))
        option = self.lookup.check(row["workload_code"], day, row["slot"], row["room"], row["teacher"],
                                   remote=remote, teaching_week=None if makeup else self.plan.week(row),
                                   bell_filter=self.bell_filter, ignore_cycle=makeup)
        if option is None:
            return None
        if not after_cancellation(self, row, option):
            return None
        committee = self.plan.assessment(row)
        room2 = row.get("room2")
        if committee is not None:
            if room2 == row["room"] or not self.lookup.room_available(room2, day, option.slot_codes):
                return None
            if any(not self.lookup.teacher_available(code, day, option.slot_codes) for code in committee):
                return None
        elif room2 is not None:
            return None
        return option

    def intervals(self, row):
        return [(self.slots[code].starts_at, self.slots[code].ends_at) for code in row["occupied_slots"]]

    def period_numbers(self, row):
        return {self.slots[code].lesson_number for code in row["occupied_slots"]}

    def stream_key(self, row):
        if row["id"] in self.plan.links:
            mode, identities = self.plan.links[row["id"]]
            return mode, identities
        workload = self.workloads[row["workload_code"]]
        if not workload.stream:
            return (row["id"],)
        return (workload.stream, workload.discipline_code, workload.teacher_code, workload.lesson_type,
                workload.event_duration_hours, row["id"].rsplit("#", 1)[-1])

    def stream_units(self, rows):
        units = defaultdict(list)
        for row in rows:
            units[self.stream_key(row)].append(row)
        return list(units.values())

    def attendance(self, row):
        workload = self.workloads[row["workload_code"]]
        group = self.groups[row["group"]]
        if workload.room_capacity is not None:
            return workload.room_capacity
        return group.headcount

    @staticmethod
    def teachers(row):
        return tuple(dict.fromkeys(code for code in (row["teacher"], *row.get("committee", ())) if code))

    @staticmethod
    def rooms(row):
        return tuple(room for room in (row["room"], row.get("room2")) if room is not None)


def with_placement(row, option, checks=None):
    placed = row | {"date": option.lesson_date.isoformat(), "slot": option.slot_codes[0],
                  "occupied_slots": list(option.slot_codes), "teacher": option.teacher_code,
                  "room": option.room_code}
    if checks is not None and (checks.plan.rules.enabled or row.get("cancellations")):
        placed = checks.plan.decorate(placed) | {"teaching_week": option.teaching_week_start.isoformat()}
        placed.update(starts_at=f"{checks.slots[option.slot_codes[0]].starts_at:%H:%M}",
                      ends_at=f"{checks.slots[option.slot_codes[-1]].ends_at:%H:%M}")
    return placed


def _meeting(row):
    return row["stream"], row["subject"], row["kind"], row["teacher"], row["room"], tuple(row["occupied_slots"])


def _shared_meeting(first, second):
    return (first["group"], first["subgroup"]) != (second["group"], second["subgroup"]) and (
        first["stream"] and _meeting(first) == _meeting(second)
    )


def _shared_remote(checks, first, second):
    return (checks.plan.mode(first) == "remote" and checks.stream_key(first) == checks.stream_key(second)
            and first["teacher"] == second["teacher"] and checks.intervals(first) == checks.intervals(second))


def _usage(checks, row):
    yield "group", row["group"]
    yield from (("teacher", teacher) for teacher in checks.teachers(row))
    yield from (("room", room) for room in checks.rooms(row))


def schedule_bookings(checks, rows):
    return [*rows, *checks.retakes, *excursion_bookings(rows)]


def _operational_issues(checks, rows):
    issues = _resource_issues(checks, schedule_bookings(checks, rows))
    for event in excursion_bookings(rows):
        if checks.plan.on_practice(event["group"], event["subgroup"], date.fromisoformat(event["date"])):
            issues.append(issue("excursion_during_practice", "Экскурсия попадает в период практики", event["id"]))
    for event in checks.retakes:
        try:
            retake_row(checks, event["id"], _retake_input(event))
        except TimetableError as error:
            issues.append(issue("retake_placement_invalid", str(error), event["id"]))
    return issues


def _resource_issues(checks, rows):
    days = defaultdict(list)
    for row in rows:
        if row["date"] and not row["cancelled"] and row["occupied_slots"]:
            days[row["date"]].append((row, checks.intervals(row)))
    issues = []
    teacher_weeks = defaultdict(dict)
    for day, entries in days.items():
        usage = defaultdict(list)
        for row, intervals in entries:
            for key in _usage(checks, row):
                field, _ = key
                for other, other_intervals in usage[key]:
                    if not any(start < other_end and other_start < end for start, end in intervals
                               for other_start, other_end in other_intervals):
                        continue
                    if field == "group":
                        if row["subgroup"] and other["subgroup"] and row["subgroup"] != other["subgroup"]:
                            continue
                    elif _shared_meeting(row, other) or _shared_remote(checks, row, other):
                        continue
                    titles = {"group": "Группа", "teacher": "Преподаватель", "room": "Аудитория"}
                    issues.append(issue(f"{field}_double_booking", f"{titles[field]} уже заняты · {day}",
                                        row["id"], other["id"]))
                usage[key].append((row, intervals))
        for (field, resource), occupied in usage.items():
            if field == "room":
                meetings = defaultdict(list)
                for row, _ in occupied:
                    if row["stream"]:
                        meetings[_meeting(row)].append(row)
                for shared in meetings.values():
                    if len(shared) > 1 and sum(map(checks.attendance, shared)) > checks.room_capacity[resource]:
                        issues.append(issue("stream_room_capacity", f"Аудитория мала для всего потока · {day}",
                                            *(row["id"] for row in shared)))
            if field != "teacher":
                continue
            max_hours, _ = checks.teacher_limits.get(resource, (None, None))
            distinct = {}
            for row, _ in occupied:
                if checks.plan.mode(row) == "remote":
                    key = checks.stream_key(row), tuple(checks.intervals(row))
                else:
                    key = (checks.stream_key(row), _meeting(row)) if row["stream"] else row["id"]
                distinct[key] = row["hours"]
            if max_hours is not None and sum(distinct.values()) > max_hours:
                issues.append(issue("teacher_day_limit", f"Превышен дневной лимит преподавателя · {day}",
                                    *(row["id"] for row, _ in occupied)))
            actual = date.fromisoformat(day)
            week = actual - timedelta(days=actual.weekday())
            teacher_weeks[(resource, week)][day] = [row["id"] for row, _ in occupied]
    for (teacher, week), daily in teacher_weeks.items():
        _, max_days = checks.teacher_limits.get(teacher, (None, None))
        if max_days is not None and len(daily) > max_days:
            issues.append(issue("teacher_week_limit", f"Превышен недельный лимит дней преподавателя · {week}",
                                *(identity for ids in daily.values() for identity in ids)))
    return issues


def _daily_issues(checks, rows, *, minimum=False):
    if not checks.plan.rules.enabled:
        return []
    buckets = defaultdict(list)
    for row in rows:
        if not row["date"] or row["cancelled"] or row["kind"] == "excursion" or not checks.plan.limit(row):
            continue
        for subgroup in checks.plan.group_projections(row):
            buckets[row["group"], subgroup, row["date"]].append(row)
    issues = []
    for (group, subgroup, day), lessons in sorted(buckets.items()):
        limit = checks.plan.limit(lessons[0])
        hours = sum(row["hours"] for row in lessons)
        physical = limit.physical_education_extra and any(
            row["subject"] in checks.plan.physical_education for row in lessons
        )
        maximum = min(10, int(limit.max_pairs * 2) + 2 * physical)
        ids = sorted(row["id"] for row in lessons)
        label = f"{group} · подгруппа {subgroup} · {day}" if subgroup else f"{group} · {day}"
        if hours > maximum:
            fingerprint = hashlib.sha256(json.dumps(
                [group, subgroup, day, maximum, sorted((r["id"], r["slot"], r["hours"]) for r in lessons)]
            ).encode()).hexdigest()
            confirmed = any(fingerprint in row.get("daily_limit_ack", ()) for row in lessons)
            issues.append(issue("group_day_limit", f"{label}: {hours / 2:g} пары при лимите {maximum / 2:g}",
                                *ids, severity="warning" if confirmed else "error") | {
                                    "key": fingerprint, "group": group, "cohort": subgroup, "date": day,
                                    "hours": hours,
                                })
        elif minimum and hours < limit.min_pairs * 2:
            issues.append(issue("group_day_target", f"{label}: учебный день короче цели {limit.min_pairs:g} пары",
                                *ids, severity="warning"))
    return issues


def _timing_issues(checks, placed, expected):
    rules = checks.plan.rules
    issues = []
    if rules.no_group_windows or rules.no_teacher_windows:
        positions, lessons = window_positions(checks, placed)
        for key, periods in sorted(positions.items()):
            holes = missing_periods(periods)
            if holes:
                kind, code, cohort, day = key
                label = checks.groups[code].group_code if kind == "group" else code
                details = f"{label} · подгруппа {cohort}" if cohort else label
                numbers = ", ".join(map(str, sorted(holes)))
                issues.append(issue("schedule_window", f"{details} · {day}: окно между занятиями · слоты {numbers}",
                                    *sorted(lessons[key]), severity="warning"))
    if rules.lecture_before_practice:
        planned = planned_lectures(checks, expected)
        earliest = {}
        for row in placed:
            if row["kind"] == LECTURE:
                _, end = lesson_times(checks, row)
                for key in lecture_keys(checks, row):
                    earliest[key] = min(earliest.get(key, end), end)
        for row in placed:
            if row["kind"] in FOLLOWING:
                start, _ = lesson_times(checks, row)
                absent = [key for key in lecture_keys(checks, row)
                          if key in planned and (key not in earliest or earliest[key] > start)]
                if absent:
                    issues.append(issue("practice_before_lecture",
                                        f"{row['group']} · {row['subject_name']}: практика или лабораторная "
                                        "стоит раньше первой лекции", row["id"], severity="warning"))
    return issues


def timing_notices(batch, year, semester, lessons, rules):
    if not rules.timing:
        return []
    checks = PlacementChecks(term_batch(batch, year, semester), rules)
    placed = [row for row in lessons if row["date"] and not row["cancelled"] and row["occupied_slots"]]
    return _timing_issues(checks, [*placed, *excursion_bookings(lessons)], lessons)


def _placement_failure(checks, row):
    if row.get("date") and checks.plan.on_practice(row["group"], row["subgroup"], date.fromisoformat(row["date"])):
        return issue("practice_overlap", f"{row['group']} · {row['date']}: группа или подгруппа на практике", row["id"])
    if row.get("cancellations") and row.get("date") and row.get("slot"):
        previous = row["cancellations"][-1]
        old_end = checks.slots[previous["occupied_slots"][-1]].ends_at
        new_start = checks.slots[row["slot"]].starts_at if row["slot"] in checks.slots else None
        if new_start and (row["date"], new_start) < (previous["date"], old_end):
            return issue("makeup_before_cancelled", "Отработка должна начаться после отменённого занятия", row["id"])
    week = None if row.get("cancellations") else checks.plan.week(row)
    if row.get("date") and row["slot"]:
        resource_args = (row["workload_code"], date.fromisoformat(row["date"]), row["slot"],
                         row["room"], row["teacher"])
        remote = checks.plan.mode(row) == "remote"
        if (week and checks.lookup.check(*resource_args, remote=remote) and
                not checks.lookup.check(*resource_args, remote=remote, teaching_week=week)):
            return issue("weekly_plan_mismatch", f"Занятие относится к учебной неделе с {week:%d.%m.%Y}", row["id"])
        if (checks.bell_filter and checks.lookup.check(*resource_args, remote=remote, teaching_week=week) and
                not checks.lookup.check(*resource_args, remote=remote, teaching_week=week,
                                        bell_filter=checks.bell_filter)):
            return issue("building_bell_mismatch", "В это время действует другая сетка звонков корпуса", row["id"])
    if checks.plan.assessment(row) is not None:
        return issue("assessment_placement_invalid", "Для аттестации нужны две разные доступные аудитории "
                     "и свободные участники комиссии", row["id"])
    return issue("placement_invalid", "Недоступны дата, время, преподаватель или аудитория", row["id"])


def _unit_consistency(checks, unit):
    first = unit[0]
    mode = checks.plan.mode(first)
    fields = ("date", "cancelled") + (() if mode == "in_person" else ("teacher", "room"))
    if all(tuple(row[field] for field in fields) == tuple(first[field] for field in fields)
           and checks.intervals(row) == checks.intervals(first) for row in unit[1:]):
        return None
    return issue("stream_split", "Участники связки должны быть назначены на одно время",
                 *(row["id"] for row in unit))


def _row_choices(checks, row, day=None, teacher=None, room=None, room2=None):
    mode = checks.plan.mode(row)
    makeup = bool(row.get("cancellations"))
    candidates = checks.options(row["workload_code"], day, teacher, None if makeup else checks.plan.week(row),
                                mode == "remote", makeup)
    for option in candidates:
        if not after_cancellation(checks, row, option):
            continue
        if room is not None and option.room_code != room:
            continue
        candidate = with_placement(row | {"cancelled": False}, option, checks)
        committee = checks.plan.assessment(row)
        if committee is None:
            yield candidate
            continue
        if any(not checks.lookup.teacher_available(code, option.lesson_date, option.slot_codes)
               for code in committee):
            continue
        second_rooms = (room2,) if room2 else sorted(checks.lookup.active_rooms)
        for secondary in second_rooms:
            if secondary != option.room_code and checks.lookup.room_available(
                secondary, option.lesson_date, option.slot_codes
            ):
                yield candidate | {"room2": secondary}


def _unit_choices(checks, unit, *, day=None, teacher=None, room=None, room2=None, selected=None,
                  manual=False, clock=None):
    """Yield the allowed room and teacher combinations for one common time."""
    first, *peers = unit
    primary = (selected,) if selected is not None else _row_choices(checks, first, day, teacher, room, room2)
    for row in primary:
        if clock is not None and clock():
            return
        if not peers:
            yield [row]
            continue
        matching = []
        mode = checks.plan.mode(first)
        if mode in {"in_person", "remote"}:
            actual = date.fromisoformat(row["date"])
            for peer in peers:
                preferred_teacher = row["teacher"] if mode == "remote" else (
                    peer["teacher"] if manual and peer["date"] else None
                )
                choices = [choice for choice in _row_choices(checks, peer, actual, preferred_teacher)
                           if checks.intervals(choice) == checks.intervals(row)]
                if manual:
                    choices.sort(key=lambda choice: choice["room"] != peer["room"])
                matching.append(choices)
        else:
            for peer in peers:
                aligned = peer | {key: row[key] for key in ("date", "slot", "room", "teacher")} | {"cancelled": False}
                option = checks.option(aligned)
                matching.append([with_placement(aligned, option, checks)] if option else [])
        for others in product(*matching):
            if clock is not None and clock():
                return
            placements = [row, *others]
            if selected is not None or not _resource_issues(checks, placements):
                yield placements


def schedule_issues(batch, year, semester, lessons, *, publication=False, amendment=False, rules=None, retakes=()):
    selected = term_batch(batch, year, semester)
    checks = PlacementChecks(selected, rules, retakes)
    lessons = [checks.plan.decorate(row) for row in lessons]
    issues = []
    checked = []
    expected = initial_lessons(selected, year, semester)
    if Counter(row["id"] for row in expected) != Counter(row["id"] for row in lessons):
        issues.append(issue("hours_differ", "Состав занятий отличается от утверждённой учебной нагрузки"))
    missing = []
    for row in lessons:
        if row["cancelled"] and amendment and row.get("reason") and row["date"]:
            issues.append(issue("cancelled_hours", f"Отменено без отработки · {row['hours']} ак. ч.", row["id"],
                                severity="warning"))
            continue
        if not row["date"] or row["cancelled"]:
            missing.append(row["id"])
            continue
        option = checks.option(row)
        if option is None:
            issues.append(_placement_failure(checks, row))
        else:
            checked.append(with_placement(row, option, checks))
    if missing:
        issues.append(issue("unplaced_lessons", f"Неразмещённых занятий: {len(missing)}", *missing,
                            severity="error" if publication else "warning"))
    checked_by_id = {row["id"]: row for row in checked}
    actual = [checked_by_id.get(row["id"], row) for row in lessons if row["id"] in checked_by_id or row["cancelled"]]
    issues.extend(_operational_issues(checks, actual))
    bookings = schedule_bookings(checks, actual)
    issues.extend(_daily_issues(checks, bookings, minimum=True))
    issues.extend(_timing_issues(checks, [row for row in bookings if not row["cancelled"]], lessons))
    for unit in checks.stream_units(lessons):
        conflict = _unit_consistency(checks, unit)
        if conflict:
            issues.append(conflict)
    if publication:
        report = analyze_schedule_readiness(selected)
        groups = {item.group_code for item in selected.workloads}
        physical_workloads = {row["workload_code"] for row in lessons if checks.plan.mode(row) != "remote"}
        for entry in report.issues:
            if entry.code == "no_suitable_room" and entry.object_code not in physical_workloads:
                continue
            if entry.code == "curriculum_hours_remaining":
                if entry.semester == semester and entry.group_code in groups:
                    issues.append(issue(entry.code, f"{entry.group_code} · {entry.discipline_code}: "
                                        f"не распределено {entry.difference_hours} ак. ч. учебного плана"))
            elif entry.severity.value == "error" or entry.semester in (None, semester):
                issues.append(issue(entry.code, entry.message, severity=entry.severity.value))
    return issues


def _assert_valid_placement(checks, row):
    option = checks.option(row)
    if option is None:
        failure = _placement_failure(checks, row)
        raise TimetableError(failure["message"], [failure])
    return with_placement(row, option, checks)


def edit_lessons(batch, year, semester, lessons, lesson_id, changes, *, scope="one", amendment=False,
                 rules=None, allow_daily_overload=False, makeup=False, retakes=()):
    checks = PlacementChecks(term_batch(batch, year, semester), rules, retakes)
    lessons = [checks.plan.decorate(row) for row in lessons]
    target = next((row for row in lessons if row["id"] == lesson_id), None)
    if target is None:
        raise TimetableError("Занятие не найдено")
    if makeup and (scope != "one" or not target["cancelled"] or not target["date"]
                   or changes.get("cancelled") is not False or not changes.get("date")):
        raise TimetableError("Отработку можно назначить только для отменённого занятия")
    if (target["cancelled"] and not makeup and changes.get("cancelled") is False
            and any(key in changes and changes[key] != target[key] for key in ("date", "slot"))):
        raise TimetableError("Для новой даты выберите «Назначить отработку»")
    if amendment and (scope != "one" or not changes.get("reason")):
        raise TimetableError("Для опубликованного расписания измените одну дату и укажите причину")
    if allow_daily_overload and not changes.get("reason"):
        raise TimetableError("Укажите причину превышения дневного лимита")
    if changes.get("cancelled") and (not target["date"] or not changes.get("reason")):
        raise TimetableError("Отмена требует даты занятия и причины")
    if changes.get("excursion") and not changes.get("cancelled"):
        raise TimetableError("Экскурсия оформляется вместо отменённого занятия")
    if scope == "series" and (not target["date"] or not changes.get("date") or changes.get("cancelled")):
        raise TimetableError("Серию можно перенести для уже размещённого занятия")
    anchors = {checks.stream_key(target): target}
    original = date.fromisoformat(target["date"]) if scope == "series" else None
    if original:
        for row in lessons:
            if (row["date"] and not row["pinned"] and not row["cancelled"]
                    and row["workload_code"] == target["workload_code"] and row["slot"] == target["slot"]
                    and row["room"] == target["room"] and row["teacher"] == target["teacher"]
                    and (date.fromisoformat(row["date"]) - original).days % 14 == 0):
                anchors.setdefault(checks.stream_key(row), row)
    existing = [row for row in lessons if checks.stream_key(row) not in anchors]
    updates = {}
    for unit in checks.stream_units(lessons):
        anchor = anchors.get(checks.stream_key(unit[0]))
        if anchor is None:
            continue
        if makeup:
            if not all(row["cancelled"] for row in unit):
                raise TimetableError("Сначала отмените занятие для всех участников связки")
            unit = [prepare_makeup(row) for row in unit]
            anchor = next(row for row in unit if row["id"] == anchor["id"])
        peers = [row for row in unit if row["id"] != anchor["id"]]
        updated = anchor | changes
        if original and anchor["id"] != target["id"]:
            shift = date.fromisoformat(changes["date"]) - original
            updated["date"] = (date.fromisoformat(anchor["date"]) + shift).isoformat()
        sync = {field: changes[field] for field in ("pinned", "reason") if field in changes}
        if updated["date"] is None:
            if updated["pinned"] or amendment:
                raise TimetableError("Выберите дату занятия")
            cleared = {"date": None, "slot": None, "room": None, "occupied_slots": [], "cancelled": False}
            if checks.plan.rules.enabled:
                cleared.update(room2=None, teaching_week=None, starts_at=None, ends_at=None)
            chosen = [row | sync | cleared for row in unit]
        elif updated["cancelled"]:
            chosen = [row | {"cancelled": True, "reason": changes["reason"], "pinned": False,
                             "excursion": changes.get("excursion")} for row in unit]
        else:
            updated = _assert_valid_placement(checks, updated)
            choices = _unit_choices(checks, [anchor, *peers], selected=updated, manual=True)
            conflicts = []
            for chosen in choices:
                rows = [*existing, *updates.values(), *chosen]
                conflicts = _resource_issues(checks, schedule_bookings(checks, rows))
                if not conflicts:
                    break
            else:
                if conflicts:
                    raise TimetableError(conflicts[0]["message"], conflicts)
                raise TimetableError("Не удалось одновременно разместить всех участников связки")
            chosen = [row | sync | ({"excursion": None} if row.get("excursion") else {}) for row in chosen]
        updates.update((row["id"], row) for row in chosen)
    changed = [updates.get(row["id"], row) for row in lessons]
    conflicts = _operational_issues(checks, changed)
    if conflicts:
        raise TimetableError(conflicts[0]["message"], conflicts)
    limits = [entry for entry in _daily_issues(checks, schedule_bookings(checks, changed)) if entry["severity"] == "error"]
    if limits and not allow_daily_overload:
        raise TimetableError(limits[0]["message"], limits)
    if limits:
        for row in changed:
            if row["id"] in updates:
                keys = [entry["key"] for entry in limits if row["id"] in entry["lesson_ids"]]
                if keys:
                    row["daily_limit_ack"] = list(dict.fromkeys([*row.get("daily_limit_ack", ()), *keys]))
    return changed


def placement_options(batch, year, semester, lessons, lesson_id, *, day=None, teacher=None, room=None,
                      room2=None, limit=80, include_restricted=False,
                      rules=None, retakes=(), makeup=False):
    checks = PlacementChecks(term_batch(batch, year, semester), rules, retakes)
    lessons = [checks.plan.decorate(row) for row in lessons]
    target = next((row for row in lessons if row["id"] == lesson_id), None)
    if target is None:
        raise TimetableError("Занятие не найдено")
    key = checks.stream_key(target)
    peers = [row for row in lessons if row["id"] != lesson_id and checks.stream_key(row) == key]
    if makeup:
        if not target["date"] or not all(row["cancelled"] for row in (target, *peers)):
            raise TimetableError("Отработка доступна только для отменённого занятия")
        target = prepare_makeup(target)
        peers = list(map(prepare_makeup, peers))
    rows = [row for row in lessons if checks.stream_key(row) != key]
    options = []
    nearby = defaultdict(list)
    for row in schedule_bookings(checks, rows):
        if not row["date"] or row["cancelled"]:
            continue
        actual = date.fromisoformat(row["date"])
        nearby[actual - timedelta(days=actual.weekday())].append(row)
    seen = set()
    for proposed in _unit_choices(checks, [target, *peers], day=day, teacher=teacher,
                                  room=room, room2=room2, manual=True):
        marked = {row["group"]: mode for row in proposed if (mode := checks.plan.day_mode(row))}
        if marked and not include_restricted:
            continue
        row = proposed[0]
        identity = (row["date"], row["slot"], row["teacher"], row["room"], row.get("room2"))
        if identity in seen:
            continue
        actual = date.fromisoformat(row["date"])
        week = actual - timedelta(days=actual.weekday())
        excursions = [event for event in excursion_bookings(proposed) if event["date"] == row["date"]]
        combined = [*nearby[week], *proposed, *excursions]
        if _resource_issues(checks, combined):
            continue
        seen.add(identity)
        picked = {key: row[key] for key in ("date", "slot", "teacher", "room")}
        if checks.plan.rules.enabled:
            if row.get("two_rooms"):
                picked["room2"] = row["room2"]
            linked = [{"id": peer["id"], "group": peer["group"], "subgroup": peer["subgroup"],
                       "subject_name": peer["subject_name"], "teacher": peer["teacher"], "room": peer["room"]}
                      for peer in proposed[1:]]
            warnings = [entry["message"] for entry in _daily_issues(checks, combined) if entry["severity"] == "error"]
            if warnings:
                picked["warnings"] = warnings
            if linked:
                picked["linked"] = linked
            if marked:
                picked["day_modes"] = marked
        options.append(picked)
        if len(options) >= limit:
            break
    return options


def _retake_input(row):
    return Retake(workload=row["workload_code"], date=date.fromisoformat(row["date"]),
                  slot=row["slot"], teacher=row["teacher"], room=row["room"],
                  hours=row["hours"], subgroup=row["subgroup"])


def retake_options(batch, year, semester, lessons, retakes, request, *, rules=None, identity=None):
    others = [row for row in retakes if row["id"] != identity]
    checks = PlacementChecks(term_batch(batch, year, semester), rules, others)
    if request.workload not in checks.workloads:
        raise TimetableError("Выберите дисциплину из нагрузки этого семестра")
    existing = [row for row in schedule_bookings(checks, lessons) if row["date"]
                and abs((date.fromisoformat(row["date"]) - request.date).days) < 7]
    choices = []
    for slot in sorted(checks.slots.values(), key=lambda item: (item.starts_at, item.slot_code)):
        if slot.academic_year != year:
            continue
        try:
            candidate = retake_row(checks, identity or "new-retake", request.model_copy(update={"slot": slot.slot_code}))
        except TimetableError:
            continue
        combined = [*existing, candidate]
        if _resource_issues(checks, combined) or any(entry["severity"] == "error"
                                                      for entry in _daily_issues(checks, combined)):
            continue
        choices.append({"slot": candidate["slot"], "starts_at": candidate["starts_at"],
                        "ends_at": candidate["ends_at"]})
    return choices


def change_retake(batch, year, semester, lessons, retakes, identity, record, *, rules=None, existing=False):
    others = [row for row in retakes if row["id"] != identity]
    if existing and len(others) == len(retakes):
        raise TimetableError("Пересдача не найдена")
    if record is None:
        return others
    if len(others) >= 3000:
        raise TimetableError("Достигнут предел числа пересдач в семестре")
    checks = PlacementChecks(term_batch(batch, year, semester), rules, others)
    retake = retake_row(checks, identity, record)
    combined = [*schedule_bookings(checks, lessons), retake]
    conflicts = _resource_issues(checks, combined)
    conflicts.extend(entry for entry in _daily_issues(checks, combined) if entry["severity"] == "error")
    if conflicts:
        raise TimetableError(conflicts[0]["message"], conflicts)
    return [*others, retake]


def practice_calendar(batch, year, semester, rules):
    return RulePlan(term_batch(batch, year, semester), rules).practice_schedule()


def apply_rules(batch, year, semester, lessons, rules, retakes=()):
    checks = PlacementChecks(term_batch(batch, year, semester), rules, retakes)
    normalized = []
    for row in lessons:
        if rules.enabled:
            row = checks.plan.decorate(row)
        else:
            row = {key: value for key, value in row.items() if key not in {
                "mode", "link_type", "room2", "committee", "planned_week", "teaching_week", "two_rooms", "daily_limit_ack",
                "starts_at", "ends_at",
            }}
            row["stream"] = checks.workloads[row["workload_code"]].stream
        normalized.append(_assert_valid_placement(checks, row) if row["date"] and not row["cancelled"] else row)
    conflicts = _operational_issues(checks, normalized)
    conflicts.extend(entry for entry in _daily_issues(checks, schedule_bookings(checks, normalized))
                     if entry["severity"] == "error")
    conflicts.extend(entry for unit in checks.stream_units(normalized) if (entry := _unit_consistency(checks, unit)))
    if conflicts:
        raise TimetableError(conflicts[0]["message"], conflicts)
    return normalized


def weekly_report(lessons, catalog):
    planned, actual, group_hours = Counter(), Counter(), defaultdict(lambda: [0.0, 0.0])
    counts = catalog.get("group_subgroups", {})
    by_code = {row["workload_code"]: row for row in lessons}
    for row in lessons:
        code = row["workload_code"]
        if not row.get("planned_week"):
            continue
        planned[code, row["planned_week"]] += row["hours"]
        weight = 1 / counts.get(row["group"], 1) if row["subgroup"] else 1
        group_hours[row["group"], row["planned_week"]][0] += row["hours"] * weight
        if row.get("teaching_week") and row["date"] and not row["cancelled"]:
            actual[code, row["teaching_week"]] += row["hours"]
            group_hours[row["group"], row["teaching_week"]][1] += row["hours"] * weight
    return {
        "workloads": [{"workload": code, "week": week, "planned": planned[code, week], "scheduled": actual[code, week],
                       "group": by_code[code]["group"], "subject": by_code[code]["subject_name"]}
                      for code, week in sorted(planned.keys() | actual.keys())],
        "groups": [{"group": group, "week": week, "planned": round(hours[0], 4), "scheduled": round(hours[1], 4)}
                   for (group, week), hours in sorted(group_hours.items())],
    }


def suggest_weekly_hours(batch, year, semester, workload_code, lessons=(), *, rules=None):
    """Propose a weekly graph using the calendar and the teacher's available intervals."""
    checks = PlacementChecks(term_batch(batch, year, semester), rules)
    workload = checks.workloads.get(workload_code)
    if workload is None:
        raise TimetableError("Строка нагрузки не найдена")
    days = defaultdict(set)
    for candidate in checks.options(workload_code, None, None, None, True):
        if checks.plan.day_mode({"group": workload.group_code, "date": candidate.lesson_date.isoformat()}):
            continue
        start = checks.slots[candidate.slot_codes[0]].starts_at
        end = checks.slots[candidate.slot_codes[-1]].ends_at
        days[candidate.teaching_week_start, candidate.lesson_date].add((end, start))
    capacity = Counter()
    duration = workload.event_duration_hours
    for (week, _), intervals in days.items():
        previous = None
        for end, start in sorted(intervals):
            if previous is None or start >= previous:
                capacity[week] += 1
                previous = end
    count = workload.total_academic_hours // duration
    if sum(capacity.values()) < count:
        raise TimetableError("У преподавателя и группы недостаточно доступных интервалов по неделям")
    other_hours = Counter()
    for row in lessons:
        if row["workload_code"] == workload_code or row["teacher"] != workload.teacher_code or row["cancelled"]:
            continue
        week = row.get("planned_week") or row.get("teaching_week")
        if week:
            other_hours[date.fromisoformat(week)] += row["hours"]
    allocated = Counter()
    for _ in range(count):
        week = min((week for week in capacity if allocated[week] < capacity[week]),
                   key=lambda week: ((other_hours[week] / duration + allocated[week]) / capacity[week],
                                     allocated[week], week))
        allocated[week] += 1
    return [{"week": week.isoformat(), "hours": events * duration} for week, events in sorted(allocated.items())]


def generate_lessons(batch, year, semester, lessons, *, seed=0, time_limit=30, rules=None, retakes=()):
    deadline = monotonic() + time_limit
    selected = term_batch(batch, year, semester)
    if len(lessons) > 2000:
        from rasp.application.timetable_scaling import generate_large_schedule

        checks = PlacementChecks(selected, rules, retakes)
        return generate_large_schedule(checks, [checks.plan.decorate(row) for row in lessons], deadline)
    if (rules and rules.enabled) or retakes or any(row.get("excursion") or row.get("cancellations") for row in lessons):
        from rasp.application.timetable_optimizer import optimize_with_rules

        checks = PlacementChecks(selected, rules, retakes)
        prepared = [checks.plan.decorate(row) for row in lessons]
        return optimize_with_rules(checks, prepared, seed=seed, time_limit=time_limit, deadline=deadline)
    _, result = solve_schedule_batch(selected, SolverOptions(seed=seed, time_limit_seconds=time_limit))
    diagnostics = [issue(d.code, d.message, *d.demand_codes, severity=d.severity.value) for d in result.diagnostics]
    assigned = {item.demand_code: item for item in result.assignments}
    has_joint_rows = any(row["stream"] or row["subgroup"] for row in lessons)
    if not assigned and not has_joint_rows:
        return lessons, diagnostics
    checks = PlacementChecks(selected)
    proposed = {row["id"]: row for row in lessons}
    fixed = [row for row in lessons if row["pinned"] or row["cancelled"]]
    if not fixed and not has_joint_rows:
        for row in lessons:
            assignment = assigned.get(row["id"])
            if assignment:
                proposed[row["id"]] = row | {"date": assignment.lesson_date.isoformat(),
                    "slot": assignment.slot_code, "room": assignment.room_code,
                    "teacher": assignment.teacher_code, "occupied_slots": list(assignment.occupied_slot_codes)}
        if not _resource_issues(checks, list(proposed.values())):
            return list(proposed.values()), diagnostics
    # Retain fixed placements and repair clashes with the proposed schedule.
    by_day = defaultdict(list)
    teacher_days = defaultdict(set)
    for row in fixed:
        if row["date"] and not row["cancelled"]:
            actual = date.fromisoformat(row["date"])
            by_day[actual].append(row)
            for teacher in checks.teachers(row):
                teacher_days[teacher, actual - timedelta(days=actual.weekday())].add(actual)
    units = checks.stream_units(lessons)
    expired = []
    for unit in units:
        if any(row["pinned"] or row["cancelled"] for row in unit):
            continue
        for row in unit:
            proposed[row["id"]] = row | {"date": None, "slot": None, "room": None, "occupied_slots": []}
        if monotonic() >= deadline:
            expired.extend(item["id"] for item in unit)
            continue
        row = unit[0]
        assignment = assigned.get(row["id"])
        day_options = checks.options(row["workload_code"], None)
        if assignment:
            original = assignment.lesson_date
            preferred_week = original - timedelta(days=original.weekday())
            day_options = sorted(day_options, key=lambda op: (
                abs((op.teaching_week_start - preferred_week).days), abs((op.lesson_date - original).days),
                (op.slot_codes[0], op.room_code) != (assignment.slot_code, assignment.room_code),
            ))
        for option in day_options:
            if monotonic() >= deadline:
                expired.extend(item["id"] for item in unit)
                break
            day = option.lesson_date
            week = day - timedelta(days=day.weekday())
            placements = [with_placement(item, option) for item in unit]
            if any(checks.option(peer) is None for peer in placements[1:]):
                continue
            teachers = {code for item in placements for code in checks.teachers(item)}
            if any(maximum is not None and day not in teacher_days[code, week]
                   and len(teacher_days[code, week]) >= maximum
                   for code in teachers for _, maximum in (checks.teacher_limits[code],)):
                continue
            if not _resource_issues(checks, [*by_day[day], *placements]):
                proposed.update((item["id"], item) for item in placements)
                by_day[day].extend(placements)
                for teacher in teachers:
                    teacher_days[teacher, week].add(day)
                break
        else:
            diagnostics.append(issue("fixed_placement_conflict", "Недостаточно свободных интервалов для занятия",
                                     row["id"], severity="warning"))
    if expired:
        diagnostics.append(issue("generation_deadline", "Время расчёта истекло", *expired, severity="warning"))
    return list(proposed.values()), diagnostics
