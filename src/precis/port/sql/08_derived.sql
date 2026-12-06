-- A zero SHA-256 is the explicit unknown-source marker. It never certifies
-- freshness. Legacy immutable body rows have NULL content_sha; mutable rows
-- require matching saved text hashes. No work or vector index is created.
LOCK TABLE public.chunks, public.chunk_summaries, public.chunk_embeddings,
    public.ref_embeddings, public.claim_embeddings, public.tag_embeddings,
    public.tags IN SHARE MODE;

-- Keep the hot join narrow: neither text nor vectors are materialized twice.
CREATE TABLE port.derived_piece AS
SELECT c.chunk_id, c.ref_id, c.chunk_kind, c.created_at, c.content_sha,
    p.new_id AS record, p.destination, c.destination AS source_destination,
    r.hash, coalesce(r.retired_at, root.retired_at) AS retired_at,
    (p.destination = 'record' OR (p.destination = 'folded' AND c.text = r.text))
        AND (c.ord >= 0 OR c.content_sha IS NOT NULL)
        AND (c.content_sha IS NULL OR c.content_sha = encode(sha256(convert_to(c.text, 'UTF8')), 'hex')) AS same_text
FROM port.chunk_source c JOIN port.piece p ON p.old_id = c.chunk_id
LEFT JOIN core.record r ON r.id = p.new_id
LEFT JOIN core.record root ON root.id = r.root;
ALTER TABLE port.derived_piece ADD PRIMARY KEY(chunk_id);
CREATE INDEX derived_piece_record_idx ON port.derived_piece(record);
ANALYZE port.derived_piece;

CREATE TABLE port.card_choice AS
SELECT chunk_id FROM (
    SELECT d.chunk_id, row_number() OVER (PARTITION BY d.record, d.chunk_kind
        ORDER BY d.created_at DESC, d.chunk_id DESC) AS rank
    FROM port.derived_piece d JOIN public.chunks c USING(chunk_id)
    WHERE d.destination = 'summary' AND d.record IS NOT NULL
        AND d.retired_at IS NULL AND c.retired_at IS NULL
) ranked WHERE rank = 1;
ALTER TABLE port.card_choice ADD PRIMARY KEY(chunk_id);
ANALYZE port.card_choice;

CREATE VIEW port.summary_source AS
WITH candidates AS (
    SELECT 'card'::text AS source, c.chunk_id, d.record, c.chunk_kind AS kind, c.text,
        decode(repeat('00', 32), 'hex') AS of_hash,
        port.author(c.meta, c.set_by) AS made_by, c.created_at,
        CASE WHEN d.record IS NULL THEN 'missing_record'
             WHEN d.retired_at IS NOT NULL OR d.destination = 'alias' THEN 'retired'
             WHEN c.retired_at IS NOT NULL THEN 'retired_card' END AS omitted
    FROM public.chunks c JOIN port.derived_piece d USING(chunk_id) WHERE d.source_destination = 'summary'
    UNION ALL
    SELECT 'chunk_summaries', s.chunk_id, d.record,
        CASE WHEN d.destination = 'summary' THEN d.chunk_kind || ':' || s.summarizer ELSE s.summarizer END,
        s.text, CASE WHEN d.same_text AND s.content_sha IS NOT DISTINCT FROM d.content_sha THEN d.hash
            ELSE decode(repeat('00', 32), 'hex') END,
        'legacy.summarizer:' || s.summarizer, s.created_at,
        CASE WHEN d.record IS NULL THEN 'missing_record'
             WHEN d.retired_at IS NOT NULL OR d.destination = 'alias' THEN 'retired'
             WHEN s.status <> 'ok' OR s.text IS NULL THEN 'failed' END
    FROM public.chunk_summaries s JOIN port.derived_piece d USING(chunk_id)
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY record, kind ORDER BY
        (omitted IS NULL) DESC, created_at DESC, chunk_id DESC, source COLLATE "C") AS rank
    FROM candidates
)
SELECT *, coalesce(omitted, CASE WHEN rank > 1 THEN 'duplicate' END) AS reason FROM ranked;

