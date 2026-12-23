-- A stopped worker may leave a handle in cancel_requested. This grant
-- preserves the cancellation and the complete charge. Never make such a
-- run eligible for ordinary claim or dispatch.
CREATE FUNCTION job.adopt_cancel(run bigint, h core.holder, lease interval)
RETURNS job.run
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE old job.run%ROWTYPE; fresh job.run%ROWTYPE; stamp timestamptz;
BEGIN
    SELECT r.* INTO old FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND OR old.state <> 'cancel_requested'
       OR old.target_host IS DISTINCT FROM ($2).host
       OR (old.claimed_by).host IS DISTINCT FROM ($2).host
       OR NOT (old.handle_open OR old.data->>'submit_attempt' IS NOT NULL
                              OR old.data->>'submit_started_at' IS NOT NULL)
       OR core.lease_dead(old.claimed_by, old.lease_until) IS NOT TRUE
       OR $3 IS NULL OR $3 <= interval '0 seconds'
    THEN RETURN NULL; END IF;
    -- The node must already have registered itself. Watching a cancel
    -- never registers a boot on behalf of an absent worker.
    PERFORM 1 FROM core.holder_seen AS seen
    WHERE seen.host = ($2).host AND seen.process = ($2).process
      AND seen.boot = ($2).boot FOR SHARE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    stamp := pg_catalog.clock_timestamp();
    UPDATE job.run AS r SET claimed_by = $2, claimed_at = stamp,
        claim_generation = greatest(r.claim_generation + 1, 2),
        lease_until = stamp + $3, reclaims = r.reclaims + 1
    WHERE r.id = $1 RETURNING r.* INTO fresh;
    PERFORM core.event_put('job.reclaimed', old.created_by,
        pg_catalog.jsonb_build_object('from', pg_catalog.to_jsonb(old.claimed_by),
                                      'why', 'cancel-pending'),
        old.record, $1);
    RETURN fresh;
END;
$$;
