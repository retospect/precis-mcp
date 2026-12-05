"""Job-row results SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor


def halt_receipt(
    conn: Connection | Cursor, *, job_id: int, parent_id: int
) -> tuple[Any, ...] | None:
    """Return halt. Reads meta keys: halt.

    After the migration: state key `work.halt` on the todo holds the whole receipt, written in the transaction that halts the run (today the todo has a copy that points at the job)
    """
    return conn.execute(
        "SELECT meta->'halt' FROM refs WHERE ref_id = %s AND parent_id = %s "
        "AND kind = 'job' AND retired_at IS NULL",
        (job_id, parent_id),
    ).fetchone()


def infra_halts_since(
    conn: Connection | Cursor, *, since: datetime
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, halt.at. Reads meta keys: halt.at, halt.class.

    After the migration: rows in `core.event` on the todo (event `halt`, the class in the payload); the trip counts events in the window
    """
    return conn.execute(
        """
        SELECT ref_id, parent_id, meta->'halt'->>'at'
          FROM refs WHERE kind = 'job' AND retired_at IS NULL
           AND meta->'halt'->>'class' = 'infra'
           AND updated_at >= %s
        """,
        (since,),
    ).fetchall()


def infra_halt_watermark(conn: Connection | Cursor) -> tuple[Any, ...] | None:
    """Return max ref_id, coalesced to zero. Reads meta keys: halt.class.

    After the migration: state key `work.halt_watermark`, an event id, with no record (note A)
    """
    return conn.execute(
        "SELECT COALESCE(max(ref_id), 0) FROM refs WHERE kind = 'job' "
        "AND meta->'halt'->>'class' = 'infra'"
    ).fetchone()


def halt_probe_result(
    conn: Connection | Cursor, *, parent_id: int, after_job_id: int
) -> tuple[Any, ...] | None:
    """Return meta, status. Reads job_type; returned meta supplies halt,
    recovery_retry_blocked and resumed_reason to the caller.

    After the migration: state key `work.halt_probe` on the probed todo: run id and outcome, written when the probe finishes
    """
    return conn.execute(
        """
        SELECT r.meta, COALESCE((SELECT t.value FROM ref_tags rt
               JOIN tags t ON t.tag_id = rt.tag_id
               WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1), 'queued')
          FROM refs r WHERE r.parent_id = %s AND r.kind = 'job'
           AND r.retired_at IS NULL AND r.ref_id > %s
           AND r.meta->>'job_type' = 'plan_tick'
         ORDER BY r.ref_id LIMIT 1
        """,
        (parent_id, after_job_id),
    ).fetchone()


def halt_probe_available(
    conn: Connection | Cursor,
    *,
    parent_id: int,
    cohort_tag: str,
    child_parent_id: int,
    terminal_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return one when a probe is allowed. Reads meta keys: none.

    After the migration: nothing: it reads tags and live runs
    """
    return conn.execute(
        """
        SELECT 1 WHERE NOT EXISTS (
            SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = %s AND t.namespace = 'OPEN' AND t.value <> %s
               AND (t.value = 'halt' OR t.value LIKE 'halt:%%'
                    OR t.value = 'ask-user' OR t.value LIKE 'ask-user:%%'
                    OR t.value LIKE 'waiting-for:%%' OR t.value LIKE 'child-failed:%%')
        ) AND NOT EXISTS (
            SELECT 1 FROM refs c JOIN ref_tags rt ON rt.ref_id = c.ref_id
             JOIN tags t ON t.tag_id = rt.tag_id
             WHERE c.parent_id = %s AND c.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND ((c.kind = 'job' AND t.value <> ALL(%s))
                    OR (c.kind = 'todo' AND t.value NOT IN ('done', 'won''t-do', 'auto-timeout')))
        )
        """,
        (parent_id, cohort_tag, child_parent_id, terminal_statuses),
    ).fetchone()


def halt_probe_meta(
    conn: Connection | Cursor, *, parent_id: int, after_job_id: int
) -> tuple[Any, ...] | None:
    """Return meta. Reads job_type; returned meta supplies recovery_retry_blocked.

    After the migration: `work.halt_probe` on the todo; "newest run under a thing" from the queue while the run exists
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE kind = 'job' AND parent_id = %s "
        "AND ref_id > %s AND meta->>'job_type' = 'plan_tick' "
        "ORDER BY ref_id LIMIT 1",
        (parent_id, after_job_id),
    ).fetchone()


def latest_child_job_id(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return max ref_id, coalesced to zero. Reads meta keys: none.

    After the migration: `work.halt_probe` on the todo; "newest run under a thing" from the queue while the run exists
    """
    return conn.execute(
        "SELECT COALESCE(max(ref_id), 0) FROM refs WHERE parent_id = %s AND kind = 'job'",
        (parent_id,),
    ).fetchone()


def prior_attempt_audit(
    conn: Connection | Cursor, *, parent_id: int, first_job_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads job_type; returned meta supplies halt.retry_safe,
    recovery_retry_blocked and transcript to the caller.

    After the migration: rows in `core.event` on the todo, one per ended tick with its audit
    """
    return conn.execute(
        "SELECT ref_id, meta FROM refs WHERE parent_id = %s AND kind = 'job' "
        "AND retired_at IS NULL AND ref_id >= %s "
        "AND meta->>'job_type' = 'plan_tick' ORDER BY ref_id",
        (parent_id, first_job_id),
    ).fetchall()


def tick_after_halt(
    conn: Connection | Cursor, *, parent_id: int, after_job_id: int
) -> tuple[Any, ...] | None:
    """Return one when a newer tick exists. Reads meta keys: job_type.

    After the migration: `work.halt_probe` on the todo (was a tick minted after the halt)
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'job' AND parent_id = %s "
        "AND ref_id > %s AND meta->>'job_type' = 'plan_tick' LIMIT 1",
        (parent_id, after_job_id),
    ).fetchone()
