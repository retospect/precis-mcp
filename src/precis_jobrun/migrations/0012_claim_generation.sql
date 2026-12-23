-- Advance the generation on every take, including wake and yield.
-- This changes the writer ABI. Install only with the old writers drained.
SET LOCAL lock_timeout = '5s';

ALTER TABLE job.run
    ADD COLUMN claim_generation bigint NOT NULL DEFAULT 0 CHECK (claim_generation >= 0);

-- A late heartbeat cannot advertise a boot this process slot replaced.
-- Preserve the tombstone even after all the old boot's runs are gone.
CREATE TABLE job.retired_boot (
    host text NOT NULL,
    process text NOT NULL,
    boot text NOT NULL,
    PRIMARY KEY (host, process, boot)
);

CREATE FUNCTION job._boot(h core.holder, advertise boolean) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE previous text;
BEGIN
    IF NOT $2 THEN
        PERFORM 1 FROM core.holder_seen AS seen
        WHERE seen.host = ($1).host AND seen.process = ($1).process AND seen.boot = ($1).boot
        FOR SHARE;
        IF FOUND THEN RETURN true; END IF;
    END IF;
    -- Serialize first registration as well as boot replacement. Ordinary
    -- takes share the existing row lock without rewriting the heartbeat.
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        'job.boot/' || pg_catalog.jsonb_build_array(($1).host, ($1).process)::text, 0));
    SELECT seen.boot INTO previous FROM core.holder_seen AS seen
    WHERE seen.host = ($1).host AND seen.process = ($1).process FOR UPDATE;
    IF EXISTS (SELECT 1 FROM job.retired_boot AS dead
        WHERE dead.host = ($1).host AND dead.process = ($1).process AND dead.boot = ($1).boot)
    THEN RETURN false; END IF;
    IF previous IS NOT NULL AND previous <> ($1).boot THEN
        IF $2 IS NOT TRUE THEN RETURN false; END IF;
        INSERT INTO job.retired_boot VALUES (($1).host, ($1).process, previous)
        ON CONFLICT DO NOTHING;
    END IF;
    PERFORM core.holder_beat($1);
    RETURN true;
END;
$$;

