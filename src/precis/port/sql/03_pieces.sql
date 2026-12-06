-- Map every source id before copying content. Predecessors have no record;
-- their links, names and tags resolve directly to the terminal piece.
LOCK TABLE public.refs, public.chunks, public.chunk_events,
    public.chunk_supersede IN SHARE MODE;
CREATE TABLE port.piece_successor(old_id bigint PRIMARY KEY, new_id bigint NOT NULL);
WITH RECURSIVE walk(old_id, new_id, path) AS (
    SELECT old_chunk_id, new_chunk_id, ARRAY[old_chunk_id] FROM public.chunk_supersede
    UNION ALL
    SELECT w.old_id, s.new_chunk_id, w.path || w.new_id
    FROM walk w JOIN public.chunk_supersede s ON s.old_chunk_id = w.new_id
    WHERE NOT w.new_id = ANY(w.path)
)
INSERT INTO port.piece_successor(old_id, new_id)
SELECT old_id, new_id FROM walk w
WHERE NOT EXISTS (SELECT 1 FROM public.chunk_supersede s WHERE s.old_chunk_id = w.new_id);

-- Only terminal pieces can allocate records. Old body pieces alias the
-- owning thing, whose current body was folded in step 02.
INSERT INTO port.piece(old_id, new_id, destination)
SELECT c.chunk_id,
    CASE WHEN c.destination = 'skipped' THEN NULL
         WHEN c.destination IN ('folded','summary','alias') THEN c.ref_id
         WHEN EXISTS (SELECT 1 FROM public.refs r WHERE r.ref_id = c.chunk_id)
         THEN nextval('core.record_id_seq') ELSE c.chunk_id END,
    c.destination FROM port.chunk_source c
WHERE NOT EXISTS (SELECT 1 FROM public.chunk_supersede s WHERE s.old_chunk_id = c.chunk_id)
ORDER BY c.chunk_id;

-- A missing or excluded terminal stays skipped, including when its text
-- exists only in an old revision. Cycles still fail the redirects check.
INSERT INTO port.piece(old_id, new_id, destination)
SELECT s.old_id, p.new_id, CASE WHEN p.new_id IS NULL THEN 'skipped' ELSE 'alias' END
FROM port.piece_successor s LEFT JOIN port.piece p ON p.old_id = s.new_id;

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
)
SELECT p.new_id AS id, c.new_type AS type, c.ref_id AS root,
    nullif(parent.new_id, c.ref_id) AS parent,
    coalesce(ordered.rank, c.ord::double precision) AS pos,
    c.text, port.chunk_data(c.meta, c.block_ids, c.section_path, c.page_first, c.page_last) AS data,
    c.token_count AS tokens, root.owner, c.created_at,
    coalesce(nullif(port.author(c.meta, NULL), 'unknown'), nullif(creator.actor, 'unknown'),
        nullif(btrim(c.set_by), ''), root.created_by) AS created_by,
    CASE WHEN e.ts > c.created_at THEN e.ts END AS edited_at,
    CASE WHEN e.ts > c.created_at THEN port.author(e.source, e.source->>'actor') END AS edited_by,
    coalesce(c.retired_at, root.retired_at) AS retired_at
FROM port.chunk_source c JOIN port.piece p ON p.old_id = c.chunk_id
JOIN core.record root ON root.id = c.ref_id
LEFT JOIN positioned ordered ON ordered.chunk_id = c.chunk_id
LEFT JOIN port.piece parent ON parent.old_id = c.parent_chunk_id
LEFT JOIN port.piece_edits e ON e.chunk_id = c.chunk_id
LEFT JOIN port.piece_creators creator ON creator.chunk_id = c.chunk_id
WHERE p.destination = 'record';

INSERT INTO core.record(id, type, root, parent, pos, text, data, hash, tokens, owner,
    created_at, created_by, edited_at, edited_by, retired_at)
SELECT id, type, root, parent, pos, text, data, core._record_hash(type, NULL, text, data, NULL),
    tokens, owner, created_at, created_by, edited_at, edited_by, retired_at
FROM port.piece_content;

SELECT pg_catalog.setval('core.record_id_seq', greatest(
    (SELECT last_value FROM core.record_id_seq),
    coalesce((SELECT max(id) FROM core.record), 1),
    (SELECT value FROM port.setting WHERE key = 'id_floor')), true);

