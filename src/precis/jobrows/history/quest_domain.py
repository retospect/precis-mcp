"""Job-row history quest_domain SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor


def latest_computation_by_key(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta idem_key.

    Decides: a computation with the same key is reused, from finished jobs; on an empty table: minted again
    """
    return conn.execute(
        "SELECT ref_id FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'idem_key' = %s ORDER BY ref_id DESC LIMIT 1",
        (idem_key,),
    ).fetchone()


def stuck_seed_failure(
    conn: Connection | Cursor, *, structure_id: int
) -> tuple[Any, ...] | None:
    """Return meta and ref_id. Reads meta job_type; returned meta supplies failure details. Also reads aggregate and seed todo refs, ref_tags and tags.

    Decides: newest failed seed under a todo, from finished jobs; on an empty table: not stuck
    """
    return conn.execute(
        """
            SELECT j.meta, j.ref_id
              FROM refs t_agg
              JOIN refs seed_todo ON seed_todo.parent_id = t_agg.ref_id
                                  AND seed_todo.kind = 'todo'
                                  AND seed_todo.retired_at IS NULL
              JOIN refs j ON j.parent_id = seed_todo.ref_id
                          AND j.kind = 'job' AND j.retired_at IS NULL
                          AND j.meta->>'job_type' = 'autocatpath_seed'
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
                          AND t.namespace = 'STATUS'
                          AND t.value IN ('failed', 'cancelled')
             WHERE t_agg.parent_id = %(sid)s
               AND t_agg.kind = 'todo' AND t_agg.retired_at IS NULL
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2
                        JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = seed_todo.ref_id
                         AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
               AND NOT EXISTS (
                     SELECT 1 FROM refs j2
                       JOIN ref_tags rt3 ON rt3.ref_id = j2.ref_id
                       JOIN tags t3 ON t3.tag_id = rt3.tag_id
                      WHERE j2.parent_id = seed_todo.ref_id AND j2.kind = 'job'
                        AND j2.retired_at IS NULL
                        AND t3.namespace = 'STATUS'
                        AND t3.value NOT IN ('failed', 'cancelled')
                   )
               AND t_agg.ref_id = (
                     SELECT max(ta.ref_id) FROM refs ta
                      WHERE ta.parent_id = %(sid)s
                        AND ta.kind = 'todo' AND ta.retired_at IS NULL
                        AND ta.meta->>'job_type' = 'autocatpath_aggregate'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM refs agg_job
                      WHERE agg_job.kind = 'job' AND agg_job.retired_at IS NULL
                        AND agg_job.meta->>'job_type' = 'autocatpath_aggregate'
                        AND agg_job.parent_id = t_agg.ref_id
                   )
             ORDER BY j.ref_id DESC LIMIT 1
            """,
        {"sid": structure_id},
    ).fetchone()
