-- Operator-run on a reviewed copy, never at startup. Keep archived versions intact.
BEGIN;
SET LOCAL lock_timeout = '5s';

UPDATE core.record SET pos = id::double precision
WHERE NOT version AND root IS NOT NULL AND pos IS NULL;

-- Copy the whole detail verbatim. Keep the original payload, including line breaks.
UPDATE core.record
SET text = data->>'detail',
    hash = core._record_hash(type, title, data->>'detail', data, blob)
WHERE type = 'alert' AND NOT version AND COALESCE(text, '') = ''
  AND jsonb_typeof(data->'detail') = 'string' AND data->>'detail' <> '';
COMMIT;
