-- Processing module schema: documents, taxonomy matches, entities, versions, stories, trends.

CREATE TABLE mod_processing_topics (
    topic_id    TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    contour     TEXT NOT NULL,
    updated_at  TEXT NOT NULL
) STRICT;

CREATE TABLE mod_processing_documents (
    raw_item_id        INTEGER PRIMARY KEY REFERENCES raw_items(id) ON DELETE CASCADE,
    source_id          TEXT    NOT NULL REFERENCES sources(id) ON DELETE RESTRICT,
    processed_revision INTEGER NOT NULL CHECK (processed_revision >= 1),
    processed_at       TEXT    NOT NULL,
    effective_at       TEXT    NOT NULL,
    published_at       TEXT,
    title_clean        TEXT    NOT NULL DEFAULT '',
    clean_text         TEXT    NOT NULL DEFAULT '',
    language           TEXT    NOT NULL CHECK (language IN ('en', 'ru', 'other', 'unknown')),
    canonical_url      TEXT,
    url_hash           TEXT,
    title_hash         TEXT    NOT NULL,
    content_hash       TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_processing_documents_effective
    ON mod_processing_documents (effective_at DESC);
CREATE INDEX idx_mod_processing_documents_content_hash
    ON mod_processing_documents (content_hash);
CREATE INDEX idx_mod_processing_documents_source
    ON mod_processing_documents (source_id);

CREATE TABLE mod_processing_item_topics (
    raw_item_id      INTEGER NOT NULL REFERENCES mod_processing_documents(raw_item_id) ON DELETE CASCADE,
    topic_id         TEXT    NOT NULL REFERENCES mod_processing_topics(topic_id) ON DELETE RESTRICT,
    confidence       REAL    NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    matched_terms_json TEXT  NOT NULL DEFAULT '[]' CHECK (json_valid(matched_terms_json)),
    PRIMARY KEY (raw_item_id, topic_id)
) STRICT;

CREATE INDEX idx_mod_processing_item_topics_topic
    ON mod_processing_item_topics (topic_id, raw_item_id);

CREATE TABLE mod_processing_item_entities (
    raw_item_id INTEGER NOT NULL REFERENCES mod_processing_documents(raw_item_id) ON DELETE CASCADE,
    entity_key  TEXT    NOT NULL,
    entity_type TEXT    NOT NULL,
    display_name TEXT   NOT NULL,
    confidence  REAL    NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    PRIMARY KEY (raw_item_id, entity_key)
) STRICT;

CREATE INDEX idx_mod_processing_item_entities_key
    ON mod_processing_item_entities (entity_key, raw_item_id);

CREATE TABLE mod_processing_item_versions (
    raw_item_id  INTEGER NOT NULL REFERENCES mod_processing_documents(raw_item_id) ON DELETE CASCADE,
    product_key  TEXT    NOT NULL,
    product_name TEXT    NOT NULL,
    version      TEXT    NOT NULL,
    PRIMARY KEY (raw_item_id, product_key, version)
) STRICT;

CREATE INDEX idx_mod_processing_item_versions_product
    ON mod_processing_item_versions (product_key, version);

CREATE TABLE mod_processing_stories (
    id                   INTEGER PRIMARY KEY,
    state                TEXT    NOT NULL DEFAULT 'active'
                         CHECK (state IN ('active', 'archived')),
    title                TEXT    NOT NULL,
    primary_raw_item_id  INTEGER NOT NULL REFERENCES raw_items(id) ON DELETE RESTRICT,
    primary_topic_id     TEXT REFERENCES mod_processing_topics(topic_id) ON DELETE SET NULL,
    contour              TEXT,
    language             TEXT    NOT NULL,
    first_seen_at        TEXT    NOT NULL,
    last_seen_at         TEXT    NOT NULL,
    item_count           INTEGER NOT NULL CHECK (item_count >= 1),
    unique_item_count    INTEGER NOT NULL CHECK (unique_item_count >= 0),
    duplicate_count      INTEGER NOT NULL CHECK (duplicate_count >= 0),
    source_count         INTEGER NOT NULL CHECK (source_count >= 1),
    score                REAL    NOT NULL DEFAULT 0,
    velocity             REAL    NOT NULL DEFAULT 0,
    score_breakdown_json TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(score_breakdown_json)),
    created_at           TEXT    NOT NULL,
    updated_at           TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_processing_stories_last_seen
    ON mod_processing_stories (state, last_seen_at DESC);
CREATE INDEX idx_mod_processing_stories_topic
    ON mod_processing_stories (primary_topic_id);

CREATE TABLE mod_processing_story_items (
    raw_item_id  INTEGER PRIMARY KEY REFERENCES raw_items(id) ON DELETE CASCADE,
    story_id     INTEGER NOT NULL REFERENCES mod_processing_stories(id) ON DELETE CASCADE,
    similarity   REAL    NOT NULL CHECK (similarity >= 0 AND similarity <= 1),
    is_primary   INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    is_duplicate INTEGER NOT NULL DEFAULT 0 CHECK (is_duplicate IN (0, 1)),
    added_at     TEXT    NOT NULL
) STRICT;

CREATE INDEX idx_mod_processing_story_items_story
    ON mod_processing_story_items (story_id);

CREATE TABLE mod_processing_topic_scores (
    topic_id             TEXT    PRIMARY KEY REFERENCES mod_processing_topics(topic_id) ON DELETE CASCADE,
    computed_at          TEXT    NOT NULL,
    mentions_24h         INTEGER NOT NULL CHECK (mentions_24h >= 0),
    mentions_prev_24h    INTEGER NOT NULL CHECK (mentions_prev_24h >= 0),
    distinct_sources_24h INTEGER NOT NULL CHECK (distinct_sources_24h >= 0),
    baseline_mean        REAL    NOT NULL,
    baseline_std         REAL    NOT NULL,
    zscore               REAL    NOT NULL,
    velocity             REAL    NOT NULL,
    acceleration         REAL    NOT NULL,
    trend_score          REAL    NOT NULL
) STRICT;

CREATE TABLE mod_processing_topic_daily (
    topic_id         TEXT    NOT NULL REFERENCES mod_processing_topics(topic_id) ON DELETE CASCADE,
    day              TEXT    NOT NULL,
    mentions         INTEGER NOT NULL CHECK (mentions >= 0),
    distinct_sources INTEGER NOT NULL CHECK (distinct_sources >= 0),
    PRIMARY KEY (topic_id, day)
) STRICT;

CREATE INDEX idx_mod_processing_topic_daily_day
    ON mod_processing_topic_daily (day DESC);

CREATE TABLE mod_processing_meta (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL CHECK (json_valid(value_json)),
    updated_at TEXT NOT NULL
) STRICT;

CREATE VIEW processing_stories_v1 AS
SELECT
    s.id AS story_id,
    s.title,
    s.primary_raw_item_id,
    r.source_id AS primary_source_id,
    r.url AS primary_url,
    s.primary_topic_id,
    t.label AS primary_topic_label,
    s.contour,
    s.language,
    s.first_seen_at,
    s.last_seen_at,
    s.item_count,
    s.unique_item_count,
    s.duplicate_count,
    s.source_count,
    s.score,
    s.velocity,
    s.score_breakdown_json,
    s.updated_at
FROM mod_processing_stories AS s
JOIN raw_items AS r ON r.id = s.primary_raw_item_id
LEFT JOIN mod_processing_topics AS t ON t.topic_id = s.primary_topic_id
WHERE s.state = 'active';

CREATE VIEW processing_story_items_v1 AS
SELECT
    si.story_id,
    si.raw_item_id,
    si.similarity,
    si.is_primary,
    si.is_duplicate,
    r.source_id,
    r.url,
    COALESCE(d.title_clean, r.title) AS title,
    d.effective_at,
    d.published_at,
    d.language
FROM mod_processing_story_items AS si
JOIN mod_processing_stories AS s ON s.id = si.story_id AND s.state = 'active'
JOIN raw_items AS r ON r.id = si.raw_item_id
LEFT JOIN mod_processing_documents AS d ON d.raw_item_id = si.raw_item_id;

CREATE VIEW processing_topics_v1 AS
SELECT
    t.topic_id,
    t.label,
    t.contour,
    ts.computed_at,
    ts.mentions_24h,
    ts.mentions_prev_24h,
    ts.distinct_sources_24h,
    ts.baseline_mean,
    ts.baseline_std,
    ts.zscore,
    ts.velocity,
    ts.acceleration,
    ts.trend_score
FROM mod_processing_topics AS t
LEFT JOIN mod_processing_topic_scores AS ts ON ts.topic_id = t.topic_id;

CREATE VIEW processing_topic_daily_v1 AS
SELECT
    d.topic_id,
    t.label,
    t.contour,
    d.day,
    d.mentions,
    d.distinct_sources
FROM mod_processing_topic_daily AS d
JOIN mod_processing_topics AS t ON t.topic_id = d.topic_id;
