-- 0378_memory_embedding_exact_idx.sql
-- Compact recall looks up identical embeddings independently of HNSW.
-- Index a short digest and recheck vector equality in the query. Include
-- legacy rows whose embedding kind has not been backfilled.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS chunk_embeddings_memory_exact_idx
    ON chunk_embeddings (md5(vector::text))
    WHERE status = 'ok' AND vector IS NOT NULL
      AND (kind = 'memory' OR kind IS NULL);

COMMIT;
