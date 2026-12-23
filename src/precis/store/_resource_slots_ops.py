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
by the heartbeat pass) skips outstanding launches until they settle.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection

from precis_jobrun.slots import (
    REFUND_DELETED as _REFUND_DELETED,
)
from precis_jobrun.slots import (
    HoldRequest,
    insert_hold,
)
from precis_jobrun.slots import (
    SlotLocks as SlotLocks,
)
from precis_jobrun.slots import (
    lock_order as lock_order,
)
from precis_jobrun.slots import (
    release_resource_slots as release_resource_slots,
)
from precis_jobrun.slots import (
    reserve_resource_slots as reserve_resource_slots,
)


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
    "  free = CASE WHEN resource_slots.kind = 'soft' THEN EXCLUDED.free "
    "         ELSE LEAST(EXCLUDED.capacity, "
    "               resource_slots.free "
    "                 + (EXCLUDED.capacity - resource_slots.capacity)) END, "
    "  kind = EXCLUDED.kind, "
    "  updated_at = now() "
    "WHERE resource_slots.kind = 'soft' OR EXCLUDED.kind = 'hard'"
)


def _withdraw(conn: Connection[Any], host: str, resource: str) -> None:
    """Stop offering the resource without forgetting a debited balance.

    A release and a capacity change both lock this row. Keep its outstanding
    units as negative free at capacity zero until paid back, including bare
    reservations without TTL rows. The next positive upsert applies only the
    capacity delta. Launch probes must see zero as unavailable, never as an
    unmetered host.
    """
    key = (host, resource)
    row = conn.execute(
        "SELECT capacity,free,kind FROM resource_slots "
        "WHERE host=%s AND resource=%s FOR UPDATE",
        key,
    ).fetchone()
    if row is None:
        return
    if row[2] == "hard" and row[1] < row[0]:
        if row[0]:
            conn.execute(
                "UPDATE resource_slots SET free=free-capacity, capacity=0, updated_at=now() "
                "WHERE host=%s AND resource=%s",
                key,
            )
        return
    conn.execute("DELETE FROM resource_slots WHERE host=%s AND resource=%s", key)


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
    "  updated_at = now() "
    "WHERE resource_slots.kind = 'soft'"
)

#: Retract a soft gauge (e.g. ``container_agent`` after a host opts out). Scoped
#: to ``kind='soft'`` so it can never delete a same-named hard capability row.
_DELETE_GAUGE = (
    "DELETE FROM resource_slots WHERE host = %s AND resource = %s AND kind = 'soft'"
)


# ── Crash-safe reclaim (holds ledger, 0118) ───────────────────────────────
#
# Every reservation the local-serving path takes also opens a TTL hold row
# here; the heartbeat pass sweeps expired ones and refunds their units, so a
# holder killed before release() self-heals within one TTL instead of
# leaking `free` forever (2026-08-10 fleet-wide outage).

_DELETE_HOLD = "DELETE FROM resource_slot_holds WHERE id = %s RETURNING id"

# CTE: delete every expired hold, group its units by (host, resource), and
# refund each group in one UPDATE — capped at capacity, same discipline as
# individual refunds, so a hold already returned through a normal
# release (this sweep runs first) can't inflate `free` past the ceiling.
# `resource_slots` may lack the row entirely (deleted/reseeded by the
# capability probe) — the join drops those groups, nothing to refund, but
# the hold is still deleted and still counted. The final SELECT references
# both writable CTEs (via scalar subqueries) so both always execute and the
# returned count is unconditional — independent of whether any refund UPDATE
# actually matched a row.
_RECLAIM_EXPIRED_HOLDS = (
    "WITH doomed AS ("
    "  DELETE FROM resource_slot_holds WHERE expires_at < now() "
    "    AND (left(holder, 6) IS DISTINCT FROM 'claim:' OR id = ANY(%s::bigint[])) "
    "  RETURNING host, resource, units" + _REFUND_DELETED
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
    request = HoldRequest(
        host=host,
        resource=resource,
        units=units,
        holder=holder,
        ttl_s=ttl_s,
        holder_host=holder_host,
        process=process,
        boot=boot_id,
    )
    return insert_hold(conn, request)


def delete_slot_hold(conn: Connection, hold_id: int) -> bool:
    """Close a hold on normal release. ``True`` iff a row was deleted — a
    miss means the sweep already reclaimed it (the refund already
    happened), so the caller must NOT refund again."""
    return conn.execute(_DELETE_HOLD, (hold_id,)).fetchone() is not None


#: Push back the expiry of live holds — the admitted-spawn babysitter's
#: heartbeat while its child still runs (gr657245). Holds the sweep already
#: reclaimed have no row to renew. Drain the ordered locks before reading
#: the clock. A transaction can start on time and wait past the deadline,
#: including on the last dimension of a multi-resource reservation.
_RENEW_HOLDS = """
WITH locked AS MATERIALIZED (
    SELECT id FROM resource_slot_holds WHERE id = ANY(%s) ORDER BY id FOR UPDATE
), decision AS MATERIALIZED (
    SELECT array_agg(id) AS ids, clock_timestamp() AS at_time FROM locked
)
UPDATE resource_slot_holds AS h
SET expires_at = decision.at_time + make_interval(secs => %s)
FROM decision
WHERE h.id = ANY(decision.ids) AND h.expires_at > decision.at_time
RETURNING h.id
"""


def renew_slot_holds(conn: Connection, hold_ids: list[int], ttl_s: float) -> int:
    """Extend every listed hold's TTL to ``ttl_s`` from now.

    Returns the number of holds still live and renewed — a smaller number
    means some expired or were released. Renewal itself never refunds,
    and an expired hold cannot be revived before the sweep."""
    ids = [int(h) for h in hold_ids]
    if not ids:
        return 0
    rows = conn.execute(_RENEW_HOLDS, (ids, float(ttl_s))).fetchall()
    return len(rows)


type ClaimCheck = Callable[[Connection[Any], int], bool]


def _releasable_claims(conn: Connection, can_refund: ClaimCheck) -> list[int]:
    """Lock expired claims' runs before the sweep locks the holds.

    An expired grant stops new writes. A launch may still be consuming
    capacity until poll or recovery establishes its exit. Skip a busy
    run and decide on the next pass, even if a launch is not yet visible.
    """
    rows = conn.execute(
        "SELECT id,holder FROM resource_slot_holds "
        "WHERE expires_at < now() AND left(holder,6)='claim:'"
    ).fetchall()
    by_run: dict[int, list[int]] = {}
    for ident, owner in rows:
        number = owner[6:]
        if (
            number.isascii()
            and number.isdecimal()
            and not number.startswith("0")
            and len(number) <= 19
            and 0 < int(number) < 2**63
        ):
            by_run.setdefault(int(number), []).append(ident)
    ready: list[int] = []
    for number, ids in sorted(by_run.items()):
        if can_refund(conn, number):
            ready.extend(ids)
    return ready


def reclaim_expired_slot_holds(
    conn: Connection, *, can_refund: ClaimCheck | None = None
) -> int:
    """Refund expired holds once the run has no outstanding launch, back to
    ``resource_slots.free`` (grouped + capped at capacity in one
    statement). Without the owner's locked check, keep all claim holds.
    Returns the number of expired holds deleted."""
    allowed = [] if can_refund is None else _releasable_claims(conn, can_refund)
    row = conn.execute(_RECLAIM_EXPIRED_HOLDS, (allowed,)).fetchone()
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
    "  WHERE (holder = %(holder)s OR holder_boot_id = %(boot_id)s) "
    "    AND left(holder, 6) IS DISTINCT FROM 'claim:' "
    "  RETURNING host, resource, units" + _REFUND_DELETED
)


