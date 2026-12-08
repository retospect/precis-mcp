"""``resource_slots`` CRUD — the factory scheduler's per-host resource map.

Mixin on :class:`precis.store.Store`. Backs slice 6 of
`gr690514` (§5). Migration
``0073_resource_slots.sql`` defines the table: one row per
``(host, resource)`` the host offers, with a materialized ``free`` counter.

6b's only writer is :meth:`sync_host_resource_slots`, called by the
``heartbeat`` reporter with the self-probe's verdict. The atomic
reserve/release helpers slice 6c adds land here too; 6b is upsert + read.

``resource_slot_holds`` (migration ``0119_resource_slot_holds.sql``) is a
TTL lease alongside the bare ``free`` counter, closing the crash-leak gap a
2026-08-10 fleet-wide outage exposed: a holder killed between reserve and
release never refunds. :func:`insert_slot_hold`/:func:`delete_slot_hold`
bracket a reservation's lifetime; :func:`reclaim_expired_slot_holds` (swept
by the heartbeat pass) deletes expired holds and refunds their units.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection

from precis.jobrows.live import queue as jobrow_live


def lock_order[K: (str, tuple[str, str]), V](
    items: Mapping[K, V],
) -> list[tuple[K, V]]:
    """``items`` in the one row-lock order every multi-row writer of
    ``resource_slots`` follows: sorted by resource name (or by
    ``(host, resource)`` for a cross-host write).

    A multi-resource reserve and a heartbeat resync on the same host take
    row locks one statement at a time inside one transaction; in opposite
    orders they deadlock (gr647996). A single sorted order makes every
    wait one-way."""
    return sorted(items.items(), key=lambda kv: kv[0])


@dataclass(frozen=True, slots=True)
class ResourceSlot:
    """One row from ``resource_slots``.

    ``free`` is the live slot count (``capacity - Σ reservations``). Each
    reservation is backed by a TTL ``resource_slot_holds`` row so a crashed
    holder's unit is reclaimed (refunded) rather than leaked forever.
    """

    host: str
    resource: str
    capacity: int
    free: int
    kind: str
    updated_at: datetime


def _row_to_slot(row: tuple[Any, ...]) -> ResourceSlot:
    return ResourceSlot(
        host=str(row[0]),
        resource=str(row[1]),
        capacity=int(row[2]),
        free=int(row[3]),
        kind=str(row[4]),
        updated_at=row[5],
    )


_SLOT_COLS = "host, resource, capacity, free, kind, updated_at"

# UPSERT one capability row. On insert ``free = capacity`` (all free). On
# conflict, adjust ``free`` by the capacity delta so a capacity change
# (e.g. max_parallel 2→4) grows/shrinks the live counter without stomping
# any reservation slice 6c holds; LEAST clamps to satisfy the free<=capacity
# CHECK even if a prior invariant slipped. ``capacity`` and ``free`` seed
# from the same value on insert.
_UPSERT_SLOT = (
    "INSERT INTO resource_slots (host, resource, capacity, free, kind) "
    "VALUES (%s, %s, %s, %s, %s) "
    "ON CONFLICT (host, resource) DO UPDATE SET "
    "  capacity = EXCLUDED.capacity, "
    "  free = LEAST(EXCLUDED.capacity, "
    "               resource_slots.free "
    "                 + (EXCLUDED.capacity - resource_slots.capacity)), "
    "  kind = EXCLUDED.kind, "
    "  updated_at = now()"
)

_DELETE_SLOT = "DELETE FROM resource_slots WHERE host = %s AND resource = %s"

# UPSERT a *soft* gauge row (6d-deferred): unlike the hard capability path,
# ``free`` is the measured headroom set directly (a gauge, not a counter jobs
# decrement), so it must NOT go through the delta-adjust logic above. Clamped
# to satisfy the free<=capacity CHECK.
_UPSERT_GAUGE = (
    "INSERT INTO resource_slots (host, resource, capacity, free, kind) "
    "VALUES (%s, %s, %s, %s, %s) "
    "ON CONFLICT (host, resource) DO UPDATE SET "
    "  capacity = EXCLUDED.capacity, "
    "  free = LEAST(EXCLUDED.capacity, EXCLUDED.free), "
    "  kind = EXCLUDED.kind, "
    "  updated_at = now()"
)

#: Retract a soft gauge (e.g. ``container_agent`` after a host opts out). Scoped
#: to ``kind='soft'`` so it can never delete a same-named hard capability row.
_DELETE_GAUGE = (
    "DELETE FROM resource_slots WHERE host = %s AND resource = %s AND kind = 'soft'"
)


# ── Reserve / release (slice 6c) ──────────────────────────────────────────
#
# Module-level, connection-based so the claim path (which holds a raw
# ``conn``, not a ``Store``) can reserve inside the same transaction as the
# job lock — the conditional decrement IS the lock, no separate row needed.

# Conditional decrement: succeeds only while ``free >= units`` (hard
# discipline — refuse past 0). Zero rows back = shortfall OR the host
# doesn't offer the resource at all (no row) → the job isn't claimable here.
_RESERVE_ONE = (
    "UPDATE resource_slots SET free = free - %s "
    "WHERE host = %s AND resource = %s AND free >= %s "
    "RETURNING host"
)

# Give units back, capped at capacity so a double-release (terminal +
# sweeper both firing) can never inflate free past the real ceiling.
_RELEASE_ONE = (
    "UPDATE resource_slots SET free = LEAST(capacity, free + %s) "
    "WHERE host = %s AND resource = %s"
)


def reserve_resource_slots(
    conn: Connection, host: str, requirements: dict[str, int]
) -> bool:
    """All-or-nothing hard reservation on ``host`` inside ``conn``'s tx.

    Decrements ``free`` for each ``resource: units`` requirement. If any
    can't be satisfied (insufficient free, or the host offers no such
    resource), the ones already taken this call are refunded and ``False``
    is returned — so a multi-resource job never holds a partial
    reservation. ``True`` means every requirement is reserved; the caller
    must record what it reserved (``meta.reserved``) so it can be released.
    """
    taken: list[tuple[str, int]] = []
    for resource, units in lock_order(requirements):
        u = int(units)
        row = conn.execute(_RESERVE_ONE, (u, host, resource, u)).fetchone()
        if row is None:
            for r2, u2 in taken:
                conn.execute(_RELEASE_ONE, (u2, host, r2))
            return False
        taken.append((resource, u))
    return True


def release_resource_slots(
    conn: Connection, host: str, requirements: dict[str, int]
) -> None:
    """Refund a prior reservation on ``host`` (``free += units``, capped)."""
    for resource, units in lock_order(requirements):
        conn.execute(_RELEASE_ONE, (int(units), host, resource))


# ── Crash-safe reclaim (holds ledger, 0118) ───────────────────────────────
#
# Every reservation the local-serving path takes also opens a TTL hold row
# here; the heartbeat pass sweeps expired ones and refunds their units, so a
# holder killed before release() self-heals within one TTL instead of
# leaking `free` forever (2026-08-10 fleet-wide outage).

_INSERT_HOLD = (
    "INSERT INTO resource_slot_holds "
    "(host, resource, units, holder, expires_at, "
    " holder_host, holder_process, holder_boot_id) "
    "VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s), %s, %s, %s) "
    "RETURNING id"
)

_DELETE_HOLD = "DELETE FROM resource_slot_holds WHERE id = %s RETURNING id"

# CTE: delete every expired hold, group its units by (host, resource), and
# refund each group in one UPDATE — capped at capacity, same discipline as
# `_RELEASE_ONE`, so a hold whose refund already happened via a normal
# release (this sweep runs first) can't inflate `free` past the ceiling.
# `resource_slots` may lack the row entirely (deleted/reseeded by the
# capability probe) — the join drops those groups, nothing to refund, but
# the hold is still deleted and still counted. The final SELECT references
# both writable CTEs (via scalar subqueries) so both always execute and the
# returned count is unconditional — independent of whether any refund UPDATE
# actually matched a row.
_RECLAIM_EXPIRED_HOLDS = (
    "WITH expired AS ("
    "  DELETE FROM resource_slot_holds WHERE expires_at < now() "
    "  RETURNING host, resource, units"
    "), grouped AS ("
    "  SELECT host, resource, SUM(units) AS units_sum FROM expired "
    "  GROUP BY host, resource"
    "), refunded AS ("
    "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
    "  FROM grouped g "
    "  WHERE s.host = g.host AND s.resource = g.resource "
    "  RETURNING s.host"
    ") "
    "SELECT (SELECT COUNT(*) FROM expired), (SELECT COUNT(*) FROM refunded)"
)


def insert_slot_hold(
    conn: Connection,
    host: str,
    resource: str,
    units: int,
    holder: str,
    ttl_s: float,
    *,
    holder_identity: tuple[str | None, str | None, str | None] | None = None,
) -> int:
    """Open a TTL hold bracketing a reservation. ``holder`` is a free-text
    identity (``host:pid``) for operator debugging only — reclaim doesn't
    consult it. ``holder_identity`` is the ``(boot_id, process, host)``
    triple from :func:`precis.liveness.worker_identity`: when non-NULL the
    reaper's epoch arm can reclaim this hold the moment the holder's
    generation is provably replaced, instead of waiting out the TTL; NULL
    (CLI / unadvertised worker) keeps TTL-only reclaim. Returns the new
    hold's id."""
    boot_id, process, holder_host = holder_identity or (None, None, None)
    row = conn.execute(
        _INSERT_HOLD,
        (
            host,
            resource,
            int(units),
            holder,
            float(ttl_s),
            holder_host,
            process,
            boot_id,
        ),
    ).fetchone()
    assert row is not None  # INSERT ... RETURNING always yields a row
    return int(row[0])


