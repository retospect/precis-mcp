"""Body SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any, cast

from psycopg import Connection, Cursor


def landed_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read live todo comments beginning with the landed marker in chunk order."""
    return conn.execute(
        "SELECT c.ref_id, c.text FROM chunks c "
        "WHERE c.ref_id = ANY(%s) AND c.chunk_kind = 'todo_comment' "
        "AND c.retired_at IS NULL AND c.text LIKE 'landed:%%' "
        "ORDER BY c.ref_id, c.ord",
        (ref_ids,),
    ).fetchall()


def gripe_reports_with_asks(
    conn: Connection[Any] | Cursor[Any],
    *,
    answered_ask_from_sql: str,
    recommend_before_sql: str,
    recommend_after_sql: str,
    ruling_chunk_kinds: list[str],
    ruling_pattern: str,
    comment_kind: str,
    spec_prefix: str,
    digest: str,
    terminal_statuses: list[str],
    answer_pattern: str,
    recommend_prefix: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read gripe reports, tags and ruling-question timestamps."""
    return conn.execute(
        f"""
                SELECT r.ref_id, coalesce(r.title, ''), r.created_at,
                       coalesce(r.meta, '{{}}'::jsonb), r.set_by,
                       coalesce((SELECT c.text FROM chunks c
                                  WHERE c.ref_id = r.ref_id
                                    AND c.chunk_kind = 'gripe_body'
                                  ORDER BY c.ord LIMIT 1), ''),
                       coalesce((SELECT array_agg(t.namespace || ':' || t.value)
                                   FROM ref_tags rt
                                   JOIN tags t ON t.tag_id = rt.tag_id
                                  WHERE rt.ref_id = r.ref_id
                                    AND t.namespace IN ('OPEN', 'FLAG')), '{{}}'),
                       (SELECT count(*) FROM links l
                         WHERE l.src_ref_id = r.ref_id
                           AND l.relation = 'supersedes'),
                       (SELECT max(c.created_at) FROM chunks c
                         WHERE c.ref_id = r.ref_id
                           AND c.chunk_kind = ANY(%s)
                           AND c.text ~ %s) AS ruled_at,
                       (SELECT max(c.created_at) FROM chunks c
                         WHERE c.ref_id = r.ref_id
                           AND c.chunk_kind = %s
                           AND c.text LIKE %s) AS spec_asked_at,
                       (SELECT max(a.created_at) FROM refs a
                         WHERE a.kind = 'todo' AND a.retired_at IS NULL
                           AND a.meta->>'digest' = %s
                           AND a.meta->>'ask_of' = r.ref_id::text
                           AND COALESCE(
                                 (SELECT t.value FROM ref_tags art
                                    JOIN tags t ON t.tag_id = art.tag_id
                                   WHERE art.ref_id = a.ref_id
                                     AND t.namespace = 'STATUS' LIMIT 1),
                                 'open') <> ALL(%s)) AS ask_todo_at,
                       (SELECT rt.created_at FROM ref_tags rt
                          JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = r.ref_id
                           AND t.namespace = 'OPEN'
                           AND t.value LIKE 'reto:%%'
                         ORDER BY t.value LIMIT 1) AS ask_tag_at,
                       (SELECT max(ac.created_at) {answered_ask_from_sql}
                          ) AS answered_at,
                       {recommend_before_sql} AS rec_before,
                       {recommend_after_sql} AS rec_after
                  FROM refs r
                 WHERE r.ref_id = ANY(%s)
                """,
        (
            ruling_chunk_kinds,
            ruling_pattern,
            comment_kind,
            spec_prefix,
            digest,
            terminal_statuses,
            terminal_statuses,
            answer_pattern,
            comment_kind,
            recommend_prefix,
            terminal_statuses,
            answer_pattern,
            comment_kind,
            recommend_prefix,
            terminal_statuses,
            answer_pattern,
            ref_ids,
        ),
    ).fetchall()


def live_gripe_reports(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read live gripe titles and their first body pieces."""
    return conn.execute(
        """
                SELECT r.ref_id, coalesce(r.title, ''),
                       coalesce((SELECT c.text FROM chunks c
                                  WHERE c.ref_id = r.ref_id
                                    AND c.chunk_kind = 'gripe_body'
                                  ORDER BY c.ord LIMIT 1), '')
                  FROM refs r
                 WHERE r.ref_id = ANY(%s) AND r.kind = 'gripe'
                   AND r.retired_at IS NULL
                """,
        (ref_ids,),
    ).fetchall()


def live_gripe_texts(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read live gripe body and comment text."""
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s "
        "AND chunk_kind IN ('gripe_body', 'gripe_comment') "
        "AND retired_at IS NULL",
        (ref_id,),
    ).fetchall()


def next_ord(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> tuple[Any, ...]:
    """Read the next piece ordinal for a record."""
    return cast(
        tuple[Any, ...],
        conn.execute(
            "SELECT coalesce(max(ord) + 1, 0) FROM chunks WHERE ref_id = %s", (ref_id,)
        ).fetchone(),
    )


def ordered_live_gripe_texts(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read live gripe body and comments in ordinal and piece order."""
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s "
        "AND chunk_kind IN ('gripe_body', 'gripe_comment') "
        "AND retired_at IS NULL ORDER BY ord, chunk_id",
        (ref_id,),
    ).fetchall()


def merged_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], comment_kind: str
) -> list[tuple[Any, ...]]:
    """Read live merged-report comments in ordinal order."""
    return conn.execute(
        """
            SELECT ref_id, text FROM chunks
             WHERE ref_id = ANY(%s) AND chunk_kind = %s
               AND retired_at IS NULL AND text LIKE 'merged: gr%%'
             ORDER BY ord
            """,
        (ref_ids, comment_kind),
    ).fetchall()


