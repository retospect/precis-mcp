"""Bound run filters shared by the queue and application read projections."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, LiteralString, get_args

from psycopg.types.json import Jsonb

from ._types import LIVE, TERMINAL, Time, Where, Window


@dataclass(frozen=True, slots=True)
class ReadColumns:
    """Static trusted SQL for the holder, lease and filter layout of relation r."""

    holder: tuple[LiteralString, LiteralString, LiteralString] = (
        "(r.claimed_by).host",
        "(r.claimed_by).process",
        "(r.claimed_by).boot",
    )
    held: LiteralString = "r.claimed_by IS NOT NULL"
    dead: LiteralString = "core.lease_dead(r.claimed_by, r.lease_until)"
    data: LiteralString = "r.data"
    unblocked: LiteralString = (
        "job._hold_blocks(r.state, r.handle_open, r.parent, r.record, r.data) IS FALSE"
    )


NATIVE = ReadColumns()

_ORDERS = {
    "newest": "r.id DESC",
    "oldest": "r.id ASC",
    "queue": "r.prio, r.queued_at, r.id",
    "finished": "r.finished_at DESC NULLS LAST, r.id DESC",
}
_GROUPS = {
    "executor": "r.executor",
    "job_type": "r.job_type",
    "state": "r.state",
    "origin": "r.origin",
    "target_host": "r.target_host",
    "share_key": "r.share_key",
    "parent": "r.parent",
    "record": "r.record",
    "holder_host": "(r.claimed_by).host",
    "holder_process": "(r.claimed_by).process",
    "code": "r.code",
}
_TIMES = {name: "r." + name for name in get_args(Time)}


def _choice(name: str, value: str, allowed: Sequence[str]) -> None:
    if value not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}; got {value!r}")


def _nonnegative(name: str, value: int | None) -> None:
    """Reject a supplied negative or noninteger limit before issuing a query."""
    if value is not None and (not isinstance(value, int) or value < 0):
        raise ValueError(f"Pass a nonnegative integer for {name}")


# Refusals and restarts are hints from an unlocked pass. Only skip a
# row if it still owns no capacity and cannot have a live launch. Recheck
# the running case in each count, including after acquiring the cap locks.
def keep_active(columns: ReadColumns) -> str:
    """Filter only inactive rows that cannot have a live launch."""
    return f"""
    NOT (
        r.id = ANY(%s::bigint[])
        AND r.reserved IS NULL
        AND r.handle_open IS NOT TRUE
        AND {columns.data} ->> 'submit_attempt' IS NULL
        AND {columns.data} ->> 'submit_started_at' IS NULL
        AND (
            r.state IN ('queued', 'yielded')
            OR (r.state = 'running'
                AND {columns.dead} IS TRUE
                AND {columns.unblocked})
        )
    )
"""


def _check(where: Where) -> None:
    _choice("time", where.time, tuple(_TIMES))
    if where.states is not None:
        for state in where.states:
            _choice("state", state, LIVE + TERMINAL)
    if where.lease is not None:
        _choice("lease", where.lease, ("live", "dead"))


@dataclass(slots=True)
class _Filter:
    clauses: list[str]
    values: list[Any]
    columns: ReadColumns

    def add(self, clause: str, value: Any) -> None:
        self.clauses.append(clause)
        self.values.append(value)

    def match(self, where: Where) -> None:
        for column, value, cast in (
            ("r.id", where.ids, "bigint"),
            ("r.record", where.record, "bigint"),
            ("r.parent", where.parent, "bigint"),
            ("r.job_type", where.job_type, "text"),
            ("r.state", where.states, "text"),
            (self.columns.holder[0], where.holder_host, "text"),
        ):
            if value is not None:
                items = [value] if isinstance(value, (int, str)) else list(value)
                self.add(f"{column} = ANY(%s::{cast}[])", items)
        for column, single in (
            ("r.executor", where.executor),
            ("r.target_host", where.target_host),
            ("r.idem_key", where.idem_key),
            ("r.origin", where.origin),
            ("r.share_key", where.share_key),
            (self.columns.holder[1], where.holder_process),
            ("r.handle_open", where.handle_open),
            ("r.reserved ->> 'host'", where.reserved_host),
            ("r.wake ->> 'kind'", where.wake_kind),
        ):
            if single is not None:
                self.add(f"{column} = %s", single)

    def eligibility(self, where: Where) -> None:
        if isinstance(where, Window):
            if where.exclude_ids:
                self.add("r.id <> ALL(%s::bigint[])", list(where.exclude_ids))
            if where.unpinned_only:
                self.clauses.append("r.target_host IS NULL")
        if where.skip_inactive:
            self.add(keep_active(self.columns), list(where.skip_inactive))
        if where.for_host is not None:
            self.add("(r.target_host IS NULL OR r.target_host = %s)", where.for_host)
        if where.idem_prefix is not None:
            prefix = where.idem_prefix.replace("!", "!!").replace("%", "!%")
            prefix = prefix.replace("_", "!_")
            self.add("r.idem_key LIKE %s ESCAPE '!'", prefix + "%")
        if where.lease is not None:
            self.clauses.extend(
                (
                    "r.state IN ('running', 'cancel_requested')",
                    self.columns.held,
                )
            )
            dead = self.columns.dead
            self.clauses.append(dead if where.lease == "dead" else f"NOT {dead}")

    def bounds(self, where: Where) -> None:
        for column, document in (
            ("r.params", where.params),
            (self.columns.data, where.data),
        ):
            if document is not None:
                self.add(f"{column} @> %s::jsonb", Jsonb(dict(document)))
        if where.since is not None:
            self.add(f"{_TIMES[where.time]} >= %s", where.since)
        if where.until is not None:
            self.add(f"{_TIMES[where.time]} < %s", where.until)
        if where.after is not None:
            self.add("r.id > %s", where.after)
        if where.before is not None:
            self.add("r.id < %s", where.before)


def _where(
    where: Where, columns: ReadColumns = NATIVE
) -> tuple[str, tuple[Any, ...], bool]:
    _check(where)
    query = _Filter([], [], columns)
    query.match(where)
    query.eligibility(where)
    query.bounds(where)
    return (
        " AND ".join(query.clauses) or "TRUE",
        tuple(query.values),
        bool(query.clauses),
    )