def delete_slot_hold(conn: Connection, hold_id: int) -> bool:
    """Close a hold on normal release. ``True`` iff a row was deleted — a
    miss means the sweep already reclaimed it (the refund already
    happened), so the caller must NOT refund again."""
    return conn.execute(_DELETE_HOLD, (hold_id,)).fetchone() is not None


#: Push back the expiry of live holds — the admitted-spawn babysitter's
#: heartbeat while its child still runs (gr657245). Holds the sweep already
#: reclaimed have no row to renew; that is not an error.
_RENEW_HOLDS = (
    "UPDATE resource_slot_holds SET expires_at = now() + make_interval(secs => %s) "
    "WHERE id = ANY(%s) RETURNING id"
)


def renew_slot_holds(conn: Connection, hold_ids: list[int], ttl_s: float) -> int:
    """Extend every listed hold's TTL to ``ttl_s`` from now.

    Returns the number of holds still live and renewed — a smaller number
    means the sweep reclaimed some since the caller read them; the refund
    already happened there, nothing is double-counted."""
    ids = [int(h) for h in hold_ids]
    if not ids:
        return 0
    rows = conn.execute(_RENEW_HOLDS, (float(ttl_s), ids)).fetchall()
    return len(rows)


def reclaim_expired_slot_holds(conn: Connection) -> int:
    """Delete every expired hold and refund its units back to
    ``resource_slots.free`` (grouped + capped at capacity in one
    statement). Returns the number of expired holds deleted."""
    row = conn.execute(_RECLAIM_EXPIRED_HOLDS).fetchone()
    return int(row[0]) if row is not None else 0


