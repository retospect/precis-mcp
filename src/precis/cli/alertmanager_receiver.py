"""``precis alertmanager-receiver`` — Alertmanager webhook -> ops channel.

Run beside Alertmanager (the monitoring role's systemd unit); see
:mod:`precis.workers.alertmanager_receiver` for the contract.
"""

from __future__ import annotations

import argparse
import sys
from threading import Lock

from precis.cli._common import resolve_dsn

_LOOPBACK = ("127.0.0.1", "localhost")


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "alertmanager-receiver",
        help="Receive Alertmanager webhooks and queue them to the ops channel.",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--database-url", default=None, help="Override PRECIS_DATABASE_URL.")
    p.add_argument("--host", default="127.0.0.1", help="Bind address (loopback only).")
    p.add_argument("--port", type=int, default=9095, help="Bind port.")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> None:
    if args.host not in _LOOPBACK:
        # The endpoint has no auth of its own; loopback is the boundary.
        print(
            f"refusing to bind {args.host!r}: the receiver is unauthenticated "
            "and must stay on loopback",
            file=sys.stderr,
        )
        sys.exit(2)
    from psycopg.conninfo import make_conninfo

    from precis.store import Store
    from precis.store.migrate import check_schema_at_startup
    from precis.store.pool import create_pool
    from precis.workers.alertmanager_receiver import serve

    dsn = make_conninfo(
        resolve_dsn(getattr(args, "database_url", None)), connect_timeout=5
    )
    store: Store | None = None
    initializing = Lock()

    def get_store() -> Store:
        nonlocal store
        if store is not None:
            return store
        if not initializing.acquire(blocking=False):
            raise RuntimeError("receiver database setup is already in progress")
        try:
            if store is None:
                try:
                    check_schema_at_startup(dsn)
                except SystemExit as exc:
                    raise RuntimeError(
                        "receiver database schema check refused"
                    ) from exc
                store = Store(create_pool(dsn, min_size=0, timeout=5.0), dsn=dsn)
            return store
        finally:
            initializing.release()

    # Bind before touching Postgres. A failed check routes this webhook to
    # the spool, and a later webhook can retry setup after recovery.
    try:
        serve(get_store, args.host, args.port)
    finally:
        with initializing:
            if store is not None:
                store.close()


__all__ = ["add_parser", "run"]
