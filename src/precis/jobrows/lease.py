"""Job-row lease SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def stamp_lease(
    conn: Connection | Cursor, *, lease_seconds: float, job_id: int
) -> None:
    """Stamp or extend a job's lease by the supplied seconds. Reads existing meta and
    writes lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object("
        "  'lease_until', (now() + make_interval(secs => %s))::text"
        ") WHERE ref_id = %s",
        (lease_seconds, job_id),
    )


def stamp_inproc_lease(conn: Connection | Cursor, *, job_id: int) -> None:
    """Stamp a ninety-minute in-process lease. Reads existing meta and writes lease_until."""
    conn.execute(
        "UPDATE refs SET meta = meta || "
        "jsonb_build_object("
        "  'lease_until', (now() + interval '90 minutes')::text"
        ") "
        "WHERE ref_id = %s",
        (job_id,),
    )


def stamp_coordinator_lease(
    conn: Connection | Cursor, *, job_id: int, lease_minutes: int
) -> None:
    """Stamp the coordinator lease using its supplied minute interval. Reads existing meta
    and writes lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || "
        "jsonb_build_object("
        f"  'lease_until', (now() + interval '{lease_minutes} minutes')::text"
        ") "
        "WHERE ref_id = %s",
        (job_id,),
    )


def renew_lease_if_mine(
    conn: Connection | Cursor,
    *,
    lease_seconds: float,
    job_id: int,
    boot_id: str | None,
    process: str | None,
    host: str | None,
) -> tuple[Any, ...] | None:
    """Extend a lease only while its identity still matches. Reads lease_boot_id,
    lease_process and lease_host; writes lease_until.
    """
    return conn.execute(
        """
        UPDATE refs
           SET meta = meta || jsonb_build_object(
                 'lease_until', (now() + make_interval(secs => %s))::text
               )
         WHERE ref_id = %s
           AND meta->>'lease_boot_id' IS NOT DISTINCT FROM %s
           AND meta->>'lease_process' IS NOT DISTINCT FROM %s
           AND meta->>'lease_host' IS NOT DISTINCT FROM %s
         RETURNING ref_id
        """,
        (lease_seconds, job_id, boot_id, process, host),
    ).fetchone()


def renew_lease_with_log_freshness(
    conn: Connection | Cursor,
    *,
    lease_seconds: float,
    log_freshness: Jsonb,
    job_id: int,
) -> None:
    """Extend a lease and merge the prepared log-freshness stamp. Reads existing meta;
    writes lease_until and optionally log_fresh_at.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object("
        "  'lease_until', (now() + make_interval(secs => %s))::text"
        ") || %s::jsonb WHERE ref_id = %s",
        (lease_seconds, log_freshness, job_id),
    )


def yield_claim(conn: Connection | Cursor, *, fields: Jsonb, job_id: int) -> None:
    """Remove the lease and merge the prepared yield fields. Reads existing meta; removes
    lease_until and writes the supplied meta keys.
    """
    conn.execute(
        "UPDATE refs SET meta = (meta - 'lease_until') || %s::jsonb WHERE ref_id = %s",
        (fields, job_id),
    )


