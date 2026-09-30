from __future__ import annotations

import unittest

from rasp.ktmu_time_import import (
    apply_schedule_patch,
    find_assignment_conflicts,
    find_day_format_conflicts,
    find_practice_conflicts,
    validate_import_package,
)


class KtmuTimeImportTests(unittest.TestCase):
    def test_apply_schedule_patch_matches_time_contract(self) -> None:
        schedule = {
            "instances": [{"instId": "old"}],
            "assignment": {"old": {"day": 0, "period": 0}},
            "locked": ["old"],
            "unplaced": [],
        }
        patch = {
            "instancesSet": {"new": {"instId": "ignored", "customWeeks": [2]}},
            "instancesRemove": ["old"],
            "assignmentSet": {"new": {"day": 1, "period": 2}},
            "assignmentRemove": ["old"],
            "lockedAdd": ["new"],
            "lockedRemove": ["old"],
            "unplacedAdd": [],
            "unplacedRemove": [],
        }

        result = apply_schedule_patch(schedule, patch)

        self.assertEqual(result["instances"], [{"instId": "new", "customWeeks": [2]}])
        self.assertEqual(result["assignment"], {"new": {"day": 1, "period": 2}})
        self.assertEqual(result["locked"], ["new"])

    def test_conflicts_follow_time_group_and_teacher_rules(self) -> None:
        instances = [
            {"instId": "a", "groupId": "g1", "teacherId": "t1", "customWeeks": [2]},
            {"instId": "b", "groupId": "g1", "teacherId": "t2", "customWeeks": [2]},
            {"instId": "c", "groupId": "g2", "teacherId": "t1", "customWeeks": [2]},
        ]
        assignment = {
            key: {"day": 0, "period": 0, "roomId": f"r-{key}"}
            for key in ("a", "b", "c")
        }

        conflicts = find_assignment_conflicts(instances, assignment)

        self.assertEqual({item["kind"] for item in conflicts}, {"group", "teacher"})

    def test_validate_package_rejects_non_atomic_shape(self) -> None:
        package = {
            "format": "ktmu-time-schedule-patch/v1",
            "storageKey": "schedule-data-v2",
            "patch": {"assignmentSet": {}, "instancesSet": []},
        }

        with self.assertRaisesRegex(ValueError, "instancesSet"):
            validate_import_package(package)

    def test_day_format_conflicts_follow_time_weekday_rule(self) -> None:
        instances = [
            {"instId": "remote", "groupId": "g1", "teacherId": "t1", "format": "remote", "customWeeks": [2]},
            {"instId": "room", "groupId": "g1", "teacherId": "t2", "format": "inperson", "customWeeks": [3]},
        ]
        assignment = {
            "remote": {"day": 1, "period": 0},
            "room": {"day": 1, "period": 2},
        }

        conflicts = find_day_format_conflicts(instances, assignment)

        self.assertEqual(conflicts, [{"kind": "group_day_format", "owner": "g1", "day": 1}])

    def test_practice_dates_block_group_lessons(self) -> None:
        conflicts = find_practice_conflicts(
            [{"instId": "lesson", "groupId": "g1", "customWeeks": [2]}],
            {"lesson": {"day": 1, "period": 0}},
            [{"id": "practice", "groupId": "g1", "dateStart": "2026-09-08", "dateEnd": "2026-09-10"}],
            semester_start="2026-09-01",
        )

        self.assertEqual(conflicts[0]["date"], "2026-09-08")


if __name__ == "__main__":
    unittest.main()
