-- Content clocks stay separate from maintenance clocks. Every state key
-- names a module, including the preserved legacy reader and keyword detail.
SET LOCAL TIME ZONE 'UTC';
LOCK TABLE public.refs, public.chunks, public.ref_reads, public.ref_body_bytes IN SHARE MODE;

CREATE TABLE port.state_source AS
SELECT r.id AS record, v.key, v.value, t.updated_at
FROM port.thing_source t JOIN core.record r ON r.id = t.ref_id
CROSS JOIN LATERAL (VALUES
    ('core.updated_at', to_jsonb(t.updated_at)),
    ('core.auto_refresh_days', to_jsonb(t.auto_refresh_days)),
    ('core.refreshed_at', to_jsonb(t.refreshed_at)),
    ('provenance.trust_origin', to_jsonb(t.trust_origin)),
    ('provenance.trust_confidence', to_jsonb(t.trust_confidence)),
    ('provenance.trust_write_version', to_jsonb(t.trust_write_version)),
    ('provenance.human_verified_at', to_jsonb(t.human_verified_at)),
    ('provenance.human_verified_by', to_jsonb(t.human_verified_by)),
    ('provenance.human_verified_note', to_jsonb(t.human_verified_note))
) v(key, value) WHERE v.value IS NOT NULL
UNION ALL
SELECT r.id, CASE
    WHEN k.key IN ('bib_parse_version','bib_retag_version','si_fetch','si_checked_at',
        'pdf_preview_refetch','markup_refetch','oa_requeued') THEN 'paper.'
    WHEN k.key IN ('last_relax','last_electronic','last_tc') THEN 'structure.'
    WHEN k.key = 'claim_review_required' THEN 'provenance.'
    WHEN k.key IN ('tick_count','asked_count','plan_tick_resume_streak') THEN 'quest.'
    WHEN k.key IN ('pipeline','dispatch','halt','breaker','llm_tier','llm_band_claimed_at',
        'llm_band_failures','last_parked_at','unpark_attempts') THEN 'factory.'
    ELSE 'core.' END || k.key, k.value, t.updated_at
FROM port.thing_source t JOIN core.record r ON r.id = t.ref_id
CROSS JOIN LATERAL jsonb_each(t.meta) k WHERE k.key = ANY(port.state_keys())
UNION ALL
SELECT p.new_id, 'derive.keywords_meta.' || c.chunk_id, c.keywords_meta,
    coalesce(r.edited_at, c.created_at)
FROM public.chunks c JOIN port.piece p ON p.old_id = c.chunk_id
JOIN core.record r ON r.id = p.new_id LEFT JOIN port.piece_left_out x ON x.old_id = c.chunk_id
WHERE c.keywords_meta IS NOT NULL AND x.old_id IS NULL
UNION ALL
SELECT p.new_id, 'derive.numerics.' || c.chunk_id, to_jsonb(c.numerics),
    coalesce(r.edited_at, c.created_at)
FROM public.chunks c JOIN port.piece p ON p.old_id = c.chunk_id
JOIN core.record r ON r.id = p.new_id LEFT JOIN port.piece_left_out x ON x.old_id = c.chunk_id
WHERE cardinality(c.numerics) > 0 AND x.old_id IS NULL
UNION ALL
SELECT p.new_id, 'search.legacy_no_index.' || c.chunk_id, c.meta->'no_index',
    coalesce(r.edited_at, c.created_at)
FROM public.chunks c JOIN port.piece p ON p.old_id = c.chunk_id
JOIN core.record r ON r.id = p.new_id LEFT JOIN port.piece_left_out x ON x.old_id = c.chunk_id
WHERE c.meta ? 'no_index' AND x.old_id IS NULL
UNION ALL
SELECT p.new_id, 'search.no_index', to_jsonb(bool_or(c.meta->'no_index' = 'true'::jsonb)),
    max(coalesce(r.edited_at, c.created_at))
