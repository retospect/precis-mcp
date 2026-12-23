"""Run, lock and group reads over an explicitly bound relational projection."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, LiteralString

from psycopg import Connection

from ._predicates import (
    _GROUPS,
    _ORDERS,
    NATIVE,
    ReadColumns,
    _choice,
    _nonnegative,
    _where,
)
from ._rows import _APPLY, columns, decode
from ._types import By, Count, Order, Run, Where


@dataclass(frozen=True, slots=True)
class ReadProjection:
    """Static SQL supplied by a trusted storage adapter.

    The relation must expose the fields of a run as r. Only the adapter
    defines its lock alias, source predicate, optional state index hint and
    representation of holder and lease. All caller values are bound.
    """

    relation: LiteralString
    layout: ReadColumns = NATIVE
    lock: LiteralString = "r"
    scope: LiteralString | None = None
    state_index: LiteralString | None = None

    def _predicate(self, where: Where) -> tuple[str, tuple[Any, ...], bool]:
        clause, values, active = _where(where, self.layout)
        if where.states is not None and self.state_index is not None:
            clause += " AND " + self.state_index
            values = (*values, list(where.states))
        return clause, values, active

    def _from(self, clause: str) -> str:
        scope = self.scope + " AND " if self.scope else ""
        return f"FROM {self.relation} WHERE {scope}{clause}"

    def _read(
        self, connection: Connection[Any], clause: str, values: tuple[Any, ...]
    ) -> list[Run]:
        query = f"SELECT {columns(self.layout)}{_APPLY} {self._from(clause)}"
        return decode(connection.execute(query, values).fetchall())

    def _one(self, connection: Connection[Any], run: int, lock: str) -> Run | None:
        rows = self._read(connection, "r.id = %s" + lock, (run,))
        return rows[0] if rows else None

    def get(self, connection: Connection[Any], run: int) -> Run | None:
        """Read a run without acquiring a row lock."""
        return self._one(connection, run, "")

    def hold(self, connection: Connection[Any], run: int) -> Run | None:
        """Wait for and then lock the backing row until transaction end."""
        return self._one(connection, run, f" FOR UPDATE OF {self.lock}")

    def try_hold(self, connection: Connection[Any], run: int) -> Run | None:
        """Lock an available run, returning immediately for a contended row."""
        return self._one(connection, run, f" FOR UPDATE OF {self.lock} SKIP LOCKED")

    def runs(
        self,
        connection: Connection[Any],
        where: Where,
        *,
        order: Order = "newest",
        limit: int | None = None,
    ) -> list[Run]:
        """List matching runs. An unfiltered listing requires a limit."""
        _choice("order", order, tuple(_ORDERS))
        _nonnegative("limit", limit)
        clause, values, active = self._predicate(where)
        if not active and limit is None:
            raise ValueError("Pass a Where filter or an explicit limit to list runs")
        return self._read(
            connection, f"{clause} ORDER BY {_ORDERS[order]} LIMIT %s", (*values, limit)
        )

    def pick(
        self, connection: Connection[Any], where: Where, *, limit: int
    ) -> list[Run]:
        """Lock the oldest matching runs, skipping contended rows."""
        _nonnegative("limit", limit)
        if limit is None:
            raise ValueError("Pass a nonnegative integer for limit")
        clause, values, active = self._predicate(where)
        if not active:
            raise ValueError("Pass a Where filter to pick runs")
        return self._read(
            connection,
            f"{clause} ORDER BY r.id LIMIT %s FOR UPDATE OF {self.lock} SKIP LOCKED",
            (*values, limit),
        )

    def count(
        self, connection: Connection[Any], where: Where, *, by: Sequence[By] = ()
    ) -> list[Count]:
        """Count by ordered keys. Return one row for an ungrouped count."""
        for name in by:
            _choice("by", name, tuple(_GROUPS))
        clause, values, _ = self._predicate(where)
        choices = dict(
            _GROUPS,
            holder_host=self.layout.holder[0],
            holder_process=self.layout.holder[1],
        )
        groups = [choices[name] for name in by]
        fields = ", ".join(groups)
        grouping = (
            " GROUP BY "
            + fields
            + " ORDER BY "
            + ", ".join(column + " NULLS FIRST" for column in groups)
            if groups
            else ""
        )
        rows = connection.execute(
            f"SELECT {fields + ', ' if fields else ''}pg_catalog.count(*), "
            "pg_catalog.min(r.queued_at), pg_catalog.max(r.claimed_at), "
            f"pg_catalog.max(r.finished_at) {self._from(clause)}{grouping}",
            values,
        ).fetchall()
        return [Count(tuple(row[: len(by)]), *row[len(by) :]) for row in rows]
