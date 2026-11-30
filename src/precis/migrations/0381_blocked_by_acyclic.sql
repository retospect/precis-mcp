-- 0381_blocked_by_acyclic.sql
-- gr821102: enforce the dependency DAG for every links writer. Both
-- spellings remain stored as written; "blocks" reverses the wait direction.

CREATE FUNCTION public.precis_blocker_path(
    start_id bigint, end_id bigint, excluded_link bigint
) RETURNS bigint[]
LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, public
AS $$
DECLARE
    loop_path bigint[];
BEGIN
    -- First deduplicate by ref, so a valid write across a converging DAG
    -- visits each reachable ref only once. Build a witness only on refusal.
    IF NOT EXISTS (
        WITH RECURSIVE reachable(id) AS (
            SELECT start_id
            UNION
            SELECT next_edge.id
              FROM reachable r
              CROSS JOIN LATERAL (
                  SELECT dst_ref_id AS id FROM public.links
                   WHERE src_ref_id = r.id AND relation = 'blocked-by'
                     AND link_id IS DISTINCT FROM excluded_link
                  UNION ALL
                  SELECT src_ref_id AS id FROM public.links
                   WHERE dst_ref_id = r.id AND relation = 'blocks'
                     AND link_id IS DISTINCT FROM excluded_link
              ) AS next_edge
        )
        SELECT 1 FROM reachable WHERE id = end_id
    ) THEN
        RETURN NULL;
    END IF;

    WITH RECURSIVE paths(id, path) AS (
        SELECT start_id, ARRAY[start_id]
        UNION ALL
        SELECT next_edge.id, p.path || next_edge.id
          FROM paths p
          CROSS JOIN LATERAL (
              SELECT dst_ref_id AS id FROM public.links
               WHERE src_ref_id = p.id AND relation = 'blocked-by'
                 AND link_id IS DISTINCT FROM excluded_link
              UNION ALL
              SELECT src_ref_id AS id FROM public.links
               WHERE dst_ref_id = p.id AND relation = 'blocks'
                 AND link_id IS DISTINCT FROM excluded_link
          ) AS next_edge
         WHERE p.id <> end_id AND next_edge.id <> ALL(p.path)
    )
    SELECT path INTO loop_path FROM paths WHERE id = end_id LIMIT 1;
    RETURN loop_path;
END
$$;

CREATE FUNCTION public.precis_guard_blocker_cycle() RETURNS trigger
LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, public
AS $$
DECLARE
    waiter bigint;
    blocker bigint;
    old_link_id bigint;
    loop_path bigint[];
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (OLD.src_ref_id, OLD.dst_ref_id, OLD.relation)
           = (NEW.src_ref_id, NEW.dst_ref_id, NEW.relation) THEN
            RETURN NEW;
        END IF;
        old_link_id := OLD.link_id;
    END IF;

    -- The lock and the walk are separate statements. The volatile walk
    -- takes a fresh snapshot after the prior writer commits. A fixed
    -- transaction snapshot cannot safely apply this protocol.
    IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION 'dependency writes require read committed isolation'
            USING ERRCODE = 'feature_not_supported';
    END IF;
    PERFORM pg_advisory_xact_lock(821102, 1);

    IF NEW.relation = 'blocked-by' THEN
        waiter := NEW.src_ref_id;
        blocker := NEW.dst_ref_id;
    ELSE
        waiter := NEW.dst_ref_id;
        blocker := NEW.src_ref_id;
    END IF;
    loop_path := public.precis_blocker_path(blocker, waiter, old_link_id);
    IF loop_path IS NOT NULL THEN
        loop_path := waiter || loop_path;
        RAISE EXCEPTION 'blocked-by cycle: %', array_to_string(loop_path, ' -> ')
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'links_blocked_by_acyclic',
                  DETAIL = array_to_json(loop_path)::text;
    END IF;
    RETURN NEW;
END
$$;

-- The trigger's DDL lock excludes concurrent writes through the sweep
-- and is held until the migration commits.
CREATE TRIGGER links_blocked_by_acyclic
BEFORE INSERT OR UPDATE OF src_ref_id, dst_ref_id, relation ON public.links
FOR EACH ROW WHEN (NEW.relation IN ('blocked-by', 'blocks'))
EXECUTE FUNCTION public.precis_guard_blocker_cycle();

-- Remove the newest inserted edge still participating in a cycle.
-- Recompute against the remaining graph so overlapping cycles keep
-- every dependency that can survive. The links revision trigger keeps
-- the deleted rows in history, and the server log records each witness.
DO $$
DECLARE
    edge record;
    loop_path bigint[];
BEGIN
    FOR edge IN
        SELECT link_id,
               CASE WHEN relation = 'blocked-by' THEN src_ref_id ELSE dst_ref_id END AS waiter,
               CASE WHEN relation = 'blocked-by' THEN dst_ref_id ELSE src_ref_id END AS blocker
          FROM public.links
         WHERE relation IN ('blocked-by', 'blocks')
         ORDER BY link_id DESC
    LOOP
        loop_path := public.precis_blocker_path(edge.blocker, edge.waiter, edge.link_id);
        IF loop_path IS NOT NULL THEN
            DELETE FROM public.links WHERE link_id = edge.link_id;
            RAISE LOG 'gr821102 removed dependency link % to break blocked-by cycle: %',
                edge.link_id, array_to_string(edge.waiter || loop_path, ' -> ');
        END IF;
    END LOOP;
END
$$;
