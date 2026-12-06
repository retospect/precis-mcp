"""Job-row live other_kinds SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def live_conflict_sweep_count(
    conn: Connection | Cursor, *, job_type: str, terminal_statuses: Sequence[str]
) -> tuple[Any, ...] | None:
    """Return count. Reads meta job_type; also reads ref_tags and tags."""
    return conn.execute(
        "SELECT count(*) FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "AND r.meta->>'job_type' = %s "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "  WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
        "  AND t.value = ANY(%s)"
        ")",
        (job_type, terminal_statuses),
    ).fetchone()


def pending_conflict_sweep(
    conn: Connection | Cursor, *, job_type: str, hub_id: int
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta job_type and params.hub_id; also reads ref_tags and tags."""
    return conn.execute(
        "SELECT r.ref_id FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "AND r.meta->>'job_type' = %s "
        "AND (r.meta->'params'->>'hub_id')::int = %s "
        "AND EXISTS ("
        "  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "  WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
        "  AND t.value IN ('queued', 'running')"
        ") ORDER BY r.ref_id DESC LIMIT 1",
        (job_type, hub_id),
    ).fetchone()


def fresh_embed_pending(
    conn: Connection | Cursor, *, idem_key: str, targeted_embed_sql: str
) -> tuple[Any, ...] | None:
    """Return one when a fresh embed is pending. Reads meta job_type, idem_key and the supplied targeted-embed predicate; also reads ref_tags and tags."""
    return conn.execute(
        f"""
                SELECT 1 FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = 'embed_batch'
                   AND NOT {targeted_embed_sql}
                   AND (r.meta->>'idem_key' = %s
                        OR EXISTS (
                             SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                              WHERE rt.ref_id = r.ref_id
                                AND t.namespace = 'STATUS'
                                AND t.value = 'queued'))
                 LIMIT 1
                """,
        (idem_key,),
    ).fetchone()


def survey_token_live(
    conn: Connection | Cursor,
    *,
    terminal_statuses: Sequence[str],
    params_token: str,
    checkpoint_token: str,
    default_token: str,
) -> tuple[Any, ...] | None:
    """Return one when a token has a live extract. Reads meta job_type, params.run_token and coordinator_state.run_token; also reads ref_tags and tags."""
    return conn.execute(
        "SELECT 1 FROM refs j "
        " WHERE j.kind = 'job' AND j.retired_at IS NULL "
        "   AND j.meta ->> 'job_type' = 'survey_extract' "
        "   AND NOT EXISTS ("
        "         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)"
        "          WHERE rt.ref_id = j.ref_id "
        "            AND t.namespace = 'STATUS' "
        "            AND t.value = ANY(%s)) "
        "   AND (j.meta -> 'params' ->> 'run_token' = %s "
        "        OR j.meta -> 'coordinator_state' ->> 'run_token' = %s "
        "        OR 'survey-extract:' || j.ref_id::text = %s) "
        " LIMIT 1",
        (terminal_statuses, params_token, checkpoint_token, default_token),
    ).fetchone()


def materializer_live_count(
    conn: Connection | Cursor,
    *,
    params: Sequence[Any],
    targeted_embed_sql: str,
    pass_clause: str,
    host_clause: str,
) -> tuple[Any, ...] | None:
    """Return count. Reads meta job_type and the supplied targeted-embed, pass and host predicates; also reads ref_tags and tags. Parameters retain the caller's variable fragment order."""
    return conn.execute(
        f"""
            SELECT count(*) FROM refs r
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %s
               AND NOT {targeted_embed_sql}
               {pass_clause}
               {host_clause}
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = ANY(%s)
                   )
            """,
        params,
    ).fetchone()
