from __future__ import annotations

import unittest
from copy import deepcopy

from rasp.imports.ktmu_public import (
    KtmuSnapshotValidationError,
    build_ktmu_pilot_batch,
)
from rasp.solver import (
    SolverOptions,
    SolverStatus,
    find_assignment_conflicts,
    solve_schedule_batch,
)


def valid_snapshot() -> dict[str, object]:
    return {
        "data": {
            "config": {
                "activeDays": [True, True, True, True, True, True, False],
                "holidays": [],
                "periodTimes": ["08:30–10:00"],
                "periodsPerDay": 1,
                "semesterStart": "2026-09-01",
                "semesterEnd": "2026-12-20",
            },
            "specialties": [{"id": "sp1", "name": "Исходная специальность"}],
            "groups": [
                {
                    "id": "g1",
                    "name": "Исходная группа",
                    "specialtyId": "sp1",
                    "curriculumSemester": 1,
                    "educationBase": "9",
                    "students": 20,
                    "subgroupCount": 1,
                    "admissionYear": 2026,
                    "programSemesters": 8,
                    "profile": "",
                }
            ],
            "teachers": [
                {
                    "id": "t1",
                    "name": "Исходное ФИО",
                    "employmentType": "staff",
                    "unavailable": [],
                    "preferredRoomIds": [],
                    "profile": "",
                }
            ],
            "departments": [],
            "subjects": [
                {
                    "id": "s1",
                    "name": "Исходная дисциплина",
                    "requiredRoomTypeId": "rt1",
                    "requiresArtRoom": False,
                    "requiresComputerRoom": False,
                }
            ],
            "lessonTypes": [{"id": "lt1", "name": "лекция"}],
            "rooms": [
                {
                    "id": "r1",
                    "name": "Исходная аудитория",
                    "capacity": 30,
                    "typeId": "rt1",
                    "sizeId": "size1",
                    "equipment": "",
                    "hasComputers": False,
                    "hasProjector": False,
                    "isArtRoom": False,
                    "isExternal": False,
                }
            ],
            "loads": [
                {
                    "id": "l1",
                    "groupId": "g1",
                    "teacherId": "t1",
                    "subjectId": "s1",
                    "typeId": "lt1",
                    "subgroup": 0,
                    "roomType": "rt1",
                    "weeklyPairs": {"1": 1, "2": 1},
                    "customWeeks": [],
                    "graphLocked": False,
                    "graphMode": "manual",
                    "mandatoryRemoteAssemblies": 0,
                    "pairsPerWeek": 0,
                    "remotePercent": 0,
                    "remoteSubgroupLoadIds": [],
                    "streamGroupIds": [],
                    "twoRooms": False,
                    "weekPattern": "perWeek",
                }
            ],
            "practices": [],
        }
    }


