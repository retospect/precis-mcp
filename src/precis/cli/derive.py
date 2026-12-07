"""Run the Content derived-work consumer as an explicit operator process."""

from __future__ import annotations

import argparse
import os
import signal
from threading import Event
from types import FrameType

from mcp_dispatch_pg import Pool

from precis.cli._common import bind_process_store, resolve_dsn
from precis.content import is_copied
from precis.derive.loop import ARTIFACTS, LEASE, Counts, drain, drain_once
from precis.store import Store
from precis.utils.db import with_tcp_keepalive


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("batch must be positive")
    return number


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the worker command without connecting or loading models."""
    parser = sub.add_parser(
        "derive", help="Compute queued Content vectors, keywords and summaries."
    )
    commands = parser.add_subparsers(dest="derive_command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("--once", action="store_true")
    run_parser.add_argument("--artifact", action="append", choices=ARTIFACTS)
    run_parser.add_argument("--batch", type=_positive, default=32)
    run_parser.add_argument("--database-url", default=None)
    return parser


def _report(counts: Counts) -> None:
    print(
        "derive: "
        + "; ".join(
            artifact
            + " "
            + " ".join(f"{key}={value}" for key, value in outcomes.items())
            for artifact, outcomes in counts.items()
        ),
        flush=True,
    )


def run(args: argparse.Namespace) -> None:
    """Refuse the legacy layout, bind routing/budget state and drain until stopped."""
    address = with_tcp_keepalive(resolve_dsn(args.database_url))
    store = Store.connect(address)
    stopped = Event()

    def stop(signum: int, frame: FrameType | None) -> None:
        stopped.set()

    previous = {}
    try:
        if not is_copied(store):
            raise SystemExit(
                "derive: database has not been copied; run precis port first"
            )
        bind_process_store(store)
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, stop)
        with Pool(address, process=f"derive-{os.getpid()}") as pool:
            artifacts = args.artifact or ARTIFACTS
            if args.once:
                _report(
                    drain_once(
                        pool,
                        artifacts=artifacts,
                        batch=args.batch,
                        lease=LEASE,
                        stop=stopped,
                    )
                )
            else:
                print(f"derive: draining {', '.join(artifacts)}", flush=True)
                for counts in drain(
                    pool,
                    artifacts=artifacts,
                    batch=args.batch,
                    lease=LEASE,
                    stop=stopped,
                ):
                    # Idle rounds repeat every second; report only rounds with work.
                    if any(outcomes["claimed"] for outcomes in counts.values()):
                        _report(counts)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        store.close()
