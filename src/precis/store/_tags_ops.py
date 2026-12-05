"""Tag CRUD against the v2 unified ``tags`` + ``ref_tags`` /
``chunk_tags`` model. Mixin on :class:`precis.store.Store`.

v1 stored tags in three separate tables (``ref_closed_tags`` /
``ref_flags`` / ``ref_open_tags``); v2 collapsed them into one
canonical table ``tags(tag_id, namespace, value)`` plus the two
join tables ``ref_tags(ref_id, tag_id, set_by, created_at)`` and
``chunk_tags(chunk_id, tag_id, set_by, created_at)``.

**Namespace convention** for the v2 ``tags`` table:

- v1 ``Tag(namespace='closed', prefix='STATUS', value='done')``
  → v2 ``tags(namespace='STATUS', value='done')``  — the closed
    prefix becomes the v2 namespace, lifted straight onto the
    column. Closed-prefix vocabulary uniqueness is enforced
    upstream by ``Tag.parse_strict``.
- v1 ``Tag(namespace='flag',   value='pinned')``
  → v2 ``tags(namespace='FLAG', value='pinned')``  — sentinel
    uppercase namespace so the dispatch round-trips cleanly.
- v1 ``Tag(namespace='open',   value='topic-x')``
  → v2 ``tags(namespace='OPEN', value='topic-x')`` — same idea.

Round-trip rules (used by :meth:`tags_for` to rebuild v1 ``Tag``
dataclasses from v2 rows):

- ``'FLAG'``           → ``Tag.flag(value)``
- ``'OPEN'``           → ``Tag.open(value)``
- everything else      → ``Tag.closed(namespace, value)``

**Upsert pattern** for the ``tags`` table:

``INSERT ... ON CONFLICT (namespace, value) DO UPDATE SET
namespace = EXCLUDED.namespace RETURNING tag_id`` — the
``DO UPDATE`` (even with a no-op SET) makes RETURNING fire on both
insert and conflict paths. The simpler ``DO NOTHING RETURNING``
returns no row on conflict and needs a fragile fallback SELECT
that hides races between INSERT and SELECT. Loud-and-fixable:
any unexpected ``None`` from RETURNING is a programmer / schema
error and propagates as an assertion.

Mixin assumes the concrete Store provides ``self.pool``.
"""

from __future__ import annotations

import threading
import time
import weakref
from datetime import UTC, datetime
from typing import Any

from psycopg import Connection, pq
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from precis.jobrows import transition as jobrow_transition
from precis.store._chunks_ops import _vec_param
from precis.store._mappers import _lookup_chunk_id, _upsert_tag
from precis.store._secret_scope import SECRET_PREFIX, secret_fence, secret_fence_for
from precis.store.types import ActorSlug, Tag
from precis.utils import job_footprint


def _tag_to_namespace_value(tag: Tag) -> tuple[str, str]:
    """Project a v1 ``Tag`` dataclass to the v2 ``(namespace, value)`` pair.

    Closed-prefix tags lift their prefix to the namespace column;
    flag and open tags get the ``'FLAG'`` / ``'OPEN'`` sentinels so
    the back-mapping in :func:`_row_to_tag` round-trips.
    """
    if tag.namespace == "closed":
        assert tag.prefix is not None
        return (tag.prefix, tag.value)
    if tag.namespace == "flag":
        return ("FLAG", tag.value)
    return ("OPEN", tag.value)


def _row_to_tag(namespace: str, value: str) -> Tag:
    """Inverse of :func:`_tag_to_namespace_value`. Used by
    :meth:`TagsMixin.tags_for` and tag-bearing read paths to rebuild
    the v1 ``Tag`` dataclass from a v2 ``tags`` row."""
    if namespace == "FLAG":
        return Tag.flag(value)
    if namespace == "OPEN":
        return Tag.open(value)
    return Tag.closed(namespace, value)