FROM public.chunks c JOIN port.piece p ON p.old_id = c.chunk_id
JOIN core.record r ON r.id = p.new_id
WHERE c.meta ? 'no_index' AND p.destination IN ('record','folded') GROUP BY p.new_id
UNION ALL
SELECT r.id, 'core.body_bytes', to_jsonb(b.body_bytes), b.computed_at
FROM public.ref_body_bytes b JOIN port.thing_source t USING(ref_id)
JOIN core.record r ON r.id = t.ref_id
UNION ALL
SELECT r.id, 'core.ref_reads', jsonb_build_object('n_agent', b.n_agent, 'n_human', b.n_human,
    'last_agent_at', b.last_agent_at, 'last_human_at', b.last_human_at,
    'prev_agent_at', b.prev_agent_at, 'prev_human_at', b.prev_human_at,
    'last_agent_reader', b.last_agent_reader, 'last_human_reader', b.last_human_reader,
    'first_read_at', b.first_read_at),
    greatest(b.last_agent_at, b.last_human_at, b.first_read_at)
FROM public.ref_reads b JOIN port.thing_source t USING(ref_id)
JOIN core.record r ON r.id = t.ref_id;
ALTER TABLE port.state_source ADD PRIMARY KEY(record, key);
INSERT INTO core.state(record, key, value, updated_at)
SELECT record, key, value, updated_at FROM port.state_source;

-- Accesses measured exposure, while ref_reads measured focused opens. The
-- combined legacy total is retained, and the original reader split remains
-- in core.ref_reads state. Maxima prevent folded pieces moving clocks back.
CREATE TABLE port.attention_source AS
SELECT record, sum(reads)::bigint AS reads, max(read_at) AS read_at,
    max(seen_at) AS seen_at, max(dreamt_at) AS dreamt_at, max(watched_at) AS watched_at,
    max(recalled_at) AS recalled_at
FROM (
    SELECT p.new_id AS record, c.accesses::bigint AS reads,
        CASE WHEN c.accesses > 0 THEN c.last_seen END AS read_at,
        c.last_seen AS seen_at, c.last_dreamt AS dreamt_at, c.last_watched AS watched_at,
        NULL::timestamptz AS recalled_at
    FROM public.chunks c JOIN port.piece p ON p.old_id = c.chunk_id
    LEFT JOIN port.piece_left_out x ON x.old_id = c.chunk_id WHERE p.new_id IS NOT NULL AND x.old_id IS NULL
    UNION ALL
    SELECT r.id, coalesce(b.n_agent, 0) + coalesce(b.n_human, 0),
        greatest(t.last_viewed_at, b.last_agent_at, b.last_human_at),
        NULL, NULL, NULL, t.last_recalled_at
    FROM port.thing_source t JOIN core.record r ON r.id = t.ref_id
    LEFT JOIN public.ref_reads b ON b.ref_id = t.ref_id
    WHERE b.ref_id IS NOT NULL OR t.last_viewed_at IS NOT NULL OR t.last_recalled_at IS NOT NULL
) sources GROUP BY record;
ALTER TABLE port.attention_source ADD PRIMARY KEY(record);
INSERT INTO core.attention(record, reads, read_at, seen_at, dreamt_at, watched_at, recalled_at)
SELECT record, reads, read_at, seen_at, dreamt_at, watched_at, recalled_at FROM port.attention_source;

-- port:check state_counts_and_values
SELECT coalesce(s.record, e.record) FROM core.state s FULL JOIN port.state_source e
ON s.record = e.record AND s.key = e.key
WHERE s.record IS NULL OR e.record IS NULL OR s.value IS DISTINCT FROM e.value
    OR s.updated_at IS DISTINCT FROM e.updated_at;
