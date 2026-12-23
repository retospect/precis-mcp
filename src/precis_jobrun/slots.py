"""Resource debits and credits in the caller's claim or settlement transaction.

The application owns the tables. All writers visit the same slots in the
same order. The caller retains its reservation receipt until settlement.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

__all__ = [
    "REFUND_DELETED",
    "TTL_MARGIN_S",
    "HoldRequest",
    "SlotLocks",
    "active_accounts",
    "claim_holder",
    "held_claims",
    "insert_hold",
    "lock_order",
    "release_resource_slots",
    "reserve_resource_slots",
    "valid_debit",
    "valid_label",
]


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


def valid_label(value: object) -> bool:
    """Return whether a holder or resource name is usable as PostgreSQL text."""
    if type(value) is not str or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _name(value: str) -> None:
    if not valid_label(value):
        raise ValueError("A ledger name must be nonempty text without NUL")


def _validate(host: str, values: Mapping[str, int], *, debit: bool) -> None:
    """Validate the entire request before the first row is locked or changed."""
    _name(host)
    if not isinstance(values, Mapping):
        raise ValueError("Expected a mapping of resources to units")
    for resource, units in values.items():
        _name(resource)
        # PostgreSQL uses int4. A zero credit can touch a row without
        # changing its balance. A reservation must have positive units.
        if type(units) is not int or not (1 if debit else 0) <= units < 2**31:
            raise ValueError("Invalid resource unit count")


def valid_debit(host: str, values: Mapping[str, int]) -> bool:
    """Validate persisted positive units using the rules for the original debit."""
    try:
        _validate(host, values, debit=True)
    except ValueError:
        return False
    return bool(values)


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
    "WHERE host = %s AND resource = %s AND kind = 'hard' AND free >= %s "
    "RETURNING host"
)

# Give units back, capped at capacity so a double-release (terminal +
# sweeper both firing) can never inflate free past the real ceiling.
_RELEASE_ONE = (
    "UPDATE resource_slots SET free = LEAST(capacity, free + %s) "
    "WHERE host = %s AND resource = %s AND kind = 'hard'"
)


class SlotLocks:
    """Preserve the slot wait order across every pick of one claim pass.

    Individual debit and refund statements already visit rows in order. A
    subsequent pick may need a key below any row those statements touched,
    including a debit that was rolled back by refunding it. Only take those
    earlier rows without waiting. Leave a busy pick for the next pass.
    """

    def __init__(self, connection: Connection[Any]) -> None:
        self.connection = connection
        self._last: tuple[str, str] | None = None
        self.absent: frozenset[str] = frozenset()

    def prepare(self, host: str, units: Mapping[str, int], *, debit: bool) -> bool:
        """Check fit and the wait order before changing balances or ownership."""
        self.absent = frozenset()
        _validate(host, units, debit=debit)
        if not units:
            return True
        keys = sorted(units)
        if debit:
            # An obvious shortfall need not lock a prefix of the request.
            # The conditional UPDATE below remains authoritative after a wait.
            free = dict(
                self.connection.execute(
                    "SELECT resource,free FROM resource_slots "
                    "WHERE host=%s AND resource=ANY(%s) AND kind='hard'",
                    (host, keys),
                ).fetchall()
            )
            if any(k not in free or free[k] < units[k] for k in keys):
                return False
        last = self._last
        earlier = [k for k in keys if last is not None and (host, k) < last]
        if earlier and not self._try_earlier(host, earlier, debit):
            return False
        if not debit and len(earlier) < len(keys):
            # Lock the rest in ascending order. Deleted rows have nothing to
            # credit, even if a new slot appears before unreserve returns.
            later = keys[len(earlier) :]
            rows = self.connection.execute(
                "SELECT resource FROM resource_slots WHERE host=%s AND resource=ANY(%s) "
                "AND kind='hard' "
                'ORDER BY resource COLLATE "C" FOR NO KEY UPDATE',
                (host, later),
            ).fetchall()
            self.absent |= frozenset(later).difference(k for (k,) in rows)
        if last is None or (host, keys[-1]) > last:
            self._last = host, keys[-1]
        return True

    def _try_earlier(self, host: str, keys: list[str], debit: bool) -> bool:
        locked = self.connection.execute(
            "SELECT resource FROM resource_slots WHERE host=%s AND resource=ANY(%s) "
            "AND kind='hard' "
            'ORDER BY resource COLLATE "C" FOR NO KEY UPDATE SKIP LOCKED',
            (host, keys),
        ).fetchall()
        missed = set(keys).difference(k for (k,) in locked)
        if not missed:
            return True
        if (
            debit
            or self.connection.execute(
                "SELECT 1 FROM resource_slots WHERE host=%s AND resource=ANY(%s) "
                "AND kind='hard' LIMIT 1",
                (host, sorted(missed)),
            ).fetchone()
        ):
            return False
        self.absent = frozenset(missed)
        return True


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
    _validate(host, requirements, debit=True)
    taken: list[tuple[str, int]] = []
    for resource, u in lock_order(requirements):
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
    _validate(host, requirements, debit=False)
    for resource, units in lock_order(requirements):
        conn.execute(_RELEASE_ONE, (units, host, resource))


_INSERT_HOLD = (
    "INSERT INTO resource_slot_holds "
    "(host, resource, units, holder, expires_at, "
    " holder_host, holder_process, holder_boot_id) "
    "VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s), %s, %s, %s) "
    "RETURNING id"
)

# Feed every grouped refund through the same sorted slot locks as a claim.
# A GROUP BY or UPDATE join alone can visit resources in any order.
# C collation matches lock_order on UTF-8 keys, including punctuation.
REFUND_DELETED = (
    "), grouped AS ("
    "  SELECT host, resource, SUM(units) AS units_sum FROM doomed "
    "  GROUP BY host, resource"
    "), locked AS MATERIALIZED ("
    "  SELECT s.host, s.resource, g.units_sum "
    "  FROM resource_slots s JOIN grouped g USING (host, resource) "
    "  WHERE s.kind = 'hard' "
    '  ORDER BY s.host COLLATE "C", s.resource COLLATE "C" '
    "  FOR NO KEY UPDATE OF s"
    "), refunded AS ("
    "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
    "  FROM locked g "
    "  WHERE s.host = g.host AND s.resource = g.resource AND s.kind = 'hard' "
    "  RETURNING s.host"
    ") "
    "SELECT (SELECT COUNT(*) FROM doomed), (SELECT COUNT(*) FROM refunded)"
)

# Preserve the hold after the predicted wall limit so an orderly stop
# has time to release its own units.
TTL_MARGIN_S = 60.0


def active_accounts(connection: Connection[Any], *, exclude: int) -> dict[str, int]:
    """Count live reservations after the caller has locked the account rows."""
    rows = connection.execute(
        """SELECT data->>'flow_account',count(*) FROM job.run
           WHERE state IN ('running','cancel_requested') AND id<>%s
           AND data ? 'flow_account' AND lease_until>clock_timestamp()
           AND NOT core.lease_dead(claimed_by,lease_until) GROUP BY 1""",
        (exclude,),
    )
    return dict(rows.fetchall())


def claim_holder(run: int) -> str:
    """The existing identifier recognized by the application hold sweep."""
    if type(run) is not int or not 0 < run < 2**63:
        raise ValueError("A claim needs a positive run ID")
    return f"claim:{run}"


def held_claims(connection: Connection[Any], runs: Collection[int]) -> set[int]:
    """Find claims with outstanding holds, including unswept expired rows.

    A preflight call is advisory. For a refund the caller holds the run
    through settlement, serializing against both attachment and expiry.
    """
    owners = {claim_holder(run): run for run in runs}
    if not owners:
        return set()
    rows = connection.execute(
        "SELECT DISTINCT holder FROM resource_slot_holds WHERE holder = ANY(%s)",
        (list(owners),),
    ).fetchall()
    return {owners[owner] for (owner,) in rows}


@dataclass(frozen=True, slots=True, kw_only=True)
class HoldRequest:
    """An existing reservation, including any independently known holder fields."""

    host: str
    resource: str
    units: int
    holder: str
    ttl_s: float
    holder_host: str | None
    process: str | None
    boot: str | None


def insert_hold(connection: Connection[Any], request: HoldRequest) -> int:
    """Create the matching TTL hold in the claim's own transaction."""
    _validate(request.host, {request.resource: request.units}, debit=True)
    _name(request.holder)
    for part in (request.holder_host, request.process, request.boot):
        if part is not None:
            _name(part)
    ttl = request.ttl_s
    # make_interval stores the seconds field as signed microseconds.
    if type(ttl) not in (int, float) or not 1e-6 <= ttl < 2**63 / 1e6:
        raise ValueError("A hold needs a positive, representable duration")
    row = connection.execute(
        _INSERT_HOLD,
        (
            request.host,
            request.resource,
            request.units,
            request.holder,
            float(ttl),
            request.holder_host,
            request.process,
            request.boot,
        ),
    ).fetchone()
    assert row is not None
    return int(row[0])
