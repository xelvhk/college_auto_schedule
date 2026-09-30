from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from math import ceil, floor
from typing import Any

from rasp.domain.models import (
    AcademicYear,
    BellSlot,
    Building,
    CalendarException,
    CalendarExceptionType,
    CalendarPeriod,
    CalendarPeriodType,
    Curriculum,
    CurriculumDiscipline,
    CurriculumStatus,
    EducationForm,
    EmploymentType,
    Equipment,
    Group,
    ImportBatch,
    LessonType,
    ProgramBase,
    ResourceType,
    ResourceUnavailability,
    Room,
    RoomType,
    Specialty,
    Teacher,
    WeeklyEventCount,
    WorkloadItem,
)


MAX_PUBLIC_SNAPSHOT_BYTES = 10 * 1024 * 1024
_BUILDING_CODE = "B-PILOT"
_ANY_ROOM_VALUES = {"", "любая"}
_KNOWN_LOAD_PROPERTIES = {
    "allowedRoomIds",
    "canBeRemote",
    "coScheduleId",
    "customWeeks",
    "expectedStudents",
    "format",
    "graphLocked",
    "graphMode",
    "groupId",
    "id",
    "mandatoryRemoteAssemblies",
    "pairsPerWeek",
    "pairing",
    "position",
    "profileSubject",
    "remotePercent",
    "remoteSubgroupLoadIds",
    "roomType",
    "streamGroupIds",
    "streamId",
    "subgroup",
    "subjectId",
    "teacherId",
    "twoRooms",
    "typeId",
    "weekPattern",
    "weeklyPairs",
}
_LESSON_TYPES = {
    "лек": LessonType.LECTURE,
    "лекция": LessonType.LECTURE,
    "пр": LessonType.PRACTICE,
    "практика": LessonType.PRACTICE,
    "лабораторная": LessonType.LAB,
    "контрработа": LessonType.EXAM,
    "контрольнаяработа": LessonType.EXAM,
    "зч": LessonType.CREDIT,
    "зчо": LessonType.CREDIT,
    "зачёт": LessonType.CREDIT,
    "дифференцированныйзачёт": LessonType.CREDIT,
    "курсработа": LessonType.PRACTICE,
    "индпроект": LessonType.PRACTICE,
}


@dataclass(frozen=True, slots=True)
class KtmuSnapshotIssue:
    code: str
    path: str


class KtmuSnapshotValidationError(ValueError):
    def __init__(self, issues: Sequence[KtmuSnapshotIssue]) -> None:
        self.issues = tuple(issues)
        codes = ", ".join(sorted({item.code for item in self.issues}))
        super().__init__(f"KTMU snapshot validation failed: {codes}")


@dataclass(frozen=True, slots=True)
class KtmuPilotExclusion:
    code: str
    count: int


@dataclass(frozen=True, slots=True)
class KtmuPilotImport:
    batch: ImportBatch
    source_load_count: int
    included_workload_count: int
    included_event_count: int
    exclusions: tuple[KtmuPilotExclusion, ...]


@dataclass(frozen=True, slots=True)
class _KtmuLoadUnit:
    load: Mapping[str, Any]
    rows: tuple[Mapping[str, Any], ...]
    participant_group_ids: tuple[str, ...]
    stream_code: str | None = None


def _stream_signature(load: Mapping[str, Any]) -> tuple[object, ...]:
    return (
        load.get("teacherId"),
        load.get("subjectId"),
        load.get("typeId"),
        load.get("format") or "inperson",
        int(load.get("subgroup") or 0),
        load.get("roomType") or "",
    )