# Bulk close for ONE process's own holds (the worker shutdown hook,
# gr573250): same delete + grouped capped-refund discipline as
# `_RECLAIM_EXPIRED_HOLDS`, keyed on the holder's identity instead of
# expiry — `holder` is the `host:pid` string every insert path stamps,
# `boot_id` additionally matches the epoch column (covers any row the
# process stamped under its advertised generation; NULL-safe, an
# unadvertised process just matches on `holder` alone).
_DELETE_HOLDS_FOR_HOLDER = (
    "WITH doomed AS ("
    "  DELETE FROM resource_slot_holds "
    "  WHERE holder = %(holder)s OR holder_boot_id = %(boot_id)s "
    "  RETURNING host, resource, units"
    "), grouped AS ("
    "  SELECT host, resource, SUM(units) AS units_sum FROM doomed "
    "  GROUP BY host, resource"
    "), refunded AS ("
    "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
    "  FROM grouped g "
    "  WHERE s.host = g.host AND s.resource = g.resource "
    "  RETURNING s.host"
    ") "
    "SELECT (SELECT COUNT(*) FROM doomed)"
)


def delete_slot_holds_for_holder(
    conn: Connection, holder: str, boot_id: str | None
) -> int:
    """Close every hold one process still owns and refund its units.

    The worker's exit path: holds matched on ``holder`` (``host:pid`` —
    also catches a stale row left by a crashed previous owner of the
    recycled pid, that owner being provably dead) or on ``boot_id``
    (``None`` for an unadvertised process). The refund follows the
    sweep's capped-at-capacity discipline, so a normal ``release``
    landing afterwards misses the deleted row and correctly skips its
    own refund — never a double count. Returns holds closed."""
    row = conn.execute(
        _DELETE_HOLDS_FOR_HOLDER, {"holder": holder, "boot_id": boot_id}
    ).fetchone()
    return int(row[0]) if row is not None else 0


