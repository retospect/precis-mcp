"""Bounded connections and atomic, checksummed SQL copy steps."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from precis.modules import grant_service_roles, host_modules
from precis.utils.db import with_tcp_keepalive

MIN_VECTOR_VERSION = (0, 8, 0)
OLD_MIGRATION = "0388_kimi_quota_pools"
_LOCK = 0x50524543504F5254
_FILE = re.compile(r"([0-9]{2})_([a-z][a-z0-9_]*)\.sql\Z")
_MARKER = re.compile(r"^-- port:(check [a-z0-9_]+|report)\s*$", re.MULTILINE)
_OPTIONS = "-c statement_timeout=3600000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=60000"


_SESSION_SETTLE = 5.0


def conninfo(address: str) -> str:
    """Add the copy's time limits; options the operator gave follow and win.

    An operator who connects as a superuser names the owner role there
    (``options=-c role=...``), so the new schemas get the old tables' owner.
    """
    given = str(conninfo_to_dict(address).get("options") or "")
    return make_conninfo(address, options=f"{_OPTIONS} {given}".strip())


class PortError(RuntimeError):
    """An operator refusal with an actionable next step."""


def _server_diagnostics(error: psycopg.Error) -> str:
    """Expose the server's cause without dumping a whole failing row."""
    diag = error.diag
    fields = [
        f"SQLSTATE: {error.sqlstate or 'unavailable'}",
        f"message: {diag.message_primary or 'unavailable'}",
    ]
    for label, value in (
        ("constraint", diag.constraint_name),
        ("table", diag.table_name),
        ("column", diag.column_name),
        ("DETAIL", diag.message_detail[:300] if diag.message_detail else None),
        ("statement position", diag.statement_position),
    ):
        if value:
            fields.append(f"{label}: {value}")
    return "; ".join(fields)


@dataclass(frozen=True)
class Step:
    """One immutable SQL file with named checks and a count report."""

    step: int
    name: str
    checksum: str
    sql: str
    checks: tuple[tuple[str, str], ...]
    report: str


@dataclass(frozen=True)
class StepStatus:
    """Installed file identity and its committed progress, if any."""

    step: int
    name: str
    checksum: str
    started: datetime | None = None
    finished: datetime | None = None
    rows_written: int | None = None


def _read_steps(directory: Any) -> list[Step]:
    steps = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        match = _FILE.fullmatch(path.name)
        if match is None:
            if path.name.endswith(".sql"):
                raise PortError(
                    "Rename copy SQL files to NN_name.sql before continuing."
                )
            continue
        raw = path.read_bytes()
        try:
            source = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PortError(
                f"Restore {path.name} as a UTF-8 SQL file before continuing."
            ) from error
        parts = _MARKER.split(source)
        checks = []
        report = ""
        for marker, sql in zip(parts[1::2], parts[2::2], strict=True):
            if marker == "report":
                report = sql
            else:
                checks.append((marker.removeprefix("check "), sql))
        if not checks or not report:
            raise PortError(
                f"Restore checks and report in {path.name} before running the copy."
            )
        steps.append(
            Step(
                int(match[1]),
                match[2],
                hashlib.sha256(raw).hexdigest(),
                parts[0],
                tuple(checks),
                report,
            )
        )
    numbers = [s.step for s in steps]
    if not steps or numbers[0] != 1 or len(set(numbers)) != len(numbers):
        raise PortError("Install uniquely numbered copy SQL files starting at 01.")
    return steps


