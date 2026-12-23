-- A user's first write needs the same author name as a returning user's.
-- The port imports registered and historical names, which can omit accounts
-- with no earlier writes. An actor names a writer and confers no permissions.
DO $$
DECLARE authors text[];
BEGIN
    IF to_regclass('public.web_users') IS NULL THEN
        RETURN;
    END IF;
    SELECT array_agg(DISTINCT 'user:' || lower(btrim(abbrev))) INTO authors
    FROM public.web_users WHERE btrim(abbrev) <> '';

    -- On a fresh port this runs before the registry copy. Give existing
    -- actors their original metadata and leave any copied definition intact.
    IF to_regclass('public.actors') IS NOT NULL THEN
        INSERT INTO core.actor (slug, description, created_at)
        SELECT slug, description, created_at FROM public.actors WHERE slug = ANY(authors)
        ON CONFLICT (slug) DO NOTHING;
    END IF;
    INSERT INTO core.actor (slug)
    SELECT unnest(authors) ON CONFLICT (slug) DO NOTHING;
END $$;
