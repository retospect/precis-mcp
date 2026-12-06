"""Job-row held SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def job_status(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return status. Reads meta keys: none."""
    return conn.execute(
        """
            SELECT t.value
              FROM refs r
              LEFT JOIN ref_tags rt ON rt.ref_id = r.ref_id
              LEFT JOIN tags t
                     ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
             WHERE r.ref_id = %s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
             LIMIT 1
            """,
        (job_id,),
    ).fetchone()


def lock_legacy_deadline_owner(
    conn: Connection | Cursor,
    *,
    job_id: int,
    executor: str,
    host: str,
    handle: Jsonb,
    running_status: str,
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta keys: executor, params, target_node, compute_handle, compute_handle_released."""
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.ref_id = %s AND r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'executor' = %s
           AND r.meta->'params'->>'target_node' = %s
           AND r.meta->'compute_handle' = %s::jsonb
           AND r.meta->>'compute_handle_released' IS DISTINCT FROM 'true'
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS' AND t.value = %s
               )
         FOR UPDATE OF r NOWAIT
        """,
        (job_id, executor, host, handle, running_status),
    ).fetchone()


def lock_memory_triage_job(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return job_type. Reads meta keys: job_type."""
    return conn.execute(
        "SELECT meta->>'job_type' FROM refs WHERE ref_id = %s "
        "AND kind = 'job' AND retired_at IS NULL FOR UPDATE",
        (job_id,),
    ).fetchone()


def freed_lane(
    conn: Connection | Cursor,
    *,
    job_id: int,
    job_type: str,
    terminal_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return lane. Reads meta keys: lane, job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
        SELECT r.meta->>'lane'
          FROM refs r
         WHERE r.ref_id = %s
           AND r.kind = 'job'
           AND r.meta->>'job_type' = %s
           AND r.meta ? 'lane'
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS'
                    AND t.value = ANY(%s)
               )
        """,
        (job_id, job_type, terminal_statuses),
    ).fetchone()


def factory_signal_rows(
    conn: Connection | Cursor, *, ref_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, created_at, max tag created_at, max chunk created_at, max event ts. Reads meta keys: none. Also reads chunks, ref_events, ref_tags, refs, tags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.created_at,
                   (SELECT max(rt.created_at) FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND (r.kind = 'job' OR t.namespace <> 'OPEN'
                            OR t.value NOT LIKE 'rescue:%%')),
                   (SELECT max(c.created_at) FROM chunks c
                     WHERE c.ref_id = r.ref_id
                       AND (r.kind = 'job'
                            OR c.chunk_kind
                               NOT IN ('todo_comment', 'gripe_comment')
                            OR c.text NOT LIKE 'rescue:%%')),
                   (SELECT max(e.ts) FROM ref_events e
                     WHERE e.ref_id = r.ref_id)
              FROM refs r WHERE r.ref_id = ANY(%s)
            """,
        (ref_ids,),
    ).fetchall()


def reviewed_job_row(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return status, meta (including finished_at), status created_at. Reads meta keys: none. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
                SELECT (SELECT t.value
                          FROM ref_tags rt JOIN tags t USING (tag_id)
                         WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1),
                       r.meta,
                       (SELECT rt.created_at
                          FROM ref_tags rt JOIN tags t USING (tag_id)
                         WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1)
                  FROM refs r
                 WHERE r.kind = 'job' AND r.ref_id = %s
                """,
        (job_id,),
    ).fetchone()


def repo_lease_job_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta. Reads meta keys: none. Also reads refs."""
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'job'",
        (job_id,),
    ).fetchone()


def job_transcript(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return transcript. Reads meta keys: transcript. Also reads refs."""
    return conn.execute(
        "SELECT meta->>'transcript' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def wanted_repo(
    conn: Connection | Cursor, *, want_key: str, job_id: int
) -> tuple[Any, ...] | None:
    """Return repository named by the supplied repo_lease_wanted meta key.
    Reads meta[want_key].repo. Also reads refs.
    """
    return conn.execute(
        "SELECT meta -> %s ->> 'repo' FROM refs WHERE ref_id = %s",
        (want_key, job_id),
    ).fetchone()


def search_child_states(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id and status. Reads no meta keys; also reads ref_tags and tags."""
    return conn.execute(
        """
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id
                         AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'queued'
                   )
              FROM refs r
             WHERE r.ref_id = ANY(%s)
               AND r.kind = 'job'
               AND r.retired_at IS NULL
            """,
        (job_ids,),
    ).fetchall()


def recover_search_batch(
    conn: Connection | Cursor, *, parent_id: int, idem_key: str
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta idem_key."""
    return conn.execute(
        """
            SELECT ref_id FROM refs
             WHERE parent_id = %s AND kind = 'job'
               AND meta->>'idem_key' = %s
             ORDER BY ref_id LIMIT 1
            """,
        (parent_id, idem_key),
    ).fetchone()