class Runner:
    """Apply SQL in order, preserving source tables and completed steps.

    ``sql_dir`` permits testing a pending file's failure and retry without
    changing the installed resources. It is never a CLI alternative.
    """

    def __init__(
        self, sql_dir: Path | None = None, ignore_roles: Sequence[str] = ()
    ) -> None:
        directory = (
            sql_dir if sql_dir is not None else files("precis.port").joinpath("sql")
        )
        self.steps = _read_steps(directory)
        # Sessions of these roles do not count as "another session": a
        # read-only monitor may stay connected through the copy. The operator
        # names each role; nothing is ignored by default.
        self.ignore_roles = tuple(ignore_roles)

    @contextmanager
    def _connection(self, address: str) -> Iterator[psycopg.Connection[Any]]:
        try:
            with psycopg.connect(
                with_tcp_keepalive(conninfo(address)),
                autocommit=True,
                connect_timeout=10,
            ) as connection:
                yield connection
        except psycopg.Error as error:
            raise PortError(
                "Database operation failed or exceeded its time limit. Check database access, "
                "permissions and the server error log, then retry precis port."
            ) from error

    def _status(self, connection: psycopg.Connection[Any]) -> list[StepStatus]:
        rows: dict[int, tuple[Any, ...]] = {}
        if self._exists(connection, "port.step"):
            rows = {
                r[0]: r[1:]
                for r in connection.execute(
                    "SELECT step, checksum, started, finished, rows_written FROM port.step ORDER BY step"
                )
            }
        installed = {s.step for s in self.steps}
        if rows.keys() - installed:
            raise PortError(
                "Install the copy files for every recorded step before continuing."
            )
        result = []
        pending = False
        for step in self.steps:
            row = rows.get(step.step)
            if row is not None:
                checksum, started, finished, count = row
                if checksum != step.checksum:
                    raise PortError(
                        f"Restore the original SQL file for finished step {step.step:02d}; its checksum changed."
                    )
                if pending or finished is None:
                    raise PortError(
                        "Restore a consistent port.step ledger: finished steps must be a contiguous prefix."
                    )
                result.append(
                    StepStatus(step.step, step.name, checksum, started, finished, count)
                )
            else:
                pending = True
                result.append(StepStatus(step.step, step.name, step.checksum))
        return result

    @staticmethod
    def _exists(connection: psycopg.Connection[Any], name: str) -> bool:
        row = connection.execute(
            "SELECT pg_catalog.to_regclass(%s)", (name,)
        ).fetchone()
        return row is not None and row[0] is not None

    def status(self, address: str) -> list[StepStatus]:
        """Read copy progress and pending module migrations without creating schemas."""
        from mcp_dispatch_pg.migrate import MigrationError
        from mcp_dispatch_pg.migrate import Runner as CoreRunner

        with self._connection(address) as connection, connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            statuses = self._status(connection)
            try:
                migrations = CoreRunner(host_modules()).status(
                    with_tcp_keepalive(
                        make_conninfo(conninfo(address), connect_timeout=10)
                    )
                )
            except MigrationError as error:
                raise PortError(f"Core migrations refused the copy: {error}") from error
            for pending in migrations:
                if not pending.applied:
                    migration = pending.migration
                    print(
                        f"migration {migration.module}/{migration.version:04d}_{migration.name}: pending"
                    )
            count = 0
            if self._exists(connection, "port.registry_kept"):
                row = connection.execute(
                    "SELECT count(*) FROM port.registry_kept"
                ).fetchone()
                assert row is not None
                count = row[0]
            print(f"port: registry rows kept with differences: {count}")
            if self._exists(connection, "port.report"):
                for step, label, amount in connection.execute(
                    "SELECT step, label, amount FROM port.report ORDER BY step, ordinal"
                ).fetchall():
                    print(f"{step:02d} {label}: {amount}")
            return statuses

    def copied(self, connection: psycopg.Connection[Any]) -> bool:
        """Whether every installed copy step has committed its completion.

        Reuse the status reader so missing schemas, checksum validation and
        contiguous progress have exactly the same meaning at service boot.
        """
        return self._status(connection)[-1].finished is not None

    def _exclusive(self, connection: psycopg.Connection[Any]) -> None:
        # A session that has just disconnected stays listed until its backend
        # has exited, so a service stopped a moment ago gets a few seconds.
        # Server processes such as autovacuum are not sessions.
        deadline = time.monotonic() + _SESSION_SETTLE
        while others := connection.execute(
            "SELECT DISTINCT COALESCE(usename::text, '') "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE datname = pg_catalog.current_database() "
            "AND backend_type = 'client backend' "
            "AND pid <> pg_catalog.pg_backend_pid() "
            "AND NOT COALESCE(usename::text, '') = ANY(%s) ORDER BY 1",
            (list(self.ignore_roles),),
        ).fetchall():
            if time.monotonic() >= deadline:
                roles = ", ".join(str(row[0]) for row in others)
                raise PortError(
                    "Stop all services and disconnect every other database session "
                    f"(connected roles: {roles}), then retry precis port check. "
                    "A read-only monitor may stay connected when its role is named "
                    "with --ignore-role."
                )
            time.sleep(0.2)

    def _check(self, connection: psycopg.Connection[Any]) -> list[StepStatus]:
        self._exclusive(connection)
        if not self._exists(connection, "public._migrations"):
            raise PortError(
                "Upgrade the old database to precis-mcp 9.0.1 before copying it."
            )
        # The copy creates the new schemas. Under another role they would get
        # another owner than the old tables, and the role that migrates the
        # database afterwards could not change them.
        owner = connection.execute(
            "SELECT pg_catalog.pg_get_userbyid(c.relowner), CURRENT_USER "
            "FROM pg_catalog.pg_class c "
            "WHERE c.oid = pg_catalog.to_regclass('public._migrations')"
        ).fetchone()
        if owner is not None and owner[0] != owner[1]:
            raise PortError(
                f"Connect as {owner[0]}, the role that owns the old tables "
                f"(connected as {owner[1]}), then retry precis port check. The new "
                "schemas must get the same owner."
            )
        row = connection.execute(
            "SELECT max(version) FROM public._migrations WHERE plugin = 'precis'"
        ).fetchone()
        if row is None or row[0] != OLD_MIGRATION:
            raise PortError(
                f"Upgrade the old schema to precis-mcp 9.0.1 ({OLD_MIGRATION}) before copying; use that release's migrations."
            )
        vector = connection.execute(
            "SELECT e.extversion, n.nspname FROM pg_catalog.pg_extension e "
            "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'vector'"
        ).fetchone()
        version = (
            tuple(int(v) for v in vector[0].split("."))
            if vector and re.fullmatch(r"\d+\.\d+\.\d+", vector[0])
            else ()
        )
        if not vector or version < MIN_VECTOR_VERSION or vector[1] != "public":
            required = ".".join(map(str, MIN_VECTOR_VERSION))
            raise PortError(
                f"Install or update pgvector to {required} or newer in public, then retry precis port check."
            )
        statuses = self._status(connection)
        if statuses[0].finished is None and self._exists(connection, "core.record"):
            if connection.execute(
                "SELECT 1 FROM core.record r WHERE r.type <> 'tag' "
                "OR r.root IS NOT NULL OR r.parent IS NOT NULL OR r.version "
                "OR r.retired_at IS NOT NULL OR NOT EXISTS (SELECT 1 FROM core.alias a "
                "WHERE a.record = r.id AND a.scheme = 'tag' "
                "AND a.value IN ('STATUS:', 'PRIO:', 'alert-state:')) LIMIT 1"
            ).fetchone():
                raise PortError(
                    "core.record must be empty before step 01. Use an empty target schema or restore the pre-copy database."
                )
            if connection.execute(
                "SELECT r.id FROM core.record r WHERE EXISTS "
                "(SELECT 1 FROM public.refs t WHERE t.ref_id = r.id) OR EXISTS "
                "(SELECT 1 FROM public.chunks c WHERE c.chunk_id = r.id) LIMIT 1"
            ).fetchone():
                raise PortError(
                    "Module namespace ids overlap legacy ids. Restore a target whose "
                    "namespace ids are outside the legacy range before retrying the copy."
                )
        return statuses

    def check(self, address: str) -> None:
        """Verify preconditions in a read-only transaction; change nothing."""
        with self._connection(address) as connection, connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            self._check(connection)
            # Use step 01's decision verbatim: preflight must not grow a
            # second copy policy, or create even a temporary database table.
            source = self.steps[0].sql
            match = re.search(
                r"^-- port:planned-things\s*\n(.*?)^-- port:end-planned-things",
                source,
                re.MULTILINE | re.DOTALL,
            )
            if match is None:
                raise PortError(
                    "Restore step 01's planned-things query before checking the copy."
                )
            decision = match[1].strip().removesuffix(";")
            for reason, kind, amount in connection.execute(
                f"WITH left_out AS ({decision}) "
                "SELECT reason, kind, count(*) FROM left_out GROUP BY reason, kind ORDER BY reason, kind"
            ).fetchall():
                print(f"planned left out things {reason} {kind}: {amount}")

    def run(self, address: str, step: int | None = None) -> list[StepStatus]:
        """Apply all pending steps, or one whose predecessors have finished."""
        if step is not None and step not in {s.step for s in self.steps}:
            raise PortError("Choose an installed step number from precis port status.")
        with self._connection(address) as connection:
            locked = connection.execute(
                "SELECT pg_catalog.pg_try_advisory_lock(%s)", (_LOCK,)
            ).fetchone()
            if not locked or not locked[0]:
                raise PortError(
                    "Wait for the other copy runner to finish, then retry precis port status."
                )
            statuses = self._check(connection)
            pending = [s for s in statuses if s.finished is None]
            if step is not None and pending and pending[0].step != step:
                if next(s for s in statuses if s.step == step).finished is None:
                    raise PortError(
                        f"Run step {pending[0].step:02d} before step {step:02d}."
                    )
            selected = [s for s in pending if step is None or s.step == step]
            if not selected:
                return []
            from mcp_dispatch_pg.migrate import MigrationError
            from mcp_dispatch_pg.migrate import Runner as CoreRunner

            try:
                target = with_tcp_keepalive(
                    make_conninfo(conninfo(address), connect_timeout=10)
                )
                # Namespace migrations allocate records; their ids must not take
                # any legacy address that the copy promises to preserve.
                if statuses[0].finished is None:
                    if not self._exists(connection, "core.record"):
                        CoreRunner().migrate(target)
                    connection.execute(
                        "SELECT setval('core.record_id_seq', greatest("
                        "(SELECT last_value FROM core.record_id_seq), "
                        "(SELECT last_value FROM public.refs_ref_id_seq), "
                        "(SELECT last_value FROM public.chunks_chunk_id_seq), "
                        "coalesce((SELECT max(ref_id) FROM public.refs), 0), "
                        "coalesce((SELECT max(chunk_id) FROM public.chunks), 0), 1), true)"
                    )
                modules = host_modules()
                if statuses[0].finished is None and any(
                    m.name == "corpus" for m in modules
                ):
                    # The target is a legacy import, even before its first registry
                    # copy. Preserve the old codes before installing corpus plugins.
                    with connection.transaction():
                        connection.execute(
                            """INSERT INTO core.type(slug,code,module)
                            VALUES ('component','cp','component'),
                                   ('datasheet','da','paper'),('edgar','eg','edgar')
                            ON CONFLICT (slug) DO NOTHING"""
                        )
                        if connection.execute(
                            """SELECT count(*) FROM core.type WHERE (slug,code) IN
                            (('component','cp'),('datasheet','da'),('edgar','eg'))"""
                        ).fetchone() != (3,):
                            raise PortError(
                                "Legacy import requires the existing component, datasheet and edgar codes"
                            )
                CoreRunner(modules).migrate(target)
                grant_service_roles(connection)
            except MigrationError as error:
                raise PortError(f"Core migrations refused the copy: {error}") from error
            self._check(connection)
            with connection.transaction():
                connection.execute("CREATE SCHEMA IF NOT EXISTS port")
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS port.step (step integer PRIMARY KEY, "
                    "started timestamptz NOT NULL, finished timestamptz, rows_written bigint, "
                    "checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{64}$'))"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS port.report (step integer NOT NULL REFERENCES port.step(step), "
                    "ordinal bigint NOT NULL, label text NOT NULL, amount bigint NOT NULL, "
                    "PRIMARY KEY (step, ordinal))"
                )
                grant_service_roles(connection)
            applied = []
            for status in selected:
                self._check(connection)
                source = next(s for s in self.steps if s.step == status.step)
                try:
                    with connection.transaction():
                        connection.execute(
                            "INSERT INTO port.step(step, started, checksum) VALUES (%s, clock_timestamp(), %s)",
                            (source.step, source.checksum),
                        )
                        cursor = connection.execute(source.sql, prepare=False)
                        count = 0
                        while True:
                            if cursor.statusmessage and cursor.statusmessage.startswith(
                                ("INSERT", "UPDATE")
                            ):
                                count += cursor.rowcount
                            if not cursor.nextset():
                                break
                        for name, query in source.checks:
                            witnesses = connection.execute(
                                query, prepare=False
                            ).fetchmany(10)
                            if witnesses:
                                raise PortError(
                                    f"Step {source.step:02d} failed check {name} and was rolled back. "
                                    f"First affected rows (up to 10): {witnesses!r}. "
                                    "Repair the source data or pending SQL and retry this step."
                                )
                        reports = connection.execute(
                            source.report, prepare=False
                        ).fetchall()
                        # Commit counts with the step. Status must not scan
                        # millions of source/derived rows to repeat a report.
                        connection.execute(
                            "INSERT INTO port.report(step, ordinal, label, amount) "
                            "SELECT %s, ordinal, label, amount FROM "
                            "unnest(%s::text[], %s::bigint[]) WITH ORDINALITY AS r(label, amount, ordinal)",
                            (
                                source.step,
                                [label for label, _ in reports],
                                [int(amount) for _, amount in reports],
                            ),
                        )
                        self._exclusive(connection)
                        connection.execute(
                            "UPDATE port.step SET finished=clock_timestamp(), rows_written=%s WHERE step=%s",
                            (count, source.step),
                        )
                except psycopg.Error as error:
                    raise PortError(
                        f"Step {source.step:02d} failed and was rolled back.\n"
                        f"{_server_diagnostics(error)}\n"
                        "Repair the pending SQL or source data, then retry this step."
                    ) from error
                for label, amount in reports:
                    print(f"{source.step:02d} {label}: {amount}")
                applied.append(
                    next(s for s in self._status(connection) if s.step == source.step)
                )
            return applied
