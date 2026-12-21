-- Samari learning module: knowledge map state, generated lessons and checkbox reactions.

CREATE TABLE mod_samari_concepts (
    concept_id     TEXT    PRIMARY KEY,
    domain         TEXT    NOT NULL,
    title          TEXT    NOT NULL,
    prereqs_json   TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(prereqs_json)),
    difficulty     INTEGER NOT NULL DEFAULT 1 CHECK (difficulty >= 1 AND difficulty <= 5),
    state          TEXT    NOT NULL DEFAULT 'unknown'
                   CHECK (state IN ('unknown', 'read', 'known')),
    needs_review   INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0, 1)),
    last_lesson_at TEXT,
    updated_at     TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_samari_concepts_domain ON mod_samari_concepts (domain, state);

CREATE TABLE mod_samari_lessons (
    id               INTEGER PRIMARY KEY,
    kind             TEXT    NOT NULL CHECK (kind IN ('lesson', 'lab', 'review')),
    lesson_date      TEXT    NOT NULL,
    week_iso         TEXT    NOT NULL DEFAULT '',
    title            TEXT    NOT NULL,
    note_path        TEXT    NOT NULL UNIQUE,
    concept_ids_json TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(concept_ids_json)),
    model            TEXT,
    cost_usd         REAL    NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    created_at       TEXT    NOT NULL,
    UNIQUE (kind, lesson_date)
) STRICT;

CREATE INDEX idx_mod_samari_lessons_date ON mod_samari_lessons (lesson_date DESC, id DESC);

CREATE TABLE mod_samari_reactions (
    note_path        TEXT NOT NULL,
    reaction         TEXT NOT NULL CHECK (reaction IN ('knew', 'new', 'hard', 'easy')),
    concept_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(concept_ids_json)),
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (note_path, reaction)
) STRICT;

CREATE VIEW samari_concepts_v1 AS
SELECT concept_id, domain, title, prereqs_json, difficulty, state, needs_review,
       last_lesson_at, updated_at
FROM mod_samari_concepts;

CREATE VIEW samari_lessons_v1 AS
SELECT id, kind, lesson_date, week_iso, title, note_path, concept_ids_json, model,
       cost_usd, created_at
FROM mod_samari_lessons;