def _load_units(
    loads: tuple[Mapping[str, Any], ...],
) -> tuple[_KtmuLoadUnit, ...]:
    by_id = {str(load["id"]): index for index, load in enumerate(loads)}
    parents = list(range(len(loads)))
    related: set[int] = set()

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parents[right_root] = left_root
        related.update((left, right))

    explicit_streams: defaultdict[str, list[int]] = defaultdict(list)
    implicit_streams: defaultdict[tuple[object, ...], list[int]] = defaultdict(list)
    for index, load in enumerate(loads):
        stream_id = str(load.get("streamId") or "")
        stream_groups = tuple(str(item) for item in load.get("streamGroupIds") or ())
        if stream_id:
            explicit_streams[stream_id].append(index)
            related.add(index)
        elif stream_groups:
            participants = tuple(sorted({str(load["groupId"]), *stream_groups}))
            implicit_streams[(participants, *_stream_signature(load))].append(index)
            related.add(index)
        if load.get("format") == "remote":
            for target_id in load.get("remoteSubgroupLoadIds") or ():
                target_index = by_id.get(str(target_id))
                if target_index is not None and loads[target_index].get("format") == "remote":
                    union(index, target_index)
    for indices in (*explicit_streams.values(), *implicit_streams.values()):
        for index in indices[1:]:
            union(indices[0], index)

    components: defaultdict[int, list[int]] = defaultdict(list)
    for index in range(len(loads)):
        components[find(index)].append(index)

    units: list[_KtmuLoadUnit] = []
    for indices in components.values():
        rows = tuple(loads[index] for index in sorted(indices))
        is_stream = len(rows) > 1 or any(index in related for index in indices)
        if not is_stream:
            load = rows[0]
            units.append(
                _KtmuLoadUnit(
                    load=load,
                    rows=rows,
                    participant_group_ids=(str(load["groupId"]),),
                )
            )
            continue
        participant_group_ids = tuple(
            sorted(
                {
                    *(str(row["groupId"]) for row in rows),
                    *(
                        str(group_id)
                        for row in rows
                        for group_id in row.get("streamGroupIds") or ()
                    ),
                }
            )
        )
        merged_pairs: dict[str, float] = {}
        for row in rows:
            weekly_pairs = row.get("weeklyPairs")
            if isinstance(weekly_pairs, Mapping):
                for week, pairs in weekly_pairs.items():
                    try:
                        value = float(pairs)
                    except (TypeError, ValueError):
                        value = -1
                    merged_pairs[str(week)] = max(merged_pairs.get(str(week), -1), value)
        representative = dict(rows[0])
        representative["groupId"] = participant_group_ids[0]
        representative["weeklyPairs"] = merged_pairs
        source_stream_id = next(
            (str(row.get("streamId")) for row in rows if row.get("streamId")),
            "|".join(participant_group_ids) + "|" + "|".join(map(str, _stream_signature(rows[0]))),
        )
        units.append(
            _KtmuLoadUnit(
                load=representative,
                rows=rows,
                participant_group_ids=participant_group_ids,
                stream_code=_code("S", source_stream_id),
            )
        )
    return tuple(
        sorted(
            units,
            key=lambda unit: (
                unit.stream_code or "",
                str(unit.load["id"]),
            ),
        )
    )


def _mapping(value: object, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("expected_object", path),)
        )
    return value


def _rows(data: Mapping[str, Any], name: str) -> tuple[Mapping[str, Any], ...]:
    value = data.get(name)
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("expected_array", f"data.{name}"),)
        )
    return tuple(value)


def _required_id(row: Mapping[str, Any], path: str) -> str:
    value = row.get("id")
    if not isinstance(value, str) or not value or len(value) > 48:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_id", f"{path}.id"),)
        )
    return value


def _code(prefix: str, source_id: str) -> str:
    pseudonym = sha256(source_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{pseudonym}".upper()


def _parse_date(value: object, path: str) -> date:
    if not isinstance(value, str):
        raise KtmuSnapshotValidationError((KtmuSnapshotIssue("invalid_date", path),))
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_date", path),)
        ) from error


def _parse_period(value: object, path: str) -> tuple[time, time]:
    if not isinstance(value, str):
        raise KtmuSnapshotValidationError((KtmuSnapshotIssue("invalid_time", path),))
    normalized = value.replace("—", "–").replace("-", "–")
    parts = normalized.split("–")
    if len(parts) != 2:
        raise KtmuSnapshotValidationError((KtmuSnapshotIssue("invalid_time", path),))
    try:
        starts_at = datetime.strptime(parts[0].strip(), "%H:%M").time()
        ends_at = datetime.strptime(parts[1].strip(), "%H:%M").time()
    except ValueError as error:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_time", path),)
        ) from error
    if ends_at <= starts_at:
        raise KtmuSnapshotValidationError((KtmuSnapshotIssue("invalid_time", path),))
    return starts_at, ends_at


def _academic_subslots(
    starts_at: time,
    ends_at: time,
    path: str,
) -> tuple[tuple[time, time], ...]:
    anchor = date(2000, 1, 1)
    starts = datetime.combine(anchor, starts_at)
    ends = datetime.combine(anchor, ends_at)
    duration_seconds = int((ends - starts).total_seconds())
    academic_hour_seconds = 45 * 60
    if duration_seconds % academic_hour_seconds:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("unsupported_period_duration", path),)
        )
    return tuple(
        (
            (starts + timedelta(seconds=index * academic_hour_seconds)).time(),
            (starts + timedelta(seconds=(index + 1) * academic_hour_seconds)).time(),
        )
        for index in range(duration_seconds // academic_hour_seconds)
    )


def _index_by_id(
    rows: tuple[Mapping[str, Any], ...], name: str
) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    issues: list[KtmuSnapshotIssue] = []
    for index, row in enumerate(rows):
        source_id = _required_id(row, f"data.{name}[{index}]")
        if source_id in result:
            issues.append(KtmuSnapshotIssue("duplicate_id", f"data.{name}[{index}].id"))
        result[source_id] = row
    if issues:
        raise KtmuSnapshotValidationError(issues)
    return result


def _lesson_type(value: object, path: str) -> LessonType:
    if not isinstance(value, str):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("unknown_lesson_type", path),)
        )
    normalized = "".join(value.lower().split())
    result = _LESSON_TYPES.get(normalized)
    if result is None:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("unknown_lesson_type", path),)
        )
    return result


