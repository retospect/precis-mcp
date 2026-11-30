"""Forward-only SQL migration runner (sync, psycopg 3).

Reads ``*.sql`` files from one or more migration sources, applies any
whose ``(plugin, version)`` pair isn't already in the ``_migrations``
ledger, records the version + checksum on success. Each migration
runs in its own transaction; a lock wait that loses to live traffic
(lock_timeout/deadlock) retries the whole file a bounded number of
times before failing (gr511981).

Versioning: filename without ``.sql`` extension. Filenames must sort
correctly (e.g. ``0001_initial.sql``, ``0002_add_xxx.sql``). The
``plugin`` namespace disambiguates: ``precis`` and ``precis_dft``
can both ship a ``0001_*.sql`` without collision.

Refuses to run if a previously-applied migration's checksum no
longer matches its file (someone edited a sealed migration —
forward-only exists because deployed DBs already ran the old bytes;
editing history desyncs them silently, so a new file is the only fix).
Disposable test databases opt out of that refusal via
``apply_all(rebuild_on_checksum_mismatch=True)``: ledger drift — an
edited draft's checksum, or an applied version no file provides after
a renumber — drops every user object and replays from scratch, the
in-DB equivalent of recreating the test-db container (gr479991).

Dual-track baseline: on a truly-fresh DB (no ``_migrations`` table)
the runner loads ``migrations/baseline/schema.sql`` — the chain
compiled to one file, self-stamping the ledger — then applies only
the post-snapshot tail; existing DBs migrate forward as always. The
snapshot is a generated release artifact: regenerate via
``scripts/bump`` / ``precis db dump-schema``, never by hand.

Plugin migrations are discovered via the ``precis.migrations``
entry-point group. Each entry resolves to a directory containing
the plugin's ``*.sql`` files. Failure isolation mirrors
``precis.dispatch._load_plugins``: one broken plugin must not brick
``precis migrate``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import psycopg
from psycopg.errors import (
    DeadlockDetected,
    LockNotAvailable,
    UndefinedColumn,
    UndefinedTable,
)

from precis.utils.db import with_tcp_keepalive
from precis.utils.db_retry import retry_locked
from precis.utils.env import env_flag

log = logging.getLogger(__name__)

#: Entry-point group third-party plugins use to advertise their
#: migrations. Each entry resolves to a string ``"pkg.subpkg"`` —
#: the plugin's migrations directory is the resolved package's
#: filesystem path.
MIGRATIONS_PLUGIN_GROUP = "precis.migrations"

#: The plugin name under which the in-tree precis migrations are
#: recorded. Old rows (predating the ``plugin`` column) are
#: backfilled with this value by the column DEFAULT in
#: ``0023_migrations_plugin.sql``.
PRECIS_PLUGIN_NAME = "precis"


class MigrationChecksumMismatch(RuntimeError):
    """A sealed migration's file no longer matches the ledger.

    Raised by :meth:`Migrator.apply_all` when a ``(plugin, version)``
    recorded in ``_migrations`` has a different checksum on disk —
    the forward-only refusal. A ``RuntimeError`` subclass so existing
    catches keep working.
    """


class MigrationLockContention(RuntimeError):
    """A migration exhausted its bounded lock-acquisition attempts.

    Raised by :meth:`Migrator.apply_all` when a file's lock waits lose to
    live traffic on every retry — the message names the contended lock and
    whoever currently holds it, so the deploy log doubles as the diagnosis
    (gr511981: probing by hand was half-blind).
    """


#: Total attempts per migration file while its lock waits lose to live
#: traffic (gr511981: 0235 took ACCESS EXCLUSIVE on five hot tables and
#: kept losing to ordinary agent_rw readers under its own 10 s bound).
#: Each attempt is a fresh transaction, so an aborted apply replays
#: cleanly.
MIGRATION_LOCK_ATTEMPTS = 6

#: Per-attempt bound on any single lock acquisition inside a migration:
#: ``SET LOCAL lock_timeout`` at the top of the apply transaction —
#: replaces the previous unbounded ``lock_timeout = 0``, which traded a
#: single unkillable wait for silence about what it was waiting on. A
#: file's own ``SET LOCAL lock_timeout`` later in its body (the
#: 0214/0235 '10s' pattern) overrides this for the rest of that attempt.
#: Only the ACQUISITION wait is bounded — statement_timeout stays 0, so a
#: lock once held may still run a long backfill.
MIGRATION_LOCK_TIMEOUT_S = 30

#: Backoff between attempts — exponential with full jitter via
#: :func:`retry_locked` (``base * 2**attempt`` capped at ``max``), so a
#: contending deploy and the live fleet don't re-collide in lockstep.
#:
#: Worst case per file ≈ 6 × 30 s of lock waiting + ≤60 s of backoff
#: (~240 s) before the apply gives up and names the lock — where the old
#: ``lock_timeout = 0`` could sit silent behind one holder for hours.
MIGRATION_LOCK_RETRY_BASE_S = 2.0
MIGRATION_LOCK_RETRY_MAX_S = 30.0


class MigrationSource(NamedTuple):
    """One plugin's contribution to the migration ledger.

    ``plugin`` is the namespace recorded into ``_migrations.plugin``;
    ``dir`` is the directory whose ``*.sql`` files belong to that
    plugin. The in-tree source is
    ``MigrationSource("precis", <package dir>/migrations)``.
    """

    plugin: str
    dir: Path


class SchemaStatus(NamedTuple):
    """``_migrations`` ledger vs the packaged files, for the startup gate.

    ``pending``: ``(plugin, version)`` files not yet applied — exactly
    what ``precis migrate --dry-run`` would print. ``ahead``: applied
    rows for a *discovered* plugin that sort past that plugin's packaged
    head version — the rolling-deploy signature "a newer build migrated
    this DB". Rows a plugin legitimately lacks (archived or renumbered
    migrations, ``migrations/archive/``) sort *below* its head and are
    ignored, as are rows for plugins this install doesn't ship at all —
    there is no file set to compare them against.
    """

    pending: list[tuple[str, str]]
    ahead: list[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class MigrationFile:
    plugin: str
    version: str
    path: Path
    sql: str
    checksum: str


def _entry_points(group: str) -> list[Any]:
    """Indirection wrapper around ``importlib.metadata.entry_points``.

    Mirrors the pattern in :mod:`precis.workers.job_types` and
    :mod:`precis.dispatch` so tests can patch this single function
    to inject fake plugin sources without setting up a real wheel
    install.
    """
    from importlib.metadata import entry_points

    return list(entry_points(group=group))


def _load_migrations(source: MigrationSource) -> list[MigrationFile]:
    """Read all ``*.sql`` files from one source, sorted by filename.

    Each file is tagged with the source's plugin so the apply loop
    knows which ``_migrations.plugin`` value to record.
    """
    if not source.dir.is_dir():
        raise FileNotFoundError(
            f"migrations directory not found: {source.dir} (plugin={source.plugin!r})"
        )

    files: list[MigrationFile] = []
    for path in sorted(source.dir.glob("*.sql")):
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        files.append(
            MigrationFile(
                plugin=source.plugin,
                version=path.stem,
                path=path,
                sql=sql,
                checksum=checksum,
            )
        )
    return files


def _has_plugin_column(conn: psycopg.Connection) -> bool:
    """Return True once 0023_migrations_plugin has applied.

    Used by the apply loop to switch INSERT shape mid-bootstrap
    on a fresh database. Pre-0023 the column doesn't exist and
    inserts must omit it; post-0023 the column is mandatory.
    """
    try:
        conn.execute("SELECT plugin FROM public._migrations LIMIT 0").fetchall()
    except (UndefinedColumn, UndefinedTable):
        conn.rollback()
        return False
    return True


def _applied_versions(
    conn: psycopg.Connection,
) -> dict[tuple[str, str], str]:
    """Return ``{(plugin, version): checksum}`` from ``_migrations``.

    Empty dict if the table doesn't exist (fresh database). Handles
    three states gracefully:

    1. No table at all — return ``{}``.
    2. Table exists but ``plugin`` column doesn't (pre-0023 schema):
       fall back to the old shape, tag every row with
       ``PRECIS_PLUGIN_NAME``.
    3. Both table and column exist (post-0023 — the common case):
       read directly.

    Uses the schema-qualified ``public._migrations`` — a pg_dump
    migration body can set ``search_path = ''`` mid-apply, which
    leaves later bare references unresolved.
    """
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT plugin, version, checksum FROM public._migrations")
            rows = cur.fetchall()
        return {(r[0], r[1]): r[2] for r in rows}
    except UndefinedColumn:
        conn.rollback()
        # Pre-0023 schema: table exists but plugin column doesn't.
        # Fall through to the legacy SELECT.
    except UndefinedTable:
        conn.rollback()
        return {}

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version, checksum FROM public._migrations")
            rows = cur.fetchall()
    except UndefinedTable:
        conn.rollback()
        return {}
    return {(PRECIS_PLUGIN_NAME, r[0]): r[1] for r in rows}


def _is_fresh_db(conn: psycopg.Connection) -> bool:
    """True when the ``public._migrations`` ledger table does not exist.

    A truly-fresh database (no schema yet) is the only state where
    loading a baseline snapshot is safe: a DB that already has the
    ledger has a migration history to advance, not replace.
    """
    row = conn.execute(
        "SELECT to_regclass('public._migrations') IS NOT NULL"
    ).fetchone()
    return not (row and row[0])


#: The disposable-database guard (gr517938). Every database the test
#: harness destroys and rebuilds is the ``precis_test`` template or a
#: ``precis_test_<uuid>`` session clone, so the name is the line a
#: mis-pointed ``PRECIS_TEST_PG_URL`` cannot cross.
_DISPOSABLE_DB_PREFIX = "precis_test"


def assert_disposable_database(conn: psycopg.Connection) -> str:
    """Return the database name, or raise when it isn't ``precis_test*``.

    The rebuild/drop paths (``rebuild_on_checksum_mismatch`` and the
    conftest drop helpers) wipe every user object verbatim against
    whatever DSN they were handed — before this guard a test URL pointed
    at a real database would destroy it. Shared by the migrator and the
    test harness so both enforce the same line.
    """
    row = conn.execute("SELECT current_database()").fetchone()
    db = str(row[0]) if row else ""
    if not db.startswith(_DISPOSABLE_DB_PREFIX):
        raise RuntimeError(
            f"refusing destructive rebuild/drop on database {db!r} — only "
            f"disposable {_DISPOSABLE_DB_PREFIX}* databases may be wiped; "
            "check the DSN (PRECIS_TEST_PG_URL) or reset a test database "
            "per docs/runbooks/reset-test-db.md"
        )
    return db


def _drop_user_objects(conn: psycopg.Connection) -> None:
    """Drop every non-extension user object, for a from-scratch replay.

    The in-DB equivalent of recreating a disposable database
    (``compose down -v`` then a fresh start): every non-system schema
    is dropped wholesale (``vault`` & co.), and ``public`` loses every
    user-owned relation, type and function. Extension members are
    kept — pgvector's types/operators live in ``public`` and
    recreating an extension needs a superuser the test role may not
    have — identified by their ``pg_depend`` ``deptype='e'`` rows.
    """
    with conn.cursor() as cur:
        schemas = [
            name
            for (name,) in cur.execute(
                "SELECT nspname FROM pg_namespace n "
                "WHERE nspname !~ '^pg_' "
                "  AND nspname NOT IN ('public', 'information_schema') "
                "  AND NOT EXISTS ("
                "    SELECT 1 FROM pg_depend d "
                "    WHERE d.objid = n.oid AND d.deptype = 'e'"
                "  )"
            ).fetchall()
        ]
        for name in schemas:
            cur.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        for relkind, drop_kw in (
            ("v", "VIEW"),
            ("m", "MATERIALIZED VIEW"),
            ("r", "TABLE"),
            ("p", "TABLE"),
            ("f", "FOREIGN TABLE"),
            ("S", "SEQUENCE"),
        ):
            names = [
                name
                for (name,) in cur.execute(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = %s "
                    "  AND NOT EXISTS ("
                    "    SELECT 1 FROM pg_depend d "
                    "    WHERE d.objid = c.oid AND d.deptype = 'e'"
                    "  )",
                    (relkind,),
                ).fetchall()
            ]
            for name in names:
                cur.execute(f'DROP {drop_kw} IF EXISTS "{name}" CASCADE')
        for (name,) in cur.execute(
            "SELECT t.typname FROM pg_type t "
            "JOIN pg_namespace n ON n.oid = t.typnamespace "
            "WHERE n.nspname = 'public' AND t.typtype IN ('e', 'd') "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM pg_depend d "
            "    WHERE d.objid = t.oid AND d.deptype = 'e'"
            "  )"
        ).fetchall():
            cur.execute(f'DROP TYPE IF EXISTS "{name}" CASCADE')
        for (sig,) in cur.execute(
            "SELECT format('%I.%I(%s)', n.nspname, p.proname, "
            "pg_get_function_identity_arguments(p.oid)) "
            "FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.prokind = 'f' "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM pg_depend d "
            "    WHERE d.objid = p.oid AND d.deptype = 'e'"
            "  )"
        ).fetchall():
            # Schema-qualified identity signature: each overload is
            # named unambiguously (file_gripe_readonly has two), and
            # nothing a search_path could shadow resolves in our place.
            cur.execute(f"DROP FUNCTION IF EXISTS {sig} CASCADE")


# Backcompat: callers built the runner with a single directory.
# Keep that path working so the CLI can land the plugin discovery
# change without ripple.
_LegacyDir = Path
_Sources = list[MigrationSource]


class Migrator:
    """Forward-only migration runner.

    Two construction shapes for backcompat:

    - ``Migrator(dsn, migrations_dir)`` — legacy single-source.
      Equivalent to ``Migrator(dsn, [MigrationSource("precis", migrations_dir)])``.
    - ``Migrator(dsn, sources=[MigrationSource(...)])`` — explicit
      multi-source path used by ``cli/migrate.py`` once plugin
      discovery lands.

    Use :meth:`discover_sources` to build the source list including
    plugin migrations advertised via the ``precis.migrations`` entry
    point group.
    """

    def __init__(
        self,
        dsn: str,
        sources_or_dir: _Sources | _LegacyDir,
        *,
        baseline: Path | None = None,
    ) -> None:
        self.dsn = dsn
        if isinstance(sources_or_dir, Path):
            self.sources: list[MigrationSource] = [
                MigrationSource(PRECIS_PLUGIN_NAME, sources_or_dir)
            ]
        else:
            self.sources = list(sources_or_dir)
        # Optional per-release baseline snapshot. When set and the
        # target DB is truly fresh, :meth:`apply_all` loads this single
        # file (which self-stamps the ``_migrations`` ledger) instead of
        # replaying the whole numbered chain, then applies any migrations
        # added since the snapshot as a normal tail. ``None`` (the
        # default, and what the test fixtures use) keeps the historical
        # full-replay behaviour, which is also the from-scratch reference
        # the baseline is validated against.
        self.baseline = baseline if (baseline and baseline.exists()) else None

    @classmethod
    def discover_sources(cls, builtin_dir: Path) -> list[MigrationSource]:
        """Compose the source list: built-in first, then plugins.

        ``builtin_dir`` is the precis-core migrations dir (the
        ``src/precis/migrations/`` shipped with this package).
        Plugin sources come from the ``precis.migrations``
        entry-point group; each entry resolves to a module name
        whose package directory is the plugin's migration root.

        Plugin discovery failures are logged, not raised. A broken
        plugin must not block ``precis migrate``.
        """
        sources: list[MigrationSource] = [
            MigrationSource(PRECIS_PLUGIN_NAME, builtin_dir)
        ]
        try:
            eps = _entry_points(MIGRATIONS_PLUGIN_GROUP)
        except Exception as exc:  # defensive
            log.warning("precis.migrations discovery failed: %s", exc)
            return sources

        for ep in eps:
            name = getattr(ep, "name", "<unknown>")
            try:
                resolved = ep.load()
            except Exception as exc:
                log.warning(
                    "precis.migrations plugin %r failed to load (%s): %s",
                    name,
                    type(exc).__name__,
                    exc,
                )
                continue
            try:
                dir_path = _resolve_to_dir(resolved)
            except Exception as exc:
                log.warning(
                    "precis.migrations plugin %r could not resolve "
                    "to a directory (%s): %s",
                    name,
                    type(exc).__name__,
                    exc,
                )
                continue
            if dir_path is None:
                log.warning(
                    "precis.migrations plugin %r resolved to a non-directory; skipping",
                    name,
                )
                continue
            # Use the EP name as the plugin namespace by default;
            # this matches the convention "the plugin name in
            # pyproject.toml's entry-point key is the migration
            # namespace".
            sources.append(MigrationSource(name, dir_path))
        return sources

    def applied_versions(self) -> list[tuple[str, str]]:
        """Return sorted ``(plugin, version)`` pairs for applied
        migrations. Stable order for diffing across runs."""
        with psycopg.connect(with_tcp_keepalive(self.dsn)) as conn:
            applied = _applied_versions(conn)
        return sorted(applied)

    def pending(self) -> list[tuple[str, str]]:
        """Return ``(plugin, version)`` pairs not yet applied.

        On a fresh DB with a baseline configured, the versions the
        baseline would self-stamp are treated as already applied, so the
        report reflects the post-snapshot tail :meth:`apply_all` will
        actually run — not the whole chain.
        """
        return self.schema_status().pending

    def schema_status(self) -> SchemaStatus:
        """Pending and ahead-of-package migrations in one ledger read.

        ``pending`` is what :meth:`apply_all` would run (baseline-aware,
        same as :meth:`pending`). ``ahead`` is the startup gate's
        rolling-deploy check (:func:`check_schema_at_startup`) — see
        :class:`SchemaStatus` for what counts.
        """
        with psycopg.connect(with_tcp_keepalive(self.dsn)) as conn:
            applied = _applied_versions(conn)
            if self.baseline is not None and _is_fresh_db(conn):
                from precis.store.schema_dump import parse_baseline_ledger

                baked = parse_baseline_ledger(self.baseline.read_text(encoding="utf-8"))
                for version, checksum in baked:
                    applied.setdefault((PRECIS_PLUGIN_NAME, version), checksum)
        applied_keys = set(applied)
        pending: list[tuple[str, str]] = []
        known: set[tuple[str, str]] = set()
        head: dict[str, str] = {}
        for source in self.sources:
            try:
                files = _load_migrations(source)
            except FileNotFoundError as exc:
                # Same isolation as apply_all: a plugin whose migrations
                # dir vanished warns and skips, never bricks the caller —
                # here that means a daemon's startup gate.
                log.warning(
                    "precis.migrations plugin %r dir missing: %s",
                    source.plugin,
                    exc,
                )
                continue
            for f in files:
                key = (f.plugin, f.version)
                known.add(key)
                if f.version > head.get(f.plugin, ""):
                    head[f.plugin] = f.version
                if key not in applied_keys:
                    pending.append(key)
        ahead = sorted(
            (p, v)
            for (p, v) in applied_keys
            if (p, v) not in known and p in head and v > head[p]
        )
        return SchemaStatus(pending, ahead)

    def _load_baseline(self, conn: psycopg.Connection) -> None:
        """Load the baseline snapshot into a fresh DB in one transaction.

        The snapshot is a ``pg_dump``-shaped file (schema + seed data +
        a synthesised ``_migrations`` COPY block), so it goes through the
        same ``_execute_dump_sql`` driver the numbered migrations use.
        ``search_path`` is reset afterwards because the dump body sets it
        to ``''`` for the session.
        """
        assert self.baseline is not None
        sql = self.baseline.read_text(encoding="utf-8")
        log.info("bootstrapping fresh DB from baseline %s", self.baseline)
        with conn.transaction():
            with conn.cursor() as cur:
                # Same defensive neutralisation as the per-migration loop in
                # apply_all: a fresh-DB rebuild runs the baseline COPY/DDL as
                # agent_rw, which (via the postgres ansible role) already
                # carries statement_timeout / lock_timeout defaults by the time
                # migrate runs. A large baseline load could legitimately exceed
                # them, so scope them off for the duration of the load.
                cur.execute(
                    "SET LOCAL statement_timeout = 0; "
                    "SET LOCAL lock_timeout = 0; "
                    "SET LOCAL idle_in_transaction_session_timeout = 0"
                )
                _execute_dump_sql(cur, sql)
        conn.execute("RESET search_path")

    def apply_all(
        self, *, rebuild_on_checksum_mismatch: bool = False
    ) -> list[tuple[str, str]]:
        """Apply every pending migration. Returns the
        ``(plugin, version)`` pairs newly applied during this call.

        Within a single source, files apply in version-name order.
        Across sources, the built-in ``precis`` source runs first
        so its core schema is in place before any plugin touches
        it; remaining sources run in the order returned by
        :meth:`discover_sources` (which is the order plugins
        appear in ``importlib.metadata.entry_points``).

        ``rebuild_on_checksum_mismatch=True`` is the disposable-DB
        escape hatch the test suite uses (gr479991): instead of
        refusing, ledger drift — a checksum mismatch, or an applied
        ``(plugin, version)`` no discovered file provides after a
        draft was renumbered — drops every user object
        (:func:`_drop_user_objects`) and replays the whole chain.
        Never pass it on a database holding real data: the refusal
        is what forward-only is for.
        """
        all_files: list[MigrationFile] = []
        for source in self.sources:
            try:
                all_files.extend(_load_migrations(source))
            except FileNotFoundError as exc:
                log.warning(
                    "precis.migrations plugin %r dir missing: %s",
                    source.plugin,
                    exc,
                )

        if not all_files:
            return []

        newly_applied: list[tuple[str, str]] = []

        # autocommit=True is load-bearing: under autocommit=False
        # the very first SELECT (or _applied_versions' fallback
        # rollback) puts us in an implicit transaction, and
        # ``with conn.transaction()`` then downgrades to a
        # SAVEPOINT. If the migration SQL aborts, the savepoint
        # disappears and the context-manager exit raises
        # ``InvalidSavepointSpecification`` — masking the real SQL
        # error. With autocommit=True, ``conn.transaction()`` issues
        # a real BEGIN/COMMIT and surfaces any inner exception
        # directly.
        with psycopg.connect(with_tcp_keepalive(self.dsn), autocommit=True) as conn:
            if rebuild_on_checksum_mismatch:
                # The flag licenses wiping every user object — refuse on
                # anything not named precis_test* before touching a row
                # (gr517938). A mis-pointed DSN fails here, not post-drop.
                assert_disposable_database(conn)
            # Per-release baseline bootstrap: on a truly-fresh DB (no
            # ``_migrations`` table yet) load the snapshot in one shot
            # instead of replaying the chain. The snapshot ships a
            # ``_migrations`` COPY block, so after this load the ledger
            # is stamped to the baked-in head and the loop below applies
            # only the post-snapshot tail. A non-fresh DB skips this
            # entirely and migrates forward as always.
            if self.baseline is not None and _is_fresh_db(conn):
                self._load_baseline(conn)

            applied = _applied_versions(conn)
            has_plugin_col = _has_plugin_column(conn)

            # Integrity check on already-applied migrations.
            drift = next(
                (
                    f"checksum mismatch for already-applied migration "
                    f"{f.plugin}/{f.version!r}: file has "
                    f"{f.checksum[:12]}, DB has "
                    f"{applied[(f.plugin, f.version)][:12]}"
                    for f in all_files
                    if (f.plugin, f.version) in applied
                    and applied[(f.plugin, f.version)] != f.checksum
                ),
                None,
            )
            if drift is None and rebuild_on_checksum_mismatch:
                # A renumbered or removed draft leaves an applied
                # (plugin, version) no file provides. Only rows from
                # plugins whose migrations dir resolved this run count —
                # a missing plugin dir says nothing about drift, and
                # archived migrations legitimately orphan rows in real
                # databases.
                file_keys = {(f.plugin, f.version) for f in all_files}
                discovered = {s.plugin for s in self.sources if s.dir.is_dir()}
                drift = next(
                    (
                        f"applied migration {p}/{v!r} has no file "
                        "(renumbered or removed since it was applied)"
                        for p, v in sorted(applied)
                        if p in discovered and (p, v) not in file_keys
                    ),
                    None,
                )
            if drift is not None:
                if not rebuild_on_checksum_mismatch:
                    raise MigrationChecksumMismatch(
                        f"{drift}. Refusing to run — sealed migrations "
                        "must not be edited. On a disposable test "
                        "database the fix is a rebuild — "
                        "docs/runbooks/reset-test-db.md."
                    )
                log.warning(
                    "%s — dropping all user objects and replaying "
                    "%d migration file(s) (disposable-DB rebuild)",
                    drift,
                    len(all_files),
                )
                _drop_user_objects(conn)
                if self.baseline is not None and _is_fresh_db(conn):
                    self._load_baseline(conn)
                applied = _applied_versions(conn)
                has_plugin_col = _has_plugin_column(conn)

            for f in all_files:
                key = (f.plugin, f.version)
                if key in applied:
                    continue
                log.info("applying migration %s/%s", f.plugin, f.version)
                _apply_retried(conn, f, has_plugin_col)
                # A pg_dump-style migration body (0001) runs
                # ``set_config('search_path', '', false)`` which
                # persists on this shared connection for the SESSION,
                # not just the transaction. Subsequent hand-written
                # migrations use bare table names (``chunks``,
                # ``relations``, …) and would fail to resolve them
                # ("relation chunks does not exist") on a fresh full
                # apply. RESET restores the connection's startup
                # default (``"$user", public``) between migrations so
                # each forward migration starts from a sane
                # search_path.
                conn.execute("RESET search_path")
                # 0023 itself adds the plugin column. After it
                # applies, switch the INSERT shape so subsequent
                # rows carry an explicit plugin value.
                if not has_plugin_col:
                    has_plugin_col = _has_plugin_column(conn)
                newly_applied.append(key)
                log.info("  applied %s/%s ok", f.plugin, f.version)

        return newly_applied


# ---------------------------------------------------------------------------
# Startup schema gate (pip-upgrade safety)
# ---------------------------------------------------------------------------

#: Session-advisory-lock key serializing startup auto-migrates: ASCII
#: ``"automigr"`` mapped into signed bigint, the codebase's key convention
#: (e.g. ``workers/openalex_enrich.py::_LOCK_KEY``). Fixed so every
#: auto-migrating process on this DB contends for the SAME lock.
AUTO_MIGRATE_LOCK_KEY = 0x6175_746F_6D69_6772 - 2**63  # "automigr"

#: How long a second auto-migrator waits on the advisory lock before
#: re-checking and giving up. Generous — the holder may be mid
#: baseline-load on a fresh DB.
AUTO_MIGRATE_LOCK_WAIT_S = 300.0


def packaged_migrator(dsn: str, *, use_baseline: bool = True) -> Migrator:
    """The :class:`Migrator` ``precis migrate`` runs for this install.

    Built-in ``src/precis/migrations`` plus every source advertised
    under the ``precis.migrations`` entry-point group; baseline-aware
    unless ``use_baseline=False`` (the CLI's ``--from-scratch``).
    Shared by the ``migrate`` subcommand and :func:`check_schema_at_startup`
    so "pending" never means two different things.
    """
    from precis.store.schema_dump import baseline_path

    builtin_dir = Path(__file__).resolve().parent.parent / "migrations"
    baseline = baseline_path(builtin_dir) if use_baseline else None
    return Migrator(dsn, Migrator.discover_sources(builtin_dir), baseline=baseline)


#: Valid values for ``PRECIS_SCHEMA_GATE`` / the ``schema.gate`` setting.
SCHEMA_GATE_MODES = ("refuse", "warn", "off")


def _schema_gate_mode() -> str:
    """Resolve the startup gate mode: ``refuse`` (default) | ``warn`` | ``off``.

    Read through ``settings.get_str("schema.gate")`` — the settings store is
    never bound this early in boot, so effectively env
    (``PRECIS_SCHEMA_GATE``) → default ``refuse``. An unrecognised value is
    a boot error, not a silent fall-back: a typo'd mode must not quietly
    become ``refuse`` *or* ``warn``.
    """
    from precis import settings

    raw = (settings.get_str("schema.gate") or "refuse").strip().lower()
    if raw not in SCHEMA_GATE_MODES:
        print(
            f"precis: PRECIS_SCHEMA_GATE={raw!r} is invalid — expected one "
            f"of: {', '.join(SCHEMA_GATE_MODES)}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return raw


def check_schema_at_startup(
    dsn: str | None,
    *,
    auto_migrate: bool | None = None,
    migrator: Migrator | None = None,
    lock_wait_seconds: float = AUTO_MIGRATE_LOCK_WAIT_S,
) -> None:
    """Refuse (or self-heal) when the DB is behind this package's migrations.

    Called during startup by the long-running entrypoints —
    ``precis serve`` (all transports), ``precis web``, ``precis worker``,
    and the ingest watcher, or before the alertmanager receiver first uses
    the DB. This keeps a ``pip install -U`` from silently running new code
    on an old schema.
    One-shot subcommands and ``precis migrate`` itself never call it.

    * ``PRECIS_SKIP_SCHEMA_CHECK`` truthy → loud warning, return.
      Emergency / read-only-diagnosis escape hatch; deliberately
      env-only — a DB-resident flag would be unreadable exactly when the
      DB is the problem.
    * ``PRECIS_SCHEMA_GATE`` selects the mode (:func:`_schema_gate_mode`):
      ``refuse`` (default), ``warn`` (one loud warning on pending, then
      boot — for read-mostly clients of a DB another host migrates, like
      the session MCP), or ``off`` (same as the skip env var). An invalid
      value is a boot error. ``auto_migrate`` still wins over ``warn``.
    * DB *ahead* of the package (a rolling-deploy peer applied
      migrations this build doesn't ship) → warning, continue. Older
      workers must keep running.
    * ``pending`` empty → return. One ledger read, no writes.
    * auto-migrate on → serialized under advisory lock
      :data:`AUTO_MIGRATE_LOCK_KEY`: re-check pending *under* the lock
      (a concurrent starter may have finished), apply via the normal
      migrate path, log what ran. Wait bounded by ``lock_wait_seconds``;
      on timeout one last re-check decides.
    * otherwise → one refusal line on stderr + ``SystemExit(1)``.

    ``auto_migrate=None`` resolves the flag from
    ``settings.get_bool("schema.auto_migrate")`` — the settings store is
    never bound this early in boot, so effectively env
    (``PRECIS_AUTO_MIGRATE``) → default off. An explicit bool (the
    ``--migrate`` flag) wins outright. ``migrator`` is a test seam; the
    default is :func:`packaged_migrator`, identical to ``precis migrate``.
    """
    if not dsn:
        return
    if env_flag("PRECIS_SKIP_SCHEMA_CHECK"):
        log.warning(
            "PRECIS_SKIP_SCHEMA_CHECK is set — skipping the startup schema "
            "check; this process may run against an unmigrated database "
            "(emergency escape hatch)"
        )
        return
    gate = _schema_gate_mode()
    if gate == "off":
        log.warning(
            "PRECIS_SCHEMA_GATE=off — skipping the startup schema check; "
            "this process may run against an unmigrated database"
        )
        return

    m = migrator if migrator is not None else packaged_migrator(dsn)
    status = m.schema_status()
    if status.ahead:
        plugin, version = status.ahead[0]
        log.warning(
            "database is %d migration(s) AHEAD of this package (first: "
            "%s/%s) — a newer build migrated this DB; continuing anyway",
            len(status.ahead),
            plugin,
            version,
        )
    if not status.pending:
        return

    if auto_migrate is None:
        from precis import settings

        auto_migrate = bool(settings.get_bool("schema.auto_migrate"))

    if not auto_migrate:
        plugin, version = status.pending[0]
        if gate == "warn":
            log.warning(
                "database is %d migration(s) behind this package (first "
                "pending: %s/%s); serving anyway (PRECIS_SCHEMA_GATE=warn)",
                len(status.pending),
                plugin,
                version,
            )
            return
        print(
            f"precis: database is {len(status.pending)} migration(s) behind "
            f"this package (first pending: {plugin}/{version}); "
            "run `precis migrate`",
            file=sys.stderr,
        )
        raise SystemExit(1)

    from precis.store.advisory import xact_advisory_lock

    log.warning(
        "auto-migrate: %d pending migration(s); taking advisory lock",
        len(status.pending),
    )
    with xact_advisory_lock(
        dsn, AUTO_MIGRATE_LOCK_KEY, wait_seconds=lock_wait_seconds
    ) as acquired:
        if not acquired:
            log.warning(
                "auto-migrate: advisory lock not acquired within %.0fs — "
                "another startup is presumably mid-migration; re-checking",
                lock_wait_seconds,
            )
            if not m.schema_status().pending:
                return
            print(
                "precis: auto-migrate lock wait exceeded "
                f"{lock_wait_seconds:.0f}s and migrations are still "
                "pending — run `precis migrate` or restart to retry",
                file=sys.stderr,
            )
            raise SystemExit(1)
        # Re-check under the lock: a concurrently-started process may
        # already have applied everything.
        still_pending = m.schema_status().pending
        if not still_pending:
            log.info(
                "auto-migrate: a concurrent starter already applied the "
                "pending migrations; continuing"
            )
            return
        applied = m.apply_all()
        log.warning(
            "auto-migrate: applied %d migration(s): %s",
            len(applied),
            ", ".join(f"{p}/{v}" for p, v in applied),
        )


def _resolve_to_dir(resolved: Any) -> Path | None:
    """Resolve an entry-point's loaded object to a migrations dir.

    Accepts:
    - A ``str`` or ``Path`` — used as a filesystem path directly.
    - A module — the directory containing the module's
      ``__init__.py`` is the migrations root.
    - A callable returning one of the above — useful for plugins
      that compose a path at discovery time.

    Returns ``None`` if the resolved value isn't a directory after
    coercion. Callers log and skip.
    """
    if callable(resolved) and not hasattr(resolved, "__path__"):
        resolved = resolved()

    if isinstance(resolved, (str, Path)):
        path = Path(resolved)
        return path if path.is_dir() else None

    # Module-like object: take its package directory.
    package_path = getattr(resolved, "__path__", None)
    if package_path is None:
        # Maybe a regular module with __file__.
        file_attr = getattr(resolved, "__file__", None)
        if file_attr is None:
            return None
        candidate = Path(file_attr).parent
        return candidate if candidate.is_dir() else None

    # __path__ is iterable; take the first entry. Plugins are
    # expected to be regular packages, not namespace packages with
    # multiple roots.
    paths: Iterable[str] = package_path
    for entry in paths:
        candidate = Path(entry)
        if candidate.is_dir():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Lock-contention retry (gr511981)
# ---------------------------------------------------------------------------

_LOCK_TABLE_RE = re.compile(
    r"LOCK\s+TABLE\s+(?:ONLY\s+)?([A-Za-z0-9_.,\s\"]+?)\s+IN\s+([A-Z ]+?)\s*MODE\b",
    re.IGNORECASE,
)

_SET_LOCK_TIMEOUT_RE = re.compile(
    r"SET\s+LOCAL\s+lock_timeout\s*=\s*'([^']+)'",
    re.IGNORECASE,
)


def _declared_lock_timeout(sql: str) -> str:
    """The lock_timeout bounding the attempts, for the failure message.

    A file's own ``SET LOCAL lock_timeout`` overrides the runner default
    for the rest of that attempt, so quote the file's declared value(s)
    when present — '300ms'/'10s' style, exactly as written — rather than
    the 30 s default that did not fire.
    """
    body = re.sub(r"--[^\n]*", "", sql)
    seen: list[str] = []
    for m in _SET_LOCK_TIMEOUT_RE.finditer(body):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    if seen:
        return f"{', '.join(repr(v) for v in seen)} (file-declared)"
    return f"{MIGRATION_LOCK_TIMEOUT_S}s"


def _lock_targets(sql: str) -> list[tuple[str, str]]:
    """(relation, mode) pairs a migration file explicitly LOCK TABLEs.

    The bounded-lock-wait pattern (0214, 0235, …) ends a multi-table DDL
    file with ``LOCK TABLE a, b, … IN <MODE> MODE``; when the apply dies on
    lock_timeout those names ARE the contended locks. ``--`` comments are
    stripped first so prose mentioning the pattern can't fake a target.
    """
    body = re.sub(r"--[^\n]*", "", sql)
    out: list[tuple[str, str]] = []
    for m in _LOCK_TABLE_RE.finditer(body):
        mode = " ".join(m.group(2).split()).upper()
        for name in m.group(1).split(","):
            name = name.replace('"', "").strip()
            if name:
                out.append((name, mode))
    return out


def _lock_contention_report(conn: psycopg.Connection, f: MigrationFile) -> str:
    """Name the lock(s) a timed-out migration was waiting on, best-effort.

    The file's declared ``LOCK TABLE`` targets name the contended lock; a
    ``pg_locks``/``pg_stat_activity`` read on the same (autocommit)
    connection then lists whoever holds those relations *right now* — the
    diagnosis the on-call otherwise has to hand-probe for while the deploy
    sits red. Every read here is wrapped: a broken connection or a missing
    relation degrades the report, never the refusal itself.
    """
    targets = _lock_targets(f.sql)
    if not targets:
        return "the lock its statements needed"
    names = sorted({name for name, _ in targets})
    modes = sorted({mode for _, mode in targets})
    rels: list[str] = []
    try:
        for name in names:
            row = conn.execute("SELECT to_regclass(%s)::text", (name,)).fetchone()
            if row and row[0]:
                rels.append(row[0])
    except psycopg.Error:
        rels = []
    holders = ""
    if rels:
        try:
            rows = conn.execute(
                "SELECT l.relation::regclass::text, a.pid, a.usename, "
                "a.state, left(a.query, 60) "
                "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE l.granted AND l.pid <> pg_backend_pid() "
                "AND l.database = (SELECT oid FROM pg_database "
                "WHERE datname = current_database()) "
                "AND l.relation::regclass::text = ANY(%s) "
                "ORDER BY 1, 2 LIMIT 8",
                (rels,),
            ).fetchall()
        except psycopg.Error:
            rows = []
        if rows:
            holders = "; held now by " + ", ".join(
                f"{rel} pid {pid} ({user}, {state}, {q!r})"
                for rel, pid, user, state, q in rows
            )
    return (
        f"{'/'.join(modes)} lock on {', '.join(names)}"
        f"{holders or '; current holder(s) not resolved'}"
    )


def _apply_file_once(
    conn: psycopg.Connection, f: MigrationFile, has_plugin_col: bool
) -> None:
    """One apply attempt: the file's body plus its ledger row, one tx.

    Called once per attempt by :func:`_apply_retried` — an aborted
    transaction can never be continued, so every attempt opens a fresh
    ``conn.transaction()`` (the file's own statements all roll back with
    it; migrations are transactional).

    Migrations run as ``agent_rw`` (the same DSN the daemon uses), and
    that role carries defensive statement_timeout / lock_timeout defaults
    (set by the postgres ansible role) to bound runaway app queries. A
    migration is neither — it is a controlled, forward-only step that may
    legitimately run long (a bulk backfill), so statement_timeout is
    neutralised for the apply. Lock waits are the opposite trade: an
    ACCESS EXCLUSIVE grab losing to live traffic is transient, so each
    attempt bounds it (``lock_timeout``) and :func:`_apply_retried`
    replays — a bounded retried wait beats both an unbounded one and a
    single-shot timeout (gr511981). ``SET LOCAL`` is scoped to this
    transaction (pgbouncer-transaction-pool safe) and auto-resets at
    COMMIT.
    """
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SET LOCAL statement_timeout = 0; "
                f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT_S}s'; "
                "SET LOCAL idle_in_transaction_session_timeout = 0"
            )
            _execute_dump_sql(cur, f.sql)
            # Choose INSERT shape based on whether the plugin column
            # exists *as of this attempt*. On a fresh DB the 0023
            # migration creates the column mid-bootstrap; we re-check
            # after each migration so the 0024+ inserts pick up the new
            # shape automatically.
            if has_plugin_col:
                cur.execute(
                    "INSERT INTO public._migrations "
                    "(plugin, version, checksum) "
                    "VALUES (%s, %s, %s)",
                    (f.plugin, f.version, f.checksum),
                )
            else:
                if f.plugin != PRECIS_PLUGIN_NAME:
                    # Sanity check: plugin migrations cannot precede
                    # 0023. A misordered source list would land here.
                    raise RuntimeError(
                        f"plugin migration {f.plugin}/{f.version} "
                        "ordered before 0023_migrations_plugin "
                        "applied; cannot record without the "
                        "plugin column."
                    )
                cur.execute(
                    "INSERT INTO public._migrations "
                    "(version, checksum) "
                    "VALUES (%s, %s)",
                    (f.version, f.checksum),
                )


def _apply_retried(
    conn: psycopg.Connection, f: MigrationFile, has_plugin_col: bool
) -> None:
    """Apply one file, retrying bounded lock contention a few times.

    ``retry_locked`` re-invokes :func:`_apply_file_once` (fresh
    transaction each attempt) on 55P03/deadlock, logging every retry.
    When the attempts are spent the failure names the contended lock —
    and whoever holds it now — instead of surfacing the bare
    ``canceling statement due to lock timeout`` the deploy then stops on.
    """
    try:
        retry_locked(
            lambda: _apply_file_once(conn, f, has_plugin_col),
            attempts=MIGRATION_LOCK_ATTEMPTS,
            base_s=MIGRATION_LOCK_RETRY_BASE_S,
            max_s=MIGRATION_LOCK_RETRY_MAX_S,
            label=f"migration {f.plugin}/{f.version}",
        )
    except (LockNotAvailable, DeadlockDetected) as exc:
        cause = "deadlock" if isinstance(exc, DeadlockDetected) else "lock timeout"
        raise MigrationLockContention(
            f"migration {f.plugin}/{f.version} {cause}: could not acquire "
            f"{_lock_contention_report(conn, f)} after "
            f"{MIGRATION_LOCK_ATTEMPTS} attempts (lock_timeout "
            f"{_declared_lock_timeout(f.sql)} per attempt): {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# pg_dump-compatible SQL execution
# ---------------------------------------------------------------------------


def _execute_dump_sql(cur: psycopg.Cursor, sql: str) -> None:
    """Run a migration SQL body, handling pg_dump psql artefacts.

    A pg_dump-format file mixes real SQL with psql metacommands and
    ``COPY ... FROM stdin;`` data blocks. psycopg's simple-query
    ``execute()`` can't run either shape: ``\\restrict`` is a
    parser error, and a ``FROM stdin;`` COPY needs the explicit
    ``copy()`` API rather than an embedded ``\\.``-terminated block.

    This driver walks the SQL line-by-line:

    * ``\\restrict X`` / ``\\unrestrict X`` — silently skipped
      (these are PG 18+ dump markers that gate protocol features
      we don't use during a single-connection apply).
    * ``COPY table (cols) FROM stdin;`` — collect rows up to the
      ``\\.`` terminator and stream them through ``cur.copy()``
      with the same tab-separated payload the dump emitted.
    * Everything else — buffered and flushed to a single
      ``cur.execute()`` call between blocks so ordinary
      multi-statement SQL still runs in one parse.

    The intent is "pg_dump output Just Works"; clean hand-written
    migrations (the previous shape) pass through unchanged because
    they contain no ``\\``-prefixed lines.
    """
    buffer: list[str] = []

    def _flush() -> None:
        if not buffer:
            return
        chunk = "".join(buffer)
        buffer.clear()
        if chunk.strip():
            cur.execute(chunk)

    lines = sql.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        if stripped.startswith("\\restrict ") or stripped.startswith("\\unrestrict "):
            # Drop the dump marker; it isn't SQL.
            i += 1
            continue
        # COPY ... FROM stdin; — the next lines are tab-separated
        # row data terminated by a lone ``\.`` line.
        s_lower = stripped.lower()
        if s_lower.startswith("copy ") and "from stdin" in s_lower:
            _flush()
            copy_sql = line.rstrip()
            j = i + 1
            data: list[str] = []
            while j < len(lines):
                row = lines[j]
                if row.rstrip("\r\n") == "\\.":
                    j += 1
                    break
                data.append(row)
                j += 1
            payload = "".join(data).encode("utf-8")
            with cur.copy(copy_sql) as copy:
                copy.write(payload)
            i = j
            continue
        buffer.append(line)
        i += 1

    _flush()
