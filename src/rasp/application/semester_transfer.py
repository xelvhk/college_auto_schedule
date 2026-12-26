"""Versioned semester packages shared by the desktop and server editions."""
from __future__ import annotations

from datetime import date as CalendarDate
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError

from rasp.application.imports import validate_activation_invariants
from rasp.application.timetable import (
    RULES_VERSION, PlacementChecks, initial_lessons, schedule_catalog, schedule_issues, term_batch, with_placement,
)
from rasp.application.timetable_operations import Excursion, Retake, retake_row
from rasp.application.timetable_rules import ScheduleRules, TimetableError
from rasp.domain.models import Code, DomainModel, ImportBatch
from rasp.imports.excel import ImportValidationError

MAX_PACKAGE_BYTES = 64 * 1024 * 1024
PackageState = Literal["draft", "amendment", "published"]
LessonId = Annotated[str, StringConstraints(min_length=1, max_length=80)]
Reason = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Fingerprint = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class PreviousPlacement(DomainModel):
    date: CalendarDate | None = None
    slot: Code | None = None
    teacher: Code | None = None
    room: Code | None = None
    room2: Code | None = None
    cancelled: bool = False
    excursion: Excursion | None = None


class CancelledPlacement(DomainModel):
    date: CalendarDate
    slot: Code
    teacher: Code
    room: Code | None = None
    room2: Code | None = None
    committee: tuple[Code, ...] | None = Field(default=None, max_length=20)
    occupied_slots: tuple[Code, ...] = Field(min_length=1, max_length=20)
    starts_at: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    ends_at: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    excursion: Excursion | None = None


class LessonPlacement(PreviousPlacement):
    id: LessonId
    occupied_slots: tuple[Code, ...] = Field(default=(), max_length=20)
    pinned: bool = False
    reason: Reason | None = None
    cancellations: tuple[CancelledPlacement, ...] = Field(default=(), max_length=1000)
    daily_limit_ack: tuple[Fingerprint, ...] = Field(default=(), max_length=1000)
    teaching_week: CalendarDate | None = None
    starts_at: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    ends_at: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")


class PackageRetake(Retake):
    id: Code
    workload: Code = Field(alias="workload_code")


class SemesterPackage(DomainModel):
    format: Literal["rasp-semester"]
    version: Literal[1]
    rules_version: str
    state: PackageState
    title: str = Field(min_length=1, max_length=120)
    year: str = Field(pattern=r"^\d{4}/\d{4}$")
    semester: int = Field(ge=1, le=2)
    source: ImportBatch
    rules: ScheduleRules | None = None
    lessons: tuple[LessonPlacement, ...] = Field(min_length=1, max_length=100_000)
    retakes: tuple[PackageRetake, ...] = Field(default=(), max_length=3000)
    previous: dict[LessonId, PreviousPlacement] = Field(default_factory=dict, max_length=100_000)


def _project(record, model):
    fields = {field.alias or name for name, field in model.model_fields.items()}
    return {key: value for key, value in record.items() if key in fields}


def export_semester(batch, payload, state, previous):
    fields = {key: payload[key] for key in ("title", "year", "semester", "rules_version")}
    source = term_batch(batch, payload["year"], payload["semester"]).model_copy(update={"students": ()})
    package = SemesterPackage(
        **fields, format="rasp-semester", version=1, state=state, source=source, rules=payload.get("rules"),
        lessons=[_project(row, LessonPlacement) for row in payload["lessons"]],
        retakes=[_project(row, PackageRetake) for row in payload.get("retakes", ())],
        previous=previous,
    )
    return package.model_dump_json(exclude_unset=True, by_alias=True).encode()


def _check_times(checks, year, row, workload):
    sequence = checks.lookup.slot_sequence(workload, row["slot"])
    if not sequence or [item.slot_code for item in sequence] != row["occupied_slots"]:
        raise TimetableError("В пакете указано неверное время занятия или отмены")
    if sequence[0].academic_year != year:
        raise TimetableError("Сетка звонков не относится к выбранному учебному году")
    for key, expected in (("starts_at", sequence[0].starts_at), ("ends_at", sequence[-1].ends_at)):
        if row.get(key) is not None and row[key] != f"{expected:%H:%M}":
            raise TimetableError("Время занятия или отмены отличается от сетки звонков")
    return sequence