-- port:check counts_per_type
WITH expected AS (SELECT type, count(*) AS n FROM port.piece_content GROUP BY type),
actual AS (SELECT r.type, count(*) AS n FROM port.chunk_source c JOIN port.piece p ON p.old_id = c.chunk_id
    JOIN core.record r ON r.id = p.new_id WHERE p.destination = 'record' GROUP BY r.type)
SELECT coalesce(e.type, a.type) FROM expected e FULL JOIN actual a USING(type) WHERE e.n IS DISTINCT FROM a.n;
-- port:check thing_counts_per_type
WITH expected AS (SELECT kind, count(*) AS n FROM port.thing_source GROUP BY kind),
actual AS (SELECT type, count(*) AS n FROM port.copied_record WHERE root IS NULL GROUP BY type)
SELECT coalesce(e.kind, a.type) FROM expected e FULL JOIN actual a ON a.type = e.kind
WHERE e.n IS DISTINCT FROM a.n;
-- port:check old_piece_once
SELECT c.chunk_id FROM public.chunks c LEFT JOIN port.piece p ON p.old_id = c.chunk_id
WHERE p.old_id IS NULL;
-- port:check skipped_map
SELECT p.old_id FROM port.piece p JOIN port.chunk_source c ON c.chunk_id = p.old_id
WHERE NOT EXISTS (SELECT 1 FROM public.chunk_supersede s WHERE s.old_chunk_id = p.old_id)
AND (p.destination IS DISTINCT FROM c.destination
    OR (c.destination = 'skipped') IS DISTINCT FROM (p.new_id IS NULL));
-- port:check mapped_targets
SELECT p.old_id FROM port.piece p LEFT JOIN core.record r ON r.id = p.new_id
WHERE p.new_id IS NOT NULL AND r.id IS NULL;
-- port:check piece_parents
SELECT c.chunk_id FROM port.chunk_source c JOIN port.piece child ON child.old_id = c.chunk_id
LEFT JOIN port.piece p ON p.old_id = c.parent_chunk_id
WHERE child.destination = 'record' AND c.parent_chunk_id IS NOT NULL AND p.new_id IS NULL;
-- port:check redirects
SELECT s.old_chunk_id FROM public.chunk_supersede s
LEFT JOIN port.piece_successor flat ON flat.old_id = s.old_chunk_id
LEFT JOIN port.piece terminal ON terminal.old_id = flat.new_id
LEFT JOIN port.piece old ON old.old_id = s.old_chunk_id
WHERE (flat.old_id IS NULL OR old.old_id IS NULL
    OR old.new_id IS DISTINCT FROM terminal.new_id
    OR old.destination IS DISTINCT FROM CASE WHEN terminal.new_id IS NULL THEN 'skipped' ELSE 'alias' END)
AND NOT EXISTS (SELECT 1 FROM public.refs r WHERE r.ref_id = s.src_ref_id AND r.kind = 'job');
-- port:check redirect_origins
SELECT s.old_chunk_id FROM public.chunk_supersede s
LEFT JOIN port.piece p ON p.old_id = s.old_chunk_id
WHERE p.old_id IS NULL AND NOT EXISTS (SELECT 1 FROM public.refs r
    WHERE r.ref_id = s.src_ref_id AND r.kind = 'job');
-- port:check pointers
SELECT r.id FROM core.record r
WHERE (r.root IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.root))
   OR (r.parent IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.parent))
   OR (r.replaced_by IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record t WHERE t.id = r.replaced_by));
-- port:check replacement_one_hop
SELECT r.id FROM core.record r JOIN core.record t ON t.id = r.replaced_by WHERE t.replaced_by IS NOT NULL;
-- port:check hashes
SELECT id FROM core.record WHERE hash IS DISTINCT FROM core._record_hash(type, title, text, data, blob);
-- port:check sequence_floor
SELECT 1 FROM core.record_id_seq WHERE last_value < greatest(
    coalesce((SELECT max(id) FROM core.record), 0), (SELECT value FROM port.setting WHERE key = 'id_floor'));
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'pieces ' || type, count(*) FROM port.piece_content GROUP BY type
UNION ALL SELECT 'piece map ' || destination, count(*) FROM port.piece GROUP BY destination
UNION ALL SELECT 'omitted pieces ' || root_type, count(*) FROM port.chunk_source WHERE destination = 'skipped' GROUP BY root_type;
