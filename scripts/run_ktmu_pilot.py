from __future__ import annotations

import argparse
import json
from pathlib import Path
from time import perf_counter

from rasp.imports.ktmu_public import (
    MAX_PUBLIC_SNAPSHOT_BYTES,
    build_ktmu_pilot_batch,
)
from rasp.solver import (
    SolverProblem,
    SolverOptions,
    SolverResult,
    find_assignment_conflicts,
    measure_schedule_quality,
    solve_schedule_batch,
    solver_result_payload,
)


def _selected_weeks(value: str) -> set[int]:
    try:
        result = {int(item.strip()) for item in value.split(",") if item.strip()}
    except ValueError as error:
        raise argparse.ArgumentTypeError("weeks must be comma-separated integers") from error
    if not result or any(item < 1 or item > 52 for item in result):
        raise argparse.ArgumentTypeError("weeks must be between 1 and 52")
    return result


def _schedule_export_payload(
    problem: SolverProblem,
    result: SolverResult,
    *,
    selected_weeks: set[int] | None,
) -> dict[str, object]:
    payload = solver_result_payload(result, problem)
    payload["selectedWeeks"] = sorted(selected_weeks) if selected_weeks else None
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run an anonymized local timetable pilot from an explicitly supplied "
            "public KTMU JSON snapshot. No network requests are performed."
        )
    )
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--weeks", type=_selected_weeks)
    parser.add_argument("--time-limit", type=int, default=300)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--schedule-output",
        type=Path,
        help=(
            "Write complete pseudonymized assignments after a successful solve. "
            "No source names are included."
        ),
    )
    args = parser.parse_args()

    try:
        with args.snapshot.open("rb") as source:
            raw_snapshot = source.read(MAX_PUBLIC_SNAPSHOT_BYTES + 1)
        if len(raw_snapshot) > MAX_PUBLIC_SNAPSHOT_BYTES:
            raise ValueError("snapshot exceeds the 10 MiB safety limit")
        snapshot = json.loads(raw_snapshot.decode("utf-8"))
        started = perf_counter()
        pilot = build_ktmu_pilot_batch(
            snapshot,
            selected_weeks=args.weeks,
        )
        prepared = perf_counter()
        problem, result = solve_schedule_batch(
            pilot.batch,
            SolverOptions(
                seed=0,
                time_limit_seconds=args.time_limit,
                search_workers=args.workers,
            ),
        )
        finished = perf_counter()
    except (OSError, ValueError, UnicodeDecodeError) as error:
        parser.exit(2, f"pilot input rejected: {error}\n")

    conflicts = find_assignment_conflicts(result.assignments)
    quality = measure_schedule_quality(result.assignments)
    report = {
        "source_load_count": pilot.source_load_count,
        "included_workload_count": pilot.included_workload_count,
        "included_event_count": pilot.included_event_count,
        "teacher_count": len(pilot.batch.teachers),
        "group_count": len(pilot.batch.groups),
        "room_count": len(pilot.batch.rooms),
        "selected_weeks": sorted(args.weeks) if args.weeks else None,
        "search_workers": args.workers,
        "readiness": problem.is_ready,
        "solver_status": result.status.value,
        "assignment_count": len(result.assignments),
        "completion_ratio": (
            len(result.assignments) / len(problem.demands)
            if problem.demands
            else 0.0
        ),
        "hard_conflict_count": len(conflicts),
        "group_gap_count": quality.group_gap_count,
        "teacher_gap_count": quality.teacher_gap_count,
        "total_gap_count": quality.total_gap_count,
        "diagnostic_codes": [item.code for item in result.diagnostics],
        "exclusions": {item.code: item.count for item in pilot.exclusions},
        "adapter_seconds": round(prepared - started, 3),
        "solver_seconds": round(finished - prepared, 3),
    }
    serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output is None:
        print(serialized, end="")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized, encoding="utf-8")
    passed = (
        problem.is_ready
        and result.status.value == "feasible"
        and len(result.assignments) == len(problem.demands)
        and not conflicts
    )
    if passed and args.schedule_output is not None:
        schedule_payload = _schedule_export_payload(
            problem,
            result,
            selected_weeks=args.weeks,
        )
        args.schedule_output.parent.mkdir(parents=True, exist_ok=True)
        args.schedule_output.write_text(
            json.dumps(schedule_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
