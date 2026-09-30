from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping


PACKAGE_FORMAT = "ktmu-time-schedule-patch/v1"
PATCH_LIST_FIELDS = (
    "assignmentRemove",
    "instancesRemove",
    "lockedAdd",
    "lockedRemove",
    "unplacedAdd",
    "unplacedRemove",
)


def _json_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def schedule_fingerprint(schedule: Mapping[str, Any]) -> str:
    return _json_hash(schedule)


def _stable_code(prefix: str, source_id: str) -> str:
    digest = hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}".upper()


def _inverse_codes(rows: Iterable[Mapping[str, Any]], prefix: str) -> dict[str, str]:
    return {_stable_code(prefix, str(row["id"])): str(row["id"]) for row in rows}


def _instance_weeks(instance: Mapping[str, Any], total_weeks: int = 40) -> list[int]:
    pattern = str(instance.get("weekPattern") or "all")
    if pattern == "custom":
        return sorted({int(week) for week in instance.get("customWeeks") or []})
    weeks = range(1, total_weeks + 1)
    if pattern == "odd":
        return [week for week in weeks if week % 2]
    if pattern == "even":
        return [week for week in weeks if not week % 2]
    return list(weeks)


def _participants(instance: Mapping[str, Any]) -> dict[str, set[int]]:
    result: dict[str, set[int]] = defaultdict(set)
    explicit = instance.get("streamParticipants") or []
    if explicit:
        for part in explicit:
            group_id = str(part.get("groupId") or "")
            if group_id:
                result[group_id].add(int(part.get("subgroup") or 0))
        return dict(result)
    group_id = str(instance.get("groupId") or "")
    subgroup = int(instance.get("subgroup") or 0)
    if group_id:
        result[group_id].add(subgroup)
    for stream_group_id in instance.get("streamGroupIds") or []:
        if stream_group_id:
            result[str(stream_group_id)].add(subgroup)
    return dict(result)


def _subgroups_conflict(left: set[int], right: set[int]) -> bool:
    return not (left and right and 0 not in left and 0 not in right and left.isdisjoint(right))


def find_assignment_conflicts(
    instances: Iterable[Mapping[str, Any]],
    assignment: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, str | int]]:
    """Mirror the atomic patch overlap checks used by the `time` backend."""
    by_id = {str(item.get("instId") or ""): item for item in instances if item.get("instId")}
    buckets: dict[tuple[int, int], list[str]] = defaultdict(list)
    for instance_id, placement in assignment.items():
        if instance_id in by_id and isinstance(placement, Mapping):
            buckets[(int(placement.get("day", -1)), int(placement.get("period", -1)))].append(instance_id)
    output: list[dict[str, str | int]] = []
    for (day, period), ids in buckets.items():
        for index, left_id in enumerate(ids):
            left = by_id[left_id]
            left_weeks = set(_instance_weeks(left))
            left_groups = _participants(left)
            for right_id in ids[index + 1 :]:
                right = by_id[right_id]
                weeks = sorted(left_weeks.intersection(_instance_weeks(right)))
                if not weeks:
                    continue
                right_groups = _participants(right)
                common_groups = set(left_groups).intersection(right_groups)
                group_id = next(
                    (gid for gid in sorted(common_groups) if _subgroups_conflict(left_groups[gid], right_groups[gid])),
                    "",
                )
                if group_id:
                    output.append({"kind": "group", "left": left_id, "right": right_id, "owner": group_id, "week": weeks[0], "day": day, "period": period})
                    continue
                teacher_id = str(left.get("teacherId") or "")
                explicit = any(
                    bool((assignment[item_id] or {}).get(flag))
                    for item_id in (left_id, right_id)
                    for flag in ("manualTeacherMultiRoom", "manualSameSubjectTeacherSameRoom", "manualMultiGroupRoom")
                )
                if (
                    teacher_id
                    and teacher_id == str(right.get("teacherId") or "")
                    and not left.get("isVacancyTeacher")
                    and not right.get("isVacancyTeacher")
                    and not explicit
                ):
                    output.append({"kind": "teacher", "left": left_id, "right": right_id, "owner": teacher_id, "week": weeks[0], "day": day, "period": period})
    return output