def texts_of_kind(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, chunk_kind: str
) -> list[tuple[Any, ...]]:
    """Read text pieces of the supplied kind."""
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = %s",
        (ref_id, chunk_kind),
    ).fetchall()


def recommendation_text_sql(
    *, g: str, priority_nudge_prefix: str, comparison: str, order: str
) -> str:
    """Build a ruling recommendation text subquery."""
    return f"""(
        SELECT c.text FROM chunks c
         WHERE c.ref_id = {g} AND c.chunk_kind = %s
           AND c.retired_at IS NULL
           AND c.text LIKE %s AND c.text NOT LIKE '{priority_nudge_prefix}%%'
           {comparison}
         ORDER BY {order} LIMIT 1)"""


def latest_idempotent_comment_record(
    conn: Connection[Any] | Cursor[Any],
    *,
    kind: str,
    chunk_kind: str,
    idem_key: str,
    marker_key: str,
) -> tuple[Any, ...] | None:
    """Read the latest live record with a marked idempotent comment."""
    return conn.execute(
        "SELECT c.ref_id FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
        "WHERE r.kind = %s AND r.retired_at IS NULL AND c.chunk_kind = %s "
        "AND c.meta->>'idem_key' = %s AND c.meta->>%s = 'true' "
        "ORDER BY c.chunk_id DESC LIMIT 1",
        (kind, chunk_kind, idem_key, marker_key),
    ).fetchone()


def latest_gripe_comment(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a gripe's latest comment by ordinal."""
    return conn.execute(
        "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = 'gripe_comment' ORDER BY c.ord DESC LIMIT 1",
        (ref_id,),
    ).fetchone()


def matching_comment(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, chunk_kind: str, pattern: str
) -> tuple[Any, ...] | None:
    """Read a marker for a matching piece of the supplied kind."""
    return conn.execute(
        "SELECT 1 FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = %s AND c.text LIKE %s LIMIT 1",
        (ref_id, chunk_kind, pattern),
    ).fetchone()


def latest_visible_comment(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_id: int,
    chunk_kind: str,
    hidden_ords: list[int],
) -> tuple[Any, ...] | None:
    """Read the latest comment outside the hidden ordinals."""
    return conn.execute(
        "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = %s AND NOT (c.ord = ANY(%s::int[])) "
        "ORDER BY c.ord DESC LIMIT 1",
        (ref_id, chunk_kind, hidden_ords),
    ).fetchone()


def next_positive_ord(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...]:
    """Read the next piece ordinal, starting at one."""
    return cast(
        tuple[Any, ...],
        conn.execute(
            "SELECT coalesce(max(ord), 0) + 1 FROM chunks WHERE ref_id = %s", (ref_id,)
        ).fetchone(),
    )


def latest_visible_todo_comment(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, hidden_ords: list[int]
) -> tuple[Any, ...] | None:
    """Read the latest todo comment outside the hidden ordinals."""
    return conn.execute(
        "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = 'todo_comment' "
        "AND NOT (c.ord = ANY(%s::int[])) "
        "ORDER BY c.ord DESC LIMIT 1",
        (ref_id, hidden_ords),
    ).fetchone()


def matching_gripe_comment(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, pattern: str
) -> tuple[Any, ...] | None:
    """Read a marker for a matching gripe comment."""
    return conn.execute(
        "SELECT 1 FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = 'gripe_comment' AND c.text LIKE %s LIMIT 1",
        (ref_id, pattern),
    ).fetchone()


def gripe_comment_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, pattern: str
) -> tuple[Any, ...] | None:
    """Read a marker for a gripe comment matching the supplied pattern."""
    return conn.execute(
        "SELECT 1 FROM chunks WHERE ref_id = %s "
        "AND chunk_kind = 'gripe_comment' AND text LIKE %s LIMIT 1",
        (ref_id, pattern),
    ).fetchone()