-- An exact generation is required even if one boot retakes its own run.
-- Test the clock *after* waiting for the run and its boot.
CREATE FUNCTION job._owns(run bigint, h core.holder, generation bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE locked job.run%ROWTYPE;
BEGIN
    SELECT r.* INTO locked FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND OR $3 IS NULL OR $3 <= 0 OR locked.claim_generation <> $3
       OR job._held(locked.state, locked.claimed_by, $2) IS NOT TRUE
       OR locked.lease_until IS NULL THEN RETURN false; END IF;
    PERFORM 1 FROM core.holder_seen AS seen
    WHERE seen.host = ($2).host AND seen.process = ($2).process AND seen.boot = ($2).boot
    FOR SHARE;
    RETURN FOUND AND locked.lease_until > pg_catalog.clock_timestamp();
END;
$$;

CREATE OR REPLACE FUNCTION job.take(
    run bigint, h core.holder, lease interval, reserved jsonb DEFAULT NULL, code text DEFAULT NULL
) RETURNS job.run
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE old job.run%ROWTYPE; fresh job.run%ROWTYPE; why text; stamp timestamptz;
BEGIN
    IF ($2).host IS NULL OR ($2).host = '' OR ($2).process IS NULL OR ($2).process = ''
       OR ($2).boot IS NULL OR ($2).boot = '' THEN
        RAISE EXCEPTION 'Pass a holder with nonempty host, process and boot fields';
    END IF;
    IF $3 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull lease interval to take a run'; END IF;
    SELECT r.* INTO old FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND OR NOT job._claimable(old.state, old.due_at, old.claimed_by, old.lease_until, true)
       OR job._hold_blocks(old.state, old.handle_open, old.parent, old.record, old.data) THEN
        RETURN NULL;
    END IF;
    -- Only a heartbeat may replace an existing boot.
    why := CASE WHEN old.lease_until IS NULL OR old.lease_until <= pg_catalog.statement_timestamp()
        OR old.claimed_by IS NULL THEN 'lease-expired' ELSE 'holder-restarted' END;
    IF NOT job._boot($2, false) THEN RETURN NULL; END IF;
    stamp := pg_catalog.clock_timestamp();
    UPDATE job.run AS r SET state = 'running', claimed_by = $2,
        served_host = ($2).host, served_until = NULL,
        claimed_at = stamp,
        claim_generation = CASE WHEN r.claim_generation = 0 AND r.started_at IS NOT NULL
                                THEN 2 ELSE r.claim_generation + 1 END,
        lease_until = stamp + $3, code = $5, reserved = $4,
        started_at = COALESCE(r.started_at, stamp),
        reclaims = r.reclaims + CASE WHEN old.state = 'running' THEN 1 ELSE 0 END
    WHERE r.id = $1 RETURNING r.* INTO fresh;
    IF old.state = 'running' THEN
        PERFORM core.event_put('job.reclaimed', old.created_by,
            pg_catalog.jsonb_build_object('from', pg_catalog.to_jsonb(old.claimed_by), 'why', why),
            old.record, $1);
    END IF;
    RETURN fresh;
END;
$$;

DROP FUNCTION job.renew(bigint, core.holder, interval);
CREATE FUNCTION job.renew(run bigint, h core.holder, generation bigint, lease interval) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $4 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull lease interval to renew a run'; END IF;
    IF $4 <= interval '0' THEN RETURN false; END IF;
    IF NOT job._owns($1, $2, $3) THEN RETURN false; END IF;
    UPDATE job.run AS r SET lease_until = pg_catalog.clock_timestamp() + $4
    WHERE r.id = $1;
    RETURN FOUND;
END;
$$;

DROP FUNCTION job.deadline(bigint, timestamptz, core.holder);
CREATE FUNCTION job.deadline(run bigint, at timestamptz, h core.holder DEFAULT NULL, generation bigint DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $2 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull timestamp with time zone for the run deadline';
    END IF;
    IF $3 IS NOT DISTINCT FROM NULL::core.holder THEN
        IF $4 IS NOT NULL THEN RETURN false; END IF;
    ELSIF NOT job._owns($1, $3, $4) THEN RETURN false; END IF;
    UPDATE job.run AS r SET deadline = $2
    WHERE r.id = $1 AND (
        ($3 IS NOT DISTINCT FROM NULL::core.holder AND NOT job._terminal(r.state))
        OR job._held(r.state, r.claimed_by, $3)
    );
    RETURN FOUND;
END;
$$;

DROP FUNCTION job.handle_set(bigint, core.holder, jsonb);
CREATE FUNCTION job.handle_set(run bigint, h core.holder, generation bigint, handle jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT job._owns($1, $2, $3) THEN RETURN false; END IF;
    UPDATE job.run AS r SET handle = $4, handle_open = true
    WHERE r.id = $1;
    RETURN FOUND;
END;
$$;

DROP FUNCTION job.finish(bigint, core.holder, text, text, text, jsonb);
CREATE FUNCTION job.finish(
    run bigint, h core.holder, generation bigint, state text, error text DEFAULT NULL,
    summary text DEFAULT NULL, footprint jsonb DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE fresh job.run%ROWTYPE; sample real; size_key text := '';
BEGIN
    IF NOT job._owns($1, $2, $3) THEN RETURN false; END IF;
    IF job._terminal($4) IS NOT TRUE THEN
        RAISE EXCEPTION 'Finish with succeeded, failed, cancelled or timed-out';
    END IF;
    UPDATE job.run AS r SET state = $4, finished_at = pg_catalog.statement_timestamp(),
        served_until = pg_catalog.statement_timestamp(),
        error = $5, summary = $6, footprint = $7, lease_until = NULL
    WHERE r.id = $1 RETURNING r.* INTO fresh;
    IF NOT FOUND THEN RETURN false; END IF;
    IF pg_catalog.jsonb_typeof($7 -> 'ru_maxrss_mb') = 'number' THEN
        sample := ($7 ->> 'ru_maxrss_mb')::real;
        IF pg_catalog.jsonb_typeof(fresh.data -> 'size' -> 'name') = 'string'
           AND pg_catalog.jsonb_typeof(fresh.data -> 'size' -> 'value') = 'string' THEN
            size_key := (fresh.data -> 'size' ->> 'name') || '=' || (fresh.data -> 'size' ->> 'value');
        END IF;
        INSERT INTO job.footprint AS f (job_type, size, n, samples, updated_at)
        VALUES (fresh.job_type, size_key, 1, ARRAY[sample], pg_catalog.statement_timestamp())
        ON CONFLICT ON CONSTRAINT footprint_pkey DO UPDATE
        SET n = f.n + 1,
            samples = f.samples[GREATEST(1, pg_catalog.cardinality(f.samples) - 198):] || EXCLUDED.samples,
            updated_at = EXCLUDED.updated_at;
    END IF;
    RETURN true;
END;
$$;

DROP FUNCTION job.result(bigint, core.holder, text, text, text, text, jsonb, bigint);
CREATE FUNCTION job.result(
    run bigint, h core.holder, generation bigint, type text, actor text, title text DEFAULT NULL,
    text text DEFAULT NULL, data jsonb DEFAULT NULL, under bigint DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; container bigint;
BEGIN
    IF NOT job._owns($1, $2, $3) THEN RETURN NULL; END IF;
    SELECT r.record INTO subject FROM job.run AS r
    WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    container := COALESCE($9, subject);
    IF container IS NULL THEN
        RAISE EXCEPTION 'Pass the live thing the result belongs under when the run has no thing';
    END IF;
    RETURN core.put($4, $5, $6, $7, $8, root => container);
END;
$$;

DROP FUNCTION job.yield(bigint, core.holder, timestamptz);
CREATE FUNCTION job.yield(run bigint, h core.holder, generation bigint, due_at timestamptz DEFAULT NULL)
RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT job._owns($1, $2, $3) THEN RETURN false; END IF;
    UPDATE job.run AS r SET state = 'yielded', claimed_by = NULL, claimed_at = NULL,
        served_until = pg_catalog.statement_timestamp(),
        lease_until = NULL, queued_at = pg_catalog.statement_timestamp(),
        due_at = COALESCE($4, pg_catalog.statement_timestamp())
    WHERE r.id = $1 AND r.state = 'running';
    RETURN FOUND;
END;
$$;

DROP FUNCTION job.wait(bigint, core.holder, text, jsonb, timestamptz);
CREATE FUNCTION job.wait(
    run bigint, h core.holder, generation bigint, state text, wake jsonb DEFAULT NULL, due_at timestamptz DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT job._owns($1, $2, $3) THEN RETURN false; END IF;
    IF job._waiting($4) IS NOT TRUE THEN
        RAISE EXCEPTION 'Wait with waiting_children, waiting_time, waiting_ask_user, waiting_manual_kick or parked';
    END IF;
    UPDATE job.run AS r SET state = $4, wake = $5, claimed_by = NULL, claimed_at = NULL,
        served_until = pg_catalog.statement_timestamp(),
        lease_until = NULL, due_at = COALESCE($6, r.due_at)
    WHERE r.id = $1 AND r.state = 'running';
    RETURN FOUND;
END;
$$;