def find_day_format_conflicts(
    instances: Iterable[Mapping[str, Any]],
    assignment: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, str | int]]:
    """Find the weekday-wide remote/in-person mixtures forbidden by `time`."""
    by_id = {str(item.get("instId") or ""): item for item in instances if item.get("instId")}
    formats: dict[tuple[str, str, int], set[str]] = defaultdict(set)
    for instance_id, placement in assignment.items():
        instance = by_id.get(instance_id)
        if not instance or not isinstance(placement, Mapping):
            continue
        lesson_format = str(instance.get("format") or "inperson")
        day = int(placement.get("day", -1))
        for group_id in _participants(instance):
            formats[("group_day_format", group_id, day)].add(lesson_format)
        teacher_id = str(instance.get("teacherId") or "")
        if teacher_id and not instance.get("isVacancyTeacher"):
            formats[("teacher_day_format", teacher_id, day)].add(lesson_format)
    return [
        {"kind": kind, "owner": owner, "day": day}
        for (kind, owner, day), values in sorted(formats.items())
        if len(values) > 1
    ]


def find_practice_conflicts(
    instances: Iterable[Mapping[str, Any]],
    assignment: Mapping[str, Mapping[str, Any]],
    practices: Iterable[Mapping[str, Any]],
    *,
    semester_start: str,
) -> list[dict[str, str | int]]:
    start = date.fromisoformat(semester_start)
    first_monday = start - timedelta(days=start.weekday())
    blocked: dict[str, list[tuple[date, date, str]]] = defaultdict(list)
    for practice in practices:
        group_id = str(practice.get("groupId") or "")
        if not group_id or not practice.get("dateStart") or not practice.get("dateEnd"):
            continue
        blocked[group_id].append(
            (
                date.fromisoformat(str(practice["dateStart"])),
                date.fromisoformat(str(practice["dateEnd"])),
                str(practice.get("id") or ""),
            )
        )
    by_id = {str(item.get("instId") or ""): item for item in instances if item.get("instId")}
    conflicts: list[dict[str, str | int]] = []
    for instance_id, placement in assignment.items():
        instance = by_id.get(instance_id)
        if not instance:
            continue
        day = int(placement.get("day", -1))
        for week in _instance_weeks(instance):
            lesson_date = first_monday + timedelta(days=(week - 1) * 7 + day)
            for group_id in _participants(instance):
                for blocked_start, blocked_end, practice_id in blocked.get(group_id, []):
                    if blocked_start <= lesson_date <= blocked_end:
                        conflicts.append(
                            {
                                "kind": "practice",
                                "instanceId": instance_id,
                                "owner": group_id,
                                "practiceId": practice_id,
                                "date": lesson_date.isoformat(),
                            }
                        )
    return conflicts