def next_zero_based_ord(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the next piece ordinal, starting at zero."""
    return conn.execute(
        "SELECT coalesce(max(ord), -1) + 1 FROM chunks WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def ordered_matching_gripe_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, pattern: str
) -> list[tuple[Any, ...]]:
    """Read matching gripe comments in ordinal order."""
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s "
        "AND chunk_kind = 'gripe_comment' AND text LIKE %s ORDER BY ord",
        (ref_id, pattern),
    ).fetchall()


def first_default_embedding(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, chunk_kind: str
) -> tuple[Any, ...] | None:
    """Read a record's first live piece vector from the default embedder."""
    return conn.execute(
        """
        SELECT ce.vector
          FROM chunks c
          JOIN chunk_embeddings ce
            ON ce.chunk_id = c.chunk_id AND ce.status = 'ok'
          JOIN embedders e ON e.name = ce.embedder AND e.is_default
         WHERE c.ref_id = %s AND c.chunk_kind = %s
           AND c.retired_at IS NULL
         ORDER BY c.ord
         LIMIT 1
        """,
        (ref_id, chunk_kind),
    ).fetchone()


def live_nonnegative_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], chunk_kind: str
) -> list[tuple[Any, ...]]:
    """Read live comments with nonnegative ordinals in record and ordinal order."""
    return conn.execute(
        "SELECT ref_id, ord, text FROM chunks WHERE ref_id = ANY(%s) "
        "AND chunk_kind = %s AND ord >= 0 AND retired_at IS NULL "
        "ORDER BY ref_id, ord",
        (ref_ids, chunk_kind),
    ).fetchall()


def live_nonnegative_pieces(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], chunk_kinds: list[str]
) -> list[tuple[Any, ...]]:
    """Read live pieces of the supplied kinds with nonnegative ordinals."""
    return conn.execute(
        "SELECT c.ref_id, c.ord, c.chunk_kind, c.text, c.created_at "
        "FROM chunks c WHERE c.ref_id = ANY(%s) AND c.ord >= 0 "
        "AND c.chunk_kind = ANY(%s) AND c.retired_at IS NULL "
        "ORDER BY c.ref_id, c.ord",
        (ref_ids, chunk_kinds),
    ).fetchall()


def delete_piece(conn: Connection[Any] | Cursor[Any], *, chunk_id: int) -> None:
    """Delete the supplied piece."""
    conn.execute(
        "DELETE FROM chunks WHERE chunk_id = %s",
        (chunk_id,),
    )


def live_piece_with_text(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, chunk_kind: str, text: str
) -> tuple[Any, ...] | None:
    """Read a marker for a live piece with the supplied kind and text."""
    return conn.execute(
        "SELECT 1 FROM chunks WHERE ref_id = %s AND chunk_kind = %s "
        "AND retired_at IS NULL AND text = %s LIMIT 1",
        (ref_id, chunk_kind, text),
    ).fetchone()


def matching_live_gripe_and_todo_comments(
    conn: Connection[Any] | Cursor[Any], *, pattern: str
) -> list[tuple[Any, ...]]:
    """Read matching comment text on live gripes and todos."""
    return conn.execute(
        """
    SELECT r.kind, c.ref_id, c.text
      FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
     WHERE r.retired_at IS NULL
       AND r.kind IN ('gripe', 'todo')
       AND c.chunk_kind IN ('gripe_comment', 'todo_comment')
       AND c.text ~* %s
""",
        (pattern,),
    ).fetchall()


def nonempty_headings(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, limit: int
) -> list[tuple[Any, ...]]:
    """Read nonempty headings in ordinal order up to the supplied limit."""
    return conn.execute(
        """
            SELECT text FROM chunks
             WHERE ref_id = %s AND chunk_kind = 'heading'
               AND COALESCE(text, '') <> ''
             ORDER BY ord
             LIMIT %s
            """,
        (ref_id, limit),
    ).fetchall()


def ordered_texts_excluding_kinds(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, excluded_kinds: list[str]
) -> list[tuple[Any, ...]]:
    """Read text in ordinal order excluding the supplied piece kinds."""
    return conn.execute(
        """
            SELECT text
              FROM chunks
             WHERE ref_id = %s
               AND chunk_kind != ALL(%s)
             ORDER BY ord
            """,
        (ref_id, excluded_kinds),
    ).fetchall()


def first_piece_matching_kind(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, kind_pattern: str
) -> tuple[Any, ...] | None:
    """Read the first piece whose kind matches the supplied pattern."""
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s "
        "AND chunk_kind LIKE %s ORDER BY ord LIMIT 1",
        (ref_id, kind_pattern),
    ).fetchone()


