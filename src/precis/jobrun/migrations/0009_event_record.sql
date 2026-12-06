-- Parent audit events outlive the queue attempt they describe.
DROP FUNCTION job.event(bigint, text, text, jsonb);

CREATE FUNCTION job.event(run bigint, event text, actor text, payload jsonb DEFAULT NULL,
    record bigint DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; parent bigint;
BEGIN
    PERFORM job._actor($3);
    -- Keep the run stable until the event has been inserted.
    SELECT r.record, r.parent INTO subject, parent FROM job.run AS r
        WHERE r.id = $1 FOR KEY SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing run to write an event'; END IF;
    IF $2 IS NULL OR $2 = '' THEN RAISE EXCEPTION 'Pass a nonempty event name'; END IF;
    IF $5 IS NOT NULL AND $5 IS DISTINCT FROM subject AND $5 IS DISTINCT FROM parent THEN
        RAISE EXCEPTION 'Pass the run thing or parent as the event record';
    END IF;
    RETURN core.event_put($2, $3, $4, COALESCE($5, subject), $1);
END;
$$;

DROP FUNCTION job.prio(bigint[], smallint);

CREATE FUNCTION job.prio(runs bigint[], prio smallint) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE changed bigint;
BEGIN
    IF $1 IS NULL OR pg_catalog.array_position($1, NULL::bigint) IS NOT NULL THEN
        RAISE EXCEPTION 'Pass a nonnull array of run numbers without null elements';
    END IF;
    IF $2 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull smallint priority';
    END IF;
    UPDATE job.run AS r SET prio = $2
    WHERE r.id = ANY($1) AND r.state NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out');
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed;
END;
$$;
