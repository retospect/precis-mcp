"""Storage operations for core records that span Content projections.

This module owns only predicates, witness pins and scheduling metadata.
Writers of prose, history, tags and derived values use Content. The caller
is responsible for authorization and for the surrounding transaction.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.group import groups_of
from mcp_dispatch_pg.link import link
from psycopg import Connection
from psycopg.errors import RaiseException

from precis.errors import BadInput
from precis.todo import TERMINAL_TODO_STATUSES

if TYPE_CHECKING:
    from precis.content import gate


def viewer_groups(conn: Connection[Any], viewer: str) -> list[int] | None:
    """Distinguish a copied, unused handle reservation from group grants."""
    row = conn.execute(
        "SELECT EXISTS (SELECT FROM core.type WHERE slug='group'),"
        " EXISTS (SELECT FROM core.link_type WHERE slug='in-group')"
    ).fetchone()
    if row == (False, False):
        return None
    if row == (True, False):
        # port/sql/01_registries.sql reserves gp even on databases with
        # no group service. Recognize only that exact empty reservation
        # in a completed copy. The reader still enforces account ownership.
        from precis.port.runner import Runner

        reserved = conn.execute(
            """SELECT 1 FROM core.type
               WHERE slug='group' AND code='gp' AND module='core'
                 AND NOT history AND NOT purge
                 AND derive=ARRAY['vector','keyword','summary']::text[]
                 AND NOT EXISTS (SELECT FROM core.record WHERE type='group')
                 AND NOT EXISTS (SELECT FROM core.link WHERE type='in-group')"""
        ).fetchone()
        if reserved and Runner().copied(conn):
            return None
    if row != (True, True):
        raise LookupError
    try:
        return groups_of(conn, actor=viewer)  # [] means owner only.
    except RaiseException as error:
        raise LookupError from error


def lexical_ids(content: Content, kinds: list[str], query: str) -> list[int]:
    """The lexical filter used before recency sorting and counting."""
    return [
        r[0]
        for r in content._connection.execute(
            """SELECT id FROM core.record WHERE type=ANY(%s) AND NOT version
           AND retired_at IS NULL AND tsv @@ websearch_to_tsquery('english',%s)""",
            (kinds, query),
        )
    ]


def quarantine_root(conn: Connection[Any], todo_id: int) -> int | None:
    row = conn.execute(
        """WITH RECURSIVE lineage AS (
               SELECT id, parent FROM core.record WHERE id = %s AND NOT version
               UNION
               SELECT p.id, p.parent FROM core.record p JOIN lineage l ON l.parent=p.id
               WHERE NOT p.version
           ) SELECT id FROM lineage JOIN core.alias a ON a.record=id
             WHERE a.scheme='todo-root' AND a.value='gripes'""",
        (todo_id,),
    ).fetchone()
    return int(row[0]) if row else None


_TRIAGE = """WITH RECURSIVE quarantine(id) AS (
  SELECT record FROM core.alias WHERE scheme='todo-root' AND value='gripes'
  UNION SELECT c.id FROM core.record c JOIN quarantine q ON c.parent=q.id
        WHERE NOT c.version AND c.type='todo'
), live AS (
  SELECT r.id,r.parent,r.type FROM core.record r WHERE NOT r.version AND r.retired_at IS NULL
  AND NOT EXISTS (SELECT FROM core.tagging t JOIN core.alias a ON a.record=t.tag AND a.scheme='tag'
    WHERE t.record=r.id AND a.value=ANY(%s) AND (t.expires_at IS NULL OR t.expires_at>now()))
) """


def doable_ids(conn: Connection[Any]) -> list[int]:
    """Current open leaves, excluding the full quarantine and live blockers."""
    return [
        r[0]
        for r in conn.execute(
            _TRIAGE
            + """
        SELECT t.id FROM live t WHERE t.type='todo'
        AND NOT EXISTS (SELECT FROM quarantine q WHERE q.id=t.id)
        AND NOT EXISTS (SELECT FROM live c WHERE c.parent=t.id AND c.type='todo')
        AND NOT EXISTS (SELECT FROM core.link l JOIN live b ON b.id=l.dst
                        WHERE l.src=t.id AND l.type='blocked-by')
    """,
            ([f"STATUS:{s}" for s in TERMINAL_TODO_STATUSES],),
        )
    ]


def triage_candidates(conn: Connection[Any]) -> list[int]:
    """A dedicated triage worker consumes open filings in id order."""
    return [
        r[0]
        for r in conn.execute(
            _TRIAGE
            + """
        SELECT t.id FROM live t JOIN quarantine q ON t.id=q.id
        JOIN core.alias a ON a.scheme='todo-root' AND a.value='gripes' AND t.parent=a.record
        WHERE t.type='todo' AND NOT EXISTS (
            SELECT FROM core.tagging status JOIN core.alias name
              ON name.record=status.tag AND name.scheme='tag'
              WHERE status.record=t.id AND name.value LIKE 'STATUS:%%' AND name.value<>'STATUS:open'
                AND (status.expires_at IS NULL OR status.expires_at>now())
        ) ORDER BY t.id LIMIT 10
    """,
            ([f"STATUS:{s}" for s in TERMINAL_TODO_STATUSES],),
        )
    ]


LIVE = """SELECT l.dst, l.dst_hash, s.id, s.data->>'level' AS level
          FROM core.link l JOIN core.record s ON s.id=l.src
          WHERE l.type='seals' AND l.dst_hash IS NOT NULL AND s.type='seal'
            AND NOT s.version AND s.retired_at IS NULL
            AND s.data->>'level' IN ('human','robo')"""


def matches(conn: Connection[Any], level: str) -> list[int]:
    """Group before applying any page, count or lexical/vector ranking."""
    if level not in {"human", "robo", "stale", "unsealed"}:
        raise BadInput(
            "Invalid seal state",
            options=["human", "robo", "stale", "unsealed"],
            next="use sealed=human, robo, stale or unsealed",
        )
    rows = conn.execute(
        f"""WITH pins AS ({LIVE}), states AS (
             SELECT m.id, CASE
               WHEN bool_or(p.level='human' AND p.dst_hash=m.hash) THEN 'human'
               WHEN bool_or(p.dst_hash=m.hash) THEN 'robo'
               WHEN count(p.id)>0 THEN 'stale' ELSE 'unsealed' END AS state
             FROM core.record m LEFT JOIN pins p ON p.dst=m.id
             WHERE m.type='memory' AND NOT m.version AND m.retired_at IS NULL
             GROUP BY m.id
           ) SELECT id FROM states WHERE state=ANY(%s)""",
        (["human", "robo"] if level == "robo" else [level],),
    )
    return [r[0] for r in rows]


def visible(content: Content, who: gate.Principal, ids: list[int]) -> set[int]:
    """An old witness can never disclose a memory the reader has since lost."""
    if not ids or "memory" in who.disabled:
        return set()
    pins = content._connection.execute(
        f"SELECT id,dst FROM ({LIVE}) pins WHERE id=ANY(%s)", (ids,)
    ).fetchall()
    if not pins:
        return set()
    readable = {
        r.id
        for r in content.get(
            sorted({p[1] for p in pins}), view="keywords", follow=False, mark=None
        )
        if r.type == "memory" and not r.retired_at and who.admits("memory", r.id)
    }
    return {src for src, dst in pins if dst in readable}


def archived_witnesses(content: Content, memory: Record) -> list[tuple[str, int]]:
    """Match archived versions by both replaced_by and raw hash."""
    rows = content._connection.execute(
        f"""WITH pins AS ({LIVE})
        SELECT DISTINCT encode(v.hash,'hex'),s.id FROM core.record v
        JOIN pins s ON s.dst=v.replaced_by AND s.dst_hash=v.hash
        WHERE v.replaced_by=%s AND v.version ORDER BY 1,2""",
        (memory.id,),
    )
    return [(row[0], row[1]) for row in rows]


def existing_seal(
    content: Content, memory: int, digest: bytes, level: str
) -> int | None:
    row = content._connection.execute(
        f"SELECT id FROM ({LIVE}) p WHERE dst=%s AND dst_hash=%s AND level=%s ORDER BY id LIMIT 1",
        (memory, digest, level),
    ).fetchone()
    return int(row[0]) if row else None


def pin_seal(content: Content, seal: Record, memory: Record) -> None:
    link(
        content._connection,
        src=seal.id,
        type="seals",
        dst=memory.id,
        actor=seal.created_by,
        pin=True,
    )


def seal_pins(content: Content, memory: int) -> list[tuple[int, bytes]]:
    return [
        (r[0], r[1])
        for r in content._connection.execute(
            f"SELECT id,dst_hash FROM ({LIVE}) AS pins WHERE dst=%s ORDER BY id",
            (memory,),
        )
    ]


def author_vendor(content: Content, memory: Record) -> str | None:
    row = content._connection.execute(
        """SELECT payload->>'vendor' FROM core.event
          WHERE record=%s AND event='memory.author' AND payload->>'hash'=%s
          ORDER BY id DESC LIMIT 1""",
        (memory.id, memory.hash.hex()),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def candidates(conn: Connection[Any]) -> list[dict[str, Any]]:
    """The oldest unreviewed working notes first. Stale seals permit review."""
    rows = conn.execute(
        f"""SELECT r.id,encode(r.hash,'hex') FROM core.record r
           LEFT JOIN core.attention a ON a.record=r.id
           WHERE r.type='memory' AND NOT r.version AND r.retired_at IS NULL
           AND NOT EXISTS (SELECT FROM ({LIVE}) pins WHERE pins.dst=r.id AND pins.dst_hash=r.hash)
           ORDER BY a.dreamt_at ASC NULLS FIRST,r.id LIMIT 10"""
    )
    return [{"id": row[0], "expect": row[1]} for row in rows]


def locked_working(conn: Connection[Any], hashes: dict[int, str]) -> list[int]:
    # A fresh statement after row locking sees any seal that committed while waiting.
    ids = [
        row[0]
        for row in conn.execute(
            """SELECT id FROM core.record WHERE type='memory' AND NOT version
               AND retired_at IS NULL AND id=ANY(%s) ORDER BY id FOR UPDATE""",
            (sorted(hashes),),
        )
    ]
    sealed = {
        r[0]
        for r in conn.execute(
            f"""SELECT m.id FROM core.record m JOIN ({LIVE}) p ON p.dst=m.id
                WHERE m.id=ANY(%s) AND p.dst_hash=m.hash""",
            (ids,),
        )
    }
    return [key for key in ids if key not in sealed]


def stamp_reviewed(conn: Connection[Any], key: int) -> None:
    conn.execute(
        """INSERT INTO core.attention(record,dreamt_at) VALUES (%s,now())
                   ON CONFLICT(record) DO UPDATE SET dreamt_at=EXCLUDED.dreamt_at""",
        (key,),
    )


def current_summary(content: Content, row: Record) -> str | None:
    result = content._connection.execute(
        "SELECT text FROM core.summary WHERE record=%s AND of_hash=%s AND kind='short'",
        (row.id, row.hash),
    ).fetchone()
    return str(result[0]) if result else None


def clear_short(conn: Connection[Any], limit: int) -> None:
    conn.execute(
        """WITH short AS (
            SELECT w.record,w.artifact FROM core.work w JOIN core.record r ON r.id=w.record
            WHERE w.state='pending' AND w.artifact IN ('summary','summary_vector')
              AND r.type IN ('memory','todo') AND coalesce(octet_length(r.text),0)<=2048
            LIMIT %s FOR UPDATE OF w SKIP LOCKED
        ) DELETE FROM core.work w USING short s WHERE w.record=s.record AND w.artifact=s.artifact""",
        (limit,),
    )


def due_work(conn: Connection[Any], artifacts: tuple[str, ...], limit: int) -> int:
    probe = conn.execute(
        """SELECT 1 FROM core.work w WHERE artifact=ANY(%s) AND
               ((state='pending' AND due_at<=statement_timestamp() AND
                   (artifact='vector' OR NOT EXISTS (
                     SELECT FROM core.record r WHERE r.id=w.record
                       AND r.type IN ('memory','todo') AND coalesce(octet_length(r.text),0)<=2048
                   ))) OR
                (state='claimed' AND core.lease_dead(claimed_by,lease_until))) LIMIT %s""",
        (list(artifacts), limit),
    ).fetchall()
    return len(probe)
