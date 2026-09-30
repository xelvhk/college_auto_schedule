from __future__ import annotations

from datetime import date
import unittest

from rasp.ktmu_human_html import build_display_events, render_schedule_html


class KtmuHumanHtmlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = {
            "data": {
                "groups": [
                    {"id": "g1", "name": "1-КДД-10"},
                    {"id": "g2", "name": "1-КДД-12"},
                ],
                "teachers": [{"id": "t1", "name": "Иванова И.И."}],
                "subjects": [{"id": "s1", "name": "Русский язык"}],
                "rooms": [{"id": "r1", "name": "105"}],
                "config": {
                    "semesterStart": "2026-09-01",
                    "periodTimes": ["08:30–10:00"],
                },
            }
        }

    @staticmethod
    def _code(prefix: str, source_id: str) -> str:
        from hashlib import sha256

        digest = sha256(source_id.encode()).hexdigest()[:12].upper()
        return f"{prefix}-{digest}"

    def test_builds_one_stream_event_with_all_real_group_names(self) -> None:
        schedule = {
            "assignments": [
                {
                    "demandCode": "event-1",
                    "lessonDate": "2026-09-02",
                    "slotCode": "P01-1",
                    "occupiedSlotCodes": ["P01-1", "P01-2"],
                    "groupCode": self._code("G", "g1"),
                    "groupCodes": [self._code("G", "g1"), self._code("G", "g2")],
                    "teacherCode": self._code("T", "t1"),
                    "disciplineCode": self._code("D", "s1"),
                    "roomCode": self._code("R", "r1"),
                    "isRemote": False,
                }
            ]
        }

        events = build_display_events(schedule, self.snapshot)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["groups"], ["1-КДД-10", "1-КДД-12"])
        self.assertEqual(events[0]["teacher"], "Иванова И.И.")
        self.assertEqual(events[0]["time"], "08:30–10:00")

    def test_html_has_resource_selector_and_week_calendar(self) -> None:
        events = [
            {
                "eventId": "event-1",
                "date": "2026-09-02",
                "week": 1,
                "weekday": "среда",
                "pairNumber": 1,
                "pairLabel": "1",
                "time": "08:30–10:00",
                "groups": ["1-КДД-10"],
                "teacher": "Иванова И.И.",
                "subject": "Русский <язык>",
                "room": "105",
                "format": "Очно",
            }
        ]

        html = render_schedule_html(
            events,
            week_count=16,
            semester_week_start=date(2026, 8, 31),
        )

        self.assertIn('id="entity-type"', html)
        self.assertIn('<option value="group">Группа</option>', html)
        self.assertIn('<option value="teacher">Преподаватель</option>', html)
        self.assertIn('id="entity"', html)
        self.assertIn('id="calendar"', html)
        self.assertIn('class="calendar-grid"', html)
        self.assertIn('id="previous-week"', html)
        self.assertIn('id="next-week"', html)
        self.assertIn("\\u003cязык>", html)


if __name__ == "__main__":
    unittest.main()
