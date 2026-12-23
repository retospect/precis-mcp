CREATE FUNCTION job.unreserve(run bigint) RETURNS jsonb
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH prior AS MATERIALIZED (
        SELECT r.id, r.reserved FROM job.run AS r
        WHERE r.id = $1 AND r.reserved IS NOT NULL FOR UPDATE
    )
    UPDATE job.run AS r SET reserved = NULL FROM prior
    WHERE r.id = prior.id RETURNING prior.reserved;
$$;

CREATE FUNCTION job.data_put(run bigint, patch jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE old jsonb; removed text[];
BEGIN
    IF pg_catalog.jsonb_typeof($2) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Pass an object patch; JSON null values remove top-level keys';
    END IF;
    SELECT r.data INTO old FROM job.run AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    IF old IS NOT NULL AND pg_catalog.jsonb_typeof(old) <> 'object' THEN
        RAISE EXCEPTION 'Store object data before merging a top-level patch';
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(p.key), '{}'::text[]) INTO removed
    FROM pg_catalog.jsonb_each($2) AS p WHERE p.value = 'null'::jsonb;
    UPDATE job.run AS r SET data = (COALESCE(old, '{}'::jsonb) || $2) - removed WHERE r.id = $1;
    RETURN true;
END;
$$;

CREATE FUNCTION job.handle_set(run bigint, h core.holder, handle jsonb) RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE job.run AS r SET handle = $3, handle_open = true
        WHERE r.id = $1 AND job._held(r.state, r.claimed_by, $2) RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM changed);
$$;

CREATE FUNCTION job.handle_close(run bigint) RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE job.run AS r SET handle_open = false
        WHERE r.id = $1 AND r.handle_open RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM changed);
$$;

CREATE FUNCTION job.attach(run bigint, name text, media text, bytes bytea) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $2 IS NULL OR $2 = '' OR $3 IS NULL OR $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonempty attachment name, nonnull media and nonnull bytes';
    END IF;
    PERFORM r.id FROM job.run AS r WHERE r.id = $1 FOR KEY SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing run to attach bytes'; END IF;
    INSERT INTO job.attachment AS a (run, name, media, bytes, created_at)
    VALUES ($1, $2, $3, $4, pg_catalog.statement_timestamp())
    ON CONFLICT ON CONSTRAINT attachment_pkey DO UPDATE
    SET media = EXCLUDED.media, bytes = EXCLUDED.bytes, created_at = EXCLUDED.created_at;
END;
$$;

CREATE FUNCTION job.event(run bigint, event text, actor text, payload jsonb DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; fresh bigint;
BEGIN
    PERFORM job._actor($3);
    -- Prevent deletion of the run between finding its record and inserting the event.
    SELECT r.record INTO subject FROM job.run AS r WHERE r.id = $1 FOR KEY SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing run to write an event'; END IF;
    IF $2 IS NULL OR $2 = '' THEN RAISE EXCEPTION 'Pass a nonempty event name'; END IF;
    INSERT INTO core.event AS e (run, record, event, actor, at, payload)
    VALUES ($1, subject, $2, $3, pg_catalog.statement_timestamp(), $4) RETURNING e.id INTO fresh;
    RETURN fresh;
END;
$$;

CREATE FUNCTION job.lane_seconds(executor text, host text, since timestamptz)
RETURNS TABLE (lane text, seconds double precision)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT COALESCE(NULLIF(r.share_key, ''),
               r.job_type || COALESCE(':' || (r.params ->> 'pass'), '')) AS lane,
        pg_catalog.sum(GREATEST(0, EXTRACT(EPOCH FROM (
            LEAST(COALESCE(r.served_until, pg_catalog.now()), pg_catalog.now())
            - GREATEST(r.started_at, $3)))))::double precision AS seconds
    FROM job.run AS r
    WHERE r.executor = $1 AND r.served_host = $2
      AND (r.state IN ('running', 'cancel_requested') OR r.served_until > $3)
    GROUP BY 1;
$$;

CREATE FUNCTION job.rss_p95(job_type text, size text DEFAULT '', min_samples integer DEFAULT 1)
RETURNS real
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result real;
BEGIN
    IF $3 IS NULL OR $3 < 1 THEN RAISE EXCEPTION 'Pass a positive minimum sample count'; END IF;
    SELECT pg_catalog.percentile_cont(0.95) WITHIN GROUP (ORDER BY s.sample)::real INTO result
    FROM job.footprint AS f CROSS JOIN LATERAL pg_catalog.unnest(f.samples) AS s(sample)
    WHERE f.job_type = $1 AND f.size = $2 AND pg_catalog.cardinality(f.samples) >= $3;
    RETURN result;
END;
$$;

CREATE FUNCTION job.sweep(before timestamptz, actor text, n integer DEFAULT 1000) RETURNS bigint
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
    DELETE FROM core.event AS e USING job.run AS r
    WHERE r.id = ANY(targets) AND r.record IS NULL AND e.run = r.id;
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

CREATE FUNCTION job.pin(run bigint, host text, was text DEFAULT NULL) RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE job.run AS r SET target_host = $2
        WHERE r.id = $1 AND NOT job._terminal(r.state) AND r.target_host IS NOT DISTINCT FROM $3
        RETURNING 1
    ) SELECT EXISTS (SELECT 1 FROM changed);
$$;
