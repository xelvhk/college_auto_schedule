"""Read optional XLSX rule sheets without changing the imported batch or draft."""
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import ValidationError

from rasp.application.timetable import PlacementChecks
from rasp.application.timetable_rules import Assessment, BuildingBell, InPersonLink, RemoteLink, ScheduleRules, TimetableError, WeekHours
from rasp.imports.excel import ImportValidationError, _read_sheet_rows, preflight_import_workbook

WEEKLY = "Часы по неделям"
LINKS = "Связки и потоки"
BELLS = "Звонки по корпусам"
ASSESSMENTS = "Две аудитории"
RULE_COLUMNS = {
    WEEKLY: ({"workload": "Код нагрузки", "week": "Понедельник недели", "hours": "Академические часы"},
             {"workload", "week", "hours"}),
    LINKS: ({"mode": "Формат", "workloads": "Коды нагрузок", "meetings": "Число занятий", "percent": "Процент"},
            {"mode", "workloads"}),
    BELLS: ({"building": "Код корпуса", "shift": "Код смены", "weekday": "День недели (1–7)",
             "parity": "Чётность недели"}, {"building", "shift"}),
    ASSESSMENTS: ({"workload": "Код нагрузки", "committee": "Коды преподавателей"}, {"workload"}),
}


def _entry(sheet, row, message, column=None):
    return {"section": sheet, "row": row, "column": column, "message": message}


def _codes(value):
    if value is None:
        return ()
    return tuple(part.strip().upper() for part in str(value).split(";") if part.strip())


def _source_rows(raw):
    sheets, issues = {}, []
    with TemporaryDirectory(prefix="rasp-rules-") as directory:
        path = Path(directory) / "rules.xlsx"
        path.write_bytes(raw)
        try:
            preflight_import_workbook(path)
            workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
            try:
                for sheet, (columns, required) in RULE_COLUMNS.items():
                    if sheet in workbook.sheetnames:
                        sheets[sheet] = _read_sheet_rows(workbook[sheet], columns=columns, required=required,
                                                        with_row_number=True)
            finally:
                workbook.close()
        except ImportValidationError as error:
            issues.extend(_entry(item.section, item.row, item.message, item.column) for item in error.issues)
        except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError) as error:
            raise TimetableError("Не удалось прочитать книгу Excel") from error
    if issues:
        raise TimetableError("Проверьте строки в книге Excel", issues)
    if not sheets:
        raise TimetableError("В книге нет листов правил семестра")
    return sheets


def _workload(value, checks):
    code = str(value or "").strip().upper()
    if code not in checks.workloads:
        raise ValueError(f"Строка нагрузки {code or 'без кода'} отсутствует в этом семестре")
    return code


def _update_rules(sheets, current, checks):
    data = current.model_dump()
    counts = {sheet: len(rows) for sheet, rows in sheets.items()}
    issues = []
    weekly = defaultdict(list)
    weekly_rows = {}
    if WEEKLY in sheets:
        data["weekly"] = weekly
    if LINKS in sheets:
        data.update(in_person=[], remote=[], remote_workloads=[], streams=[])
    if BELLS in sheets:
        data.update(bells=[], default_shift=None)
    if ASSESSMENTS in sheets:
        data["assessments"] = []
    for sheet, rows in sheets.items():
        for row in rows:
            number = row["_excel_row"]
            try:
                if sheet == WEEKLY:
                    code = _workload(row["workload"], checks)
                    cell = WeekHours(week=row["week"], hours=row["hours"])
                    workload = checks.workloads[code]
                    if (cell.week not in checks.lookup.teaching_weeks(code)
                            or any(previous.week == cell.week for previous in weekly.get(code, ()))):
                        raise ValueError("Укажите отдельный понедельник допустимой учебной недели")
                    if cell.hours % workload.event_duration_hours:
                        raise ValueError("Часы недели должны делиться на длительность занятия")
                    weekly[code].append(cell)
                    weekly_rows.setdefault(code, number)
                elif sheet == LINKS:
                    aliases = {"очно": "in_person", "до": "remote", "поток": "streams"}
                    mode = aliases.get(str(row["mode"]).strip().casefold())
                    if mode is None:
                        raise ValueError("Укажите формат: Очно, ДО или Поток")
                    codes = [_workload(code, checks) for code in _codes(row["workloads"])]
                    if mode == "remote":
                        if len(codes) == 1 and row.get("meetings") is None and row.get("percent") is None:
                            if codes[0] in data["remote_workloads"]:
                                raise ValueError("Дистанционная строка уже указана")
                            data["remote_workloads"].append(codes[0])
                        else:
                            data[mode].append(RemoteLink(workloads=codes, meetings=row.get("meetings"),
                                                         percent=row.get("percent")))
                    else:
                        data[mode].append(InPersonLink(workloads=codes))
                elif sheet == BELLS:
                    if row["building"] == "*":
                        if data["default_shift"] or row.get("weekday") or row.get("parity"):
                            raise ValueError("Общая смена задаётся одной строкой * без дня и чётности")
                        data["default_shift"] = row["shift"]
                    else:
                        weekday = row.get("weekday")
                        parity = {"все": "all", "нечётная": "odd", "чётная": "even"}.get(
                            str(row.get("parity") or "все").strip().casefold(), row.get("parity"))
                        if weekday is not None and (not isinstance(weekday, (int, float))
                                                    or int(weekday) != weekday or not 1 <= weekday <= 7):
                            raise ValueError("День недели должен быть числом от 1 до 7")
                        data["bells"].append(BuildingBell(building=row["building"], shift=row["shift"],
                                                          weekday=None if weekday is None else int(weekday) - 1,
                                                          parity=parity))
                else:
                    code = _workload(row["workload"], checks)
                    data["assessments"].append(Assessment(workload=code, committee=_codes(row.get("committee"))))
            except ValidationError as error:
                issues.append(_entry(sheet, number, "Проверьте формат и обязательные поля",
                                     ", ".join(str(entry["loc"][0]) for entry in error.errors() if entry["loc"])))
            except ValueError as error:
                issues.append(_entry(sheet, number, str(error)))
    for code, cells in weekly.items():
        if sum(cell.hours for cell in cells) != checks.workloads[code].total_academic_hours:
            issues.append(_entry(WEEKLY, weekly_rows[code], f"{code} · сумма часов по неделям не совпадает с нагрузкой"))
    if issues:
        raise TimetableError("Проверьте строки в книге Excel", issues)
    try:
        return ScheduleRules.model_validate(data), counts
    except ValidationError as error:
        raise TimetableError("Набор правил слишком большой или содержит неверные поля") from error


def read_semester_rules(raw, batch, current):
    sheets = _source_rows(raw)
    checks = PlacementChecks(batch)
    rules, counts = _update_rules(sheets, current, checks)
    try:
        PlacementChecks(batch, rules)
    except TimetableError as error:
        if error.issues:
            raise
        sources = [
            _entry(sheet, row["_excel_row"], str(error)) for sheet, rows in sheets.items() for row in rows
            if row.get("workload") and str(row["workload"]).strip().upper() in str(error)
        ]
        raise TimetableError(str(error), sources) from error
    return rules, counts
