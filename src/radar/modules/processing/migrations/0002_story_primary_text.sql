-- Add the cleaned primary document text to the public story view for downstream briefs.

DROP VIEW processing_stories_v1;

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
    s.updated_at,
    d.clean_text AS primary_text
FROM mod_processing_stories AS s
JOIN raw_items AS r ON r.id = s.primary_raw_item_id
LEFT JOIN mod_processing_topics AS t ON t.topic_id = s.primary_topic_id
LEFT JOIN mod_processing_documents AS d ON d.raw_item_id = s.primary_raw_item_id
WHERE s.state = 'active';
