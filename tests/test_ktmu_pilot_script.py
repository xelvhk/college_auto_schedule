from __future__ import annotations

import json
import unittest

from scripts.run_ktmu_pilot import _schedule_export_payload
from tests.test_ktmu_public_import import valid_snapshot

from rasp.imports.ktmu_public import build_ktmu_pilot_batch
from rasp.solver import SolverOptions, solve_schedule_batch


class KtmuPilotScriptTests(unittest.TestCase):
    def test_schedule_export_contains_only_pseudonymized_assignments(self) -> None:
        pilot = build_ktmu_pilot_batch(valid_snapshot(), selected_weeks={1})
        problem, result = solve_schedule_batch(
            pilot.batch,
            SolverOptions(time_limit_seconds=5),
        )

        payload = _schedule_export_payload(problem, result, selected_weeks={1})
        serialized = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["assignmentCount"], 1)
        self.assertEqual(payload["selectedWeeks"], [1])
        self.assertEqual(len(payload["assignments"]), 1)
        self.assertIn("roomShareable", payload["assignments"][0])
        self.assertIn("roomCapacity", payload["assignments"][0])
        self.assertIn("requiredRoomCapacity", payload["assignments"][0])
        self.assertNotIn("Исходное ФИО", serialized)
        self.assertNotIn("Исходная группа", serialized)
        self.assertNotIn("Исходная дисциплина", serialized)
        self.assertNotIn("Исходная аудитория", serialized)


if __name__ == "__main__":
    unittest.main()
