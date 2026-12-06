CREATE FUNCTION job._terminal(state text) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT $1 IN ('succeeded', 'failed', 'cancelled', 'timed-out');
$$;

CREATE FUNCTION job._waiting(state text) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT $1 IN ('waiting_children', 'waiting_time', 'waiting_ask_user', 'waiting_manual_kick', 'parked');
$$;

CREATE FUNCTION job._held(state text, claimed_by core.holder, h core.holder) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT $1 IN ('running', 'cancel_requested') AND $2 = $3
        AND ($3).host IS NOT NULL AND ($3).host <> ''
        AND ($3).process IS NOT NULL AND ($3).process <> ''
        AND ($3).boot IS NOT NULL AND ($3).boot <> '';
$$;

CREATE FUNCTION job._claimable(
    state text, due_at timestamptz, claimed_by core.holder, lease_until timestamptz,
    reclaim boolean
) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT ($1 IN ('queued', 'yielded') AND $2 <= pg_catalog.statement_timestamp())
        OR ($5 AND $1 = 'running' AND core.lease_dead($3, $4));
$$;

CREATE FUNCTION job._actor(actor text) RETURNS void
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR NOT EXISTS (SELECT 1 FROM core.actor AS a WHERE a.slug = $1) THEN
        RAISE EXCEPTION 'Register the actor in core.actor before writing a run';
    END IF;
END;
$$;

CREATE FUNCTION job.put(
    job_type text, executor text, actor text, params jsonb DEFAULT '{}',
    origin text DEFAULT 'background', prio smallint DEFAULT 5, idem_key text DEFAULT NULL,
    parent bigint DEFAULT NULL, due_at timestamptz DEFAULT NULL, thing boolean DEFAULT false,
    title text DEFAULT NULL, text text DEFAULT NULL, target_host text DEFAULT NULL,
    requires jsonb DEFAULT NULL, share_key text DEFAULT NULL, score real DEFAULT NULL,
    deadline timestamptz DEFAULT NULL, data jsonb DEFAULT NULL,
    OUT run bigint, OUT created boolean
)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; violated text;
BEGIN
    IF $10 IS NULL OR (NOT $10 AND ($11 IS NOT NULL OR $12 IS NOT NULL)) THEN
        RAISE EXCEPTION 'Pass a nonnull thing flag; title and text require thing=true';
    END IF;
    LOOP
        IF $7 IS NOT NULL THEN
            SELECT r.id INTO run FROM job.run AS r
            WHERE r.idem_key = $7 AND r.state NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out');
            IF FOUND THEN created := false; RETURN; END IF;
        END IF;
        BEGIN
            IF $1 IS NULL OR $1 = '' OR $2 IS NULL OR $2 = '' THEN
                RAISE EXCEPTION 'Pass a nonempty job type and executor';
            END IF;
            IF $4 IS NULL OR $6 IS NULL THEN
                RAISE EXCEPTION 'Pass nonnull params and priority; use an empty object for empty params';
            END IF;
            IF $5 IS NULL OR $5 NOT IN ('human', 'agent', 'recurring', 'background') THEN
                RAISE EXCEPTION 'Pass human, agent, recurring or background as the origin';
            END IF;
            PERFORM job._actor($3);
            IF $10 THEN
                IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = 'job') THEN
                    RAISE EXCEPTION 'Register the job type in core.type before creating a job thing';
                END IF;
                subject := core.put('job', $3, $11, $12);
            ELSE
                subject := NULL;
            END IF;
            INSERT INTO job.run AS r (id, record, job_type, executor, created_by, params,
                origin, prio, idem_key, parent, due_at, target_host, requires, share_key,
                score, deadline, data)
            VALUES (COALESCE(subject, pg_catalog.nextval('core.record_id_seq'::pg_catalog.regclass)),
                subject, $1, $2, $3, $4, $5, $6, $7, $8,
                COALESCE($9, pg_catalog.statement_timestamp()), $13, $14, $15, $16, $17, $18)
            RETURNING r.id INTO run;
            created := true;
            RETURN;
        EXCEPTION WHEN unique_violation THEN
            GET STACKED DIAGNOSTICS violated = CONSTRAINT_NAME;
            IF violated <> 'run_idem' THEN RAISE; END IF;
            IF pg_catalog.current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
                RAISE EXCEPTION USING ERRCODE = '40001',
                    MESSAGE = 'Retry this transaction at READ COMMITTED to resolve the concurrent idempotency key';
            END IF;
            -- Roll back a losing thing and its events before reading the winner.
        END;
    END LOOP;
