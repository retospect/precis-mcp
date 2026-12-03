"""Generate the per-release baseline snapshot (``migrations/baseline/schema.sql``).

The baseline is the migration chain *compiled*: a throwaway database is
built by replaying every numbered migration from scratch, then
``pg_dump`` captures its schema + seed vocabulary. The ``_migrations``
ledger is *synthesised* from the migration files (deterministic — no
``applied_at`` churn) so the snapshot self-stamps the ledger when loaded.

A fresh ``precis migrate`` loads this one file instead of replaying the
chain (see :meth:`precis.store.Migrator.apply_all`). Because the loaded
ledger marks the baked-in versions as applied, any migration added
*after* the snapshot applies as a normal tail — this is the original
"install the snapshot, then migrate from there" model, pinned per
release.

Operationally this is a **container op** — it needs ``pg_dump`` on
PATH and a Postgres server it can create a scratch database on:

    precis db dump-schema                 # writes migrations/baseline/schema.sql

``scripts/bump`` regenerates it on every version bump, so the committed
baseline always matches the release it ships with. The text integrity
test in ``tests/test_schema_baseline.py`` guards that every version
baked into the snapshot maps to an unedited migration file (no DB
needed), and a DB-backed convergence test proves
``load-baseline + tail`` produces the same schema as a full from-scratch
replay.

Schema DDL keeps pg_dump's empty search path. Seed COPY needs a local
``public, pg_temp`` path because sealed trigger bodies call unqualified
public helpers; the loader resets the session path after the transaction.
All extension prerequisites, including the vault's pgcrypto, are emitted
explicitly because a schema-filtered dump omits their creation.
GRANT/REVOKE statements stay in the dump (``--no-owner`` only): the
migration chain's privilege layout names PUBLIC exclusively, so the
snapshot reproduces it verbatim — a baseline-built install gets the same
ACLs a replayed one does (gr505335; the convergence test asserts it).
The exception is the ``pg_roles``-guarded ``agent_rw`` grants of
0257/0258: the scratch DB's server gets the app roles as NOLOGIN
stand-ins before the replay so the guarded GRANTs fire and are dumped
(gr538444 — the hand-maintained ``_APP_ROLE_GRANTS`` block they replaced
could drift from the migrations; the test file
``tests/test_vault_execute_grants.py``'s cluster lock is shared so a
concurrent run's role drop cannot un-fire the guards mid-replay).

This is a dual-track scheme (Rails ``schema.rb`` / Ecto
``structure.sql``), **not** a third greenfield: the numbered migrations
stay sealed in the tree as the upgrade path for existing databases.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from pathlib import Path

import psycopg
from psycopg import sql as _sql
from psycopg.conninfo import make_conninfo

from precis.store.migrate import (
    PRECIS_PLUGIN_NAME,
    MigrationSource,
    _load_migrations,
)
from precis.utils.db import with_tcp_keepalive

log = logging.getLogger(__name__)

#: Reference-vocabulary tables whose *data* is part of the schema
#: contract and must ride along in the baseline. Mirrors the set the
#: second greenfield dumped by hand for ``0001_initial.sql``, plus every
#: other table a tail migration seeds via ``INSERT ... ON CONFLICT DO
#: NOTHING`` unconditionally (gr454487) — those rows are just as much
#: "part of the schema" as ``kinds``/``relations``, but they live in a
#: migration recorded as already-applied once baked into the baseline, so
#: ``Migrator.apply_all`` never replays the ``INSERT`` on a fresh install
#: unless the table's data rides along here too. See
#: ``tests/test_baseline_seed_tables.py`` for the machine-checked
#: inventory (every ``INSERT INTO`` target across every migration chain
#: is either here or in that test's ``NOT_VOCAB`` allow-list, with a
#: reason).
#:
#: Order matters for the ``pg_dump --data-only`` call in
#: :func:`generate_baseline_sql`: FK-parent tables must be listed before
#: their FK-child tables. In practice ``pg_dump`` topologically sorts
#: TABLE DATA items by their FK dependency graph regardless of ``--table``
#: order — verified 2026-09-28 against a scratch DB with an adversarial
#: check: reversing this tuple to list ``component_specs`` *before*
#: ``component_categories`` (its FK parent) still dumped
#: ``component_categories`` first in the output. So this doesn't actually
#: need to be dependency-ordered for correctness — but the tuple is kept
#: in dependency order below anyway, as a human-readable contract, in
#: case that pg_dump behaviour ever changes.
SEED_TABLES: tuple[str, ...] = (
    "task_recipes",
    "actors",
    "kinds",
    "relations",
    "providers",
    "chunk_kinds",
    "embedders",
    "summarizers",
    # component kind (0093/0152/0163): categories before specs (FK).
    "component_categories",
    "component_specs",
    # material / rxn kind registries (0092/0157): standalone, no FK.
    "material_properties",
    "rxn_properties",
    # measures SI (0188): the per-taxon legacy-unit -> SI conversion, keyed by the
    # taxon's stable legacy identifier (table, key) — NOT a ref_id, which differs
    # across installs. The legacy taxa themselves are not seed rows (refs is
    # data); the views, the insert trigger and precis_measure_taxon read this
    # table, so a baseline-built install needs the same rows as a replayed one.
    "measure_unit_compat",
    # design core (0162): service environments before scenarios (FK);
    # load cases are standalone.
    "design_service_environments",
    "design_scenarios",
    "design_load_cases",
    # per-provider outbound rate-limit config (0121): standalone.
    "external_rate_limits",
    # shared concurrency capacity registry (0233): standalone — the
    # seeded ('api','llm-api:openrouter') slot is contract a fresh
    # install needs for the llm-api hold.
    "resource_slots",
    # default RSS/Atom feed registry (0033): standalone.
    "news_sources",
    # tag display-rank registry (0256): standalone.
    "tag_axes",
    # LLM account/pool ledger (0280): standalone — the five seed accounts
    # a fresh install needs for the derived lane table
    # (precis/plans/lanes.py::load_lanes).
    "llm_account",
)

#: Extensions ``pg_dump --schema=public`` omits; prepended manually so a
#: truly-empty database can load the baseline in one shot.
EXTENSIONS: tuple[str, ...] = ("vector", "pg_trgm", "btree_gist", "pgcrypto")

#: Catalog predicate over ``pg_namespace n`` for the schemas the migration
#: chain owns — today ``public`` and ``vault``, tomorrow one per module that
#: keeps its own tables. Everything is a user schema except PostgreSQL's own
#: (``pg_*``: catalog, toast and the per-session temp schemas; and
#: ``information_schema``) and a schema an extension created (a member of
#: that extension: ``CREATE EXTENSION`` rebuilds it, a dump must not). One
#: definition, shared with the test harness's between-test reset
#: (``tests/conftest.py``), so the snapshot and the reset cannot disagree
#: about which schemas exist.
USER_SCHEMA_PREDICATE = (
    "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
    "AND NOT EXISTS ("
    "SELECT 1 FROM pg_depend d "
    "WHERE d.classid = 'pg_catalog.pg_namespace'::regclass "
    "AND d.objid = n.oid AND d.deptype = 'e')"
)

#: Where the snapshot lives, relative to the migrations dir. A
#: subdirectory keeps it out of ``glob("*.sql")`` discovery (same trick
#: the ``archive/`` dir uses) so the runner never mistakes it for a
#: numbered migration.
BASELINE_SUBDIR = "baseline"
BASELINE_FILENAME = "schema.sql"

#: Fixed ``applied_at`` for synthesised ledger rows. The runner ignores
#: this column; a constant keeps the file byte-stable across regens.
_LEDGER_EPOCH = "1970-01-01 00:00:00+00"

#: Default scratch database name created on the maintenance server.
DEFAULT_SCRATCH_DB = "precis_schema_dump"

#: The app roles prod provisions out-of-tree (ansible) that migrations
#: grant to behind a ``pg_roles`` guard (0257/0258 grant EXECUTE to
#: ``agent_rw``; 0286/0352 grant web-user-table DML to ``precis_ingress``).
#: A role-less scratch server never fires those GRANTs and pg_dump cannot
#: capture them (gr538444) — the dump creates NOLOGIN stand-ins for the
#: replay window, then drops only the ones it made.
#: Roles are cluster-global, not per-DB, so creation adopts a role that
#: already exists (a shared test cluster may provision the real ones).
APP_ROLES: tuple[str, ...] = ("agent_rw", "agent_ro", "precis_ingress")

#: Advisory-lock key shared with ``tests/test_vault_execute_grants.py``:
#: roles are cluster-global, so the create → replay → drop window must
#: serialize across processes — a concurrent run's DROP ROLE between the
#: role check and 0257's guarded GRANT would silently un-fire it.
_ROLE_LOCK_KEY = "precis:vault-grants-test"

#: Dumped ACL lines that name an out-of-tree app role. pg_dump emits them
#: plain — ``GRANT … TO agent_rw;`` — but a baseline must still load on a
#: role-less fresh install, so they are pulled out of the DDL and re-emitted
#: behind the same ``pg_roles`` guard the migrations use.
_APP_ROLE_ACL_RE = re.compile(
    r"^(?P<stmt>(?:GRANT|REVOKE) .+? (?:TO|FROM)"
    r" (?P<role>agent_rw|agent_ro|precis_ingress));$"
)


class UnsupportedDumpRolesError(RuntimeError):
    """The maintenance server has roles that can change migration replay."""


def baseline_path(migrations_dir: Path) -> Path:
    """Return the baseline snapshot path for a given migrations dir."""
    return migrations_dir / BASELINE_SUBDIR / BASELINE_FILENAME


def builtin_migrations_dir() -> Path:
    """Return the in-tree ``src/precis/migrations`` directory."""
    return Path(__file__).resolve().parent.parent / "migrations"


# ---------------------------------------------------------------------------
# Ledger synthesis + parsing
# ---------------------------------------------------------------------------


def _render_ledger_copy(migrations_dir: Path) -> str:
    """Build a deterministic ``COPY public._migrations`` block.

    Rows are derived from the migration files themselves, so the baked
    checksums are exactly the values :meth:`Migrator.apply_all`'s
    integrity gate compares against. Column order matches the table
    (``version, applied_at, checksum, plugin``).
    """
    files = _load_migrations(MigrationSource(PRECIS_PLUGIN_NAME, migrations_dir))
    lines = [
        "--",
        "-- Migration ledger (synthesised from the migration files, not",
        "-- pg_dump'd) so loading the baseline self-stamps every baked-in",
        "-- version as applied. applied_at is a fixed sentinel.",
        "--",
        "COPY public._migrations (version, applied_at, checksum, plugin) FROM stdin;",
    ]
    for f in files:
        lines.append(f"{f.version}\t{_LEDGER_EPOCH}\t{f.checksum}\t{f.plugin}")
    lines.append("\\.")
    lines.append("")
    return "\n".join(lines)


def parse_baseline_ledger(sql_text: str) -> list[tuple[str, str]]:
    """Extract ``[(version, checksum), ...]`` from a baseline's ledger block.

    Reads the ``COPY public._migrations (...) FROM stdin;`` block and
    maps columns by name, so it survives a column reorder. Returns an
    empty list if the block is absent.
    """
    lines = sql_text.splitlines()
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        low = line.lower()
        if low.startswith("copy public._migrations (") and "from stdin" in low:
            cols = [
                c.strip()
                for c in line[line.index("(") + 1 : line.index(")")].split(",")
            ]
            try:
                vi, ci = cols.index("version"), cols.index("checksum")
            except ValueError:
                return out
            j = i + 1
            while j < len(lines) and lines[j].rstrip() != "\\.":
                fields = lines[j].split("\t")
                if len(fields) > max(vi, ci):
                    out.append((fields[vi], fields[ci]))
                j += 1
            return out
        i += 1
    return out


# ---------------------------------------------------------------------------
# Baseline generation (needs pg_dump + a scratch DB)
# ---------------------------------------------------------------------------


def _acquire_role_lock(conn: psycopg.Connection) -> None:
    """Serialize the create → replay → drop role window cluster-wide.

    Session-scoped advisory lock on the admin connection — it must be
    held open until :func:`_drop_app_roles` runs. Same key the
    vault-grants test uses so the dump's role window and the test's
    create → assert → drop window can never interleave.
    """
    for _ in range(300):
        got = conn.execute(
            "SELECT pg_try_advisory_lock(hashtext(%s))", (_ROLE_LOCK_KEY,)
        ).fetchone()
        if got is not None and got[0]:
            return
        time.sleep(1)
    raise RuntimeError(
        f"could not acquire the cluster role lock ({_ROLE_LOCK_KEY!r}) after "
        "300s — another baseline dump or the vault-grants test holds it"
    )


def _ensure_app_roles(conn: psycopg.Connection) -> list[str]:
    """Create NOLOGIN stand-ins for the app roles the cluster lacks.

    Returns the roles this call created — a pre-existing role (a shared
    cluster's real provisioning, or a leftover stand-in) is adopted for
    the replay and NOT reported, so the caller never drops it.
    """
    made: list[str] = []
    for role in APP_ROLES:
        exists = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchone()
        if exists is None:
            conn.execute(
                _sql.SQL("CREATE ROLE {} NOLOGIN").format(_sql.Identifier(role))
            )
            made.append(role)
    return made


def _require_dump_roles(conn: psycopg.Connection) -> None:
    """Reject extra user-defined roles before replay can observe them."""
    # The initdb superuser has a fixed OID and can have any name.
    # PostgreSQL reserves the pg_ prefix for its predefined roles.
    rows = conn.execute(
        "SELECT rolname FROM pg_roles "
        "WHERE oid <> 10 AND NOT starts_with(rolname, 'pg_') "
        "AND rolname <> ALL(%s) ORDER BY rolname",
        (list(APP_ROLES),),
    ).fetchall()
    if rows:
        roles = ", ".join(repr(role) for (role,) in rows)
        raise UnsupportedDumpRolesError(
            f"unexpected roles on the dump-schema server: {roles}. "
            "Point --database-url at a clean PostgreSQL server initialized for "
            "baseline generation and retry."
        )


def _drop_app_roles(conn: psycopg.Connection, made: list[str]) -> None:
    """Drop the stand-in roles :func:`_ensure_app_roles` created.

    Tolerates 2BP01 (dependent objects — a concurrent scratch-DB replay
    granted the role mid-dump; the leftover NOLOGIN role is adoptable
    next run) and 42704 (already gone), the same contract the
    vault-grants test's cleanup uses.
    """
    for role in made:
        try:
            conn.execute(_sql.SQL("DROP ROLE {}").format(_sql.Identifier(role)))
        except psycopg.Error as exc:
            if exc.diag.sqlstate not in ("2BP01", "42704"):
                raise


def user_schemas(conn: psycopg.Connection) -> list[str]:
    """Every user schema in ``conn``'s database, in byte order of name.

    See :data:`USER_SCHEMA_PREDICATE` for what counts. ``nspname`` is a
    ``name`` column (C collation), so the order does not depend on the
    database's locale.
    """
    rows = conn.execute(
        "SELECT n.nspname FROM pg_namespace n "
        f"WHERE {USER_SCHEMA_PREDICATE} ORDER BY n.nspname"
    ).fetchall()
    return [str(name) for (name,) in rows]


def _schema_dump_args(schemas: list[str]) -> list[str]:
    """``pg_dump`` selectors for a schema-only dump of exactly ``schemas``.

    ``--schema`` takes a psql pattern, so each name is double-quoted: an
    unquoted name is case-folded and ``*``/``?``/``.`` are wildcards.
    """
    return [
        *("--schema=" + '"' + name.replace('"', '""') + '"' for name in schemas),
        "--schema-only",
    ]


def _run_pg_dump(pg_dump_bin: str, scratch_dsn: str, extra: list[str]) -> str:
    """Invoke ``pg_dump`` against ``scratch_dsn``; return its stdout.

    ``--no-owner`` keeps the snapshot role-free (a fresh install's loader
    owns what it creates) but privileges ride along (gr505335): every ACL
    the chain emits names PUBLIC only — migrations never grant to prod
    roles, which are provisioned out-of-tree — so the GRANT/REVOKE lines
    are portable, and dropping them is what used to leave baseline-built
    installs without the vault's lockdown layout (0059).
    """
    cmd = [pg_dump_bin, "--no-owner", *extra, "-d", scratch_dsn]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"{pg_dump_bin} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout


def _clean_dump(text: str, *, seed_data: bool = False) -> str:
    """Strip psql-only artefacts pg_dump emits that we don't want baked.

    ``\\restrict`` / ``\\unrestrict`` are psql-only dump markers pg_dump
    emits from PG 17 on — with a fresh random token per run (the runner
    tolerates them, but they add noise) and a bare ``CREATE SCHEMA
    public`` is rewritten to ``IF NOT EXISTS`` so fresh databases that
    already have the default schema don't error.

    Only the seed dump gets a transaction-local public path: COPY fires
    existing triggers whose sealed bodies use unqualified helper names.
    Keep DDL's empty path and all function definitions/permissions intact.
    """
    out: list[str] = []
    for line in text.splitlines():
        s = line.lstrip()
        if s.startswith("\\restrict ") or s.startswith("\\unrestrict "):
            continue
        if s.rstrip() == "CREATE SCHEMA public;":
            out.append("CREATE SCHEMA IF NOT EXISTS public;")
            continue
        if seed_data and s == "SELECT pg_catalog.set_config('search_path', '', false);":
            out.append("SET LOCAL search_path = public, pg_temp;")
            continue
        out.append(line)
    return "\n".join(out)


def _guard_app_role_acls(schema_ddl: str) -> tuple[str, str]:
    """Split role-named ACL lines out of the dump into a guarded DO block.

    Returns ``(ddl_without_role_acls, guarded_block)`` — ``""`` for the
    block when the dump named no app role. Lines are captured from the
    dump itself (never hand-maintained — gr538444) and re-emitted one
    ``EXECUTE`` per statement, per role, behind the same ``pg_roles``
    check the migrations carry, so a role-less fresh install still loads.
    """
    stmts: dict[str, list[str]] = {}
    kept: list[str] = []
    for line in schema_ddl.splitlines():
        m = _APP_ROLE_ACL_RE.match(line)
        if m is None:
            kept.append(line)
            continue
        stmts.setdefault(m.group("role"), []).append(m.group("stmt"))
    if not stmts:
        return "\n".join(kept), ""
    block = [
        "--",
        "-- Grants/revokes naming the out-of-tree app roles, captured by",
        "-- pg_dump from the replayed chain and guarded like the",
        "-- migrations: the roles are provisioned out-of-tree, absent on a",
        "-- fresh dev/test DB.",
        "--",
        "DO $$",
        "BEGIN",
    ]
    for role in APP_ROLES:
        if role not in stmts:
            continue
        block.append(
            f"    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN"
        )
        for stmt in stmts[role]:
            esc = stmt.replace("'", "''")
            block.append(f"        EXECUTE '{esc}';")
        block.append("    END IF;")
    block += ["END", "$$;"]
    return "\n".join(kept), "\n".join(block) + "\n"


def _assemble(schema_ddl: str, seed_data: str, ledger: str, *, head: str) -> str:
    ext_lines = "\n".join(f"CREATE EXTENSION IF NOT EXISTS {e};" for e in EXTENSIONS)
    header = (
        "-- migrations/baseline/schema.sql — generated baseline snapshot.\n"
        "--\n"
        "-- DO NOT EDIT BY HAND. Regenerate with `precis db dump-schema`\n"
        "-- (or `scripts/bump`, which does it at every version bump).\n"
        "--\n"
        f"-- Baked-in migration head: {head}\n"
        "--\n"
        "-- This is the migration chain compiled to one file: a fresh\n"
        "-- `precis migrate` loads this instead of replaying every numbered\n"
        "-- migration, then applies any migrations added since this snapshot\n"
        "-- as a normal tail. The numbered migrations stay sealed in the tree\n"
        "-- as the upgrade path for existing databases. This is NOT\n"
        "-- a greenfield — nothing is deleted.\n"
        "--\n"
        "-- Extensions (pg_dump --schema=public omits them):\n"
        f"{ext_lines}\n"
        "CREATE SCHEMA IF NOT EXISTS public;\n"
    )
    schema_ddl, role_acls = _guard_app_role_acls(schema_ddl)
    out = f"{header}\n{schema_ddl.rstrip()}\n\n"
    if role_acls:
        out += f"{role_acls}\n"
    return f"{out}{seed_data.rstrip()}\n\n{ledger}"


def generate_baseline_sql(
    maintenance_dsn: str,
    migrations_dir: Path,
    *,
    scratch_db: str = DEFAULT_SCRATCH_DB,
    pg_dump_bin: str = "pg_dump",
) -> str:
    """Compile the migration chain into a single baseline SQL string.

    Creates ``scratch_db`` on ``maintenance_dsn``'s server, replays the
    chain into it from scratch (no baseline), ``pg_dump``s the schema +
    seed tables, synthesises the ledger, and drops the scratch DB.

    ``maintenance_dsn`` may point at any database on the target server;
    its dbname is swapped to ``postgres`` for the CREATE/DROP and to
    ``scratch_db`` for the replay + dump. The connecting role needs
    ``CREATEDB`` — and ``CREATEROLE`` when the cluster lacks the
    :data:`APP_ROLES` stand-ins (created NOLOGIN for the replay so the
    migration chain's ``pg_roles``-guarded GRANTs fire and are dumped;
    pre-existing app roles are adopted and never dropped). Use a server
    with no other user-defined roles so optional migration guards cannot
    change the resulting snapshot.
    """
    from precis.store.migrate import Migrator

    admin_dsn = make_conninfo(maintenance_dsn, dbname="postgres")
    scratch_dsn = make_conninfo(maintenance_dsn, dbname=scratch_db)
    db_ident = _sql.Identifier(scratch_db)

    with psycopg.connect(with_tcp_keepalive(admin_dsn), autocommit=True) as conn:
        # Session-scoped: this connection must stay open until the roles
        # are dropped, or the lock releases with the disconnect.
        _acquire_role_lock(conn)
        _require_dump_roles(conn)
        conn.execute(_sql.SQL("DROP DATABASE IF EXISTS {}").format(db_ident))
        conn.execute(_sql.SQL("CREATE DATABASE {}").format(db_ident))
        made_roles = _ensure_app_roles(conn)
        try:
            # Full from-scratch replay — no baseline. This is the canonical
            # source of truth the snapshot must reproduce.
            applied = Migrator(scratch_dsn, migrations_dir).apply_all()
            head = applied[-1][1] if applied else "(empty)"

            # Every schema the replay created, read from the catalog: a
            # literal list would silently leave a new module schema out of
            # the snapshot. Closed before the dump and the DROP DATABASE.
            with psycopg.connect(
                with_tcp_keepalive(scratch_dsn), autocommit=True, connect_timeout=30
            ) as scratch_conn:
                schemas = user_schemas(scratch_conn)
            schema_ddl = _clean_dump(
                _run_pg_dump(pg_dump_bin, scratch_dsn, _schema_dump_args(schemas))
            )
            seed_extra = ["--data-only"]
            for t in SEED_TABLES:
                seed_extra += ["--table", f"public.{t}"]
            seed_data = _clean_dump(
                _run_pg_dump(pg_dump_bin, scratch_dsn, seed_extra), seed_data=True
            )
            ledger = _render_ledger_copy(migrations_dir)
            return _assemble(schema_ddl, seed_data, ledger, head=head)
        finally:
            # DB first: the grants it held are what would pin a made role
            # with 2BP01. The lock covers the whole window.
            conn.execute(_sql.SQL("DROP DATABASE IF EXISTS {}").format(db_ident))
            _drop_app_roles(conn, made_roles)
            conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_ROLE_LOCK_KEY,))


def write_baseline(
    maintenance_dsn: str,
    migrations_dir: Path | None = None,
    *,
    output: Path | None = None,
    scratch_db: str = DEFAULT_SCRATCH_DB,
    pg_dump_bin: str = "pg_dump",
) -> Path:
    """Generate and write the baseline snapshot; return the path written."""
    migrations_dir = migrations_dir or builtin_migrations_dir()
    out = output or baseline_path(migrations_dir)
    sql_text = generate_baseline_sql(
        maintenance_dsn,
        migrations_dir,
        scratch_db=scratch_db,
        pg_dump_bin=pg_dump_bin,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(sql_text, encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# Integrity checks (no DB / no pg_dump — safe in CI)
# ---------------------------------------------------------------------------


def baseline_integrity_errors(migrations_dir: Path | None = None) -> list[str]:
    """Return reasons the committed baseline is inconsistent with the files.

    Empty list == consistent (or no baseline yet — absence is not an
    error here; the runner falls back to full replay). Each baked-in
    version must map to an existing migration file with a matching
    checksum, and the baked-in versions must form a prefix (no
    file older than the head is missing from the ledger).
    """
    migrations_dir = migrations_dir or builtin_migrations_dir()
    path = baseline_path(migrations_dir)
    if not path.exists():
        return []
    ledger = parse_baseline_ledger(path.read_text(encoding="utf-8"))
    files = {
        f.version: f.checksum
        for f in _load_migrations(MigrationSource(PRECIS_PLUGIN_NAME, migrations_dir))
    }
    errs: list[str] = []
    baked = {v for v, _ in ledger}
    for version, checksum in ledger:
        if version not in files:
            errs.append(f"baseline references unknown migration {version!r}")
        elif files[version] != checksum:
            errs.append(
                f"baseline checksum drift for {version!r}: "
                f"baked {checksum[:12]}, file {files[version][:12]} "
                "(a sealed migration was edited)"
            )
    if baked:
        head = max(baked)
        for version in files:
            if version <= head and version not in baked:
                errs.append(
                    f"baseline is non-contiguous: file {version!r} predates the "
                    f"baked head {head!r} but is absent from the ledger"
                )
    return errs


def baseline_at_head_errors(migrations_dir: Path | None = None) -> list[str]:
    """Return reasons the baseline is not at the chain head.

    Stricter than :func:`baseline_integrity_errors`: used as the release
    gate. A released baseline must bake in *every* migration so a fresh
    install of the tagged version applies the snapshot and zero tail.
    """
    migrations_dir = migrations_dir or builtin_migrations_dir()
    path = baseline_path(migrations_dir)
    if not path.exists():
        return [f"no baseline snapshot at {path}"]
    errs = baseline_integrity_errors(migrations_dir)
    ledger = {v for v, _ in parse_baseline_ledger(path.read_text(encoding="utf-8"))}
    files = {
        f.version
        for f in _load_migrations(MigrationSource(PRECIS_PLUGIN_NAME, migrations_dir))
    }
    for version in sorted(files - ledger):
        errs.append(
            f"migration {version!r} is not baked into the baseline — "
            "regenerate with `precis db dump-schema` before releasing"
        )
    return errs


def baseline_lag(migrations_dir: Path | None = None) -> int:
    """Return how many migration files sort after the baseline's baked head.

    A bounded-drift counterpart to :func:`baseline_at_head_errors` (which
    is exact-head, the release gate): this reuses the same ledger
    parsing to find the newest version baked into the committed
    snapshot, then counts how many files sort after it. 0 when the
    baseline is at head or absent (nothing to be behind by).
    """
    migrations_dir = migrations_dir or builtin_migrations_dir()
    path = baseline_path(migrations_dir)
    if not path.exists():
        return 0
    baked = {v for v, _ in parse_baseline_ledger(path.read_text(encoding="utf-8"))}
    if not baked:
        return 0
    head = max(baked)
    files = {
        f.version
        for f in _load_migrations(MigrationSource(PRECIS_PLUGIN_NAME, migrations_dir))
    }
    return sum(1 for version in files if version > head)


def assert_baseline_at_head(migrations_dir: Path | None = None) -> None:
    """Raise ``SystemExit`` with a clear message if the baseline is stale.

    Intended for the CI release (tag) job:
        python -c "from precis.store.schema_dump import assert_baseline_at_head as a; a()"
    """
    errs = baseline_at_head_errors(migrations_dir)
    if errs:
        raise SystemExit("baseline schema.sql is stale:\n  - " + "\n  - ".join(errs))


__all__ = [
    "BASELINE_FILENAME",
    "BASELINE_SUBDIR",
    "EXTENSIONS",
    "SEED_TABLES",
    "USER_SCHEMA_PREDICATE",
    "assert_baseline_at_head",
    "baseline_at_head_errors",
    "baseline_integrity_errors",
    "baseline_lag",
    "baseline_path",
    "builtin_migrations_dir",
    "generate_baseline_sql",
    "parse_baseline_ledger",
    "user_schemas",
    "write_baseline",
]
