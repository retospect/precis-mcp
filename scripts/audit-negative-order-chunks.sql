-- gr833861. Inspect with psql -v ON_ERROR_STOP=1
-- -f scripts/audit-negative-order-chunks.sql in a read-only session.
-- The outputs contain counts and IDs. Review unclassified cards, private
-- sources and abstract/link exceptions before removing any legacy rows.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SELECT c.chunk_kind, count(*) AS rows,
       count(*) FILTER (WHERE c.retired_at IS NOT NULL) AS retired_rows,
       CASE
           WHEN c.chunk_kind = 'paper_note' THEN 'authored note'
           WHEN c.chunk_kind IN ('card_title', 'card_authors', 'card_keywords',
                                 'card_combined', 'card_meta') THEN 'rebuild'
           WHEN c.chunk_kind IN ('card_description', 'card_gen_abstract',
                                 'card_glossary') THEN 'carry as derived'
           WHEN c.chunk_kind = 'card_abstract' THEN 'check publisher abstract'
           ELSE 'unclassified'
       END AS disposition
FROM chunks c
WHERE c.ord < 0
GROUP BY c.chunk_kind
ORDER BY c.chunk_kind;

-- Combined cards are also slated for rebuilding. An abstract present only in
-- these two cards still needs a durable copy. This check is conservative:
-- a rewritten or split abstract in the body can appear as an exception.
WITH abstracts AS (
    SELECT c.chunk_id, c.ref_id,
           btrim(regexp_replace(c.text, '[[:space:]]+', ' ', 'g')) AS normalized,
           btrim(regexp_replace(coalesce(r.meta->>'abstract', ''),
                                '[[:space:]]+', ' ', 'g')) AS metadata
    FROM chunks c JOIN refs r USING (ref_id)
    WHERE c.ord < 0 AND c.chunk_kind = 'card_abstract'
      AND c.retired_at IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
          WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
            AND starts_with(t.value, 'user_secret:')
      )
)
SELECT a.ref_id, a.chunk_id
FROM abstracts a
WHERE a.normalized <> '' AND a.normalized <> a.metadata
  AND NOT EXISTS (
      SELECT 1 FROM chunks b
      WHERE b.ref_id = a.ref_id AND b.ord >= 0 AND b.retired_at IS NULL
        AND strpos(regexp_replace(b.text, '[[:space:]]+', ' ', 'g'), a.normalized) > 0
  )
ORDER BY a.ref_id, a.chunk_id;

-- Both foreign keys cascade on deletion. Check both endpoints even when
-- the same link appears twice.
SELECT l.link_id, c.ref_id, c.chunk_id, c.chunk_kind, 'target' AS endpoint
FROM chunks c JOIN links l ON l.dst_chunk_id = c.chunk_id
WHERE c.ord < 0
UNION ALL
SELECT l.link_id, c.ref_id, c.chunk_id, c.chunk_kind, 'source' AS endpoint
FROM chunks c JOIN links l ON l.src_chunk_id = c.chunk_id
WHERE c.ord < 0
ORDER BY link_id, endpoint;

-- Private sources require a separate access-controlled pass.
SELECT c.chunk_kind, count(*) AS private_rows
FROM chunks c
WHERE c.ord < 0 AND EXISTS (
    SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
    WHERE rt.ref_id = c.ref_id AND t.namespace = 'OPEN'
      AND starts_with(t.value, 'user_secret:')
)
GROUP BY c.chunk_kind
ORDER BY c.chunk_kind;

COMMIT;
