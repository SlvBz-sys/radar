-- Stack module schema: user inventory and derived alerts for the brief.

CREATE TABLE mod_stack_items (
    item_key     TEXT PRIMARY KEY,
    contour      TEXT NOT NULL,
    name         TEXT NOT NULL,
    version      TEXT,
    track_json   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(track_json)),
    aliases_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(aliases_json)),
    eol_product  TEXT,
    source_file  TEXT NOT NULL,
    updated_at   TEXT NOT NULL
) STRICT;

CREATE INDEX idx_mod_stack_items_contour ON mod_stack_items (contour);

CREATE TABLE mod_stack_alerts (
    id                INTEGER PRIMARY KEY,
    item_key          TEXT    NOT NULL REFERENCES mod_stack_items(item_key) ON DELETE CASCADE,
    contour           TEXT    NOT NULL,
    kind              TEXT    NOT NULL
                      CHECK (kind IN ('release', 'patch', 'regression', 'deprecation', 'eol')),
    severity          TEXT    NOT NULL CHECK (severity IN ('act', 'plan', 'info')),
    title             TEXT    NOT NULL,
    url               TEXT,
    reason            TEXT    NOT NULL,
    installed_version TEXT,
    candidate_version TEXT,
    raw_item_id       INTEGER REFERENCES raw_items(id) ON DELETE SET NULL,
    published_at      TEXT,
    detected_at       TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_stack_alerts_item ON mod_stack_alerts (item_key, severity);
CREATE INDEX idx_mod_stack_alerts_priority
    ON mod_stack_alerts (severity, published_at DESC, id);

CREATE VIEW stack_alerts_v1 AS
SELECT
    a.id AS alert_id,
    a.item_key,
    i.name AS item_name,
    i.version AS item_version,
    a.contour,
    a.kind,
    a.severity,
    a.title,
    a.url,
    a.reason,
    a.installed_version,
    a.candidate_version,
    a.raw_item_id,
    a.published_at,
    a.detected_at
FROM mod_stack_alerts AS a
JOIN mod_stack_items AS i ON i.item_key = a.item_key;

CREATE VIEW stack_patches_v1 AS
SELECT
    a.id AS alert_id,
    a.item_key,
    i.name AS item_name,
    i.version AS item_version,
    a.contour,
    a.kind,
    a.severity,
    a.title,
    a.url,
    a.reason,
    a.raw_item_id,
    a.published_at
FROM mod_stack_alerts AS a
JOIN mod_stack_items AS i ON i.item_key = a.item_key
WHERE a.kind = 'patch';