-- port:check state_source_counts
SELECT 1 WHERE (SELECT count(*) FROM port.state_source) <>
    (SELECT coalesce(sum(4 + (auto_refresh_days IS NOT NULL)::integer + (refreshed_at IS NOT NULL)::integer
        + (human_verified_at IS NOT NULL)::integer + (human_verified_by IS NOT NULL)::integer
        + (human_verified_note IS NOT NULL)::integer), 0) FROM port.thing_source)
    + (SELECT count(*) FROM port.thing_source r CROSS JOIN LATERAL jsonb_each(r.meta) k
       WHERE k.key = ANY(port.state_keys()))
    + (SELECT coalesce(sum((c.keywords_meta IS NOT NULL)::integer + (cardinality(c.numerics) > 0)::integer
        + (c.meta ? 'no_index')::integer), 0) FROM public.chunks c
        JOIN port.piece p ON p.old_id = c.chunk_id LEFT JOIN port.piece_left_out x ON x.old_id = c.chunk_id
        WHERE p.new_id IS NOT NULL AND x.old_id IS NULL)
    + (SELECT count(DISTINCT p.new_id) FROM public.chunks c JOIN port.piece p ON p.old_id = c.chunk_id
       WHERE c.meta ? 'no_index' AND p.destination IN ('record','folded'))
    + (SELECT count(*) FROM public.ref_body_bytes b JOIN port.thing_source t USING(ref_id))
    + (SELECT count(*) FROM public.ref_reads b JOIN port.thing_source t USING(ref_id));
-- port:check attention_counts_and_values
SELECT coalesce(a.record, e.record) FROM core.attention a FULL JOIN port.attention_source e USING(record)
WHERE a.record IS NULL OR e.record IS NULL OR a.reads IS DISTINCT FROM e.reads
    OR a.read_at IS DISTINCT FROM e.read_at OR a.seen_at IS DISTINCT FROM e.seen_at
    OR a.dreamt_at IS DISTINCT FROM e.dreamt_at OR a.watched_at IS DISTINCT FROM e.watched_at
    OR a.recalled_at IS DISTINCT FROM e.recalled_at;
-- port:check state_writer_rules
SELECT s.record FROM core.state s LEFT JOIN core.record r ON r.id = s.record
WHERE r.id IS NULL OR s.key !~ '^[a-z][a-z0-9_-]*\..+$' OR s.value IS NULL;
-- port:check attention_writer_rules
SELECT a.record FROM core.attention a LEFT JOIN core.record r ON r.id = a.record
WHERE r.id IS NULL OR a.reads < 0;
-- port:check attention_totals
SELECT 1 WHERE (SELECT coalesce(sum(reads), 0) FROM core.attention) <>
    (SELECT coalesce(sum(c.accesses::bigint), 0) FROM public.chunks c
        JOIN port.piece p ON p.old_id = c.chunk_id LEFT JOIN port.piece_left_out x ON x.old_id = c.chunk_id
        WHERE p.new_id IS NOT NULL AND x.old_id IS NULL)
    + (SELECT coalesce(sum(b.n_agent + b.n_human), 0) FROM public.ref_reads b JOIN port.thing_source t USING(ref_id));
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:check no_legacy_events
SELECT id FROM core.event WHERE event LIKE 'legacy.%';
-- port:report
SELECT 'state ' || key, count(*) FROM core.state GROUP BY key
UNION ALL SELECT 'attention records', count(*) FROM core.attention
UNION ALL SELECT 'left out state things ' || reason || ' ' || kind, count(*) FROM port.left_out GROUP BY reason, kind
UNION ALL SELECT 'left out attention pieces ' || x.reason || ' chunks', count(*) FROM public.chunks c
    JOIN port.piece_left_out x ON x.old_id = c.chunk_id GROUP BY x.reason
UNION ALL SELECT 'left out piece state keys ' || x.reason || ' chunks',
    sum((c.keywords_meta IS NOT NULL)::integer + (cardinality(c.numerics) > 0)::integer
        + (c.meta ? 'no_index')::integer)
    FROM public.chunks c JOIN port.piece_left_out x ON x.old_id = c.chunk_id GROUP BY x.reason
UNION ALL SELECT 'left out read ledgers ' || x.reason || ' ref_reads', count(*) FROM public.ref_reads b
    JOIN port.left_out x USING(ref_id) GROUP BY x.reason
UNION ALL SELECT 'left out body-size ledgers ' || x.reason || ' ref_body_bytes', count(*) FROM public.ref_body_bytes b
    JOIN port.left_out x USING(ref_id) GROUP BY x.reason;
