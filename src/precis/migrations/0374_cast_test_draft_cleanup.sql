-- 0374_cast_test_draft_cleanup.sql
--
-- gr690199 A4 hygiene: retire the two leftover nidra TEST cast drafts the
-- backlog names — cast-nidra-test-546c21 and nidra-test-546c21. Test
-- artifacts, not daily casts: they should not have to age 14 days through
-- the cast-draft retention pass before leaving the index. Soft-retire
-- (retired_at), the same posture as the retention pass — the rows and
-- their chunks stay recoverable at the SQL layer.
--
-- Matched by ref_identifiers (the draft slug) with a title fallback, and
-- re-checked against retired_at, so the migration is idempotent.
--
-- Forward-only (ADR 0005).

BEGIN;

UPDATE refs r
   SET retired_at = now(),
       updated_at = now(),
       meta = r.meta || jsonb_build_object(
           'retention', jsonb_build_object(
               'reason', 'gr690199-a4-test-draft-cleanup',
               'at', now() AT TIME ZONE 'UTC'
           )
       )
 WHERE r.retired_at IS NULL
   AND r.kind = 'draft'
   AND (
       EXISTS (
           SELECT 1
             FROM ref_identifiers ri
            WHERE ri.ref_id = r.ref_id
              AND ri.id_value IN ('cast-nidra-test-546c21',
                                  'nidra-test-546c21')
       )
       OR r.title IN ('cast-nidra-test-546c21', 'nidra-test-546c21')
   );

COMMIT;