def escape_like(text: str) -> str:
    """Escape ``\\ % _`` in ``text`` so it's safe to embed in an ILIKE
    pattern (wrapped in caller-supplied ``%`` wildcards) without a
    user-supplied ``%``/``_`` acting like a pattern metacharacter.
    Shared by :meth:`TagsMixin.search_tags_lexical` and the ``tags`` /
    ``smartdraft`` web routes' own ILIKE filters — the store owns the
    escaping so callers never hand-roll it.
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _resolve_chunk_id(conn: Connection, ref_id: int, ord_: int) -> int:
    """Look up ``chunks.chunk_id`` for the ``(ref_id, ord)`` pair.

    Used by tag operations that take a v1-style ``pos`` (which is
    the chunk's ord under v2) and need the v2 ``chunk_id`` FK target
    for the join-table insert.

    Raises ``ValueError`` when no matching chunk exists. Callers
    that want to silently no-op a tag op against a missing chunk
    should test for the chunk's existence first; this helper
    refuses to make up a chunk_id.
    """
    chunk_id = _lookup_chunk_id(conn, ref_id, ord_)
    if chunk_id is None:
        raise ValueError(
            f"no chunk at (ref_id={ref_id}, ord={ord_}) — "
            "can't attach a tag to a chunk that doesn't exist"
        )
    return chunk_id


# ── read-path caches (gr575088 db-thrash) ─────────────────────────────
#
#: The filter axis registry caches the global namespace vocabulary only.
#: Usage queries need current attachment visibility, including tag changes
#: committed by another process, so their results never enter this cache.
_TAG_CACHE_TTL_S = 120.0


class _TagDbCache:
    """One database's tag-cache state (keyed per :func:`_db_cache`)."""

    __slots__ = ("dirty", "gen", "ns")

    def __init__(self) -> None:
        #: Bumped by every invalidation — and again when a tracked writer
        #: transaction ends — so a fill publishes only at the generation
        #: it started under; a stale read in flight across a bust or a
        #: commit boundary can't repopulate the entries it just missed.
        self.gen = 0
        self.ns: tuple[float, frozenset[str]] | None = None
        #: Connections whose tag writes are inside an open transaction.
        #: WeakSet: a connection dropped mid-transaction rolls back with
        #: the GC, so it must not pin the caches bypassed forever.
        self.dirty: weakref.WeakSet[Connection] = weakref.WeakSet()


_tag_cache_lock = threading.Lock()

#: ``(dbname, host, port)`` → cache state. Keyed by database rather than
#: one module global: Stores on different databases can't share a
#: roster, and Stores sharing one database share the cache a write
#: through either of them busts.
_tag_caches: dict[tuple[str, str, str], _TagDbCache] = {}


def _db_cache(conn: Connection) -> _TagDbCache | None:
    """The cache state for ``conn``'s database; ``None`` when the
    connection won't say which database it's on (caching bypassed)."""
    try:
        info = conn.info
        key = (info.dbname or "", info.host or "", str(info.port or ""))
    except Exception:
        return None
    with _tag_cache_lock:
        state = _tag_caches.get(key)
        if state is None:
            state = _tag_caches[key] = _TagDbCache()
    return state


def _txn_open(conn: Connection) -> bool:
    """True while ``conn`` still has an open transaction — commit,
    rollback and close all end it. An uninspectable connection counts
    as ended."""
    try:
        if conn.closed:
            return False
        return conn.info.transaction_status not in (
            pq.TransactionStatus.IDLE,
            pq.TransactionStatus.UNKNOWN,
        )
    except Exception:
        return False


def _prune_dirty(state: _TagDbCache) -> None:
    """Drop tracked connections whose transaction ended, and bump ``gen``
    when any did — a fill that straddled the commit must not publish its
    pre-commit snapshot. Caller holds :data:`_tag_cache_lock`."""
    ended = [c for c in state.dirty if not _txn_open(c)]
    for c in ended:
        state.dirty.discard(c)
    if ended:
        state.gen += 1


def _bust_tag_caches(conn: Connection) -> None:
    """Invalidate the tag caches of ``conn``'s database after a tag write.

    Called by every store-layer write to ``tags`` / ``ref_tags`` /
    ``chunk_tags``, on the connection the write ran through. Entries
    clear at once and ``gen`` bumps, so a fill that started before the
    write can't republish its stale snapshot over the bust.

    When the write's transaction is still open (``conn=`` callers,
    ``Store.tx``/``Store.atomic`` scopes, mid-transaction helpers like
    ``_upsert_tag``), the connection is tracked in ``state.dirty`` until
    it ends: publishing in that window could pin a snapshot that
    predates the pending commit — or, filled on the writing connection
    itself, carry rows a rollback would erase. While any tracked
    connection is open the caches stay empty but fills still run, so
    callers always read fresh; the end-of-transaction prune bumps
    ``gen`` again to invalidate fills that straddled it. A write that
    already committed (the self-checkout paths below) just clears.
    """
    state = _db_cache(conn)
    with _tag_cache_lock:
        if state is None:
            # Can't name the database: clear everything — over-
            # invalidation is always safe.
            for s in _tag_caches.values():
                s.gen += 1
                s.ns = None
            return
        state.gen += 1
        state.ns = None
        if _txn_open(conn):
            state.dirty.add(conn)


def reset_tag_caches() -> None:
    """Drop every cached tag payload. Test isolation only: the per-test
    TRUNCATE deletes rows no write path invalidates, so the ``store``
    fixture resets this like the settings / secrets / money caches."""
    with _tag_cache_lock:
        _tag_caches.clear()


def _tag_namespaces_cached(conn: Connection) -> frozenset[str]:
    """``SELECT DISTINCT namespace FROM tags`` behind the TTL cache."""
    state = _db_cache(conn)
    now = time.monotonic()
    gen = 0
    if state is not None:
        with _tag_cache_lock:
            _prune_dirty(state)
            hit = state.ns
            if hit is not None and now - hit[0] < _TAG_CACHE_TTL_S:
                return hit[1]
            gen = state.gen
    rows = conn.execute("SELECT DISTINCT namespace FROM tags").fetchall()
    fresh = frozenset(str(r[0]) for r in rows)
    if state is not None:
        with _tag_cache_lock:
            _prune_dirty(state)
            if gen == state.gen and not state.dirty:
                state.ns = (now, fresh)
    return fresh


def _tag_usage_roster(
    conn: Connection, *, needle: str = ""
) -> list[tuple[str, str, int]]:
    """Count visible ref and chunk attachments for matching tag values."""
    ref_scope = secret_fence_for("rt.ref_id", path="tag_usage")
    chunk_scope = secret_fence_for("c.ref_id", path="tag_usage")
    rows = conn.execute(
        "WITH matching_tags AS ("
        "  SELECT tag_id, namespace, value FROM tags "
        "  WHERE strpos(lower(namespace || ':' || value), %s) > 0"
        "), attachments AS ("
        "  SELECT rt.tag_id FROM matching_tags mt "
        "  JOIN ref_tags rt USING (tag_id) WHERE " + ref_scope + "  UNION ALL "
        "  SELECT ct.tag_id FROM matching_tags mt "
        "  JOIN chunk_tags ct USING (tag_id) "
        "  JOIN chunks c ON c.chunk_id = ct.chunk_id WHERE "
        + chunk_scope
        + ") SELECT mt.namespace, mt.value, count(*) "
        "FROM attachments a JOIN matching_tags mt USING (tag_id) "
        "GROUP BY mt.namespace, mt.value "
        "ORDER BY count(*) DESC, mt.namespace, mt.value",
        (needle,),
    ).fetchall()
    return [(str(r[0]), str(r[1]), int(r[2])) for r in rows]


#: ``STATUS:`` values that end a job's run (mirrors
#: ``workers.executors._common.TERMINAL``; the store can't import workers).
_JOB_TERMINAL = frozenset({"succeeded", "failed", "cancelled", "timed-out"})


def _stamp_job_completion(conn: Connection, ref_id: int) -> None:
    """Stamp ``meta.finished_at`` / ``wall_s`` / ``node`` on a job ref.

    Runs inside :meth:`TagsMixin.add_tag` whenever a terminal ``STATUS:``
    lands on a ``kind='job'`` ref, so every completion path (executor
    success/fail/cancel, the tag verb, the sweeper, the quest loop's reaps)
    stamps without each remembering to. ``wall_s`` is ``finished_at -
    meta.started_at`` (first claim), ``0.0`` for a job that never ran;
    ``node`` is the pinned ``params.target_node`` else the claiming host
    (``meta.lease_host``), else null. A re-terminalised job is re-stamped.
    The compute-dir reaper keys on ``finished_at`` (gr496403).

    ``meta.footprint`` (gr595536) mirrors the same ``wall_s`` and adds the
    per-run measurements the footprint-admission table derives from —
    ``ru_maxrss_mb``/``cpu_s`` out of :mod:`precis.utils.job_footprint`'s
    execution-scoped registry (the job's dispatch thread plus the
    children it reaped, never a worker-wide delta). They stay ``null``
    for a job this process never claimed (a swept orphan from a dead
    worker, a queued row cancelled before it ran) or never bound (a
    detached lane); on a re-terminalisation a previously measured field
    is kept rather than overwritten with ``null``.
    """
    row = conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'job'", (ref_id,)
    ).fetchone()
    if row is None:
        return
    meta = row[0] or {}
    now = datetime.now(UTC)
    wall_s = 0.0
    started = meta.get("started_at")
    if started:
        try:
            began = datetime.fromisoformat(str(started))
            wall_s = max(0.0, (now - began).total_seconds())
        except (ValueError, TypeError):
            wall_s = 0.0
    params = meta.get("params") or {}
    node = params.get("target_node") or meta.get("lease_host") or None
    measured = job_footprint.take(ref_id)
    previous = meta.get("footprint")
    if not isinstance(previous, dict):
        previous = {}
    footprint = {
        "ru_maxrss_mb": measured["ru_maxrss_mb"]
        if measured["ru_maxrss_mb"] is not None
        else previous.get("ru_maxrss_mb"),
        "wall_s": round(wall_s, 1),
        "cpu_s": measured["cpu_s"]
        if measured["cpu_s"] is not None
        else previous.get("cpu_s"),
    }
    jobrow_transition.stamp_completion(
        conn,
        (
            Jsonb(
                {
                    "finished_at": now.isoformat(),
                    "wall_s": round(wall_s, 3),
                    "node": node,
                    "footprint": footprint,
                }
            ),
            ref_id,
        ),
    )


