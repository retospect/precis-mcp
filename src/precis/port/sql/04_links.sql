-- Stored edges use the registry's direction; symmetrical ends sort by id.
-- Module-owned citation, bibliography and provenance graphs keep their tables.
-- Piece replacements resolve through port.piece, and todo parents through
-- record.parent. Neither is manufactured into a second edge here.
LOCK TABLE public.links, public.refs, public.chunks IN SHARE MODE;

CREATE VIEW port.link_source AS
WITH endpoints AS (
    SELECT l.link_id AS old_id, l.relation AS old_type, m.new_type AS type,
        CASE WHEN l.src_chunk_id IS NULL THEN source.id ELSE sp.new_id END AS source,
        CASE WHEN l.dst_chunk_id IS NULL THEN target.id ELSE dp.new_id END AS target,
        coalesce(sx.reason, dx.reason, px.reason, qx.reason) AS cut_reason,
        m.reverse, l.meta AS note, l.created_at,
        coalesce(nullif(btrim(l.set_by), ''), 'unknown') AS created_by
    FROM public.links l
    JOIN port.link_type_map m ON m.old_type = l.relation
    LEFT JOIN core.record source ON source.id = l.src_ref_id
    LEFT JOIN core.record target ON target.id = l.dst_ref_id
    LEFT JOIN port.piece sp ON sp.old_id = l.src_chunk_id
    LEFT JOIN port.piece dp ON dp.old_id = l.dst_chunk_id
    LEFT JOIN port.left_out sx ON sx.ref_id = l.src_ref_id
    LEFT JOIN port.left_out dx ON dx.ref_id = l.dst_ref_id
    LEFT JOIN port.piece_left_out px ON px.old_id = l.src_chunk_id
    LEFT JOIN port.piece_left_out qx ON qx.old_id = l.dst_chunk_id
), directed AS (
    SELECT e.*, CASE WHEN reverse THEN target ELSE source END AS first,
        CASE WHEN reverse THEN source ELSE target END AS second FROM endpoints e
)
SELECT d.old_id, d.old_type, d.type,
    CASE WHEN t.symmetrical THEN least(first, second) ELSE first END AS src,
    CASE WHEN t.symmetrical THEN greatest(first, second) ELSE second END AS dst,
    d.note, d.created_at, d.created_by,
    -- least/greatest ignore NULL, so exclusions must be explicit.
    cut_reason IS NOT NULL OR first IS NULL OR second IS NULL AS omitted,
    coalesce(cut_reason, CASE WHEN first IS NULL OR second IS NULL THEN 'missing_endpoint' END) AS reason
FROM directed d JOIN core.link_type t ON t.slug = d.type;

CREATE VIEW port.link_expected AS
SELECT DISTINCT ON (src, type, dst) old_id, type, src, dst, note, created_at, created_by
FROM port.link_source WHERE NOT omitted
ORDER BY src, type, dst, old_id;

-- The smallest old id wins the complete note and its creation attribution.
-- Keeping that id also gives the provenance copy a stable source address.
INSERT INTO core.link(id, src, dst, type, note, created_at, created_by)
SELECT old_id, src, dst, type, note, created_at, created_by FROM port.link_expected;
CREATE TABLE port.link (
    old_id bigint PRIMARY KEY,
    new_id bigint REFERENCES core.link(id)
);
INSERT INTO port.link(old_id, new_id)
SELECT s.old_id, l.id FROM port.link_source s LEFT JOIN core.link l
ON NOT s.omitted AND l.src = s.src AND l.type = s.type AND l.dst = s.dst;
SELECT pg_catalog.setval(pg_catalog.pg_get_serial_sequence('core.link', 'id'),
    greatest(coalesce((SELECT max(id) FROM core.link), 1), 1), true);

-- port:check source_coverage
SELECT l.link_id FROM public.links l LEFT JOIN port.link_source s ON s.old_id = l.link_id
WHERE s.old_id IS NULL;
-- port:check counts_per_type
WITH expected AS (SELECT type, count(*) AS n FROM port.link_expected GROUP BY type),
actual AS (SELECT type, count(*) AS n FROM core.link GROUP BY type)
SELECT coalesce(e.type, a.type) FROM expected e FULL JOIN actual a USING(type)
WHERE e.n IS DISTINCT FROM a.n;
-- port:check copied_values
SELECT e.old_id FROM port.link_expected e LEFT JOIN core.link l ON l.id = e.old_id
WHERE l.id IS NULL OR (l.src, l.dst, l.type, l.note, l.created_at, l.created_by)
IS DISTINCT FROM (e.src, e.dst, e.type, e.note, e.created_at, e.created_by);
-- port:check pointers
SELECT l.id FROM core.link l LEFT JOIN core.record s ON s.id = l.src
LEFT JOIN core.record d ON d.id = l.dst LEFT JOIN core.actor a ON a.slug = l.created_by
WHERE s.id IS NULL OR d.id IS NULL OR a.slug IS NULL;
-- port:check stored_direction
SELECT l.id FROM core.link l JOIN core.link_type t ON t.slug = l.type
WHERE t.inverse IS NOT NULL OR (t.symmetrical AND l.src > l.dst)
OR l.dst IS NULL OR l.dst_name IS NOT NULL;
-- port:check endpoint_types
-- The old registry limited an end by the kind of the thing that owned it, so
-- a piece meets a limit through its root (real data: a paragraph of a paper
-- corroborates a finding).
SELECT l.id FROM core.link l JOIN core.link_type t ON t.slug = l.type
JOIN core.record s ON s.id = l.src JOIN core.record d ON d.id = l.dst
LEFT JOIN core.record sroot ON sroot.id = s.root LEFT JOIN core.record droot ON droot.id = d.root
WHERE (t.src_types IS NOT NULL AND (s.type = ANY(t.src_types)) IS NOT TRUE
        AND (sroot.type = ANY(t.src_types)) IS NOT TRUE)
OR (t.dst_types IS NOT NULL AND (d.type = ANY(t.dst_types)) IS NOT TRUE
        AND (droot.type = ANY(t.dst_types)) IS NOT TRUE);
-- port:check single
SELECT l.src, l.type, array_agg(l.id ORDER BY l.id) FROM core.link l
JOIN core.link_type t ON t.slug = l.type WHERE t.single
GROUP BY l.src, l.type HAVING count(*) > 1;
-- port:check cycles
WITH RECURSIVE reach(type, src, dst) AS (
    SELECT l.type, l.src, l.dst FROM core.link l JOIN core.link_type t ON t.slug = l.type WHERE t.acyclic
    UNION
    SELECT r.type, r.src, l.dst FROM reach r JOIN core.link l ON l.src = r.dst AND l.type = r.type
)
SELECT type, src FROM reach WHERE src = dst;
-- port:check map
SELECT l.link_id FROM public.links l LEFT JOIN port.link p ON p.old_id = l.link_id
JOIN port.link_source s ON s.old_id = l.link_id
WHERE p.old_id IS NULL OR (p.new_id IS NULL) IS DISTINCT FROM s.omitted;
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'links ' || type, count(*) FROM core.link GROUP BY type
UNION ALL SELECT 'omitted links ' || old_type, count(*) FROM port.link_source WHERE omitted GROUP BY old_type
UNION ALL SELECT 'left out links ' || reason || ' links', count(*)
    FROM port.link_source WHERE reason IS NOT NULL GROUP BY reason
UNION ALL SELECT 'duplicate links ' || type, count(*) - count(DISTINCT (src, dst))
FROM port.link_source WHERE NOT omitted GROUP BY type;
