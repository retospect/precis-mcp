-- 0372_doi_clean_validate.sql
--
-- Validate ref_identifiers_doi_clean, the CHECK 0359 added NOT VALID
-- over legacy DOI rows with trailing citation punctuation (gr763049).
-- The nightly reconcile canonicalised the lone rows, and the six pairs
-- it could only audit were merged by hand on 2026-11-29; the dry run of
-- `precis reconcile-duplicates` then listed no stored DOI with trailing
-- punctuation. The sweep cannot finish the step itself: VALIDATE is DDL
-- and the sweep does not run as the owner, so the post-migration check
-- kept naming the constraint (gr791546).
--
-- Data must not fail a deploy: the block validates only when no stored
-- DOI violates the check. Otherwise it leaves the constraint NOT VALID
-- with a NOTICE, and the post-migration check keeps naming it until
-- `precis reconcile-duplicates --apply` has cleaned the rows. New rows
-- cannot add a violation meanwhile: the 0359 trigger stores the
-- canonical form and the NOT VALID check already holds for every write.
--
-- VALIDATE takes SHARE UPDATE EXCLUSIVE: reads and writes continue.
--
-- Forward-only (ADR 0005). Idempotent.

BEGIN;

SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    dirty bigint;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'ref_identifiers_doi_clean'
           AND conrelid = 'ref_identifiers'::regclass
           AND NOT convalidated
    ) THEN
        RETURN;  -- already valid
    END IF;
    SELECT count(*) INTO dirty
      FROM ref_identifiers
     WHERE id_kind = 'doi'
       AND id_value <> ref_identifiers_doi_canonical(id_value);
    IF dirty > 0 THEN
        RAISE NOTICE
            'ref_identifiers_doi_clean left NOT VALID: % stored DOI row(s) are not canonical; run precis reconcile-duplicates --apply, repair the audited pairs, then validate',
            dirty;
        RETURN;
    END IF;
    ALTER TABLE ref_identifiers VALIDATE CONSTRAINT ref_identifiers_doi_clean;
END;
$$;

COMMIT;

-- End of 0372_doi_clean_validate.sql
