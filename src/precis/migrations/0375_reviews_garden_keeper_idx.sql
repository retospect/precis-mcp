-- 0375_reviews_garden_keeper_idx.sql
--
-- _compact_related's restated_claim match pairs a proposal's target
-- memory with its keeper, and the keeper lives only inside the JSON note
-- (garden.payload.keeper). The keeper side used to read every
-- 'proposed'-verdict graph-garden row and keep the window's refs in
-- Python — decided proposals keep that verdict on the append-only ledger
-- (a decision appends a garden.resolves row; it never rewrites the
-- proposal row), so the scan grew with history until it outran the
-- detector deadline on every pass (gr800411).
--
-- reviews_garden_keeper_idx keys on (keeper handle, target_id,
-- review_id): the extracted keeper handle scopes the span to rows naming
-- one of the firing refs, and the composite key serves each keeper's
-- history in the read's page order — the lateral read takes the next
-- COMPACT_KEEPER_HISTORY_CAP entries past the cursor saved on the run's
-- meta.garden (compact:restated:<ref>:t/:r), qualifies decided-ness per
-- page row against the resolves index, and reports at most
-- COMPACT_RELATED_CAP live partners — a busy keeper's deeper history is
-- paged through over passes, never walked in one pass, and a fixed
-- prefix cannot hide pending partners behind an unchanged first page
-- (review td800465). Regex substring, not note::jsonb: a non-JSON note
-- must not abort the INSERT the index expression is evaluated for —
-- substring yields NULL on no match. Partial on the garden actor's
-- 'proposed' restated_claim target rows, matching the read's
-- predicates, so non-garden, terminal-verdict and other-detector rows
-- never enter it.
--
-- reviews_garden_resolves_idx keys on the review id a decision row
-- resolves, extracted as text so an oversize or absent id cannot abort
-- the INSERT either (the probe compares it to review_id::text). The
-- decided-check that used to LIKE-scan the ledger — or every review on
-- a pending proposal's target — becomes one index-only dive per
-- proposal row (review td800465: a busy keeper's decided history must
-- not reach the fetch at all). Partial on the resolves marker, which
-- only garden decision rows carry.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS reviews_garden_keeper_idx
    ON reviews (substring(note from '"keeper": "(me[0-9]+)"'),
                target_id, review_id)
    WHERE actor = 'graph-garden' AND target_kind = 'ref'
      AND verdict = 'proposed'
      AND note LIKE '%"detector": "restated_claim"%';

CREATE INDEX IF NOT EXISTS reviews_garden_resolves_idx
    ON reviews (substring(note from '"resolves": (\d+)'))
    WHERE note LIKE '%"resolves"%';

COMMIT;

-- End of 0375_reviews_garden_keeper_idx.sql
