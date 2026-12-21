-- Brief journal: which stories were placed into each daily note (for feedback mapping).

CREATE TABLE mod_brief_items (
    id         INTEGER PRIMARY KEY,
    note_path  TEXT    NOT NULL,
    date_iso   TEXT    NOT NULL,
    section    TEXT    NOT NULL CHECK (section IN ('ai', 'contour', 'weak')),
    story_key  TEXT    NOT NULL,
    story_id   INTEGER NOT NULL,
    title      TEXT    NOT NULL,
    url        TEXT,
    source_id  TEXT    NOT NULL,
    topic_id   TEXT,
    contour    TEXT,
    created_at TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_brief_items_note ON mod_brief_items (note_path);
CREATE INDEX idx_mod_brief_items_story_key ON mod_brief_items (story_key);
