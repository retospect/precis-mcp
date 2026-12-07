"""``precis migrate`` — apply pending DB migrations.

Forward-only numbered SQL migrations live in
``precis/migrations/``. The :class:`precis.store.Migrator` computes
the pending set, this module's ``run`` applies (or just reports)
them.
Once ``core.record`` exists, the same command advances dispatch and host
modules, then refreshes their service grants. It never bootstraps that layout.
"""

from __future__ import annotations

import argparse

from precis.cli._common import resolve_dsn
from precis.utils.db import with_tcp_keepalive


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the ``migrate`` subparser on ``sub``.

    Returned for symmetry with the other subcommand modules;
    callers typically ignore the return value.
    """
    parser = sub.add_parser("migrate", help="Apply pending DB migrations.")
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override PRECIS_DATABASE_URL.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show pending migrations without applying.",
    )
    parser.add_argument(
        "--from-scratch",
        action="store_true",
        help=(
            "Ignore the baseline snapshot and replay every numbered "
            "migration. Default: a fresh DB loads migrations/baseline/"
            "schema.sql, then applies only the post-snapshot tail."
        ),
    )
    return parser


def run(args: argparse.Namespace) -> None:
    """Execute ``precis migrate`` against the resolved DSN.

    Source list: built-in precis migrations plus any plugin
    migrations advertised under the ``precis.migrations``
    entry-point group. Plugin failures are logged, not raised —
    one broken plugin must not block ``precis migrate``.
    """
    import psycopg
    from psycopg.conninfo import make_conninfo

    from precis.modules import grant_service_roles, host_modules
    from precis.port.runner import Runner as PortRunner
    from precis.port.runner import conninfo
    from precis.store.migrate import packaged_migrator
    from precis.store.ownership import owner_refusal

    dsn = resolve_dsn(getattr(args, "database_url", None))

    # A fresh DB bootstraps from the per-release baseline snapshot
    # unless --from-scratch forces a full replay (used by the
    # convergence test and by dump-schema itself). ``packaged_migrator``
    # is the same construction the startup schema gate uses, so
    # "pending" means one thing everywhere.
    m = packaged_migrator(dsn, use_baseline=not getattr(args, "from_scratch", False))
    pending = m.pending()

    # The module runner below also gets the keepalive target; wrapping twice is idempotent.
    target = with_tcp_keepalive(make_conninfo(conninfo(dsn), connect_timeout=15))
    with psycopg.connect(
        with_tcp_keepalive(target), autocommit=True, connect_timeout=15
    ) as connection:
        has_core = PortRunner._exists(connection, "core.record")
        # Check even when only module migrations or renewed grants are needed.
        if not args.dry_run and (pending or has_core):
            refusal = owner_refusal(
                connection, "public._migrations", purpose="precis migrate"
            )
            if refusal is not None:
                raise SystemExit(f"migrate: {refusal} Nothing was applied.")

        if has_core:
            from mcp_dispatch_pg.migrate import Runner as CoreRunner

            modules = CoreRunner(host_modules())

        if args.dry_run:
            module_pending = (
                [s.migration for s in modules.status(target) if not s.applied]
                if has_core
                else []
            )
            if not pending and not module_pending:
                print("migrate: nothing to apply")
                return
            if pending:
                print(f"migrate: would apply {len(pending)} migration(s):")
                for plugin, version in pending:
                    print(f"  - {plugin}/{version}")
            for migration in module_pending:
                print(
                    f"migration {migration.module}/{migration.version:04d}_{migration.name}: pending"
                )
            return

        if pending:
            applied = m.apply_all()
            print(f"migrate: applied {len(applied)} migration(s):")
            for plugin, version in applied:
                print(f"  - {plugin}/{version}")
        else:
            print("migrate: nothing to apply")

        if has_core:
            for migration in modules.migrate(target):
                print(
                    f"migration {migration.module}/{migration.version:04d}_{migration.name}: applied"
                )
            grant_service_roles(connection)
            print("migrate: service roles granted on core, job")


__all__ = ["add_parser", "run"]