def delete_slot_holds_for_holder(
    conn: Connection, holder: str, boot_id: str | None
) -> int:
    """Close every hold one process still owns and refund its units.

    Claim holds belong to a run across worker restarts. Other holds match on ``holder`` (``host:pid`` —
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
    "  RETURNING host, resource, units" + _REFUND_DELETED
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
    "  RETURNING host, resource, units" + _REFUND_DELETED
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
    "  RETURNING host, resource, units" + _REFUND_DELETED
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
        * ``capacity == 0`` — withdraw the offer, keeping any outstanding debit.
        * ``None`` — leave any existing row untouched (probe couldn't tell;
          a transient failure must not retract a real capability).

        ``kinds`` overrides the reservation discipline per resource
        (default ``hard``). A gauge cannot replace or retract a counter.
        Promoting a gauge starts with the entire new capacity free.
        Runs in one transaction so a heartbeat presents
        a consistent map. Resources the probe didn't evaluate are not
        mentioned and so are left alone.
        """
        kinds = kinds or {}

        def _apply(c: Connection) -> None:
            for resource, capacity in lock_order(slots):
                if capacity is None:
                    continue  # unknown — do not touch the row
                kind = kinds.get(resource, "hard")
                if capacity <= 0 and kind == "soft":
                    c.execute(_DELETE_GAUGE, (host, resource))
                    continue
                if capacity <= 0:
                    _withdraw(c, host, resource)
                    continue
                c.execute(
                    _UPSERT_SLOT,
                    (host, resource, capacity, capacity, kind),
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
                        _withdraw(c, host, resource)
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
        sql = f"SELECT {_SLOT_COLS} FROM resource_slots WHERE host = %s AND (kind <> 'hard' OR capacity > 0) ORDER BY resource"
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (host,)).fetchall()
        return [_row_to_slot(r) for r in rows]

    def all_resource_slots(self) -> list[ResourceSlot]:
        """Every host's advertised resources, ordered by host then resource."""
        sql = f"SELECT {_SLOT_COLS} FROM resource_slots WHERE kind <> 'hard' OR capacity > 0 ORDER BY host, resource"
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
        in ``desired`` is withdrawn (a card stopped serving, or a ``served_by``
        entry was removed). Hardware rows (gpu/podman/tts/mem) are untouched —
        the namespace prefix keeps the two seeding sources from colliding.

        Returns ``(upserted, deleted)``.
        """
        with self.pool.connection() as conn:
            with conn.transaction():
                active = {
                    (str(h), str(r))
                    for h, r in conn.execute(
                        "SELECT host,resource FROM resource_slots "
                        "WHERE resource LIKE 'llm:%' AND capacity > 0"
                    )
                }
                retired = active - desired.keys()
                for host, resource in sorted(active | desired.keys()):
                    if (host, resource) in retired:
                        _withdraw(conn, host, resource)
                    else:
                        cap = max(1, int(desired[host, resource]))
                        conn.execute(_UPSERT_SLOT, (host, resource, cap, cap, "hard"))
                deleted = len(retired)
        return len(desired), deleted

    def reclaim_expired_slot_holds(
        self, *, can_refund: ClaimCheck | None = None
    ) -> int:
        """Sweep expired ``resource_slot_holds`` and refund their units
        (heartbeat pass, best-effort self-heal for a crashed holder)."""
        with self.pool.connection() as conn:
            with conn.transaction():
                return reclaim_expired_slot_holds(conn, can_refund=can_refund)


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
    "release_resource_slots",
    "reserve_resource_slots",
    "retag_slot_holds",
]
