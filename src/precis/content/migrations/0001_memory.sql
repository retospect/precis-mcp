-- Registry rows use the same definitions as precis.port's registry copy.
-- Inverse names refer to the lexically first canonical name, as in the copy.
DO $$
DECLARE wanted record; existing record;
BEGIN
    -- Columns are named: the registry may gain columns between releases.
    FOR wanted IN SELECT * FROM (VALUES
        ('memory'::text, 'me'::text, 'memory'::text, true, false, NULL::jsonb,
            ARRAY['vector','keyword','summary'], NULL::text[]),
        ('tag', 'tg', 'core', false, false, NULL::jsonb,
            ARRAY['vector','keyword','summary'], NULL::text[])
    ) AS definitions(slug, code, module, history, purge, fields, derive, parents) LOOP
        INSERT INTO core.type (slug, code, module, history, purge, fields, derive, parents)
        VALUES (wanted.slug, wanted.code, wanted.module, wanted.history, wanted.purge,
            wanted.fields, wanted.derive, wanted.parents)
        ON CONFLICT (slug) DO NOTHING;
        SELECT t.slug, t.code, t.module, t.history, t.purge, t.fields, t.derive, t.parents
            INTO existing FROM core.type AS t WHERE t.slug = wanted.slug;
        IF existing IS DISTINCT FROM wanted THEN
            RAISE EXCEPTION 'Unequal core.type %; reconcile the registry before retrying', wanted.slug;
        END IF;
    END LOOP;
END;
$$;

DO $$
DECLARE wanted core.link_type; existing core.link_type;
BEGIN
    -- Both directions are inserted together so the inverse FK can be checked.
    CREATE TEMP TABLE pg_temp.memory_link_types (LIKE core.link_type) ON COMMIT DROP;
    INSERT INTO pg_temp.memory_link_types
        (slug, inverse, symmetrical, acyclic, single, src_types, dst_types) VALUES
        ('cited-by', NULL, false, false, false, NULL, NULL),
        ('cites', 'cited-by', false, false, false, NULL, NULL),
        ('derived-from', NULL, false, false, false, NULL, NULL),
        ('derived-into', 'derived-from', false, false, false, NULL, NULL),
        ('contains', NULL, false, true, false, NULL, NULL),
        ('part-of', 'contains', false, true, false, NULL, NULL),
        ('qualified-by', NULL, false, false, false, NULL, NULL),
        ('qualifies', 'qualified-by', false, false, false, NULL, NULL),
        ('superseded-by', NULL, false, false, false, NULL, NULL),
        ('supersedes', 'superseded-by', false, false, false, NULL, NULL),
        ('supports', 'supported-by', false, false, false, NULL, NULL),
        ('supported-by', NULL, false, false, false, NULL, NULL),
        ('disputes', NULL, false, false, false, NULL, NULL),
        ('contradicted-by', NULL, false, false, false, ARRAY['memory'], ARRAY['memory']),
        ('contradicts', 'contradicted-by', false, false, false, ARRAY['memory'], ARRAY['memory']),
        ('entailed-by', NULL, false, false, false, NULL, NULL),
        ('entails', 'entailed-by', false, false, false, NULL, NULL),
        ('generalises', NULL, false, true, false, NULL, NULL),
        ('specialises', 'generalises', false, true, false, NULL, NULL),
        ('has-instance', NULL, false, false, false, NULL, NULL),
        ('instance-of', 'has-instance', false, false, false, NULL, NULL),
        ('explains', NULL, false, false, false, NULL, NULL),
        ('refines', NULL, false, false, false, NULL, NULL),
        ('related-to', NULL, true, false, false, NULL, NULL),
        ('see-also', NULL, false, false, false, NULL, NULL),
        ('considered', NULL, false, false, false, NULL, NULL),
        ('selects', NULL, false, false, false, ARRAY['memory'], ARRAY['part','component']),
        ('rejects', NULL, false, false, false, ARRAY['memory'], ARRAY['part','component']);
    INSERT INTO core.link_type SELECT * FROM pg_temp.memory_link_types
        ON CONFLICT (slug) DO NOTHING;
    FOR wanted IN SELECT * FROM pg_temp.memory_link_types LOOP
        SELECT * INTO existing FROM core.link_type WHERE slug = wanted.slug;
        IF existing IS DISTINCT FROM wanted THEN
            RAISE EXCEPTION 'Unequal core.link_type %; reconcile the registry before retrying', wanted.slug;
        END IF;
    END LOOP;
END;
$$;

DO $$
DECLARE namespace text; subject bigint;
BEGIN
    INSERT INTO core.actor (slug) VALUES ('precis-content') ON CONFLICT DO NOTHING;
    FOREACH namespace IN ARRAY ARRAY['STATUS','PRIO','alert-state'] LOOP
        SELECT a.record INTO subject FROM core.alias a
            WHERE a.scheme = 'tag' AND a.value = namespace || ':';
        IF NOT FOUND THEN
            subject := core.put('tag', 'precis-content', title => namespace,
                data => '{"single":true}'::jsonb);
            PERFORM core.name('tag', namespace || ':', subject, 'precis-content');
        ELSIF NOT EXISTS (
            SELECT 1 FROM core.record r WHERE r.id = subject AND r.type = 'tag'
                AND r.title = namespace AND r.data = '{"single":true}'::jsonb
                AND r.root IS NULL AND r.parent IS NULL AND NOT r.version
                AND r.retired_at IS NULL
        ) THEN
            RAISE EXCEPTION 'Unequal tag namespace %; reconcile it before retrying', namespace;
        END IF;
    END LOOP;
END;
$$;
