-- The map includes folded bodies, deferred summaries and explicit exclusions,
-- so every later copy joins through one route rather than guessing by id.
LOCK TABLE public.refs, public.chunks, public.revisions, public.chunk_events,
    public.chunk_supersede IN SHARE MODE;
INSERT INTO port.piece(old_id, new_id, destination)
SELECT c.chunk_id,
    CASE WHEN c.destination = 'skipped' THEN NULL
         WHEN c.destination IN ('folded','summary') THEN c.ref_id
         WHEN EXISTS (SELECT 1 FROM public.refs r WHERE r.ref_id = c.chunk_id)
         THEN nextval('core.record_id_seq') ELSE c.chunk_id END,
    c.destination FROM port.chunk_source c ORDER BY c.chunk_id;

CREATE TABLE port.piece_successor(old_id bigint PRIMARY KEY, new_id bigint NOT NULL, at timestamptz NOT NULL);
WITH RECURSIVE walk(old_id, new_id, at, path) AS (
    SELECT old_chunk_id, new_chunk_id, created_at, ARRAY[old_chunk_id] FROM public.chunk_supersede
    UNION ALL
    SELECT w.old_id, s.new_chunk_id, w.at, w.path || w.new_id
    FROM walk w JOIN public.chunk_supersede s ON s.old_chunk_id = w.new_id
    WHERE NOT w.new_id = ANY(w.path)
)
INSERT INTO port.piece_successor(old_id, new_id, at)
SELECT old_id, new_id, at FROM walk w
WHERE NOT EXISTS (SELECT 1 FROM public.chunk_supersede s WHERE s.old_chunk_id = w.new_id);

-- Redirect-only ids have no saved text; they are aliases, never invented
-- version rows. Surviving old rows retain their text as actual versions.
INSERT INTO port.piece(old_id, new_id, destination)
SELECT s.old_id, p.new_id, CASE WHEN p.new_id IS NULL THEN 'skipped' ELSE 'alias' END
FROM port.piece_successor s JOIN port.piece p ON p.old_id = s.new_id
WHERE NOT EXISTS (SELECT 1 FROM port.piece old WHERE old.old_id = s.old_id);

CREATE VIEW port.piece_edits AS
SELECT DISTINCT ON (chunk_id) chunk_id, ts, source
FROM public.chunk_events WHERE event_kind = 'edited' AND source->>'derived' IS DISTINCT FROM 'true'
ORDER BY chunk_id, ts DESC, event_id DESC;
CREATE VIEW port.piece_creators AS
SELECT DISTINCT ON (chunk_id) chunk_id, port.author(source, NULL) AS actor
FROM public.chunk_events WHERE event_kind = 'created'
ORDER BY chunk_id, ts, event_id;

CREATE VIEW port.piece_content AS
WITH positioned AS (
    SELECT c.*, row_number() OVER (PARTITION BY ref_id, parent_chunk_id
        ORDER BY pos COLLATE "C", chunk_id)::double precision AS rank
    FROM port.chunk_source c WHERE pos IS NOT NULL
), content AS (
    SELECT p.new_id AS id,
        CASE WHEN c.chunk_kind IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence')
                  AND c.root_type IN ('memory','todo','gripe','finding')
             THEN root.type ELSE c.new_type END AS type,
        CASE WHEN c.chunk_kind IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence')
                  AND c.root_type IN ('memory','todo','gripe','finding')
             THEN NULL ELSE c.ref_id END AS root,
        parent.new_id AS parent, coalesce(ordered.rank, c.ord::double precision) AS pos,
        c.text, port.chunk_data(c.meta, c.block_ids, c.section_path, c.page_first, c.page_last) AS data,
        c.token_count AS tokens, root.owner, c.created_at,
        coalesce(nullif(port.author(c.meta, NULL), 'unknown'), nullif(creator.actor, 'unknown'),
            nullif(btrim(c.set_by), ''), root.created_by) AS created_by,
        CASE WHEN e.ts > c.created_at THEN e.ts END AS edited_at,
        CASE WHEN e.ts > c.created_at THEN port.author(e.source, e.source->>'actor') END AS edited_by,
        coalesce(c.retired_at, root.retired_at, s.at) AS retired_at,
        CASE WHEN c.chunk_kind IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence')
                  AND c.root_type IN ('memory','todo','gripe','finding')
             THEN coalesce(root.replaced_by, root.id) ELSE successor.new_id END AS replaced_by,
        s.old_id IS NOT NULL OR (c.chunk_kind IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence')
                  AND c.root_type IN ('memory','todo','gripe','finding')) AS version
    FROM port.chunk_source c JOIN port.piece p ON p.old_id = c.chunk_id
    JOIN core.record root ON root.id = c.ref_id
    LEFT JOIN positioned ordered ON ordered.chunk_id = c.chunk_id
    LEFT JOIN port.piece parent ON parent.old_id = c.parent_chunk_id
    LEFT JOIN port.piece_edits e ON e.chunk_id = c.chunk_id
    LEFT JOIN port.piece_creators creator ON creator.chunk_id = c.chunk_id
    LEFT JOIN port.piece_successor s ON s.old_id = c.chunk_id
    LEFT JOIN port.piece successor ON successor.old_id = s.new_id
    WHERE c.destination = 'record'
)
SELECT * FROM content;