# ── Job-owned holds (gr762788) ────────────────────────────────────────────
#
# A detached launch made on a job's behalf (``admission.spawn(job_id=…)``)
# stamps ``holder = 'job:<job_id>'``, then ``'job:<job_id>:<pgid>:<ttl_s>'``
# once the child exists (``':<pgid>'`` alone before gr763200). The
# worker-exit hook matches ``host:pid`` and the hold's NULL identity
# columns, so it can never refund these; the job's poll path, the
# settled-job sweep and the host-local gone-child pass below own them.

#: One job's holds: the bare launch-time holder or any ``:<pgid>`` child.
_JOB_HOLDS_WHERE = "(holder = %(bare)s OR holder LIKE %(child)s)"


def _job_holder_params(job_id: int) -> dict[str, str]:
    bare = f"job:{int(job_id)}"
    return {"bare": bare, "child": f"{bare}:%"}


def retag_slot_holds(conn: Connection, hold_ids: list[int], holder: str) -> int:
    """Rewrite ``holder`` on the listed holds (a spawn naming its child's
    pgid once Popen returned). Returns the rows still live and retagged."""
    ids = [int(h) for h in hold_ids]
    if not ids:
        return 0
    rows = conn.execute(
        "UPDATE resource_slot_holds SET holder = %s WHERE id = ANY(%s) RETURNING id",
        (holder, ids),
    ).fetchall()
    return len(rows)


def job_slot_holds(conn: Connection, job_id: int, host: str) -> list[tuple[int, str]]:
    """``(hold_id, holder)`` of every live hold ``job_id``'s launches own
    on ``host``."""
    rows = conn.execute(
        "SELECT id, holder FROM resource_slot_holds "
        f"WHERE host = %(host)s AND {_JOB_HOLDS_WHERE} ORDER BY id",
        {"host": host, **_job_holder_params(job_id)},
    ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows]


