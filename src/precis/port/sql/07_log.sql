-- Legacy namespaces preserve module event names without pretending they were
-- emitted by the new writers. Snapshot text lives only in version records.
LOCK TABLE public.ref_events, public.chunk_events, public.revisions,
    public.chunk_corrections, public.links IN SHARE MODE;

CREATE TABLE port.log_source AS
SELECT 'ref_events'::text AS source, e.event_id AS old_id, r.id AS record,
    coalesce(t.kind, 'missing') AS kind, 'legacy.ref.' || e.event AS event,
    coalesce(nullif(btrim(e.source), ''), 'unknown') AS actor, e.ts AS at,
    jsonb_build_object('old_id', e.event_id, 'payload', e.payload,
        'duration_ms', e.duration_ms, 'cost_usd', e.cost_usd) AS payload
FROM public.ref_events e LEFT JOIN public.refs t ON t.ref_id = e.ref_id
LEFT JOIN core.record r ON r.id = t.ref_id AND t.kind <> 'job'
UNION ALL
SELECT 'chunk_events', e.event_id, r.id, coalesce(t.kind, 'missing'),
    'legacy.chunk.' || e.event_kind,
    coalesce(port.identity(e.source->'writer'), port.author(e.source, NULL)), e.ts,
    jsonb_build_object('old_id', e.event_id, 'old_chunk_id', e.chunk_id,
        'content_sha', e.content_sha, 'source', e.source,
        'previous_record', v.new_id) || CASE WHEN v.new_id IS NULL AND e.prev_text IS NOT NULL
            THEN jsonb_build_object('prev_text', e.prev_text) ELSE '{}'::jsonb END
FROM public.chunk_events e LEFT JOIN public.chunks c ON c.chunk_id = e.chunk_id
LEFT JOIN public.refs t ON t.ref_id = c.ref_id
LEFT JOIN port.piece p ON p.old_id = e.chunk_id
LEFT JOIN core.record r ON r.id = p.new_id
LEFT JOIN port.version v ON v.source = 'chunk_event' AND v.old_id = e.event_id
UNION ALL
SELECT 'revisions', h.revision_id, r.id,
    CASE WHEN h.target_kind = 'ref' THEN coalesce(t.kind, 'missing') ELSE 'link' END,
    'legacy.revision.' || h.event, coalesce(nullif(btrim(h.actor), ''), 'unknown'), h.at,
    jsonb_build_object('old_id', h.revision_id, 'target_kind', h.target_kind,
        'target_id', h.target_id, 'xact', h.xact, 'model', h.model,
        'reason', h.reason, 'prev_sha', h.prev_sha, 'new_sha', h.new_sha,
        'trust_acts', h.trust_acts, 'writer', h.writer, 'previous_record', v.new_id,
        'previous_fields', CASE WHEN h.target_kind = 'ref'
            THEN h.prev_state - ARRAY['title','text','meta','chunks'] END,
        'previous_link', CASE WHEN h.target_kind = 'link' THEN h.prev_state END)
FROM public.revisions h
LEFT JOIN public.refs t ON h.target_kind = 'ref' AND t.ref_id = h.target_id
LEFT JOIN public.links l ON h.target_kind = 'link' AND l.link_id = h.target_id
LEFT JOIN port.piece p ON p.old_id = coalesce(l.src_chunk_id,
    CASE WHEN h.target_kind = 'link' THEN (h.prev_state->>'src_chunk_id')::bigint END)
LEFT JOIN port.thing_source thing ON thing.ref_id = CASE WHEN h.target_kind = 'ref' THEN t.ref_id
    ELSE coalesce(l.src_ref_id, (h.prev_state->>'src_ref_id')::bigint) END
LEFT JOIN core.record r ON r.id = CASE WHEN h.target_kind = 'ref' THEN thing.ref_id
    ELSE coalesce(p.new_id, CASE WHEN l.src_chunk_id IS NULL
        AND h.prev_state->>'src_chunk_id' IS NULL THEN thing.ref_id END) END
LEFT JOIN port.version v ON v.source = 'ref_revision' AND v.old_id = h.revision_id
UNION ALL
SELECT 'chunk_corrections', c.id, r.id, coalesce(t.kind, 'missing'),
    'legacy.correction', coalesce(nullif(btrim(c.created_by), ''), 'unknown'), c.created_at,
    jsonb_build_object('old_id', c.id, 'old_ref_id', c.ref_id, 'old_chunk_id', c.chunk_id,
        'page', c.page, 'extracted_span', c.extracted_span, 'corrected_span', c.corrected_span,
        'tier', c.tier, 'reader', c.reader, 'approved_by', c.approved_by,
        'source_file', c.source_file, 'note', c.note)
FROM public.chunk_corrections c LEFT JOIN public.refs t ON t.ref_id = c.ref_id
LEFT JOIN port.piece p ON p.old_id = c.chunk_id
LEFT JOIN core.record r ON r.id = CASE WHEN c.chunk_id IS NOT NULL THEN p.new_id
    WHEN t.kind <> 'job' THEN t.ref_id END;
ALTER TABLE port.log_source ADD PRIMARY KEY(source, old_id);
CREATE INDEX log_source_record_idx ON port.log_source(record);

-- Correction attribution is not a content author. Register it here rather
-- than changing the checksum of an already completed registry step.
INSERT INTO core.actor(slug)
SELECT DISTINCT actor FROM port.log_source WHERE record IS NOT NULL
ON CONFLICT (slug) DO NOTHING;
INSERT INTO core.event(record, event, actor, at, payload)
SELECT record, event, actor, at, payload FROM port.log_source
WHERE record IS NOT NULL ORDER BY at, source COLLATE "C", old_id;

-- port:check log_counts
SELECT 1 WHERE (SELECT count(*) FROM port.new_event) <>
    (SELECT count(*) FROM port.log_source WHERE record IS NOT NULL);
-- port:check source_counts
SELECT 1 WHERE (SELECT count(*) FROM port.log_source) <>
    (SELECT count(*) FROM public.ref_events) + (SELECT count(*) FROM public.chunk_events)
    + (SELECT count(*) FROM public.revisions) + (SELECT count(*) FROM public.chunk_corrections);
-- port:check log_references_and_names
SELECT e.id FROM core.event e LEFT JOIN core.record r ON r.id = e.record
LEFT JOIN core.actor a ON a.slug = e.actor
WHERE r.id IS NULL OR a.slug IS NULL OR e.event = '' OR e.run IS NOT NULL;
-- port:check log_version_references
SELECT e.id FROM core.event e LEFT JOIN core.record v ON v.id = (e.payload->>'previous_record')::bigint
WHERE e.payload->>'previous_record' IS NOT NULL AND v.id IS NULL;
-- port:check no_repeated_snapshot_text
SELECT e.id FROM core.event e WHERE e.event LIKE 'legacy.chunk.%'
    AND e.payload->>'previous_record' IS NOT NULL AND e.payload ? 'prev_text';
-- port:check no_work
SELECT record FROM port.new_work;
-- port:report
SELECT 'events ' || source, count(*) FROM port.log_source WHERE record IS NOT NULL GROUP BY source
UNION ALL SELECT 'omitted events ' || source || ' ' || kind, count(*)
    FROM port.log_source WHERE record IS NULL GROUP BY source, kind;
