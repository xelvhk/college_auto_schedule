# College Auto Schedule

[Русская версия](README.ru.md)

[![CI](https://github.com/xelvhk/college_auto_schedule/actions/workflows/ci.yml/badge.svg)](https://github.com/xelvhk/college_auto_schedule/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Status](https://img.shields.io/badge/status-alpha-D97706)
![Privacy](https://img.shields.io/badge/data-local--first-2563EB)

Local college schedule automation system for guarded Excel imports, versioned local data, readiness checks, and CP-SAT draft generation.

## Problem

- Timetable source data often lives in fragile spreadsheets with inconsistent references.
- Operators need validation and preview before changing active working data.
- Schedule generation must respect groups, teachers, rooms, calendar exceptions, and resource conflicts.
- Sensitive education data should stay local by default.

## Stack

- Python 3.12, Pydantic 2
- FastAPI, Uvicorn, vanilla JavaScript
- SQLite with versioned transactions
- openpyxl + defusedxml for Excel ingestion
- OR-Tools CP-SAT for schedule generation
- unittest, GitHub Actions, wheel build, Windows alpha packaging

## Setup

```bash
git clone https://github.com/xelvhk/college_auto_schedule.git
cd college_auto_schedule
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/uvicorn rasp.web.app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`.

Optional database path:

```bash
RASP_DATABASE_PATH=data/rasp.sqlite3 .venv/bin/uvicorn rasp.web.app:app --host 127.0.0.1 --port 8000
```

## Commands

```bash
rasp validate path/to/import.xlsx
rasp import path/to/import.xlsx --database data/rasp.sqlite3
rasp status --database data/rasp.sqlite3
rasp readiness --database data/rasp.sqlite3
rasp solver-problem --database data/rasp.sqlite3
rasp solve --database data/rasp.sqlite3 --seed 0 --time-limit 30
rasp activate-version 1 --database data/rasp.sqlite3
```

## Architecture

```mermaid
flowchart LR
    Excel[Excel .xlsx] --> Guard[Preflight parser]
    Guard --> Domain[Domain validation]
    Domain --> Ready[Readiness report]
    Ready --> Preview[Web/API/CLI preview]
    Preview --> Tx[Atomic activation]
    Tx --> SQLite[Versioned SQLite]
    SQLite --> Problem[Deterministic solver problem]
    Problem --> Solver[OR-Tools CP-SAT]
    Solver --> Draft[Draft schedule]
```

Key boundaries:

- `domain`: core models and validation rules;
- `imports`: untrusted Excel to typed packages;
- `application`: readiness checks and version activation;
- `storage`: verified versions only;
- `solver`: schedule problem, allowed placements, CP-SAT search, collision checks;
- `web` and `cli`: thin adapters.

## Demo

- Web UI: `http://127.0.0.1:8000`
- Synthetic fixtures live in `tests/fixtures/`; real college data must stay outside Git.
- Medium benchmark workflow: `.github/workflows/solver-benchmark.yml`.

## Roadmap

- [x] Guarded Excel import and atomic activation.
- [x] Versioned SQLite storage and readiness reports.
- [x] CP-SAT draft generation with basic resource conflict checks.
- [x] Windows functional alpha packaging workflow.
- [ ] Manual schedule editor, schedule versions, Excel/PDF export.
- [ ] Signed installer, update flow, release smoke tests.

Full roadmap: [docs/roadmap.md](docs/roadmap.md).

## Status

`0.4 alpha`: import, calendar, readiness report, and first CP-SAT flow work through CLI, REST API, and local UI. The solver avoids core resource conflicts, but manual editing and export are still roadmap items.

## License

License is not specified yet.