INSERT INTO core.summary(record, kind, text, of_hash, made_by, created_at)
SELECT record, kind, text, of_hash, made_by, created_at FROM port.summary_source WHERE reason IS NULL;

-- Preserve quantity spellings in terms; numeric[] has no unit slot. Only
-- unitless finite decimal/scientific spellings are also stored as numbers.
CREATE VIEW port.keyword_source AS
WITH candidates AS (
    SELECT c.chunk_id, d.record,
        ARRAY(SELECT DISTINCT term FROM unnest(coalesce(c.keywords, '{}'::text[]) || c.numerics) term
              WHERE term IS NOT NULL ORDER BY term) AS terms,
        ARRAY(SELECT n::numeric FROM unnest(c.numerics) n
              WHERE n ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$') AS numbers,
        CASE WHEN d.same_text AND c.keywords_meta->>'content_sha' IS NOT DISTINCT FROM d.content_sha THEN d.hash
            ELSE decode(repeat('00', 32), 'hex') END AS of_hash,
        CASE WHEN d.record IS NULL THEN 'missing_record'
             WHEN d.retired_at IS NOT NULL OR d.destination = 'alias' THEN 'retired'
             WHEN d.destination = 'summary' THEN 'summary_has_no_keyword_slot'
             WHEN d.destination = 'folded' AND NOT d.same_text THEN 'changed_folded_text' END AS omitted
    FROM public.chunks c JOIN port.derived_piece d USING(chunk_id)
    WHERE c.keywords IS NOT NULL OR cardinality(c.numerics) > 0 OR c.keywords_meta IS NOT NULL
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY record ORDER BY (omitted IS NULL) DESC, chunk_id DESC) AS rank
    FROM candidates
)
SELECT *, coalesce(omitted, CASE WHEN rank > 1 THEN 'duplicate' END) AS reason FROM ranked;
INSERT INTO core.keyword(record, terms, numbers, of_hash)
SELECT record, terms, numbers, of_hash FROM port.keyword_source WHERE reason IS NULL;

CREATE TABLE port.embedding_source AS
WITH candidates AS (
    SELECT 'chunk_embeddings'::text AS source, d.chunk_id AS old_id, d.record, e.embedder,
        CASE WHEN d.destination = 'summary' THEN 'summary:' || d.chunk_kind ELSE 'body' END AS part,
        public.vector_dims(e.vector) AS dim,
        CASE WHEN d.same_text AND e.content_sha IS NOT DISTINCT FROM d.content_sha THEN d.hash
            ELSE decode(repeat('00', 32), 'hex') END AS of_hash,
        CASE WHEN d.destination = 'alias' THEN 'retired'
             WHEN e.status <> 'ok' OR e.vector IS NULL THEN 'failed'
             WHEN d.destination = 'summary' AND NOT EXISTS (
                 SELECT 1 FROM port.card_choice s WHERE s.chunk_id = d.chunk_id) THEN 'omitted_card' END AS omitted
    FROM public.chunk_embeddings e JOIN port.derived_piece d USING(chunk_id)
    UNION ALL
    SELECT 'ref_embeddings', e.ref_id, r.id, e.embedder, 'title', public.vector_dims(e.embedding),
        decode(repeat('00', 32), 'hex'), NULL
    FROM public.ref_embeddings e LEFT JOIN port.thing_source t ON t.ref_id = e.ref_id
    LEFT JOIN core.record r ON r.id = t.ref_id
    UNION ALL
    SELECT 'claim_embeddings', e.hub_ref_id, r.id, e.embedder, 'claim', public.vector_dims(e.vector),
        decode(repeat('00', 32), 'hex'), CASE WHEN e.vector IS NULL THEN 'failed' END
    FROM public.claim_embeddings e LEFT JOIN port.thing_source t ON t.ref_id = e.hub_ref_id
    LEFT JOIN core.record r ON r.id = t.ref_id
    UNION ALL
    SELECT 'tag_embeddings', t.tag_id, r.id, e.embedder, 'tag', public.vector_dims(e.vector),
        r.hash, CASE WHEN e.vector IS NULL THEN 'failed' END
    FROM public.tag_embeddings e LEFT JOIN public.tags t USING(namespace, value)
    LEFT JOIN core.alias a ON a.scheme = 'tag' AND a.value = e.namespace || ':' || e.value
    LEFT JOIN core.record r ON r.id = a.record AND r.type = 'tag'
), routed AS (
SELECT c.*, root.type, root.id AS root,
    coalesce(c.omitted, CASE WHEN r.id IS NULL THEN 'missing_record'
        WHEN r.retired_at IS NOT NULL OR root.retired_at IS NOT NULL THEN 'retired' END) AS reason
FROM candidates c LEFT JOIN core.record r ON r.id = c.record
LEFT JOIN core.record root ON root.id = coalesce(r.root, r.id)
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY type, record, embedder, part
        ORDER BY (reason IS NULL) DESC, (of_hash <> decode(repeat('00', 32), 'hex')) DESC,
        old_id DESC, source COLLATE "C") AS rank FROM routed
)
SELECT source, old_id, record, embedder, part, dim, of_hash, omitted, type, root,
    coalesce(reason, CASE WHEN rank > 1 THEN 'duplicate' END) AS reason FROM ranked;
