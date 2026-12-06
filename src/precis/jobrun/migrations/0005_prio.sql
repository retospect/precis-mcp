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
    WHERE r.id = ANY($1) AND r.state IN ('queued', 'yielded');
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed;
END;
$$;
