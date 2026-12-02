-- 0384_identifier_aliases.sql
-- gr833858: Add the identifier storage before registration and backfill.

BEGIN;

CREATE TABLE IF NOT EXISTS identifier_schemes (
    scheme text PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS ref_aliases (
    scheme text NOT NULL REFERENCES identifier_schemes (scheme),
    value text NOT NULL CHECK (value <> '' AND value !~ '^[[:space:]]|[[:space:]]$'),
    ref_id bigint NOT NULL REFERENCES refs (ref_id) ON DELETE CASCADE,
    PRIMARY KEY (scheme, value)
);

CREATE INDEX IF NOT EXISTS ref_aliases_ref_id_idx ON ref_aliases (ref_id);

ALTER TABLE refs ADD COLUMN IF NOT EXISTS code text
    CHECK (code <> '' AND code !~ '^[[:space:]]|[[:space:]]$');

CREATE UNIQUE INDEX IF NOT EXISTS refs_code_uidx ON refs (code) WHERE code IS NOT NULL;

COMMIT;
