from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path

from rasp.ktmu_human_html import build_display_events, render_schedule_html


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a private human-readable KTMU schedule calendar."
    )
    parser.add_argument("schedule", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    schedule = json.loads(args.schedule.read_text(encoding="utf-8"))
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    if schedule.get("status") != "feasible":
        parser.error("schedule must have feasible status")
    events = build_display_events(schedule, snapshot)
    selected_weeks = schedule.get("selectedWeeks") or []
    semester_start = date.fromisoformat(snapshot["data"]["config"]["semesterStart"])
    first_week_start = semester_start - timedelta(days=semester_start.weekday())
    html = render_schedule_html(
        events,
        week_count=max(selected_weeks) if selected_weeks else 1,
        semester_week_start=first_week_start,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(html, encoding="utf-8")
    args.output.chmod(0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
