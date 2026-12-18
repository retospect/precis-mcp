"""``precis load`` — model availability, local inference and host load in one view.

Specs me692970 and me8892398. By default it reads only the cached pool
ledger and the ``config:model-availability`` overlay (no vendor CLI runs)
and prints the offerings in cleverness order: credits left, window left,
urgency, next reset, admission and advice, the binding pool and its
freshness; then LOCAL INFERENCE and HOSTS. A missing or broken overlay
prints a banner and the raw pools. ``--live`` runs the local probes and
folds their readings in; ``--record`` also writes each numbered reading
into its existing pool row (the only write; never creates a row). Works
without a database. ``--json`` prints the same data. See :mod:`precis.load`.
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
            "Print each model offering in cleverness order with credits left, "
            "window left, urgency, next reset and admission, from the cached "
            "pool ledger, then local inference and host load. Owned billing "
            "(subscription, local, free) by default. Runs without a database."
        ),
    )
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Print the same data as JSON.")
    fmt.add_argument(
        "--toon",
        action="store_true",
        help="Print two compact TOON tables (availability and hosts).",
    )
    p.add_argument(
        "--all",
        action="store_true",
        dest="include_all",
        help="Include metered offerings too.",
    )
    p.add_argument(
        "--billing",
        action="append",
        default=None,
        metavar="CLASS[,CLASS]",
        help="Show only these billing classes (subscription, local, free, "
        "metered); repeatable or comma-separated.",
    )
    p.add_argument(
        "--sort",
        default="cleverness",
        choices=("cleverness", "pick", "urgency", "coding", "reasoning"),
        help="Sort order: cleverness (default), pick (group then urgency), "
        "urgency, coding, or reasoning.",
    )
    p.add_argument(
        "--group",
        action="append",
        default=None,
        metavar="GROUP[,GROUP]",
        help="Show only offerings in these groups (plan, exec, code); "
        "repeatable or comma-separated.",
    )
    p.add_argument(
        "--exclude-vendor",
        action="append",
        default=None,
        metavar="VENDOR[,VENDOR]",
        help="Exclude offerings with this vendor_class (e.g. openai, claude, "
        "google) for cross-vendor review selection.",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="Run the local probes now and fold their readings into the view "
        "(nothing is written).",
    )
    p.add_argument(
        "--record",
        action="store_true",
        help="Run the local probes and write each numbered reading into its "
        "existing llm: pool row (the only write; needs a database; never "
        "creates a pool).",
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


def _billing(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    return [part.strip() for v in values for part in v.split(",") if part.strip()]


def run(args: argparse.Namespace) -> None:
    from precis.load import view
    from precis.load.availability import billing_filter, group_filter, sort_mode

    billing = _billing(args.billing)
    groups = _billing(getattr(args, "group", None))
    exclude_vendors = _billing(getattr(args, "exclude_vendor", None))
    sort = getattr(args, "sort", "cleverness") or "cleverness"
    include_all = bool(args.include_all)
    try:
        billing_filter(billing, include_all=include_all)
        group_filter(groups)
        sort_mode(sort)
    except ValueError as exc:
        print(f"precis load: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    live = args.live or args.record
    store = _open_store(args.database_url)
    try:
        data = view.collect(
            store,
            live=live,
            billing=billing,
            include_all=include_all,
            groups=groups,
            exclude_vendors=exclude_vendors,
            sort=sort,
        )
        if args.record and store is not None:
            data = view.record(store, data)
    finally:
        if store is not None:
            store.close()
    if args.json:
        print(view.to_json(data))
    elif getattr(args, "toon", False):
        print(view.to_toon(data))
    else:
        print(view.render(data))
    if args.record and store is None:
        print("--record: no database, nothing recorded", file=sys.stderr)
        raise SystemExit(1)
    failed = [x.key for x in data.recorded if x.failed]
    if failed:
        print(f"--record: write failed for {', '.join(failed)}", file=sys.stderr)
        raise SystemExit(1)


__all__ = ["add_parser", "run"]
