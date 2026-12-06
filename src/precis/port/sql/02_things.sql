-- Reserve every old id through row maxima and sequence high-water marks.
-- No source sequence is advanced.
LOCK TABLE public.refs, public.chunks, public.revisions, public.ref_events,
    public.chunk_events, public.chunk_supersede IN SHARE MODE;
CREATE TABLE port.setting(key text PRIMARY KEY, value bigint NOT NULL);
INSERT INTO port.setting(key, value)
SELECT 'id_floor', greatest(
    (SELECT last_value FROM public.refs_ref_id_seq),
    (SELECT last_value FROM public.chunks_chunk_id_seq),
    coalesce((SELECT max(ref_id) FROM public.refs), 0),
    coalesce((SELECT max(chunk_id) FROM public.chunks), 0)
);
INSERT INTO port.setting(key, value)
SELECT 'highest_old_job', coalesce(max(ref_id), 0) FROM public.refs WHERE kind = 'job';
SELECT pg_catalog.setval('core.record_id_seq', greatest(
    (SELECT value FROM port.setting WHERE key = 'id_floor'),
    (SELECT last_value FROM core.record_id_seq), 1), true);

-- Flatten retired things' redirects, stopping at the first live thing even
-- if it names its own successor. A cycle or absent/excluded successor is a failed check,
-- not an invitation to erase the old redirect or fabricate its destination.
CREATE TABLE port.ref_successor(old_id bigint PRIMARY KEY, new_id bigint NOT NULL);
WITH RECURSIVE walk(old_id, new_id, path) AS (
    SELECT ref_id, port.successor_id(meta), ARRAY[ref_id]
    FROM port.thing_source WHERE retired_at IS NOT NULL AND port.successor_id(meta) IS NOT NULL
    UNION ALL
    SELECT w.old_id, port.successor_id(r.meta), w.path || w.new_id
    FROM walk w JOIN port.thing_source r ON r.ref_id = w.new_id
    WHERE r.retired_at IS NOT NULL AND port.successor_id(r.meta) IS NOT NULL AND NOT w.new_id = ANY(w.path)
)
INSERT INTO port.ref_successor(old_id, new_id)
SELECT w.old_id, w.new_id FROM walk w JOIN port.thing_source r ON r.ref_id = w.new_id
WHERE r.retired_at IS NULL OR port.successor_id(r.meta) IS NULL;

-- Only content audit contributes an edit clock. updated_at alone can describe
-- refresh/state maintenance; comments, tags and attention are not content edits.
CREATE VIEW port.ref_edits AS
SELECT DISTINCT ON (id) id, at, actor FROM (
    SELECT target_id AS id, at, coalesce(port.identity(writer), nullif(btrim(actor), '')) AS actor, revision_id AS serial
    FROM public.revisions WHERE target_kind = 'ref' AND event = 'edited'
    UNION ALL
    SELECT ref_id, ts, nullif(btrim(source), ''), event_id
    FROM public.ref_events WHERE event IN ('title_changed','meta_patched')
    UNION ALL
    SELECT c.ref_id, e.ts, port.author(e.source, NULL), e.event_id
    FROM public.chunk_events e JOIN port.chunk_source c USING(chunk_id)
    WHERE c.destination = 'folded' AND e.event_kind = 'edited'
      AND e.source->>'derived' IS DISTINCT FROM 'true'
) edits ORDER BY id, at DESC, serial DESC;

WITH content AS (
    SELECT r.ref_id, r.kind, r.title, b.text,
        nullif(coalesce(port.ref_data(r.meta, r.retired_at), '{}'::jsonb) ||
            CASE WHEN b.fields IS NOT NULL THEN jsonb_build_object('body_fields', b.fields)
                 ELSE '{}'::jsonb END, '{}'::jsonb) AS data,
        b.tokens, r.parent_id, r.owner_login, r.created_at,
        port.author(r.meta, r.set_by) AS created_by,
        CASE WHEN e.at > r.created_at THEN e.at END AS edited_at,
        CASE WHEN e.at > r.created_at THEN coalesce(e.actor, 'unknown') END AS edited_by,
        r.retired_at, s.new_id AS replaced_by
    FROM port.thing_source r LEFT JOIN port.body b USING(ref_id)
    LEFT JOIN port.ref_edits e ON e.id = r.ref_id
    LEFT JOIN port.ref_successor s ON s.old_id = r.ref_id
)
INSERT INTO core.record(id, type, title, text, data, hash, tokens, parent, owner,
    created_at, created_by, edited_at, edited_by, retired_at, replaced_by)
SELECT ref_id, kind, title, text, data, core._record_hash(kind, title, text, data, NULL),
    tokens, parent_id, owner_login, created_at, created_by, edited_at, edited_by,
    retired_at, replaced_by FROM content;

-- port:check counts_per_type
WITH expected AS (SELECT kind, count(*) AS n FROM port.thing_source GROUP BY kind),
actual AS (SELECT type, count(*) AS n FROM port.copied_record WHERE root IS NULL GROUP BY type)
SELECT coalesce(e.kind, a.type) FROM expected e FULL JOIN actual a ON a.type = e.kind
WHERE e.n IS DISTINCT FROM a.n;
-- port:check redirects
SELECT ref_id FROM port.thing_source r LEFT JOIN port.ref_successor s ON s.old_id = r.ref_id
WHERE r.retired_at IS NOT NULL AND port.successor_id(r.meta) IS NOT NULL AND s.new_id IS NULL;
-- port:check body_fields_collision
SELECT r.ref_id FROM port.thing_source r JOIN port.body b USING(ref_id)
WHERE b.fields IS NOT NULL AND r.meta ? 'body_fields';
-- port:check pointers
SELECT r.id FROM core.record r
WHERE (r.root IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.root))
   OR (r.parent IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.parent))
   OR (r.replaced_by IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.replaced_by));
-- port:check replacement_one_hop
SELECT r.id FROM core.record r JOIN core.record t ON t.id = r.replaced_by WHERE t.replaced_by IS NOT NULL;
-- port:check hashes
SELECT id FROM core.record WHERE hash IS DISTINCT FROM core._record_hash(type, title, text, data, blob);
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'things ' || type, count(*) FROM core.record GROUP BY type
UNION ALL SELECT 'live things naming a successor ' || kind,
    count(*) FILTER (WHERE retired_at IS NULL AND port.successor_id(meta) IS NOT NULL)
    FROM port.thing_source GROUP BY kind
UNION ALL SELECT 'omitted things ' || kind, count(*) FROM public.refs
    WHERE kind = 'job' GROUP BY kind;
