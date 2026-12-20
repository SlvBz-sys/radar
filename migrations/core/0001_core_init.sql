-- 0001_core_init.sql — core schema: sources, raw_items (FTS5), jobs, schedules, artifacts, kv.

-- ---------- sources: конфиг + runtime-состояние ----------
CREATE TABLE sources (
    id                     TEXT    PRIMARY KEY,
    title                  TEXT    NOT NULL,
    adapter                TEXT    NOT NULL,
    endpoint               TEXT    NOT NULL,
    poll_interval_seconds  INTEGER NOT NULL CHECK (poll_interval_seconds >= 300),
    tags_json              TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(tags_json)),
    options_json           TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(options_json)),
    enabled                INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    etag                   TEXT,
    last_modified          TEXT,
    cursor_json            TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(cursor_json)),
    last_attempt_at        TEXT,
    last_success_at        TEXT,
    consecutive_failures   INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    status                 TEXT    NOT NULL DEFAULT 'ok'
                           CHECK (status IN ('ok', 'degraded', 'dead', 'disabled')),
    last_error             TEXT,
    created_at             TEXT    NOT NULL,
    updated_at             TEXT    NOT NULL
) STRICT;

-- ---------- raw_items: сырьё, обновляется на месте ----------
CREATE TABLE raw_items (
    id                  INTEGER PRIMARY KEY,
    source_id           TEXT    NOT NULL REFERENCES sources(id) ON DELETE RESTRICT,
    external_id         TEXT    NOT NULL,
    url                 TEXT,
    title               TEXT,
    summary             TEXT,
    author              TEXT,
    published_at        TEXT,
    raw_payload         TEXT    NOT NULL CHECK (json_valid(raw_payload)),
    payload_hash        TEXT    NOT NULL,
    revision            INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    first_seen_at       TEXT    NOT NULL,
    last_seen_at        TEXT    NOT NULL,
    content_changed_at  TEXT,
    UNIQUE (source_id, external_id)
) STRICT;

CREATE INDEX idx_raw_items_source_published ON raw_items (source_id, published_at DESC);
CREATE INDEX idx_raw_items_published         ON raw_items (published_at DESC);
CREATE INDEX idx_raw_items_changed           ON raw_items (content_changed_at)
                                             WHERE content_changed_at IS NOT NULL;

-- ---------- FTS5 по сырью (внешний контент + триггеры) ----------
CREATE VIRTUAL TABLE raw_items_fts USING fts5(
    title,
    summary,
    content = 'raw_items',
    content_rowid = 'id',
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TRIGGER raw_items_ai AFTER INSERT ON raw_items BEGIN
    INSERT INTO raw_items_fts (rowid, title, summary)
    VALUES (new.id, new.title, new.summary);
END;

CREATE TRIGGER raw_items_ad AFTER DELETE ON raw_items BEGIN
    INSERT INTO raw_items_fts (raw_items_fts, rowid, title, summary)
    VALUES ('delete', old.id, old.title, old.summary);
END;

CREATE TRIGGER raw_items_au AFTER UPDATE OF title, summary ON raw_items BEGIN
    INSERT INTO raw_items_fts (raw_items_fts, rowid, title, summary)
    VALUES ('delete', old.id, old.title, old.summary);
    INSERT INTO raw_items_fts (rowid, title, summary)
    VALUES (new.id, new.title, new.summary);
END;

-- ---------- jobs: очередь ----------
CREATE TABLE jobs (
    id                   INTEGER PRIMARY KEY,
    type                 TEXT    NOT NULL,
    payload_json         TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json)),
    status               TEXT    NOT NULL DEFAULT 'queued'
                         CHECK (status IN ('queued', 'running', 'done', 'dead', 'cancelled')),
    priority             INTEGER NOT NULL DEFAULT 0,
    run_after            TEXT    NOT NULL,
    attempts             INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts         INTEGER NOT NULL CHECK (max_attempts >= 1),
    idempotency_key      TEXT    UNIQUE,
    locked_by            TEXT,
    locked_at            TEXT,
    lease_until          TEXT,
    last_error           TEXT,
    progress_json        TEXT    CHECK (progress_json IS NULL OR json_valid(progress_json)),
    cancel_requested_at  TEXT,
    cancel_reason        TEXT,
    created_at           TEXT    NOT NULL,
    started_at           TEXT,
    finished_at          TEXT
) STRICT;

CREATE INDEX idx_jobs_claim        ON jobs (status, run_after, priority DESC, id);
CREATE INDEX idx_jobs_type_status   ON jobs (type, status);
CREATE INDEX idx_jobs_finished      ON jobs (status, finished_at);

-- ---------- schedules: единое расписание ----------
CREATE TABLE schedules (
    id                 TEXT    PRIMARY KEY,
    owner              TEXT    NOT NULL,              -- 'core' | 'module:<name>'
    job_type           TEXT    NOT NULL,
    payload_json       TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json)),
    kind               TEXT    NOT NULL CHECK (kind IN ('interval', 'cron')),
    interval_seconds   INTEGER CHECK (interval_seconds IS NULL OR interval_seconds >= 60),
    cron_expr          TEXT,
    timezone           TEXT    NOT NULL,
    misfire_policy     TEXT    NOT NULL DEFAULT 'coalesce'
                       CHECK (misfire_policy IN ('coalesce', 'skip')),
    grace_seconds      INTEGER NOT NULL DEFAULT 300 CHECK (grace_seconds >= 0),
    enabled            INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    next_run_at        TEXT    NOT NULL,
    last_run_at        TEXT,
    last_enqueued_slot TEXT,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    CHECK (
        (kind = 'interval' AND interval_seconds IS NOT NULL AND cron_expr IS NULL)
        OR
        (kind = 'cron'     AND cron_expr IS NOT NULL     AND interval_seconds IS NULL)
    )
) STRICT;

CREATE INDEX idx_schedules_due ON schedules (enabled, next_run_at);

-- ---------- artifacts: реестр файлов в vault ----------
CREATE TABLE artifacts (
    path          TEXT    PRIMARY KEY,               -- относительно RADAR_VAULT_ROOT, '/' как разделитель
    owner         TEXT    NOT NULL,
    kind          TEXT    NOT NULL CHECK (kind IN ('note', 'machine')),
    template      TEXT    NOT NULL,
    content_hash  TEXT    NOT NULL,
    size_bytes    INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at    TEXT    NOT NULL,
    updated_at    TEXT
) STRICT;

CREATE INDEX idx_artifacts_owner ON artifacts (owner);

-- ---------- kv ----------
CREATE TABLE kv (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL CHECK (json_valid(value_json)),
    updated_at  TEXT NOT NULL
) STRICT;
