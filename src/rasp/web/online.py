"""Authenticated staff workspace and an anonymous published timetable."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date as CalendarDate
from hashlib import sha256
from hmac import compare_digest
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from openpyxl import Workbook
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from rasp.application.semester_transfer import MAX_PACKAGE_BYTES, export_semester, read_semester, review_package
from rasp.application.semester_rules_excel import read_semester_rules
from rasp.application.timetable import (
    RULES_VERSION, TimetableError, apply_rules, change_retake, edit_lessons, initial_lessons,
    placement_options, practice_calendar, retake_options, schedule_catalog, schedule_issues,
    suggest_weekly_hours, term_batch, timing_notices, weekly_report,
)
from rasp.application.timetable_operations import Excursion, Retake
from rasp.application.timetable_rules import ScheduleRules
from rasp.imports.excel import MAX_FILE_SIZE
from rasp.storage.online import ROLES, SESSION_TTL, ConflictError, OnlineStore, ThrottledError
from rasp.web.app import STATIC_DIR, create_app

API = "/api/online"
COOKIE = "rasp_session"
LOCAL = {"localhost", "127.0.0.1", "::1", "testserver"}
EDITOR = {"leader", "editor"}
Role = Literal["admin", "leader", "editor"]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Login(Input):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class DesktopSetup(Login):
    token: str = Field(min_length=1, max_length=128)


class UserInput(Login):
    roles: list[Role] = Field(min_length=1, max_length=3)


class UserUpdate(Input):
    roles: list[Role] | None = Field(default=None, min_length=1, max_length=3)
    password: str | None = Field(default=None, min_length=12, max_length=256)
    enabled: bool | None = None


class Term(Input):
    title: str = Field(min_length=1, max_length=120, pattern=r"\S")
    year: str = Field(pattern=r"^\d{4}/\d{4}$")
    semester: int = Field(ge=1, le=2)


class Revision(Input):
    revision: int = Field(ge=1)


class PublishRequest(Revision):
    replace_publication_id: int | None = Field(default=None, ge=1)


class Generation(Revision):
    seed: int = Field(default=0, ge=0, le=2_147_483_647)
    time_limit: int = Field(default=30, ge=1, le=300)


class RuleUpdate(Revision):
    rules: ScheduleRules


class RetakeUpdate(Revision):
    retake: Retake


class Changes(Input):
    date: CalendarDate | None = None
    slot: Code | None = None
    teacher: Code | None = None
    room: Code | None = None
    room2: Code | None = None
    pinned: bool | None = None
    cancelled: bool | None = None
    excursion: Excursion | None = None


class Edit(Revision):
    changes: Changes
    scope: Literal["one", "series"] = "one"
    reason: Reason | None = None
    allow_daily_overload: bool = False
    makeup: bool = False


def _error(status, message, issues=None):
    return HTTPException(status, {"message": message, "issues": issues or []})


def _origin(origin, postgres):
    parsed = urlsplit(origin)
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise RuntimeError("RASP_ORIGIN must be an origin such as https://schedule.example.org")
    if postgres and parsed.scheme != "https":
        raise RuntimeError("PostgreSQL mode requires an HTTPS origin")
    if not postgres and parsed.hostname not in LOCAL:
        raise RuntimeError("SQLite development mode requires a loopback origin")
    return parsed


def _draft_doc(record):
    fields = {key: value for key, value in record["payload"].items() if key != "transfer_previous"}
    return fields | {key: record[key] for key in ("id", "revision", "source_version_id", "updated")}


def _summary(record):
    data = record["payload"]
    return {key: data.get(key) for key in ("title", "year", "semester", "base_publication_id", "generation_id")} | {
        "id": record["id"], "revision": record["revision"],
    }


def _publication_summary(record):
    return {key: value for key, value in _summary(record).items() if key != "generation_id"} | {
        "published_at": record["created"]
    }


def _changes(current, prev):
    lookup = {row["id"]: row for row in prev}
    fields = ("date", "slot", "teacher", "room", "room2", "cancelled", "excursion")
    return [
        {"id": row["id"], "subject": row["subject_name"],
         "before": {key: lookup[row["id"]].get(key) for key in fields},
         "after": {key: row.get(key) for key in fields}}
        for row in current if row["id"] in lookup and
        any(row.get(key) != lookup[row["id"]].get(key) for key in (*fields, "cancellations"))
    ]


def _past_placements(data):
    previous = data.get("transfer_previous", {})
    return [row | previous.get(row["id"], {}) for row in data["lessons"]]


def _transferred_changes(data):
    return _changes(data["lessons"], [{"id": identity, **row}
                    for identity, row in data.get("transfer_previous", {}).items()])


def _public_doc(record):
    lesson_fields = ("id", "group", "subject", "subject_name", "teacher", "room", "slot",
                     "hours", "date", "cancelled", "subgroup", "stream", "kind",
                     "room2", "committee", "mode", "two_rooms", "starts_at", "ends_at", "excursion", "makeup_date")
    payload = record["payload"]
    changed = {item["id"]: item["before"] for item in payload.get("public_changes", [])}
    lessons = []
    for row in payload["lessons"]:
        if not row["date"]:
            continue
        cancelled = row.get("cancellations", ())
        lessons.append(row | {"makeup_date": cancelled[-1]["date"]} if cancelled and not row["cancelled"] else row)
        for index, missed in enumerate(cancelled):
            lessons.append(row | missed | {"id": f'{row["id"]}@cancelled-{index}', "cancelled": True,
                                            "makeup_date": None, "hours": 0})
    lessons.extend(payload.get("retakes", ()))
    practices = payload.get("practice_schedule", [])
    codes = {plural: {row.get(field) for row in lessons} |
             {value.get(field) for value in changed.values()}
             for field, plural in (("group", "groups"), ("subject", "subjects"),
                                   ("teacher", "teachers"), ("room", "rooms"), ("slot", "slots"))}
    codes["groups"].update(row["group"] for row in practices)
    catalog = {key: {code: name for code, name in payload["catalog"][key].items() if code in used}
               for key, used in codes.items()}
    for plural, extra in (("rooms", {row.get("room2") for row in lessons} |
                           {value.get("room2") for value in changed.values()}),
                          ("teachers", {code for row in lessons for code in row.get("committee") or ()})):
        catalog[plural].update({code: name for code, name in payload["catalog"][plural].items()
                                if code in extra})
    return _publication_summary(record) | {
        "catalog": catalog,
        "practices": practices,
        "lessons": [{field: row.get(field) for field in lesson_fields} |
                    {"changed": row["id"] in changed, "previous": changed.get(row["id"])}
                    for row in lessons],
    }


def _excel(doc):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Расписание"
    sheet.append([doc["title"], f'{doc["year"]} · семестр {doc["semester"]}',
                  f'Публикация {doc["id"]} · {doc["published_at"][:10]}'])
    sheet.append(["Дата", "Время", "Группа", "Подгруппа", "Дисциплина", "Преподаватель", "Аудитория",
                  "Академические часы", "Формат", "Вторая аудитория", "Комиссия", "Место мероприятия", "Статус"])
    sheet.freeze_panes = "C3"
    catalog = doc["catalog"]
    for row in sorted(doc["lessons"], key=lambda row: (row["date"], row["starts_at"] or
                      catalog["slots"].get(row["slot"], ""), row["group"])):
        time_label = (f'{row["starts_at"]}–{row["ends_at"]}' if row["starts_at"] and row["ends_at"]
                      else catalog["slots"].get(row["slot"], row["slot"]))
        excursion = row["excursion"] if row["cancelled"] else None
        status = ("Экскурсия" if excursion else "Отменено" if row["cancelled"] else
                  "Пересдача" if row["kind"] == "retake" else
                  f'Отработка за {row["makeup_date"]}' if row["makeup_date"] else "Изменено" if row["changed"] else "")
        title = f'{excursion["title"]} (вместо «{row["subject_name"]}»)' if excursion else row["subject_name"]
        sheet.append([row["date"], time_label, row["group"], row["subgroup"], title,
                      None if excursion else catalog["teachers"].get(row["teacher"], row["teacher"]),
                      None if excursion else catalog["rooms"].get(row["room"], row["room"]),
                      0 if row["cancelled"] else row["hours"],
                      "Дистанционно" if row["mode"] == "remote" else "Очно",
                      None if excursion else catalog["rooms"].get(row["room2"], row["room2"]),
                      "" if excursion else ", ".join(catalog["teachers"].get(code, code) for code in row["committee"] or ()),
                      excursion["place"] if excursion else None, status])
    if doc["practices"]:
        practice_sheet = workbook.create_sheet("Практика")
        practice_sheet.append(["Дата", "Группа", "Подгруппа", "Вид практики", "Название", "Место", "Академические часы"])
        for row in doc["practices"]:
            practice_sheet.append([row["date"], row["group"], row["subgroup"],
                                   "Учебная" if row["kind"] == "training" else "Производственная",
                                   row["title"], row["place"], row["hours"]])
        practice_sheet.freeze_panes = "C2"
        for column, width in zip("ABCDEFG", (15, 16, 16, 22, 38, 34, 24)):
            practice_sheet.column_dimensions[column].width = width
    # Force imported labels to remain literal text, including leading '='.
    for page in workbook.worksheets:
        for row in page.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
    sheet.auto_filter.ref = f"A2:M{sheet.max_row}"
    for column, width in zip("ABCDEFGHIJKLM", (15, 23, 16, 15, 38, 35, 25, 16, 17, 25, 35, 25, 23)):
        sheet.column_dimensions[column].width = width
    data = BytesIO()
    for tab in workbook.worksheets:
        for row in tab.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    workbook.save(data)
    workbook.close()
    return data.getvalue()


def create_online_app(store=None, origin=None, *, desktop_setup_token=None, desktop_stop=None):
    store = store or OnlineStore.from_env()
    origin = origin or os.environ.get("RASP_ORIGIN")
    if not origin:
        raise RuntimeError("Set RASP_ORIGIN to the exact address used by staff")
    address = _origin(origin, store.postgres)
    if (desktop_setup_token or desktop_stop) and (store.postgres or address.hostname != "127.0.0.1"):
        raise RuntimeError("Desktop actions require IPv4 loopback and local storage")
    host = f"[{address.hostname}]" if ":" in address.hostname else address.hostname
    app = create_app(repository=store, allowed_hosts=(host,), online_origin=origin)

    @asynccontextmanager
    async def lifespan(_):
        await run_in_threadpool(store.initialize)
        yield

    app.router.lifespan_context = lifespan

    def viewer(request: Request):
        return store.session(request.cookies.get(COOKIE))

    def signed_in(user=Depends(viewer)):
        if not user:
            raise _error(401, "Войдите под своей учётной записью")
        return user

    def editor(user=Depends(signed_in)):
        if not EDITOR.intersection(user["roles"]):
            raise _error(403, "Требуется роль ответственного или руководителя")
        return user

    def admin(user=Depends(signed_in)):
        if "admin" not in user["roles"]:
            raise _error(403, "Требуются права администратора")
        return user

    def leader(user=Depends(signed_in)):
        if "leader" not in user["roles"]:
            raise _error(403, "Публикацию выполняет руководитель")
        return user

    @app.middleware("http")
    async def staff_data_boundary(request, call_next):
        path = request.url.path
        if path.startswith("/api/") and not path.startswith(API + "/"):
            if path == "/api/solver/runs":
                return JSONResponse({"error": {"message": "Запустите фоновый расчёт в рабочем расписании"}}, 404)
            user = await run_in_threadpool(viewer, request)
            if not user or not EDITOR.intersection(user["roles"]):
                return JSONResponse({"error": {"message": "Войдите как ответственный или руководитель"}},
                                    403 if user else 401)
        return await call_next(request)

    @app.exception_handler(ConflictError)
    async def conflict(_, error):
        return JSONResponse({"error": {"message": str(error), "code": "revision_conflict"}}, 409)

    @app.exception_handler(ThrottledError)
    async def throttled(_, error):
        return JSONResponse({"error": {"message": str(error)}}, 429, headers={"Retry-After": "300"})

    @app.exception_handler(TimetableError)
    async def bad_timetable(_, error):
        return JSONResponse({"error": {"message": str(error)}, "issues": error.issues}, 422)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_, error):
        fields = [".".join(map(str, entry["loc"][1:])) for entry in error.errors()]
        return JSONResponse({"error": {"message": "Проверьте поля: " + ", ".join(filter(None, fields))}}, 422)

    def draft_or_404(draft_id):
        record = store.get_draft(draft_id)
        if record is None:
            raise _error(404, "Черновик не найден")
        return record

    def publication_or_404(publication_id):
        record = store.get_publication(publication_id)
        if record is None:
            raise _error(404, "Публикация не найдена")
        return record

    def verify_revision(record, expected):
        if record["revision"] != expected:
            raise ConflictError("Черновик изменился. Обновите расписание и повторите действие.")
        if record["payload"]["rules_version"] != RULES_VERSION:
            raise ConflictError("Правила изменились. Создайте новый черновик с актуальными правилами.")

    def rules_for(data):
        return ScheduleRules.model_validate(data.get("rules", {}))

    def package_response(record, state):
        data = record["payload"]
        if data["rules_version"] != RULES_VERSION:
            raise _error(409, "Создайте черновик с актуальными правилами перед переносом")
        previous = data.get("transfer_previous", {})
        if state == "published":
            previous = {entry["id"]: entry["before"] for entry in data.get("public_changes", ())}
        elif base_id := data.get("base_publication_id"):
            base = publication_or_404(base_id)["payload"]
            original = publication_or_404(base.get("original_publication_id") or base_id)["payload"]
            previous = {entry["id"]: entry["before"] for entry in _changes(data["lessons"], _past_placements(original))}
        raw = export_semester(store.get_batch(record["source_version_id"]), data, state, previous)
        if len(raw) > MAX_PACKAGE_BYTES:
            raise _error(413, "Пакет семестра превышает 64 МиБ")
        year = data["year"].replace("/", "-")
        return Response(raw, media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="semester-{year}-{data["semester"]}.rasp.json"',
                                 "Cache-Control": "no-store"})

    async def uploaded_file(request, limit, message):
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > limit:
                raise _error(413, message)
            data.extend(part)
        return data

    async def uploaded_package(request):
        return await uploaded_file(request, MAX_PACKAGE_BYTES, "Пакет семестра превышает 64 МиБ")

    def package_preview(raw, digest):
        package, data = read_semester(raw)
        return review_package(package, data) | {
            "digest": digest,
            "current_publication_id": store.active_publication_id(package.year, package.semester),
        }

    def save_package(raw, digest, actor):
        package, data = read_semester(raw)
        return store.import_semester(digest, package.source, data, actor)

    @app.get("/")
    @app.get("/staff")
    def home():
        return FileResponse(STATIC_DIR / "online.html")

    @app.get("/help")
    def help_page():
        return FileResponse(STATIC_DIR / "help.html")

    @app.get("/staff/data")
    def staff_data(_=Depends(editor)):
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("<body>", '<body class="online-import">', 1)
        html = html.replace('href="/" aria-label=', 'href="/staff" aria-label=', 1)
        html = html.replace('aria-label="Расписание колледжа, главная"', 'aria-label="К рабочему расписанию"', 1)
        html = html.replace("<strong>Диспетчерская</strong>", "<strong>Рабочее расписание</strong>", 1)
        html = html.replace('<div class="system-state" id="system-state"',
                            '<a class="import-help" href="/help">Помощь</a>\n'
                            '        <div class="system-state" id="system-state"', 1)
        html = html.replace("Выберите удобный способ. Оба режима создают локальную версию данных.",
                            "Загрузите готовую книгу Excel или введите данные вручную.")
        if not desktop_stop:
            html = html.replace("Локальная обработка", "Проверка на сервере")
            html = html.replace("Файл проверяется на этом компьютере.", "Файл проверяется на сервере колледжа.")
        html = html.replace('<section class="solver-workspace"', '<section hidden class="solver-workspace"')
        html = html.replace("Локальная система · данные не отправляются во внешние сервисы",
                            '<a href="/staff">К рабочему расписанию</a>')
        return HTMLResponse(html)

    @app.get(API + "/session")
    def session(user=Depends(viewer)):
        result = {"user": user}
        if desktop_setup_token or desktop_stop:
            result.update(desktop=bool(desktop_stop),
                          desktop_setup_needed=bool(desktop_setup_token and not user and not store.list_users()))
        return result

    @app.post(API + "/login")
    def login(payload: Login, request: Request, response: Response):
        result = store.login(payload.username, payload.password, request.client.host if request.client else "unknown")
        if not result:
            raise _error(401, "Проверьте логин и пароль")
        store.logout(request.cookies.get(COOKIE))
        token, user = result
        response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True,
                            secure=address.scheme == "https", samesite="strict", path="/")
        return {"user": user}

    if desktop_setup_token:
        @app.post(API + "/desktop-setup", status_code=201)
        def desktop_setup(payload: DesktopSetup, request: Request, response: Response):
            if not compare_digest(payload.token.encode(), desktop_setup_token.encode()):
                raise _error(403, "Откройте программу через ярлык для первичной настройки")
            try:
                store.create_user(payload.username, payload.password, ROLES, bootstrap=True)
            except ValueError as error:
                raise _error(422, str(error)) from error
            return login(payload, request, response)

    if desktop_stop:
        @app.post(API + "/desktop-stop", status_code=204)
        def stop_desktop(tasks: BackgroundTasks, _=Depends(admin)):
            tasks.add_task(desktop_stop)

    @app.post(API + "/logout")
    def logout(request: Request, response: Response):
        store.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/", httponly=True, secure=address.scheme == "https", samesite="strict")
        return {"user": None}

    @app.get(API + "/users")
    def users(_=Depends(admin)):
        return {"users": store.list_users()}

    @app.post(API + "/users", status_code=201)
    def create_user(payload: UserInput, user=Depends(admin)):
        try:
            return store.create_user(payload.username, payload.password, payload.roles, actor=user["username"])
        except ValueError as error:
            raise _error(422, str(error)) from error

    @app.patch(API + "/users/{username}")
    def update_user(username: str, payload: UserUpdate, user=Depends(admin)):
        try:
            result = store.update_user(username, actor=user["username"], **payload.model_dump())
        except ValueError as error:
            raise _error(422, str(error)) from error
        if result is None:
            raise _error(404, "Пользователь не найден")
        return result

    @app.get(API + "/terms")
    def terms(_=Depends(editor)):
        _, batch = store.active_input()
        periods = sorted({(row.academic_year, row.semester) for row in batch.workloads}, reverse=True) if batch else []
        return {"terms": [{"year": year, "semester": sem} for year, sem in periods]}

    @app.get(API + "/drafts")
    def drafts(_=Depends(editor)):
        return {"drafts": store.list_drafts()}

    @app.post(API + "/drafts", status_code=201)
    def create_draft(payload: Term, user=Depends(editor)):
        source, batch = store.active_input()
        if not batch:
            raise _error(409, "Активируйте учебную нагрузку в разделе «Исходные данные»")
        draft = payload.model_dump() | {
            "title": payload.title.strip(), "rules_version": RULES_VERSION,
            "lessons": initial_lessons(batch, payload.year, payload.semester),
            "catalog": schedule_catalog(batch, payload.year, payload.semester),
        }
        return _draft_doc(store.create_draft(source, draft, user["username"]))

    @app.get(API + "/drafts/{draft_id}")
    def get_draft(draft_id: int, _=Depends(editor)):
        data = _draft_doc(draft_or_404(draft_id))
        if "shifts" not in data["catalog"]:
            batch = store.get_batch(data["source_version_id"])
            data["catalog"] = schedule_catalog(batch, data["year"], data["semester"])
        return data | {"published_id": store.published_draft(draft_id)}

    @app.get(API + "/drafts/{draft_id}/semester-package")
    def draft_package(draft_id: int, _=Depends(editor)):
        record = draft_or_404(draft_id)
        published_id = store.published_draft(draft_id)
        if published_id is not None:
            return package_response(publication_or_404(published_id), "published")
        state = "amendment" if record["payload"].get("base_publication_id") else record["payload"].get("transfer_state", "draft")
        return package_response(record, state)

    @app.get(API + "/publications/{publication_id}/semester-package")
    def publication_package(publication_id: int, _=Depends(editor)):
        return package_response(publication_or_404(publication_id), "published")

    @app.post(API + "/semester-import/preview")
    async def preview_import(request: Request, _=Depends(editor)):
        raw = await uploaded_package(request)
        result = await run_in_threadpool(package_preview, raw, sha256(raw).hexdigest())
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post(API + "/semester-import/commit", status_code=201)
    async def import_package(request: Request, response: Response,
                             digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")], user=Depends(editor)):
        raw = await uploaded_package(request)
        if not compare_digest(sha256(raw).hexdigest(), digest):
            raise _error(409, "Файл изменился. Проверьте выбранный пакет ещё раз.")
        record, created = await run_in_threadpool(save_package, raw, digest, user["username"])
        if not created:
            response.status_code = 200
        response.headers["Cache-Control"] = "no-store"
        return _summary(record)

    @app.get(API + "/drafts/{draft_id}/revision")
    def draft_revision(draft_id: int, _=Depends(editor)):
        revision = store.draft_revision(draft_id)
        if revision is None:
            raise _error(404, "Черновик не найден")
        return {"revision": revision}

    @app.get(API + "/drafts/{draft_id}/options/{lesson_id:path}")
    def options(draft_id: int, lesson_id: str, date: CalendarDate | None = None, teacher: Code | None = None,
                room: Code | None = None, room2: Code | None = None, include_restricted: bool = False,
                makeup: bool = False, _=Depends(editor)):
        record = draft_or_404(draft_id)
        data = record["payload"]
        batch = store.get_batch(record["source_version_id"])
        return {"options": placement_options(batch, data["year"], data["semester"], data["lessons"],
                                             lesson_id, day=date, teacher=teacher, room=room, room2=room2,
                                             rules=rules_for(data), include_restricted=include_restricted,
                                             retakes=data.get("retakes", ()), makeup=makeup)}

    def prepared_rules(record, batch, rules):
        data = record["payload"]
        lessons = apply_rules(batch, data["year"], data["semester"], data["lessons"], rules,
                              retakes=data.get("retakes", ()))
        return data | {"rules": rules.model_dump(mode="json"), "lessons": lessons,
                       "catalog": schedule_catalog(batch, data["year"], data["semester"]),
                       "practice_schedule": practice_calendar(batch, data["year"], data["semester"], rules)}

    def save_rules(record, data, user):
        settings = data["rules"]
        audit = {key: len(value) for key, value in settings.items() if isinstance(value, (dict, list))}
        return _draft_doc(store.save_draft(record["id"], record["revision"], data, user["username"],
                                           {"semester_rules": audit}))

    @app.patch(API + "/drafts/{draft_id}/rules")
    def configure_rules(draft_id: int, payload: RuleUpdate, user=Depends(editor)):
        record = draft_or_404(draft_id)
        verify_revision(record, payload.revision)
        data = record["payload"]
        if (data.get("base_publication_id") and
                rules_for(data).model_dump(exclude={"practices"}) != payload.rules.model_dump(exclude={"practices"})):
            raise _error(409, "Правила опубликованного семестра зафиксированы")
        batch = store.get_batch(record["source_version_id"])
        return save_rules(record, prepared_rules(record, batch, payload.rules), user)

    def apply_rule_workbook(draft_id, revision, raw, user, digest=None):
        record = draft_or_404(draft_id)
        verify_revision(record, revision)
        data = record["payload"]
        if data.get("base_publication_id"):
            raise _error(409, "Правила опубликованного семестра зафиксированы")
        workbook_digest = sha256(raw).hexdigest()
        if digest is not None and not compare_digest(workbook_digest, digest):
            raise _error(409, "Файл изменился. Проверьте выбранную книгу ещё раз.")
        batch = store.get_batch(record["source_version_id"])
        rules, counts = read_semester_rules(raw, term_batch(batch, data["year"], data["semester"]), rules_for(data))
        prepared = prepared_rules(record, batch, rules)
        if digest is None:
            return {"revision": revision, "digest": workbook_digest, "sheets": counts}
        return save_rules(record, prepared, user)

    @app.post(API + "/drafts/{draft_id}/rules-import/preview")
    async def preview_rules_workbook(draft_id: int, revision: Annotated[int, Query(ge=1)],
                                     request: Request, user=Depends(editor)):
        raw = await uploaded_file(request, MAX_FILE_SIZE, "Книга правил превышает 10 МиБ")
        return await run_in_threadpool(apply_rule_workbook, draft_id, revision, raw, user)

    @app.post(API + "/drafts/{draft_id}/rules-import/commit")
    async def commit_rules_workbook(draft_id: int, revision: Annotated[int, Query(ge=1)],
                                    digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
                                    request: Request, user=Depends(editor)):
        raw = await uploaded_file(request, MAX_FILE_SIZE, "Книга правил превышает 10 МиБ")
        return await run_in_threadpool(apply_rule_workbook, draft_id, revision, raw, user, digest)

    @app.get(API + "/drafts/{draft_id}/week-suggestion")
    def suggest_week(draft_id: int, workload: Code, _=Depends(editor)):
        record = draft_or_404(draft_id)
        data = record["payload"]
        batch = store.get_batch(record["source_version_id"])
        return {"weekly": suggest_weekly_hours(batch, data["year"], data["semester"], workload,
                                              data["lessons"], rules=rules_for(data))}

    @app.get(API + "/drafts/{draft_id}/retakes/options")
    def exam_options(draft_id: int, workload: Code, date: CalendarDate, teacher: Code, room: Code,
                     hours: int = Query(default=1, ge=1, le=8), subgroup: Code | None = None,
                     retake_id: Code | None = None, _=Depends(editor)):
        record = draft_or_404(draft_id)
        data = record["payload"]
        batch = store.get_batch(record["source_version_id"])
        request = Retake(workload=workload, date=date, slot="option", teacher=teacher, room=room,
                         hours=hours, subgroup=subgroup)
        return {"options": retake_options(batch, data["year"], data["semester"], data["lessons"],
                                          data.get("retakes", ()), request, rules=rules_for(data), identity=retake_id)}

    def save_retake(draft_id, identity, revision, retake, user, *, existing=False):
        record = draft_or_404(draft_id)
        verify_revision(record, revision)
        data = record["payload"]
        batch = store.get_batch(record["source_version_id"])
        revised = change_retake(batch, data["year"], data["semester"], data["lessons"], data.get("retakes", ()),
                                identity, retake, rules=rules_for(data), existing=existing)
        saved = store.save_draft(draft_id, revision, data | {"retakes": revised}, user["username"],
                                 {"retake_id": identity, "retake": retake.model_dump(mode="json") if retake else None})
        return _draft_doc(saved)

    @app.post(API + "/drafts/{draft_id}/retakes", status_code=201)
    def create_retake(draft_id: int, payload: RetakeUpdate, user=Depends(editor)):
        return save_retake(draft_id, uuid4().hex, payload.revision, payload.retake, user)

    @app.patch(API + "/drafts/{draft_id}/retakes/{retake_id}")
    def edit_retake(draft_id: int, retake_id: Code, payload: RetakeUpdate, user=Depends(editor)):
        return save_retake(draft_id, retake_id, payload.revision, payload.retake, user, existing=True)

    @app.delete(API + "/drafts/{draft_id}/retakes/{retake_id}")
    def delete_retake(draft_id: int, retake_id: Code, payload: Revision, user=Depends(editor)):
        return save_retake(draft_id, retake_id, payload.revision, None, user, existing=True)

    @app.patch(API + "/drafts/{draft_id}/lessons/{lesson_id:path}")
    def edit(draft_id: int, lesson_id: str, payload: Edit, user=Depends(editor)):
        record = draft_or_404(draft_id)
        verify_revision(record, payload.revision)
        data = record["payload"]
        batch = store.get_batch(record["source_version_id"])
        changes = payload.changes.model_dump(mode="json", exclude_unset=True)
        for key in ("pinned", "cancelled", "teacher"):
            if key in changes and changes[key] is None:
                raise _error(422, "Выберите допустимое значение")
        if payload.reason:
            changes["reason"] = payload.reason
        rules = rules_for(data)
        updated = edit_lessons(batch, data["year"], data["semester"], data["lessons"], lesson_id, changes,
                               scope=payload.scope, amendment=bool(data.get("base_publication_id")),
                               rules=rules, allow_daily_overload=payload.allow_daily_overload,
                               makeup=payload.makeup, retakes=data.get("retakes", ()))
        differences = _changes(updated, data["lessons"])
        if updated == data["lessons"]:
            return _draft_doc(record)
        saved = store.save_draft(draft_id, payload.revision, data | {"lessons": updated}, user["username"],
                                 {"lesson_id": lesson_id, "scope": payload.scope, "reason": payload.reason,
                                  "changes": differences, "pinned": changes.get("pinned"),
                                  "makeup": payload.makeup,
                                  "daily_limit_override": payload.allow_daily_overload})
        prior = {entry["message"] for entry in timing_notices(batch, data["year"], data["semester"],
                                                              data["lessons"], rules)}
        notices = timing_notices(batch, data["year"], data["semester"], updated, rules)
        return _draft_doc(saved) | {"advisories": [entry for entry in notices if entry["message"] not in prior]}

    def review_data(record, *, publication=True):
        data = record["payload"]
        batch = store.get_batch(record["source_version_id"])
        amendment_base = data.get("base_publication_id")
        replacement = (store.active_publication_id(data["year"], data["semester"])
                       if data.get("transfer_state") and not amendment_base else None)
        base = amendment_base or replacement
        previous = publication_or_404(base)["payload"] if base else {}
        retakes = data.get("retakes", ())
        issues = schedule_issues(batch, data["year"], data["semester"], data["lessons"],
                                 publication=publication, amendment=bool(amendment_base) or
                                 data.get("transfer_state") in {"published", "amendment"},
                                 rules=rules_for(data), retakes=retakes)
        regular = [row for row in data["lessons"] if row["date"] and not row["cancelled"]]
        pending = [row for row in data["lessons"] if row["cancelled"]]
        before_retakes = {row["id"]: row for row in previous.get("retakes", ())}
        current_retakes = {row["id"]: row for row in retakes}
        return {"issues": issues, "changes": _changes(data["lessons"], previous["lessons"]) if previous else
                                              _transferred_changes(data),
                "replaces_publication_id": replacement,
                "retake_changes": before_retakes != current_retakes,
                "practice_changes": data.get("practice_schedule", []) != previous.get("practice_schedule", []),
                "weekly": weekly_report(data["lessons"], data["catalog"]),
                "planned_hours": sum(row["hours"] for row in data["lessons"]),
                "scheduled_hours": sum(row["hours"] for row in regular),
                "makeup_hours": sum(row["hours"] for row in regular if row.get("cancellations")),
                "pending_makeup_hours": sum(row["hours"] for row in pending),
                "retake_hours": sum(row["hours"] for row in retakes),
                "practice_hours": sum(row["hours"] for row in data.get("practice_schedule", ()))}

    @app.get(API + "/drafts/{draft_id}/review")
    def review(draft_id: int, _=Depends(editor)):
        record = draft_or_404(draft_id)
        return review_data(record) | {"revision": record["revision"], "history": store.history(draft_id)}

    @app.get(API + "/jobs")
    def jobs(_=Depends(editor)):
        return {"jobs": store.list_jobs()}

    @app.post(API + "/drafts/{draft_id}/generate", status_code=202)
    def generate(draft_id: int, payload: Generation, user=Depends(editor)):
        record = draft_or_404(draft_id)
        verify_revision(record, payload.revision)
        if record["payload"].get("base_publication_id"):
            raise _error(409, "В опубликованном семестре вносите изменения на конкретную дату")
        return store.enqueue_job(draft_id, payload.revision, user["username"], payload.seed, payload.time_limit)

    @app.post(API + "/drafts/{draft_id}/publish", status_code=201)
    def publish(draft_id: int, payload: PublishRequest, user=Depends(leader)):
        record = draft_or_404(draft_id)
        verify_revision(record, payload.revision)
        if published_id := store.published_draft(draft_id):
            return _publication_summary(publication_or_404(published_id))
        review = review_data(record)
        data = record["payload"]
        if any(issue["severity"] == "error" for issue in review["issues"]):
            raise _error(422, "Устраните ошибки перед публикацией", review["issues"])
        if data.get("base_publication_id") and not any(review[key] for key in
                                                      ("changes", "retake_changes", "practice_changes")):
            raise _error(422, "Сначала внесите изменения в расписание")
        if review["replaces_publication_id"] != payload.replace_publication_id:
            raise _error(409, "Проверьте действующую публикацию и подтвердите выпуск новой версии")
        base = data.get("base_publication_id") or review["replaces_publication_id"]
        if base:
            previous = publication_or_404(base)["payload"]
            original = previous.get("original_publication_id") or base
            original_data = publication_or_404(original)["payload"]
            data = data | {"original_publication_id": original,
                           "public_changes": _changes(data["lessons"], _past_placements(original_data))}
            if review["replaces_publication_id"]:
                data["transfer_target_id"] = base
        elif data.get("transfer_previous"):
            data = data | {"public_changes": _transferred_changes(data)}
        return _publication_summary(store.publish(draft_id, payload.revision, user["username"], data))

    @app.post(API + "/publications/{publication_id}/amend", status_code=201)
    def amend(publication_id: int, user=Depends(editor)):
        record = publication_or_404(publication_id)
        if publication_id not in {item["id"] for item in store.list_publications()}:
            raise ConflictError("Откройте действующую публикацию, чтобы подготовить изменения")
        data = record["payload"] | {"base_publication_id": publication_id}
        return _draft_doc(store.create_draft(record["source_version_id"], data, user["username"]))

    @app.get(API + "/public")
    def public():
        return {"publications": [_publication_summary(record) for record in store.list_publications()]}

    @app.get(API + "/public/{publication_id}")
    def published(publication_id: int):
        return _public_doc(publication_or_404(publication_id))

    @app.get(API + "/public/{publication_id}/export.xlsx")
    def published_excel(publication_id: int):
        doc = _public_doc(publication_or_404(publication_id))
        return Response(_excel(doc), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="schedule-{publication_id}.xlsx"'})

    return app
