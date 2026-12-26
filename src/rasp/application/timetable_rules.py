"""Versioned semester settings for weekly graphs, links and assessment resources."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Annotated, Literal

from pydantic import Field, model_validator

from rasp.domain.models import CalendarExceptionType, CalendarPeriodType, Code, DomainModel, LessonType, ShortText
from rasp.solver.placements import PlacementLookup, STUDY_WEEK_DAYS


class TimetableError(ValueError):
    def __init__(self, message, issues=()):
        super().__init__(message)
        self.issues = list(issues)


class WeekHours(DomainModel):
    week: date
    hours: int = Field(ge=1, le=500)


class InPersonLink(DomainModel):
    workloads: tuple[Code, ...] = Field(min_length=2, max_length=20)


class RemoteLink(InPersonLink):
    meetings: int | None = Field(default=None, ge=0, le=10000)
    percent: int | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def count_or_percent(self):
        if (self.meetings is None) == (self.percent is None):
            raise ValueError("specify meetings or percent")
        return self


Pairs = Annotated[float, Field(ge=0, le=5, multiple_of=0.5)]


class DailyLimit(DomainModel):
    course: int = Field(ge=1, le=6)
    program_base: Literal["9", "11"]
    min_pairs: Pairs = 0
    max_pairs: Annotated[Pairs, Field(ge=0.5)] = 5
    physical_education_extra: bool = False

    @model_validator(mode="after")
    def minimum_fits_maximum(self):
        if self.min_pairs > self.max_pairs:
            raise ValueError("min_pairs must be at most max_pairs")
        return self


DEFAULT_DAILY_LIMIT = DailyLimit(course=1, program_base="9")


class Assessment(DomainModel):
    workload: Code
    committee: tuple[Code, ...] = Field(default=(), max_length=20)


class BuildingBell(DomainModel):
    building: Code
    shift: Code
    weekday: int | None = Field(default=None, ge=0, le=6)
    parity: Literal["all", "odd", "even"] = "all"


class GroupDay(DomainModel):
    group: Code
    day: date
    mode: Literal["closed", "frozen"]


class PracticePeriod(DomainModel):
    group: Code
    subgroup: Code | None = None
    kind: Literal["training", "industrial"]
    title: ShortText
    place: ShortText | None = None
    starts_on: date
    ends_on: date
    hours_per_day: int = Field(default=0, ge=0, le=16)

    @model_validator(mode="after")
    def dates_are_ordered(self):
        if self.ends_on < self.starts_on:
            raise ValueError("practice ends before it starts")
        return self


class ScheduleRules(DomainModel):
    weekly: dict[Code, tuple[WeekHours, ...]] = Field(default_factory=dict, max_length=10_000)
    in_person: tuple[InPersonLink, ...] = Field(default=(), max_length=1000)
    remote: tuple[RemoteLink, ...] = Field(default=(), max_length=1000)
    remote_workloads: tuple[Code, ...] = Field(default=(), max_length=10_000)
    streams: tuple[InPersonLink, ...] = Field(default=(), max_length=1000)
    daily: tuple[DailyLimit, ...] = Field(default=(), max_length=12)
    physical_education_subjects: tuple[Code, ...] = Field(default=(), max_length=100)
    assessments: tuple[Assessment, ...] = Field(default=(), max_length=1000)
    bells: tuple[BuildingBell, ...] = Field(default=(), max_length=2000)
    default_shift: Code | None = None
    no_group_windows: bool = False
    no_teacher_windows: bool = False
    lecture_before_practice: bool = False
    days: tuple[GroupDay, ...] = Field(default=(), max_length=5000)
    practices: tuple[PracticePeriod, ...] = Field(default=(), max_length=1000)

    @property
    def enabled(self):
        return bool(self.weekly or self.in_person or self.remote or self.remote_workloads or self.streams
                    or self.daily or self.assessments
                    or self.bells or self.default_shift or self.no_group_windows or self.no_teacher_windows
                    or self.lecture_before_practice or self.days or self.practices)

    @property
    def timing(self):
        return self.no_group_windows or self.no_teacher_windows or self.lecture_before_practice


class RulePlan:
    def __init__(self, batch, rules=None, *, lookup=None):
        self.rules = rules or ScheduleRules()
        self.lookup = lookup or PlacementLookup(batch)
        self.workloads = self.lookup.workloads
        self.groups = self.lookup.groups
        self.expected_week = {}
        self.links = {}
        self.remote_workloads = set(self.rules.remote_workloads)
        self.assessments = {}
        self.limits = {}
        self.bells = {}
        self.rooms = {item.room_code: item.building_code for item in batch.rooms}
        self.day_modes = {}
        self.practice_days = defaultdict(list)
        self.physical_education = set(self.rules.physical_education_subjects)
        self.cohorts = self._cohort_labels()
        self.by_workload = {
            code: tuple(f"{code}#{number:03d}" for number in range(
                1, row.total_academic_hours // row.event_duration_hours + 1))
            for code, row in self.workloads.items()
        } if self.rules.enabled else {}
        self._weekly()
        self._daily()
        self._assessments()
        if self.remote_workloads - self.by_workload.keys() or self.remote_workloads & self.assessments.keys():
            raise TimetableError("Для дистанционного занятия укажите нагрузку семестра без двух аудиторий")
        for config in (*self.rules.streams, *self.rules.in_person):
            if self.remote_workloads.intersection(config.workloads):
                raise TimetableError("Дистанционная нагрузка не может входить в очную связку или поток")
        self._link_rows(self.rules.streams, "stream")
        self._link_rows(self.rules.remote, "remote")
        self._link_rows(self.rules.in_person, "in_person")
        self._timing(batch)
        self._practice_periods(batch)

    def _practice_periods(self, batch):
        if not self.rules.practices:
            return
        terms = {(row.academic_year, row.semester) for row in self.workloads.values()}
        years = {year for year, _ in terms}
        periods = [p for p in batch.calendar_periods if (p.academic_year, p.semester) in terms
                   and p.period_type in {CalendarPeriodType.TEACHING, CalendarPeriodType.PRACTICE,
                                         CalendarPeriodType.EXAM_SESSION}]
        if not periods:
            raise TimetableError("Для практики нужен календарь семестра")
        first, last = min(p.starts_on for p in periods), max(p.ends_on for p in periods)
        holidays = {item.exception_date for item in batch.calendar_exceptions
                    if item.academic_year in years and item.exception_type is CalendarExceptionType.HOLIDAY}
        working = {item.exception_date for item in batch.calendar_exceptions
                   if item.academic_year in years and item.exception_type is CalendarExceptionType.WORKING_DAY}
        breaks = [p for p in batch.calendar_periods if p.academic_year in years
                  and p.period_type in {CalendarPeriodType.HOLIDAY, CalendarPeriodType.VACATION}]
        for practice in self.rules.practices:
            group = self.groups.get(practice.group)
            if group is None or practice.subgroup and practice.subgroup not in self.cohorts[practice.group]:
                raise TimetableError("Выберите действующую группу или подгруппу для практики")
            if not first <= practice.starts_on <= practice.ends_on <= last:
                raise TimetableError(f"{practice.title}: даты должны находиться в календаре семестра")
            week_days = STUDY_WEEK_DAYS.get(group.study_week_type or "")
            if week_days is None:
                raise TimetableError(f"{practice.group}: укажите пятидневную или шестидневную неделю")
            day = practice.starts_on
            available = False
            while day <= practice.ends_on:
                if day not in holidays and (day in working or (
                    day.weekday() < week_days and not any(p.starts_on <= day <= p.ends_on for p in breaks)
                )):
                    key = practice.group, day
                    if self.on_practice(practice.group, practice.subgroup, day):
                        raise TimetableError(f"{practice.group} · {day:%d.%m.%Y}: периоды практики пересекаются")
                    self.practice_days[key].append(practice)
                    available = True
                day += timedelta(days=1)
            if not available:
                raise TimetableError(f"{practice.title}: в этом периоде нет учебных дней")

    def on_practice(self, group, subgroup, day):
        return any(not subgroup or not practice.subgroup or subgroup == practice.subgroup
                   for practice in self.practice_days.get((group, day), ()))

    def practice_schedule(self):
        return [
            {"group": group, "date": day.isoformat(), "subgroup": practice.subgroup, "kind": practice.kind,
             "title": practice.title, "place": practice.place, "hours": practice.hours_per_day}
            for (group, day), periods in sorted(self.practice_days.items()) for practice in periods
        ]

    def _timing(self, batch):
        if not (self.rules.bells or self.rules.default_shift or self.rules.days):
            return
        terms = {(row.academic_year, row.semester) for row in self.workloads.values()}
        years = {year for year, _ in terms}
        shifts = {slot.shift_code for slot in batch.bell_slots if slot.academic_year in years}
        buildings = {item.building_code for item in batch.buildings if item.active}
        for rule in self.rules.bells:
            if rule.building not in buildings or rule.shift not in shifts:
                raise TimetableError("Выберите действующий корпус и смену из сетки звонков семестра")
            key = rule.building, rule.weekday, rule.parity
            if key in self.bells:
                raise TimetableError("Для корпуса уже задана смена на этот день и тип недели")
            self.bells[key] = rule.shift
        if self.rules.default_shift and self.rules.default_shift not in shifts:
            raise TimetableError("Общая смена отсутствует в сетке звонков семестра")
        mapped = set(self.bells.values())
        self.common_shifts = {self.rules.default_shift} if self.rules.default_shift else shifts - mapped
        periods = [p for p in batch.calendar_periods if (p.academic_year, p.semester) in terms and
                   p.period_type in {CalendarPeriodType.TEACHING, CalendarPeriodType.EXAM_SESSION}]
        if not periods:
            raise TimetableError("Укажите календарь учебных недель семестра")
        teaching = [p.starts_on for p in periods if p.period_type is CalendarPeriodType.TEACHING]
        first = min(teaching or [p.starts_on for p in periods])
        self.first_week = first - timedelta(days=first.weekday())
        end = max(p.ends_on for p in periods)
        start = min(p.starts_on for p in periods)
        transferred = {r.transferred_to for r in batch.calendar_exceptions
                       if r.academic_year in years and r.exception_type is CalendarExceptionType.TRANSFERRED_DAY
                       and start <= r.exception_date <= end}
        group_codes = {row.group_code for row in self.workloads.values()}
        for rule in self.rules.days:
            key = rule.group, rule.day.isoformat()
            if rule.group not in group_codes or not (start <= rule.day <= end or rule.day in transferred):
                raise TimetableError("Выберите группу и дату из календаря данного семестра")
            if key in self.day_modes:
                raise TimetableError("Для этой группы и даты уже задан режим дня")
            self.day_modes[key] = rule.mode

    def bell_allows(self, group, room, day, week, shift):
        if not self.rules.bells and not self.rules.default_shift:
            return True
        building = self.rooms.get(room) if room else self.groups[group].primary_building_code
        parity = "odd" if ((week - self.first_week).days // 7) % 2 == 0 else "even"
        weekday = day.weekday()
        for key in ((building, weekday, parity), (building, weekday, "all"),
                    (building, None, parity), (building, None, "all")):
            if key in self.bells:
                return shift == self.bells[key]
        return shift in self.common_shifts

    def day_mode(self, row):
        return self.day_modes.get((row["group"], row["date"]))

    def fixed(self, unit):
        return any(row["pinned"] or row["cancelled"] or row.get("cancellations") or
                   self.day_mode(row) == "frozen" for row in unit)

    def _workload(self, code):
        if code not in self.by_workload:
            raise TimetableError(f"Строка нагрузки {code} отсутствует в этом семестре")
        return self.workloads[code]

    def _weekly(self):
        for code, entries in self.rules.weekly.items():
            row = self._workload(code)
            eligible = self.lookup.teaching_weeks(code)
            weeks = set()
            planned = []
            for item in sorted(entries, key=lambda cell: cell.week):
                if item.week.weekday() != 0 or item.week not in eligible or item.week in weeks:
                    raise TimetableError(f"{code} · {item.week:%d.%m.%Y}: выберите отдельный понедельник учебной недели")
                if item.hours % row.event_duration_hours:
                    raise TimetableError(f"{code}: часы недели должны делиться на длительность занятия")
                weeks.add(item.week)
                planned.extend([item.week] * (item.hours // row.event_duration_hours))
            if len(planned) != len(self.by_workload[code]):
                raise TimetableError(f"{code}: сумма часов по неделям должна равняться {row.total_academic_hours} ак. ч.")
            self.expected_week.update(zip(self.by_workload[code], planned, strict=True))

    def _daily(self):
        for limit in self.rules.daily:
            key = (limit.course, limit.program_base)
            if key in self.limits:
                raise TimetableError(f"Лимит для курса {limit.course} после {limit.program_base} классов повторяется")
            self.limits[key] = limit
        if self.physical_education - {row.discipline_code for row in self.workloads.values()}:
            raise TimetableError("Выберите физкультуру из дисциплин данного семестра")

    def _assessments(self):
        for assessment in self.rules.assessments:
            code = assessment.workload
            row = self._workload(code)
            if row.lesson_type not in {LessonType.EXAM, LessonType.CREDIT}:
                raise TimetableError(f"{code}: две аудитории можно указать для экзамена или зачёта")
            if code in self.assessments or len(set(assessment.committee)) != len(assessment.committee):
                raise TimetableError(f"{code}: повтор аттестации или участника комиссии")
            if set(assessment.committee) - self.lookup.active_teachers:
                raise TimetableError(f"{code}: в комиссии есть преподаватель вне действующего справочника")
            self.assessments[code] = assessment.committee

    def _link_rows(self, configs, mode):
        used = set()
        for config in configs:
            codes = config.workloads
            loads = tuple(map(self._workload, codes))
            cohorts = {(row.group_code, row.subgroup) for row in loads}
            if len(cohorts) != len(codes) or len(set(codes)) != len(codes) or used.intersection(codes):
                raise TimetableError("Участник указан несколько раз в связках одного формата")
            if any(row.stream or row.workload_row_code in self.assessments for row in loads):
                raise TimetableError("Участники связки должны быть отдельными строками без потока и двухкабинетной аттестации")
            if len({row.event_duration_hours for row in loads}) != 1:
                raise TimetableError("В связке длительность занятий должна совпадать")
            configured = [code in self.rules.weekly for code in codes]
            if any(configured) and not all(configured):
                raise TimetableError("Заполните недельные графики всех участников связки")
            if mode == "in_person":
                if len({row.group_code for row in loads}) != 1 or any(row.subgroup is None for row in loads):
                    raise TimetableError("Очная связка объединяет разные подгруппы одной группы")
            elif mode == "remote":
                signatures = {(self.groups[row.group_code].specialty_code, self.groups[row.group_code].course,
                               row.discipline_code, row.teacher_code, row.lesson_type) for row in loads}
                subgroup_mode = {bool(row.subgroup) for row in loads}
                if len(signatures) != 1 or loads[0].lesson_type is not LessonType.PRACTICE or len(subgroup_mode) != 1:
                    raise TimetableError("ДО-связка требует совместимых практик одного преподавателя и одинакового уровня группировки")
            elif len({(row.discipline_code, row.lesson_type, row.teacher_code) for row in loads}) != 1:
                raise TimetableError("Поток требует общей дисциплины, вида занятия и преподавателя")
            used.update(codes)
            layers = self._matching_layers(codes)
            if mode == "stream" and any(len(layers) != len(self.by_workload[code]) for code in codes):
                raise TimetableError("У всех участников потока должны совпадать занятия и недельные графики")
            if mode == "remote":
                count = config.meetings
                if count is None:
                    count = (len(layers) * config.percent + 50) // 100
                if count > len(layers):
                    raise TimetableError(f"Для {count} ДО-занятий есть только {len(layers)} совпадающих занятий по неделям")
                layers = [layers[index * len(layers) // count] for index in range(count)]
            for layer in layers:
                for identity in layer:
                    self.links[identity] = mode, layer

    def _matching_layers(self, codes):
        by_week = []
        for code in codes:
            weeks = defaultdict(list)
            for identity in self.by_workload[code]:
                if identity not in self.links:
                    weeks[self.expected_week.get(identity)].append(identity)
            by_week.append(weeks)
        common = set.intersection(*(set(weeks) for weeks in by_week))
        if None in common and not set.intersection(*(self.lookup.teaching_weeks(code) for code in codes)):
            common.remove(None)
        return [layer for week in sorted(common, key=lambda value: value or date.min)
                for layer in zip(*(weeks[week] for weeks in by_week))]

    def mode(self, row):
        link = self.links.get(row["id"])
        return link[0] if link else "remote" if row["workload_code"] in self.remote_workloads else None

    def week(self, row):
        return self.expected_week.get(row["id"])

    def assessment(self, row):
        return self.assessments.get(row["workload_code"])

    def decorate(self, row):
        if not self.rules.enabled:
            return row
        mode = self.mode(row)
        assessment = self.assessment(row)
        week = self.week(row)
        stream = (f"Поток · {self.links[row['id']][1][0].rsplit('#', 1)[0]}" if mode == "stream"
                  else self.workloads[row["workload_code"]].stream)
        return row | {"mode": "remote" if mode == "remote" else "in_person", "link_type": mode,
                      "room2": row.get("room2") if assessment is not None else None,
                      "committee": list(assessment or ()), "planned_week": week.isoformat() if week else None,
                      "two_rooms": assessment is not None, "stream": stream}

    def limit(self, row):
        group = self.groups[row["group"]]
        base = group.program_base
        if not base:
            specialty = next((s for s in self.lookup.batch.specialties
                              if s.specialty_code == group.specialty_code), None)
            base = specialty.program_base.value if specialty else None
        return self.limits.get((group.course, base), DEFAULT_DAILY_LIMIT) if self.rules.enabled else None

    def group_projections(self, row):
        return (row["subgroup"],) if row["subgroup"] else self.cohorts[row["group"]]

    def _cohort_labels(self):
        labels = defaultdict(set)
        for workload in self.workloads.values():
            if workload.subgroup:
                labels[workload.group_code].add(workload.subgroup)
        for code, group in self.groups.items():
            if group.subgroup_count == 1 and not labels[code]:
                labels[code].add("")
            for index in range(1, group.subgroup_count + 1):
                if len(labels[code]) >= group.subgroup_count:
                    break
                labels[code].add(str(index))
        return labels
