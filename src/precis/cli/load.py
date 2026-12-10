"""``precis load`` — vendor quota windows, local inference and host load in one view.

Spec me692970. One line per quota window (name, % used, % expected, hours
to reset), then LOCAL INFERENCE and HOSTS. Works without a database: file
and CLI probes still print and database-backed lines say so. ``--json``
prints the same data. ``--record`` (off by default) passes each reading
that has a number and an existing pool row to ``record_pool_report``; it is
the only write and it never creates a pool row. See :mod:`precis.load`.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "load",
        help="One view: vendor quota windows, local inference and host load.",
        description=(
            "Print quota remaining against time to reset for Claude, Codex, "
            "agy, Kimi and Devin, then local inference and host load. "
            "Probes fail closed: a window with no figure prints "
            "'unknown (<reason>)'. Runs without a database."
        ),
    )
    p.add_argument("--json", action="store_true", help="Print the same data as JSON.")
    p.add_argument(
        "--record",
        action="store_true",
        help="Write each numbered reading into its existing llm: pool row "
        "(the only write; needs a database; never creates a pool).",
    )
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
    from precis.load import view

    store = _open_store(args.database_url)
    try:
        data = view.collect(store)
        if args.record and store is not None:
            data = view.record(store, data)
    finally:
        if store is not None:
            store.close()
    print(view.to_json(data) if args.json else view.render(data))
    if args.record and store is None:
        print("--record: no database, nothing recorded", file=sys.stderr)
        raise SystemExit(1)
    failed = [x.key for x in data.recorded if x.failed]
    if failed:
        print(f"--record: write failed for {', '.join(failed)}", file=sys.stderr)
        raise SystemExit(1)


__all__ = ["add_parser", "run"]
