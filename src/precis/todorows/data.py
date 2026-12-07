"""Data SQL on the caller's connection or cursor."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def workspace_roots(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str, p_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read workspace metadata where a todo's workspace differs from its parent."""
    return conn.execute(f"""
            SELECT r.ref_id, r.title,
                   r.meta->'workspace'->>'path'    AS path,
                   r.meta->'workspace'->>'format'  AS format,
                   r.meta->'workspace'->>'brief'   AS brief
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND r.meta->'workspace'->>'path' IS NOT NULL
               AND (
                   r.parent_id IS NULL
                   OR (SELECT p.meta->'workspace'->>'path' FROM refs p
                         WHERE p.ref_id = r.parent_id AND {p_visibility_sql})
                      IS DISTINCT FROM r.meta->'workspace'->>'path'
               )
             ORDER BY r.ref_id
            """).fetchall()


def scheduled_records(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read schedules, delivery targets and last ticks of nonbuiltin todos."""
    return conn.execute(f"""
            SELECT r.ref_id, r.title,
                   COALESCE(r.meta->'schedule'->>'cron',
                            'at:' || (r.meta->'schedule'->>'at')) AS cron,
                   r.meta->'deliver'->>'target' AS deliver,
                   (SELECT max(e.ts)::text FROM ref_events e
                     WHERE e.ref_id = r.ref_id
                       AND e.source = 'schedule'
                       AND e.event IN ('spawn', 'deliver')) AS last_tick
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND (r.meta ? 'schedule')
               AND (r.meta->>'builtin') IS NULL
             ORDER BY r.ref_id
            """).fetchall()


def authority_facets(
    conn: Connection[Any] | Cursor[Any],
    *,
    rotation_root_key: str,
    worker_mintable_key: str,
    ref_id: int,
) -> tuple[Any, ...] | None:
    """Read rotation-root and worker-mintable booleans by their meta keys."""
    return conn.execute(
        """
            SELECT COALESCE((meta->>%s)::boolean, false) AS rotation_root,
                   COALESCE((meta->>%s)::boolean, true) AS worker_mintable
              FROM refs WHERE ref_id = %s
            """,
        (rotation_root_key, worker_mintable_key, ref_id),
    ).fetchone()


def builtin_of(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the builtin meta value without interpreting it."""
    return conn.execute(
        "SELECT meta->>'builtin' FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def stamp_expired_claims(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], claim_minutes: int
) -> list[tuple[Any, ...]]:
    """Stamp unclaimed or expired leases and return the claims won."""
    return conn.execute(
        """
            UPDATE refs r
               SET meta = jsonb_set(
                            r.meta, '{pipeline}',
                            coalesce(r.meta->'pipeline', '{}'::jsonb)
                            || jsonb_build_object(
                                'claimed_at',
                                to_char(now() AT TIME ZONE 'UTC',
                                        'YYYY-MM-DD"T"HH24:MI:SS"Z"')))
             WHERE r.ref_id = ANY(%s)
               AND r.retired_at IS NULL
               AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                    OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                       < now() - %s * interval '1 minute')
            RETURNING r.ref_id, r.meta->'pipeline'->>'claimed_at'
            """,
        (ref_ids, claim_minutes),
    ).fetchall()


def replace_meta(
    conn: Connection[Any] | Cursor[Any], *, meta: dict[str, Any], ref_id: int
) -> None:
    """Replace a record's metadata."""
    conn.execute("UPDATE refs SET meta = %s WHERE ref_id = %s", (Jsonb(meta), ref_id))


def merge_meta(
    conn: Connection[Any] | Cursor[Any], *, meta_patch: dict[str, Any], ref_id: int
) -> None:
    """Merge top-level metadata keys into a record."""
    conn.execute(
        "UPDATE refs SET meta = coalesce(meta, '{}'::jsonb) || %s::jsonb "
        "WHERE ref_id = %s",
        (Jsonb(meta_patch), ref_id),
    )


def live_digest_asks(
    conn: Connection[Any] | Cursor[Any], *, digest: str, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read nonterminal digest asks and their gripe metadata key."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->>'ask_of' FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.meta->>'digest' = %s
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             ORDER BY r.ref_id DESC
            """,
        (digest, terminal_statuses),
    ).fetchall()


def fix_of(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's fix metadata value."""
    return conn.execute(
        "SELECT meta->'fix' FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def merge_metadata(
    conn: Connection[Any] | Cursor[Any], *, meta_patch: dict[str, Any], ref_id: int
) -> None:
    """Merge top-level metadata keys into a record."""
    conn.execute(
        "UPDATE refs SET meta = COALESCE(meta, '{}'::jsonb) "
        "|| %s::jsonb WHERE ref_id = %s",
        (Jsonb(meta_patch), ref_id),
    )


def remove_until(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove a record's until metadata key."""
    conn.execute("UPDATE refs SET meta = meta - 'until' WHERE ref_id = %s", (ref_id,))


def hidden_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's hidden comment ordinals."""
    return conn.execute(
        "SELECT COALESCE(r.meta->'hidden_comments', '[]'::jsonb) "
        "FROM refs r WHERE r.ref_id = %s",
        (ref_id,),
    ).fetchone()


def parked_and_hold_tags(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read parked metadata, status values and hold-related tags."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'parked',
               (SELECT string_agg(t.value, ', ' ORDER BY t.value)
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'),
               (SELECT string_agg(t.value, ', ' ORDER BY t.value)
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                   AND (t.value LIKE 'rescue:%%' OR t.value LIKE 'child-failed:%%'
                        OR t.value LIKE 'waiting-for:%%' OR t.value LIKE 'hold:%%'
                        OR t.value = 'halt'))
          FROM refs r WHERE r.ref_id = ANY(%s) ORDER BY r.ref_id
        """,
        (ref_ids,),
    ).fetchall()


def claim_records_missing_parents(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], claim_minutes: int
) -> list[tuple[Any, ...]]:
    """Claim expired leases on records missing duplicate parents and return ids."""
    return conn.execute(
        """
        UPDATE refs r
           SET meta = jsonb_set(
                        r.meta, '{pipeline}',
                        coalesce(r.meta->'pipeline', '{}'::jsonb)
                        || jsonb_build_object(
                            'claimed_at',
                            to_char(now() AT TIME ZONE 'UTC',
                                    'YYYY-MM-DD"T"HH24:MI:SS"Z"')))
         WHERE r.ref_id = ANY(%s)
           AND r.retired_at IS NULL
           AND NOT (r.meta ? 'dup_parents')
           AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                   < now() - %s * interval '1 minute')
        RETURNING r.ref_id
        """,
        (ref_ids, claim_minutes),
    ).fetchall()


def set_duplicate_parents(
    conn: Connection[Any] | Cursor[Any],
    *,
    parents: list[dict[str, Any]],
    ref_id: int,
    drop_lease_sql: str,
) -> None:
    """Set duplicate-parent metadata while dropping the pipeline lease."""
    conn.execute(
        f"""
        UPDATE refs
           SET meta = ({drop_lease_sql})
                      || jsonb_build_object('dup_parents', %s::jsonb)
         WHERE ref_id = %s AND retired_at IS NULL
        """,
        (Jsonb(parents), ref_id),
    )


def release_pipeline_claim(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, drop_lease_sql: str
) -> None:
    """Drop the pipeline lease from a record's metadata."""
    conn.execute(
        f"UPDATE refs SET meta = {drop_lease_sql} WHERE ref_id = %s", (ref_id,)
    )


def live_alias_pairs_matching(
    conn: Connection[Any] | Cursor[Any], *, wanted: list[str]
) -> list[tuple[Any, ...]]:
    """Read live alias pairs matching the supplied handles."""
    return conn.execute(
        "SELECT meta->'alias'->>'a', meta->'alias'->>'b' FROM refs "
        "WHERE kind = 'alias' AND retired_at IS NULL "
        "AND (meta->'alias'->>'expires_at' IS NULL "
        "     OR (meta->'alias'->>'expires_at')::timestamptz > now()) "
        "AND (lower(meta->'alias'->>'a') = ANY(%s) "
        "     OR lower(meta->'alias'->>'b') = ANY(%s))",
        (wanted, wanted),
    ).fetchall()


def alias_pairs_with_liveness(
    conn: Connection[Any] | Cursor[Any],
) -> list[tuple[Any, ...]]:
    """Read alias pairs, liveness flags and code-anchor key presence."""
    return conn.execute(
        "SELECT meta->'alias'->>'a', meta->'alias'->>'b', "
        "(retired_at IS NULL "
        " AND (meta->'alias'->>'expires_at' IS NULL "
        "      OR (meta->'alias'->>'expires_at')::timestamptz > now())) "
        "AS live, meta ? 'code_anchor' "
        "FROM refs WHERE kind = 'alias'"
    ).fetchall()


def workspace(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's workspace metadata."""
    return conn.execute(
        "SELECT meta->'workspace' FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def remove_llm_tier(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove the llm_tier metadata key and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'llm_tier', "
        "updated_at = now() WHERE ref_id = %s",
        (ref_id,),
    )


def remove_params(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove the params metadata key and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'params', updated_at = now() WHERE ref_id = %s",
        (ref_id,),
    )


def remove_meta_key(
    conn: Connection[Any] | Cursor[Any], *, key: str, ref_id: int
) -> None:
    """Remove the supplied metadata key and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta - %s::text, updated_at = now() WHERE ref_id = %s",
        (key, ref_id),
    )


def set_hidden_comments(
    conn: Connection[Any] | Cursor[Any], *, number: int, ref_id: int, operation_sql: str
) -> None:
    """Update hidden comment ordinals using the supplied operation."""
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(COALESCE(meta, '{}'::jsonb), "
        f"'{{hidden_comments}}', {operation_sql}), updated_at = now() WHERE ref_id = %s",
        (number, ref_id),
    )


def open_child_with_meta_key(
    conn: Connection[Any] | Cursor[Any],
    *,
    parent_id: int,
    meta_key: str,
    terminal_statuses: list[str],
) -> tuple[Any, ...] | None:
    """Read the first nonterminal child carrying the supplied metadata key."""
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.parent_id = %s AND r.meta ? %s
           AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                              AND t.value = ANY(%s))
         ORDER BY r.ref_id LIMIT 1
        """,
        (parent_id, meta_key, terminal_statuses),
    ).fetchone()


def record_score(
    conn: Connection[Any] | Cursor[Any], *, score_sql: str, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's score using the supplied expression."""
    return conn.execute(
        f"SELECT {score_sql} FROM refs r WHERE r.ref_id = %s",
        (ref_id,),
    ).fetchone()


def live_plan_with_source(
    conn: Connection[Any] | Cursor[Any],
    *,
    source_todo_key: str,
    source_todo_id: str,
    terminal_statuses: list[str],
) -> tuple[Any, ...] | None:
    """Read the first nonterminal plan root with the supplied source."""
    return conn.execute(
        """
            SELECT r.ref_id FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.meta->>%s = %s
               AND EXISTS (SELECT 1 FROM ref_tags pt JOIN tags p USING (tag_id)
                            WHERE pt.ref_id = r.ref_id AND p.namespace = 'OPEN'
                              AND p.value = 'plan:' || r.ref_id)
               AND NOT EXISTS (SELECT 1 FROM ref_tags st JOIN tags s USING (tag_id)
                                WHERE st.ref_id = r.ref_id
                                  AND s.namespace = 'STATUS'
                                  AND s.value = ANY(%s))
             ORDER BY r.ref_id LIMIT 1
            """,
        (source_todo_key, source_todo_id, terminal_statuses),
    ).fetchone()


def live_gripes_with_object_and_tag(
    conn: Connection[Any] | Cursor[Any], *, meta_key: str, tag: str
) -> list[tuple[Any, ...]]:
    """Read live gripes carrying an object metadata key and open tag."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta FROM refs r
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND jsonb_typeof(r.meta -> %s::text) = 'object'
               AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                              AND t.value = %s)
             ORDER BY r.ref_id
            """,
        (meta_key, tag),
    ).fetchall()


def live_gripe_objects_with_matching_tag(
    conn: Connection[Any] | Cursor[Any], *, meta_key: str, tag_pattern: str
) -> list[tuple[Any, ...]]:
    """Read live gripe objects and their matching open tags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta, t.value FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND jsonb_typeof(r.meta -> %s::text) = 'object'
               AND t.namespace = 'OPEN' AND t.value LIKE %s
            """,
        (meta_key, tag_pattern),
    ).fetchall()


def live_todo_with_meta_value(
    conn: Connection[Any] | Cursor[Any], *, meta_key: str, meta_value: str
) -> tuple[Any, ...] | None:
    """Read a marker for a live todo with the supplied metadata value."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'todo' AND retired_at IS NULL "
        "AND meta ->> %s = %s LIMIT 1",
        (meta_key, meta_value),
    ).fetchone()


def ordered_live_gripe_objects_with_matching_tag(
    conn: Connection[Any] | Cursor[Any], *, meta_key: str, tag_pattern: str
) -> list[tuple[Any, ...]]:
    """Read live gripe objects and matching open tags in record order."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta, t.value
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND jsonb_typeof(r.meta -> %s::text) = 'object'
               AND t.namespace = 'OPEN' AND t.value LIKE %s
             ORDER BY r.ref_id
            """,
        (meta_key, tag_pattern),
    ).fetchall()


def open_breaker_asks(
    conn: Connection[Any] | Cursor[Any], *, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read nonterminal breaker asks and their breaker metadata."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->'breaker' FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND jsonb_typeof(r.meta->'breaker') = 'object'
               AND NOT EXISTS (SELECT 1 FROM ref_tags st
                                 JOIN tags s ON s.tag_id = st.tag_id
                                WHERE st.ref_id = r.ref_id
                                  AND s.namespace = 'STATUS'
                                  AND s.value = ANY(%s))
            """,
        (terminal_statuses,),
    ).fetchall()


def terminal_breaker_last_jobs(
    conn: Connection[Any] | Cursor[Any], *, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read each lane's latest job watermark from terminal breaker metadata."""
    return conn.execute(
        """
            SELECT lane.value, max((r.meta->'breaker'->>'last_job')::bigint)
              FROM refs r,
                   jsonb_array_elements_text(r.meta->'breaker'->'lanes') AS lane(value)
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND jsonb_typeof(r.meta->'breaker') = 'object'
               AND EXISTS (SELECT 1 FROM ref_tags st
                             JOIN tags s ON s.tag_id = st.tag_id
                            WHERE st.ref_id = r.ref_id
                              AND s.namespace = 'STATUS' AND s.value = ANY(%s))
             GROUP BY lane.value
            """,
        (terminal_statuses,),
    ).fetchall()


def metadata(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's metadata."""
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def anchor(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's anchor metadata value."""
    return conn.execute(
        "SELECT meta->>'anchor' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def working_set(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's working-set metadata."""
    return conn.execute(
        "SELECT meta->'working_set' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def tick_count(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's integer tick count."""
    return conn.execute(
        "SELECT (meta->>'tick_count')::int FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def budget_usd(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's budget metadata value."""
    return conn.execute(
        "SELECT meta->>'budget_usd' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def increment_tick_count(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Increment a record's tick count and read the new value."""
    return conn.execute(
        """
            UPDATE refs
               SET meta = jsonb_set(
                     COALESCE(meta, '{}'::jsonb),
                     '{tick_count}',
                     to_jsonb(COALESCE((meta->>'tick_count')::int, 0) + 1),
                     true
                   )
             WHERE ref_id = %s
         RETURNING (meta->>'tick_count')::int
            """,
        (ref_id,),
    ).fetchone()


def open_chore_batch(
    conn: Connection[Any] | Cursor[Any], *, chore_kind: str, terminal_sql: str
) -> tuple[Any, ...] | None:
    """Read the first nonterminal todo with the supplied chore batch."""
    return conn.execute(
        f"""
        SELECT r.ref_id FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.meta->>'chore_batch' = %s
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt
                    JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                   LIMIT 1),
                 'open') NOT IN {terminal_sql}
         ORDER BY r.ref_id LIMIT 1
        """,
        (chore_kind,),
    ).fetchone()


def latest_rescue_diagnosis_todo(
    conn: Connection[Any] | Cursor[Any], *, rescue_for: str, since: datetime
) -> tuple[Any, ...] | None:
    """Read the latest live diagnosis todo for a node since the supplied time."""
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.meta->>'rescue_for' = %s
           AND r.created_at >= %s
         ORDER BY r.ref_id DESC LIMIT 1
        """,
        (rescue_for, since),
    ).fetchone()


def drop_llm_tier(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove a record's llm_tier metadata key."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'llm_tier' WHERE ref_id = %s", (ref_id,)
    )


def nonterminal_todo_objects(
    conn: Connection[Any] | Cursor[Any], *, meta_key: str, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read nonterminal live todos carrying the supplied metadata object."""
    return conn.execute(
        """
                SELECT r.ref_id, r.meta->%s, NULL FROM refs r
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND jsonb_typeof(r.meta->%s) = 'object'
                   AND NOT EXISTS (SELECT 1 FROM ref_tags st
                                     JOIN tags s ON s.tag_id = st.tag_id
                                    WHERE st.ref_id = r.ref_id
                                      AND s.namespace = 'STATUS'
                                      AND s.value = ANY(%s))
                """,
        (meta_key, meta_key, terminal_statuses),
    ).fetchall()


def terminal_todo_objects_since(
    conn: Connection[Any] | Cursor[Any],
    *,
    meta_key: str,
    terminal_statuses: list[str],
    since: datetime,
) -> list[tuple[Any, ...]]:
    """Read recently terminal live todos carrying the supplied metadata object."""
    return conn.execute(
        """
                SELECT r.ref_id, r.meta->%s, st.created_at FROM refs r
                  JOIN ref_tags st ON st.ref_id = r.ref_id
                  JOIN tags s ON s.tag_id = st.tag_id
                   AND s.namespace = 'STATUS' AND s.value = ANY(%s)
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND jsonb_typeof(r.meta->%s) = 'object'
                   AND st.created_at > %s
                """,
        (meta_key, terminal_statuses, meta_key, since),
    ).fetchall()


def live_todo_judging_job(
    conn: Connection[Any] | Cursor[Any], *, job_id: int
) -> tuple[Any, ...] | None:
    """Read a marker for a live todo judging the supplied job."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'todo' AND retired_at IS NULL "
        "AND (meta->'judges'->>'job')::bigint = %s LIMIT 1",
        (job_id,),
    ).fetchone()


def review_findings_for_build(
    conn: Connection[Any] | Cursor[Any], *, review_build: str, landed_sha: str
) -> list[tuple[Any, ...]]:
    """Read gripe review findings recorded for a build and landed SHA."""
    return conn.execute(
        """
            SELECT meta->>'review_finding'
              FROM refs
             WHERE kind = 'gripe' AND meta->>'review_build' = %s
               AND meta->>'landed_sha' = %s
            """,
        (review_build, landed_sha),
    ).fetchall()


def generated_preland_reviewers(
    conn: Connection[Any] | Cursor[Any], *, source_handle: str, preland_review_key: str
) -> list[tuple[Any, ...]]:
    """Read live pre-land reviewer todos generated from a source handle."""
    return conn.execute(
        """
            SELECT ref_id FROM refs
             WHERE kind = 'todo' AND retired_at IS NULL
               AND meta->'generate'->>'role' = 'reviewer'
               AND meta->'generate'->>'from' = %s
               AND meta->%s = 'true'::jsonb
            """,
        (source_handle, preland_review_key),
    ).fetchall()


def release_test_ownership(
    conn: Connection[Any] | Cursor[Any], *, tests_key: str, carried_key: str
) -> list[tuple[Any, ...]]:
    """Read release plans with reserved tests, carry receipts and status."""
    return conn.execute(
        """
            SELECT r.meta->'release', r.meta->%s, r.meta->%s,
                   (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1)
              FROM refs r JOIN ref_tags rp ON rp.ref_id = r.ref_id
              JOIN tags p ON p.tag_id = rp.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND p.namespace = 'OPEN' AND p.value = 'release-pass'
               AND r.meta->'release'->>'rN' IS NOT NULL
             ORDER BY r.ref_id
            """,
        (tests_key, carried_key),
    ).fetchall()


def review_and_anchor(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's review persona and anchor metadata."""
    return conn.execute(
        "SELECT meta->>'review', meta->>'anchor' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def plan_tick_resume_streak(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's consecutive plan tick resume count, defaulting to zero."""
    return conn.execute(
        "SELECT COALESCE((meta->>'plan_tick_resume_streak')::int, 0) "
        "FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def set_plan_tick_resume_streak(
    conn: Connection[Any] | Cursor[Any], *, streak: int, ref_id: int
) -> None:
    """Set a record's consecutive plan tick resume count."""
    conn.execute(
        "UPDATE refs SET meta = jsonb_set("
        "COALESCE(meta, '{}'::jsonb), '{plan_tick_resume_streak}', "
        "to_jsonb(%s::int)) WHERE ref_id = %s",
        (streak, ref_id),
    )


def remove_plan_tick_resume_streak(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> None:
    """Remove an existing plan tick resume count."""
    conn.execute(
        "UPDATE refs SET meta = COALESCE(meta, '{}'::jsonb) - "
        "'plan_tick_resume_streak' WHERE ref_id = %s "
        "AND meta ? 'plan_tick_resume_streak'",
        (ref_id,),
    )


def boolean_meta_value(
    conn: Connection[Any] | Cursor[Any], *, key: str, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a boolean metadata value, defaulting to false."""
    return conn.execute(
        "SELECT COALESCE((meta->>%s)::boolean, false) FROM refs WHERE ref_id = %s",
        (key, ref_id),
    ).fetchone()


def live_folder_metadata(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a live folder's metadata."""
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'folder' "
        "AND retired_at IS NULL",
        (ref_id,),
    ).fetchone()


def plaintext_child_slugs_and_metadata(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int
) -> list[tuple[Any, ...]]:
    """Read live plaintext children's first cite keys and metadata."""
    return conn.execute(
        "SELECT (SELECT id_value FROM ref_identifiers "
        "         WHERE ref_id = refs.ref_id AND id_kind = 'cite_key' "
        "         ORDER BY created_at, id_value LIMIT 1) AS slug, "
        "       meta "
        "  FROM refs WHERE parent_id = %s "
        "   AND kind = 'plaintext' AND retired_at IS NULL",
        (parent_id,),
    ).fetchall()


def sandbox_harvest_folder_id(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's sandbox harvest folder pointer."""
    return conn.execute(
        "SELECT meta->>'sandbox_harvest_folder_id' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def harvest_orig_paths(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int
) -> list[tuple[Any, ...]]:
    """Read original harvest paths from live plaintext children carrying the key."""
    return conn.execute(
        "SELECT meta->>'harvest_orig_path' FROM refs "
        " WHERE parent_id = %s AND kind = 'plaintext' AND retired_at IS NULL "
        "   AND meta ? 'harvest_orig_path'",
        (parent_id,),
    ).fetchall()


def children_of_scheduled_records(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read supplied records whose live parent carries schedule metadata."""
    return conn.execute(
        "SELECT r.ref_id FROM refs r "
        "JOIN refs w ON w.ref_id = r.parent_id "
        "WHERE r.ref_id = ANY(%s) "
        "AND w.retired_at IS NULL "
        "AND w.meta ? 'schedule'",
        (ref_ids,),
    ).fetchall()


def executor_records_without_llm_tier(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], executors: list[str]
) -> list[tuple[Any, ...]]:
    """Read supplied records with a matching executor and no llm_tier key."""
    return conn.execute(
        "SELECT r.ref_id FROM refs r "
        "WHERE r.ref_id = ANY(%s) "
        "AND r.meta->>'executor' = ANY(%s) "
        "AND NOT (r.meta ? 'llm_tier')",
        (ref_ids, executors),
    ).fetchall()


def set_skipped_reason(
    conn: Connection[Any] | Cursor[Any], *, reason: str, ref_id: int
) -> None:
    """Set the skipped metadata reason."""
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object('skipped', %s::text) "
        "WHERE ref_id = %s",
        (reason, ref_id),
    )


def mark_skipped_pending(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Mark a record skipped because previous work is pending."""
    conn.execute(
        "UPDATE refs SET meta = meta || "
        "jsonb_build_object('skipped', 'previous pending') "
        "WHERE ref_id = %s",
        (ref_id,),
    )


def remove_child_job_auto_check(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> None:
    """Remove an auto_check only when its type is child_job_succeeded."""
    conn.execute(
        """
                UPDATE refs
                   SET meta = meta - 'auto_check'
                 WHERE ref_id = %s
                   AND meta->'auto_check'->>'type' = 'child_job_succeeded'
                """,
        (ref_id,),
    )


def set_child_job_auto_check(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> None:
    """Set auto_check metadata to child_job_succeeded."""
    conn.execute(
        """
                UPDATE refs
                   SET meta = meta || jsonb_build_object(
                                'auto_check',
                                jsonb_build_object('type', 'child_job_succeeded')
                              )
                 WHERE ref_id = %s
                """,
        (ref_id,),
    )


def task_class(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's task class metadata."""
    return conn.execute(
        "SELECT meta->>'task_class' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


#: Initializes ``meta.last_parked_at`` to ``now()`` the first time the
#: phase sees this leaf without one already tracked — "refreshed when the
#: pass first sees a new park" (see ``precis.workers.sweeper``): a successful
#: unpark clears the key (below) so the NEXT park re-initializes it fresh
#: rather than measuring cool-down against a stale prior park.
def initialize_last_parked_at(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> None:
    """Initialize the park timestamp only when it has not been tracked."""
    conn.execute(
        """
    UPDATE refs
       SET meta = jsonb_set(
             COALESCE(meta, '{}'::jsonb), '{last_parked_at}', to_jsonb(now()), true
           )
     WHERE ref_id = %s
       AND NOT (meta ? 'last_parked_at')
""",
        (ref_id,),
    )


#: Atomic bump of ``meta.unpark_attempts`` + clear of ``last_parked_at``
#: (the just-completed park cycle is over) — mirrors ``_job_bubble.
#: _bump_orphan_retry_count``'s single ``UPDATE … RETURNING`` shape.
def increment_unpark_attempts(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Clear the completed park timestamp and read the incremented retry count."""
    return conn.execute(
        """
    UPDATE refs
       SET meta = (meta - 'last_parked_at') || jsonb_build_object(
             'unpark_attempts', COALESCE((meta->>'unpark_attempts')::int, 0) + 1
           )
     WHERE ref_id = %s
 RETURNING (meta->>'unpark_attempts')::int
""",
        (ref_id,),
    ).fetchone()


def park_timestamp_and_attempts(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the park timestamp and retry count, defaulting the count to zero."""
    return conn.execute(
        "SELECT (meta->>'last_parked_at')::timestamptz, "
        "       COALESCE((meta->>'unpark_attempts')::int, 0) "
        "  FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def remove_park_bookkeeping(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> None:
    """Remove the failure engine, retry count and park timestamp."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'parked_engine_version' "
        "                 - 'unpark_attempts' - 'last_parked_at' "
        "WHERE ref_id = %s",
        (ref_id,),
    )


def set_halt(
    conn: Connection[Any] | Cursor[Any], *, halt: dict[str, Any], ref_id: int
) -> None:
    """Set halt metadata and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(meta, '{halt}', %s), updated_at = now() "
        "WHERE ref_id = %s",
        (Jsonb(halt), ref_id),
    )


def merge_meta_and_stamp(
    conn: Connection[Any] | Cursor[Any], *, meta_patch: dict[str, Any], ref_id: int
) -> None:
    """Merge top-level metadata and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta || %s, updated_at = now() WHERE ref_id = %s",
        (Jsonb(meta_patch), ref_id),
    )


def latest_open_alert(
    conn: Connection[Any] | Cursor[Any], *, source: str, fingerprint: str
) -> tuple[Any, ...] | None:
    """Read the newest unresolved live alert id and metadata."""
    return conn.execute(
        "SELECT ref_id, meta FROM refs WHERE kind = 'alert' AND retired_at IS NULL "
        "AND alert_source = %s AND fingerprint = %s AND resolved_at IS NULL "
        "ORDER BY ref_id DESC LIMIT 1",
        (source, fingerprint),
    ).fetchone()


def latest_resolved_alert_watermark(
    conn: Connection[Any] | Cursor[Any], *, source: str, fingerprint: str
) -> tuple[Any, ...] | None:
    """Read the newest resolved alert's halt watermark and resolution time."""
    return conn.execute(
        "SELECT meta->>'halt_watermark', resolved_at FROM refs WHERE kind = 'alert' "
        "AND alert_source = %s AND fingerprint = %s AND resolved_at IS NOT NULL "
        "ORDER BY ref_id DESC LIMIT 1",
        (source, fingerprint),
    ).fetchone()


def resolved_alert_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: str, source: str
) -> tuple[Any, ...] | None:
    """Read a marker for a resolved alert matching its text id and source."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'alert' AND ref_id::text = %s "
        "AND alert_source = %s AND resolved_at IS NOT NULL",
        (ref_id, source),
    ).fetchone()


def consume_deliverable_retry(
    conn: Connection[Any] | Cursor[Any],
    *,
    retry_at_key: str,
    retried_at: str,
    ref_id: int,
) -> None:
    """Remove the retry request and record the retried timestamp."""
    conn.execute(
        f"UPDATE refs SET meta = (meta - '{retry_at_key}') "
        "|| jsonb_build_object('deliverable_retried_at', %s::text) "
        "WHERE ref_id = %s",
        (retried_at, ref_id),
    )


def live_child_with_tick_stamp(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int, stamp: str
) -> tuple[Any, ...] | None:
    """Read a marker for a live child with the supplied spawned tick stamp."""
    return conn.execute(
        """
        SELECT 1 FROM refs
         WHERE parent_id = %s
           AND retired_at IS NULL
           AND meta->>'spawned_for_tick' = %s
         LIMIT 1
        """,
        (parent_id, stamp),
    ).fetchone()


def live_builtin_todo(
    conn: Connection[Any] | Cursor[Any], *, builtin: str
) -> tuple[Any, ...] | None:
    """Read the first live todo with the supplied builtin metadata value."""
    return conn.execute(
        "SELECT ref_id FROM refs "
        "WHERE kind='todo' AND retired_at IS NULL "
        "AND meta->>'builtin' = %s LIMIT 1",
        (builtin,),
    ).fetchone()


def clear_halt_repair_pending(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> None:
    """Clear the halt repair-pending flag when it is true."""
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(meta, '{halt,repair_pending}', 'false'::jsonb) "
        "WHERE ref_id = %s AND meta->'halt'->>'repair_pending' = 'true'",
        (ref_id,),
    )


def remove_auto_check(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove a record's automatic check metadata."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'auto_check' WHERE ref_id = %s",
        (ref_id,),
    )


def reclaim_unfinished_agentlog(
    conn: Connection[Any] | Cursor[Any],
    *,
    still_advertised_sql: str,
    claim_id: int,
    boot_id: str,
    host: str,
    process: str,
    patch: str,
) -> tuple[Any, ...] | None:
    """Finalize an unfinished agentlog only if its holder is no longer advertised."""
    return conn.execute(
        "UPDATE refs "
        "   SET meta = meta || %(patch)s::jsonb, updated_at = now() "
        " WHERE ref_id = %(claim_id)s AND kind = 'agentlog' "
        "   AND NOT meta ? 'ended_at' "
        "   AND meta -> 'worker' ->> 'boot_id' = %(boot_id)s "
        "   AND NOT EXISTS (" + still_advertised_sql + ") "
        "RETURNING ref_id",
        {
            "claim_id": claim_id,
            "boot_id": boot_id,
            "host": host,
            "process": process,
            "patch": patch,
        },
    ).fetchone()
