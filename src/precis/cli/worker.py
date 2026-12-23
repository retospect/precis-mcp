"""Run one Memory and Factory worker on this host."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from contextlib import ExitStack

from precis.cli._common import resolve_dsn
from precis.cli._worker_passes import PASSES, build_ref_passes
from precis.store import Store
from precis.utils.hostname import host_name
from precis.workers import run_loop, services
from precis.workers.registry import service_names_for_profile
from precis.workers.service_config import ServiceConfigResolver

log = logging.getLogger(__name__)


def add_parser(sub: argparse._SubParsersAction) -> None:
    """Expose the installed worker and its offline configuration check."""
    p = sub.add_parser(
        "worker",
        help="Run the worker services assigned to this machine.",
        description="PRECIS_WORKER_SERVICES selects installed jobs and services by name. "
        "An empty list runs heartbeat only. Leave it unset for an operator profile.",
    )
    p.add_argument(
        "--show-services",
        "--status",
        action="store_true",
        help="Validate the assigned services and print the plan without opening a database.",
    )
    p.add_argument("--once", action="store_true", help="Run one rotation and exit.")
    p.add_argument(
        "--batch-size", type=int, default=32, help="Maximum work items per pass."
    )
    p.add_argument(
        "--idle-seconds", type=float, default=2.0, help="Sleep between empty rotations."
    )
    p.add_argument(
        "--profile",
        choices=("system", "agent", "all"),
        default="system",
        help="Use a profile when no service list is configured.",
    )
    p.add_argument(
        "--only", choices=PASSES, action="append", help="Run just these passes."
    )
    p.add_argument("--skip", choices=PASSES, action="append", help="Omit these passes.")
    p.add_argument("--database-url", default=None, help="Override PRECIS_DATABASE_URL.")
    p.add_argument(
        "--migrate", action="store_true", help="Apply pending migrations at startup."
    )


def run(args: argparse.Namespace) -> None:
    """Top-level handler for ``precis worker``."""
    try:
        assignment = services.selected()
        if assignment is not None and (args.only or getattr(args, "skip", None)):
            raise ValueError("use PRECIS_WORKER_SERVICES without --only or --skip")
        if assignment is not None:
            selected = assignment.passes
        else:
            profile = args.only or service_names_for_profile(args.profile)
            selected = frozenset(profile).difference(args.skip or ())
            if not selected:
                raise ValueError("the worker selection has no passes")
        services.validate(selected, assignment)
        if getattr(args, "show_services", False):
            if assignment is None:
                raise ValueError("set PRECIS_WORKER_SERVICES first")
            print(json.dumps(assignment.describe(), sort_keys=True))
            return
    except ValueError as exc:
        print(f"worker: {exc}", file=sys.stderr)
        sys.exit(2)
    if args.batch_size <= 0:
        print("worker: --batch-size must be positive", file=sys.stderr)
        sys.exit(2)

    dsn = resolve_dsn(args.database_url)
    # Startup schema gate: refuse (or self-heal under --migrate /
    # PRECIS_AUTO_MIGRATE) when the packaged migrations are ahead of this
    # DB — before opening the pool.
    from precis.store.migrate import check_schema_at_startup

    check_schema_at_startup(dsn, auto_migrate=True if args.migrate else None)
    store = Store.connect(dsn)
    # Wire the secrets vault: bind the store so passes can vault.reveal(), and
    # scrub the DSN from env so the agent subprocesses this worker spawns
    # (plan_tick, sandbox, claude -p) don't inherit it (secrets-vault).
    from precis import secrets as _secrets

    _secrets.adopt_process_store(store)
    # Bind the same store for the full LLM interaction log (route_log, migration
    # 0061) so every dispatch() call this worker makes is captured. Best-effort;
    # dark until bound.
    from precis import route_log as _route_log

    _route_log.bind_store(store)
    # Bind the same store for the budget circuit breaker's rolling meter, so
    # this worker's expensive dispatches are gated by the global cap.
    from precis.budget import bind_store as _bind_budget_store

    _bind_budget_store(store)
    # Bind the same store for DB-resident settings (precis.settings) so
    # registered keys resolve through the DB tier, mirroring secrets.
    from precis import settings as _settings

    _settings.bind_store(store)
    # Attach the centralised DB log handler now that we have a
    # working DSN. The file handler the worker's parent process
    # already set up stays in place as the bootstrap + fallback
    # channel (the DB handler degrades to it on flush failure).
    # Migration 0015 introduced worker_logs; older DBs that haven't
    # been migrated will fail INSERTs gracefully via the demote
    # path, so unattended deploys to a fresh DB don't die at boot.
    _attach_db_log_handler(dsn)
    _record_boot_event(
        store,
        profile="assigned" if assignment is not None else args.profile,
        plan=assignment.describe()
        if assignment is not None
        else {"passes": sorted(selected)},
    )
    # Worker boot epoch (lease-epoch reclaim): mint + advertise THIS
    # process's generation NOW, before ref_passes ever registers — both
    # profiles pass through here, and a claim can happen seconds after boot,
    # well inside the heartbeat pass's 60s throttle window. Without this the
    # epoch-reclaim arm in executors/_common.py would see a stale/absent
    # boot_id for up to a minute post-restart.
    from precis.workers.heartbeat import advertise_boot_id_now

    try:
        advertise_boot_id_now(store)
    except Exception:
        log.warning("worker: boot_id advertise failed", exc_info=True)
    stack = ExitStack()
    service_threads: list[threading.Thread] = []
    service_stop = threading.Event()
    wake_thread: threading.Thread | None = None
    try:
        ref_passes = build_ref_passes(
            store, selected, once=args.once, dsn=dsn, stack=stack, stop=service_stop
        )
        resolver = ServiceConfigResolver(store, host_name())

        def pass_gate(service: str) -> bool:
            return service in selected and resolver.enabled(service, default_on=True)

        _install_signal_handlers(service_stop)
        if not args.once:
            if assignment and assignment.embedder:
                from precis.workers.local_services import start_local_services

                service_threads = start_local_services(store, host_name(), service_stop)
            if "heartbeat" in selected:
                from precis.workers.heartbeat import start_heartbeat_thread

                start_heartbeat_thread(dsn, should_stop=service_stop.is_set)
            if "wake_runner" in selected:
                from precis.workers.wake_runner import start_wake_thread

                wake_thread = start_wake_thread(
                    dsn,
                    batch_size=args.batch_size,
                    gate=pass_gate,
                    should_stop=service_stop.is_set,
                )
        run_loop(
            [],
            store,
            batch_size=args.batch_size,
            idle_seconds=args.idle_seconds,
            once=args.once,
            should_stop=service_stop.is_set,
            ref_passes=ref_passes,
            pass_gate=pass_gate,
        )
    finally:
        service_stop.set()
        for service_thread in service_threads:
            service_thread.join(timeout=45)
        if wake_thread is not None:
            wake_thread.join(timeout=5.0)
        from precis.utils.llm import local_serving

        stack.close()
        local_serving.release_process_holds()
        store.close()


def _record_boot_event(
    store: Store, *, profile: str, plan: dict[str, list[str]]
) -> None:
    """Write a single ``worker: started`` row to ``worker_logs`` — the
    DB's only restart/boot signal (without it a launchd/jetsam relaunch
    loop, the incident that orphaned plan_ticks for 1.5 days, was
    invisible: the post-restart log stream looks like steady state). The
    nursery's ``worker-restart`` detector counts these rows per
    ``(host, process)``.

    A **direct, synchronous INSERT**, deliberately NOT routed through
    the buffered :class:`BufferedDBLogHandler` — that handler can drop
    the single startup record before its first flush (a size-driven
    flush during the boot log burst can demote the batch to the file
    channel before the DB connection warms). Best-effort: a failed
    insert must not block startup. A distinct human-readable line also
    goes to file/stdout (different text, so never double-counted even
    if it also reaches the DB via the handler)."""
    from precis.utils.db_log_handler import _resolve_host_name, _resolve_process_name

    log.info("worker: starting (profile=%s pid=%d)", profile, os.getpid())
    try:
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO worker_logs "
                "(host, process, level, logger, message, payload) "
                "VALUES (%s, %s, 'INFO', 'precis.cli.worker', "
                "'worker: started', %s::jsonb)",
                (
                    _resolve_host_name(),
                    _resolve_process_name(),
                    json.dumps(
                        {
                            "event": "boot",
                            "pid": os.getpid(),
                            "profile": profile,
                            "services": plan,
                            # OS family (darwin/linux) so the nursery's
                            # worker-restart alert can tailor its diagnosis
                            # instead of guessing macOS/jetsam on a Linux host.
                            "platform": sys.platform,
                        }
                    ),
                ),
            )
            conn.commit()
    except Exception:
        log.warning("worker: failed to record boot event", exc_info=True)


def _attach_db_log_handler(dsn: str) -> None:
    """Attach the BufferedDBLogHandler to the root logger.

    Elevates the root level to ``PRECIS_LOG_LEVEL`` (default INFO) so
    worker pass summaries land in the table even though Python's default
    root level is WARNING. Delegates to :func:`precis.utils.db_log_handler.attach`.
    """
    from precis.utils.db_log_handler import attach

    attach(dsn, level=os.environ.get("PRECIS_LOG_LEVEL", "INFO"))


def _install_signal_handlers(stop: threading.Event) -> None:
    """Stop claims between batches and interrupt streaming model calls."""
    from precis.liveness import request_drain

    def _handler(signum: int, _frame: object) -> None:
        log.info(
            "worker: signal %d received; draining (batch ends, streams abort)",
            signum,
        )
        stop.set()
        request_drain()

    # SIGINT for interactive Ctrl-C; SIGTERM for systemd / docker
    # stop. We deliberately do NOT install SIGHUP — most operators
    # use it for "reload config" and we have no config to reload.
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


__all__ = ["add_parser", "run"]
