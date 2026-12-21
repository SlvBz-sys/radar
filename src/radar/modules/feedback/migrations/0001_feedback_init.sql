-- Feedback module: reactions parsed from user notes and derived topic/source weights.

CREATE TABLE mod_feedback_reactions (
    note_path  TEXT NOT NULL,
    item_ref   TEXT NOT NULL,
    tag        TEXT NOT NULL CHECK (tag IN ('up', 'noise', 'follow')),
    kind       TEXT NOT NULL CHECK (kind IN ('up', 'noise', 'follow')),
    story_key  TEXT,
    story_id   INTEGER,
    title      TEXT NOT NULL,
    url        TEXT,
    source_id  TEXT,
    topic_id   TEXT,
    contour    TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (note_path, item_ref, tag)
) STRICT;

CREATE INDEX idx_mod_feedback_reactions_story ON mod_feedback_reactions (story_key);
CREATE INDEX idx_mod_feedback_reactions_tag ON mod_feedback_reactions (tag);

CREATE TABLE mod_feedback_topic_weights (
    topic_id    TEXT    PRIMARY KEY,
    up_count    INTEGER NOT NULL DEFAULT 0 CHECK (up_count >= 0),
    noise_count INTEGER NOT NULL DEFAULT 0 CHECK (noise_count >= 0),
    follow_count INTEGER NOT NULL DEFAULT 0 CHECK (follow_count >= 0),
    weight      REAL    NOT NULL CHECK (weight > 0),
    updated_at  TEXT    NOT NULL
) STRICT;

CREATE TABLE mod_feedback_source_weights (
    source_id    TEXT    PRIMARY KEY,
    up_count     INTEGER NOT NULL DEFAULT 0 CHECK (up_count >= 0),
    noise_count  INTEGER NOT NULL DEFAULT 0 CHECK (noise_count >= 0),
    follow_count INTEGER NOT NULL DEFAULT 0 CHECK (follow_count >= 0),
    weight       REAL    NOT NULL CHECK (weight > 0),
    updated_at   TEXT    NOT NULL
) STRICT;

CREATE VIEW feedback_reactions_v1 AS
SELECT note_path, item_ref, tag, kind, story_key, story_id, title, url, source_id, topic_id,
       contour, updated_at
FROM mod_feedback_reactions;

CREATE VIEW feedback_topic_weights_v1 AS
SELECT topic_id, up_count, noise_count, follow_count, weight, updated_at
FROM mod_feedback_topic_weights;

CREATE VIEW feedback_source_weights_v1 AS
SELECT source_id, up_count, noise_count, follow_count, weight, updated_at
FROM mod_feedback_source_weights;
