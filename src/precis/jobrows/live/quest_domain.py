"""Job-row live quest_domain SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor


def gpu_node_load(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return node and count. Reads meta params.target_node, lease_host, executor and requires.gpu; also reads ref_tags and tags."""
    return conn.execute(
        """
            SELECT COALESCE(r.meta->'params'->>'target_node',
                            r.meta->>'lease_host') AS node, count(*)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value IN ('queued', 'running')
               AND r.meta->>'executor' = 'ssh_node'
               AND (r.meta->'requires'->>'gpu') IS NOT NULL
             GROUP BY 1
            """,
    ).fetchall()
