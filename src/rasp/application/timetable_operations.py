"""Dated activities and the operational history of a scheduled lesson."""
from __future__ import annotations

from datetime import date

from pydantic import Field

from rasp.application.timetable_rules import TimetableError
from rasp.domain.models import Code, DomainModel, ShortText


class Excursion(DomainModel):
    title: ShortText
    place: ShortText | None = None


class Retake(DomainModel):
    workload: Code
    date: date
    slot: Code
    teacher: Code
    room: Code
    hours: int = Field(default=1, ge=1, le=8)
    subgroup: Code | None = None


APPOINTMENT_FIELDS = (
    "date", "slot", "teacher", "room", "room2", "committee", "occupied_slots",
    "starts_at", "ends_at", "excursion",
)


def prepare_makeup(row):
    snapshot = {key: row.get(key) for key in APPOINTMENT_FIELDS}
    return row | {"cancellations": [*row.get("cancellations", ()), snapshot], "excursion": None}


def after_cancellation(checks, row, option):
    if not row.get("cancellations"):
        return True
    missed = row["cancellations"][-1]
    end = checks.slots[missed["occupied_slots"][-1]].ends_at
    start = checks.slots[option.slot_codes[0]].starts_at
    return (option.lesson_date, start) >= (date.fromisoformat(missed["date"]), end)


def excursion_bookings(lessons):
    """Excursions occupy the group's original slot and release the old room and teacher."""
    for row in lessons:
        periods = list(row.get("cancellations", ()))
        if row.get("cancelled"):
            periods.append(row)
        for index, missed in enumerate(periods):
            if missed.get("excursion"):
                yield {
                    "id": f'{row["id"]}@excursion-{index}', "group": row["group"], "subgroup": row["subgroup"],
                    "subject": row["subject"], "subject_name": missed["excursion"]["title"],
                    "date": missed["date"], "slot": missed["slot"], "occupied_slots": missed["occupied_slots"],
                    "teacher": None, "room": None, "kind": "excursion", "hours": 0, "cancelled": False,
                    "stream": None,
                }


def retake_row(checks, identity, record):
    workload = checks.workloads.get(record.workload)
    if workload is None:
        raise TimetableError("Выберите дисциплину из нагрузки этого семестра")
    subgroup = record.subgroup if record.subgroup is not None else workload.subgroup
    if (subgroup and subgroup not in checks.plan.cohorts[workload.group_code] or
            workload.subgroup and subgroup != workload.subgroup):
        raise TimetableError("Подгруппа не входит в выбранную нагрузку")
    if checks.plan.on_practice(workload.group_code, subgroup, record.date):
        raise TimetableError("На эту дату группа или подгруппа занята практикой")
    option = checks.lookup.check(
        record.workload, record.date, record.slot, record.room, record.teacher,
        bell_filter=checks.bell_filter, ignore_cycle=True, retake_hours=record.hours, subgroup=subgroup,
    )
    if option is None:
        raise TimetableError("Для пересдачи выберите доступные дату, слот, аудиторию и преподавателя")
    starts = checks.slots[option.slot_codes[0]].starts_at
    ends = checks.slots[option.slot_codes[-1]].ends_at
    return {"id": identity, "workload_code": record.workload, "group": workload.group_code, "subgroup": subgroup,
            "subject": workload.discipline_code, "subject_name": workload.discipline_name, "stream": None,
            "kind": "retake", "teacher": record.teacher, "room": record.room, "date": record.date.isoformat(),
            "slot": record.slot, "hours": record.hours, "cancelled": False, "pinned": True,
            "occupied_slots": list(option.slot_codes), "starts_at": f"{starts:%H:%M}", "ends_at": f"{ends:%H:%M}"}