class KtmuPublicImportTests(unittest.TestCase):
    def test_builds_anonymized_batch_with_exact_weekly_counts(self) -> None:
        result = build_ktmu_pilot_batch(valid_snapshot())

        self.assertEqual(result.source_load_count, 1)
        self.assertEqual(result.included_workload_count, 1)
        self.assertEqual(result.included_event_count, 2)
        workload = result.batch.workloads[0]
        self.assertEqual(
            [item.model_dump() for item in workload.weekly_event_counts],
            [
                {"teaching_week_number": 1, "event_count": 1},
                {"teaching_week_number": 2, "event_count": 1},
            ],
        )
        serialized = result.batch.model_dump_json()
        for source_value in (
            "Исходное ФИО",
            "Исходная группа",
            "Исходная дисциплина",
            "Исходная аудитория",
            '"teacher_code":"T-T1"',
            '"group_code":"G-G1"',
            '"room_code":"R-R1"',
        ):
            self.assertNotIn(source_value, serialized)

    def test_rejects_dangling_reference_without_echoing_source_data(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["loads"][0]["groupId"] = "missing"

        with self.assertRaises(KtmuSnapshotValidationError) as raised:
            build_ktmu_pilot_batch(snapshot)

        self.assertEqual(raised.exception.issues[0].code, "unknown_group")
        self.assertNotIn("Исходное", str(raised.exception))

    def test_rejects_group_with_unknown_specialty(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["groups"][0]["specialtyId"] = "missing"

        with self.assertRaises(KtmuSnapshotValidationError) as raised:
            build_ktmu_pilot_batch(snapshot)

        self.assertEqual(raised.exception.issues[0].code, "unknown_specialty")

    def test_rejects_unknown_load_property_fail_closed(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["loads"][0]["newConstraint"] = True

        with self.assertRaises(KtmuSnapshotValidationError) as raised:
            build_ktmu_pilot_batch(snapshot)

        self.assertEqual(raised.exception.issues[0].code, "unknown_load_property")

    def test_imports_fully_remote_load_without_physical_room_requirement(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["loads"][0]["format"] = "remote"
        snapshot["data"]["loads"][0]["remotePercent"] = 100

        result = build_ktmu_pilot_batch(snapshot)

        self.assertEqual(result.included_workload_count, 1)
        self.assertTrue(result.batch.workloads[0].is_remote)
        self.assertIsNone(result.batch.workloads[0].room_type)
        self.assertIsNone(result.batch.workloads[0].room_capacity)

        problem, schedule = solve_schedule_batch(
            result.batch,
            SolverOptions(seed=7, time_limit_seconds=10),
        )

        self.assertTrue(problem.is_ready)
        self.assertEqual(schedule.status, SolverStatus.FEASIBLE)
        self.assertTrue(all(item.is_remote for item in schedule.assignments))
        self.assertEqual(find_assignment_conflicts(schedule.assignments), ())

    def test_splits_fractional_pair_load_without_losing_hours(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["loads"][0]["weeklyPairs"] = {"1": 1.5, "2": 0.5}

        result = build_ktmu_pilot_batch(snapshot)

        self.assertEqual(result.included_workload_count, 2)
        self.assertEqual(result.included_event_count, 3)
        self.assertEqual(
            sorted(
                (
                    item.event_duration_hours,
                    item.total_academic_hours,
                    sum(
                        count.event_count
                        for count in item.weekly_event_counts
                    ),
                )
                for item in result.batch.workloads
            ),
            [(1, 2, 2), (2, 2, 1)],
        )

    def test_subgroup_capacity_and_explicit_room_type_are_authoritative(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["groups"][0]["subgroupCount"] = 2
        snapshot["data"]["loads"][0]["subgroup"] = 1
        snapshot["data"]["subjects"][0]["requiresArtRoom"] = True

        result = build_ktmu_pilot_batch(snapshot)

        workload = result.batch.workloads[0]
        self.assertEqual(workload.room_capacity, 10)
        self.assertEqual(workload.required_equipment_codes, ())

    def test_sports_hall_is_marked_as_capacity_shared(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["rooms"][0]["name"] = "Спортивный зал"

        result = build_ktmu_pilot_batch(snapshot)

        self.assertIn("EQ-SHAREABLE", result.batch.rooms[0].equipment_codes)

    def test_symmetric_stream_rows_become_one_multi_group_workload(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["rooms"][0]["capacity"] = 60
        second_group = deepcopy(snapshot["data"]["groups"][0])
        second_group.update({"id": "g2", "name": "Вторая исходная группа"})
        snapshot["data"]["groups"].append(second_group)
        first_load = snapshot["data"]["loads"][0]
        first_load.update(
            {
                "streamId": "stream-1",
                "streamGroupIds": ["g2"],
                "weeklyPairs": {"1": 1},
            }
        )
        second_load = deepcopy(first_load)
        second_load.update(
            {
                "id": "l2",
                "groupId": "g2",
                "streamGroupIds": ["g1"],
            }
        )
        snapshot["data"]["loads"].append(second_load)

        result = build_ktmu_pilot_batch(snapshot, selected_weeks={1})

        self.assertEqual(result.included_workload_count, 1)
        self.assertEqual(result.included_event_count, 1)
        workload = result.batch.workloads[0]
        self.assertEqual(len(workload.participant_group_codes), 2)
        self.assertIn(workload.group_code, workload.participant_group_codes)
        self.assertEqual(workload.room_capacity, 40)

        problem, schedule = solve_schedule_batch(
            result.batch,
            SolverOptions(seed=7, time_limit_seconds=10),
        )

        self.assertEqual(schedule.status, SolverStatus.FEASIBLE)
        self.assertEqual(len(schedule.assignments), 1)
        self.assertEqual(
            set(schedule.assignments[0].participant_group_codes),
            set(workload.participant_group_codes),
        )

    def test_linked_remote_rows_become_one_roomless_stream(self) -> None:
        snapshot = valid_snapshot()
        second_group = deepcopy(snapshot["data"]["groups"][0])
        second_group.update({"id": "g2", "name": "Вторая исходная группа"})
        snapshot["data"]["groups"].append(second_group)
        first_load = snapshot["data"]["loads"][0]
        first_load.update(
            {
                "format": "remote",
                "remotePercent": 100,
                "remoteSubgroupLoadIds": ["l2"],
                "weeklyPairs": {"1": 1},
            }
        )
        second_load = deepcopy(first_load)
        second_load.update(
            {
                "id": "l2",
                "groupId": "g2",
                "remoteSubgroupLoadIds": ["l1"],
            }
        )
        snapshot["data"]["loads"].append(second_load)

        result = build_ktmu_pilot_batch(snapshot, selected_weeks={1})

        self.assertEqual(result.included_workload_count, 1)
        workload = result.batch.workloads[0]
        self.assertTrue(workload.is_remote)
        self.assertEqual(len(workload.participant_group_codes), 2)
        self.assertEqual(workload.room_capacity, None)

    def test_contradictory_stream_is_excluded_as_one_component(self) -> None:
        snapshot = valid_snapshot()
        second_group = deepcopy(snapshot["data"]["groups"][0])
        second_group.update({"id": "g2", "name": "Вторая исходная группа"})
        snapshot["data"]["groups"].append(second_group)
        second_teacher = deepcopy(snapshot["data"]["teachers"][0])
        second_teacher.update({"id": "t2", "name": "Второе исходное ФИО"})
        snapshot["data"]["teachers"].append(second_teacher)
        first_load = snapshot["data"]["loads"][0]
        first_load.update(
            {
                "streamId": "stream-1",
                "streamGroupIds": ["g2"],
                "weeklyPairs": {"1": 1},
            }
        )
        second_load = deepcopy(first_load)
        second_load.update(
            {
                "id": "l2",
                "groupId": "g2",
                "teacherId": "t2",
                "streamGroupIds": ["g1"],
            }
        )
        snapshot["data"]["loads"].append(second_load)

        result = build_ktmu_pilot_batch(snapshot, selected_weeks={1})

        self.assertEqual(result.included_workload_count, 0)
        self.assertEqual(
            {item.code: item.count for item in result.exclusions},
            {"stream_attribute_mismatch": 2},
        )

    def test_ambiguous_link_types_have_distinct_exclusion_codes(self) -> None:
        cases = (
            ("coScheduleId", "linked-load", "co_schedule_semantics"),
            ("pairing", {"mode": "paired"}, "pairing_semantics"),
            ("twoRooms", True, "two_room_semantics"),
        )
        for field, value, expected_code in cases:
            with self.subTest(field=field):
                snapshot = valid_snapshot()
                snapshot["data"]["loads"][0][field] = value

                result = build_ktmu_pilot_batch(snapshot, selected_weeks={1})

                self.assertEqual(result.included_workload_count, 0)
                self.assertEqual(
                    {item.code: item.count for item in result.exclusions},
                    {expected_code: 1},
                )

    def test_load_without_suitable_room_is_excluded_before_readiness(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["rooms"][0]["capacity"] = 5

        result = build_ktmu_pilot_batch(snapshot)

        self.assertEqual(result.included_workload_count, 0)
        self.assertEqual(
            {item.code: item.count for item in result.exclusions},
            {"no_suitable_room": 1},
        )

    def test_load_without_capacity_in_its_exact_week_is_excluded(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["teachers"][0]["unavailable"] = [
            f"{day}_0" for day in range(6)
        ]

        result = build_ktmu_pilot_batch(snapshot)

        self.assertEqual(result.included_workload_count, 0)
        self.assertEqual(
            {item.code: item.count for item in result.exclusions},
            {"no_week_capacity": 1},
        )

    def test_unavailability_for_trailing_empty_period_is_ignored(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["config"]["periodTimes"] = ["08:30–10:00", ""]
        snapshot["data"]["config"]["periodsPerDay"] = 2
        snapshot["data"]["teachers"][0]["unavailable"] = ["0_1"]

        result = build_ktmu_pilot_batch(snapshot, selected_weeks={1})

        self.assertEqual(result.included_event_count, 1)

    def test_aggregate_teacher_capacity_excludes_only_overflowing_load(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["teachers"][0]["unavailable"] = [
            f"{day}_0" for day in range(5)
        ]
        snapshot["data"]["loads"][0]["weeklyPairs"] = {"1": 1}
        second_load = deepcopy(snapshot["data"]["loads"][0])
        second_load["id"] = "l2"
        snapshot["data"]["loads"].append(second_load)

        result = build_ktmu_pilot_batch(snapshot, selected_weeks={1})

        self.assertEqual(result.included_workload_count, 1)
        self.assertEqual(result.included_event_count, 1)
        self.assertEqual(
            {item.code: item.count for item in result.exclusions},
            {"aggregate_resource_week_capacity": 1},
        )


    def test_group_practice_becomes_full_day_unavailability(self) -> None:
        snapshot = valid_snapshot()
        snapshot["data"]["practices"] = [
            {
                "id": "practice1",
                "groupId": "g1",
                "dateStart": "2026-09-03",
                "dateEnd": "2026-09-04",
                "kind": "учебная",
                "name": "Исходная практика",
                "note": "",
                "roomBookings": [],
                "roomId": "",
                "teacherId": "",
            }
        ]

        result = build_ktmu_pilot_batch(snapshot)

        group_blocks = [
            item
            for item in result.batch.resource_unavailability
            if item.resource_type.value == "group"
        ]
        self.assertEqual(len(group_blocks), 1)
        self.assertEqual(group_blocks[0].starts_on.isoformat(), "2026-09-03")
        self.assertEqual(group_blocks[0].ends_on.isoformat(), "2026-09-04")
        self.assertIsNone(group_blocks[0].starts_at)

    def test_anonymized_snapshot_generates_conflict_free_schedule(self) -> None:
        snapshot = deepcopy(valid_snapshot())
        result = build_ktmu_pilot_batch(snapshot)

        problem, schedule = solve_schedule_batch(
            result.batch,
            SolverOptions(seed=7, time_limit_seconds=10),
        )

        self.assertTrue(problem.is_ready)
        self.assertEqual(schedule.status, SolverStatus.FEASIBLE)
        self.assertEqual(len(schedule.assignments), 2)
        self.assertEqual(find_assignment_conflicts(schedule.assignments), ())


if __name__ == "__main__":
    unittest.main()