def seed_todo_handled(
    conn: Connection | Cursor, *, seed_todo_id: int
) -> tuple[Any, ...] | None:
    """Return whether the seed todo is settled or has a nonfailed job. Reads no meta keys; also reads seed todo refs, ref_tags and tags."""
    return conn.execute(
        """
            SELECT
              COALESCE(
                (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = st.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                'open'
              ) IN ('done', 'won''t-do')
              OR EXISTS (
                    SELECT 1 FROM refs j
                      JOIN ref_tags rt2 ON rt2.ref_id = j.ref_id
                      JOIN tags t2 ON t2.tag_id = rt2.tag_id
                     WHERE j.parent_id = st.ref_id AND j.kind = 'job'
                       AND j.retired_at IS NULL
                       AND t2.namespace = 'STATUS'
                       AND t2.value NOT IN ('failed', 'cancelled')
                  )
            FROM refs st WHERE st.ref_id = %(sid)s
            """,
        {"sid": seed_todo_id},
    ).fetchone()


def memory_process_status(
    conn: Connection | Cursor, *, job_id: int | None
) -> tuple[Any, ...] | None:
    """Return status. Reads no meta keys; also reads ref_tags and tags."""
    return conn.execute(
        "SELECT t.value FROM refs r JOIN ref_tags rt ON rt.ref_id=r.ref_id "
        "JOIN tags t USING(tag_id) WHERE r.ref_id=%s AND r.kind='job' "
        "AND r.retired_at IS NULL AND t.namespace='STATUS'",
        (job_id,),
    ).fetchone()


def completion_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta for completion stamping. Returns whole meta without selecting keys."""
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'job'",
        (job_id,),
    ).fetchone()


#: The ``survey_extract`` job rows whose ``params.paper`` resolves to
#: ``%s`` — the paper's ref_id or a ref merged into it
#: (``meta.superseded_by`` chains, walked backwards; ``UNION`` dedup
#: ends cycles). ``paper`` resolves exactly the way
#: ``survey_extract._paper_id`` resolves it: digits or a ``pa<digits>``
#: handle (whitespace/zero-pad tolerant), nothing else — a plain slug
#: never resolved there, so none is matched here.
def survey_paper_jobs(
    conn: Connection | Cursor,
    *,
    paper_id: int,
    terminal_statuses: Sequence[str],
    job_type: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, params and live. Reads meta superseded_by on paper refs,
    and job_type/params.paper on jobs; returned params supplies survey settings.
    Also reads paper refs, ref_tags and tags.
    """
    return conn.execute(
        """
WITH RECURSIVE ids AS (
    SELECT %s::bigint AS ref_id
    UNION
    SELECT r.ref_id
      FROM refs r
      JOIN ids ON (r.meta ->> 'superseded_by') ~ '^(pa)?[0-9]+$'
              AND regexp_replace(r.meta ->> 'superseded_by', '^pa', '')::bigint
                  = ids.ref_id
)
SELECT j.ref_id, j.meta -> 'params' AS params,
       NOT EXISTS (
             SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
              WHERE rt.ref_id = j.ref_id
                AND t.namespace = 'STATUS'
                AND t.value = ANY(%s)
       ) AS live
  FROM refs j
 WHERE j.kind = 'job' AND j.retired_at IS NULL
   AND j.meta ->> 'job_type' = %s
   AND (
        (btrim(j.meta -> 'params' ->> 'paper') ~ '^[0-9]+$'
         AND btrim(j.meta -> 'params' ->> 'paper')::bigint
             IN (SELECT ref_id FROM ids))
     OR (btrim(j.meta -> 'params' ->> 'paper') ~ '^pa[0-9]+$'
         AND substr(btrim(j.meta -> 'params' ->> 'paper'), 3)::bigint
             IN (SELECT ref_id FROM ids))
       )
 ORDER BY j.ref_id DESC
""",
        (paper_id, terminal_statuses, job_type),
    ).fetchall()