def _load_exclusion(load: Mapping[str, Any], group: Mapping[str, Any], teacher: Mapping[str, Any]) -> str | None:
    remote_percent = float(load.get("remotePercent") or 0)
    if load.get("format") == "auto" or remote_percent not in (0, 100):
        return "adaptive_format"
    if load.get("mandatoryRemoteAssemblies"):
        return "remote_format"
    if load.get("remoteSubgroupLoadIds") and load.get("format") != "remote":
        return "remote_link_semantics"
    if load.get("coScheduleId"):
        return "co_schedule_semantics"
    if load.get("pairing"):
        return "pairing_semantics"
    if load.get("twoRooms"):
        return "two_room_semantics"
    if load.get("graphLocked") or load.get("allowedRoomIds") or load.get("position"):
        return "fixed_or_room_specific"
    if load.get("customWeeks") or load.get("weekPattern") != "perWeek":
        return "custom_week_semantics"
    if any(
        key in group
        for key in ("dayOff", "dayPeriodTimes", "dayPeriodTimesByParity", "shift")
    ):
        return "custom_group_calendar"
    if teacher.get("availabilityByParity") or teacher.get("unavailableEven") or teacher.get("unavailableOdd"):
        return "parity_teacher_availability"
    return None


def _weekly_counts(
    value: object,
    path: str,
    selected_weeks: set[int] | None,
) -> tuple[tuple[WeeklyEventCount, ...], tuple[WeeklyEventCount, ...]]:
    if not isinstance(value, Mapping):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_weekly_pairs", path),)
        )
    full: list[WeeklyEventCount] = []
    half: list[WeeklyEventCount] = []
    for raw_week, raw_pairs in value.items():
        try:
            week = int(raw_week)
            pairs = float(raw_pairs)
        except (TypeError, ValueError) as error:
            raise KtmuSnapshotValidationError(
                (KtmuSnapshotIssue("invalid_weekly_pairs", path),)
            ) from error
        if week < 1 or week > 52 or pairs <= 0 or pairs > 20 or pairs * 2 % 1:
            raise KtmuSnapshotValidationError(
                (KtmuSnapshotIssue("invalid_weekly_pairs", path),)
            )
        if selected_weeks is not None and week not in selected_weeks:
            continue
        full_count = floor(pairs)
        half_count = int(round((pairs - full_count) * 2))
        if full_count:
            full.append(WeeklyEventCount(teaching_week_number=week, event_count=full_count))
        if half_count:
            half.append(WeeklyEventCount(teaching_week_number=week, event_count=half_count))
    return tuple(sorted(full, key=lambda item: item.teaching_week_number)), tuple(
        sorted(half, key=lambda item: item.teaching_week_number)
    )


def _teacher_unavailable_tokens(
    teacher: Mapping[str, Any],
    active_period_count: int,
    configured_period_count: int | None = None,
) -> set[tuple[int, int]]:
    raw_tokens = teacher.get("unavailable") or []
    if not isinstance(raw_tokens, list):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_unavailability", "data.teachers.unavailable"),)
        )
    result: set[tuple[int, int]] = set()
    for token in raw_tokens:
        try:
            weekday, period_index = (int(part) for part in str(token).split("_"))
        except ValueError as error:
            raise KtmuSnapshotValidationError(
                (KtmuSnapshotIssue("invalid_unavailability", "data.teachers.unavailable"),)
            ) from error
        period_limit = configured_period_count or active_period_count
        if weekday < 0 or weekday > 6 or period_index < 0 or period_index >= period_limit:
            raise KtmuSnapshotValidationError(
                (KtmuSnapshotIssue("invalid_unavailability", "data.teachers.unavailable"),)
            )
        if period_index < active_period_count:
            result.add((weekday, period_index))
    return result


