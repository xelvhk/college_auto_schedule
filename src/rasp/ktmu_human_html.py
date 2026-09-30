from __future__ import annotations

import argparse
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
from typing import Any, Mapping, Sequence


_WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


def _code(prefix: str, source_id: object) -> str:
    digest = sha256(str(source_id).encode()).hexdigest()[:12].upper()
    return f"{prefix}-{digest}"


def _name_map(rows: Sequence[Mapping[str, Any]], prefix: str) -> dict[str, str]:
    return {_code(prefix, row["id"]): str(row["name"]) for row in rows}


def _split_period_time(period: object, occupied_slots: Sequence[str]) -> str:
    text = str(period or "")
    if "–" not in text or len(occupied_slots) != 1:
        return text or "Время не указано"
    starts_at, ends_at = (part.strip() for part in text.split("–", 1))

    def minutes(value: str) -> int:
        hours, minute = (int(part) for part in value.split(":"))
        return hours * 60 + minute

    def formatted(value: int) -> str:
        return f"{value // 60:02d}:{value % 60:02d}"

    start = minutes(starts_at)
    end = minutes(ends_at)
    middle = start + round((end - start) / 2)
    if occupied_slots[0].endswith("-2"):
        return f"{formatted(middle)}–{formatted(end)}"
    return f"{formatted(start)}–{formatted(middle)}"