def _restore_lesson(checks, package, template, placement, period):
    row = checks.plan.decorate(template | placement.model_dump(mode="json", exclude_unset=True))
    if row["teacher"] not in checks.teacher_limits:
        raise TimetableError("Занятие содержит неизвестного преподавателя")
    if row.get("excursion") and not row["cancelled"]:
        raise TimetableError("Экскурсия должна быть связана с отменённым занятием")
    if not row["date"] and (row["slot"] or row["room"] or row.get("room2") or row["occupied_slots"]
                            or row["pinned"] or row["cancelled"]):
        raise TimetableError("Неразмещённое занятие содержит время, аудиторию или отметку отмены")
    if row["cancelled"] and not row["reason"]:
        raise TimetableError("Для отменённого занятия требуется причина")

    last_end = None
    for missed in row.get("cancellations", []):
        sequence = _check_times(checks, package.year, missed, row["workload_code"])
        if (missed["date"] not in period["transferred_days"] and
                not period["start"] <= missed["date"] <= period["end"]):
            raise TimetableError("Дата отмены находится вне выбранного семестра")
        if last_end and (missed["date"], sequence[0].starts_at) < last_end:
            raise TimetableError("В пакете нарушен порядок отмен и отработок")
        last_end = (missed["date"], sequence[-1].ends_at)

    if row["date"]:
        sequence = _check_times(checks, package.year, row, row["workload_code"])
        if row["date"] not in period["transferred_days"] and not period["start"] <= row["date"] <= period["end"]:
            raise TimetableError("Дата занятия находится вне выбранного семестра")
        if last_end and (row["date"], sequence[0].starts_at) < last_end:
            raise TimetableError("Отработка назначена до отменённого занятия")
        if not row["cancelled"]:
            option = checks.option(row)
            if option is None:
                raise TimetableError("Пакет содержит занятие, которое нельзя разместить по его правилам")
            return with_placement(row, option, checks)
    return row


def read_semester(raw):
    try:
        package = SemesterPackage.model_validate_json(raw)
    except ValidationError as error:
        raise TimetableError("Проверьте файл. Используйте пакет семестра, выгруженный из расписания.") from error
    if package.rules_version != RULES_VERSION:
        raise TimetableError("В файле другая версия правил. Обновите программу и экспортируйте семестр заново.")
    if package.source.students:
        raise TimetableError("Пакет семестра не должен содержать реестр студентов")
    selected = term_batch(package.source, package.year, package.semester)
    if selected != package.source:
        raise TimetableError("В пакете есть учебная нагрузка или замены из другого периода")
    try:
        validate_activation_invariants(selected)
    except ImportValidationError as error:
        raise TimetableError("Исходные данные пакета не прошли проверку. Сверьте справочники и календарь.") from error
    catalog = schedule_catalog(selected, package.year, package.semester)
    if not catalog["start"]:
        raise TimetableError("В пакете отсутствует календарь семестра")
    checks = PlacementChecks(selected, package.rules)
    templates = initial_lessons(selected, package.year, package.semester)
    ids = {row["id"] for row in templates}
    placements = {row.id: row for row in package.lessons}
    retake_ids = {row.id for row in package.retakes}
    if ids != placements.keys() or len(ids) != len(package.lessons) or not package.previous.keys() <= ids:
        raise TimetableError("Состав занятий пакета отличается от учебной нагрузки")
    if len(retake_ids) != len(package.retakes) or any(row_id in ids or "@" in row_id for row_id in retake_ids):
        raise TimetableError("В пакете повторяются или повреждены идентификаторы пересдач")
    lessons = [_restore_lesson(checks, package, row, placements[row["id"]], catalog) for row in templates]
    retakes = [retake_row(checks, row.id, row) for row in package.retakes]
    data = {"title": package.title, "year": package.year, "semester": package.semester, "rules_version": RULES_VERSION,
            "catalog": catalog, "lessons": lessons, "retakes": retakes, "transfer_state": package.state,
            "transfer_previous": {identity: previous.model_dump(mode="json")
                                  for identity, previous in package.previous.items()}}
    if package.rules is not None:
        data.update(rules=package.rules.model_dump(mode="json"), practice_schedule=checks.plan.practice_schedule())
    return package, data


def review_package(package, data):
    lessons = data["lessons"]
    issues = schedule_issues(package.source, package.year, package.semester, lessons, rules=package.rules,
                             publication=True, amendment=package.state != "draft", retakes=data["retakes"])
    return {"title": package.title, "year": package.year, "semester": package.semester,
            "lesson_count": len(lessons), "placed_count": sum(bool(row["date"] and not row["cancelled"]) for row in lessons),
            "pinned_count": sum(row["pinned"] for row in lessons),
            "cancelled_count": sum(row["cancelled"] for row in lessons),
            "retake_count": len(package.retakes),
            "practice_count": len(package.rules.practices) if package.rules else 0,
            "error_count": sum(entry["severity"] == "error" for entry in issues),
            "warning_count": sum(entry["severity"] == "warning" for entry in issues),
            "issues": [{"severity": item["severity"], "message": item["message"]} for item in issues[:8]]}
