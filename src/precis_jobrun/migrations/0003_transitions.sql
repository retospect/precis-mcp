CREATE FUNCTION job.finish(
    run bigint, h core.holder, state text, error text DEFAULT NULL,
    summary text DEFAULT NULL, footprint jsonb DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE fresh job.run%ROWTYPE; sample real; size_key text := '';
BEGIN
    IF job._terminal($3) IS NOT TRUE THEN
        RAISE EXCEPTION 'Finish with succeeded, failed, cancelled or timed-out';
    END IF;
    UPDATE job.run AS r SET state = $3, finished_at = pg_catalog.statement_timestamp(),
        served_until = pg_catalog.statement_timestamp(),
        error = $4, summary = $5, footprint = $6, lease_until = NULL
    WHERE r.id = $1 AND job._held(r.state, r.claimed_by, $2) RETURNING r.* INTO fresh;
    IF NOT FOUND THEN RETURN false; END IF;
    IF pg_catalog.jsonb_typeof($6 -> 'ru_maxrss_mb') = 'number' THEN
        sample := ($6 ->> 'ru_maxrss_mb')::real;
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

CREATE FUNCTION job.result(
    run bigint, h core.holder, type text, actor text, title text DEFAULT NULL,
    text text DEFAULT NULL, data jsonb DEFAULT NULL, under bigint DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; container bigint;
BEGIN
    SELECT r.record INTO subject FROM job.run AS r
    WHERE r.id = $1 AND job._held(r.state, r.claimed_by, $2) FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    container := COALESCE($8, subject);
    IF container IS NULL THEN
        RAISE EXCEPTION 'Pass the live thing the result belongs under when the run has no thing';
    END IF;
    RETURN core.put($3, $4, $5, $6, $7, root => container);
END;
$$;

CREATE FUNCTION job.yield(run bigint, h core.holder, due_at timestamptz DEFAULT NULL)
RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE job.run AS r SET state = 'yielded', claimed_by = NULL, claimed_at = NULL,
            served_until = pg_catalog.statement_timestamp(),
            lease_until = NULL, queued_at = pg_catalog.statement_timestamp(),
            due_at = COALESCE($3, pg_catalog.statement_timestamp())
        WHERE r.id = $1 AND r.state = 'running' AND job._held(r.state, r.claimed_by, $2)
        RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM changed);
$$;

CREATE FUNCTION job.wait(
    run bigint, h core.holder, state text, wake jsonb DEFAULT NULL, due_at timestamptz DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF job._waiting($3) IS NOT TRUE THEN
        RAISE EXCEPTION 'Wait with waiting_children, waiting_time, waiting_ask_user, waiting_manual_kick or parked';
    END IF;
    UPDATE job.run AS r SET state = $3, wake = $4, claimed_by = NULL, claimed_at = NULL,
        served_until = pg_catalog.statement_timestamp(),
        lease_until = NULL, due_at = COALESCE($5, r.due_at)
    WHERE r.id = $1 AND r.state = 'running' AND job._held(r.state, r.claimed_by, $2);
    RETURN FOUND;
END;
$$;

CREATE FUNCTION job.wake(run bigint, due_at timestamptz DEFAULT NULL) RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE job.run AS r SET state = 'queued', wake = NULL,
            queued_at = pg_catalog.statement_timestamp(),
            due_at = COALESCE($2, pg_catalog.statement_timestamp())
        WHERE r.id = $1 AND job._waiting(r.state) RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM changed);
$$;

CREATE FUNCTION job.cancel(run bigint) RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE current_state text;
BEGIN
    SELECT r.state INTO current_state FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    IF current_state = 'running' THEN
        UPDATE job.run AS r SET state = 'cancel_requested' WHERE r.id = $1;
        RETURN 'cancel_requested';
    ELSIF current_state IN ('queued', 'yielded') OR job._waiting(current_state) THEN
        UPDATE job.run AS r SET state = 'cancelled', finished_at = pg_catalog.statement_timestamp()
        WHERE r.id = $1;
        RETURN 'cancelled';
    END IF;
    RETURN current_state;
END;
$$;

CREATE FUNCTION job.close(
    run bigint, state text, error text DEFAULT NULL, expect text[] DEFAULT NULL, force boolean DEFAULT false
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF job._terminal($2) IS NOT TRUE THEN
        RAISE EXCEPTION 'Close with succeeded, failed, cancelled or timed-out';
    END IF;
    IF $5 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull force flag to close a run'; END IF;
    UPDATE job.run AS r SET state = $2, finished_at = pg_catalog.statement_timestamp(),
        served_until = CASE WHEN r.state IN ('running', 'cancel_requested')
            THEN pg_catalog.statement_timestamp() ELSE r.served_until END,
        error = $3, lease_until = NULL
    WHERE r.id = $1 AND NOT job._terminal(r.state)
      AND ($4 IS NULL OR r.state = ANY($4))
      AND (r.state NOT IN ('running', 'cancel_requested') OR $5
           OR core.lease_dead(r.claimed_by, r.lease_until));
    RETURN FOUND;
END;
$$;

CREATE FUNCTION job.retry(run bigint, actor text, due_at timestamptz DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE old job.run%ROWTYPE; fresh bigint; violated text;
BEGIN
    SELECT r.* INTO old FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND OR job._terminal(old.state) IS NOT TRUE THEN
        RAISE EXCEPTION 'Pass an existing terminal run to retry';
    END IF;
    LOOP
        SELECT r.id INTO fresh FROM job.run AS r WHERE r.retry_of = $1;
        IF FOUND THEN RETURN fresh; END IF;
        IF old.idem_key IS NOT NULL THEN
            SELECT r.id INTO fresh FROM job.run AS r WHERE r.idem_key = old.idem_key
                AND r.state NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out');
            IF FOUND THEN RETURN fresh; END IF;
        END IF;
        BEGIN
            PERFORM job._actor($2);
            INSERT INTO job.run AS r (record, attempt, retry_of, parent, job_type, executor,
                target_host, params, requires, origin, share_key, prio, score, idem_key,
                deadline, due_at, created_by)
            VALUES (old.record, old.attempt + 1, old.id, old.parent, old.job_type, old.executor,
                old.target_host, old.params, old.requires, old.origin, old.share_key, old.prio,
                old.score, old.idem_key, old.deadline,
                COALESCE($3, pg_catalog.statement_timestamp()), $2)
            RETURNING r.id INTO fresh;
            RETURN fresh;
        EXCEPTION WHEN unique_violation THEN
            GET STACKED DIAGNOSTICS violated = CONSTRAINT_NAME;
            IF violated NOT IN ('run_retry', 'run_idem', 'run_record') THEN RAISE; END IF;
            IF pg_catalog.current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
                RAISE EXCEPTION USING ERRCODE = '40001',
                    MESSAGE = 'Retry this transaction at READ COMMITTED to resolve the concurrent retry';
            END IF;
            IF violated = 'run_record' THEN RAISE; END IF;
        END;
    END LOOP;
END;
$$;
