-- Keep type definitions intact while narrowing automatic artifact requests.
-- The worker that stores derived data writes as the actor 'derive'.
INSERT INTO core.actor (slug) VALUES ('derive') ON CONFLICT DO NOTHING;

DO $$
DECLARE wanted record;
BEGIN
    FOR wanted IN
        SELECT t.slug,
            CASE WHEN t.slug IN ('references', 'scan_geometry', 'paper_note', 'field')
                THEN '{}'::text[] ELSE ARRAY['vector'] END AS derive
        FROM core.type AS t
        WHERE EXISTS (
            SELECT 1 FROM core.type AS present WHERE present.slug = t.slug
                AND (present.slug IN ('tag', 'references', 'scan_geometry',
                    'paper_note', 'field', 'table', 'figure', 'equation')
                    OR starts_with(present.slug, 'card_'))
        )
    LOOP
        PERFORM core.type_put(t.slug, t.code, t.module, t.history, t.purge,
            t.summary, t.retired_after, t.fields, wanted.derive, t.parents)
        FROM core.type AS t WHERE t.slug = wanted.slug;

        DELETE FROM core.work AS w USING core.record AS r
        WHERE w.record = r.id AND r.type = wanted.slug
            AND NOT (w.artifact = ANY(wanted.derive));
    END LOOP;
END;
$$;