def latest_pieces_matching_kind(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, kind_pattern: str, limit: int
) -> list[tuple[Any, ...]]:
    """Read the latest pieces whose kinds match the supplied pattern."""
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s "
        "AND chunk_kind LIKE %s ORDER BY ord DESC LIMIT %s",
        (ref_id, kind_pattern, limit),
    ).fetchall()


def records_with_target_files_and_pieces(
    conn: Connection[Any] | Cursor[Any],
    *,
    target_key: str,
    branch_files_key: str,
    ref_ids: list[int],
    body_kind: str,
    comment_kind: str,
) -> list[tuple[Any, ...]]:
    """Read land targets, stamped files, attempt tags and task pieces."""
    return conn.execute(
        """
            WITH inputs AS (
                SELECT r.ref_id, r.meta->%s AS target,
                       r.meta->%s AS branch_files, ARRAY(
                    SELECT t.value
                      FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                       AND starts_with(t.value, 'attempt:')
                ) AS retry_tags
                  FROM refs r WHERE r.ref_id = ANY(%s)
            )
            SELECT i.ref_id, i.target, i.retry_tags, i.branch_files,
                   c.ord, c.chunk_kind, c.text
              FROM inputs i
              LEFT JOIN chunks c ON c.ref_id = i.ref_id AND c.ord >= 0
                   AND c.chunk_kind IN (%s, %s)
             ORDER BY i.ref_id, c.ord
            """,
        (target_key, branch_files_key, ref_ids, body_kind, comment_kind),
    ).fetchall()


def latest_comment_text(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, chunk_kind: str
) -> Any:
    """Read the latest piece text of the supplied kind by ordinal."""
    return conn.execute(
        "SELECT c.text FROM chunks c WHERE c.ref_id = %s "
        "AND c.chunk_kind = %s ORDER BY c.ord DESC LIMIT 1",
        (ref_id, chunk_kind),
    ).fetchone()


def first_live_gripe_comment_matching(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, text_pattern: str
) -> tuple[Any, ...] | None:
    """Read the first live gripe comment matching the supplied text pattern."""
    return conn.execute(
        "SELECT text FROM chunks "
        "WHERE ref_id = %s AND chunk_kind = 'gripe_comment' "
        "AND retired_at IS NULL AND text LIKE %s "
        "ORDER BY ord LIMIT 1",
        (ref_id, text_pattern),
    ).fetchone()


def content_sha(
    conn: Connection[Any] | Cursor[Any], *, chunk_id: int
) -> tuple[Any, ...] | None:
    """Read a piece's content hash."""
    return conn.execute(
        "SELECT content_sha FROM chunks WHERE chunk_id = %s",
        (chunk_id,),
    ).fetchone()


def ref_id(
    conn: Connection[Any] | Cursor[Any], *, chunk_id: int
) -> tuple[Any, ...] | None:
    """Read the record owning a piece."""
    return conn.execute(
        "SELECT ref_id FROM chunks WHERE chunk_id = %s",
        (chunk_id,),
    ).fetchone()


def next_nonnegative_ord(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the next nonnegative piece ordinal, defaulting to zero."""
    return conn.execute(
        "SELECT COALESCE(MAX(ord) + 1, 0) FROM chunks WHERE ref_id = %s AND ord >= 0",
        (ref_id,),
    ).fetchone()


def matching_live_piece(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, chunk_kind: str, pattern: str
) -> tuple[Any, ...] | None:
    """Read a marker for a live piece matching the supplied kind and text pattern."""
    return conn.execute(
        "SELECT 1 FROM chunks WHERE ref_id = %s AND chunk_kind = %s "
        "AND retired_at IS NULL AND text LIKE %s LIMIT 1",
        (ref_id, chunk_kind, pattern),
    ).fetchone()


def reopen_failed_artifacts(
    conn: Connection[Any] | Cursor[Any],
    *,
    table: str,
    artifact_col: str,
    artifact: str,
    max_attempts: int,
    patterns: list[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Delete matching failed artifacts and their claims, returning piece ids."""
    return conn.execute(
        f"""
        WITH doomed AS (
            SELECT chunk_id
              FROM {table}
             WHERE {artifact_col} = %(artifact)s
               AND status = 'failed'
               AND attempts < %(max_attempts)s
               AND last_error ILIKE ANY(%(patterns)s)
             ORDER BY chunk_id
             LIMIT %(limit)s
               FOR UPDATE SKIP LOCKED
        ),
        drop_claims AS (
            DELETE FROM chunk_claims cl
             USING doomed d
             WHERE cl.chunk_id = d.chunk_id AND cl.artifact = %(artifact)s
        )
        DELETE FROM {table} t
         USING doomed d
         WHERE t.chunk_id = d.chunk_id AND t.{artifact_col} = %(artifact)s
        RETURNING t.chunk_id
    """,
        {
            "artifact": artifact,
            "max_attempts": max_attempts,
            "patterns": patterns,
            "limit": limit,
        },
    ).fetchall()