# Same delete + grouped capped-refund discipline as `_DELETE_HOLDS_FOR_HOLDER`,
# keyed on the job's holder strings, optionally narrowed to `ids` (NULL = all).
_DELETE_JOB_HOLDS = (
    "WITH doomed AS ("
    "  DELETE FROM resource_slot_holds "
    f"  WHERE {_JOB_HOLDS_WHERE} "
    "    AND (%(ids)s::bigint[] IS NULL OR id = ANY(%(ids)s::bigint[])) "
    "  RETURNING host, resource, units"
    "), grouped AS ("
    "  SELECT host, resource, SUM(units) AS units_sum FROM doomed "
    "  GROUP BY host, resource"
    "), refunded AS ("
    "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
    "  FROM grouped g "
    "  WHERE s.host = g.host AND s.resource = g.resource "
    "  RETURNING s.host"
    ") "
    "SELECT (SELECT COUNT(*) FROM doomed), (SELECT COUNT(*) FROM refunded)"
)


def delete_job_slot_holds(
    conn: Connection, job_id: int, hold_ids: list[int] | None = None
) -> int:
    """Close ``job_id``'s holds (all of them, or only ``hold_ids``) and
    refund their units, capped at capacity. A hold another path already
    closed (babysit release, TTL sweep) has no row left to match, so a
    repeated or racing release never double-refunds. Returns holds closed."""
    ids = None if hold_ids is None else [int(h) for h in hold_ids]
    if ids is not None and not ids:
        return 0
    row = conn.execute(
        _DELETE_JOB_HOLDS, {"ids": ids, **_job_holder_params(job_id)}
    ).fetchone()
    return int(row[0]) if row is not None else 0


#: A job hold that names its child's process group: ``job:<id>:<pgid>``,
#: optionally ``:<ttl_s>`` — what the host-local gone-child pass judges,
#: and what the settled-job sweep never touches (td764135).
_JOB_CHILD_HOLDER_RE = "^job:[0-9]{1,18}:[0-9]+(:[0-9]+)?$"


#: A ``job:`` holder's job id; the CASE keeps the cast off any holder the
#: regex rejects (WHERE clauses carry no evaluation order).
_HOLD_JOB_ID = (
    "CASE WHEN h.holder ~ '^job:[0-9]{1,18}(:[0-9]+){0,2}$' "
    "THEN split_part(h.holder, ':', 2)::bigint END"
)

# The settled-job sweep: one statement deleting every `job:` hold that names
# no child process group and whose job is gone (no live kind='job' row) or
# has carried a terminal STATUS for longer than the grace (the tag's
# `created_at`), then the same grouped capped refund as the TTL sweep. A
# hold naming a pgid is skipped whatever its job's state (td764135): a
# terminal job's child may outlive the grace (the orphan reaper takes 25
# jobs a pass and skips a child it cannot identify), so only its own host's
# gone-child pass, which sees the group exit, or the TTL refunds it.


def reclaim_settled_job_holds(
    conn: Connection, terminal_statuses: list[str], grace_s: float
) -> int:
    """Delete every ``job:`` hold naming no child process group whose job
    is gone, or has been terminal (a ``STATUS`` in ``terminal_statuses``)
    for over ``grace_s`` seconds, refunding its units — the refund of a
    terminal job's footprint whose child was never named, once it has had
    the orphan reaper's grace to exit. A ``job:<id>:<pgid>[:<ttl_s>]``
    hold is never touched here (td764135): only the owning host's
    gone-child pass or the TTL sweep refunds it. Returns holds deleted."""
    row = jobrow_live.reclaim_settled_job_holds(
        conn,
        terminal_statuses=list(terminal_statuses),
        grace_seconds=float(grace_s),
        child_holder_pattern=_JOB_CHILD_HOLDER_RE,
        holder_job_id_sql=_HOLD_JOB_ID,
    )
    return int(row[0]) if row is not None else 0


#: A ``job:<id>`` holder that names no child process group.
_JOB_BARE_HOLDER_RE = "^job:[0-9]{1,18}$"


def bare_job_slot_holds(conn: Connection) -> list[tuple[int, int]]:
    """``(hold_id, job_id)`` of every ``job:<id>`` hold naming no child
    process group, on every host: the settled-job sweep's candidates."""
    rows = conn.execute(
        "SELECT id, split_part(holder, ':', 2)::bigint FROM resource_slot_holds "
        "WHERE holder ~ %s ORDER BY id",
        (_JOB_BARE_HOLDER_RE,),
    ).fetchall()
    return [(int(r[0]), int(r[1])) for r in rows]


