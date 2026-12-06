-- A memory never sits under another record: it takes neither root nor parent.
-- The registry says so, and a search by meaning filtered to memory then visits
-- memory's own vectors only. Every other column of the type keeps its value.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM core.record AS r
        WHERE r.type = 'memory' AND NOT r.version
            AND (r.root IS NOT NULL OR r.parent IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'A memory sits under another record; move it out before retrying';
    END IF;
    PERFORM core.type_put(t.slug, t.code, t.module, t.history, t.purge, t.summary,
        t.retired_after, t.fields, t.derive, '{}'::text[])
    FROM core.type AS t WHERE t.slug = 'memory';
END;
$$;
