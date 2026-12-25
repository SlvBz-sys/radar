# Radar — правила для агентов и разработчиков

## Что это

`radar` — локальный детерминированный **core** персональной станции наблюдения.
Core состоит из пяти подсистем: **сбор, хранение, очередь, расписание, форматирование**
плюс сквозные CLI, логи, `doctor` и тесты.

Архитектурные контракты и правила — в этом файле и `README.md`. При расхождении кода и
документации сначала обнови документацию, потом код.

## Жёсткие границы

- **Core без ИИ.** Никаких `openai`, `fastembed`, `torch`, эмбеддингов, LLM-вызовов и
  AI-переменных окружения в `radar.core`. Опциональный AI-слой живёт в `src/radar/ai/`
  (и модуле-оболочке `modules/ai` для миграций) и импортируется только модулями;
  `radar.core` не импортирует `radar.ai`.
- **Никакой предметной логики.** В core нет «сюжетов», «трендов», «брифингов», «стека».
- **Импорты только `modules → core`.** `radar.core` не импортирует `radar.modules`.
  Связь вынесена в composition-слой `src/radar/bootstrap.py` (динамический импорт по
  `config/modules.yaml`), который вызывается из `src/radar/app.py`.
- **Один процесс, одна БД.** Python 3.14, SQLite WAL + FTS5, asyncio-пул задач.
  Без Postgres, Redis, брокеров, ORM, Alembic, Docker-зависимостей в коде.

## Git и секреты

- Репозиторий публичный. Пуш — только после зелёного `./scripts/check.sh` и проверки диффа:
  никаких реальных IP/доменов, логинов, паролей и API-ключей.
- `.env`, `searxng/.env`, `.venv/`, `.data/`, `*.db*`, ключи и сертификаты — в `.gitignore`;
  в репозитории только `.env.example` и `searxng/.env.example`.
- Токены читаются только из окружения по имени переменной; никогда не логируются и не
  попадают в `last_error`, коммиты или заметки.

## Качество и команды

- Виртуальное окружение: `.venv` (`python3 -m venv .venv`), зависимости:
  `.venv/bin/pip install -e '.[dev]'`.
- Перед коммитом обязательно: `./scripts/check.sh` = `ruff format --check .` →
  `ruff check .` → `mypy` (strict для `radar.core`) → `pytest -q`. Красный check — нет коммита.
- Тесты полностью офлайн: временная SQLite, фикстуры, `FakeClock`; без сети и без ИИ.
- Форматирование кода — `ruff format`, типизация — полная (mypy strict), без `# type: ignore`
  без причины.

## Архитектурные правила

- Время в БД — только UTC-строки формата `YYYY-MM-DDTHH:MM:SS.ffffffZ`; наивные `datetime`
  запрещены. Локальное время — только для cron и рендера.
- Соединение SQLite короткоживущее; запись через `BEGIN IMMEDIATE`; никогда не держать
  транзакцию открытой во время сетевого `await`.
- **Write-once**: сгенерированные заметки не перезаписываются; обновления — новыми заметками.
  Машинные файлы — только через `write_machine_file` и только своим `owner`.
- `raw_items` обновляются на месте: `revision += 1`, `content_changed_at = now` при изменении
  контента. Сырьё не удаляется.
- Источник правды по источникам — `Radar/_sources.md` в vault; `core.sync_sources` применяет его автоматически (ошибка в заметке не меняет БД). `config/sources.yaml` — legacy-список для `radar sources export-vault`.
- Миграции только вперёд, отдельными файлами `migrations/core/NNNN_name.sql`; ошибка
  миграции откатывает и схему, и запись в `schema_migrations`.
- Секреты и пароли — только в `.env`; логи JSON в stdout, `event` — `snake_case` на английском.

## Полезные ссылки

- `README.md` — быстрый старт и состав M1.
- `migrations/core/0001_core_init.sql` — схема БД.
- `src/radar/core/contracts.py` — публичные контракты для модулей (`Module`, `HandlerSpec`, `ScheduleSpec`, `JobContext`, ошибки).
- `src/radar/bootstrap.py` — загрузчик модулей из `config/modules.yaml`; `src/radar/modules/` — пакеты модулей.
- `src/radar/modules/processing/` — M7: детерминированная обработка (`trafilatura`, словари `taxonomy.yaml`/`stopwords.yaml`, миграция `mod_processing_*`, шаблон `_machine/processing.md`).
- `src/radar/modules/brief/` — M8: шаблонный утренний брифинг `Radar/YYYY-MM-DD.md` без ИИ; расписание `brief.daily` (07:00), write-once запись.
- `src/radar/modules/stack/` — M9: «Мой стек» (`_stack-*.md`), сопоставление с `raw_items`, EOL по `endoflife.date`, алерты в `stack_*_v1` и `_machine/stack.md`; `brief` показывает блоки действий и патчи стека.
- `src/radar/modules/feedback/` — M10: разбор `#radar/up|noise|follow` из дневных заметок без их изменения, веса тем/источников, `_machine/feedback.md`; `brief` учитывает веса, `brief.weekly` строит недельный обзор.
- `constraints.txt` — зафиксированные версии зависимостей для Docker-сборки.
- `src/radar/ai/` + `src/radar/modules/ai/` — AI-слой: OpenAI-совместимый клиент OpenCode Go (`config/ai.yaml`, ключ `OPENCODE_API_KEY`, `x-opencode-session`, `User-Agent`), методы `chat()` (`fast`/`strong`) и `web_search()` (`web_search_provider: searxng|opencode` — внутренний SearXNG или OpenCode Console API), бюджет и журнал `mod_ai_calls`, кэш переводов; `brief` переводит заголовки/выдержки/алерты через `deepseek-v4.1-flash` с fallback на оригинал.
- `src/radar/modules/samari/` — M12: `samari.lesson` (Пн–Пт 08:30), `.lab` (Сб 10:00), `.review` (Вс 10:00), `.scan` (15 мин); карта знаний `knowledge.yaml` (15 доменов, 150 концептов), заметки `samari/YYYY-MM-DD-*.md` / `lab-YYYY-Www.md` / `week-YYYY-Www.md`, машинные `samari/index.md` и `_machine/samari.md`, реакции чекбоксами `🟢/🆕/🔥/🙂`.
- `src/radar/modules/deep/` — M11: `deep.watch` (`!deep` в `inbox.md`, `#deep` на пунктах брифинга, `mod_deep_requests`), `deep.research` (планировщик → FTS5-архив → веб-поиск SearXNG → писатель `deepseek-v4-pro` → верификатор), write-once заметки `deep/YYYY-MM-DD-<slug>.md` и `_machine/deep.md`; сервис `searxng` в `compose.yaml`, секрет в `searxng/.env` (не в git).
