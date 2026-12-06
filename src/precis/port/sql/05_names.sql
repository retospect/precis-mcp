-- Legacy handles share a scheme across things and pieces. Codes have their
-- own scheme; identifier and registered alias schemes retain their spelling.
LOCK TABLE public.refs, public.chunks, public.ref_identifiers, public.ref_aliases,
    public.chunk_supersede IN SHARE MODE;
CREATE VIEW port.legacy_piece_code(kind, code) AS VALUES
    ('paper', 'pc'), ('patent', 'pk'), ('edgar', 'ec'), ('cfp', 'qc'),
    ('plaintext', 'lc'), ('markdown', 'mc'), ('tex', 'xc'), ('news', 'nc'),
    ('draft', 'dc'), ('conv', 'cc'), ('pres', 'ps'), ('gripe', 'gc'),
    ('message', 'mb'), ('finding', 'fb'), ('job', 'jc'),
    ('datasheet', 'dk'), ('plan', 'pe'), ('figure', 'fn'), ('mermaid', 'mn'),
    ('make', 'mk'), ('quest', 'ql'), ('llm', 'lr');
CREATE VIEW port.name_candidate AS
SELECT 'identifier'::text AS source, i.ref_id AS old_id, i.id_kind AS scheme,
    i.id_value COLLATE "C" AS value, r.id AS record
FROM public.ref_identifiers i LEFT JOIN core.record r ON r.id = i.ref_id
UNION ALL
SELECT 'alias', a.ref_id, a.scheme, a.value, r.id
FROM public.ref_aliases a LEFT JOIN core.record r ON r.id = a.ref_id
UNION ALL
SELECT 'thing_handle', old.ref_id, 'handle', old.handle, coalesce(r.id, s.new_id)
FROM public.refs old LEFT JOIN core.record r ON r.id = old.ref_id
LEFT JOIN port.ref_successor s ON s.old_id = old.ref_id WHERE old.handle IS NOT NULL
UNION ALL
-- The native numeric handle is computed by the old reader, not necessarily stored.
SELECT 'thing_id', old.ref_id, 'handle', t.code || old.ref_id, s.new_id
FROM port.ref_successor s JOIN public.refs old ON old.ref_id = s.old_id
JOIN core.type t ON t.slug = old.kind
UNION ALL
SELECT 'thing_code', old.ref_id, 'code', old.code, r.id
FROM public.refs old LEFT JOIN core.record r ON r.id = old.ref_id WHERE old.code IS NOT NULL
UNION ALL
SELECT 'piece_handle', c.chunk_id, 'handle', c.handle,
    r.id
FROM public.chunks c LEFT JOIN port.piece p ON p.old_id = c.chunk_id
LEFT JOIN core.record r ON r.id = p.new_id WHERE c.handle IS NOT NULL
UNION ALL
-- Include redirect-only piece ids, which no longer have a chunks row.
SELECT 'piece_id', p.old_id, 'handle', 'pc' || p.old_id,
    r.id
FROM port.piece p LEFT JOIN core.record r ON r.id = p.new_id
UNION ALL
SELECT 'piece_code', p.old_id, 'handle', code.code || p.old_id,
    r.id
FROM port.piece_owner owner JOIN public.refs old ON old.ref_id = owner.ref_id
JOIN port.legacy_piece_code code ON code.kind = old.kind OR code.kind = old.meta->>'converted_from_kind'
JOIN port.piece p ON p.old_id = owner.old_id LEFT JOIN core.record r ON r.id = p.new_id
UNION ALL
SELECT 'converted_handle', old.ref_id, 'handle', t.code || old.ref_id, r.id
FROM public.refs old JOIN core.type t ON t.slug = old.meta->>'converted_from_kind'
LEFT JOIN core.record r ON r.id = old.ref_id;

CREATE VIEW port.name_source AS
SELECT n.*, CASE WHEN n.record IS NULL THEN coalesce(x.reason, px.reason, 'missing_record') END AS reason
FROM port.name_candidate n
LEFT JOIN port.left_out x ON n.source NOT LIKE 'piece_%' AND x.ref_id = n.old_id
LEFT JOIN port.piece_left_out px ON n.source LIKE 'piece_%' AND px.old_id = n.old_id;

CREATE VIEW port.name_collisions AS
SELECT scheme, value, array_agg(DISTINCT record ORDER BY record) AS records,
    array_agg(source || ':' || old_id ORDER BY source, old_id) AS sources
FROM port.name_source WHERE record IS NOT NULL GROUP BY scheme, value
HAVING count(DISTINCT record) > 1;

-- Leave contested keys out until the named check can list the source names.
-- Its failure rolls the entire step back, including every uncontested name.
INSERT INTO core.alias(scheme, value, record)
SELECT DISTINCT n.scheme, n.value, n.record FROM port.name_source n
WHERE n.record IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM port.name_collisions c WHERE c.scheme = n.scheme AND c.value = n.value);

-- port:check collisions
SELECT scheme, value, records, sources FROM port.name_collisions ORDER BY scheme, value;
-- port:check alias_shape
SELECT scheme, value FROM core.alias WHERE scheme = '' OR strpos(scheme, ':') > 0 OR value = '';
-- port:check counts_per_scheme
WITH expected AS (SELECT scheme, count(DISTINCT value) AS n FROM port.name_source
    WHERE record IS NOT NULL GROUP BY scheme),
actual AS (SELECT scheme, count(*) AS n FROM core.alias WHERE record NOT IN (SELECT id FROM port.initial_record) GROUP BY scheme)
SELECT coalesce(e.scheme, a.scheme) FROM expected e FULL JOIN actual a USING(scheme)
WHERE e.n IS DISTINCT FROM a.n;
-- port:check copied_values
SELECT n.source, n.old_id FROM port.name_source n LEFT JOIN core.alias a
ON a.scheme = n.scheme AND a.value = n.value AND a.record = n.record
WHERE n.record IS NOT NULL AND a.record IS NULL;
-- port:check pointers
SELECT a.scheme, a.value FROM core.alias a LEFT JOIN core.record r ON r.id = a.record
WHERE r.id IS NULL;
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'names ' || scheme, count(*) FROM core.alias WHERE record NOT IN (SELECT id FROM port.initial_record) GROUP BY scheme
UNION ALL SELECT 'omitted names ' || scheme, count(*) FROM port.name_source
WHERE record IS NULL GROUP BY scheme
UNION ALL SELECT 'left out names ' || reason || ' ' || source, count(*)
FROM port.name_source WHERE reason IS NOT NULL GROUP BY reason, source
UNION ALL SELECT 'duplicate names ' || scheme, count(*) - count(DISTINCT value)
FROM port.name_source WHERE record IS NOT NULL GROUP BY scheme;
