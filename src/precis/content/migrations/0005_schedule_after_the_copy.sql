-- The schedule pass (precis.todocore.schedule) logs each spawn as the actor
-- 'schedule'. The copy registered only the actors its source data named, so
-- an installation whose recurring todos never fired had none.
INSERT INTO core.actor (slug) VALUES ('schedule') ON CONFLICT DO NOTHING;

-- On a copied installation, carry what the copy left behind that the
-- schedule pass reads. port.thing_source lists the copied old ids, and a
-- copied thing keeps its old id on core.
--
-- * schedule.last_fired: the time of each copied recurring todo's newest old
--   schedule:spawn event, the watermark the pass keeps. The copy carried no
--   ref_events, and a tick retired before the copy left no child behind.
-- * The plain child-failed tag on copied tick todos whose OPEN
--   child-failed:<job> tag the copy cut (port.tag_cut): the previous-tick
--   guard reads it, and core writes the plain name.
--
-- Without the copy's tables (a new installation, or one not copied yet) this
-- block does nothing. A core mint's newer watermark is kept.
DO $$
DECLARE ticks bigint[];
BEGIN
    IF to_regclass('port.thing_source') IS NULL
        OR to_regclass('public.ref_events') IS NULL
        OR to_regclass('public.ref_tags') IS NULL
        OR to_regclass('public.tags') IS NULL THEN
        RETURN;
    END IF;

    EXECUTE $sql$
        INSERT INTO core.state (record, key, value, updated_at)
        SELECT r.id, 'schedule.last_fired',
            to_jsonb(to_char(max(e.ts) AT TIME ZONE 'UTC',
                'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')),
            max(e.ts)
        FROM core.record r
        JOIN port.thing_source t ON t.ref_id = r.id
        JOIN public.ref_events e ON e.ref_id = r.id
            AND e.source = 'schedule' AND e.event = 'spawn'
        WHERE r.type = 'todo' AND r.retired_at IS NULL AND r.data ? 'schedule'
        GROUP BY r.id
        ON CONFLICT ON CONSTRAINT state_record_key DO NOTHING
    $sql$;

    EXECUTE $sql$
        SELECT coalesce(array_agg(DISTINCT c.id ORDER BY c.id), '{}')
        FROM core.record c
        JOIN port.thing_source t ON t.ref_id = c.id
        JOIN public.ref_tags rt ON rt.ref_id = c.id
        JOIN public.tags g ON g.tag_id = rt.tag_id
        WHERE c.type = 'todo' AND c.retired_at IS NULL
            AND c.data ? 'spawned_for_tick'
            AND g.namespace = 'OPEN' AND g.value LIKE 'child-failed:%'
    $sql$ INTO ticks;
    IF cardinality(ticks) > 0 THEN
        PERFORM core.tag(ticks, core._tag_id('child-failed', 'precis-content'),
            'precis-content');
    END IF;
END $$;
