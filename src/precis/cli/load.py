"""``precis load`` — model availability, local inference and host load in one view.

Specs me692970 and me8892398. By default it reads only the cached pool
ledger and the ``config:model-availability`` overlay (no vendor CLI runs)
and prints the offerings in cleverness order: credits left, window left,
urgency, next reset, admission and advice, the binding pool and its
freshness; then LOCAL INFERENCE and HOSTS. A missing or broken overlay
prints a banner and the raw pools. ``--live`` runs the local probes and
folds their readings into the display. This command never records readings.
It works without a database. ``--json`` prints the same data.

The options and the printing are :mod:`precis_load.cli`; this module adds
the database and the ``precis`` command name.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from precis_load.cli import LoadOptions
    from precis_load.view import LoadView


def add_parser(sub: argparse._SubParsersAction) -> None:
    from precis_load import cli as shared

    p = sub.add_parser(
        "load",
        help="One view: vendor quota windows, local inference and host load.",
        description=(
            "Print each model offering in cleverness order with credits left, "
            "window left, urgency, next reset and admission, from the cached "
            "pool ledger, then local inference and host load. Owned billing "
            "(subscription, local, free) by default. Runs without a database."
        ),
    )
    shared.add_arguments(p)
    p.add_argument("--database-url", default=None, help="Override PRECIS_DATABASE_URL.")


def _open_store(database_url: str | None) -> Any | None:
    """A Store, or ``None`` when no database is configured or reachable."""
    import psycopg

    from precis.config import load_config
    from precis.store import Store

    if database_url:
        dsn: str | None = database_url
    else:
        try:
            dsn = load_config().database_url
        except (ValueError, OSError):
            return None
    if not dsn:
        return None
    try:
        return Store.connect(dsn)
    except (psycopg.Error, OSError, ValueError):
        return None


def run(args: argparse.Namespace) -> None:
    from precis_load import cli as shared

    def collect(options: LoadOptions) -> LoadView:
        # Reached only after the options validated, so a refused command
        # line never opens a store.
        from precis.load import view

        store = _open_store(args.database_url)
        try:
            return view.collect(store, live=options.live, **options.filters())
        finally:
            if store is not None:
                store.close()

    shared.run(args, collect, prog="precis load")


__all__ = ["add_parser", "run"]
