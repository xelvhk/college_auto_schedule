# College Auto Schedule

[English version](README.md)

[![CI](https://github.com/xelvhk/college_auto_schedule/actions/workflows/ci.yml/badge.svg)](https://github.com/xelvhk/college_auto_schedule/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Status](https://img.shields.io/badge/status-alpha-D97706)
![Privacy](https://img.shields.io/badge/data-local--first-2563EB)

Локальная система автоматизации расписания колледжа: безопасный Excel-импорт, версионированные локальные данные, readiness-проверки и генерация чернового расписания через CP-SAT.

## Онлайн-версия

Общий редактор, фоновый расчёт, публикация семестра и датированные изменения.
[Установка на Windows](docs/windows-pilot.md) · [Развёртывание для колледжа](docs/online-timetable.md).

## Проблема

- Исходные данные расписания часто живут в хрупких Excel-файлах с несогласованными ссылками.
- Оператору нужен preview и отчёт ошибок до изменения активной рабочей версии.
- Генератор должен учитывать группы, преподавателей, аудитории, календарные исключения и конфликты ресурсов.
- Чувствительные образовательные данные должны по умолчанию оставаться локально.

## Стек

- Python 3.12, Pydantic 2
- FastAPI, Uvicorn, vanilla JavaScript
- SQLite с версионированными транзакциями
- openpyxl + defusedxml для Excel ingestion
- OR-Tools CP-SAT для генерации расписания
- unittest, GitHub Actions, wheel build, Windows alpha packaging

## Setup

```bash
git clone https://github.com/xelvhk/college_auto_schedule.git
cd college_auto_schedule
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/uvicorn rasp.web.app:app --host 127.0.0.1 --port 8000
```

Откройте `http://127.0.0.1:8000`.

Опциональный путь к базе:

```bash
RASP_DATABASE_PATH=data/rasp.sqlite3 .venv/bin/uvicorn rasp.web.app:app --host 127.0.0.1 --port 8000
```

## Команды

```bash
rasp validate path/to/import.xlsx
rasp import path/to/import.xlsx --database data/rasp.sqlite3
rasp status --database data/rasp.sqlite3
rasp readiness --database data/rasp.sqlite3
rasp solver-problem --database data/rasp.sqlite3
rasp solve --database data/rasp.sqlite3 --seed 0 --time-limit 30
rasp activate-version 1 --database data/rasp.sqlite3
```

## Архитектура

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

Ключевые границы:

- `domain`: модели и правила валидации;
- `imports`: преобразование недоверенного Excel в типизированные пакеты;
- `application`: readiness-проверки и активация версии;
- `storage`: хранение только проверенных версий;
- `solver`: задача расписания, допустимые размещения, CP-SAT поиск, проверка конфликтов;
- `web` и `cli`: тонкие адаптеры.

## Demo

- Локальный интерфейс: `http://127.0.0.1:8000`
- Синтетические fixtures находятся в `tests/fixtures/`; реальные данные колледжа должны оставаться вне Git.
- Medium benchmark workflow: `.github/workflows/solver-benchmark.yml`.

## Roadmap

- [x] Безопасный Excel-импорт и атомарная активация.
- [x] Версионированное SQLite-хранилище и readiness-отчёты.
- [x] CP-SAT генерация черновика с базовой проверкой конфликтов ресурсов.
- [x] Windows functional alpha packaging workflow.
- [ ] Ручной редактор расписания, версии расписания, Excel/PDF export.
- [ ] Подписанный installer, update flow, release smoke tests.

Полный roadmap: [docs/roadmap.md](docs/roadmap.md).

## Статус

`0.4 alpha`: импорт, календарь, readiness report и первый CP-SAT flow работают через CLI, REST API и локальный UI. Solver избегает базовых конфликтов ресурсов, но ручное редактирование и export остаются roadmap-задачами.

## Лицензия

Лицензия пока не указана.
