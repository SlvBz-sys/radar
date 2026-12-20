# Radar Core

Локальный детерминированный фундамент персональной станции наблюдения **Radar**:
сбор источников, хранение сырья, очередь задач, расписание и безопасная запись
заметок в Obsidian. **Без ИИ**: ни LLM, ни эмбеддингов, ни платных API.

Полная спецификация и план реализации — заметка `Core.md` в Obsidian
(`10 Работа/Активные/Radar/Разработка/Core.md`).

## Статус

Реализованы **M1** (каркас: конфиг, время, логи, SQLite, миграции, CLI, `doctor`/`health`),
**M2** (asyncio-очередь, планировщик, `serve`, прогресс/отмена задач, `core.noop`),
**M3** (HTTP-клиент, адаптеры RSS и GitHub Releases, `sources sync/list/test/enable`,
`core.fetch_source`) и **M4** (formatter: Jinja2-шаблоны, write-once заметки, машинные файлы,
атомарная запись, реестр `artifacts`). Дальше: M5 (бэкапы, Docker, статус-заметка).

## Быстрый старт

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'

./scripts/check.sh

export RADAR_DATA_DIR="$PWD/.data"
export RADAR_VAULT_ROOT="$HOME/Obsidian/Radar"   # папка Radar/ внутри vault
export RADAR_MIGRATIONS_DIR="$PWD/migrations"

radar db upgrade
radar doctor
```

`uv` не обязателен: проект совместим с обычным `venv` + `pip`. На VM для упаковки
используется Docker (M5).

## Команды

| Команда | Назначение |
|---|---|
| `radar serve` | Планировщик + пул воркеров до SIGINT/SIGTERM |
| `radar config show` | Эффективная конфигурация (JSON) |
| `radar db upgrade` | Применить неприменённые миграции |
| `radar db status [--json]` | Состояние схемы и список миграций |
| `radar jobs list [--status] [--type] [--limit] [--json]` | Список задач |
| `radar jobs show <id> [--json]` | Задача: payload, прогресс, ошибки |
| `radar jobs enqueue <type> [--payload JSON] [--priority N]` | Поставить задачу вручную |
| `radar jobs cancel <id> [--reason ...]` | Отменить queued или запросить отмену running |
| `radar jobs retry <id>` | Перезапустить dead/cancelled задачу |
| `radar schedule list [--json]` | Список расписаний |
| `radar schedule run-now <id>` | Внеочередная постановка задачи расписания |
| `radar schedule enable\|disable <id>` | Включить/выключить расписание |
| `radar sources sync` | Провалидировать `sources.yaml` и применить транзакцией |
| `radar sources list [--json]` | Источники, статусы и runtime-состояние |
| `radar sources test <id>` | Сухой прогон источника (ничего не пишет в БД) |
| `radar sources enable <id>` | Сбросить ошибки/dead и включить опрос |
| `radar formatter test` | Создать тестовую write-once заметку и обновить машинный файл в vault |
| `radar doctor [--json]` | Диагностика: БД, WAL, схема, задачи, heartbeat, vault, диск |
| `radar health` | Быстрая проверка для healthcheck (БД, схема, свежий heartbeat, vault) |

Глобальные опции: `--env-file PATH`, `--log-level LEVEL`.

После `radar db upgrade` можно поставить тестовую задачу и запустить сервер:

```bash
radar jobs enqueue core.noop
radar serve        # воркер выполнит задачу; heartbeat обновляется каждый тик
```

## Конфигурация

Переменные окружения с префиксом `RADAR_`; пример — в `.env.example`:

- `RADAR_DATA_DIR` — каталог runtime-данных (по умолчанию `/data`; локально `.data`);
- `RADAR_VAULT_ROOT` — папка `Radar/` внутри Obsidian vault (по умолчанию `/vault`);
- `RADAR_MIGRATIONS_DIR` — каталог SQL-миграций (по умолчанию `migrations`);
- `RADAR_SOURCES_FILE` — путь к реестру источников (по умолчанию `config/sources.yaml`);
- `RADAR_TIMEZONE` — таймзона cron и рендера (по умолчанию `Europe/Moscow`);
- `RADAR_LOG_LEVEL` — `DEBUG/INFO/WARNING/ERROR`;
- лимиты HTTP, тик планировщика, ретенция задач, бэкапы, `RADAR_CONCURRENCY__*` — см. `Core.md`.

Секреты (например, `GITHUB_TOKEN`) в `Settings` не входят и читаются адаптерами из окружения.

## Структура

```text
config/                 примеры sources.yaml и modules.yaml
migrations/core/        0001_core_init.sql — схема БД
scripts/check.sh        ruff + mypy strict + pytest
src/radar/app.py        composition root и CLI entry point
src/radar/core/         код core: contracts, collect, repositories, jobs, scheduler, runtime
  cli.py                команды CLI
  doctor.py             health/doctor проверки
  config.py  db.py  migrations.py  logging.py  clock.py  timeutil.py
  collect/              sources.yaml schema, HTTP-клиент, RSS/GitHub адаптеры, sync, fetch_source
  jobs/                 registry, context, asyncio WorkerPool
  scheduler/            cron/interval math, SchedulerLoop, seeding
  vault/                paths/slug, Jinja2 templates, VaultFormatter, встроенные шаблоны
  repositories/         jobs, schedules, kv, sources, raw_items, artifacts
tests/                  офлайн-тесты (pytest, pytest-asyncio)
```

## Правила

См. `AGENTS.md`: core без ИИ, импорт только `modules → core`, локальный git без remote,
зелёный `scripts/check.sh` перед коммитом.
