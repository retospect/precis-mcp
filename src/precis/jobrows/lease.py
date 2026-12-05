"""Job-row lease SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor
from psycopg.abc import Params


def stamp_lease(conn: Connection | Cursor, params: Params) -> None:
    """Stamp or extend a job's lease by the supplied seconds. Reads existing meta and
    writes lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object("
        "  'lease_until', (now() + make_interval(secs => %s))::text"
        ") WHERE ref_id = %s",
        params,
    )


def stamp_inproc_lease(conn: Connection | Cursor, params: Params) -> None:
    """Stamp a ninety-minute in-process lease. Reads existing meta and writes lease_until."""
    conn.execute(
        "UPDATE refs SET meta = meta || "
        "jsonb_build_object("
        "  'lease_until', (now() + interval '90 minutes')::text"
        ") "
        "WHERE ref_id = %s",
        params,
    )


def stamp_coordinator_lease(
    conn: Connection | Cursor, params: Params, *, lease_minutes: int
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
        params,
    )


def renew_lease_if_mine(
    conn: Connection | Cursor, params: Params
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
        params,
    ).fetchone()


def renew_lease_with_log_freshness(conn: Connection | Cursor, params: Params) -> None:
    """Extend a lease and merge the prepared log-freshness stamp. Reads existing meta;
    writes lease_until and optionally log_fresh_at.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object("
        "  'lease_until', (now() + make_interval(secs => %s))::text"
        ") || %s::jsonb WHERE ref_id = %s",
        params,
    )


def yield_claim(conn: Connection | Cursor, params: Params) -> None:
    """Remove the lease and merge the prepared yield fields. Reads existing meta; removes
    lease_until and writes the supplied meta keys.
    """
    conn.execute(
        "UPDATE refs SET meta = (meta - 'lease_until') || %s::jsonb WHERE ref_id = %s",
        params,
    )


def release_reservation(conn: Connection | Cursor, params: Params) -> None:
    """Clear a job's refunded slot reservation. Reads existing meta and removes reserved."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'reserved' WHERE ref_id = %s",
        params,
    )


def park_submit_attempt(conn: Connection | Cursor, params: Params) -> None:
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
        params,
    )


def reset_after_memory_kill(conn: Connection | Cursor, params: Params) -> None:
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
        params,
    )


def requeue_for_stage(conn: Connection | Cursor, params: Params) -> None:
    """Record the stage job and defer the next lease check. Reads existing meta; writes
    stage_job and lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object("
        "  'stage_job', %s::int,"
        "  'lease_until', (now() + make_interval(secs => %s))::text"
        ") WHERE ref_id = %s",
        params,
    )


def clear_lease(conn: Connection | Cursor, params: Params) -> None:
    """Clear the lease before queueing or waiting again. Reads existing meta and removes
    lease_until.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - 'lease_until' WHERE ref_id = %s",
        params,
    )


def release_repo_lease(conn: Connection | Cursor, params: Params) -> None:
    """Clear the supplied repository lease and want keys. Reads existing meta; removes
    repo_lease and repo_lease_wanted at the caller.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s - %s WHERE ref_id = %s",
        params,
    )


def pin_to_submitting_node(conn: Connection | Cursor, params: Params) -> int:
    """Pin an unpinned job to the submitting node. Reads params.target_node and writes
    params.target_node only when absent.
    """
    return conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object('params',"
        "  COALESCE(meta->'params', '{}'::jsonb)"
        "  || jsonb_build_object('target_node', %s::text))"
        " WHERE ref_id = %s AND meta->'params'->>'target_node' IS NULL",
        params,
    ).rowcount


def clear_failed_submit_attempt(conn: Connection | Cursor, params: Params) -> None:
    """Clear submit intent only if the failed attempt still owns it. Reads submit_attempt;
    removes submit_started_at, submit_attempt and submit_host.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - ARRAY["
        "'submit_started_at', 'submit_attempt', 'submit_host']"
        " WHERE ref_id = %s AND meta->>'submit_attempt' = %s",
        params,
    )


def clear_blocked_repo_lease(conn: Connection | Cursor, params: Params) -> None:
    """Clear a blocked job's repository lease if it names the same repo. Reads
    repo_lease.repo and removes the supplied repo_lease key.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s WHERE ref_id = %s"
        " AND meta -> %s ->> 'repo' = %s",
        params,
    )


def clear_repo_want(conn: Connection | Cursor, params: Params) -> None:
    """Clear the repository want key before taking its lease. Reads existing meta and
    removes the supplied repo_lease_wanted key.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s WHERE ref_id = %s",
        params,
    )


def clear_stale_repo_leases(conn: Connection | Cursor, params: Params) -> None:
    """Clear stale jobs' leases for the supplied repository. Reads repo_lease.repo and
    removes the supplied repo_lease key.
    """
    conn.execute(
        "UPDATE refs SET meta = meta - %s"
        " WHERE ref_id = ANY(%s) AND meta -> %s ->> 'repo' = %s",
        params,
    )
