-- 0386_finding_derived_from_regrounding.sql
--
-- gr650381: the chase verified a passage for each of these findings and
-- recorded it in meta.chain (chunk_id + verification block), but the
-- finding's derived-from edge stayed paper-level (dst_chunk_id NULL).
-- Add a chunk-level derived-from edge at the verified chunk beside it.
-- Only a verdict of `yes` or `partial` grounds: a `no` verdict records
-- that the passage does not support the claim.
--
-- Insert-only: the paper-level row is kept as it is, and the new row
-- copies its set_by and meta. Where the chunk-level row already exists
-- the insert does nothing (ON CONFLICT on the links unique tuple).
--
-- The new rows are machine-written, so they go in as a `generated`
-- writer (the chunk was picked by the LLM verifier; the chase does the
-- same).
--
-- Idempotent: a re-run conflicts on every row it would add. Forward-only
-- (ADR 0005).

BEGIN;
SET LOCAL lock_timeout = '5s';

SELECT set_config('precis.trust_origin', 'generated', true),
       set_config('precis.trust_actor_type', 'worker', true),
       set_config('precis.actor', 'migration', true),
       set_config('precis.reason', '0386 finding derived-from grounding', true);

CREATE TEMP TABLE _grounding_0386 ON COMMIT DROP AS
SELECT DISTINCT ON (l.link_id)
       l.link_id, l.src_ref_id, l.dst_ref_id, l.relation, l.set_by, l.meta,
       k.chunk_id
  FROM links l
  JOIN refs r ON r.ref_id = l.src_ref_id AND r.kind = 'finding',
       LATERAL jsonb_array_elements(
           CASE WHEN jsonb_typeof(r.meta -> 'chain') = 'array'
                THEN r.meta -> 'chain' ELSE '[]'::jsonb END
       ) WITH ORDINALITY AS e(elem, n),
       chunks k
 WHERE l.relation = 'derived-from'
   AND l.src_chunk_id IS NULL
   AND l.dst_chunk_id IS NULL
   AND (e.elem ->> 'ref_id')::bigint = l.dst_ref_id
   AND e.elem -> 'verification' ->> 'supports' IN ('yes', 'partial')
   AND jsonb_typeof(e.elem -> 'chunk_id') = 'number'
   AND k.chunk_id = (e.elem ->> 'chunk_id')::bigint
   AND k.ref_id = l.dst_ref_id
   AND k.retired_at IS NULL
 ORDER BY l.link_id, e.n DESC;

INSERT INTO links
       (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation,
        set_by, meta)
SELECT t.src_ref_id, NULL, t.dst_ref_id, t.chunk_id, t.relation,
       t.set_by, t.meta
  FROM _grounding_0386 t
 ORDER BY t.link_id
ON CONFLICT (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation)
DO NOTHING;

SELECT set_config('precis.trust_origin', '', true),
       set_config('precis.trust_actor_type', '', true),
       set_config('precis.actor', '', true),
       set_config('precis.reason', '', true);

COMMIT;

-- End of 0386_finding_derived_from_regrounding.sql