def _has_exact_week_capacity(
    counts: tuple[WeeklyEventCount, ...],
    *,
    duration: int,
    semester_start: date,
    semester_end: date,
    active_days: list[bool],
    holidays: set[date],
    periods: tuple[tuple[time, time], ...],
    unavailable: set[tuple[int, int]],
    blocked_intervals: tuple[tuple[date, date], ...] = (),
) -> bool:
    first_week = semester_start - timedelta(days=semester_start.weekday())
    for item in counts:
        week_start = first_week + timedelta(weeks=item.teaching_week_number - 1)
        capacity = 0
        for weekday, active in enumerate(active_days):
            actual_date = week_start + timedelta(days=weekday)
            if (
                not active
                or actual_date < semester_start
                or actual_date > semester_end
                or actual_date in holidays
                or any(
                    starts_on <= actual_date <= ends_on
                    for starts_on, ends_on in blocked_intervals
                )
            ):
                continue
            for period_index, (starts_at, ends_at) in enumerate(periods):
                if (weekday, period_index) in unavailable:
                    continue
                subslot_count = len(
                    _academic_subslots(
                        starts_at,
                        ends_at,
                        "data.config.periodTimes",
                    )
                )
                capacity += subslot_count // duration
        if capacity < item.event_count:
            return False
    return True


def _available_week_hours(
    teaching_week_number: int,
    *,
    semester_start: date,
    semester_end: date,
    active_days: list[bool],
    holidays: set[date],
    periods: tuple[tuple[time, time], ...],
    unavailable: set[tuple[int, int]],
    blocked_intervals: tuple[tuple[date, date], ...] = (),
) -> int:
    first_week = semester_start - timedelta(days=semester_start.weekday())
    week_start = first_week + timedelta(weeks=teaching_week_number - 1)
    capacity = 0
    for weekday, active in enumerate(active_days):
        actual_date = week_start + timedelta(days=weekday)
        if (
            not active
            or actual_date < semester_start
            or actual_date > semester_end
            or actual_date in holidays
            or any(
                starts_on <= actual_date <= ends_on
                for starts_on, ends_on in blocked_intervals
            )
        ):
            continue
        for period_index, (starts_at, ends_at) in enumerate(periods):
            if (weekday, period_index) in unavailable:
                continue
            capacity += len(
                _academic_subslots(
                    starts_at,
                    ends_at,
                    "data.config.periodTimes",
                )
            )
    return capacity