class TagsMixin:
    """v2 tag CRUD against the unified tags + ref_tags / chunk_tags model."""

    pool: ConnectionPool

    def add_tag(
        self,
        ref_id: int,
        tag: Tag,
        *,
        pos: int | None = None,
        set_by: ActorSlug = "agent",
        replace_prefix: bool = False,
        expires_at: datetime | None = None,
        system_owned_only: bool = False,
        conn: Connection | None = None,
    ) -> None:
        """Add a tag to a ref (``pos=None``) or to a chunk (``pos=ord``).

        ``system_owned_only=True`` (ref-level) makes the upsert refuse to
        take over a row another actor set: the conflict update applies
        only while the existing row is ``set_by='system'``. A detector
        maintaining its own flag uses it so a concurrent ``tag()`` write
        cannot be claimed between an ownership read and this upsert.

        When ``replace_prefix=True`` and the tag is closed-prefix-shaped
        (namespace != FLAG/OPEN), every existing tag in the same
        namespace on the same target is removed first. Maintains the
        v1 invariant that a closed prefix has at most one value per
        target (e.g. exactly one ``STATUS:...`` on a memory).

        ``expires_at`` (ref-level only — migration 0010) sets an optional
        TTL on the tag row. ``None`` means no expiry (the prior default).
        Query-time filter (``WHERE expires_at IS NULL OR expires_at >
        now()``) excludes expired tags from search; the row stays for
        audit + revival. **Re-tagging refreshes the expiry** by
        ``ON CONFLICT DO UPDATE`` — so an agent calling ``tag(...,
        ttl_days=30)`` on a memory that already has the tag bumps the
        TTL back to 30 days from now. (Without UPDATE the existing row
        would lock the original expiry in place.) Setting
        ``expires_at=None`` on an existing row clears any prior TTL.

        Chunk-level expiry is not supported in v1; pass ``pos=None`` for
        any TTL'd tag. The schema column lives only on ``ref_tags`` for
        now; promote when a chunk-level use case appears.

        The write principal (td575705 G1, migration 0287) lands on the
        ref-level row as ``ref_tags.principal`` — ``set_by`` is an FK to
        the closed ``actors`` table and cannot carry ``slice:``/``user:``
        /``worker:`` strings. Server-set, never caller-supplied. Tag
        removal deletes the row — there is no tombstone to attribute.
        """
        from precis import principal

        namespace, value = _tag_to_namespace_value(tag)
        write_principal = principal.current()

        def _do(c: Connection) -> None:
            if pos is None:
                # Serialize visibility changes with cache replacement and refresh.
                if namespace == "OPEN" and value.startswith(SECRET_PREFIX):
                    c.execute(
                        "SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE", (ref_id,)
                    )
                if replace_prefix and namespace == "STATUS":
                    # Conditional todo transitions take this same lock before
                    # checking STATUS. Take it before DELETE starts its snapshot.
                    c.execute(
                        "SELECT 1 FROM refs WHERE ref_id = %s AND kind = 'todo' "
                        "FOR NO KEY UPDATE",
                        (ref_id,),
                    )
                if replace_prefix and namespace not in ("FLAG", "OPEN"):
                    c.execute(
                        "DELETE FROM ref_tags rt "
                        "USING tags t "
                        "WHERE rt.tag_id = t.tag_id "
                        "  AND rt.ref_id = %s "
                        "  AND t.namespace = %s",
                        (ref_id, namespace),
                    )
                tag_id = _upsert_tag(c, namespace, value)
                c.execute(
                    "INSERT INTO ref_tags "
                    "(ref_id, tag_id, set_by, expires_at, principal) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (ref_id, tag_id) DO UPDATE "
                    "SET set_by = EXCLUDED.set_by, "
                    "    expires_at = EXCLUDED.expires_at, "
                    "    principal = EXCLUDED.principal"
                    + (
                        " WHERE ref_tags.set_by = 'system'" if system_owned_only else ""
                    ),
                    (ref_id, tag_id, set_by, expires_at, write_principal),
                )
                if namespace == "STATUS" and value in _JOB_TERMINAL:
                    _stamp_job_completion(c, ref_id)
                return

            # Chunk-level tag.
            if expires_at is not None:
                raise ValueError(
                    "expires_at is supported only on ref-level tags (pos=None)"
                )
            chunk_id = _resolve_chunk_id(c, ref_id, pos)
            if replace_prefix and namespace not in ("FLAG", "OPEN"):
                c.execute(
                    "DELETE FROM chunk_tags ct "
                    "USING tags t "
                    "WHERE ct.tag_id = t.tag_id "
                    "  AND ct.chunk_id = %s "
                    "  AND t.namespace = %s",
                    (chunk_id, namespace),
                )
            tag_id = _upsert_tag(c, namespace, value)
            c.execute(
                "INSERT INTO chunk_tags (chunk_id, tag_id, set_by) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (chunk_id, tag_id) DO NOTHING",
                (chunk_id, tag_id, set_by),
            )

        if conn is not None:
            _do(conn)
            _bust_tag_caches(conn)
        else:
            with self.pool.connection() as c:
                _do(c)
            _bust_tag_caches(c)

    def remove_tag(
        self,
        ref_id: int,
        tag: Tag,
        *,
        pos: int | None = None,
        system_owned_only: bool = False,
        conn: Connection | None = None,
    ) -> bool:
        """Remove a tag from a ref / chunk. Idempotent (no-op on miss).

        ``system_owned_only=True`` (ref-level) deletes the row only while
        it is ``set_by='system'`` — the ownership check lives in the
        DELETE itself, so a hand-set flag survives a racing audit.

        Returns ``True`` when a row was actually deleted, ``False`` on a
        no-op (the tag wasn't present) — lets a caller like ``tag()``
        report "no such tag" instead of a blanket success on a removal
        that changed nothing (gr192827 item 10c).
        """
        namespace, value = _tag_to_namespace_value(tag)

        def _do(c: Connection) -> bool:
            if pos is None:
                cur = c.execute(
                    "DELETE FROM ref_tags rt "
                    "USING tags t "
                    "WHERE rt.tag_id = t.tag_id "
                    "  AND rt.ref_id = %s "
                    "  AND t.namespace = %s "
                    "  AND t.value = %s"
                    + ("  AND rt.set_by = 'system'" if system_owned_only else ""),
                    (ref_id, namespace, value),
                )
                return cur.rowcount > 0
            chunk_id = _resolve_chunk_id(c, ref_id, pos)
            cur = c.execute(
                "DELETE FROM chunk_tags ct "
                "USING tags t "
                "WHERE ct.tag_id = t.tag_id "
                "  AND ct.chunk_id = %s "
                "  AND t.namespace = %s "
                "  AND t.value = %s",
                (chunk_id, namespace, value),
            )
            return cur.rowcount > 0

        if conn is not None:
            deleted = _do(conn)
            bust_conn = conn
        else:
            with self.pool.connection() as c:
                deleted = _do(c)
            bust_conn = c
        if deleted:
            _bust_tag_caches(bust_conn)
        return deleted

    def tags_for(
        self,
        ref_id: int,
        *,
        pos: int | None = None,
        conn: Connection | None = None,
    ) -> list[Tag]:
        """Return every tag on a ref (``pos=None``) or chunk (``pos=ord``).

        Returns a flat ``list[Tag]`` with namespace round-tripped via
        :func:`_row_to_tag` — remember ``Tag.namespace`` is the tag kind
        (``closed``/``flag``/``open``), not the axis: check
        ``t.prefix == 'STATUS'``, not ``t.namespace == 'STATUS'``
        (gr513890). Order is insertion order on the join
        table (``created_at ASC, tag_id ASC``) so repeated calls
        return tags in a stable shape suitable for diffing.

        ``conn`` lets the read join an outer transaction — e.g. the job
        delete guard, which must see tag state as of the row lock it
        already holds (gr496191).
        """

        def _do(c: Connection) -> list[Tag]:
            if pos is None:
                rows = c.execute(
                    "SELECT t.namespace, t.value "
                    "FROM ref_tags rt "
                    "JOIN tags t ON t.tag_id = rt.tag_id "
                    "WHERE rt.ref_id = %s "
                    "ORDER BY rt.created_at ASC, t.tag_id ASC",
                    (ref_id,),
                ).fetchall()
            else:
                chunk_id = _resolve_chunk_id(c, ref_id, pos)
                rows = c.execute(
                    "SELECT t.namespace, t.value "
                    "FROM chunk_tags ct "
                    "JOIN tags t ON t.tag_id = ct.tag_id "
                    "WHERE ct.chunk_id = %s "
                    "ORDER BY ct.created_at ASC, t.tag_id ASC",
                    (chunk_id,),
                ).fetchall()
            return [_row_to_tag(str(r[0]), str(r[1])) for r in rows]

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def has_tag(self, ref_id: int, namespace: str, value: str) -> bool:
        """Fast ref-level ``(namespace, value)`` presence probe.

        Replaces v1 ``has_flag``: every flag check now passes the
        ``'FLAG'`` sentinel namespace explicitly. Closed-prefix
        probes pass their prefix directly (e.g. ``has_tag(ref_id,
        'STATUS', 'done')``); open tag probes use ``'OPEN'``.

        Expired tags (``expires_at <= now()`` per migration 0010) do
        not count as present. The row stays in the table for audit;
        ``has_tag`` is the runtime probe that mirrors what the agent
        actually "sees."
        """
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM ref_tags rt "
                "JOIN tags t ON t.tag_id = rt.tag_id "
                "WHERE rt.ref_id = %s "
                "  AND t.namespace = %s "
                "  AND t.value = %s "
                "  AND (rt.expires_at IS NULL OR rt.expires_at > now()) "
                "LIMIT 1",
                (ref_id, namespace, value),
            ).fetchone()
        return row is not None

    def is_multi_article(self, ref_id: int) -> bool:
        """True when the paper ref carries the open ``multi-article`` tag.

        One stored body holds several articles (gr463414; ruled 2026-10-11:
        tagged, never split or trimmed). Mint-time guards use it to warn
        that a cited chunk may belong to the neighbouring article.
        """
        return self.has_tag(ref_id, "OPEN", "multi-article")

    def ref_tag_values(
        self,
        ref_ids: list[int],
        namespace: str,
        values: list[str],
    ) -> dict[int, set[str]]:
        """Batched ``(namespace, value)`` presence over many refs.

        One query for a whole page of rows — the N+1 avoidance for a
        list view that renders per-ref flag chips (e.g. the
        ``read-later`` / ``must-read`` / ``skim`` toggles). Returns
        ``{ref_id: {value, …}}`` containing only the refs that carry at
        least one of ``values`` under ``namespace``; a ref with none is
        simply absent from the map. Expired tags are excluded, matching
        :meth:`has_tag`.
        """
        if not ref_ids or not values:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT rt.ref_id, t.value "
                "FROM ref_tags rt "
                "JOIN tags t ON t.tag_id = rt.tag_id "
                "WHERE rt.ref_id = ANY(%s) "
                "  AND t.namespace = %s "
                "  AND t.value = ANY(%s) "
                "  AND (rt.expires_at IS NULL OR rt.expires_at > now())",
                (list(ref_ids), namespace, list(values)),
            ).fetchall()
        out: dict[int, set[str]] = {}
        for ref_id, value in rows:
            out.setdefault(int(ref_id), set()).add(str(value))
        return out

    def suggest_tags(self, q: str, *, limit: int = 10) -> list[tuple[str, str, int]]:
        """Substring tag suggestions for the ``/items`` filter autocomplete.

        Matches ``namespace:value`` (case-insensitive substring), most-used
        first. Returns ``(namespace, value, usage_count)``. Empty query
        returns nothing (the client only calls once the box has text).
        """
        q = (q or "").strip()
        if not q:
            return []
        needle = q.lower()
        with self.pool.connection() as conn:
            return _tag_usage_roster(conn, needle=needle)[:limit]

    def tag_namespaces(self) -> frozenset[str]:
        """Every ``tags.namespace`` in the table — the data-carried axes.

        The read filter's in-use registry (gr504808): machine-stamped
        axes like ``MATERIAL`` outnumber the ``_CLOSED_VOCAB`` registry
        ~3:1, and ``search(tags=[...])`` accepts any axis the data
        actually carries. Cached per process for ``_TAG_CACHE_TTL_S``
        (gr575088) — tag writes bust it.
        """
        with self.pool.connection() as conn:
            return _tag_namespaces_cached(conn)

    def ref_tags_bulk(self, ref_ids: list[int]) -> dict[int, list[tuple[str, str]]]:
        """All ref-level tags for many refs in one query — the N+1 avoidance
        for a list view that renders per-row tag chips.

        Returns ``{ref_id: [(namespace, value), …]}`` in insertion order,
        containing only refs that carry at least one live tag. Expired tags
        are excluded, matching :meth:`has_tag` / :meth:`ref_tag_values`.
        """
        if not ref_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT rt.ref_id, t.namespace, t.value "
                "FROM ref_tags rt "
                "JOIN tags t ON t.tag_id = rt.tag_id "
                "WHERE rt.ref_id = ANY(%s) "
                "  AND (rt.expires_at IS NULL OR rt.expires_at > now()) "
                "ORDER BY rt.ref_id, rt.created_at ASC, t.tag_id ASC",
                (list(ref_ids),),
            ).fetchall()
        out: dict[int, list[tuple[str, str]]] = {}
        for ref_id, ns, val in rows:
            out.setdefault(int(ref_id), []).append((str(ns), str(val)))
        return out

    def chunk_tag_counts(self, chunk_ids: list[int]) -> list[tuple[str, str, int]]:
        """``[(namespace, value, chunk_count)]`` over a chunk batch,
        most-frequent first.

        The chunk-granular counterpart of :meth:`ref_tags_bulk` for
        aggregate surfaces — the toc meta line's tag union (WU6). One
        grouped query over ``chunk_tags``+``tags`` for the whole range,
        no per-row reads. ``COUNT(*)`` per tag equals the number of
        in-range chunks carrying it (``chunk_tags`` is keyed
        ``(chunk_id, tag_id)``). ``chunk_tags`` has no expiry column,
        so nothing is filtered.
        """
        if not chunk_ids:
            return []
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT t.namespace, t.value, COUNT(*)::int "
                "FROM chunk_tags ct "
                "JOIN tags t ON t.tag_id = ct.tag_id "
                "WHERE ct.chunk_id = ANY(%s) "
                "GROUP BY t.namespace, t.value "
                "ORDER BY 3 DESC, t.namespace, t.value",
                (list(chunk_ids),),
            ).fetchall()
        return [(str(ns), str(val), int(n)) for ns, val, n in rows]

    def tags_for_with_expiry(
        self,
        ref_id: int,
    ) -> list[tuple[Tag, datetime | None]]:
        """Return every ref-level tag paired with its ``expires_at``.

        Includes expired tags (so callers can render "this tag
        expired 3d ago"). For the runtime "what tags does this ref
        carry right now" use :meth:`has_tag` or
        :meth:`tags_for`. For the preamble builder's sticky-memory
        rendering with "expires in Nd" / "⚠️ Nd left" markers, use
        this. asa_bot reads it via the precis MCP and renders the
        countdown.

        Ordered by insertion (``created_at ASC``).
        """
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT t.namespace, t.value, rt.expires_at "
                "FROM ref_tags rt "
                "JOIN tags t ON t.tag_id = rt.tag_id "
                "WHERE rt.ref_id = %s "
                "ORDER BY rt.created_at ASC, t.tag_id ASC",
                (ref_id,),
            ).fetchall()
        return [(_row_to_tag(str(r[0]), str(r[1])), r[2]) for r in rows]

    # ── discovery surface (kind='tag') ──────────────────────────────
    #
    # These methods back the tag-discovery handler and the
    # tag_embeddings worker. Read-only against the live tag corpus —
    # never mutate tags here; tag writes still flow through
    # :meth:`add_tag` / :meth:`remove_tag` above.

    def list_all_tags(
        self,
        *,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> list[tuple[str, str, int]]:
        """Return tags ordered by usage count desc for the discovery view.

        Yields ``(namespace, value, usage_count)`` rows. When ``kind``
        is set, only counts tags attached to refs of that kind (joins
        through ``ref_tags`` and ``refs``). Otherwise counts every
        attachment across the whole corpus (ref + chunk attachments
        unioned, deduped per (tag, ref/chunk)).

        Pagination via ``page`` / ``page_size`` — the canonical
        verb-surface shape; ``page=1`` is the first page.
        """
        if page < 1:
            page = 1
        offset = (page - 1) * page_size
        if kind is None:
            with self.pool.connection() as conn:
                return _tag_usage_roster(conn)[offset : offset + page_size]
        scope = secret_fence("r", path="tag_list")
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT t.namespace, t.value, COUNT(*) AS usage_count "
                "FROM tags t "
                "JOIN ref_tags rt ON rt.tag_id = t.tag_id "
                "JOIN refs r ON r.ref_id = rt.ref_id "
                f"WHERE r.kind = %s AND r.retired_at IS NULL AND {scope} "
                "GROUP BY t.namespace, t.value "
                "ORDER BY usage_count DESC, t.namespace ASC, t.value ASC "
                "LIMIT %s OFFSET %s",
                (kind, page_size, offset),
            ).fetchall()
        return [(str(r[0]), str(r[1]), int(r[2])) for r in rows]

    def tag_metadata(
        self,
        *,
        namespace: str,
        value: str,
    ) -> dict[str, Any] | None:
        """Return metadata for the ``(namespace, value)`` tag.

        Output shape::

            {"count": int,         # cumulative incl. soft-deleted refs
             "live_count": int,    # only attachments to live refs
             "first_seen": datetime,
             "last_seen": datetime,
             "sample_refs": [(kind, slug, ref_id), ...]}

        ``sample_refs`` is up to five most-recently-attached live
        refs. Returns ``None`` when the tag has no row in ``tags``
        (never used). When the row exists but has no attachments
        (orphan row left after every ref untagged), returns count 0
        with the tag-row created_at timestamp for first/last and an
        empty sample list.

        ``count`` vs ``live_count``: the historical ``count`` includes
        attachments to soft-deleted refs (audit retention). The
        live_count column added per broad-pass finding #11 answers
        "how many live refs carry this tag right now?" — usually the
        more useful number for an agent considering tag fragmentation.
        """
        with self.pool.connection() as conn:
            scope = secret_fence("r", path="tag_metadata")
            tag_row = conn.execute(
                "SELECT tag_id, created_at FROM tags "
                "WHERE namespace = %s AND value = %s",
                (namespace, value),
            ).fetchone()
            if tag_row is None:
                return None
            tag_id = int(tag_row[0])
            tag_created_at = tag_row[1]

            # Aggregate ref-level + chunk-level attachments. We need
            # the total count (for the headline number) and the
            # min/max created_at (for first/last seen). UNION ALL
            # keeps duplicates out of the per-target groups but
            # double-counts a (ref, tag) pair that's also attached to
            # one of the ref's chunks — acceptable for a usage_count
            # hint. Join refs to compute live_count via a FILTER.
            agg = conn.execute(
                "WITH all_attachments AS ( "
                "  SELECT rt.created_at, r.retired_at, "
                f"         {scope} AS visible "
                "    FROM ref_tags rt "
                "    JOIN refs r ON r.ref_id = rt.ref_id "
                "    WHERE rt.tag_id = %s "
                "  UNION ALL "
                "  SELECT ct.created_at, r.retired_at, "
                f"         {scope} AS visible "
                "    FROM chunk_tags ct "
                "    JOIN chunks c ON c.chunk_id = ct.chunk_id "
                "    JOIN refs r ON r.ref_id = c.ref_id "
                "    WHERE ct.tag_id = %s "
                ") "
                "SELECT COUNT(*) FILTER (WHERE visible), "
                "       COUNT(*) FILTER (WHERE visible AND retired_at IS NULL), "
                "       MIN(created_at) FILTER (WHERE visible), "
                "       MAX(created_at) FILTER (WHERE visible), COUNT(*) "
                "FROM all_attachments",
                (tag_id, tag_id),
            ).fetchone()
            assert agg is not None
            count = int(agg[0])
            if count == 0 and agg[4]:
                return None
            live_count = int(agg[1])
            first_seen = agg[2] or tag_created_at
            last_seen = agg[3] or tag_created_at

            # Up to five live refs carrying this tag, most recent
            # attachment first. Joins via ref_tags (chunk-only
            # attachments don't surface as sample refs — chunk
            # selectors are noise here).
            sample_rows = conn.execute(
                "SELECT r.kind, "
                "       (SELECT id_value FROM ref_identifiers "
                "          WHERE ref_id = r.ref_id "
                "            AND id_kind = 'cite_key'"
                "          ORDER BY created_at, id_value LIMIT 1) AS slug, "
                "       r.ref_id "
                "FROM ref_tags rt "
                "JOIN refs r ON r.ref_id = rt.ref_id "
                f"WHERE rt.tag_id = %s AND r.retired_at IS NULL AND {scope} "
                "ORDER BY rt.created_at DESC, r.ref_id DESC "
                "LIMIT 5",
                (tag_id,),
            ).fetchall()
        sample_refs: list[tuple[str, str | None, int]] = [
            (str(r[0]), (None if r[1] is None else str(r[1])), int(r[2]))
            for r in sample_rows
        ]
        return {
            "count": count,
            "live_count": live_count,
            "first_seen": first_seen,
            "last_seen": last_seen,
            "sample_refs": sample_refs,
        }

    def unembedded_tags(
        self,
        *,
        limit: int,
        version: int = 1,
    ) -> list[tuple[str, str]]:
        """Claim query for the ``tag_embeddings`` worker.

        Returns up to ``limit`` ``(namespace, value)`` pairs that
        lack a fresh embedding — either no ``tag_embeddings`` row
        at all, or a row whose ``version`` is below the worker's
        current version constant. Locks the ``tags`` rows
        ``FOR UPDATE SKIP LOCKED`` so concurrent workers don't
        double-process the same tag.

        Caller is responsible for either calling
        :meth:`write_tag_embedding` (which clears the claim by
        upserting at ``version``) inside the same transaction, or
        committing the lock release explicitly. The worker pass
        wraps the loop in one connection and commits per-batch, so
        the lock lifetime tracks the batch.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT t.namespace, t.value "
                "FROM tags t "
                "LEFT JOIN tag_embeddings te "
                "  ON te.namespace = t.namespace "
                " AND te.value = t.value "
                "WHERE te.namespace IS NULL "
                "   OR te.version < %s "
                "ORDER BY t.tag_id "
                "LIMIT %s "
                "FOR UPDATE OF t SKIP LOCKED",
                (version, limit),
            ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def write_tag_embedding(
        self,
        *,
        namespace: str,
        value: str,
        vector: list[float],
        embedder: str,
        version: int,
    ) -> None:
        """Upsert one row into ``tag_embeddings``.

        Bumps ``embedded_at`` on every write so operators can see
        when a tag was last (re)embedded. Idempotent on the
        ``(namespace, value)`` primary key — re-running the worker
        against the same tags is a no-op modulo the timestamp.
        """
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO tag_embeddings "
                "  (namespace, value, vector, version, embedder, embedded_at) "
                "VALUES (%s, %s, %s, %s, %s, NOW()) "
                "ON CONFLICT (namespace, value) DO UPDATE SET "
                "  vector = EXCLUDED.vector, "
                "  version = EXCLUDED.version, "
                "  embedder = EXCLUDED.embedder, "
                "  embedded_at = NOW()",
                (namespace, value, vector, version, embedder),
            )

    def search_tags_semantic(
        self,
        *,
        query_vector: list[float],
        page: int = 1,
        page_size: int = 20,
    ) -> list[tuple[str, str, float]]:
        """Cosine-distance nearest neighbours over ``tag_embeddings``.

        Returns ``[(namespace, value, distance), ...]`` smallest
        distance first. Tags without a vector (worker hasn't run)
        are excluded; the caller should fall back to lexical search
        when this returns empty unexpectedly.
        """
        if page < 1:
            page = 1
        offset = (page - 1) * page_size
        qv = _vec_param(query_vector)
        ref_scope = secret_fence_for("rt.ref_id", path="tag_search")
        chunk_scope = secret_fence_for("c.ref_id", path="tag_search")
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT te.namespace, te.value, "
                "       (vector <=> %s::vector) AS dist "
                "FROM tag_embeddings te JOIN tags t USING (namespace, value) "
                "WHERE vector IS NOT NULL AND ("
                "  EXISTS (SELECT 1 FROM ref_tags rt WHERE rt.tag_id = t.tag_id "
                f"          AND {ref_scope}) "
                "  OR EXISTS (SELECT 1 FROM chunk_tags ct "
                "             JOIN chunks c ON c.chunk_id = ct.chunk_id "
                f"             WHERE ct.tag_id = t.tag_id AND {chunk_scope})) "
                "ORDER BY vector <=> %s::vector ASC "
                "LIMIT %s OFFSET %s",
                (qv, qv, page_size, offset),
            ).fetchall()
        return [(str(r[0]), str(r[1]), float(r[2])) for r in rows]

    def search_tags_lexical(
        self,
        *,
        q: str,
        page: int = 1,
        page_size: int = 20,
    ) -> list[tuple[str, str, int]]:
        """Substring match over tag (namespace, value) pairs.

        Returns ``[(namespace, value, usage_count), ...]`` ordered
        by usage_count desc — so common matches surface above
        long-tail ones. Substring (ILIKE) match against
        ``namespace || ':' || value`` so a caller can hit either
        side with one query (``q='topic'`` matches every
        ``topic:*`` open tag; ``q='cap'`` matches ``co2-capture``).
        Empty / whitespace-only ``q`` returns an empty list.
        """
        if not q or not q.strip():
            return []
        if page < 1:
            page = 1
        offset = (page - 1) * page_size
        needle = q.strip().lower()
        with self.pool.connection() as conn:
            return _tag_usage_roster(conn, needle=needle)[offset : offset + page_size]

    def find_first_meta_for_open_tag(
        self,
        *,
        kind: str,
        tag: str,
    ) -> dict[str, Any] | None:
        """Return ``refs.meta`` for any one live ref of ``kind`` carrying
        the open-tag value ``tag`` (e.g. ``'applicant:siemens-ag'``).

        Used by the patent CQL lift to recover canonical applicant
        spelling from a previously-ingested patent. Limit 1 — we only
        need any matching meta to read the embedded applicant list.
        Returns None when no such ref exists.
        """
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT r.meta "
                "FROM refs r "
                "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
                "JOIN tags t ON t.tag_id = rt.tag_id "
                "WHERE r.kind = %s "
                "  AND t.namespace = 'OPEN' "
                "  AND t.value = %s "
                "  AND r.retired_at IS NULL "
                "  AND " + secret_fence("r", path="mint") + " LIMIT 1",
                (kind, tag),
            ).fetchone()
        return None if row is None else (row[0] or {})


__all__ = ["TagsMixin"]