INSERT INTO core.record(id, type, root, parent, pos, text, data, hash, tokens, owner,
    created_at, created_by, edited_at, edited_by, retired_at, replaced_by, version)
SELECT id, type, root, parent, pos, text, data, core._record_hash(type, NULL, text, data, NULL),
    tokens, owner, created_at, created_by, edited_at, edited_by, retired_at, replaced_by, version
FROM port.piece_content;

-- In-place draft edits saved text, but not the old metadata or position.
-- Keep the known previous text. A preceding content event supplies its
-- author/time; the first state belongs to the original creator.
CREATE VIEW port.chunk_history AS
SELECT e.*, lag(e.ts) OVER previous AS previous_at,
    lag(e.source) OVER previous AS previous_source
FROM public.chunk_events e JOIN port.chunk_source c USING(chunk_id)
WHERE c.destination = 'record' AND e.event_kind = 'edited' AND e.prev_text IS NOT NULL
WINDOW previous AS (PARTITION BY e.chunk_id ORDER BY e.ts, e.event_id);

INSERT INTO port.version(source, old_id, new_id)
SELECT 'chunk_event', event_id, nextval('core.record_id_seq') FROM port.chunk_history ORDER BY event_id;

WITH content AS (
    SELECT v.new_id, live.type, live.root, h.prev_text AS text,
        live.owner, live.created_at, live.created_by,
        h.previous_at AS edited_at,
        CASE WHEN h.previous_at IS NOT NULL THEN port.author(h.previous_source, h.previous_source->>'actor') END AS edited_by,
        h.ts AS retired_at, coalesce(live.replaced_by, live.id) AS replaced_by
    FROM port.chunk_history h JOIN port.version v ON v.source = 'chunk_event' AND v.old_id = h.event_id
    JOIN port.piece p ON p.old_id = h.chunk_id JOIN core.record live ON live.id = p.new_id
)
INSERT INTO core.record(id, type, root, text, hash, owner, created_at, created_by,
    edited_at, edited_by, retired_at, replaced_by, version)
SELECT new_id, type, root, text, core._record_hash(type, NULL, text, NULL, NULL), owner,
    created_at, created_by, edited_at, edited_by, retired_at, replaced_by, true FROM content;

-- Body replacements also saved deleted chunks inside the ref revision.
-- These snapshots often contain only id, kind, ordinal and text. If no
-- piece successor survives, the document is the only known live successor;
-- do not guess that a later chunk at the same ordinal is the same passage.
CREATE VIEW port.saved_body AS
SELECT h.revision_id, h.target_id, h.at, p,
    (p->>'chunk_id')::bigint AS old_id,
    m.new_type,
    coalesce(live.replaced_by, live.id) AS live_root
