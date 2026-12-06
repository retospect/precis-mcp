"""Queue memory rewrites after refs retire (gr770641).

The retirement trigger records only the ref and its retirement timestamp.
This pass searches public live memories and files one todo per retirement.
The todo retains the lexical query and opts in to speculative memories so
the default recall fence cannot hide live mentions during replay.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from precis.mcpd.verbcall import render_verb
from precis.store import ChunkInsert, Tag
from precis.store._secret_scope import secret_fence, viewing_public_refs
from precis.utils.handle_registry import try_format
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store

_SERVICE = "memory_retirement"
_BACKFILL_KEY = "memory_retirement:backfill_queued"
_HANDLE_PATTERN = r"\m([a-z]{2}[0-9]{1,19})\M"


def _memory_text_sql() -> str:
    visible = secret_fence("m", path=_SERVICE)
    return f"""
        WITH memories AS MATERIALIZED (
            SELECT m.ref_id, concat_ws(E'\n', m.title, m.meta->>'hook',
                       (SELECT string_agg(c.text, E'\n' ORDER BY c.ord, c.chunk_id)
                        FROM chunks c WHERE c.ref_id = m.ref_id
                          AND c.retired_at IS NULL AND c.ord >= 0
                          AND c.chunk_kind = 'memory_body')) AS prose
            FROM refs m
            WHERE m.kind = 'memory' AND m.retired_at IS NULL AND {visible}
        )
    """


def _seed_backfill(conn: Connection) -> None:
    # The marker and the seed commit together. New retirements enqueue
    # independently, including while the historical scan is in progress.
    if conn.execute(
        "SELECT 1 FROM app_state WHERE key = %s", (_BACKFILL_KEY,)
    ).fetchone():
        return
    if not conn.execute(
        "INSERT INTO app_state (key, value) VALUES (%s, '1') "
        "ON CONFLICT DO NOTHING RETURNING key",
        (_BACKFILL_KEY,),
    ).fetchone():
        return
    conn.execute(
        _memory_text_sql()
        + """
        , mentioned AS (
            SELECT DISTINCT substring(hit[1] FROM 3)::numeric AS ref_id
            FROM memories CROSS JOIN LATERAL regexp_matches(prose, %s, 'gi') hit
        )
        INSERT INTO memory_retirement_queue (ref_id, retired_at)
        SELECT r.ref_id, r.retired_at FROM mentioned h
        JOIN refs r ON r.ref_id = CASE WHEN h.ref_id <= 9223372036854775807
                                      THEN h.ref_id::bigint END
        WHERE r.retired_at IS NOT NULL
        ON CONFLICT DO NOTHING
        """,
        (_HANDLE_PATTERN,),
    )


def _successors(store: Store, conn: Connection, ref_id: int) -> list[str]:
    resolved = store.follow_supersede_address(ref_id, conn=conn)
    candidates = conn.execute(
        """
        SELECT DISTINCT r.ref_id, r.kind, r.retired_at
        FROM links l JOIN refs r ON r.ref_id = l.src_ref_id
        WHERE l.dst_ref_id = %s AND l.relation = 'supersedes'
        UNION
        SELECT r.ref_id, r.kind, r.retired_at
        FROM links l JOIN refs r ON r.ref_id = l.dst_ref_id
        WHERE l.src_ref_id = %s AND l.relation = 'refines'
        """,
        (ref_id, ref_id),
    ).fetchall()
    addresses = {resolved} if resolved else set()
    for rid, kind, retired in candidates:
        address = (
            store.follow_supersede_address(rid, conn=conn)
            if retired is not None
            else try_format(kind, rid)
        )
        if address:
            addresses.add(address)

    # Recheck the resolved endpoint, including endpoints behind tombstone
    # chains. A shared todo may not reveal the identity of a private ref.
    return [
        address
        for address in sorted(addresses)
        if address.startswith(("md:", "python:"))
        or store.resolve_handle(address, conn=conn) is not None
    ]


def _file_todo(
    store: Store,
    conn: Connection,
    *,
    ref_id: int,
    handle: str,
    reason: str | None,
    memories: list[int],
) -> None:
    successors = _successors(store, conn, ref_id)
    reason = reason or ("Superseded." if successors else "No reason recorded.")
    search = {
        "kind": "memory",
        "q": handle,
        "mode": "lexical",
        "args": {"include_speculative": True},
    }
    replay = f"{render_verb('search', 'memory', q=handle, mode='lexical', args=search['args'])}"
    body = "\n".join(
        [
            f"Retired handle: `{handle}`.",
            f"Retirement reason: {reason}",
            f"Known successors: {', '.join(successors) or 'None established.'}",
            "",
            f"Re-run `{replay}` and page through the results before editing.",
            "Also check the memories listed below for current text and any linked successor map.",
            "Use each memory's normal edit path so the previous wording stays in history.",
            "Replace the handle where the successor fits the claim. If it has no successor, "
            "remove the reference and preserve the surrounding claim.",
            "For a split or uncertain mapping, check the evidence before choosing a rewrite.",
            "Get approval before editing a human-origin memory. Recheck that the ref "
            "is still retired before applying changes.",
            "Close this todo after reading back the edits and checking for remaining references.",
            "",
            "Memories found at retirement follow-up:",
            *(f"- me{rid}" for rid in memories),
        ]
    )
    todo = store.insert_ref(
        kind="todo",
        slug=None,
        title=f"Rewrite memory references to retired {handle}",
        meta={
            "source": _SERVICE,
            "llm_tier": "opus",
            "retired_handle": handle,
            "retirement_reason": reason,
            "successors": successors,
            "search": search,
        },
        conn=conn,
    )
    store.add_tag(todo.id, Tag.closed("STATUS", "open"), set_by="system", conn=conn)
    store.add_tag(
        todo.id, Tag.open("origin:memory-retirement"), set_by="system", conn=conn
    )
    store.chunks.insert_chunks(
        todo.id,
        [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "todo_body"})],
        conn=conn,
    )


def run_memory_retirement_pass(store: Store, *, limit: int) -> BatchResult:
    """Search one batch and commit its todos and queue acknowledgements together."""
    from precis.content import stood_down

    if message := stood_down("memory", "run memory retirement pass"):
        import logging

        logging.getLogger(__name__).info(message)
        return BatchResult(handler="memory_retirement", claimed=0, ok=0, failed=0)

    with viewing_public_refs():
        with store.tx() as conn:
            _seed_backfill(conn)
        with store.tx() as conn:
            visible = secret_fence("r", path=_SERVICE)
            rows = conn.execute(
                f"""
                SELECT q.ref_id, r.kind, reason.text, r.ref_id IS NOT NULL
                FROM memory_retirement_queue q
                LEFT JOIN refs r ON r.ref_id = q.ref_id AND r.retired_at = q.retired_at
                    AND {visible}
                LEFT JOIN LATERAL (
                    SELECT coalesce(e.payload->>'reason', e.payload->>'why') AS text
                    FROM ref_events e
                    WHERE e.ref_id = r.ref_id AND e.ts = q.retired_at
                      AND coalesce(e.payload->>'reason', e.payload->>'why') IS NOT NULL
                    ORDER BY e.ts DESC, e.event_id DESC LIMIT 1
                ) reason ON true
                ORDER BY q.retired_at DESC, q.ref_id
                LIMIT %s FOR UPDATE OF q SKIP LOCKED
                """,
                (max(0, min(limit, 32)),),
            ).fetchall()
            handles = {
                handle: (ref_id, reason)
                for ref_id, kind, reason, active in rows
                if active and (handle := try_format(kind, ref_id))
            }
            memories: dict[str, list[int]] = defaultdict(list)
            if handles:
                alternatives = "|".join(handles)
                matches = conn.execute(
                    _memory_text_sql()
                    + """
                    SELECT DISTINCT lower(hit[1]), ref_id
                    FROM memories CROSS JOIN LATERAL regexp_matches(prose, %s, 'gi') hit
                    ORDER BY 1, 2
                    """,
                    (rf"\m({alternatives})\M",),
                )
                for handle, memory_id in matches:
                    memories[handle].append(memory_id)
            for handle, (ref_id, reason) in handles.items():
                if memories[handle]:
                    _file_todo(
                        store,
                        conn,
                        ref_id=ref_id,
                        handle=handle,
                        reason=reason,
                        memories=memories[handle],
                    )
            if rows:
                conn.execute(
                    "DELETE FROM memory_retirement_queue WHERE ref_id = ANY(%s)",
                    ([row[0] for row in rows],),
                )
    return BatchResult(
        handler=_SERVICE,
        claimed=len(rows),
        ok=len(rows),
        failed=0,
        extra={"todos_filed": sum(bool(ids) for ids in memories.values())},
    )
