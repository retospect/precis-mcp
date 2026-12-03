-- gr833861. Run after the negative_order_ref_kinds migration with psql
-- -v ON_ERROR_STOP=1 -f scripts/backfill-negative-order-chunks.sql.
-- Run again at cutover to pick up newly written rows. The legacy readers,
-- writers and chunk links depend on the source rows until then.
-- The staged refs carry the payload in metadata so it stays out of body
-- indexing. They use the source chunk ID as a deterministic staging key.
WITH candidates AS (
    SELECT c.chunk_id, c.ref_id, c.chunk_kind, c.ord, c.text, c.meta,
           c.set_by, c.created_at, c.retired_at, r.owner_login, r.title AS source_title,
           CASE WHEN c.chunk_kind = 'paper_note' THEN 'note'
                ELSE 'derived' END AS destination_kind
    FROM chunks c
    JOIN refs r USING (ref_id)
    WHERE c.ord < 0
      AND c.chunk_kind IN ('paper_note', 'card_description',
                           'card_gen_abstract', 'card_glossary')
      AND NOT EXISTS (
          SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
          WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
            AND starts_with(t.value, 'user_secret:')
      )
), retitled AS (
    -- Repair legacy placeholders on rerun while preserving edited titles.
    UPDATE refs AS derived
    SET title = c.source_title
    FROM candidates c
    WHERE c.destination_kind = 'derived'
      AND derived.kind = c.destination_kind
      AND derived.handle = 'negative-order-' || c.chunk_id
      AND derived.meta->'source_chunk_id' = to_jsonb(c.chunk_id)
      AND derived.meta->'source_ref_id' = to_jsonb(c.ref_id)
      AND derived.title = replace(c.chunk_kind, '_', ' ')
      AND derived.title <> nullif(c.source_title, '')
), staged AS (
    INSERT INTO refs (kind, handle, title, set_by, created_at, retired_at, owner_login, meta)
    SELECT destination_kind, 'negative-order-' || chunk_id,
           CASE WHEN destination_kind = 'note' THEN 'Paper note'
                ELSE coalesce(nullif(source_title, ''), replace(chunk_kind, '_', ' '))
           END,
           set_by, created_at, retired_at, owner_login,
           jsonb_build_object(
               'source_ref_id', ref_id, 'source_chunk_id', chunk_id,
               'source_chunk_kind', chunk_kind, 'source_ord', ord,
               'text', text, 'source_meta', meta
           )
    FROM candidates
    ON CONFLICT (handle) WHERE handle IS NOT NULL DO NOTHING
    RETURNING ref_id, set_by, created_at, meta
)
INSERT INTO links (src_ref_id, dst_ref_id, relation, set_by, created_at)
SELECT ref_id, (meta->>'source_ref_id')::bigint, 'derived-from',
       coalesce(set_by, 'system'), created_at
FROM staged
RETURNING link_id, src_ref_id, dst_ref_id;