CREATE INDEX embedding_source_lookup_idx ON port.embedding_source(source, old_id, embedder) WHERE reason IS NULL;
ANALYZE port.embedding_source;

-- One DDL call per distinct type, never one call per vector.
SELECT core._embedding_partition(type) FROM (
    SELECT DISTINCT type FROM port.embedding_source WHERE reason IS NULL
        AND type ~ '^[a-z][a-z0-9_]{0,40}$' AND type <> 'shared'
) types ORDER BY type COLLATE "C";
INSERT INTO core.embedding(record, embedder, part, vector, of_hash, type, root)
SELECT s.record, s.embedder, s.part, e.vector, s.of_hash, s.type, s.root
FROM port.embedding_source s JOIN public.chunk_embeddings e ON e.chunk_id = s.old_id AND e.embedder = s.embedder
WHERE s.source = 'chunk_embeddings' AND s.reason IS NULL
UNION ALL
SELECT s.record, s.embedder, s.part, e.embedding, s.of_hash, s.type, s.root
FROM port.embedding_source s JOIN public.ref_embeddings e ON e.ref_id = s.old_id AND e.embedder = s.embedder
WHERE s.source = 'ref_embeddings' AND s.reason IS NULL
UNION ALL
SELECT s.record, s.embedder, s.part, e.vector, s.of_hash, s.type, s.root
FROM port.embedding_source s JOIN public.claim_embeddings e ON e.hub_ref_id = s.old_id AND e.embedder = s.embedder
WHERE s.source = 'claim_embeddings' AND s.reason IS NULL
UNION ALL
SELECT s.record, s.embedder, s.part, e.vector, s.of_hash, s.type, s.root
FROM port.embedding_source s JOIN public.tags t ON t.tag_id = s.old_id
JOIN public.tag_embeddings e USING(namespace, value)
WHERE s.source = 'tag_embeddings' AND s.embedder = e.embedder AND s.reason IS NULL;

-- port:check summary_counts
SELECT 1 WHERE (SELECT count(*) FROM core.summary) <>
    (SELECT count(*) FROM port.summary_source WHERE reason IS NULL);
-- port:check keyword_counts
SELECT 1 WHERE (SELECT count(*) FROM core.keyword) <>
    (SELECT count(*) FROM port.keyword_source WHERE reason IS NULL);
-- port:check embedding_counts
SELECT 1 WHERE (SELECT count(*) FROM core.embedding) <>
    (SELECT count(*) FROM port.embedding_source WHERE reason IS NULL);
-- port:check embeddings_per_type_embedder_part
WITH expected AS (SELECT type, embedder, part, count(*) AS n FROM port.embedding_source
    WHERE reason IS NULL GROUP BY type, embedder, part),