END;
$$;

CREATE FUNCTION job.candidates(
    executor text, host text, n integer, only_types text[] DEFAULT NULL,
    not_types text[] DEFAULT NULL, reclaim boolean DEFAULT true
) RETURNS SETOF job.run
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $3 IS NULL OR $3 < 0 OR $6 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnegative candidate count and a nonnull reclaim flag';
    END IF;
    RETURN QUERY SELECT r.* FROM job.run AS r
    WHERE r.executor = $1
      AND r.state NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out')
      AND (r.target_host IS NULL OR r.target_host = $2)
      AND ($4 IS NULL OR r.job_type = ANY($4))
      AND ($5 IS NULL OR NOT (r.job_type = ANY($5)))
      AND job._claimable(r.state, r.due_at, r.claimed_by, r.lease_until, $6)
    ORDER BY CASE WHEN r.state = 'running' THEN 0 ELSE 1 END,
        CASE WHEN r.state = 'running' THEN r.id END,
        r.prio, r.queued_at, r.id
    LIMIT $3 FOR UPDATE OF r SKIP LOCKED;
END;
$$;

CREATE FUNCTION job.lock(
    runs bigint[], executor text, host text, n integer, reclaim boolean DEFAULT true
) RETURNS SETOF job.run
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $4 IS NULL OR $4 < 0 OR $5 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnegative lock count and a nonnull reclaim flag';
    END IF;
    RETURN QUERY SELECT r.* FROM job.run AS r
    JOIN (SELECT u.id, pg_catalog.min(u.ord) AS ord
          FROM pg_catalog.unnest($1) WITH ORDINALITY AS u(id, ord) GROUP BY u.id) AS ranked
        ON ranked.id = r.id
    WHERE r.executor = $2 AND (r.target_host IS NULL OR r.target_host = $3)
      AND job._claimable(r.state, r.due_at, r.claimed_by, r.lease_until, $5)
    ORDER BY ranked.ord LIMIT $4 FOR UPDATE OF r SKIP LOCKED;
END;
$$;

CREATE FUNCTION job.take(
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
        claimed_at = pg_catalog.statement_timestamp(),
        lease_until = pg_catalog.statement_timestamp() + $3, code = $5, reserved = $4,
        started_at = COALESCE(r.started_at, pg_catalog.statement_timestamp()),
        reclaims = r.reclaims + CASE WHEN old.state = 'running' THEN 1 ELSE 0 END
    WHERE r.id = $1 RETURNING r.* INTO fresh;
    IF old.state = 'running' THEN
        INSERT INTO core.event (run, record, event, actor, at, payload)
        VALUES ($1, old.record, 'job.reclaimed', old.created_by, pg_catalog.statement_timestamp(),
            pg_catalog.jsonb_build_object('from', pg_catalog.to_jsonb(old.claimed_by), 'why', why));
    END IF;
    RETURN fresh;
END;
$$;

CREATE FUNCTION job.renew(run bigint, h core.holder, lease interval) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $3 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull lease interval to renew a run'; END IF;
    UPDATE job.run AS r SET lease_until = pg_catalog.statement_timestamp() + $3
    WHERE r.id = $1 AND job._held(r.state, r.claimed_by, $2);
    RETURN FOUND;
END;
$$;