# `_DELETE_JOB_CHILD_HOLDS`' discipline for the settled-job sweep on job.run:
# keyed on hold ids, re-checked against the bare-holder shape.
_DELETE_BARE_JOB_HOLDS = (
    "WITH doomed AS ("
    "  DELETE FROM resource_slot_holds "
    "  WHERE id = ANY(%(ids)s::bigint[]) AND holder ~ %(shape)s "
    "  RETURNING host, resource, units"
    "), grouped AS ("
    "  SELECT host, resource, SUM(units) AS units_sum FROM doomed "
    "  GROUP BY host, resource"
    "), refunded AS ("
    "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
    "  FROM grouped g "
    "  WHERE s.host = g.host AND s.resource = g.resource "
    "  RETURNING s.host"
    ") "
    "SELECT (SELECT COUNT(*) FROM doomed), (SELECT COUNT(*) FROM refunded)"
)


def delete_bare_job_slot_holds(conn: Connection, ids: list[int]) -> int:
    """Delete the named bare ``job:<id>`` holds and refund their units,
    capped at capacity. Returns holds deleted."""
    if not ids:
        return 0
    row = conn.execute(
        _DELETE_BARE_JOB_HOLDS, {"ids": list(ids), "shape": _JOB_BARE_HOLDER_RE}
    ).fetchone()
    return int(row[0]) if row is not None else 0


def job_child_slot_holds(conn: Connection, host: str) -> list[tuple[int, str]]:
    """``(hold_id, holder)`` of every live job hold on ``host`` that names
    its child's process group, whatever job owns it (gr763200)."""
    rows = conn.execute(
        "SELECT id, holder FROM resource_slot_holds "
        "WHERE host = %s AND holder ~ %s ORDER BY id",
        (host, _JOB_CHILD_HOLDER_RE),
    ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows]


# Same delete + grouped capped-refund discipline as `_DELETE_JOB_HOLDS`,
# keyed on hold ids, re-checked against `host` and the child-holder shape so
# a stale id list can never close another host's or a non-job hold.
_DELETE_JOB_CHILD_HOLDS = (
    "WITH doomed AS ("
    "  DELETE FROM resource_slot_holds "
    "  WHERE id = ANY(%(ids)s::bigint[]) AND host = %(host)s "
    "    AND holder ~ %(shape)s "
    "  RETURNING host, resource, units"
    "), grouped AS ("
    "  SELECT host, resource, SUM(units) AS units_sum FROM doomed "
    "  GROUP BY host, resource"
    "), refunded AS ("
    "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
    "  FROM grouped g "
    "  WHERE s.host = g.host AND s.resource = g.resource "
    "  RETURNING s.host"
    ") "
    "SELECT (SELECT COUNT(*) FROM doomed), (SELECT COUNT(*) FROM refunded)"
)


def delete_job_child_slot_holds(
    conn: Connection, host: str, hold_ids: list[int]
) -> int:
    """Close the listed job-child holds on ``host`` and refund their units,
    capped at capacity. Only rows this statement deletes are refunded: a
    hold a poll, babysit or sweep already closed has no row left, so a
    repeated or racing release never double-refunds. Returns holds closed."""
    ids = [int(h) for h in hold_ids]
    if not ids:
        return 0
    row = conn.execute(
        _DELETE_JOB_CHILD_HOLDS,
        {"ids": ids, "host": host, "shape": _JOB_CHILD_HOLDER_RE},
    ).fetchone()
    return int(row[0]) if row is not None else 0


