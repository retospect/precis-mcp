-- A job summary is found by meaning: its type derives a vector. Events go
-- through core's event functions instead of statements on core.event.

DO $$
BEGIN
    UPDATE core.type AS t SET derive = '{vector}'
    WHERE t.slug = 'job_summary' AND t.derive = '{}';
    IF NOT EXISTS (SELECT 1 FROM core.type AS t
        WHERE t.slug = 'job_summary' AND t.derive = '{vector}') THEN
        RAISE EXCEPTION 'Give type job_summary the derive list {} or {vector} before this migration';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION job.take(
    run bigint, h core.holder, lease interval, reserved jsonb DEFAULT NULL, code text DEFAULT NULL
) RETURNS job.run
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE old job.run%ROWTYPE; fresh job.run%ROWTYPE; why text;
BEGIN
    IF ($2).host IS NULL OR ($2).host = '' OR ($2).process IS NULL OR ($2).process = ''
       OR ($2).boot IS NULL OR ($2).boot = '' THEN
        RAISE EXCEPTION 'Pass a holder with nonempty host, process and boot fields';
    END IF;
    IF $3 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull lease interval to take a run'; END IF;
    SELECT r.* INTO old FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND OR NOT job._claimable(old.state, old.due_at, old.claimed_by, old.lease_until, true) THEN
        RETURN NULL;
    END IF;
    -- Decide eligibility before registering this boot, which can revive its old lease.
    why := CASE WHEN old.lease_until IS NULL OR old.lease_until <= pg_catalog.statement_timestamp()
        OR old.claimed_by IS NULL THEN 'lease-expired' ELSE 'holder-restarted' END;
    IF NOT EXISTS (SELECT 1 FROM core.holder_seen AS seen
        WHERE seen.host = ($2).host AND seen.process = ($2).process AND seen.boot = ($2).boot) THEN
        PERFORM core.holder_beat($2);
    END IF;
    UPDATE job.run AS r SET state = 'running', claimed_by = $2,
        served_host = ($2).host, served_until = NULL,
        claimed_at = pg_catalog.statement_timestamp(),
        lease_until = pg_catalog.statement_timestamp() + $3, code = $5, reserved = $4,
        started_at = COALESCE(r.started_at, pg_catalog.statement_timestamp()),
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

CREATE OR REPLACE FUNCTION job.event(run bigint, event text, actor text, payload jsonb DEFAULT NULL)
RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint;
BEGIN
    PERFORM job._actor($3);
    -- Prevent deletion of the run between finding its record and inserting the event.
    SELECT r.record INTO subject FROM job.run AS r WHERE r.id = $1 FOR KEY SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing run to write an event'; END IF;
    IF $2 IS NULL OR $2 = '' THEN RAISE EXCEPTION 'Pass a nonempty event name'; END IF;
    RETURN core.event_put($2, $3, $4, subject, $1);
END;
$$;

CREATE OR REPLACE FUNCTION job.sweep(before timestamptz, actor text, n integer DEFAULT 1000)
RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE targets bigint[]; subject bigint; removed bigint := 0; count_removed bigint;
BEGIN
    PERFORM job._actor($2);
    IF $1 IS NULL OR $3 IS NULL OR $3 < 0 THEN
        RAISE EXCEPTION 'Pass a nonnull finish cutoff and a nonnegative sweep count';
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(p.id ORDER BY p.finished_at, p.id), '{}'::bigint[])
    INTO targets FROM (
        SELECT r.id, r.finished_at FROM job.run AS r
        WHERE r.state IN ('succeeded', 'failed', 'cancelled', 'timed-out') AND r.finished_at < $1
        ORDER BY r.finished_at, r.id LIMIT $3 FOR UPDATE SKIP LOCKED
    ) AS p;
    PERFORM core.event_remove(r.id) FROM job.run AS r
    WHERE r.id = ANY(targets) AND r.record IS NULL;
    DELETE FROM job.run AS r WHERE r.id = ANY(targets) AND r.record IS NULL;
    GET DIAGNOSTICS removed = ROW_COUNT;
    IF EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = 'job' AND t.purge) THEN
        FOR subject IN SELECT DISTINCT r.record FROM job.run AS r
            WHERE r.id = ANY(targets) AND r.record IS NOT NULL ORDER BY r.record
        LOOP
            -- The FK lock prevents new runs from joining the thing during purge.
            PERFORM r.id FROM core.record AS r WHERE r.id = subject FOR UPDATE SKIP LOCKED;
            IF NOT FOUND THEN CONTINUE; END IF;
            IF EXISTS (SELECT 1 FROM job.run AS r WHERE r.record = subject AND NOT (r.id = ANY(targets))) THEN
                CONTINUE;
            END IF;
            SELECT pg_catalog.count(*) INTO count_removed FROM job.run AS r WHERE r.record = subject;
            PERFORM core.purge(ARRAY[subject], $2);
            removed := removed + count_removed;
        END LOOP;
    END IF;
    RETURN removed;
END;
$$;