def build_ktmu_pilot_batch(
    snapshot: Mapping[str, object],
    *,
    selected_weeks: set[int] | None = None,
) -> KtmuPilotImport:
    root = _mapping(snapshot, "root")
    data = _mapping(root.get("data"), "data")
    config = _mapping(data.get("config"), "data.config")
    collections = {
        name: _rows(data, name)
        for name in (
            "specialties",
            "groups",
            "teachers",
            "departments",
            "subjects",
            "lessonTypes",
            "rooms",
            "loads",
            "practices",
        )
    }
    indices = {
        name: _index_by_id(collections[name], name)
        for name in (
            "specialties",
            "groups",
            "teachers",
            "subjects",
            "lessonTypes",
            "rooms",
        )
    }
    issues: list[KtmuSnapshotIssue] = []
    group_ids = set(indices["groups"])
    specialty_ids = set(indices["specialties"])
    for index, group in enumerate(collections["groups"]):
        if group.get("specialtyId") not in specialty_ids:
            issues.append(
                KtmuSnapshotIssue(
                    "unknown_specialty",
                    f"data.groups[{index}].specialtyId",
                )
            )
    practice_ids: set[str] = set()
    for index, practice in enumerate(collections["practices"]):
        practice_id = _required_id(practice, f"data.practices[{index}]")
        if practice_id in practice_ids:
            issues.append(
                KtmuSnapshotIssue(
                    "duplicate_id",
                    f"data.practices[{index}].id",
                )
            )
        practice_ids.add(practice_id)
        if practice.get("groupId") not in group_ids:
            issues.append(
                KtmuSnapshotIssue(
                    "unknown_practice_group",
                    f"data.practices[{index}].groupId",
                )
            )
    load_ids = {str(item.get("id")) for item in collections["loads"]}
    for index, load in enumerate(collections["loads"]):
        unknown = sorted(set(load) - _KNOWN_LOAD_PROPERTIES)
        if unknown:
            issues.append(KtmuSnapshotIssue("unknown_load_property", f"data.loads[{index}]"))
        for field, target, code in (
            ("groupId", "groups", "unknown_group"),
            ("teacherId", "teachers", "unknown_teacher"),
            ("subjectId", "subjects", "unknown_subject"),
            ("typeId", "lessonTypes", "unknown_lesson_type"),
        ):
            if load.get(field) not in indices[target]:
                issues.append(KtmuSnapshotIssue(code, f"data.loads[{index}].{field}"))
        for group_id in load.get("streamGroupIds") or ():
            if group_id not in group_ids:
                issues.append(
                    KtmuSnapshotIssue(
                        "unknown_stream_group",
                        f"data.loads[{index}].streamGroupIds",
                    )
                )
        for load_id in load.get("remoteSubgroupLoadIds") or ():
            if str(load_id) not in load_ids:
                issues.append(
                    KtmuSnapshotIssue(
                        "unknown_remote_subgroup_load",
                        f"data.loads[{index}].remoteSubgroupLoadIds",
                    )
                )
    if issues:
        raise KtmuSnapshotValidationError(issues)

    semester_start = _parse_date(config.get("semesterStart"), "data.config.semesterStart")
    semester_end = _parse_date(config.get("semesterEnd"), "data.config.semesterEnd")
    if semester_end < semester_start:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_semester", "data.config"),)
        )
    for source in (
        data.get("calendarExceptions") or [],
        config.get("calendarExceptions") or [],
    ):
        if source:
            raise KtmuSnapshotValidationError(
                (
                    KtmuSnapshotIssue(
                        "unsupported_calendar_exceptions",
                        "data.calendarExceptions",
                    ),
                )
            )
    academic_year = f"{semester_start.year}/{semester_start.year + 1}"
    active_days = config.get("activeDays")
    if active_days not in (
        [True, True, True, True, True, False, False],
        [True, True, True, True, True, True, False],
    ):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("unsupported_active_days", "data.config.activeDays"),)
        )
    study_week_type = "five_days" if active_days[5] is False else "six_days"

    period_values = config.get("periodTimes")
    if not isinstance(period_values, list):
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_period_times", "data.config.periodTimes"),)
        )
    parsed_periods = tuple(
        _parse_period(value, f"data.config.periodTimes[{index}]")
        for index, value in enumerate(period_values)
        if isinstance(value, str) and value.strip()
    )
    if not parsed_periods:
        raise KtmuSnapshotValidationError(
            (KtmuSnapshotIssue("invalid_period_times", "data.config.periodTimes"),)
        )
    holiday_dates = {
        _parse_date(value, "data.config.holidays")
        for value in (config.get("holidays") or [])
    }
    practices_by_group: defaultdict[str, list[tuple[str, date, date]]] = defaultdict(list)
    for index, practice in enumerate(collections["practices"]):
        starts_on = _parse_date(
            practice.get("dateStart"),
            f"data.practices[{index}].dateStart",
        )
        ends_on = _parse_date(
            practice.get("dateEnd"),
            f"data.practices[{index}].dateEnd",
        )
        if ends_on < starts_on:
            raise KtmuSnapshotValidationError(
                (
                    KtmuSnapshotIssue(
                        "invalid_practice_dates",
                        f"data.practices[{index}]",
                    ),
                )
            )
        practices_by_group[str(practice["groupId"])].append(
            (
                _required_id(practice, f"data.practices[{index}]"),
                starts_on,
                ends_on,
            )
        )

    type_names = {
        source_id: _lesson_type(row.get("name"), f"data.lessonTypes.{source_id}.name")
        for source_id, row in indices["lessonTypes"].items()
    }
    exclusions: Counter[str] = Counter()
    workloads: list[WorkloadItem] = []
    discipline_hours: defaultdict[tuple[str, str, LessonType], int] = defaultdict(int)
    included_teacher_ids: set[str] = set()
    included_group_ids: set[str] = set()
    used_resource_week_hours: Counter[tuple[str, str, int]] = Counter()
    resource_week_capacity: dict[tuple[str, str, int], int] = {}

    def available_resource_hours(
        resource_type: str,
        resource_id: str,
        teaching_week_number: int,
    ) -> int:
        key = (resource_type, resource_id, teaching_week_number)
        if key not in resource_week_capacity:
            if resource_type == "teacher":
                unavailable = _teacher_unavailable_tokens(
                    indices["teachers"][resource_id],
                    len(parsed_periods),
                    len(period_values),
                )
                blocked_intervals: tuple[tuple[date, date], ...] = ()
            else:
                unavailable = set()
                blocked_intervals = tuple(
                    (starts_on, ends_on)
                    for _, starts_on, ends_on in practices_by_group[resource_id]
                )
            resource_week_capacity[key] = _available_week_hours(
                teaching_week_number,
                semester_start=semester_start,
                semester_end=semester_end,
                active_days=active_days,
                holidays=holiday_dates,
                periods=parsed_periods,
                unavailable=unavailable,
                blocked_intervals=blocked_intervals,
            )
        return resource_week_capacity[key]

    for index, unit in enumerate(_load_units(collections["loads"])):
        load = unit.load
        group_id = str(load["groupId"])
        participant_group_ids = unit.participant_group_ids
        teacher_id = str(load["teacherId"])
        subject_id = str(load["subjectId"])
        group = indices["groups"][group_id]
        teacher = indices["teachers"][teacher_id]
        if len({_stream_signature(row) for row in unit.rows}) > 1:
            exclusions["stream_attribute_mismatch"] += len(unit.rows)
            continue
        exclusion_codes = sorted(
            {
                exclusion
                for row in unit.rows
                if (
                    exclusion := _load_exclusion(
                        row,
                        indices["groups"][str(row["groupId"])],
                        indices["teachers"][str(row["teacherId"])],
                    )
                )
            }
        )
        if exclusion_codes:
            exclusions[exclusion_codes[0]] += len(unit.rows)
            continue
        full_counts, half_counts = _weekly_counts(
            load.get("weeklyPairs"),
            f"data.loads[{index}].weeklyPairs",
            selected_weeks,
        )
        if not full_counts and not half_counts:
            exclusions["outside_selected_weeks"] += len(unit.rows)
            continue
        unavailable_tokens = _teacher_unavailable_tokens(
            teacher,
            len(parsed_periods),
            len(period_values),
        )
        if not all(
            _has_exact_week_capacity(
                counts,
                duration=duration,
                semester_start=semester_start,
                semester_end=semester_end,
                active_days=active_days,
                holidays=holiday_dates,
                periods=parsed_periods,
                unavailable=unavailable_tokens,
                blocked_intervals=tuple(
                    (starts_on, ends_on)
                    for participant_group_id in participant_group_ids
                    for _, starts_on, ends_on in practices_by_group[
                        participant_group_id
                    ]
                ),
            )
            for duration, counts in ((2, full_counts), (1, half_counts))
            if counts
        ):
            exclusions["no_week_capacity"] += len(unit.rows)
            continue
        source_id = _required_id(load, f"data.loads[{index}]")
        lesson_type = type_names[str(load["typeId"])]
        subject = indices["subjects"][subject_id]
        equipment_codes = tuple(
            code
            for code, required in (
                ("EQ-COMPUTER", bool(subject.get("requiresComputerRoom"))),
                ("EQ-ART", bool(subject.get("requiresArtRoom"))),
            )
            if required
        )
        room_type_value = str(load.get("roomType") or "")
        load_has_explicit_room_type = room_type_value.lower() not in _ANY_ROOM_VALUES
        required_room_type = (
            None if room_type_value.lower() in _ANY_ROOM_VALUES else _code("RT", room_type_value)
        )
        required_room_source_id = (
            None if not load_has_explicit_room_type else room_type_value
        )
        if required_room_type is None and subject.get("requiredRoomTypeId"):
            required_room_source_id = str(subject["requiredRoomTypeId"])
            required_room_type = _code("RT", required_room_source_id)
        subgroup_number = int(load.get("subgroup") or 0)
        expected_students = load.get("expectedStudents")
        if expected_students not in (None, ""):
            try:
                required_capacity = max(1, int(expected_students))
            except (TypeError, ValueError) as error:
                raise KtmuSnapshotValidationError(
                    (
                        KtmuSnapshotIssue(
                            "invalid_expected_students",
                            f"data.loads[{index}].expectedStudents",
                        ),
                    )
                ) from error
        elif subgroup_number:
            required_capacity = sum(
                ceil(
                    max(1, int(indices["groups"][participant_id].get("students") or 1))
                    / max(
                        1,
                        int(
                            indices["groups"][participant_id].get("subgroupCount")
                            or 1
                        ),
                    )
                )
                for participant_id in participant_group_ids
            )
        else:
            required_capacity = sum(
                max(1, int(indices["groups"][participant_id].get("students") or 1))
                for participant_id in participant_group_ids
            )
        effective_equipment_codes = (
            () if load_has_explicit_room_type else equipment_codes
        )
        is_remote = load.get("format") == "remote"
        if is_remote:
            required_room_type = None
            required_room_source_id = None
            required_capacity = None
            effective_equipment_codes = ()
        suitable_room_exists = is_remote or any(
            int(room.get("capacity") or 0) >= required_capacity
            and (
                required_room_source_id is None
                or str(room.get("typeId")) == required_room_source_id
            )
            and (
                "EQ-COMPUTER" not in effective_equipment_codes
                or bool(room.get("hasComputers"))
            )
            and (
                "EQ-ART" not in effective_equipment_codes
                or bool(room.get("isArtRoom"))
            )
            for room in collections["rooms"]
        )
        if not suitable_room_exists:
            exclusions["no_suitable_room"] += len(unit.rows)
            continue
        needed_week_hours: Counter[int] = Counter()
        for duration, counts in ((2, full_counts), (1, half_counts)):
            for count in counts:
                needed_week_hours[count.teaching_week_number] += (
                    count.event_count * duration
                )
        resources = (
            (("teacher", teacher_id),)
            + tuple(("group", item) for item in participant_group_ids)
        )
        exceeds_aggregate_capacity = any(
            used_resource_week_hours[(resource_type, resource_id, week)] + hours
            > available_resource_hours(resource_type, resource_id, week)
            for resource_type, resource_id in resources
            for week, hours in needed_week_hours.items()
        )
        if exceeds_aggregate_capacity:
            exclusions["aggregate_resource_week_capacity"] += len(unit.rows)
            continue
        for resource_type, resource_id in resources:
            for week, hours in needed_week_hours.items():
                used_resource_week_hours[(resource_type, resource_id, week)] += hours
        common = {
            "academic_year": academic_year,
            "semester": 1,
            "discipline_code": _code("D", subject_id),
            "discipline_name": f"Дисциплина {_code('D', subject_id)}",
            "group_code": _code("G", group_id),
            "participant_group_codes": tuple(
                _code("G", participant_id)
                for participant_id in participant_group_ids
            ),
            "subgroup": str(subgroup_number) if subgroup_number else None,
            "stream": unit.stream_code,
            "teacher_code": _code("T", teacher_id),
            "lesson_type": lesson_type,
            "room_type": required_room_type,
            "room_capacity": required_capacity,
            "required_equipment_codes": effective_equipment_codes,
            "is_remote": is_remote,
        }
        for suffix, duration, counts in (
            ("P", 2, full_counts),
            ("H", 1, half_counts),
        ):
            if not counts:
                continue
            total_hours = sum(item.event_count for item in counts) * duration
            workloads.append(
                WorkloadItem(
                    workload_row_code=f"{_code('L', source_id)}-{suffix}",
                    total_academic_hours=total_hours,
                    event_duration_hours=duration,
                    weekly_event_counts=counts,
                    **common,
                )
            )
            for participant_group_id in participant_group_ids:
                discipline_hours[
                    (participant_group_id, subject_id, lesson_type)
                ] += total_hours
        included_teacher_ids.add(teacher_id)
        included_group_ids.update(participant_group_ids)

    specialties = tuple(
        Specialty(
            specialty_code=_code("SP", source_id),
            specialty_name=f"Специальность {_code('SP', source_id)}",
            program_base=ProgramBase.NINE_CLASSES,
            education_form=EducationForm.FULL_TIME,
        )
        for source_id in sorted(indices["specialties"])
    )
    curricula = tuple(
        Curriculum(
            curriculum_code=_code("C", group_id),
            specialty_code=_code("SP", str(indices["groups"][group_id]["specialtyId"])),
            admission_year=int(indices["groups"][group_id].get("admissionYear") or semester_start.year),
            version="PILOT",
            valid_from=semester_start,
            status=CurriculumStatus.ACTIVE,
        )
        for group_id in sorted(included_group_ids)
    )
    groups = tuple(
        Group(
            group_code=_code("G", group_id),
            specialty_code=_code("SP", str(indices["groups"][group_id]["specialtyId"])),
            curriculum_code=_code("C", group_id),
            course=max(1, min(6, (int(indices["groups"][group_id].get("curriculumSemester") or 1) + 1) // 2)),
            headcount=max(1, int(indices["groups"][group_id].get("students") or 1)),
            program_base=str(indices["groups"][group_id].get("educationBase") or "9"),
            study_week_type=study_week_type,
            primary_building_code=_BUILDING_CODE,
            subgroup_count=max(1, int(indices["groups"][group_id].get("subgroupCount") or 1)),
        )
        for group_id in sorted(included_group_ids)
    )
    disciplines = tuple(
        CurriculumDiscipline(
            curriculum_code=_code("C", group_id),
            discipline_code=_code("D", subject_id),
            discipline_name=f"Дисциплина {_code('D', subject_id)}",
            semester=1,
            lesson_type=lesson_type,
            planned_hours=hours,
        )
        for (group_id, subject_id, lesson_type), hours in sorted(
            discipline_hours.items(), key=lambda item: tuple(map(str, item[0]))
        )
    )
    teachers = tuple(
        Teacher(
            teacher_code=_code("T", teacher_id),
            full_name=f"Преподаватель {_code('T', teacher_id)}",
            employment_type={
                "staff": EmploymentType.STAFF,
                "partTime": EmploymentType.PART_TIME,
                "contract": EmploymentType.CONTRACTOR,
            }.get(indices["teachers"][teacher_id].get("employmentType")),
            yearly_assigned_hours=sum(
                item.total_academic_hours
                for item in workloads
                if item.teacher_code == _code("T", teacher_id)
            ),
        )
        for teacher_id in sorted(included_teacher_ids)
    )

    room_type_ids = {str(row.get("typeId")) for row in collections["rooms"] if row.get("typeId")}
    room_types = tuple(
        RoomType(room_type_code=_code("RT", source_id), room_type_name=f"Тип {_code('RT', source_id)}")
        for source_id in sorted(room_type_ids)
    )
    equipment = (
        Equipment(equipment_code="EQ-COMPUTER", equipment_name="Компьютеры"),
        Equipment(equipment_code="EQ-PROJECTOR", equipment_name="Проектор"),
        Equipment(equipment_code="EQ-ART", equipment_name="Художественная аудитория"),
        Equipment(
            equipment_code="EQ-SHAREABLE",
            equipment_name="Совместно используемое помещение",
        ),
    )
    rooms = tuple(
        Room(
            room_code=_code("R", source_id),
            room_name=f"Аудитория {_code('R', source_id)}",
            building_code=_BUILDING_CODE,
            room_type_code=_code("RT", str(row["typeId"])),
            capacity=max(1, int(row.get("capacity") or 1)),
            equipment_codes=tuple(
                code
                for code, enabled in (
                    ("EQ-COMPUTER", bool(row.get("hasComputers"))),
                    ("EQ-PROJECTOR", bool(row.get("hasProjector"))),
                    ("EQ-ART", bool(row.get("isArtRoom"))),
                    (
                        "EQ-SHAREABLE",
                        "спортивный зал" in str(row.get("name") or "").casefold(),
                    ),
                )
                if enabled
            ),
        )
        for source_id, row in sorted(indices["rooms"].items())
    )
    bell_slots = tuple(
        BellSlot(
            slot_code=f"P{period_number:02d}-{subslot_number}",
            academic_year=academic_year,
            shift_code=f"PAIR-{period_number:02d}",
            lesson_number=subslot_number,
            starts_at=subslot_starts,
            ends_at=subslot_ends,
        )
        for period_number, (starts_at, ends_at) in enumerate(parsed_periods, start=1)
        for subslot_number, (subslot_starts, subslot_ends) in enumerate(
            _academic_subslots(
                starts_at,
                ends_at,
                f"data.config.periodTimes[{period_number - 1}]",
            ),
            start=1,
        )
    )
    calendar_exceptions = tuple(
        CalendarException(
            exception_code=f"HOL-{holiday.strftime('%Y%m%d')}",
            academic_year=academic_year,
            exception_type=CalendarExceptionType.HOLIDAY,
            exception_date=holiday,
        )
        for holiday in sorted(holiday_dates)
    )
    unavailability: list[ResourceUnavailability] = []
    for teacher_id in sorted(included_teacher_ids):
        for weekday, period_index in sorted(
            _teacher_unavailable_tokens(
                indices["teachers"][teacher_id],
                len(parsed_periods),
                len(period_values),
            )
        ):
            starts_at, ends_at = parsed_periods[period_index]
            current = semester_start
            while current.weekday() != weekday:
                current += timedelta(days=1)
            while current <= semester_end:
                unavailability.append(
                    ResourceUnavailability(
                        unavailability_code=(
                            "U-"
                            f"{_code('T', teacher_id).removeprefix('T-')}-"
                            f"{current.strftime('%Y%m%d')}-{period_index + 1}"
                        ),
                        academic_year=academic_year,
                        resource_type=ResourceType.TEACHER,
                        resource_code=_code("T", teacher_id),
                        starts_on=current,
                        ends_on=current,
                        starts_at=starts_at,
                        ends_at=ends_at,
                    )
                )
                current += timedelta(days=7)
    for group_id in sorted(included_group_ids):
        for practice_id, starts_on, ends_on in sorted(
            practices_by_group[group_id],
            key=lambda item: (item[1], item[2], item[0]),
        ):
            unavailability.append(
                ResourceUnavailability(
                    unavailability_code=_code("PR", practice_id),
                    academic_year=academic_year,
                    resource_type=ResourceType.GROUP,
                    resource_code=_code("G", group_id),
                    starts_on=starts_on,
                    ends_on=ends_on,
                )
            )

    batch = ImportBatch(
        teachers=teachers,
        groups=groups,
        workloads=tuple(sorted(workloads, key=lambda item: item.workload_row_code)),
        specialties=specialties,
        curricula=curricula,
        disciplines=disciplines,
        buildings=(Building(building_code=_BUILDING_CODE, building_name="Корпус пилота"),),
        room_types=room_types,
        equipment=equipment,
        rooms=rooms,
        academic_years=(
            AcademicYear(
                academic_year=academic_year,
                starts_on=date(semester_start.year, 9, 1),
                ends_on=date(semester_start.year + 1, 8, 31),
            ),
        ),
        calendar_periods=(
            CalendarPeriod(
                period_code="SEM-1",
                academic_year=academic_year,
                period_name="Первый семестр",
                period_type=CalendarPeriodType.TEACHING,
                starts_on=semester_start,
                ends_on=semester_end,
                semester=1,
            ),
        ),
        bell_slots=bell_slots,
        calendar_exceptions=calendar_exceptions,
        resource_unavailability=tuple(unavailability),
    )
    return KtmuPilotImport(
        batch=batch,
        source_load_count=len(collections["loads"]),
        included_workload_count=len(workloads),
        included_event_count=sum(
            count.event_count
            for workload in workloads
            for count in workload.weekly_event_counts
        ),
        exclusions=tuple(
            KtmuPilotExclusion(code=code, count=count)
            for code, count in sorted(exclusions.items())
        ),
    )
