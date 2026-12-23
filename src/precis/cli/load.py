"""``precis load`` — model availability, local inference and host load in one view.

Specs me692970 and me8892398. By default it reads only the cached pool
ledger and the ``config:model-availability`` overlay (no vendor CLI runs)
and prints the offerings in cleverness order: credits left, window left,
urgency, next reset, admission and advice, the binding pool and its
freshness; then LOCAL INFERENCE and HOSTS. A missing or broken overlay
prints a banner and the raw pools. ``--live`` runs the local probes and
folds their readings into the display. This command never records readings.
It works without a database. ``--json`` prints the same data.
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
    store = _open_store(args.database_url)
    try:
        data = view.collect(
            store,
            live=args.live,
            billing=billing,
            include_all=include_all,
            groups=groups,
            exclude_vendors=exclude_vendors,
            sort=sort,
        )
    finally:
        if store is not None:
            store.close()
    if args.json:
        print(view.to_json(data))
    elif args.toon:
        print(view.to_toon(data))
    else:
        print(view.render(data))


__all__ = ["add_parser", "run"]
