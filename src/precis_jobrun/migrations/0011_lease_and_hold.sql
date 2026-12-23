-- One lease record per todo or gripe, one owner hold per held owner, and the
-- result-apply state on the run (gr8888377, design S0). The tables start
-- empty and nothing writes them yet, so claiming behaves exactly as before.
--
-- ALTER TABLE job.run takes ACCESS EXCLUSIVE on a table every worker polls.
-- The lock wait is bounded: the runner (mcp_dispatch_pg.migrate.Runner.migrate)
-- applies each file in one transaction on an autocommit connection, so this
-- SET LOCAL lasts exactly as long as this file. A timeout rolls the whole file
-- back; retry the deploy.
--
-- Order: this file lands together with the jobrun API commit (Run reads
-- r.apply), only after Reto's approval. Deploy migrates first, then restarts.

SET LOCAL lock_timeout = '5s';

CREATE TABLE job.lease (
    record bigint PRIMARY KEY REFERENCES core.record (id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('run', 'session', 'person')),
    run bigint REFERENCES job.run (id) ON DELETE CASCADE,
    holder text NOT NULL CHECK (holder <> ''),
    until timestamptz,
    why text,
    taken_at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    created_by text NOT NULL REFERENCES core.actor (slug),
    CHECK ((kind = 'run') = (run IS NOT NULL)),
    CHECK ((kind = 'run') = (until IS NULL))
);
CREATE UNIQUE INDEX lease_run ON job.lease (run) WHERE run IS NOT NULL;

CREATE TABLE job.owner_hold (
    owner bigint PRIMARY KEY REFERENCES core.record (id) ON DELETE CASCADE,
    reason text NOT NULL CHECK (reason <> ''),
    wait text CHECK (wait <> ''),
    at timestamptz NOT NULL DEFAULT pg_catalog.statement_timestamp(),
    created_by text NOT NULL REFERENCES core.actor (slug)
);

ALTER TABLE job.run
    ADD COLUMN apply text CHECK (apply IN ('pending', 'applied', 'kept', 'discarded')),
    ADD COLUMN apply_why text,
    ADD COLUMN applied_at timestamptz;
CREATE INDEX run_apply_pending ON job.run (id) WHERE apply = 'pending';

-- A run lease lives while its run does, and past the run's end while its
-- result waits to be applied or is kept back: nothing re-dispatches over a
-- result the owner has not taken yet. Other leases live until their time.
CREATE FUNCTION job.lease_live(l job.lease) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT CASE WHEN ($1).kind = 'run' THEN EXISTS (
            SELECT 1 FROM job.run AS r WHERE r.id = ($1).run
              AND (NOT job._terminal(r.state) OR r.apply IN ('pending', 'kept')))
        ELSE ($1).until > pg_catalog.statement_timestamp() END;
$$;

-- A hold on the run's own record always holds it. A hold on its parent holds
-- it unless the hold's wait is the one the run declares it serves (gr738684).
CREATE FUNCTION job._owner_held(parent bigint, record bigint, data jsonb) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT EXISTS (SELECT 1 FROM job.owner_hold AS h WHERE h.owner = $2)
        OR EXISTS (SELECT 1 FROM job.owner_hold AS h WHERE h.owner = $1
            AND (h.wait IS NULL OR h.wait IS DISTINCT FROM ($3 ->> 'serves_parent_wait')));
$$;

