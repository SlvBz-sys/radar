-- AI layer tables: call journal for budget tracking and translation cache.

CREATE TABLE mod_ai_calls (
    id                INTEGER PRIMARY KEY,
    module            TEXT    NOT NULL,
    operation         TEXT    NOT NULL,
    model             TEXT    NOT NULL,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
    cost_usd          REAL    NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    ok                INTEGER NOT NULL CHECK (ok IN (0, 1)),
    error             TEXT,
    created_at        TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_ai_calls_created ON mod_ai_calls (created_at);
CREATE INDEX idx_mod_ai_calls_module_op ON mod_ai_calls (module, operation);

CREATE TABLE mod_ai_translations (
    cache_key       TEXT PRIMARY KEY,
    model           TEXT NOT NULL,
    target_lang     TEXT NOT NULL,
    source_text     TEXT NOT NULL,
    translated_text TEXT NOT NULL,
    created_at      TEXT NOT NULL
) STRICT;

CREATE VIEW ai_calls_v1 AS
SELECT id, module, operation, model, prompt_tokens, completion_tokens, cost_usd, ok, error,
       created_at
FROM mod_ai_calls;

CREATE VIEW ai_translations_v1 AS
SELECT cache_key, model, target_lang, source_text, translated_text, created_at
FROM mod_ai_translations;
