"""The Postgres-backed :class:`~precis_load.source.LoadSource` and the
store-first :func:`collect` every host caller uses.

The join, the fold and the rendering live in :mod:`precis_load.view`; this
module only reads the ledger, the overlay, the gauges and the heartbeats
from a ``Store`` (or says why it could not) and re-exports the report names
its callers always imported from here.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import KW_ONLY, dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
from precis_load import view as report
from precis_load.availability import evaluate_availability
from precis_load.overlay import OVERLAY_ALIAS, DisplayOverlay, empty_overlay
from precis_load.pools import POOL_KEYS
from precis_load.probes.agy import AgyProbe
from precis_load.probes.codex import CodexProbe
from precis_load.probes.devin import DevinProbe
from precis_load.probes.kimi import KimiProbe
from precis_load.readings import QuotaProbe, WindowReading
from precis_load.source import LoadSnapshot, PoolBook
from precis_load.view import (
    LoadView,
    fold_readings,
    probe_readings,
    render,
    to_json,
    to_toon,
)

from precis.load import hosts, serving
from precis.load.claude import ClaudeProbe
from precis.load.overlay_store import read_overlay
from precis.utils.llm.accounts import list_pools, pool_stale_after_s

#: The name this module's probe runner always had.
_probe = probe_readings


def default_probes(store: Any | None) -> list[QuotaProbe]:
    from precis.utils.llm.kimi import make_usage_fetcher

    return [
        ClaudeProbe(store),
        CodexProbe(),
        AgyProbe(),
        KimiProbe(api_fetcher=make_usage_fetcher()),
        DevinProbe(),
    ]


#: Database, transport and checkout-refusal errors at ledger boundaries.
_STORE_ERRORS = (psycopg.Error, OSError, ValueError)


def _pools(store: Any | None) -> PoolBook:
    if store is None:
        return PoolBook({}, "no database: pool ledger unavailable")
    try:
        return PoolBook(
            {p.provider: p for p in list_pools(store)},
            stale_after_s=pool_stale_after_s(store),
        )
    except _STORE_ERRORS as exc:
        name = type(exc).__name__
        return PoolBook({}, f"pool rows unreadable ({name})")


def _overlay(store: Any | None) -> DisplayOverlay:
    if store is None:
        return empty_overlay(
            OVERLAY_ALIAS, f"no database: overlay unavailable ({OVERLAY_ALIAS})"
        )
    return read_overlay(store)


@dataclass(frozen=True, slots=True)
class PgLoadSource:
    """One ``Store`` (or none) as a load source.

    Reads the cached ledger, overlay, serving gauges and heartbeats; with
    ``live`` (or explicit ``probes``) also runs the probes. ``now`` pins the
    instant, otherwise each snapshot takes the clock. Nothing here raises for
    a missing database, file or CLI, and nothing is written.
    """

    store: Any | None
    _: KW_ONLY
    now: datetime | None = None
    probes: Sequence[QuotaProbe] | None = None
    live: bool = False

    def snapshot(self) -> LoadSnapshot:
        store = self.store
        now = self.now or datetime.now(UTC)
        book = _pools(store)
        readings: list[WindowReading] = []
        if self.live or self.probes is not None:
            probes = self.probes if self.probes is not None else default_probes(store)
            readings = probe_readings(probes, now)
        serving_block = serving.read(store, now)
        return LoadSnapshot(
            overlay=_overlay(store),
            pools=book,
            hosts=hosts.read(store, now),
            serving=serving_block,
            taken_at=now,
            readings=tuple(readings),
        )


def collect(
    store: Any | None,
    *,
    now: datetime | None = None,
    probes: Sequence[QuotaProbe] | None = None,
    live: bool = False,
    billing: Collection[str] | None = None,
    include_all: bool = False,
    groups: Collection[str] | None = None,
    exclude_vendors: Collection[str] | None = None,
    sort: str = "cleverness",
) -> LoadView:
    """Read the cached ledger and overlay; with ``live`` (or explicit
    ``probes``) also run the probes and fold their readings in. Nothing here
    raises for a missing database, file or CLI."""
    return report.collect(
        PgLoadSource(store, now=now, probes=probes, live=live),
        billing=billing,
        include_all=include_all,
        groups=groups,
        exclude_vendors=exclude_vendors,
        sort=sort,
    )


__all__ = [
    "POOL_KEYS",
    "LoadView",
    "PgLoadSource",
    "PoolBook",
    "collect",
    "default_probes",
    "evaluate_availability",
    "fold_readings",
    "render",
    "to_json",
    "to_toon",
]