-- The one claim-time hold rule (COORDINATOR ruling on Reto's Q5): a hold stops
-- a take that would START work (queued, yielded, waiting, or running with no
-- open handle, which a reclaim would run again from the start). It never stops
-- a take of a running run with an open handle: that take only resumes
-- watching and harvesting the existing process, and the taker stays
-- watch-only while the owner is held. candidates, lock and take all use this.
CREATE FUNCTION job._hold_blocks(
    state text, handle_open boolean, parent bigint, record bigint, data jsonb
) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT NOT ($1 = 'running' AND $2 IS TRUE) AND job._owner_held($3, $4, $5);
$$;

CREATE OR REPLACE FUNCTION job.candidates(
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
      AND NOT job._hold_blocks(r.state, r.handle_open, r.parent, r.record, r.data)
    ORDER BY CASE WHEN r.state = 'running' THEN 0 ELSE 1 END,
        CASE WHEN r.state = 'running' THEN r.id END,
        r.prio, r.queued_at, r.id
    LIMIT $3 FOR UPDATE OF r SKIP LOCKED;
END;
$$;

CREATE OR REPLACE FUNCTION job.lock(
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
      AND NOT job._hold_blocks(r.state, r.handle_open, r.parent, r.record, r.data)
    ORDER BY ranked.ord LIMIT $4 FOR UPDATE OF r SKIP LOCKED;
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
    IF NOT FOUND OR NOT job._claimable(old.state, old.due_at, old.claimed_by, old.lease_until, true)
       OR job._hold_blocks(old.state, old.handle_open, old.parent, old.record, old.data) THEN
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

-- Take or renew the record's lease. A live lease of another holder is
-- returned unchanged unless force is set; the caller compares the holder.
CREATE FUNCTION job.lease_take(
    record bigint, kind text, holder text, actor text, run bigint DEFAULT NULL,
    until timestamptz DEFAULT NULL, why text DEFAULT NULL, force boolean DEFAULT false
) RETURNS job.lease
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE current job.lease%ROWTYPE; fresh job.lease%ROWTYPE;
BEGIN
    PERFORM job._actor($4);
    IF $1 IS NULL OR $8 IS NULL THEN
        RAISE EXCEPTION 'Pass the record to lease and a nonnull force flag';
    END IF;
    IF $2 IS NULL OR $2 NOT IN ('run', 'session', 'person') THEN
        RAISE EXCEPTION 'Pass run, session or person as the lease kind';
    END IF;
    IF $3 IS NULL OR $3 = '' THEN RAISE EXCEPTION 'Pass a nonempty lease holder'; END IF;
    IF $2 = 'run' AND ($5 IS NULL OR $6 IS NOT NULL) THEN
        RAISE EXCEPTION 'A run lease names its run and no end time; the run bounds it';
    END IF;
    IF $2 <> 'run' AND ($5 IS NOT NULL OR $6 IS NULL OR $6 <= pg_catalog.statement_timestamp()) THEN
        RAISE EXCEPTION 'A session or person lease names no run and a future end time';
    END IF;
    -- Lock an existing row before any insert, so a renewal never inserts and no
    -- outcome depends on which unique index Postgres checks first. Each pass
    -- either returns, raises, or (READ COMMITTED only) rereads a row a
    -- concurrent taker committed after this statement's snapshot.
    LOOP
        SELECT l.* INTO current FROM job.lease AS l WHERE l.record = $1 FOR UPDATE;
        IF FOUND THEN
            IF NOT $8 AND (current.kind, current.holder, current.run) IS DISTINCT FROM ($2, $3, $5)
               AND job.lease_live(current) THEN
                RETURN current;
            END IF;
            UPDATE job.lease AS l SET kind = $2, run = $5, holder = $3, until = $6, why = $7,
                created_by = $4,
                taken_at = CASE WHEN (l.kind, l.holder, l.run) IS NOT DISTINCT FROM ($2, $3, $5)
                    AND job.lease_live(l) THEN l.taken_at ELSE pg_catalog.statement_timestamp() END
            WHERE l.record = $1 RETURNING l.* INTO fresh;
            RETURN fresh;
        END IF;
        INSERT INTO job.lease AS l (record, kind, run, holder, until, why, created_by)
        VALUES ($1, $2, $5, $3, $6, $7, $4)
        ON CONFLICT ON CONSTRAINT lease_pkey DO NOTHING
        RETURNING l.* INTO fresh;
        IF FOUND THEN RETURN fresh; END IF;
        IF pg_catalog.current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
            RAISE EXCEPTION USING ERRCODE = '40001',
                MESSAGE = 'Retry this transaction at READ COMMITTED to resolve the concurrent lease';
        END IF;
    END LOOP;
END;
$$;

-- Drop the record's lease, only when it is the named run's or holder's if given.
CREATE FUNCTION job.lease_drop(record bigint, run bigint DEFAULT NULL, holder text DEFAULT NULL)
RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH dropped AS (
        DELETE FROM job.lease AS l WHERE l.record = $1
          AND ($2 IS NULL OR l.run = $2) AND ($3 IS NULL OR l.holder = $3)
        RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM dropped);
$$;

-- Hold the owners' runs back from claim. A held owner keeps its first hold
-- time, so the hold's age counts from when the owner was first held.
CREATE FUNCTION job.hold(owners bigint[], reason text, actor text, wait text DEFAULT NULL)
RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE changed bigint;
BEGIN
    PERFORM job._actor($3);
    IF $1 IS NULL OR $2 IS NULL OR $2 = '' THEN
        RAISE EXCEPTION 'Pass an owner array and a nonempty hold reason';
    END IF;
    IF $4 = '' THEN RAISE EXCEPTION 'Pass a nonempty wait or none'; END IF;
    INSERT INTO job.owner_hold AS h (owner, reason, wait, created_by)
    SELECT DISTINCT u.owner, $2, $4, $3 FROM pg_catalog.unnest($1) AS u(owner)
    WHERE u.owner IS NOT NULL ORDER BY u.owner
    ON CONFLICT ON CONSTRAINT owner_hold_pkey DO UPDATE
    SET reason = EXCLUDED.reason, wait = EXCLUDED.wait, created_by = EXCLUDED.created_by
    WHERE (h.reason, h.wait) IS DISTINCT FROM (EXCLUDED.reason, EXCLUDED.wait);
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed;
END;
$$;

CREATE FUNCTION job.release(owners bigint[]) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE removed bigint;
BEGIN
    IF $1 IS NULL THEN RAISE EXCEPTION 'Pass an owner array to release'; END IF;
    DELETE FROM job.owner_hold AS h WHERE h.owner = ANY($1);
    GET DIAGNOSTICS removed = ROW_COUNT;
    RETURN removed;
END;
$$;

-- Cancel the owners' unheld runs: queued, yielded and waiting. Running runs
-- are left to finish; their result goes through result-apply.
CREATE FUNCTION job.cancel_queued(owners bigint[], why text) RETURNS bigint[]
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE cancelled bigint[];
BEGIN
    IF $1 IS NULL OR $2 IS NULL OR $2 = '' THEN
        RAISE EXCEPTION 'Pass an owner array and a nonempty cancel reason';
    END IF;
    WITH changed AS (
        UPDATE job.run AS r SET state = 'cancelled', error = $2,
            finished_at = pg_catalog.statement_timestamp()
        WHERE (r.parent = ANY($1) OR r.record = ANY($1))
          AND (r.state IN ('queued', 'yielded') OR job._waiting(r.state))
        RETURNING r.id
    ) SELECT COALESCE(pg_catalog.array_agg(c.id ORDER BY c.id), '{}'::bigint[])
      INTO cancelled FROM changed AS c;
    RETURN cancelled;
END;
$$;