def build_display_events(
    schedule: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> list[dict[str, Any]]:
    data = snapshot["data"]
    groups = _name_map(data["groups"], "G")
    teachers = _name_map(data["teachers"], "T")
    subjects = _name_map(data["subjects"], "D")
    rooms = _name_map(data["rooms"], "R")
    period_times = data["config"]["periodTimes"]
    semester_start = date.fromisoformat(data["config"]["semesterStart"])
    first_week_start = semester_start - timedelta(days=semester_start.weekday())
    events: list[dict[str, Any]] = []

    for assignment in schedule["assignments"]:
        slot_code = str(assignment["slotCode"])
        slot_parts = slot_code.removeprefix("P").split("-", 1)
        pair_number = int(slot_parts[0]) if slot_parts[0].isdigit() else None
        occupied = [str(item) for item in assignment["occupiedSlotCodes"]]
        half = (
            slot_parts[1]
            if pair_number is not None and len(occupied) == 1 and len(slot_parts) == 2
            else None
        )
        lesson_date = date.fromisoformat(assignment["lessonDate"])
        group_codes = assignment.get("groupCodes") or [assignment["groupCode"]]
        event_groups = [groups[code] for code in group_codes]
        is_remote = bool(assignment.get("isRemote"))
        events.append(
            {
                "eventId": assignment["demandCode"],
                "date": lesson_date.isoformat(),
                "week": (lesson_date - first_week_start).days // 7 + 1,
                "weekday": _WEEKDAYS[lesson_date.weekday()],
                "pairNumber": pair_number,
                "pairLabel": (
                    slot_code
                    if pair_number is None
                    else f"{pair_number}{f' ({half}/2)' if half else ''}"
                ),
                "time": _split_period_time(
                    period_times[pair_number - 1] if pair_number else None,
                    occupied,
                ),
                "groups": event_groups,
                "teacher": teachers[assignment["teacherCode"]],
                "subject": subjects[assignment["disciplineCode"]],
                "room": (
                    "Дистанционно"
                    if is_remote
                    else rooms[assignment["roomCode"]]
                ),
                "format": "Дистанционно" if is_remote else "Очно",
            }
        )

    return sorted(
        events,
        key=lambda item: (
            item["date"],
            item["pairNumber"] or 99,
            item["subject"],
            item["eventId"],
        ),
    )


def render_schedule_html(
    events: Sequence[Mapping[str, Any]],
    *,
    week_count: int,
    semester_week_start: date,
) -> str:
    embedded = json.dumps(events, ensure_ascii=False, separators=(",", ":"))
    embedded = embedded.replace("<", "\\u003c")
    start_text = semester_week_start.isoformat()
    return f'''<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Календарь занятий</title>
  <style>
    :root{{--ink:#172638;--muted:#637486;--paper:#fff;--canvas:#eef2f4;--line:#d3dde3;--navy:#173a59;--teal:#08786f;--soft:#e6f3f1;--remote:#fff1cc;--remote-ink:#795100;--focus:#58bdb4}}
    *{{box-sizing:border-box}}body{{margin:0;background:var(--canvas);color:var(--ink);font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}header,main{{width:min(1440px,100%);margin:auto;padding-inline:24px}}header{{padding-top:28px;padding-bottom:18px}}h1{{margin:0 0 4px;font-size:clamp(28px,4vw,40px);letter-spacing:-.03em}}header p{{margin:0;color:var(--muted)}}.privacy{{margin-top:12px;padding:10px 14px;border-left:4px solid #d79a1e;background:#fff3d5;color:#7a4c00;font-size:14px}}.controls{{display:grid;grid-template-columns:180px minmax(220px,1fr) minmax(220px,1fr) auto;gap:12px;padding:16px;background:var(--paper);border:1px solid var(--line)}}label{{display:grid;min-width:0;gap:5px;color:var(--muted);font-size:13px}}select,button{{min-width:0;min-height:44px;padding:9px 11px;border:1px solid #9fb0bc;background:#fff;color:var(--ink);font:inherit}}select:focus,button:focus{{outline:3px solid var(--focus);outline-offset:1px}}button{{font-weight:700;cursor:pointer}}.week-control{{display:grid;grid-template-columns:44px minmax(130px,1fr) 44px;gap:6px}}.week-control button{{padding:0;font-size:20px}}.summary{{display:flex;justify-content:space-between;align-items:baseline;gap:16px;margin:20px 0 12px}}.summary h2{{margin:0;font-size:22px}}.summary span{{color:var(--muted)}}.calendar-shell{{overflow-x:auto;background:var(--paper);border:1px solid var(--line)}}.calendar-grid{{display:grid;grid-template-columns:repeat(6,minmax(190px,1fr));min-width:1140px}}.calendar-day{{min-width:0;border-left:1px solid var(--line)}}.calendar-day:first-child{{border-left:0}}.day-heading{{position:sticky;top:0;z-index:1;padding:12px 14px;background:var(--navy);color:#fff}}.day-heading strong,.day-heading span{{display:block}}.day-heading span{{margin-top:2px;color:#d9e7f0;font-size:13px}}.day-body{{display:grid;gap:10px;padding:10px;align-content:start}}.lesson{{display:grid;gap:7px;padding:11px;border-left:4px solid var(--teal);background:#f8fbfb}}.lesson.remote{{border-left-color:#d99a16;background:var(--remote)}}.pair{{display:flex;justify-content:space-between;gap:8px;color:var(--teal);font-size:13px;font-weight:750}}.remote .pair{{color:var(--remote-ink)}}.subject{{font-weight:720;overflow-wrap:anywhere}}.meta{{color:var(--muted);font-size:13px;overflow-wrap:anywhere}}.badges{{display:flex;flex-wrap:wrap;gap:5px}}.badge{{padding:2px 6px;background:var(--soft);color:var(--teal);font-size:11px;font-weight:700}}.remote .badge{{background:#fff8e8;color:var(--remote-ink)}}.day-empty{{padding:22px 10px;text-align:center;color:#8493a0;font-size:14px}}.empty{{padding:48px 20px;text-align:center;background:var(--paper);border:1px solid var(--line);color:var(--muted)}}.practice-note{{margin:14px 0 28px;color:var(--muted);font-size:13px}}
    @media(max-width:800px){{header,main{{padding-inline:12px}}.controls{{grid-template-columns:1fr 1fr}}.controls label:nth-child(2),.controls label:nth-child(3){{grid-column:auto}}.calendar-shell{{overflow:visible;border:0;background:transparent}}.calendar-grid{{display:grid;grid-template-columns:1fr 1fr;min-width:0;gap:12px}}.calendar-day{{border:1px solid var(--line);background:var(--paper)}}.summary{{display:block}}.summary span{{display:block;margin-top:4px}}}}
    @media(max-width:520px){{.controls{{grid-template-columns:1fr}}.controls label:nth-child(2),.controls label:nth-child(3){{grid-column:auto}}.calendar-grid{{grid-template-columns:1fr}}.calendar-day{{border-left:1px solid var(--line)}}}}
    @media print{{body{{background:#fff}}header,main{{width:100%;padding:0}}.controls,.privacy,.practice-note{{display:none}}.calendar-shell{{overflow:visible}}.calendar-grid{{min-width:0}}.lesson{{break-inside:avoid}}}}
  </style>
</head>
<body>
  <header>
    <h1>Календарь занятий</h1>
    <p>Локально сгенерированный вариант на {week_count} учебных недель</p>
    <div class="privacy" role="note">Приватная локальная версия: содержит реальные названия групп, ФИО преподавателей, предметы и аудитории. Не публикуйте файл без согласования.</div>
  </header>
  <main>
    <section class="controls" aria-label="Выбор расписания">
      <label for="entity-type">Показывать
        <select id="entity-type"><option value="group">Группа</option><option value="teacher">Преподаватель</option></select>
      </label>
      <label id="entity-label" for="entity">Группа<select id="entity"></select></label>
      <label for="week">Учебная неделя
        <span class="week-control"><button id="previous-week" type="button" aria-label="Предыдущая неделя">←</button><select id="week"></select><button id="next-week" type="button" aria-label="Следующая неделя">→</button></span>
      </label>
      <button id="reset" type="button">Сбросить</button>
    </section>
    <section class="summary" aria-live="polite"><h2 id="title"></h2><span id="count"></span></section>
    <div id="calendar" class="calendar-shell"><div class="calendar-grid"></div></div>
    <div id="empty" class="empty" hidden>Для выбранных параметров занятий нет.</div>
    <p class="practice-note">Периоды учебной и производственной практики из исходного снимка учитываются как недоступность группы.</p>
  </main>
  <script>
    const events={embedded};
    const weekCount={week_count},firstWeekStart=new Date("{start_text}T00:00:00Z");
    const entityType=document.getElementById("entity-type"),entity=document.getElementById("entity"),entityLabel=document.getElementById("entity-label"),week=document.getElementById("week"),calendar=document.querySelector(".calendar-grid"),empty=document.getElementById("empty"),title=document.getElementById("title"),count=document.getElementById("count"),previous=document.getElementById("previous-week"),next=document.getElementById("next-week");
    const collator=new Intl.Collator("ru");
    const unique=values=>[...new Set(values)].sort(collator.compare);
    const iso=value=>value.toISOString().slice(0,10);
    const formatDay=value=>new Intl.DateTimeFormat("ru-RU",{{weekday:"long",day:"numeric",month:"long",timeZone:"UTC"}}).format(value);
    const formatShort=value=>new Intl.DateTimeFormat("ru-RU",{{day:"numeric",month:"short",timeZone:"UTC"}}).format(value);
    function weekStart(number){{const value=new Date(firstWeekStart);value.setUTCDate(value.getUTCDate()+(number-1)*7);return value}}
    function populateWeeks(){{for(let number=1;number<=weekCount;number+=1){{const start=weekStart(number),end=new Date(start);end.setUTCDate(end.getUTCDate()+6);week.add(new Option(number+" · "+formatShort(start)+"–"+formatShort(end),String(number)))}}week.value="1"}}
    function entitiesForMode(){{return entityType.value==="group"?unique(events.flatMap(item=>item.groups)):unique(events.map(item=>item.teacher))}}
    function populateEntities(){{const prior=entity.value;entity.replaceChildren();for(const value of entitiesForMode())entity.add(new Option(value,value));if([...entity.options].some(option=>option.value===prior))entity.value=prior;entityLabel.firstChild.textContent=entityType.value==="group"?"Группа":"Преподаватель"}}
    function eventMatches(item){{return Number(item.week)===Number(week.value)&&(entityType.value==="group"?item.groups.includes(entity.value):item.teacher===entity.value)}}
    function card(item){{const article=document.createElement("article");article.className="lesson"+(item.format==="Дистанционно"?" remote":"");const pair=document.createElement("div");pair.className="pair";const pairLabel=document.createElement("span");pairLabel.textContent=item.pairLabel+" пара";const pairTime=document.createElement("span");pairTime.textContent=item.time;pair.append(pairLabel,pairTime);const subject=document.createElement("div");subject.className="subject";subject.textContent=item.subject;const resource=document.createElement("div");resource.className="meta";resource.textContent=entityType.value==="group"?item.teacher:item.groups.join(", ");const room=document.createElement("div");room.className="meta";room.textContent=item.room;const badges=document.createElement("div");badges.className="badges";for(const value of [item.format,item.groups.length>1?"Поток · "+item.groups.length+" группы":null].filter(Boolean)){{const badge=document.createElement("span");badge.className="badge";badge.textContent=value;badges.append(badge)}}article.append(pair,subject,resource,room,badges);return article}}
    function render(){{const selectedWeek=Number(week.value),items=events.filter(eventMatches),start=weekStart(selectedWeek);calendar.replaceChildren();for(let offset=0;offset<6;offset+=1){{const day=new Date(start);day.setUTCDate(day.getUTCDate()+offset);const column=document.createElement("section");column.className="calendar-day";const heading=document.createElement("div");heading.className="day-heading";const headingDay=document.createElement("strong");headingDay.textContent=formatDay(day);const headingDate=document.createElement("span");headingDate.textContent=iso(day);heading.append(headingDay,headingDate);const body=document.createElement("div");body.className="day-body";const dayItems=items.filter(item=>item.date===iso(day)).sort((a,b)=>(a.pairNumber??99)-(b.pairNumber??99)||collator.compare(a.subject,b.subject));if(dayItems.length)for(const item of dayItems)body.append(card(item));else{{const noLessons=document.createElement("div");noLessons.className="day-empty";noLessons.textContent="Занятий нет";body.append(noLessons)}}column.append(heading,body);calendar.append(column)}}title.textContent=(entityType.value==="group"?"Группа ":"Преподаватель ")+entity.value;count.textContent=items.length+" "+(items.length===1?"занятие":"занятий");empty.hidden=Boolean(entity.value);document.getElementById("calendar").hidden=!entity.value;previous.disabled=selectedWeek<=1;next.disabled=selectedWeek>=weekCount}}
    function shiftWeek(delta){{week.value=String(Math.max(1,Math.min(weekCount,Number(week.value)+delta)));render()}}
    entityType.addEventListener("change",()=>{{populateEntities();render()}});entity.addEventListener("change",render);week.addEventListener("change",render);previous.addEventListener("click",()=>shiftWeek(-1));next.addEventListener("click",()=>shiftWeek(1));document.getElementById("reset").addEventListener("click",()=>{{entityType.value="group";populateEntities();week.value="1";render();entity.focus()}});populateWeeks();populateEntities();render();
  </script>
</body>
</html>'''


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a private human-readable KTMU calendar HTML file."
    )
    parser.add_argument("schedule", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    schedule = json.loads(args.schedule.read_text(encoding="utf-8"))
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    events = build_display_events(schedule, snapshot)
    semester_start = date.fromisoformat(snapshot["data"]["config"]["semesterStart"])
    first_week_start = semester_start - timedelta(days=semester_start.weekday())
    selected_weeks = schedule.get("selectedWeeks") or []
    fallback_week = max((int(item["week"]) for item in events), default=1)
    week_count = max((int(item) for item in selected_weeks), default=fallback_week)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        render_schedule_html(
            events,
            week_count=week_count,
            semester_week_start=first_week_start,
        ),
        encoding="utf-8",
    )
    args.output.chmod(0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
