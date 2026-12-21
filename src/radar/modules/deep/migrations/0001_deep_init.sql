-- Deep research requests (watcher inbox / #deep tags) and their processing state.

CREATE TABLE mod_deep_requests (
    id            INTEGER PRIMARY KEY,
    source        TEXT    NOT NULL CHECK (source IN ('inbox', 'brief')),
    source_ref    TEXT    NOT NULL,
    question      TEXT    NOT NULL,
    context_json  TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(context_json)),
    level         TEXT    NOT NULL DEFAULT 'standard'
                  CHECK (level IN ('express', 'standard', 'max')),
    status        TEXT    NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'done', 'failed')),
    result_path   TEXT,
    error         TEXT,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    UNIQUE (source, source_ref)
) STRICT;

CREATE INDEX idx_mod_deep_requests_status ON mod_deep_requests (status, id);

CREATE VIEW deep_requests_v1 AS
SELECT id, source, source_ref, question, context_json, level, status, result_path, error,
       created_at, updated_at
FROM mod_deep_requests;