def kill_requested(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return whether meta contains kill_requested for the held child job."""
    return conn.execute(
        "SELECT meta ? 'kill_requested' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def lock_yielding_job(conn: Connection | Cursor, *, job_id: int) -> None:
    """Lock the yielding job by ref_id; returns nothing. Reads no meta keys."""
    conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    )


def yielding_job_status(
    conn: Connection | Cursor, *, job_id: int, status_namespace: str
) -> tuple[Any, ...] | None:
    """Return status value for the yielding job. Reads no meta keys; also reads ref_tags
    and tags.
    """
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s AND t.namespace = %s",
        (
            job_id,
            status_namespace,
        ),
    ).fetchone()


def reservation_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta.reserved for releasing the held job's resource reservation."""
    return conn.execute(
        "SELECT meta->'reserved' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def claimed_job_parent(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return parent_id for the claimed job. Reads no meta keys."""
    return conn.execute(
        "SELECT parent_id FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def cancel_request_tag(
    conn: Connection | Cursor, *, job_id: int, status_namespace: str, cancel_status: str
) -> tuple[Any, ...] | None:
    """Return one when the held job has a cancellation request. Reads no meta keys; also
    reads ref_tags and tags.
    """
    return conn.execute(
        """
        SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = %s
           AND t.namespace = %s
           AND t.value = %s
         LIMIT 1
        """,
        (
            job_id,
            status_namespace,
            cancel_status,
        ),
    ).fetchone()


def lock_parked_job_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return locked meta before parking the held job; caller reads submit_attempt and
    pause_parks. Returns the whole meta object.
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    ).fetchone()


def lock_memory_kill_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return locked meta and prio for the memory-killed job; caller reads killed_memory,
    outcome, footprint, footprint_req, job_type, size, executor and params. Returns
    the whole meta object.
    """
    return conn.execute(
        "SELECT meta, prio FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    ).fetchone()


def harvest_job_parent(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return parent_id for the job whose sandbox is being harvested. Reads no meta keys."""
    return conn.execute(
        "SELECT parent_id FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def job_params(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return meta.params for the held job."""
    return conn.execute(
        "SELECT meta->'params' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def child_wall_seconds(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return meta.params.resources.wall_seconds for the coordinator's child jobs."""
    return conn.execute(
        "SELECT meta->'params'->'resources'->>'wall_seconds' "
        "FROM refs WHERE ref_id = ANY(%s)",
        (job_ids,),
    ).fetchall()


def lock_job_deadline(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta.deadline under a NOWAIT row lock for the held job."""
    return conn.execute(
        "SELECT meta->'deadline' FROM refs WHERE ref_id = %s FOR UPDATE NOWAIT",
        (job_id,),
    ).fetchone()


def lock_submit_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return locked meta before stamping a detached handle; caller reads submit_attempt
    and params.resources.wall_seconds. Returns the whole meta object.
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    ).fetchone()


def adopted_submit_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta after adopting a detached handle; caller reads job_type and
    submit_started_at. Returns the whole meta object, including compute_handle
    and submit_attempt.
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def bounded_dispatch_status(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return status value after the bounded dispatch stops waiting. Reads no meta keys;
    also reads ref_tags and tags.
    """
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s AND t.namespace = 'STATUS'",
        (job_id,),
    ).fetchone()


def briefing_parent(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return parent_id for the briefing job requesting a retry. Reads no meta keys."""
    return conn.execute(
        "SELECT parent_id FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def survey_child_state(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return whole meta and status (default queued) for the awaited survey child. Caller
    reads meta.acceptance; also reads ref_tags and tags.
    """
    return conn.execute(
        "SELECT r.meta, COALESCE("
        "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        "   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),"
        "  'queued') "
        "FROM refs r WHERE r.ref_id = %s",
        (job_id,),
    ).fetchone()


def survey_job_status(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return the survey job's status value. Reads no meta keys; also reads ref_tags and
    tags.
    """
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'STATUS' LIMIT 1",
        (job_id,),
    ).fetchone()


def lock_survey_sibling_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return locked whole meta for the sibling survey; caller reads
    survey_revision_request, coordinator_state.restart, phase, run_token and body_mark.
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    ).fetchone()


def wake_payload_reason(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta.wake_when.payload.why for the job being requeued."""
    return conn.execute(
        "SELECT meta->'wake_when'->'payload'->>'why' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def cancelled_wake_payload_reason(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta.wake_when.payload.why for the parked job being cancelled."""
    return conn.execute(
        "SELECT meta->'wake_when'->'payload'->>'why' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def degraded_wake_parent(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return parent_id for the held job whose children exceeded their deadline. Reads no
    meta keys.
    """
    return conn.execute(
        "SELECT parent_id FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def seed_completion_stamped(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return whether meta contains finished_at for the held seed job."""
    return conn.execute(
        "SELECT meta ? 'finished_at' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def seed_artifact_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta.artifacts for deduplicating the held seed job's harvested files."""
    return conn.execute(
        "SELECT meta->'artifacts' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def parent_todo(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return parent todo ref_id for the held job. Reads no meta keys;
    also reads parent todo refs.
    """
    return conn.execute(
        """
            SELECT p.ref_id
              FROM refs j
              JOIN refs p ON p.ref_id = j.parent_id
             WHERE j.ref_id = %s
               AND p.kind = 'todo'
               AND p.retired_at IS NULL
            """,
        (job_id,),
    ).fetchone()


def job_duration_seconds(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return elapsed seconds from created_at to now for the job. Reads no meta keys."""
    return conn.execute(
        "SELECT extract(epoch FROM (now() - created_at)) FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def result_job_timestamps(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return created_at and updated_at while finalizing the held job's result.
    Reads no meta keys.
    """
    return conn.execute(
        "SELECT created_at, updated_at FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()
