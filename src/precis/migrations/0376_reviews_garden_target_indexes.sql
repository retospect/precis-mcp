-- 0376_reviews_garden_target_indexes.sql
-- Restrict each compact probe to its matching proposal history in page order.
-- Decisions stay on the append-only ledger and use the resolves index.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS reviews_garden_restated_target_idx
    ON reviews (target_id, review_id)
    WHERE target_kind = 'ref' AND verdict = 'proposed'
      AND note LIKE '%"detector": "restated_claim"%';

CREATE INDEX IF NOT EXISTS reviews_garden_retire_target_idx
    ON reviews (target_id, (review_id + 0) DESC)
    WHERE target_kind = 'ref' AND verdict = 'proposed'
      AND note LIKE '%"garden"%' AND note LIKE '%"action": "retire"%';

COMMIT;

-- End of 0376_reviews_garden_target_indexes.sql