def release_reservation(conn: Connection | Cursor, *, job_id: int) -> None:
    """Clear a job's refunded slot reservation. Reads existing meta and removes reserved."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'reserved' WHERE ref_id = %s",
        (job_id,),
    )


def park_submit_attempt(
    conn: Connection | Cursor, *, temporary_pin: bool, host: str | None, job_id: int
) -> None:
    """Clear submit intent and an optional temporary node pin before parking. Reads
    params.target_node; removes that pin conditionally and submit_started_at,
    submit_attempt and submit_host.
    """
    conn.execute(
        "UPDATE refs SET meta = (CASE WHEN %s"
        " AND meta->'params'->>'target_node' = %s"
        " THEN meta #- '{params,target_node}' ELSE meta END)"
        " - ARRAY['submit_started_at', 'submit_attempt', 'submit_host']"
        " WHERE ref_id = %s",
        (temporary_pin, host, job_id),
    )


def reset_after_memory_kill(
    conn: Connection | Cursor, *, fields: Jsonb, job_id: int
) -> None:
    """Clear the prior execution state and merge the memory-kill fields. Removes
    lease_until, outcome, container, container_id, deadline, read_mcp_pid, memory_cap,
    compute_handle and submit_started_at; writes the supplied meta keys.
    """
    conn.execute(
        "UPDATE refs SET meta = (meta - 'lease_until' - 'outcome' "
        "- 'container' - 'container_id' - 'deadline' - 'read_mcp_pid' "
        "- 'memory_cap' "
        "- 'compute_handle' - 'submit_started_at') || %s::jsonb "
        "WHERE ref_id = %s",
        (fields, job_id),
    )


def requeue_for_stage(
    conn: Connection | Cursor, *, stage_job_id: int, lease_seconds: float, job_id: int
) -> None:
    """Record the stage job and defer the next lease check. Reads existing meta; writes
    stage_job and lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object("
        "  'stage_job', %s::int,"
        "  'lease_until', (now() + make_interval(secs => %s))::text"
        ") WHERE ref_id = %s",
        (stage_job_id, lease_seconds, job_id),
    )


def clear_lease(conn: Connection | Cursor, *, job_id: int) -> None:
    """Clear the lease before queueing or waiting again. Reads existing meta and removes
    lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - 'lease_until' WHERE ref_id = %s",
        (job_id,),
    )


def release_repo_lease(
    conn: Connection | Cursor, *, lease_key: str, want_key: str, job_id: int
) -> None:
    """Clear the supplied repository lease and want keys. Reads existing meta; removes
    repo_lease and repo_lease_wanted at the caller.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s - %s WHERE ref_id = %s",
        (lease_key, want_key, job_id),
    )


def pin_to_submitting_node(conn: Connection | Cursor, *, host: str, job_id: int) -> int:
    """Pin an unpinned job to the submitting node. Reads params.target_node and writes
    params.target_node only when absent.
    """
    return conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object('params',"
        "  COALESCE(meta->'params', '{}'::jsonb)"
        "  || jsonb_build_object('target_node', %s::text))"
        " WHERE ref_id = %s AND meta->'params'->>'target_node' IS NULL",
        (host, job_id),
    ).rowcount


def clear_failed_submit_attempt(
    conn: Connection | Cursor, *, job_id: int, submit_attempt: object
) -> None:
    """Clear submit intent only if the failed attempt still owns it. Reads submit_attempt;
    removes submit_started_at, submit_attempt and submit_host.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - ARRAY["
        "'submit_started_at', 'submit_attempt', 'submit_host']"
        " WHERE ref_id = %s AND meta->>'submit_attempt' = %s",
        (job_id, submit_attempt),
    )


def clear_blocked_repo_lease(
    conn: Connection | Cursor, *, lease_key: str, job_id: int, match_key: str, repo: str
) -> None:
    """Clear a blocked job's repository lease if it names the same repo. Reads
    repo_lease.repo and removes the supplied repo_lease key.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s WHERE ref_id = %s"
        " AND meta -> %s ->> 'repo' = %s",
        (lease_key, job_id, match_key, repo),
    )


def clear_repo_want(conn: Connection | Cursor, *, want_key: str, job_id: int) -> None:
    """Clear the repository want key before taking its lease. Reads existing meta and
    removes the supplied repo_lease_wanted key.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s WHERE ref_id = %s",
        (want_key, job_id),
    )


def clear_stale_repo_leases(
    conn: Connection | Cursor,
    *,
    lease_key: str,
    job_ids: Sequence[int],
    match_key: str,
    repo: str,
) -> None:
    """Clear stale jobs' leases for the supplied repository. Reads repo_lease.repo and
    removes the supplied repo_lease key.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s"
        " WHERE ref_id = ANY(%s) AND meta -> %s ->> 'repo' = %s",
        (lease_key, job_ids, match_key, repo),
    )