actual AS (SELECT type, embedder, part, count(*) AS n FROM core.embedding GROUP BY type, embedder, part)
SELECT coalesce(e.type, a.type) FROM expected e FULL JOIN actual a USING(type, embedder, part)
WHERE e.n IS DISTINCT FROM a.n;
-- port:check derived_source_counts
SELECT 1 WHERE (SELECT count(*) FROM port.summary_source) <>
    (SELECT count(*) FROM port.derived_piece WHERE source_destination = 'summary') + (SELECT count(*) FROM public.chunk_summaries)
    OR (SELECT count(*) FROM port.embedding_source) <> (SELECT count(*) FROM public.chunk_embeddings)
        + (SELECT count(*) FROM public.ref_embeddings) + (SELECT count(*) FROM public.claim_embeddings)
        + (SELECT count(*) FROM public.tag_embeddings);
-- port:check summary_writer_rules
SELECT s.record FROM core.summary s LEFT JOIN core.record r ON r.id = s.record
LEFT JOIN core.actor a ON a.slug = s.made_by
WHERE r.id IS NULL OR a.slug IS NULL OR r.retired_at IS NOT NULL OR s.kind = ''
    OR s.text IS NULL OR octet_length(s.of_hash) <> 32;
-- port:check keyword_writer_rules
SELECT k.record FROM core.keyword k LEFT JOIN core.record r ON r.id = k.record
WHERE r.id IS NULL OR r.retired_at IS NOT NULL OR k.terms IS NULL
    OR k.numbers IS NULL OR octet_length(k.of_hash) <> 32;
-- port:check embedding_writer_rules
SELECT e.record FROM core.embedding e LEFT JOIN core.record r ON r.id = e.record
LEFT JOIN core.record root ON root.id = coalesce(r.root, r.id)
LEFT JOIN core.embedder m ON m.name = e.embedder
WHERE r.id IS NULL OR root.id IS NULL OR r.retired_at IS NOT NULL
    OR root.retired_at IS NOT NULL OR e.root <> root.id OR e.type <> root.type
    OR public.vector_dims(e.vector) IS DISTINCT FROM m.dim OR e.part = '' OR octet_length(e.of_hash) <> 32
    OR e.tableoid <> coalesce(CASE WHEN e.type ~ '^[a-z][a-z0-9_]{0,40}$' AND e.type <> 'shared'
        THEN to_regclass('core.embedding_' || e.type) END, 'core.embedding_shared'::regclass);
-- port:check freshness_or_explicit_unknown
SELECT record FROM core.summary s JOIN core.record r ON r.id = s.record
WHERE s.of_hash <> r.hash AND s.of_hash <> decode(repeat('00', 32), 'hex')
UNION ALL SELECT record FROM core.keyword k JOIN core.record r ON r.id = k.record
WHERE k.of_hash <> r.hash AND k.of_hash <> decode(repeat('00', 32), 'hex')
UNION ALL SELECT record FROM core.embedding e JOIN core.record r ON r.id = e.record
WHERE e.of_hash <> r.hash AND e.of_hash <> decode(repeat('00', 32), 'hex');
-- port:check no_work_or_events
SELECT record FROM port.new_work UNION ALL SELECT record FROM port.new_event;
-- port:report
SELECT 'summaries', count(*) FROM core.summary
UNION ALL SELECT 'keywords', count(*) FROM core.keyword
UNION ALL SELECT 'vectors', count(*) FROM core.embedding
UNION ALL SELECT 'omitted summaries ' || source || ' ' || reason, count(*)
    FROM port.summary_source WHERE reason IS NOT NULL GROUP BY source, reason
UNION ALL SELECT 'omitted keywords ' || reason, count(*) FROM port.keyword_source WHERE reason IS NOT NULL GROUP BY reason
UNION ALL SELECT 'omitted vectors ' || source || ' ' || reason, count(*)
    FROM port.embedding_source WHERE reason IS NOT NULL GROUP BY source, reason
UNION ALL SELECT 'unknown-source summaries', count(*) FROM core.summary WHERE of_hash = decode(repeat('00', 32), 'hex')
UNION ALL SELECT 'unknown-source keywords', count(*) FROM core.keyword WHERE of_hash = decode(repeat('00', 32), 'hex')
UNION ALL SELECT 'unknown-source vectors', count(*) FROM core.embedding WHERE of_hash = decode(repeat('00', 32), 'hex')
UNION ALL SELECT format('SELECT core.index(%L, %L);', type, embedder), count(*)
    FROM core.embedding GROUP BY type, embedder;