class ResourceSlotsMixin:
    """Mixin: assumes the concrete Store provides ``self.pool``."""

    pool: Any

    def sync_host_resource_slots(
        self,
        host: str,
        slots: dict[str, int | None],
        *,
        kinds: dict[str, str] | None = None,
        conn: Connection | None = None,
    ) -> None:
        """Reconcile one host's advertised resources to the probe verdict.

        ``slots`` maps ``resource -> capacity|None`` (the self-probe output):

        * ``capacity > 0`` — UPSERT the row (present, this many slots).
        * ``capacity == 0`` — DELETE the row (definitively absent → stop
          advertising the capability).
        * ``None`` — leave any existing row untouched (probe couldn't tell;
          a transient failure must not retract a real capability).

        ``kinds`` overrides the reservation discipline per resource
        (default ``hard``). Runs in one transaction so a heartbeat presents
        a consistent map. Resources the probe didn't evaluate are not
        mentioned and so are left alone.
        """
        kinds = kinds or {}

        def _apply(c: Connection) -> None:
            for resource, capacity in lock_order(slots):
                if capacity is None:
                    continue  # unknown — do not touch the row
                if capacity <= 0:
                    c.execute(_DELETE_SLOT, (host, resource))
                    continue
                c.execute(
                    _UPSERT_SLOT,
                    (host, resource, capacity, capacity, kinds.get(resource, "hard")),
                )

        if conn is not None:
            _apply(conn)
        else:
            with self.pool.connection() as c:
                with c.transaction():
                    _apply(c)

    def sync_host_capacity(
        self,
        host: str,
        capacity: dict[str, int | None],
        *,
        conn: Connection | None = None,
    ) -> None:
        """Publish a host's admittable capacity as multi-unit hard rows.

        ``capacity`` is :func:`precis.workers.capability_probe.probe_host_capacity`
        (``mem_mb`` / ``cpu_milli`` / ``vram_mb``: one unit per MiB or
        millicore), synced with the same present/absent/unknown discipline
        as :meth:`sync_host_resource_slots`. The delta-adjusting UPSERT
        keeps units :func:`precis.workers.admission.admit` holds across a
        resync, so a heartbeat never refunds a live admission.

        Writes only what changed: these rows are hot (every admission
        decrements them) and the capacity is static between reboots, so a
        beat that re-upserted unchanged rows would take their row locks and
        bump ``updated_at`` for nothing. Changed rows are written in
        :func:`lock_order`."""
        names = list(capacity)

        def _apply(c: Connection) -> None:
            current = {
                str(r): (int(cap), str(kind))
                for r, cap, kind in c.execute(
                    "SELECT resource, capacity, kind FROM resource_slots "
                    "WHERE host = %s AND resource = ANY(%s)",
                    (host, names),
                ).fetchall()
            }
            for resource, units in lock_order(capacity):
                if units is None:
                    continue  # unknown — do not touch the row
                if units <= 0:
                    if resource in current:
                        c.execute(_DELETE_SLOT, (host, resource))
                elif current.get(resource) != (units, "hard"):
                    c.execute(_UPSERT_SLOT, (host, resource, units, units, "hard"))

        if conn is not None:
            _apply(conn)
        else:
            with self.pool.connection() as c:
                with c.transaction():
                    _apply(c)

    def sync_soft_signal(
        self,
        host: str,
        resource: str,
        free: int | None,
        capacity: int,
        *,
        conn: Connection | None = None,
    ) -> None:
        """Write a soft advisory gauge (memory pressure, 6d-deferred).

        ``free`` is the measured headroom (``0`` = under pressure … ``capacity``
        = plenty), set directly — soft rows are a gauge the claim reads as a
        veto, not a counter jobs reserve against. ``free is None`` (unmeasurable)
        leaves any existing row untouched, matching the hard-probe discipline.
        """
        if free is None:
            return

        def _apply(c: Connection) -> None:
            c.execute(_UPSERT_GAUGE, (host, resource, capacity, max(0, free), "soft"))

        if conn is not None:
            _apply(conn)
        else:
            with self.pool.connection() as c:
                with c.transaction():
                    _apply(c)

    def delete_soft_signal(
        self, host: str, resource: str, *, conn: Connection | None = None
    ) -> None:
        """Retract a soft gauge row for a host — idempotent (absent → no-op).

        The soft counterpart to the hard path's delete-on-absent discipline:
        :meth:`sync_soft_signal` can only leave a row (``free is None``) or set
        it, never remove it, so a gauge that becomes *definitively* absent (a
        host that opted out of ``PRECIS_AGENT_CONTAINER`` no longer advertising
        ``container_agent``) would otherwise render a stale chip on ``/factory``
        forever. Scoped to ``kind='soft'`` so a hard row is never touched."""

        def _apply(c: Connection) -> None:
            c.execute(_DELETE_GAUGE, (host, resource))

        if conn is not None:
            _apply(conn)
        else:
            with self.pool.connection() as c:
                with c.transaction():
                    _apply(c)

    def resource_slots_for_host(self, host: str) -> list[ResourceSlot]:
        """This host's advertised resources, ordered by resource name."""
        sql = (
            f"SELECT {_SLOT_COLS} FROM resource_slots WHERE host = %s ORDER BY resource"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (host,)).fetchall()
        return [_row_to_slot(r) for r in rows]

    def all_resource_slots(self) -> list[ResourceSlot]:
        """Every host's advertised resources, ordered by host then resource."""
        sql = f"SELECT {_SLOT_COLS} FROM resource_slots ORDER BY host, resource"
        with self.pool.connection() as conn:
            rows = conn.execute(sql).fetchall()
        return [_row_to_slot(r) for r in rows]

    def reconcile_llm_served_slots(
        self, desired: dict[tuple[str, str], int]
    ) -> tuple[int, int]:
        """Reconcile the ``llm:<model>`` resource rows to the catalog's declared
        local serving (slice 7 / §6). ``desired`` maps ``(host, resource)`` →
        capacity, where ``resource`` is ``"llm:<model_id>"`` and capacity is the
        ``served_by`` entry's ``max_parallel``.

        A full sync scoped to the ``llm:`` namespace: every desired row is
        UPSERTed (reservation-safe — the delta-adjust preserves any slice-6c
        reservation across a capacity change), and any existing ``llm:`` row NOT
        in ``desired`` is DELETEd (a card stopped serving, or a ``served_by``
        entry was removed). Hardware rows (gpu/podman/tts/mem) are untouched —
        the namespace prefix keeps the two seeding sources from colliding.

        Returns ``(upserted, deleted)``.
        """
        with self.pool.connection() as conn:
            with conn.transaction():
                for (host, resource), capacity in lock_order(desired):
                    cap = max(1, int(capacity))
                    conn.execute(_UPSERT_SLOT, (host, resource, cap, cap, "hard"))
                # Delete stale llm: rows no longer declared.
                existing = conn.execute(
                    "SELECT host, resource FROM resource_slots "
                    "WHERE resource LIKE 'llm:%'"
                ).fetchall()
                deleted = 0
                for host, resource in existing:
                    if (str(host), str(resource)) not in desired:
                        conn.execute(_DELETE_SLOT, (host, resource))
                        deleted += 1
        return len(desired), deleted

    def reclaim_expired_slot_holds(self) -> int:
        """Sweep expired ``resource_slot_holds`` and refund their units
        (heartbeat pass, best-effort self-heal for a crashed holder)."""
        with self.pool.connection() as conn:
            with conn.transaction():
                return reclaim_expired_slot_holds(conn)


__all__ = [
    "ResourceSlot",
    "ResourceSlotsMixin",
    "delete_job_child_slot_holds",
    "delete_job_slot_holds",
    "delete_slot_hold",
    "delete_slot_holds_for_holder",
    "insert_slot_hold",
    "job_child_slot_holds",
    "job_slot_holds",
    "reclaim_expired_slot_holds",
    "reclaim_settled_job_holds",
    "release_resource_slots",
    "reserve_resource_slots",
    "retag_slot_holds",
]
