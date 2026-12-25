# Radar Core

[![CI](https://github.com/SlvBz-sys/radar/actions/workflows/ci.yml/badge.svg)](https://github.com/SlvBz-sys/radar/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Локальный детерминированный фундамент персональной станции наблюдения **Radar**:
сбор источников, хранение сырья, очередь задач, расписание и безопасная запись
заметок в Obsidian. **Без ИИ**: ни LLM, ни эмбеддингов, ни платных API.

Core можно использовать отдельно, а модули (`processing`, `brief`, `stack`, `feedback`,
`deep`, `samari`) и опциональный AI-слой подключаются через `config/modules.yaml`.
Правила для разработчиков и контракты — в [AGENTS.md](AGENTS.md).

## Как это работает

```mermaid
flowchart LR
  SRC["Источники<br/>RSS, GitHub Releases"] --> COL["collect<br/>fetch, sync"]
  COL --> DB[("SQLite<br/>raw_items, jobs, kv")]
  Q["jobs + scheduler<br/>asyncio-очередь"] <--> DB
  Q --> MOD["модули<br/>processing, stack, brief, deep, feedback, samari"]
  MOD -.-> AI["AI-слой (опционально)<br/>OpenCode Go, SearXNG"]
  MOD --> VAULT["Obsidian vault<br/>брифинги, deep, samari, _machine"]
```

Core не вызывает LLM: сбор, очередь, расписание и запись детерминированные. AI-слой
включается только в модулях и работает, только если ключ задан в окружении.

## Статус

Реализованы **Core (M1–M6)** и модули **`processing` (M7)**, **`brief` (M8)**, **`stack`
(M9)**, **`feedback` (M10)**, **`deep` (M11)**, **`samari` (M12)**, а также опциональный **AI-слой** для
перевода брифинга и глубоких исследований:
каркас и миграции, asyncio-очередь и планировщик, сбор RSS/GitHub, formatter с write-once
заметками, обслуживание (бэкапы, `integrity_check`, статус-заметка, очистка журнала),
Docker-упаковка, каркас модулей (миграции, обработчики, шаблоны и расписания модулей),
детерминированная обработка сырья (очистка, дубли, сюжеты, темы, сущности, версии и
тренды), ежедневный и недельный брифинг в Obsidian, «Мой стек» с
релизами/EOL/регрессиями/патчами/ценами API и обратная связь по тегам
чекбоксами `👍 полезно`, `🔇 шум`, `👀 следить` (и старыми тегами `#radar/up`, `#radar/noise`,
`#radar/follow`) с весами тем/источников. Переводчик брифинга
на русский работает через **OpenCode Go API** при наличии `OPENCODE_API_KEY` и откатывается
на оригинал при его отсутствии. Модуль `deep` строит доказательные deep-брифинги по
команде `!deep` в `inbox.md`, чекбоксу `🔍 разобрать` или тегу `#deep` на пункте дневного
брифинга. Модуль `samari` ведёт ежедневный учебный трек Linux: уроки по карте знаний,
лабораторные по субботам, итоги по воскресеньям и реакции чекбоксами.

## Быстрый старт

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'

./scripts/check.sh

export RADAR_DATA_DIR="$PWD/.data"
export RADAR_VAULT_ROOT="$HOME/obsidian-vault/Radar"   # папка Radar/ внутри vault
export RADAR_MIGRATIONS_DIR="$PWD/migrations"

radar db upgrade
radar doctor
```

`uv` не обязателен: проект совместим с обычным `venv` + `pip`. На VM для упаковки
используется Docker (см. раздел ниже).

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
| `radar jobs purge [--status done\|dead\|cancelled] [--older-than-days N]` | Удалить старые записи журнала задач |
| `radar backup` | Вручную создать и проверить локальный `VACUUM INTO` бэкап |
| `radar schedule list [--json]` | Список расписаний |
| `radar schedule run-now <id>` | Внеочередная постановка задачи расписания |
| `radar schedule enable\|disable <id>` | Включить/выключить расписание |
| `radar sources sync` | Прочитать `Radar/_sources.md` и применить изменения транзакцией |
| `radar sources export-vault` | Создать `Radar/_sources.md` из `config/sources.yaml` (одноразовый экспорт) |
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

## Фоновые задачи и обслуживание

`radar serve` при старте идемпотентно создаёт встроенные расписания:

| Расписание | Когда | Что делает |
|---|---|---|
| `core.backup` | ежедневно 03:00 (таймзона `RADAR_TIMEZONE`) | `VACUUM INTO /data/backups/radar-YYYYMMDD-HHMMSS.db`, `PRAGMA quick_check`, ротация до `RADAR_BACKUP_KEEP` (по умолчанию 7); перед запуском проверяет свободное место |
| `core.integrity` | воскресенье 04:00 | `PRAGMA integrity_check` + `PRAGMA optimize`, результат в `kv` и статус-заметке |
| `core.sync_sources` | каждые 60 секунд (настраивается `RADAR_SOURCES_SYNC_SECONDS`) | читает `Radar/_sources.md`, валидирует YAML и применяет изменения источников; пишет `_machine/sources.md` |
| `core.status_note` | каждые 15 минут | перезаписывает `_machine/_status.md` в vault: БД, очередь, источники, расписания, бэкапы, integrity |
| `core.prune_jobs` | ежедневно 04:30 | удаляет `done`-задачи старше `RADAR_JOB_RETENTION_DAYS` (90); `dead`/`cancelled` — вручную `radar jobs purge` |
| `processing.update` (модуль) | каждые 15 минут (`interval_seconds`) | извлекает новые/изменённые `raw_items`, пересобирает активные сюжеты, метрики тем и `_machine/processing.md`; группа `cpu` |
| `stack.update` (модуль) | каждые 30 минут (`interval_seconds`) | читает `_stack-*.md`, сопоставляет стек с recent `raw_items` и endoflife.date, пишет `_machine/stack.md` |
| `brief.daily` (модуль) | ежедневно 07:00 (таймзона из `config.brief`) | создаёт `Radar/YYYY-MM-DD.md` — утренний брифинг из `processing_*_v1` и `stack_*_v1` (write-once, без ИИ), журналирует пункты в `mod_brief_items` |
| `brief.weekly` (модуль) | воскресенье 07:00 (`weekly_cron`) | создаёт `Radar/reviews/YYYY-Www.md` — недельный обзор тем, стека и обратной связи (write-once) |
| `feedback.scan` (модуль) | каждые 15 минут (`interval_seconds`) | читает чекбоксы `👍/🔇/👀` (и старые теги `#radar/*`) из заметок брифинга и пересчитывает веса тем/источников; `_machine/feedback.md` |
| `samari.lesson` (модуль) | Пн–Пт 08:30 MSK (`lesson_cron`) | урок по одному концепту из карты знаний → `samari/YYYY-MM-DD-<slug>.md` (write-once) |
| `samari.lab` (модуль) | Сб 10:00 MSK (`lab_cron`) | лабораторная по концептам недели → `samari/lab-YYYY-Www.md` |
| `samari.review` (модуль) | Вс 10:00 MSK (`review_cron`) | итог недели → `samari/week-YYYY-Www.md` |
| `samari.scan` (модуль) | каждые 15 минут (`scan_interval_seconds`) | читает чекбоксы реакций под уроками, пересчитывает состояния концептов, `samari/index.md` и `_machine/samari.md` |

Ручной запуск: `radar backup`, `radar jobs enqueue core.status_note` или
`radar jobs enqueue core.sync_sources` (при работающем `serve`).

## Источники в Obsidian

Источник правды — заметка `Radar/_sources.md` (в контейнере `/vault/_sources.md`). Она
синхронизируется вместе с vault через Syncthing; `core.sync_sources` проверяет её каждую
минуту, поэтому новые и изменённые источники подхватываются без перезапуска.

````markdown
<!-- radar:sources:start -->
```yaml
version: 1
sources:
  - id: hn
    title: Hacker News
    adapter: rss
    endpoint: https://news.ycombinator.com/rss
    poll_interval: 30m
    tags: [ai, dev]
    enabled: true
```
<!-- radar:sources:end -->
````

- Ошибка YAML/валидации оставляет действующую конфигурацию без изменений и показывается в `Radar/_machine/sources.md`.
- Удалённый из списка источник отключается после двух подряд валидных сканов без него; `raw_items` сохраняются.
- `radar sources export-vault` создаёт заметку из `config/sources.yaml` (файл в репозитории остаётся исходным списком для экспорта/бэкапа). Ручной `radar sources sync` запускает ту же синхронизацию немедленно.

## Модули

Модуль — пакет `src/radar/modules/<name>/` с функцией `build(config) -> Module`:

- `migrations_dir` — SQL-миграции `NNNN_name.sql`, применяются со scope `module:<name>`
  при `radar db upgrade` / старте контейнера;
- `handlers` — `HandlerSpec` (тип задачи, payload-модель, обработчик);
- `schedules` — `ScheduleSpec` с id, начинающимся с `<name>.`;
- `templates_dir` — Jinja2-шаблоны, доступные formatter'у в namespace `<name>:…`.

Подключение — только через `config/modules.yaml`: имя в `enabled` и секция `config.<name>`
(валидируется самим модулем). При выключении модуля его расписания отключаются, а
queued-задачи с незарегистрированным типом переводятся в `cancelled` при старте `serve`.

### `processing` — детерминированная обработка

Модуль читает `raw_items` и `sources`, не делает сетевых запросов и не использует ИИ.
После каждого запуска:

- очищает HTML/текст (`trafilatura` + fallback), канонизирует URL, считает хэши, язык,
  токены и шинглы;
- проставляет темы/контуры по `taxonomy.yaml`, сущности-продукты и версии, флаг патчей;
- пересобирает активные сюжеты за `story_window_hours` (по умолчанию 72 ч): точные дубли
  по URL/заголовку/контенту и почти дубли по Jaccard + TF-IDF-центроидам;
- считает score сюжетов с прозрачным breakdown и тренды тем (`mentions_24h`, `zscore`,
  `velocity`, `acceleration`, `trend_score`, дневная история);
- обновляет машинную заметку `Radar/_machine/processing.md`.

Обработка инкрементальная: записи с изменившимся `raw_items.revision` переобрабатываются.
Полный пересчёт: `radar jobs enqueue processing.update --payload '{"mode":"full"}'`.
Таблицы модуля — `mod_processing_*`; для других модулей опубликованы SQL-вьюхи
`processing_stories_v1`, `processing_story_items_v1`, `processing_topics_v1`,
`processing_topic_daily_v1`.

Параметры `config.processing`: `interval_seconds` (900), `timezone`, `batch_size` (200),
`story_window_hours` (72), `duplicate_threshold` (0.70), `story_threshold` (0.40),
`max_text_chars` (20000), `trend_baseline_days` (7), `score_half_life_hours` (24),
`status_note` (true).

### `brief` — утренний брифинг

Модуль читает только `processing_stories_v1` / `processing_topics_v1`, не использует ИИ и
создаёт заметку **`Radar/YYYY-MM-DD.md`** (внутри vault — файл `YYYY-MM-DD.md`) через
write-once `create_note`. Повторный запуск в тот же день и уже существующая заметка
пропускаются без ошибки.

Содержимое: **🤖 AI** (лучшие сюжеты контура AI), **контур дня** по ротации недели
(Homelab / DevOps / Windows-корп), **🌱 Слабый сигнал** (высокий тренд темы при малом
числе источников), **🩹 Патчи** одной строкой, **🤔 Обратная связь**. Пустые разделы
скрываются; если новостей нет — короткая заметка с сообщением. Блок «Требует действия»
появится после модуля `stack`.

Параметры `config.brief` (ежедневный): `cron` (`"0 7 * * *"`), `timezone`, `lookback_hours` (24),
`ai_limit` (3), `contour_limit` (4), `weak_signal_limit` (2), `weak_signal_min_trend` (55),
`weak_signal_max_sources` (2), `patches_limit` (5), `excerpt_chars` (180),
`patch_topics` (`[patches]`), `contour_by_weekday` (7 контуров, Пн…Вс),
`stack_actions_limit` (5), `stack_plan_limit` (3), `stack_patches_limit` (5).
Недельный обзор: `weekly_cron` (`"0 7 * * 0"`), `weekly_stories_limit` (5),
`weekly_topics_limit` (5), `weekly_stack_limit` (5), `weekly_feedback_limit` (10),
`translate` (true — переводить заголовки/выдержки/алерты на русский через AI-слой).
Ручной запуск: `radar jobs enqueue brief.daily` / `radar jobs enqueue brief.weekly`.

### AI-слой и перевод брифинга

- Пакет `src/radar/ai/`: конфиг `config/ai.yaml`, OpenAI-совместимый клиент **OpenCode Go**
  (`https://opencode.ai/inference/go/openai/v1`), журнал `mod_ai_calls` и кэш переводов
  `mod_ai_translations` (миграции модуля `ai`).
- Секрет не хранится в YAML: ключ воркспейса `oc_sk_...` читается из переменной окружения
  `OPENCODE_API_KEY` (`api_key_env`), задаётся в `/opt/radar/.env` (права `600`).
  Ключ создаётся в OpenCode Console → API keys (права **Models only** / service account).
- Клиент отправляет `User-Agent: Radar/0.1.0` и заголовок `x-opencode-session` со стабильным
  ID на один батч перевода (требование Go для маршрутизации и prompt-cache).
- Модели: `deepseek-v4.1-flash` (`fast_model`: перевод, планировщик и верификатор `deep`)
  и `deepseek-v4-pro` (`strong_model`: писатель `deep`).
- Общие методы клиента: `chat()` для JSON/text-вызовов (`fast`/`strong`) и `web_search()`.
  Провайдер поиска выбирается в `config/ai.yaml`:
  - `web_search_provider: searxng` (по умолчанию в конфиге) — внутренний SearXNG
    (`GET {searxng_base_url}/search?q=...&format=json`, бесплатно, без API-ключа);
  - `web_search_provider: opencode` — OpenCode Console Web Search
    (`POST {console_api_base}/websearch`, $0.01 за поиск, `web_search_price_usd`, нужен
    положительный баланс Console).
  Все вызовы пишутся в `mod_ai_calls` (`searxng-websearch` / `opencode-websearch`).
- Бюджет: `monthly_budget_usd` (10) и `daily_budget_usd` (1); при превышении или ошибке
  API перевод пропускается, заметка создаётся на оригинальном языке (fallback).
- `brief.daily` и `brief.weekly` переводят только отобранные пункты (title/excerpt,
  stack-алерты, патчи) батчем; повторные тексты берутся из кэша.
- Параметры цен/моделей/бюджета — в `config/ai.yaml`; чтобы переключиться на DeepSeek
  Platform, достаточно изменить `base_url`, `api_key_env`, модели и `session_header: null`.
  При отсутствии ключа перевод отключается автоматически.

### `deep` — глубокие исследования

Модуль `deep` (`deep.watch` каждые 60 секунд) читает заметки **только на чтение** и
создаёт заявки в `mod_deep_requests` (вьюха `deep_requests_v1`):

- строка `!deep [express|standard|max] <вопрос>` в `Radar/inbox.md` (алиасы уровней:
  `экспресс`, `стандарт`, `максимум`); кодовые блоки игнорируются; дубликаты вопросов
  дедуплицируются;
- чекбокс `- [x] 🔍 разобрать` (или старый тег `#deep`) на пункте дневного брифинга,
  связь с сюжетом через `mod_brief_items` (`story_key`); снятый `[ ]`, чекбокс/тег внутри
  inline-кода не считаются.

Новая заявка ставит задачу `deep.research` (группа `llm`, приоритет 20–30):
планировщик (`fast`) → поиск по архиву `raw_items_fts` → опциональный веб-поиск →
писатель (`strong`) → верификатор (`fast`). Уровень `express` идёт без планировщика и
верификатора, пишет `fast`-моделью. Результат — write-once заметка
**`Radar/deep/YYYY-MM-DD-<slug>.md`** (frontmatter `type: deep-brief`, `confidence`,
`level`, `sources`, `read_minutes`) с секциями, утверждениями (✅/⚠️), открытыми
вопросами и разделом «Доказательства» (цитаты, ссылки, даты). Статус — `_machine/deep.md`.

Веб-поиск включается при `config.deep.web_enabled: true` (в `config/modules.yaml`
включён) и работает через провайдер из `config/ai.yaml` — по умолчанию внутренний
**SearXNG** (`http://searxng:8080`, сервис в `compose.yaml`, наружу порт не публикуется).
При `fetch_pages: true` (включено в `config/modules.yaml`) deep скачивает найденные страницы
сам: проверка публичности URL и каждого редиректа (SSRF-защита), лимит размера
`max_page_bytes` (2 МБ), таймаут `fetch_timeout_seconds` (15 с), очистка `trafilatura`.
Текст страницы заменяет короткий сниппет в доказательстве `W*`; если загрузка не удалась,
остаётся сниппет и предупреждение в «Замечаниях». Если поиск недоступен/вернул ошибку,
deep продолжает работу по архиву без падения.

SearXNG в Docker: секрет `SEARXNG_SECRET` хранится в `searxng/.env` (права `600`, не в git;
шаблон — `searxng/.env.example`), настройки — `searxng/settings.yml` (JSON API включён,
limiter выключен, Valkey/Redis не требуется).

Параметры `config.deep`: `interval_seconds` (60), `timezone`, `inbox_file` (`inbox.md`),
`default_level`/`brief_level` (`standard`), `web_enabled` (true в конфиге), `max_web_queries` (3),
`max_web_results` (5), `max_archive_items` (20), `request_budget_usd` (0.60),
`max_evidence_chars` (900), `max_plan_queries` (5), `fetch_pages` (true в конфиге, в коде
по умолчанию false), `max_page_bytes` (2 000 000), `fetch_timeout_seconds` (15), `status_note`
(true). Ручной запуск: `radar jobs enqueue deep.watch`; повторный запуск готовой заявки
безопасен.

### `samari` — уроки Linux-администрирования

Модуль `samari` ведёт учебный трек по `src/radar/modules/samari/knowledge.yaml`
(15 доменов, 150 концептов с пререквизитами). Заметки в vault (write-once):

- `samari/YYYY-MM-DD-<slug>.md` — урок Пн–Пт 08:30 MSK: зачем знать, суть, ментальная
  модель, команды и разбор вывода, частые ошибки, самопроверка, мини-практика, связи и
  первоисточники; в конце — чекбоксы реакций;
- `samari/lab-YYYY-Www.md` — лабораторная Сб 10:00 MSK (чек-лист с чекбоксами,
  предупреждение выполнять только на учебной VM `linux-lab` или одноразовом контейнере);
- `samari/week-YYYY-Www.md` — итог недели Вс 10:00 MSK (уроки, реакции, освоенные и
  требующие повтора концепты, следующие темы);
- `samari/index.md` — машинный индекс прогресса по доменам;
- `_machine/samari.md` — статус, последние уроки, ошибки.

Таблицы: `mod_samari_concepts` (`state: unknown/read/known`, `needs_review`,
`last_lesson_at`), `mod_samari_lessons` (`kind: lesson/lab/review`),
`mod_samari_reactions`. Селектор выбирает «фронтир» (пререквизиты `read`/`known`),
приоритет у `needs_review`, балансирует домены и исключает недавние концепты на 5 дней.
Писатель — `deepseek-v4-pro` (JSON), источники — SearXNG и архив; лимит на урок
`request_budget_usd` (0.25), общие дневной/месячный бюджеты сохраняются.

Реакции чекбоксами под уроком (`samari.scan` каждые 15 минут):

- `[x] 🟢 уже знаю` → `known`; `[x] 🆕 новое` → `read`;
- `[x] 🔥 сложно` → `needs_review=1`; `[x] 🙂 легко` → `known`;
- снятый чекбокс убирает реакцию; Radar заметки не переписывает.

Параметры `config.samari`: `timezone`, `lesson_cron` (`"30 8 * * 1-5"`),
`lab_cron` (`"0 10 * * 6"`), `review_cron` (`"0 10 * * 0"`), `scan_interval_seconds` (900),
`lessons_dir` (`samari`), `web_search_enabled` (true), `max_search_queries` (1),
`max_sources` (5), `max_archive_items` (3), `request_budget_usd` (0.25), `status_note` (true).
Ручной запуск: `radar jobs enqueue samari.lesson` (и `.lab`, `.review`, `.scan`).

### `feedback` — реакции и веса

Модуль читает ваши заметки **только на чтение** (файлы не изменяются). Под каждым
сюжетным пунктом брифинга шаблон рисует чекбоксы, которые связываются с сюжетами через
`mod_brief_items`:

- `[x] 👍 полезно` — повышает вес темы/источника;
- `[x] 👀 следить` — следить внимательнее, слабо повышает;
- `[x] 🔇 шум` — шум, понижает вес;
- снятый чекбокс `[ ]` убирает реакцию.

Старые теги `#radar/up`, `#radar/noise`, `#radar/follow` и `#deep` по-прежнему
поддерживаются; если на пункте есть и тег, и чекбокс, реакция считается один раз.

Формула веса: `clamp(1 + 0.10*up + 0.05*follow - 0.15*noise, 0.5, 1.5)`. Веса хранятся в
`mod_feedback_topic_weights` / `mod_feedback_source_weights` (вьюхи
`feedback_topic_weights_v1`, `feedback_source_weights_v1`) и умножают score сюжета при
отборе в `brief`; недельный обзор показывает сводку реакций. Статус — `_machine/feedback.md`.

Параметры `config.feedback`: `interval_seconds` (900), `timezone`, `up_weight` (0.10),
`follow_weight` (0.05), `noise_weight` (0.15), `min_weight` (0.5), `max_weight` (1.5),
`status_note` (true). Ручной запуск: `radar jobs enqueue feedback.scan`.

### `stack` — «Мой стек»

Модуль читает пользовательские заметки `Radar/_stack-homelab.md`,
`Radar/_stack-devops.md`, `Radar/_stack-windows.md`, `Radar/_stack-ai.md` (YAML-блок
```` ```yaml ```` с `contour` и `items`), сопоставляет позиции с recent `raw_items` и
(опционально) с API `endoflife.date`, и формирует алерты. Заметки пользователя никогда не
изменяются.

Пример `_stack-homelab.md`:

````markdown
```yaml
contour: homelab
items:
  - name: Proxmox VE
    version: "8.4"
    track: [releases, eol, regressions, deprecations]
  - name: Docker Compose
    version: "2.30"
    track: [releases, deprecations]
```
````

Отслеживается: новые релизы (`plan`), изменения цен и лимитов API (`plan`, трек `pricing`),
регрессии/проблемы (`act`), ломающие изменения и deprecation (`act`), окончание поддержки и
патчи/обновления безопасности (`act`). Патчи сопоставляются с любым item из инвентаря.
Результат — таблицы `mod_stack_*`, вьюхи `stack_alerts_v1` / `stack_patches_v1` и машинная
заметка `_machine/stack.md`.
При наличии заполненного инвентаря `brief` использует его для блоков
**🔴 Требует действия (ваш стек)**, **🟡 Запланировать (ваш стек)** и строки патчей;
если инвентарь пуст/не создан, брифинг работает как раньше.

Параметры `config.stack`: `interval_seconds` (1800), `timezone`, `lookback_hours` (168),
`eol_enabled` (true), `eol_api_base` (`https://endoflife.date/api`), `eol_page_base`,
`eol_warning_days` (90), `max_alerts_per_item` (8), `stack_files` (четыре файла, включая
`_stack-ai.md`), `status_note`. Ручной запуск: `radar jobs enqueue stack.update`.

## Docker и VM

```bash
cp .env.example .env
# отредактируйте .env: VAULT_HOST_PATH=<путь к Obsidian>/Radar (или оставьте ./vault)
# заполните GITHUB_TOKEN при необходимости
docker compose up -d --build
docker compose ps
docker compose logs -f radar
```

- Один контейнер `radar`: non-root UID/GID `1000:1000`, `read_only: true`, `tmpfs: /tmp`,
  тома `/data` (named volume `radar-data`) и `/vault` (bind-mount), `./config` — read-only.
- Entrypoint: `radar db upgrade && exec radar serve`; healthcheck — `radar health` каждые 30 с.
  Сборка зависимостей воспроизводимая: `pip install --constraint constraints.txt .`.
- Логи — JSON в stdout, ротация `json-file` 10 МБ × 3; порты наружу не публикуются.
- Обновление: свежий бэкап (`radar backup` или ночной) → `git pull` → `docker compose up -d --build`
  → `radar doctor` внутри контейнера (`docker compose exec radar radar doctor`).
- **Бэкапы и восстановление:** локальные копии в `/data/backups` (3–7 последних) +
  Proxmox Backup Server для VM/`/data`. Восстановление: остановить контейнер → заменить
  `radar.db` копией (удалить `radar.db-wal`/`-shm`) → `radar db upgrade` → запустить →
  `radar doctor`. Проверьте восстановление на практике один раз.

## Конфигурация

Переменные окружения с префиксом `RADAR_`; пример — в `.env.example`:

- `RADAR_DATA_DIR` — каталог runtime-данных (по умолчанию `/data`; локально `.data`);
- `RADAR_VAULT_ROOT` — папка `Radar/` внутри Obsidian vault (по умолчанию `/vault`);
- `RADAR_MIGRATIONS_DIR` — каталог SQL-миграций (по умолчанию `migrations`);
- `RADAR_SOURCES_FILE` — legacy-файл `config/sources.yaml` для `radar sources export-vault` (по умолчанию `config/sources.yaml`);
- `RADAR_SOURCES_NOTE` — путь к заметке источников относительно vault (по умолчанию `_sources.md`);
- `RADAR_SOURCES_SYNC_SECONDS` — интервал автосинка источников, 60…3600 с (по умолчанию 60);
- `RADAR_MODULES_FILE` — путь к конфигу модулей (по умолчанию `config/modules.yaml`);
- `RADAR_TIMEZONE` — таймзона cron и рендера (по умолчанию `Europe/Moscow`);
- `RADAR_LOG_LEVEL` — `DEBUG/INFO/WARNING/ERROR`;
- лимиты HTTP, тик планировщика, ретенция задач, бэкапы, `RADAR_CONCURRENCY__*` — см.
  `src/radar/core/config.py`.

Секреты (например, `GITHUB_TOKEN`) в `Settings` не входят и читаются адаптерами из окружения.

## Структура

```text
config/                 примеры sources.yaml и modules.yaml
migrations/core/        0001_core_init.sql — схема БД
scripts/check.sh        ruff + mypy strict + pytest
src/radar/app.py        composition root и CLI entry point
src/radar/bootstrap.py  загрузчик включённых модулей из config/modules.yaml
src/radar/modules/      пакеты бизнес-модулей: build(config) -> Module
src/radar/ai/            AI-слой (OpenCode Go client, budget, translation cache, web search), вне core
src/radar/modules/processing/  M7: extraction, taxonomy, clustering, scoring, status note
src/radar/modules/ai/    shell-модуль миграций AI-таблиц (mod_ai_calls/translations)
src/radar/modules/brief/  M8: selection and Jinja2 template for daily brief YYYY-MM-DD.md
src/radar/modules/stack/  M9: _stack-*.md inventory, matching, EOL client, alerts/status
src/radar/modules/feedback/ M10: #radar/* reactions parser, hit-rate weights, status note
src/radar/modules/samari/  M12: knowledge map, daily Linux lessons, labs, weekly review and reactions
src/radar/core/         код core: contracts, collect, repositories, jobs, scheduler, runtime
  cli.py                команды CLI
  doctor.py             health/doctor проверки
  config.py  db.py  migrations.py  logging.py  clock.py  timeutil.py
  modules.py            LoadedModules: валидация и объединение модулей без их импорта
  collect/              sources schema, HTTP-клиент, RSS/GitHub адаптеры, sync, fetch_source,
                        чтение/экспорт _sources.md и автосинк из vault
  jobs/                 registry, context, asyncio WorkerPool
  scheduler/            cron/interval math, SchedulerLoop, seeding
  vault/                paths/slug, Jinja2 templates, VaultFormatter, встроенные шаблоны
  maintenance.py        backup, integrity_check, status note, prune jobs, core schedules
  repositories/         jobs, schedules, kv, sources, raw_items, artifacts
Dockerfile  compose.yaml  .dockerignore
tests/                  офлайн-тесты (pytest, pytest-asyncio)
```

## Правила

См. [AGENTS.md](AGENTS.md): core без ИИ, импорт только `modules → core`, секреты только
в переменных окружения, зелёный `scripts/check.sh` перед коммитом.

## Лицензия

[MIT](LICENSE) © 2026 SlvBz
