CREATE FUNCTION job.deadline(run bigint, at timestamptz, h core.holder DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $2 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull timestamp with time zone for the run deadline';
    END IF;
    UPDATE job.run AS r SET deadline = $2
    WHERE r.id = $1 AND (
        ($3 IS NOT DISTINCT FROM NULL::core.holder AND NOT job._terminal(r.state))
        OR job._held(r.state, r.claimed_by, $3)
    );
    RETURN FOUND;
END;
$$;
