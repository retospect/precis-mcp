"""Job-row claim SQL on the caller's connection and transaction."""

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def stamp_lease_identity(
    conn: Connection | Cursor, *, fields: Jsonb, job_id: int
) -> None:
    """Merge the prepared lease identity and claim history into meta. Writes lease_boot_id,
    lease_process, lease_host, lease_code, started_at, last_claimed_at and optional
    attempts/reclaims.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
        (fields, job_id),
    )


def stamp_reservation(
    conn: Connection | Cursor, *, reservation_json: str, job_id: int
) -> None:
    """Store the claim's reserved slots and remove requires_dropped. Reads existing meta;
    writes reserved and removes requires_dropped.
    """
    conn.execute(
        "UPDATE refs SET meta = (meta - 'requires_dropped') || "
        "jsonb_build_object('reserved', %s::jsonb) WHERE ref_id = %s",
        (reservation_json, job_id),
    )


def stamp_requires_dropped(
    conn: Connection | Cursor, *, requirements_json: str, job_id: int
) -> None:
    """Record the requirements this claim could not reserve. Reads existing meta and writes
    requires_dropped.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || "
        "jsonb_build_object('requires_dropped', %s::jsonb) "
        "WHERE ref_id = %s",
        (requirements_json, job_id),
    )


def reclaim_dead_leases(
    *, exclusion_sql: str, parent_sql: str, suspend_sql: str
) -> str:
    """Build the locking reclaim query for dead job leases. Reads executor,
    params.target_node, lease_until, lease_boot_id, lease_process and lease_host; writes
    no meta keys. Keeps the caller's prepared SQL pieces; claim_executor_jobs
    still assembles the query and its parameter bundle.
    """
    return f"""
            SELECT r.ref_id, r.title, r.meta, r.created_at
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'executor' = %s
               AND (
                    (r.meta->'params'->>'target_node') IS NULL
                 OR (r.meta->'params'->>'target_node') = %s
               )
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = %s AND t.value = %s
                   )
               AND (
                    (
                         (r.meta->>'lease_until') IS NOT NULL
                     AND (r.meta->>'lease_until')::timestamptz < now()
                    )
                 OR (
                         (r.meta->>'lease_boot_id') IS NOT NULL
                     AND (r.meta->>'lease_boot_id') <> COALESCE(
                           (SELECT hh.meta #>> ARRAY['boot_ids', r.meta->>'lease_process']
                              FROM host_heartbeat hh
                             WHERE hh.host = r.meta->>'lease_host'),
                           %s
                         )
                    )
               )
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = %s
                        AND t.value = ANY(%s)
                   ){exclusion_sql}{parent_sql}{suspend_sql}
             ORDER BY r.ref_id ASC
             LIMIT %s
               FOR UPDATE OF r SKIP LOCKED
            """


def claimable_jobs_where(
    *,
    exclusion_sql: str,
    parent_sql: str,
    suspend_sql: str,
    cap_sql: str,
    reserve_block_sql: str,
) -> str:
    """Build the shared eligibility gate for fresh job claims. Reads executor,
    params.target_node and lease_until plus supplied filters; writes no meta keys.
    Keeps the caller's prepared SQL pieces and its assembled parameter bundle.
    """
    return f"""
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND r.meta->>'executor' = %s
           AND (
                (r.meta->'params'->>'target_node') IS NULL
             OR (r.meta->'params'->>'target_node') = %s
           )
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s AND t.value = ANY(%s)
               )
           AND (
                (r.meta->>'lease_until') IS NULL
             OR (r.meta->>'lease_until')::timestamptz < now()
           )
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = ANY(%s)
               ){exclusion_sql}{parent_sql}{suspend_sql}{cap_sql}{reserve_block_sql}"""


def fresh_jobs(
    *,
    claim_rank_sql: str,
    aged_prio_sql: str,
    share_col_sql: str,
    factory_pref_sql: str,
    bucket_sql: str,
    dispatch_score_sql: str,
    class_rank_case: str,
    top_class_rank_case: str,
    release_leg_rank: float,
    hold_filter_sql: str,
    where_sql: str,
) -> str:
    """Build the locking fresh-job query around the supplied eligibility and rank pieces.
    Reads executor, job_type, params and supplied rank/filter meta keys; writes no meta
    keys. Keeps the prepared SQL pieces and parameter bundle with the claim assembler.
    """
    return f"""
        SELECT r.ref_id, r.title, r.meta, r.prio, r.created_at,
               q.qs AS queued_since,
               {claim_rank_sql} AS claim_rank,
               {aged_prio_sql} AS aged_prio,
               {share_col_sql} AS lane_deficit,
               {factory_pref_sql} AS factory_pref,
               {bucket_sql} AS aged_past_class_age,
               {dispatch_score_sql} AS dispatch_score
          FROM refs r
          CROSS JOIN LATERAL (
                SELECT max(rt.created_at) AS qs
                  FROM ref_tags rt JOIN tags t USING (tag_id)
                 WHERE rt.ref_id = r.ref_id
                   AND t.namespace = %s AND t.value = ANY(%s)
              ) q
          CROSS JOIN LATERAL (
                SELECT COALESCE(EXTRACT(EPOCH FROM (now() - q.qs))::float8, 0)
                       AS age_s,
                       {class_rank_case} AS base_class
              ) b
          CROSS JOIN LATERAL (
                SELECT min({top_class_rank_case}) AS top_class,
                       bool_or({top_class_rank_case}
                               = {release_leg_rank}) AS has_release
                  FROM refs r3
                 WHERE r3.kind = 'job' AND r3.retired_at IS NULL
                   AND r3.meta->>'executor' = %s
                   AND EXISTS (
                         SELECT 1 FROM ref_tags rt3 JOIN tags t3 USING (tag_id)
                          WHERE rt3.ref_id = r3.ref_id
                            AND t3.namespace = %s AND t3.value = ANY(%s)
                       )
                   AND COALESCE(r3.prio, %s)::float8 <> 1
                   {hold_filter_sql}
              ) t
          {where_sql}@@BG_WHERE@@
         ORDER BY @@ORDER_BY@@
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """
