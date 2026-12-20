# Radar Core

Локальный детерминированный фундамент персональной станции наблюдения **Radar**:
сбор источников, хранение сырья, очередь задач, расписание и безопасная запись
заметок в Obsidian. **Без ИИ**: ни LLM, ни эмбеддингов, ни платных API.

Полная спецификация и план реализации — заметка `Core.md` в Obsidian
(`10 Работа/Активные/Radar/Разработка/Core.md`).

## Статус

Реализуется **M1 — каркас**: конфиг, время, логи, SQLite, миграции, CLI, `doctor`/`health`.
Дальше: M2 (asyncio-очередь и планировщик), M3 (RSS + GitHub Releases), M4 (formatter),
M5 (бэкапы, Docker, статус-заметка).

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

## Команды M1

| Команда | Назначение |
|---|---|
| `radar config show` | Эффективная конфигурация (JSON) |
| `radar db upgrade` | Применить неприменённые миграции |
| `radar db status [--json]` | Состояние схемы и список миграций |
| `radar doctor [--json]` | Диагностика: БД, WAL, схема, vault, диск |
| `radar health` | Быстрая проверка для healthcheck (БД, схема, vault) |

Глобальные опции: `--env-file PATH`, `--log-level LEVEL`.

## Конфигурация

Переменные окружения с префиксом `RADAR_`; пример — в `.env.example`:

- `RADAR_DATA_DIR` — каталог runtime-данных (по умолчанию `/data`; локально `.data`);
- `RADAR_VAULT_ROOT` — папка `Radar/` внутри Obsidian vault (по умолчанию `/vault`);
- `RADAR_MIGRATIONS_DIR` — каталог SQL-миграций (по умолчанию `migrations`);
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
src/radar/core/         код core
tests/                  офлайн-тесты (pytest)
```

## Правила

См. `AGENTS.md`: core без ИИ, импорт только `modules → core`, локальный git без remote,
зелёный `scripts/check.sh` перед коммитом.