FROM port.ref_history h CROSS JOIN LATERAL port.saved_chunks(h.prev_state) p
JOIN port.type_map m ON m.source = 'piece' AND m.old_type = p->>'chunk_kind'
JOIN core.record live ON live.id = h.target_id
WHERE NOT ((h.prev_state->>'kind') IN ('memory','todo','gripe','finding') AND
    p->>'chunk_kind' IN ('memory_body','todo_body','gripe_body','finding_body','fc_claim','fc_evidence'));

INSERT INTO port.version(source, old_id, new_id)
SELECT 'body_revision:' || revision_id, old_id, nextval('core.record_id_seq')
FROM port.saved_body ORDER BY revision_id, old_id;

WITH content AS (
    SELECT v.new_id, s.new_type AS type, s.target_id AS root,
        (s.p->>'ord')::double precision AS pos, s.p->>'text' AS text,
        s.at, coalesce(target.replaced_by, target.id, s.live_root) AS replaced_by
    FROM port.saved_body s JOIN port.version v
        ON v.source = 'body_revision:' || s.revision_id AND v.old_id = s.old_id
    LEFT JOIN port.piece p ON p.old_id = s.old_id
    LEFT JOIN core.record target ON target.id = p.new_id
)
INSERT INTO core.record(id, type, root, pos, text, hash, created_at, created_by, retired_at, replaced_by, version)
SELECT new_id, type, root, pos, text, core._record_hash(type, NULL, text, NULL, NULL),
    at, 'unknown', at, replaced_by, true FROM content;

-- Keep the newest saved occurrence addressable when the original row and
-- its redirect are both gone. Older snapshots remain in port.version.
INSERT INTO port.piece(old_id, new_id, destination)
SELECT DISTINCT ON (s.old_id) s.old_id, v.new_id, 'record'
FROM port.saved_body s JOIN port.version v ON v.source = 'body_revision:' || s.revision_id AND v.old_id = s.old_id
WHERE NOT EXISTS (SELECT 1 FROM port.piece p WHERE p.old_id = s.old_id)
ORDER BY s.old_id, s.at DESC, s.revision_id DESC;

-- A terminal may itself have survived only in a saved body snapshot.
-- Resolve such redirects after historical maps exist, before checking them.
INSERT INTO port.piece(old_id, new_id, destination)
SELECT s.old_id, p.new_id, CASE WHEN p.new_id IS NULL THEN 'skipped' ELSE 'alias' END
FROM port.piece_successor s JOIN port.piece p ON p.old_id = s.new_id
WHERE NOT EXISTS (SELECT 1 FROM port.piece old WHERE old.old_id = s.old_id);
UPDATE core.record AS record
SET replaced_by = coalesce(target.replaced_by, target.id),
    retired_at = coalesce(record.retired_at, successor.at), version = true
FROM port.piece_successor successor
JOIN port.piece old ON old.old_id = successor.old_id
JOIN port.piece new ON new.old_id = successor.new_id
JOIN core.record target ON target.id = new.new_id
WHERE record.id = old.new_id AND old.destination = 'record'
  AND old.new_id <> new.new_id;
UPDATE core.record AS record SET parent = nullif(parent.new_id, c.ref_id)
FROM port.chunk_source c JOIN port.piece child ON child.old_id = c.chunk_id
JOIN port.piece parent ON parent.old_id = c.parent_chunk_id
WHERE record.id = child.new_id AND c.destination = 'record';

SELECT pg_catalog.setval('core.record_id_seq', greatest(
    (SELECT last_value FROM core.record_id_seq),
    coalesce((SELECT max(id) FROM core.record), 1),
    (SELECT value FROM port.setting WHERE key = 'id_floor')), true);

-- port:check counts_per_type
WITH expected AS (SELECT type, count(*) AS n FROM port.piece_content GROUP BY type),
actual AS (SELECT r.type, count(*) AS n FROM port.chunk_source c JOIN port.piece p ON p.old_id = c.chunk_id
    JOIN core.record r ON r.id = p.new_id WHERE c.destination = 'record' GROUP BY r.type)
