-- 0371_refs_title_trgm_gin.sql
--
-- Partial GIN trigram index on paper titles for the held-paper fuzzy
-- match (gr812717). ``reconcile_by_title_similarity`` filtered
-- ``similarity(r.title, q) >= t`` in WHERE — a function call no index
-- serves — once per id-less stub, so every stub seq-scanned the held
-- papers and the worker pass held the rotation >10 min. The probe now
-- uses the indexable ``title % q`` operator (threshold set
-- transaction-local via ``pg_trgm.similarity_threshold``) against this
-- index; ``similarity()`` stays in the select list only.
--
-- Partial on the held shape every held-paper title probe shares (the
-- reconcile sweep and ``fold_stub_into_held_twin`` in ingest/dedup.py,
-- the mint-time guard in store/_refs_ops.py, the chase twin probe in
-- workers/chase.py): kind='paper', live, pdf_sha256 and title present.
-- The ``has_body`` leg is a chunks EXISTS — it can't sit in an index
-- predicate and stays a filter over the few trigram survivors.
--
-- Plain CREATE INDEX: Migrator.apply_all() wraps each file in a
-- transaction (CONCURRENTLY cannot run there), and migrations apply in
-- the deploy's single-writer window. The partial predicate keeps the
-- build to the held subset; it still holds a SHARE lock while it
-- builds, per the 0255/0208 precedent.
--
-- Forward-only (ADR 0005). Idempotent. Regenerate the baseline snapshot
-- at release time (ADR 0031): `scripts/bump` / `precis db dump-schema`.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS refs_title_trgm_gin_idx
    ON refs USING gin (title gin_trgm_ops)
    WHERE kind = 'paper' AND retired_at IS NULL
      AND pdf_sha256 IS NOT NULL AND title IS NOT NULL;

COMMIT;

-- End of 0371_refs_title_trgm_gin.sql