def apply_schedule_patch(schedule: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Apply the same set/remove semantics as `_apply_schedule_patch_py` in `time`."""
    result = copy.deepcopy(dict(schedule))
    removed = {str(value) for value in patch.get("instancesRemove") or []}
    instances = [copy.deepcopy(item) for item in result.get("instances") or [] if str(item.get("instId") or "") not in removed]
    by_id = {str(item.get("instId")): item for item in instances if item.get("instId")}
    order = list(by_id)
    for instance_id, value in (patch.get("instancesSet") or {}).items():
        instance_id = str(instance_id)
        if instance_id not in by_id:
            order.append(instance_id)
        row = copy.deepcopy(value)
        row["instId"] = instance_id
        by_id[instance_id] = row
    result["instances"] = [by_id[instance_id] for instance_id in order if instance_id in by_id]
    valid_ids = set(by_id)
    assignments = copy.deepcopy(result.get("assignment") or {})
    for instance_id, value in (patch.get("assignmentSet") or {}).items():
        if isinstance(value, Mapping):
            assignments[str(instance_id)] = copy.deepcopy(value)
    for instance_id in patch.get("assignmentRemove") or []:
        assignments.pop(str(instance_id), None)
    result["assignment"] = {key: value for key, value in assignments.items() if key in valid_ids}

    def merge_ids(existing: Iterable[Any], add: Iterable[Any], remove: Iterable[Any]) -> list[str]:
        remove_set = {str(value) for value in remove}
        output = [str(value) for value in existing if str(value) in valid_ids and str(value) not in remove_set]
        for value in add:
            value = str(value)
            if value in valid_ids and value not in output:
                output.append(value)
        return output

    result["locked"] = merge_ids(result.get("locked") or [], patch.get("lockedAdd") or [], patch.get("lockedRemove") or [])
    unplaced = merge_ids(result.get("unplaced") or [], patch.get("unplacedAdd") or [], patch.get("unplacedRemove") or [])
    result["unplaced"] = [instance_id for instance_id in unplaced if instance_id not in result["assignment"]]
    if isinstance(patch.get("stats"), Mapping):
        result["stats"] = copy.deepcopy(patch["stats"])
    return result


def validate_import_package(package: Mapping[str, Any]) -> None:
    if package.get("format") != PACKAGE_FORMAT:
        raise ValueError(f"format must be {PACKAGE_FORMAT}")
    if package.get("storageKey") != "schedule-data-v2":
        raise ValueError("storageKey must be schedule-data-v2")
    patch = package.get("patch")
    if not isinstance(patch, Mapping):
        raise ValueError("patch must be an object")
    for field in ("assignmentSet", "instancesSet"):
        if not isinstance(patch.get(field), Mapping):
            raise ValueError(f"patch.{field} must be an object")
    for field in PATCH_LIST_FIELDS:
        if not isinstance(patch.get(field), list):
            raise ValueError(f"patch.{field} must be an array")


def _select_base_instance(
    candidates: Iterable[Mapping[str, Any]],
    *,
    week: int,
    lesson_format: str,
    half_pair: bool,
    used: set[tuple[str, int]],
) -> Mapping[str, Any] | None:
    return next(
        (
            item
            for item in candidates
            if week in _instance_weeks(item)
            and str(item.get("format") or "inperson") == lesson_format
            and bool(item.get("halfPair")) == half_pair
            and (str(item.get("instId")), week) not in used
        ),
        None,
    )


def build_import_package(
    internal_schedule: Mapping[str, Any],
    public_payload: Mapping[str, Any],
    skeleton_payload: Mapping[str, Any],
) -> dict[str, Any]:
    data = public_payload.get("data") or {}
    official = data.get("schedule") or {}
    skeleton = skeleton_payload.get("result") or skeleton_payload
    base_instances = [copy.deepcopy(item) for item in skeleton.get("instances") or []]
    by_load: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for instance in base_instances:
        by_load[str(instance.get("loadId") or "")].append(instance)
    load_ids = _inverse_codes(data.get("loads") or [], "L")
    group_ids = _inverse_codes(data.get("groups") or [], "G")
    teacher_ids = _inverse_codes(data.get("teachers") or [], "T")
    subject_ids = _inverse_codes(data.get("subjects") or [], "D")
    room_ids = _inverse_codes(data.get("rooms") or [], "R")

    semester_start = date.fromisoformat(str(data.get("config", {}).get("semesterStart") or "2026-09-01"))
    first_monday = semester_start - timedelta(days=semester_start.weekday())
    used: set[tuple[str, int]] = set()
    mapped_children: list[dict[str, Any]] = []
    mapped_assignment: dict[str, dict[str, Any]] = {}
    unmatched: list[dict[str, Any]] = []
    mapped_by = defaultdict(int)
    for lesson in internal_schedule.get("assignments") or []:
        lesson_date = date.fromisoformat(str(lesson["lessonDate"]))
        week = (lesson_date - first_monday).days // 7 + 1
        if not 2 <= week <= 16:
            continue
        workload_code = re.sub(r"-(?:P|H)$", "", str(lesson.get("workloadRowCode") or ""))
        load_id = load_ids.get(workload_code)
        lesson_format = "remote" if lesson.get("isRemote") else "inperson"
        half_pair = len(lesson.get("occupiedSlotCodes") or []) == 1
        base = _select_base_instance(by_load.get(load_id or "", []), week=week, lesson_format=lesson_format, half_pair=half_pair, used=used)
        method = "load"
        if base is None:
            wanted_groups = sorted(
                group_ids[code]
                for code in (lesson.get("groupCodes") or [lesson.get("groupCode")])
                if code in group_ids
            )
            wanted_teacher = teacher_ids.get(str(lesson.get("teacherCode") or ""))
            wanted_subject = subject_ids.get(str(lesson.get("disciplineCode") or ""))
            signature_candidates = (
                item
                for item in base_instances
                if sorted(_participants(item)) == wanted_groups
                and str(item.get("teacherId") or "") == wanted_teacher
                and str(item.get("subjectId") or "") == wanted_subject
            )
            base = _select_base_instance(signature_candidates, week=week, lesson_format=lesson_format, half_pair=half_pair, used=used)
            method = "signature"
        room_id = None if lesson_format == "remote" else room_ids.get(str(lesson.get("roomCode") or ""))
        if base is None or (lesson_format == "inperson" and not room_id):
            unmatched.append({"demandCode": lesson.get("demandCode"), "week": week, "loadId": load_id})
            continue
        base_id = str(base["instId"])
        used.add((base_id, week))
        suffix = hashlib.sha1(str(lesson.get("demandCode") or "").encode("utf-8")).hexdigest()[:8]
        instance_id = f"{base_id}__RASP_W{week:02d}_{suffix}"
        child = copy.deepcopy(base)
        child.update({
            "instId": instance_id,
            "weekPattern": "custom",
            "customWeeks": [week],
            "manualSplit": True,
            "userManualSplit": True,
            "splitFromInstId": base_id,
        })
        slot_match = re.fullmatch(r"P(\d+)-([12])", str(lesson.get("slotCode") or ""))
        if not slot_match:
            raise ValueError(f"unsupported slotCode: {lesson.get('slotCode')}")
        mapped_children.append(child)
        mapped_assignment[instance_id] = {
            "day": lesson_date.weekday(),
            "period": int(slot_match.group(1)) - 1,
            "roomId": room_id,
            "extraRoomId": None,
            "half": int(slot_match.group(2)) - 1 if half_pair else None,
        }
        mapped_by[method] += 1

    # Week 1 already exists in the running project.  Keep those rows untouched:
    # re-inserting them would turn accepted manual multi-group placements into
    # "touched" rows and make the backend re-check historical exceptions.
    official_ids = {str(item.get("instId") or "") for item in official.get("instances") or []}
    official_week_one_placed = sum(
        1
        for item in official.get("instances") or []
        if 1 in _instance_weeks(item) and str(item.get("instId") or "") in (official.get("assignment") or {})
    )
    desired_instances: list[dict[str, Any]] = []
    desired_assignment: dict[str, dict[str, Any]] = {}
    desired_unplaced: list[str] = []
    desired_locked: list[str] = []
    desired_instances.extend(mapped_children)
    desired_assignment.update(mapped_assignment)
    desired_locked.extend(mapped_assignment)
    for instance in base_instances:
        instance_id = str(instance["instId"])
        remaining = [week for week in _instance_weeks(instance) if 2 <= week <= 16 and (instance_id, week) not in used]
        if not remaining:
            continue
        row = copy.deepcopy(instance)
        if instance_id in official_ids:
            instance_id = f"{instance_id}__RASP_W02_16_BASE"
            row.update({
                "instId": instance_id,
                "manualSplit": True,
                "userManualSplit": True,
                "splitFromInstId": str(instance["instId"]),
            })
        row["weekPattern"] = "custom"
        row["customWeeks"] = remaining
        desired_instances.append(row)
        desired_unplaced.append(instance_id)

    conflicts = find_assignment_conflicts(desired_instances, desired_assignment)
    format_conflicts = find_day_format_conflicts(desired_instances, desired_assignment)
    practice_conflicts = find_practice_conflicts(
        desired_instances,
        desired_assignment,
        data.get("practices") or [],
        semester_start=str(semester_start),
    )
    patch = {
        "assignmentSet": desired_assignment,
        "assignmentRemove": [],
        "instancesSet": {str(item["instId"]): item for item in desired_instances},
        "instancesRemove": [],
        "lockedAdd": desired_locked,
        "lockedRemove": [],
        "unplacedAdd": desired_unplaced,
        "unplacedRemove": [],
    }
    package = {
        "format": PACKAGE_FORMAT,
        "storageKey": "schedule-data-v2",
        "source": {
            "publicScheduleSha256": schedule_fingerprint(official),
            "semesterStart": str(semester_start),
            "officialWeeks": [1],
            "generatedWeeks": list(range(2, 17)),
        },
        "status": (
            "ready"
            if not conflicts and not format_conflicts and not practice_conflicts
            else "needs_review"
        ),
        "summary": {
            "officialWeekOnePlaced": official_week_one_placed,
            "generatedMapped": len(mapped_assignment),
            "mappedByLoad": mapped_by["load"],
            "mappedBySignature": mapped_by["signature"],
            "generatedUnmatched": len(unmatched),
            "remainingUnplacedBlocks": len(desired_unplaced),
            "timeOverlapConflicts": len(conflicts),
            "timeDayFormatConflicts": len(format_conflicts),
            "practiceConflicts": len(practice_conflicts),
        },
        "diagnostics": {
            "unmatched": unmatched,
            "conflicts": conflicts[:200],
            "dayFormatConflicts": format_conflicts[:500],
            "practiceConflicts": practice_conflicts[:200],
        },
        "patch": patch,
    }
    validate_import_package(package)
    return package


def _request_json(url: str, *, method: str = "GET", body: Any = None, timeout: float = 60.0) -> Any:
    headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
    cookie = os.environ.get("TIME_IMPORT_COOKIE", "").strip()
    authorization = os.environ.get("TIME_IMPORT_AUTHORIZATION", "").strip()
    if cookie:
        headers["Cookie"] = cookie
    if authorization:
        headers["Authorization"] = authorization
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {error.code}: {detail[:500]}") from error


def dry_run_package(package: Mapping[str, Any], project: Mapping[str, Any]) -> dict[str, Any]:
    validate_import_package(package)
    schedule = project.get("schedule") or {}
    expected = str((package.get("source") or {}).get("publicScheduleSha256") or "")
    actual = schedule_fingerprint(schedule)
    if expected and expected != actual:
        raise ValueError("server schedule differs from the source snapshot; rebuild the package")
    result = apply_schedule_patch(schedule, package["patch"])
    added_assignment_ids = set((package.get("patch") or {}).get("assignmentSet") or {})
    conflicts = [
        item
        for item in find_assignment_conflicts(result.get("instances") or [], result.get("assignment") or {})
        if item["left"] in added_assignment_ids or item["right"] in added_assignment_ids
    ]
    return {
        "instances": len(result.get("instances") or []),
        "assignments": len(result.get("assignment") or {}),
        "unplaced": len(result.get("unplaced") or []),
        "overlapConflicts": len(conflicts),
    }


def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_private_json(path: str | Path, value: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    target.chmod(0o600)


def _build_command(args: argparse.Namespace) -> int:
    package = build_import_package(_read_json(args.schedule), _read_json(args.snapshot), _read_json(args.skeleton))
    _write_private_json(args.output, package)
    print(json.dumps(package["summary"], ensure_ascii=False))
    return 0 if package["status"] == "ready" else 2


def _import_command(args: argparse.Namespace) -> int:
    package = _read_json(args.package)
    validate_import_package(package)
    if not args.base_url:
        print(json.dumps({"status": package.get("status"), **(package.get("summary") or {})}, ensure_ascii=False))
        return 0 if package.get("status") == "ready" else 2
    key = urllib.parse.quote(str(package["storageKey"]), safe="")
    base_url = args.base_url.rstrip("/")
    response = _request_json(f"{base_url}/api/storage/{key}?editor=1", timeout=args.timeout)
    project = response.get("value") if isinstance(response, Mapping) else None
    if isinstance(project, str):
        project = json.loads(project)
    if not isinstance(project, Mapping):
        raise RuntimeError("time returned no editable project")
    report = dry_run_package(package, project)
    if package.get("status") != "ready" or report["overlapConflicts"]:
        print(json.dumps({"applied": False, "reason": "package needs review", **report}, ensure_ascii=False))
        return 2
    if not args.apply:
        print(json.dumps({"applied": False, "dryRun": True, **report}, ensure_ascii=False))
        return 0
    payload = {"patch": package["patch"], "meta": {"by": "rasp import", "requestId": f"rasp-{_json_hash(package['patch'])[:20]}"}}
    result = _request_json(f"{base_url}/api/storage-schedule-patch/{key}", method="POST", body=payload, timeout=args.timeout)
    print(json.dumps({"applied": bool(result.get("ok")), "token": result.get("token"), **report}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build and safely import a schedule patch into the KTMU time project")
    subparsers = parser.add_subparsers(dest="command", required=True)
    build = subparsers.add_parser("build", help="Build a hybrid schedulePatch package")
    build.add_argument("--schedule", required=True)
    build.add_argument("--snapshot", required=True)
    build.add_argument("--skeleton", required=True)
    build.add_argument("--output", required=True)
    build.set_defaults(handler=_build_command)
    apply = subparsers.add_parser("import", help="Dry-run or apply a package to a running time instance")
    apply.add_argument("package")
    apply.add_argument("--base-url")
    apply.add_argument("--apply", action="store_true", help="POST the patch after a successful dry-run")
    apply.add_argument("--timeout", type=float, default=60.0)
    apply.set_defaults(handler=_import_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