SELECT coalesce(e.type, a.type) FROM expected e FULL JOIN actual a USING(type) WHERE e.n IS DISTINCT FROM a.n;
-- port:check thing_counts_per_type
WITH expected AS (SELECT kind, count(*) AS n FROM port.thing_source GROUP BY kind),
actual AS (SELECT type, count(*) AS n FROM port.copied_record WHERE root IS NULL AND NOT version GROUP BY type)
SELECT coalesce(e.kind, a.type) FROM expected e FULL JOIN actual a ON a.type = e.kind
WHERE e.n IS DISTINCT FROM a.n;
-- port:check old_piece_once
SELECT c.chunk_id FROM public.chunks c LEFT JOIN port.piece p ON p.old_id = c.chunk_id
WHERE p.old_id IS NULL;
-- port:check skipped_map
SELECT p.old_id FROM port.piece p JOIN port.chunk_source c ON c.chunk_id = p.old_id
WHERE (c.destination = 'skipped') IS DISTINCT FROM (p.new_id IS NULL);
-- port:check mapped_targets
SELECT p.old_id FROM port.piece p LEFT JOIN core.record r ON r.id = p.new_id
WHERE p.new_id IS NOT NULL AND r.id IS NULL;
-- port:check piece_parents
SELECT c.chunk_id FROM port.chunk_source c LEFT JOIN port.piece p ON p.old_id = c.parent_chunk_id
WHERE c.destination = 'record' AND c.parent_chunk_id IS NOT NULL AND p.new_id IS NULL;
-- port:check redirects
SELECT s.old_chunk_id FROM public.chunk_supersede s
LEFT JOIN port.piece_successor flat ON flat.old_id = s.old_chunk_id
LEFT JOIN port.piece p ON p.old_id = flat.new_id
WHERE (flat.old_id IS NULL OR p.old_id IS NULL)
AND NOT EXISTS (SELECT 1 FROM public.refs r WHERE r.ref_id = s.src_ref_id AND r.kind = 'job');
-- port:check redirect_origins
SELECT s.old_chunk_id FROM public.chunk_supersede s
LEFT JOIN port.piece p ON p.old_id = s.old_chunk_id
WHERE p.old_id IS NULL AND NOT EXISTS (SELECT 1 FROM public.refs r
    WHERE r.ref_id = s.src_ref_id AND r.kind = 'job');
-- port:check register_saved_piece_types
SELECT h.revision_id FROM port.ref_history h
CROSS JOIN LATERAL port.saved_chunks(h.prev_state) p
LEFT JOIN port.type_map m ON m.source = 'piece' AND m.old_type = p->>'chunk_kind'
WHERE m.new_type IS NULL;
-- port:check pointers
SELECT r.id FROM core.record r
WHERE (r.root IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.root))
   OR (r.parent IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.parent))
   OR (r.replaced_by IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.replaced_by));
-- port:check replacement_one_hop
SELECT r.id FROM core.record r JOIN core.record t ON t.id = r.replaced_by WHERE t.replaced_by IS NOT NULL;
-- port:check versions_have_successors
SELECT id FROM core.record WHERE version AND replaced_by IS NULL;
-- port:check hashes
SELECT id FROM core.record WHERE hash IS DISTINCT FROM core._record_hash(type, title, text, data, blob);
-- port:check saved_versions
SELECT 1 WHERE (SELECT count(*) FROM port.chunk_history) <>
    (SELECT count(*) FROM port.version WHERE source = 'chunk_event')
OR (SELECT count(*) FROM port.saved_body) <>
    (SELECT count(*) FROM port.version WHERE source LIKE 'body_revision:%');
-- port:check sequence_floor
SELECT 1 FROM core.record_id_seq WHERE last_value < greatest(
    coalesce((SELECT max(id) FROM core.record), 0), (SELECT value FROM port.setting WHERE key = 'id_floor'));
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'pieces ' || type, count(*) FROM port.piece_content GROUP BY type
UNION ALL SELECT 'piece map ' || destination, count(*) FROM port.piece GROUP BY destination
UNION ALL SELECT 'omitted pieces ' || root_type, count(*) FROM port.chunk_source WHERE destination = 'skipped' GROUP BY root_type
UNION ALL SELECT 'saved piece versions', count(*) FROM port.version WHERE source <> 'ref_revision';
