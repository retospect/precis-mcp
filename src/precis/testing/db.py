"""Database fixtures for tests of precis and of its plugins, as a pytest plugin.

Load it from a conftest at the top of a test tree::

    pytest_plugins = ["precis.testing"]

and the tree gets what precis-mcp's own suite uses: ``store`` (a
:class:`~precis.store.Store` on a private, per-session clone of the maintained
``precis_test`` template database, truncated between tests), ``hub`` and
``hub_no_embedder`` (booted on that store), ``runtime_with_store``,
``fresh_db`` and ``drop_public_objects`` (rebuild the schema), and the session
fixtures that set the clone up (``_initialise_test_db``, autouse) and pin the
test environment (mock embedder, no live outbound registry calls, a fake
``claude`` capability). The ``db`` pytest marker keeps its meaning: a session
that collects no ``db``-marked item pays for no database.

The plugin reads ``PRECIS_TEST_PG_URL`` (default
``postgresql://localhost/precis_test``; the database name must start with
``precis_test``: the suite drops and rebuilds whatever it points at). The
template's migrations are the core's plus those of every plugin installed in
the interpreter (the ``precis.migrations`` entry-point group), so a plugin
repository's tests see its own tables once it is installed beside precis-mcp.
The cached schema dump (``.precis-test-schema-<fingerprint>.sql``) lives in
the current directory, or in ``PRECIS_TEST_ROOT`` when set.

Everything here used to sit in precis-mcp's ``tests/conftest.py`` (the long
docstring there, on the template lifecycle, per-test isolation and the
connection-leak guard, describes this module's behaviour and is unchanged):
that conftest now loads this plugin and re-exports the helpers its tests
import. Test-tree policy (``--shard`` selection, hang artifacts, the lock-skew
refusal, the autouse no-network guard) stays with the tree that wants it.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
import uuid
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from precis.config import PrecisConfig
from precis.dispatch import Hub, boot
from precis.runtime import PrecisRuntime
from precis.store import Migrator, Store
from precis.store.schema_dump import USER_SCHEMA_PREDICATE

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content

log = logging.getLogger(__name__)

PG_TEST_DSN = os.environ.get(
    "PRECIS_TEST_PG_URL",
    "postgresql://localhost/precis_test",
)

# ``PG_TEST_DSN`` names the *template*: the maintained ``precis_test`` DB
# (server + schema + pre-installed pgvector/btree_gist extensions). Each
# pytest session clones the template into a private ``precis_test_<uuid>``
# (see ``_initialise_test_db``) so sessions never share a physical DB.
# ``_ACTIVE_DSN`` — the clone — is what every per-test fixture connects to.
_TEMPLATE_DB = str(conninfo_to_dict(PG_TEST_DSN).get("dbname") or "postgres")
_ACTIVE_DSN = PG_TEST_DSN

# gr517938, R3-1: fail at import — before any connection is opened —
# when PRECIS_TEST_PG_URL names a non-test database. Everything below
# this point treats the DSN as disposable (drop/rebuild/truncate), so a
# mis-pointed URL must not get as far as the first connect.
if not _TEMPLATE_DB.startswith("precis_test"):
    raise RuntimeError(
        f"conftest: refusing to run against database {_TEMPLATE_DB!r} — "
        "PRECIS_TEST_PG_URL must name a disposable precis_test* "
        "database; the suite drops and rebuilds whatever it points at"
    )


def _active_dsn() -> str:
    """The DSN the current session's per-test fixtures use: the session's
    private clone once ``_initialise_test_db`` has run, else the template."""
    return _ACTIVE_DSN


def connection_dsn(connection: psycopg.Connection[Any]) -> str:
    """A DSN that reaches ``connection``'s database again, password included.

    ``connection.info.dsn`` leaves the password out, so a test that opens a
    second connection from it passes on a trust-auth host and fails
    ``fe_sendauth: no password supplied`` wherever Postgres asks for one (CI).
    """
    return make_conninfo(connection.info.dsn, password=connection.info.password)


#: gr496644: per-test SQL bounds on every connection to the session clone,
#: carried in the DSN so pooled (``Store.connect``) and direct
#: (``psycopg.connect``) checkouts all inherit them. A statement or lock
#: wait that would previously run into the CI job's 40-min limit now fails
#: fast — with pytest naming the test that owns it. Generous on purpose:
#: the slowest deliberate statement in the suite is a ``pg_sleep(20)``
#: (the cross-kind fan-out deadline test) and normal lock waits are
#: millisecond-scale under per-worker DB isolation, so 120 s / 30 s can
#: never flake a healthy test. Maintenance paths that need tighter bounds
#: (``_run_with_lock_retry``) override them with their own session SET.
_TEST_DSN_OPTIONS = "-c statement_timeout=120s -c lock_timeout=30s"


def _with_test_timeouts(dsn: str) -> str:
    """``dsn`` plus the session-level SQL bounds for test connections."""
    return make_conninfo(dsn, options=_TEST_DSN_OPTIONS)


def _dsn_with_db(dsn: str, dbname: str) -> str:
    """``dsn`` with its database swapped for ``dbname`` (server + creds kept)."""
    return make_conninfo(dsn, dbname=dbname)


def _provision_vault_key(dsn: str, key: str) -> None:
    """Write the vault passphrase into ``vault._key`` (0239's singleton row).

    The passphrase stopped being a session-readable GUC at 0239 — it is now
    a table row only the owning role can read, provisioned here the same
    way the deploy play does it. Per-worker DB isolation makes the upsert
    race-free. Skips when the table is absent (an un-migrated test DB).
    """
    with psycopg.connect(dsn, autocommit=True) as conn:
        present = conn.execute("SELECT to_regclass('vault._key')").fetchone()
        if present is None or present[0] is None:
            pytest.skip("vault._key absent — migration 0239 not applied")
        conn.execute(
            "INSERT INTO vault._key (one, k) VALUES (true, %s) "
            "ON CONFLICT (one) DO UPDATE SET k = EXCLUDED.k",
            (key,),
        )


# --- design-core seed watch (opt-in; PRECIS_WATCH_SEED) --------------------
# gr408184 tripwire. The bug: a test that rebuilds the schema via the
# *baseline* path leaves a schema-only snapshot plus a FULL ``_migrations``
# ledger, so ``fresh_db``'s teardown ``apply_all()`` restores the tables but
# re-runs none of the seeding migrations' INSERTs — every later test in that
# worker then sees an empty ``design_scenarios`` ("unknown scenario
# 'prototype' — known: "). Fixed by reseeding in that teardown
# (``_ensure_vocab_seeds``); this watch is how the offender was found and is
# kept so a regression names the culprit in one run rather than costing
# another 22.5k-test bisect. Off unless ``PRECIS_WATCH_SEED=1``.
_WATCH_SEED = os.environ.get("PRECIS_WATCH_SEED") == "1"

#: Cached probe connection, keyed by DSN — a fresh connect per test would add
#: ~10ms × 22.5k tests for a query that reads three rows.
_seed_probe: tuple[str, psycopg.Connection] | None = None


def _seed_probe_conn() -> psycopg.Connection | None:
    """A reusable autocommit connection to the active clone, or ``None`` when
    the DB is unreachable (teardown after a test that dropped it, say)."""
    global _seed_probe
    dsn = _active_dsn()
    if _seed_probe is not None:
        cached_dsn, conn = _seed_probe
        if cached_dsn == dsn and not conn.closed:
            return conn
        try:
            conn.close()
        except Exception:
            pass
        _seed_probe = None
    try:
        conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    except Exception:
        return None
    _seed_probe = (dsn, conn)
    return conn


#: Fixtures that rebuild the schema by contract and restore the seed in their
#: own teardown. This hook runs BEFORE fixture finalizers, so a test using one
#: of these is legitimately mid-rebuild here and must not be probed. (A
#: finalizer that forgets to reseed is still caught — by the next test.)
_SEED_WATCH_EXEMPT_FIXTURES = frozenset({"fresh_db", "drop_public_objects"})


# --- connection-leak detection (on by default; PRECIS_TEST_LEAKCHECK) -------
# A test that opens a Store/pool/worker and doesn't close it leaves a backend
# holding a RowExclusiveLock on the clone; the NEXT test's `store` fixture
# TRUNCATE then blocks the full `lock_timeout` (see _run_with_lock_retry).
# Under per-worker DB isolation there is no legitimate concurrent connection,
# so a lock-holding backend the test leaves behind is a bug. Detect it by
# diffing the *lock-holding* backends on the clone across the test (see
# _live_backends for why only `active` / `idle in transaction` count):
# anything new and still alive at teardown was leaked by this test (the
# fixture's own pool closes on `s.close()` and drops out of the diff).
#   PRECIS_TEST_LEAKCHECK=fail    → fail the leaking test (DEFAULT)
#   PRECIS_TEST_LEAKCHECK=report  → collect leakers to PRECIS_TEST_LEAK_LOG
#   PRECIS_TEST_LEAKCHECK=off     → disable (skip the snapshots entirely)
# Default is `fail`: a test that leaks a DB connection is a bug — it stalls the
# next test's TRUNCATE for the full lock_timeout — so we make it loud rather
# than absorb it. Set `off` for a raw-speed run, `report` to enumerate.
_LEAKCHECK = os.environ.get("PRECIS_TEST_LEAKCHECK", "fail").strip().lower()
if _LEAKCHECK == "off":
    _LEAKCHECK = ""


_LOCKING_STATES = (
    "  AND state IN ('active', 'idle in transaction', "
    "                'idle in transaction (aborted)')"
)


def _live_backends(dbname: str, *, any_state: bool = False) -> set[int]:
    """PIDs of client backends on ``dbname`` that hold (or can hold) a table
    lock — i.e. state ``active`` / ``idle in transaction`` — excluding ours.
    ``any_state=True`` returns every client backend (the "before" snapshot).

    Only ``client backend`` rows count: autovacuum/analyze and parallel-query
    workers carry the DB's ``datname`` and sit ``active`` for seconds after the
    per-test TRUNCATE + re-insert, which blamed a random test under the ``-n6``
    gate (gr476901). Everything a test opens (Store, pool, worker, LISTEN) is a
    client backend, so real leaks stay visible.

    Plain ``idle`` backends are deliberately ignored: a connection the fixture
    pool is tearing down lingers momentarily as ``idle`` and holds no lock, so
    it can't block the next TRUNCATE and isn't a leak we care about. Only a
    backend still *in a transaction* (or actively running SQL) blocks TRUNCATE —
    which is exactly the leak signature (a live thread/generator holding a
    checked-out connection, e.g. the boot oracle-sync daemon). Filtering by
    state removes the pool-teardown-lag false positives that made a raw
    pid-count flaky under load."""
    with psycopg.connect(_dsn_with_db(_active_dsn(), dbname), autocommit=True) as c:
        return {
            r[0]
            for r in c.execute(
                "SELECT pid FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid() "
                "  AND backend_type = 'client backend'"
                + ("" if any_state else _LOCKING_STATES),
                (dbname,),
            ).fetchall()
        }


def _describe_backends(dbname: str, pids: set[int]) -> str:
    """One line per pid — who it is and what it runs — for the leak message."""
    with psycopg.connect(_dsn_with_db(_active_dsn(), dbname), autocommit=True) as c:
        rows = c.execute(
            "SELECT pid, backend_type, state, application_name, "
            "       now() - backend_start, left(query, 160) "
            "FROM pg_stat_activity WHERE pid = ANY(%s)",
            (sorted(pids),),
        ).fetchall()
    return "\n".join(
        f"  pid {pid} {bt} {st} app={app!r} age={age} query={q!r}"
        for pid, bt, st, app, age, q in rows
    )


def _leaked_backends(dbname: str, before: set[int]) -> set[int]:
    """Backends opened during the test that are STILL alive after teardown.

    A real leak — a live thread/generator holding a pooled connection — persists
    indefinitely. But a connection the fixture's own pool just closed can linger
    in ``pg_stat_activity`` after ``s.close()`` (and the pool may have grown past
    ``before`` during dependent-fixture setup), so a single snapshot
    false-positives under load. Confirm only what survives a bounded settle poll:
    return as soon as the candidate set clears, else report what still persists.

    The budget is generous on purpose. Under the ``-n6`` gate on a small box
    (6 workers + their pg backends on ~4 CPUs), a just-closed backend can stay
    ``active`` / ``idle in transaction`` well past a 1 s budget before it exits —
    a load-induced false positive that flagged a *different* random test each
    run (green on retry, the leak-check analogue of the ``_pin_load_gate_open``
    flake). A genuine leak persists forever, so widening the budget only
    lengthens the rare candidate path and can never hide a real leak; the common
    no-candidate path still pays nothing (returns immediately above).
    """
    leaked = _live_backends(dbname) - before
    if not leaked:
        return leaked
    for _ in range(120):  # ~6s budget, exits early the moment it clears
        time.sleep(0.05)
        leaked = _live_backends(dbname) - before
        if not leaked:
            break
    return leaked


def _drop_db(admin: psycopg.Connection, name: str) -> None:
    """Force-drop database ``name``, terminating its backends first."""
    admin.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = %s AND pid <> pg_backend_pid()",
        (name,),
    )
    admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _ensure_template_cloneable(admin: psycopg.Connection) -> None:
    """Best-effort startup auto-config: mark the template ``IS_TEMPLATE`` so
    a CREATEDB role can clone it. Succeeds when the connecting role owns the
    template (the local ``precis`` owns ``precis_test``) or is superuser;
    silently ignored otherwise (then cloning relies on plain ownership, or
    falls back). The CREATEDB privilege itself can only be granted by a
    superuser, so it is NOT auto-fixable here — see the fallback warning."""
    try:
        admin.execute(f'ALTER DATABASE "{_TEMPLATE_DB}" WITH IS_TEMPLATE true')
    except psycopg.Error:
        pass  # not owner/superuser — rely on ownership or pre-set template


def _sweep_orphan_clones(admin: psycopg.Connection) -> None:
    """Drop ephemeral ``precis_test_<uuid>`` clones left by crashed prior
    sessions. A clone in use by a *live* concurrent session still has
    connections, so its plain ``DROP`` raises ``ObjectInUse`` and we skip
    it — only truly idle orphans are reclaimed. The name regex (12 hex
    chars) won't match a hand-made ``precis_test_foo`` dev DB."""
    rows = admin.execute(
        "SELECT datname FROM pg_database WHERE datname ~ %s",
        (rf"^{_TEMPLATE_DB}_[0-9a-f]{{12}}$",),
    ).fetchall()
    for (name,) in rows:
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        except psycopg.Error:
            pass  # in use by a live concurrent session — leave it


# Probed once per test session. Same gating as before: when the
# test DSN doesn't answer, every DB-tagged fixture skips so a
# DB-less environment (CI without postgres service, sandboxed
# shell) still runs the no-DB suite.
_PG_AVAILABLE: bool | None = None


def _pg_available() -> bool:
    """Cache and return whether ``PG_TEST_DSN`` answers a connect."""
    global _PG_AVAILABLE
    if _PG_AVAILABLE is None:
        try:
            with psycopg.connect(PG_TEST_DSN, connect_timeout=2) as conn:
                conn.execute("SELECT 1")
            _PG_AVAILABLE = True
        except Exception:
            _PG_AVAILABLE = False
    return _PG_AVAILABLE


#: The core's migrations directory (the packaged one).
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


# ---------------------------------------------------------------------------
# Postgres fixtures (shared precis_test DB; truncate-per-test isolation)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _force_mock_embedder_for_tests() -> None:
    """Pin tests to :class:`MockEmbedder` regardless of the host env.

    The compose-driven dev container sets ``PRECIS_EMBEDDER=bge-m3``
    (the production value) — fine for the running service, but it
    forces in-process CLI tests (``cli.main()``) to attempt loading
    the bge-m3 weights and they fail with ``Upstream("embedder
    warming")`` when the weights aren't on disk. The ``hub`` fixture
    already binds :class:`MockEmbedder`, but the CLI tests bypass
    that path and re-resolve via :class:`PrecisConfig`, which reads
    ``PRECIS_EMBEDDER`` from env.

    Unset both knobs at session start so :class:`PrecisConfig` falls
    back to its ``"mock"`` default. Tests that genuinely want the
    hot embedder can ``monkeypatch.setenv("PRECIS_EMBEDDER",
    "remote")`` per-test. Run *before* ``_initialise_test_db`` purely
    by declaration order — autouse session fixtures fire in source
    order.
    """
    import os

    os.environ.pop("PRECIS_EMBEDDER", None)
    os.environ.pop("PRECIS_EMBEDDER_URL", None)
    # Disable the boot-time oracle-sync DAEMON (dispatch.boot F11) for tests.
    # It reingests the bundled oracle YAML on a background thread using the
    # hub's store pool; a test that builds a runtime and closes its store
    # before the daemon finishes leaves that pooled connection checked out
    # `idle in transaction`, which then blocks the NEXT test's `store`-fixture
    # TRUNCATE for the full `lock_timeout` (the ~5s "setup" stalls in
    # --durations). Tests that exercise oracle sync call ``maybe_reingest``
    # directly, so this only removes the nondeterministic boot race, never
    # coverage. Per-test opt-in is still possible via monkeypatch.setenv.
    os.environ.setdefault("PRECIS_ORACLE_AUTO_REINGEST", "0")
    # Agent-context result budget: default-on in prod, but many tests pin
    # exact dispatch bodies. Disable it here; budget tests opt in per-test.
    os.environ.setdefault("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "0")


@pytest.fixture(autouse=True)
def _reset_drain_flag() -> Iterator[None]:
    """Clear the process-wide worker drain flag after every test.

    ``precis.liveness._DRAIN`` is a module-global ``threading.Event``
    (deliberately — one process, one generation), so a test that flips it
    via ``request_drain()`` and forgets a ``finally`` would otherwise
    poison every later streamed-LLM/agent-loop test in the same xdist
    worker with spurious drain aborts. Lazy import keeps DB-free test
    modules unaffected.
    """
    yield
    from precis import liveness

    liveness._DRAIN.clear()


@pytest.fixture(autouse=True)
def _no_live_nanopub_registry() -> Iterator[None]:
    """Never publish or reconcile against a real registry from a test."""
    from precis.nanopub import intro, registry

    def denied(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("live nanopub registry call in a test — inject post=/fetch=")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(registry, "_default_post", denied)
        patch.setattr(registry, "_default_lookup", denied)
        patch.setattr(intro, "_default_post", denied)
        yield


@pytest.fixture(autouse=True)
def _no_live_jlcpcb_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """gr485250: the remaining jlcpcb.com website calls are the keyword
    search (:mod:`precis.vendor.jlc_library` ``live_search``/
    ``iter_keyword_rows``), which POSTs to the real listing endpoint when no
    ``post=`` is injected, and the partdetail fallback
    (``partdetail_lookup`` → ``_partdetail_get``, gr519923), which GETs the
    real page when no ``fetch=`` is injected -- both reachable from handler
    code paths, so a test that forgets the seam would make a real network
    call. Deny by default: constructing the real poster or calling the real
    getter in a test raises ``VendorError`` (the same degradation a wedged
    endpoint produces). Tests exercise the paths by injecting a fake
    ``post=``/``fetch=`` (or by patching ``live_search``/``live_lookup``
    outright).

    The Open API paths (``jlc_api.live_lookup``/``live_refresh_many``, the
    refresh walk) need no deny of their own: a ``JlcApiClient`` without
    credentials is inert (``available`` False, no wire), and tests that
    supply credentials inject ``send=``.
    """
    import precis.vendor.jlc_library as _jl

    def _denied(*_a: Any, **_k: Any) -> Any:
        raise _jl.VendorError(
            "jlcpcb-web",
            "live jlcpcb.com call in a test — inject post=/fetch= or patch the seam",
        )

    monkeypatch.setattr(_jl, "_WebPoster", _denied)
    monkeypatch.setattr(_jl, "_partdetail_get", _denied)


@pytest.fixture(autouse=True)
def _no_host_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """gr741695: ``ssh_node``'s watch pass ends with the job types' host
    sweeps (``JobTypeSpec.tidy``). ``run_slice``'s walks the attempt folders
    of the checkout the code runs from and settles them by the job rows the
    worker reads. In a test those rows are another database's, and on a
    developer's or a build host's checkout the folders are somebody's real
    work. Deny by default: an executor pass in a test runs no sweep.

    A test of the hook names the types itself
    (``monkeypatch.setattr(ssh_node, "TIDY_JOB_TYPES", ...)``, which runs
    after this fixture and wins) or calls ``run_slice.tidy`` directly with
    its roots under ``tmp_path``. Patched only where the executor is already
    imported, so this pulls it into no test that does not use it; a module
    that runs a pass imports the executor at its top."""

    executor = sys.modules.get("precis.workers.executors.ssh_node")
    if executor is not None:
        monkeypatch.setattr(executor, "TIDY_JOB_TYPES", ())


@pytest.fixture(autouse=True)
def _pin_load_gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise the 1-min load-average gate so load-gated worker passes
    run deterministically under parallel test load.

    The heavy passes — structural / deep_review / dream_agent reviews
    (``precis.utils.load_gate.skip_if_high_load``) and sandbox job claim
    (``executors.claude_docker._load_ok``) — *skip* when the host's 1-min
    load exceeds ``PRECIS_LOAD_CEILING`` (default ``cpu_count * 1.5``).
    Under ``pytest -n6`` the box runs 6 workers + their pg backends, so the
    real load blows past that ceiling and those passes self-skip: the
    happy-path tests then see ``claimed == 0`` and fail with ``0 == 1`` —
    but only in parallel; serial ``-n0`` keeps load low and they pass. That
    was the whole "green serially, red under the gate" flake.

    Pin the ceiling absurdly high for every test so the gate is a no-op by
    default. Tests that exercise the *skip* path override this with their
    own ``monkeypatch.setenv("PRECIS_LOAD_CEILING", …)`` in the test body,
    which runs after this fixture and wins (shared per-test monkeypatch);
    ``test_load_gate.py`` likewise sets/deletes the env itself in each case,
    so the gate's own coverage is untouched.
    """
    monkeypatch.setenv("PRECIS_LOAD_CEILING", "1000000")


@pytest.fixture(scope="session", autouse=True)
def _fake_claude_host_capability(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Present a claude-capable host to the router's rung-availability gate.

    ``route()`` prunes a claude rung whose binary or credential is absent on
    THIS host (gr500371) — derived from ``shutil.which`` + the OAuth/API-key
    resolution, the same probes the heartbeat advertises. On a claude-less
    host (CI) every test that routes a claude rung to a monkeypatched
    wrapper would see its rung skipped instead, so the suite's baseline host
    must advertise both legs: a stub ``claude`` executable on PATH and a
    placeholder ``CLAUDE_CODE_OAUTH_TOKEN`` (setdefault — a test that needs
    the absent leg removes/overrides it per-test, e.g. ``delenv`` +
    ``PRECIS_CLAUDE_BIN`` pointed at a nonexistent path or a fake PATH).
    """
    import stat

    fake_bin = tmp_path_factory.mktemp("fake-host-bin")
    stub = fake_bin / "claude"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.environ["PATH"] = f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    os.environ.setdefault("CLAUDE_CODE_OAUTH_TOKEN", "precis-test-stub")
    # The OSS-wire leg of the same gate: a listed provider host
    # (openrouter/deepinfra) with no resolvable key is skipped — the suite's
    # hosted-OSS tests point ``PRECIS_LLM_BASE_URL`` at openrouter.ai without
    # seeding one, so the baseline host must carry the generic fallback.
    os.environ.setdefault("PRECIS_LLM_API_KEY", "precis-test-stub")


# Fixed 64-bit key for the session-wide advisory lock that serialises
# concurrent pytest sessions against the shared ``precis_test`` DB.
# Arbitrary but stable; ``0x70726563`` spells ``prec`` in ASCII.
_SESSION_DB_LOCK_KEY = 0x70726563


def _claim_template_maintenance(admin_dsn: str) -> bool:
    """True if THIS session should (re)prepare the shared template.

    Migrating + stripping the ``precis_test`` template to schema-only only
    needs to happen ONCE per test run — but under ``-n auto`` every xdist
    worker is its own session and was doing it under the advisory lock, so
    ~15 redundant maintenance passes serialised into the dominant gate cost.
    Claim the work via a marker keyed by the xdist run id
    (``PYTEST_XDIST_TESTRUNUID``, shared across a run's workers): the first
    worker to INSERT it does the maintenance, the rest skip straight to
    cloning the already-prepared template. The clone itself stays per-worker.

    Called under the advisory lock, so the claim is race-free. Falls back to
    ``True`` (do the maintenance) when there's no run id (``-n0`` / no xdist)
    or the marker table can't be maintained (restricted role) — correct,
    just back to the old per-worker behaviour.
    """
    runuid = os.environ.get("PYTEST_XDIST_TESTRUNUID")
    if not runuid:
        return True  # single-process run — nothing to coordinate
    try:
        with psycopg.connect(admin_dsn, autocommit=True) as adm:
            adm.execute(
                "CREATE TABLE IF NOT EXISTS _precis_test_runs "
                "(runuid text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now())"
            )
            adm.execute(
                "DELETE FROM _precis_test_runs WHERE at < now() - interval '1 hour'"
            )
            cur = adm.execute(
                "INSERT INTO _precis_test_runs(runuid) VALUES (%s) "
                "ON CONFLICT DO NOTHING RETURNING runuid",
                (runuid,),
            )
            return cur.fetchone() is not None
    except psycopg.Error:
        return True  # can't coordinate → prepare it ourselves


# --- migration fingerprint + cached schema dump (gr514478 S5, Decision 5) --
#
# Per Decision 5 the template carries a stamp naming the migration
# fingerprint it was built at; a match skips apply_all/truncate/seeds, and
# a pg_dump of the post-maintenance template cached at
# ``<worktree>/.precis-test-schema-<fp>.sql`` rebuilds a cold template
# without replaying migrations.

_TEMPLATE_COMMENT_PREFIX = "precis-test-fp:"

#: The worktree root — ``/app`` inside the test container, the checkout on
#: the host. The dump file lives here so it survives ``compose down -v``.
_WORKTREE_ROOT = Path(os.environ.get("PRECIS_TEST_ROOT") or Path.cwd())


def _cheap_migration_sources() -> list[Any] | None:
    """``Migrator.discover_sources`` minus the ``ep.load()`` imports.

    ``precis.migrations`` entry-point values are module names by
    convention (``precis_se.migrations``); the directory resolves through
    ``find_spec`` on the TOP-LEVEL package — which locates without
    executing — instead of importing every plugin (the ~0.8 s this
    skips). ``None`` on any shape the convention doesn't cover; the
    caller then pays for full ``discover_sources`` instead.
    """
    import importlib.util

    from precis.store.migrate import (
        MIGRATIONS_PLUGIN_GROUP,
        PRECIS_PLUGIN_NAME,
        MigrationSource,
        _entry_points,
    )

    sources = [MigrationSource(PRECIS_PLUGIN_NAME, MIGRATIONS_DIR)]
    try:
        eps = _entry_points(MIGRATIONS_PLUGIN_GROUP)
    except Exception:
        return None
    for ep in eps:
        module = str(getattr(ep, "value", "")).split(":", 1)[0]
        parts = [p for p in module.split(".") if p]
        try:
            spec = importlib.util.find_spec(parts[0]) if parts else None
            locations = getattr(spec, "submodule_search_locations", None)
            base = Path(next(iter(locations))) if locations else None
            cand = base.joinpath(*parts[1:]) if base and len(parts) > 1 else base
        except Exception:
            return None
        if cand is None or not cand.is_dir():
            return None
        sources.append(MigrationSource(ep.name, cand))
    return sources


def _migration_fingerprint(*, content: bool = False) -> str:
    """sha256 over ``(plugin, version, checksum)`` of every discovered
    migration file — the same set ``apply_all`` would consider.

    Opt-in content selections also hash dispatch and precis.content SQL bytes.
    Ordinary selections neither import Content nor read dispatch migrations.
    """
    import hashlib

    from precis.store.migrate import _load_migrations

    sources = _cheap_migration_sources() or Migrator.discover_sources(MIGRATIONS_DIR)
    h = hashlib.sha256()
    for source in sources:
        try:
            files = _load_migrations(source)
        except FileNotFoundError:
            continue
        for f in files:
            h.update(f.plugin.encode("utf-8"))
            h.update(b"\0")
            h.update(f.version.encode("utf-8"))
            h.update(b"\0")
            h.update(f.checksum.encode("utf-8"))
    if content:
        from precis.testing.content import migration_bytes

        for name, data in migration_bytes():
            h.update(name.encode("utf-8"))
            h.update(b"\0")
            h.update(data)
    return h.hexdigest()


def _read_template_fp(
    admin: psycopg.Connection, name: str = _TEMPLATE_DB
) -> str | None:
    """The fingerprint stamped on the template DB, or ``None``."""
    row = admin.execute(
        "SELECT shobj_description(oid, 'pg_database') "
        "FROM pg_database WHERE datname = %s",
        (name,),
    ).fetchone()
    comment = row[0] if row else None
    if comment and comment.startswith(_TEMPLATE_COMMENT_PREFIX):
        return comment[len(_TEMPLATE_COMMENT_PREFIX) :]
    return None


def _stamp_template_fp(
    admin: psycopg.Connection, fp: str, name: str = _TEMPLATE_DB
) -> None:
    from psycopg import sql as _sql

    admin.execute(
        _sql.SQL("COMMENT ON DATABASE {} IS {}").format(
            _sql.Identifier(name),
            _sql.Literal(_TEMPLATE_COMMENT_PREFIX + fp),
        )
    )


def _template_state(admin: psycopg.Connection, name: str = _TEMPLATE_DB) -> str:
    """'missing' | 'fresh' (exists, no ``_migrations`` ledger) | 'migrated'."""
    row = admin.execute(
        "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
    ).fetchone()
    if row is None:
        return "missing"
    with psycopg.connect(_dsn_with_db(PG_TEST_DSN, name)) as conn:
        ledger = conn.execute("SELECT to_regclass('public._migrations')").fetchone()
    return "migrated" if ledger and ledger[0] else "fresh"


def _schema_dump_path(fp: str) -> Path:
    return _WORKTREE_ROOT / f".precis-test-schema-{fp}.sql"


def _write_schema_dump(fp: str, dsn: str = PG_TEST_DSN) -> None:
    """pg_dump the freshly-maintained template to the worktree cache file.

    ``_clean_dump(seed_data=True)`` gives the COPY blocks the same
    ``public, pg_temp`` local path the baseline load needs (sealed trigger
    bodies call unqualified helpers), and strips psql-only ``\\restrict``
    noise. Older fingerprints' files are pruned — the cache is one-deep.
    """
    from precis.store.schema_dump import _clean_dump, _run_pg_dump

    text = _clean_dump(_run_pg_dump("pg_dump", dsn, []), seed_data=True)
    path = _schema_dump_path(fp)
    path.write_text(text, encoding="utf-8")
    for stale in _WORKTREE_ROOT.glob(".precis-test-schema-*.sql"):
        if stale != path:
            stale.unlink(missing_ok=True)


def _load_schema_dump(
    admin: psycopg.Connection, fp: str, name: str = _TEMPLATE_DB
) -> bool:
    """Rebuild a cold template from the cached dump file. False when the
    file or the DB isn't in a loadable state, or the load fails (a
    restricted role that can't CREATE EXTENSION, say) — the caller then
    takes the migration path as before."""
    from precis.store.migrate import _execute_dump_sql

    path = _schema_dump_path(fp)
    if not path.exists():
        return False
    state = _template_state(admin, name)
    if state == "migrated":
        return False
    try:
        if state == "missing":
            admin.execute(f'CREATE DATABASE "{name}"')
        with psycopg.connect(_dsn_with_db(PG_TEST_DSN, name), autocommit=True) as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SET LOCAL statement_timeout = 0; SET LOCAL lock_timeout = 0"
                    )
                    _execute_dump_sql(cur, path.read_text(encoding="utf-8"))
            conn.execute("RESET search_path")
        _stamp_template_fp(admin, fp, name)
        return True
    except psycopg.Error:
        log.warning(
            "conftest: schema-dump load into %r failed — migrating instead",
            name,
        )
        return False


@pytest.fixture(scope="session", autouse=True)
def _initialise_test_db(request: pytest.FixtureRequest) -> Iterator[None]:
    """Give each pytest session its OWN ephemeral database — an instant
    clone of the maintained ``precis_test`` template — and drop it at
    session end. Skipped entirely when the session collected no
    ``db``-marked item (gr514478 S3): a no-DB selection then pays no
    template maintenance, no advisory lock and no ``CREATE DATABASE`` —
    the same no-op it always had when postgres was unreachable.

    The whole suite used to share one physical ``precis_test``, so per-test
    ``TRUNCATE … CASCADE`` and ``fresh_db`` drop/rebuilds deadlocked across
    concurrent sessions (CI re-trigger, sibling agents) AND even within one
    run under ``pytest-randomly`` ordering. Now each session runs
    ``CREATE DATABASE precis_test_<uuid> TEMPLATE precis_test`` — a fast
    file-copy clone that inherits the schema + the pre-installed pgvector /
    btree_gist extensions (so no superuser ``CREATE EXTENSION`` is needed),
    works against its private copy, and ``DROP``s it on teardown. Sessions
    no longer contend: the only shared step is keeping the template migrated
    and taking the clone, serialised by a short advisory lock.

    Requires the connecting role to have CREATEDB AND to be able to copy
    the template — i.e. it owns ``precis_test`` or that DB is marked
    ``IS_TEMPLATE``. One-time server setup::

        ALTER ROLE <role> CREATEDB;
        ALTER DATABASE precis_test WITH IS_TEMPLATE true;

    If cloning isn't permitted we fall back to the shared template DB (the
    old serialise-by-advisory-lock behaviour) so a restricted environment
    still runs — without per-session isolation, and a warning is logged.
    No-op when no postgres is reachable (the per-test fixtures skip instead).
    """
    global _ACTIVE_DSN
    content_requested = any(
        {"content_db", "content"}.intersection(getattr(item, "fixturenames", ()))
        for item in request.session.items
    )
    if (
        not (
            content_requested
            or any(item.get_closest_marker("db") for item in request.session.items)
        )
        or not _pg_available()
    ):
        yield
        return

    admin_dsn = _dsn_with_db(PG_TEST_DSN, "postgres")
    clone_db = f"{_TEMPLATE_DB}_{uuid.uuid4().hex[:12]}"
    clone_dsn = _dsn_with_db(PG_TEST_DSN, clone_db)

    # Serialise template maintenance + the clone across sessions. Hold the
    # (server-global) advisory lock on the `postgres` admin DB, NOT the
    # template: `CREATE DATABASE … TEMPLATE` needs zero live connections to
    # the template, and the pre-clone terminate below would otherwise kill
    # the lock connection itself.
    lock_conn = psycopg.connect(admin_dsn, autocommit=True)
    lock_conn.execute("SELECT pg_advisory_lock(%s)", (_SESSION_DB_LOCK_KEY,))
    keepalive: psycopg.Connection | None = None
    shared_fallback = False
    try:
        # Keep the template current + data-free, so every clone starts from
        # "schema + vocab, no data". apply_all is an idempotent tail apply.
        # Do it once per run (first worker claims it), not once per worker —
        # see _claim_template_maintenance.
        if _claim_template_maintenance(admin_dsn):
            fp = _migration_fingerprint(content=content_requested)
            with psycopg.connect(admin_dsn, autocommit=True) as adm:
                stamped = _read_template_fp(adm)
                if stamped == fp:
                    pass  # stamp match: no per-run migrations (Decision 5)
                elif _load_schema_dump(adm, fp):
                    pass  # cold template rebuilt from the cached dump
                else:
                    if content_requested:
                        from precis.testing.content import prepare_template

                        prepare_template(PG_TEST_DSN)
                    # rebuild_on_checksum_mismatch: the persistent template's
                    # ledger seals every applied migration's checksum, so a run
                    # after a draft was edited or renumbered would refuse once and
                    # cascade through every DB test (gr479991). Rebuilding the
                    # disposable template in place is the same reset a
                    # `compose down -v` gives, without leaving the container.
                    Migrator(
                        PG_TEST_DSN, Migrator.discover_sources(MIGRATIONS_DIR)
                    ).apply_all(rebuild_on_checksum_mismatch=True)
                    if content_requested:
                        from precis.testing.content import migrate

                        migrate(PG_TEST_DSN)
                    _truncate_data_tables(PG_TEST_DSN)
                    _stamp_template_fp(adm, fp)
                    try:
                        _write_schema_dump(fp)
                    except Exception as exc:
                        # Best-effort: the dump only speeds up a cold
                        # template — a missing pg_dump must not fail the run.
                        log.warning("conftest: schema dump not written: %s", exc)
            # Defensive reseeds on every maintenance claim — a tail-
            # migration seed emptied by a sibling worktree's older
            # _PRESERVE_TABLES never comes back via apply_all (the ledger
            # seals it), and the stamp-match / schema-dump paths never
            # replayed the INSERTs either. Idempotent and cheap.
            _ensure_vocab_seeds(PG_TEST_DSN)
        try:
            with psycopg.connect(admin_dsn, autocommit=True) as adm:
                _ensure_template_cloneable(adm)
                _sweep_orphan_clones(adm)
                # No connections to the template may exist during the clone.
                adm.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (_TEMPLATE_DB,),
                )
                # STRATEGY=FILE_COPY (PG15+): checkpoint + filesystem copy
                # instead of the default WAL_LOG, which WAL-logs every copied
                # block — much slower for template cloning, especially over the
                # container→host DB hop that dominates the gate. Falls back to
                # the default for a server too old to know the keyword.
                try:
                    adm.execute(
                        f'CREATE DATABASE "{clone_db}" TEMPLATE "{_TEMPLATE_DB}" '
                        "STRATEGY = FILE_COPY"
                    )
                except psycopg.errors.SyntaxError:
                    adm.execute(
                        f'CREATE DATABASE "{clone_db}" TEMPLATE "{_TEMPLATE_DB}"'
                    )
            # Hold a connection to the clone for the whole session so a
            # concurrent session's orphan-sweep sees it as in-use. Autocommit
            # so it never sits idle-in-transaction.
            keepalive = psycopg.connect(clone_dsn, autocommit=True)
            _ACTIVE_DSN = _with_test_timeouts(clone_dsn)
        except psycopg.errors.InsufficientPrivilege:
            msg = (
                "per-session test-DB isolation is DISABLED: the test role cannot "
                f"CREATE DATABASE, so the suite shares one physical {_TEMPLATE_DB!r} "
                "and can deadlock under concurrent / pytest-randomly runs. Fix once, "
                "as a superuser: 'ALTER ROLE <test-role> CREATEDB;' (the template "
                "IS_TEMPLATE bit is auto-set when the role owns it)."
            )
            log.warning("conftest: %s", msg)
            warnings.warn(msg, stacklevel=2)
            shared_fallback = True
            _ACTIVE_DSN = _with_test_timeouts(PG_TEST_DSN)
    finally:
        # Clone path: the lock was only needed for the clone, release now.
        # Shared fallback: hold it for the whole session (old behaviour).
        if not shared_fallback:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (_SESSION_DB_LOCK_KEY,))
            lock_conn.close()

    try:
        yield
    finally:
        _ACTIVE_DSN = PG_TEST_DSN
        if keepalive is not None:
            keepalive.close()
        if shared_fallback:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (_SESSION_DB_LOCK_KEY,))
            lock_conn.close()
        else:
            with psycopg.connect(admin_dsn, autocommit=True) as adm:
                _drop_db(adm, clone_db)


@pytest.fixture
def store() -> Iterator[Store]:
    """Yield a Store backed by the shared test DB; truncate first.

    TRUNCATE every public data table (CASCADE handles FKs) at
    fixture entry so each test starts from "schema present,
    vocabulary seeded, no data." Only the seeded vocabulary and the
    migrations ledger survive — see :data:`_PRESERVE_TABLES`. This is
    a deny-list on purpose: any new data table is wiped automatically,
    so a forgotten table can't pollute the shared DB across tests.

    Also drops :mod:`precis.budget.meter`'s process-global, short-TTL
    ``BudgetStatus`` cache (gr188847): it's keyed only by wall-clock
    TTL, not by which ``Store`` asked, so a test that trips the
    breaker against its own fake/real store (e.g.
    ``test_budget.py``'s over-cap cases) can leave a *tripped* status
    cached for up to 15s — long enough for an unrelated test's real
    (unmocked) ``breaker.gate_tier`` call, against a freshly truncated
    (zero-spend) store, to see the stale trip and wrongly refuse a
    paid tier. Resetting it here closes the whole class rather than
    patching the one flaky test.

    Same reasoning for :mod:`precis.settings`' ~60s TTL cache: it's keyed
    only by setting name, not by ``Store``, and ``meter`` now resolves the
    budget caps through it — a test that DB-overrides ``budget.hourly_usd``/
    ``budget.daily_usd`` against its own store could otherwise leak that
    value into an unrelated test's read for up to a minute.

    Skips when no postgres reachable at ``PG_TEST_DSN``.
    """
    if not _pg_available():
        pytest.skip(
            f"postgres unreachable at {PG_TEST_DSN}; set PRECIS_TEST_PG_URL "
            "or start a server to run db-tagged tests"
        )
    _truncate_data_tables(_active_dsn())
    from precis import secrets as _secrets
    from precis import settings as _settings
    from precis.budget import meter as _budget_meter
    from precis.workers import _claim as _claim_queries

    _budget_meter.bind_store(None)
    _settings.invalidate()
    # Same shape as the settings cache: ~60s TTL keyed by secret name, not by
    # Store, so a resolved secret would otherwise answer across the per-test
    # TRUNCATE for the rest of the process (gr451657).
    _secrets.invalidate()
    # Same for the convert-on-read money tables (gr510555 S3): a 1h TTL keyed
    # by database, not by Store — a cached fx_rates/price_index snapshot
    # would otherwise survive the per-test TRUNCATE and shadow newly seeded
    # cache rows.
    from precis.store._measures_ops import reset_money_tables_cache

    reset_money_tables_cache()
    # Same for the tag roster / namespace caches (gr575088): keyed by
    # database with a 120s TTL — a roster filled last test would serve
    # tags the TRUNCATE just deleted.
    from precis.store._tags_ops import reset_tag_caches

    reset_tag_caches()
    # And the band-ref sets (gr515633): 300s TTL keyed by (predicate,
    # kinds), not by Store — a resolved set would otherwise hand the next
    # test's claim sweep ref_ids the TRUNCATE already deleted.
    _claim_queries.invalidate_band_ids()
    # Same for the claim frontier floors (gr573350): keyed by (pass,
    # tier), not Store — a parked floor would otherwise keep the next
    # test's sweep scanning above the TRUNCATEd corpus's ids.
    _claim_queries.invalidate_claim_frontiers()
    s = Store.connect(_active_dsn())
    dbname = str(conninfo_to_dict(_active_dsn()).get("dbname") or "")
    # Every pre-existing client backend, idle or not: one opened by an earlier
    # test that turns active mid-test is not this test's leak.
    before = _live_backends(dbname, any_state=True) if _LEAKCHECK else set()
    try:
        yield s
    finally:
        s.close()
        if _LEAKCHECK:
            leaked = _leaked_backends(dbname, before)
            if leaked:
                nodeid = os.environ.get("PYTEST_CURRENT_TEST", "?").split(" ")[0]
                if _LEAKCHECK == "fail":
                    raise AssertionError(
                        f"test leaked {len(leaked)} DB connection(s) "
                        f"(pids {sorted(leaked)}) — close every Store/pool/worker "
                        "it opens (use a context manager or an explicit .close()).\n"
                        + _describe_backends(dbname, leaked)
                    )
                logpath = os.environ.get("PRECIS_TEST_LEAK_LOG")
                if logpath:
                    with open(logpath, "a", encoding="utf-8") as fh:
                        fh.write(f"{len(leaked)}\t{nodeid}\n")


@pytest.fixture
def content_db(store: Store) -> Iterator[psycopg.Connection[Any]]:
    """Opt into dispatch core beside the legacy schema on the existing clone."""
    from precis.testing.content import content_connection

    with content_connection() as connection:
        yield connection


@pytest.fixture
def content(content_db: psycopg.Connection[Any]) -> Content:
    """Content bound to a test actor and a deterministic eight-dimensional model."""
    from precis.testing.content import bound_content

    return bound_content(content_db)


@pytest.fixture
def fresh_db() -> Iterator[str]:
    """Yield a DSN pointing at a freshly-stripped test DB.

    Contract: schema is gone (every public table / view / sequence
    dropped) — caller is responsible for re-applying migrations.
    Migration-runner tests (``test_migrate.py``, ``test_initial_
    migration.py``) rely on this so they can assert "starting from
    nothing, the runner produces …".

    For handler / store tests that want a migrated DB with no data,
    use the ``store`` fixture instead — it's much cheaper (truncate
    vs. drop+rebuild).
    """
    if not _pg_available():
        pytest.skip(
            f"postgres unreachable at {PG_TEST_DSN}; set PRECIS_TEST_PG_URL "
            "or start a server to run db-tagged tests"
        )
    # Resolve the restore's sources NOW, before the test body runs. Tests
    # like test_migrate_plugin.py patch ``migrate._entry_points`` with a fake
    # plugin list, and ``monkeypatch`` is undone only after this teardown
    # (an autouse fixture sets it up before us). Discovering at teardown
    # rebuilt the schema with the fake list, leaving every real plugin's
    # tables and seed rows (se_blocks, chunk_kinds 'pathway_body') missing
    # for the rest of the worker — hidden while each plugin test module
    # re-ran its own SQL, red in CI's shard 4 once those seeders went.
    restore_sources = Migrator.discover_sources(MIGRATIONS_DIR)
    _drop_all_public_objects(_active_dsn())
    yield _active_dsn()
    # Restore the schema for downstream tests in the same session.
    # The next ``store`` fixture call would otherwise fail because
    # the tables it wants to TRUNCATE don't exist.
    #
    # ``apply_all`` is ledger-idempotent, so it restores the schema but NOT
    # the seed rows whenever the body left a full ``_migrations`` ledger
    # behind — which the baseline path does by construction (the snapshot is
    # schema-only and carries the ledger). Reseed explicitly, or every later
    # test in this worker sees an empty vocab table (gr408184).
    # discover_sources: a bare Path is a core-only source, which left the
    # precis.migrations plugin tables (se, pathway, ...) unapplied (gr458360).
    # The rebuild flag keeps teardown self-healing if a test left a
    # drifted ledger (e.g. it applied a hand-mutated migration file).
    Migrator(_active_dsn(), restore_sources).apply_all(
        rebuild_on_checksum_mismatch=True
    )
    _ensure_vocab_seeds(_active_dsn())


@pytest.fixture
def drop_public_objects() -> Callable[[str], None]:
    """Return the drop-all-public-objects helper (preserves extensions).

    For tests that build the schema more than one way in a single body —
    e.g. the baseline-vs-replay convergence test, which drops between the
    two builds. Exposed as a fixture so tests don't import conftest
    internals directly.
    """
    return _drop_all_public_objects


@pytest.fixture
def runtime_with_store(store: Store) -> PrecisRuntime:
    """Runtime backed by the shared test DB."""
    return PrecisRuntime(config=PrecisConfig(), hub=boot(store=store))


@pytest.fixture
def hub(store: Store) -> Hub:
    """Hub bound to the test store + a MockEmbedder at the right dim."""
    from precis.embedder import MockEmbedder

    return Hub(store=store, embedder=MockEmbedder(dim=store.embedding_dim()))


@pytest.fixture
def hub_no_embedder(store: Store) -> Hub:
    """Hub with the test store but no embedder (lex-only code paths)."""
    return Hub(store=store)


# ---------------------------------------------------------------------------
# Cross-suite parse helpers
# ---------------------------------------------------------------------------


def id_of(body: str) -> int:
    """Parse ``id=N`` out of a create / update / tag ack response body.

    Robust against trailing punctuation in the TOON ``Next:`` trailer
    (``delete(kind='memory', id=42)`` would otherwise pollute a
    ``rsplit("=", 1)[1]`` parse with the close paren). Looks for the
    first occurrence of ``id=`` after the leading ``created <kind>``
    / ``updated <kind>`` / ``tagged <kind>`` clause and strips any
    trailing ``).,`` characters.

    Used by every per-handler test that needs the assigned numeric id
    of a freshly-put numeric ref. The same shape lives inline in
    test_todo_tree / test_schedule / test_nursery — moved here so a
    future trailer reword (Slice-3 ack changes, etc.) is a one-line
    fix instead of a sweep.

    Universal handles: the create-ack now reads ``created <kind> <handle>.``
    (e.g. ``created memory me158.``). Prefer the first record handle in
    the ack's leading line; fall back to the ``id=N`` / ``id=pa<N>`` form
    (still used by update/tag acks, code-less kinds and the paper acquire
    mint ack).
    """
    from precis.utils import handle_registry

    head = body.split("\n", 1)[0]
    for tok in head.replace(",", " ").replace(".", " ").split():
        parsed = handle_registry.parse(tok)
        if parsed is not None and not parsed[1]:  # a record (non-chunk) handle
            return parsed[2]
    return int(
        body.split("id=", 1)[1]
        .split()[0]
        .rstrip(",.()")
        .strip("'\"")
        .removeprefix("pa")
    )


_FRAME_NONCE = re.compile(r"b=[A-Z2-9]{4}")


def denonce(body: str) -> str:
    """Normalise the record frame's per-response nonce (gr739333).

    ``<record … b=XXXX>`` mints a fresh nonce per response, so two reads
    of the same record legitimately differ in ``b=`` alone. Tests that
    compare two responses for equality run both through this first.
    """
    return _FRAME_NONCE.sub("b=NONCE", body)


def unframe(body: str) -> str:
    """A single-record read's text inside its record frame (gr739333).

    Asserts ``body`` opens with the ``<record …>`` line, then drops it and
    its matching close line, so a test pins the record's own first line
    (``# todo 3``, the fisheye head) where it now sits.
    """
    from precis.utils import record_frame

    assert body.startswith("<record "), body[:200]
    inner = record_frame.unframe(body)
    assert inner != body, body[:200]
    return inner


def record_handle(store: Store, slug: str, *, kind: str = "paper") -> str:
    """The universal record handle (e.g. ``pa123``) for a
    slug-addressed ref — the form output now emits for the record itself."""
    from precis.utils import handle_registry

    ref = store.get_ref(kind=kind, id=slug)
    assert ref is not None, f"no live {kind} {slug!r}"
    return handle_registry.format_handle(kind, ref.id)


def chunk_handle(store: Store, slug: str, *, kind: str = "paper", ord: int = 0) -> str:
    """The universal chunk handle (e.g. ``pc40``) for a
    slug-addressed ref's body chunk at ``ord``.

    The cutover replaced the legacy ``slug~pos`` in search/read output with
    this computed handle; tests that asserted the old form now resolve the
    chunk_id here and compute the handle the same way the emitters do.
    """
    from precis.utils import handle_registry

    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT c.chunk_id FROM chunks c "
            "JOIN ref_identifiers ri ON ri.ref_id = c.ref_id "
            "WHERE ri.id_kind = 'cite_key' AND ri.id_value = %s AND c.ord = %s",
            (slug, ord),
        ).fetchone()
    assert row is not None, f"no chunk for {slug}~{ord}"
    return handle_registry.format_handle(kind, int(row[0]), chunk=True)


# ---------------------------------------------------------------------------
# Schema lifecycle helpers
# ---------------------------------------------------------------------------

# Data tables that get TRUNCATEd between tests. Order doesn't
# matter (TRUNCATE … CASCADE handles FKs) but they're listed
# child-before-parent for readability. Vocabulary tables are
# explicitly NOT in this list — the migration seeds them and
# every test depends on the seed data.
# Truncation is a DENY-list, not an allow-list: every public base table is
# wiped between tests EXCEPT the ones named here. This is deliberate — an
# allow-list silently rots (every feature that adds a data table — worker_logs,
# cad_nodes, cluster_*, host_heartbeat, … — has to remember to register it, and
# the forgotten ones accumulate across the shared ``precis_test`` DB and poison
# count-based assertions, e.g. test_status_sql's `assert 6 == 3`). The
# preserve-set is small and stable: the migrations ledger plus the seeded
# vocabulary every test relies on. CASCADE handles FK ordering in one shot.
_PRESERVE_TABLES: frozenset[str] = frozenset(
    {
        "task_recipes",
        # Migrations ledger — never data.
        "_migrations",
        # Dispatch registry rows survive the same reset as legacy vocabulary.
        "core.migration",
        "core.type",
        "core.link_type",
        "core.actor",
        "core.provider",
        "core.embedder",
        # Seeded vocabulary (populated by migrations; tests depend on it).
        "kinds",
        "chunk_kinds",
        "relations",
        "actors",
        "providers",
        "embedders",
        "summarizers",
        "kind_provider",  # vocab mapping, seeded by 0022
        # 0185: which kind list the revision triggers were last built from;
        # truncating it would desync it from the (preserved) triggers.
        "revision_trigger_state",
        "news_sources",  # seeded reference rows, 0033
        "tag_axes",  # seeded display-rank registry, 0256
        "material_properties",  # seeded property registry, 0092 (core + proposed)
        "component_categories",  # seeded category registry, 0093 (core + proposed)
        "component_specs",  # seeded spec registry, 0093 (core + proposed)
        "rxn_properties",  # seeded property registry, 0157 (core + proposed)
        # 0188: legacy unit -> SI factors, keyed by the taxon's (table, key); the
        # views, their insert trigger and precis_measure_taxon read it, and the
        # taxa it describes are minted lazily here (refs is wiped per test)
        "measure_unit_compat",
        # Design-core vocabulary, seeded by 0162: the scenario presets
        # (prototype / small_batch / mass_production), their service
        # environments, and the standard load-case library. Per-design rows
        # (design_scenario_link, exemptions, history, states) are DATA and
        # are truncated like everything else.
        "design_scenarios",
        "design_service_environments",
        "design_load_cases",
        "external_rate_limits",  # seeded provider rate/quota limits, 0121
        "llm_account",  # seeded LLM account/pool ledger, 0280
    }
)

#: Schemas neither reset helper touches. Both helpers cover every user
#: schema the catalog lists (``schema_dump.USER_SCHEMA_PREDICATE``: not
#: PostgreSQL's own, not an extension's), so a module that keeps its tables
#: in its own schema is reset with no registration here. ``vault`` (0059) is
#: the one exception, and only because that is what the helpers did while
#: they named ``public`` literally: the vault tests clear ``vault.secrets``
#: and provision ``vault._key`` themselves, and the baseline tests drop the
#: schema by hand (``test_schema_baseline._drop_schema``).
_PRESERVE_SCHEMAS: frozenset[str] = frozenset({"vault"})

#: One catalog round trip per reset, as before: every base / partitioned
#: table (``pg_tables``' own relkind filter) of every user schema.
_RESET_TABLES_SQL = (
    "SELECT n.nspname, c.relname FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    f"WHERE c.relkind IN ('r', 'p') AND {USER_SCHEMA_PREDICATE} "
    "AND n.nspname <> ALL(%s)"
)

#: The user schemas the drop helper works through, each with whether an
#: extension is installed into it (such a schema is emptied, never dropped).
_RESET_SCHEMAS_SQL = (
    "SELECT n.nspname, EXISTS ("
    "SELECT 1 FROM pg_extension e WHERE e.extnamespace = n.oid) "
    f"FROM pg_namespace n WHERE {USER_SCHEMA_PREDICATE} "
    "AND n.nspname <> ALL(%s) ORDER BY n.nspname"
)


def _is_preserved_table(schema: str, table: str) -> bool:
    """A bare :data:`_PRESERVE_TABLES` entry names a ``public`` table; a
    table in any other schema is preserved as ``schema.table``."""
    name = table if schema == "public" else f"{schema}.{table}"
    return name in _PRESERVE_TABLES


def _quoted(identifier: str) -> str:
    """``identifier`` as a double-quoted SQL identifier."""
    return '"' + identifier.replace('"', '""') + '"'


def _qualified(schema: str, name: str) -> str:
    """``"schema"."name"`` with both identifiers quoted."""
    return f"{_quoted(schema)}.{_quoted(name)}"


def _run_with_lock_retry(conn: psycopg.Connection, stmt: str) -> None:
    """Run a lock-taking statement (TRUNCATE / DROP), retrying on deadlock
    or lock-timeout. A test that leaks a connection (a worker or pool not
    closed) can briefly hold a RowExclusiveLock that collides with the next
    fixture's AccessExclusiveLock under pytest-randomly ordering. The leak
    is transient — the writer finishes and releases — so a short retry
    succeeds. This is the privilege-free alternative to terminating the
    other backend (a non-superuser test role can't ``pg_terminate_backend``);
    ``lock_timeout`` keeps a single wait bounded so we retry rather than
    block, and a true deadlock cycle aborts us (not the leaker) so we retry
    too."""
    conn.execute("SET lock_timeout = '5s'")
    for attempt in range(10):
        try:
            conn.execute(stmt)
            return
        except (psycopg.errors.DeadlockDetected, psycopg.errors.LockNotAvailable):
            if attempt == 9:
                raise
            time.sleep(0.1 * (attempt + 1))


def _truncate_data_tables(dsn: str) -> None:
    """TRUNCATE every data table of every user schema — all of them except
    the seeded vocabulary / ledger in :data:`_PRESERVE_TABLES` and the
    schemas in :data:`_PRESERVE_SCHEMAS`. Idempotent.

    The schemas come from the catalog, not a literal ``public``: a table a
    module keeps in its own schema would otherwise carry rows from one test
    into the next without any test failing.
    """
    with psycopg.connect(dsn, autocommit=True) as conn:
        present = conn.execute(
            _RESET_TABLES_SQL, (sorted(_PRESERVE_SCHEMAS),)
        ).fetchall()
        targets = [
            _qualified(schema, table)
            for schema, table in sorted(present)
            if not _is_preserved_table(schema, table)
        ]
        if not targets:
            return
        # `measures` refuses TRUNCATE (append-only, migration 0187) unless the
        # session says this is test cleanup; this connection is direct, not
        # pooled, so a session SET stays on it.
        conn.execute("SET precis.allow_measures_truncate = 'on'")
        # Single TRUNCATE so CASCADE is one round-trip; RESTART IDENTITY
        # so per-test ref_ids start from 1 (predictable across runs).
        _run_with_lock_retry(
            conn, f"TRUNCATE TABLE {', '.join(targets)} RESTART IDENTITY CASCADE"
        )


def _drop_all_public_objects(dsn: str) -> None:
    """Take every user schema back to what a fresh database holds.

    The name is historical: the schemas come from the catalog
    (:data:`_RESET_SCHEMAS_SQL`), not a literal ``public``.

    - ``public`` is emptied — every table / view / sequence and every
      function no extension owns — and kept: a fresh database has it, and
      the extensions (vector, btree_gist) live in it. Those need superuser
      to recreate and the test role doesn't have it.
    - Any other user schema is dropped whole, since a fresh database has no
      such schema and the migration that owns it creates it again. A schema
      an extension is installed into is emptied like ``public`` instead.
    - :data:`_PRESERVE_SCHEMAS` (``vault``) is left as it is.

    The next ``Migrator.apply_all`` rebuilds the schema from scratch.
    """
    with psycopg.connect(dsn, autocommit=True) as conn:
        # The whole body below is destructive — assert the same
        # precis_test* line the migrator's rebuild guard does before
        # the first DROP (gr517938).
        from precis.store.migrate import assert_disposable_database

        assert_disposable_database(conn)
        schemas = conn.execute(
            _RESET_SCHEMAS_SQL, (sorted(_PRESERVE_SCHEMAS),)
        ).fetchall()
        for schema, hosts_extension in schemas:
            if schema == "public" or hosts_extension:
                _drop_schema_objects(conn, schema)
            else:
                _run_with_lock_retry(
                    conn, f"DROP SCHEMA IF EXISTS {_quoted(schema)} CASCADE"
                )


def _drop_schema_objects(conn: psycopg.Connection, schema: str) -> None:
    """Drop every table / view / sequence and non-extension function in
    ``schema``, keeping the schema and whatever an extension put in it."""
    # Drop views first (they may depend on tables we're about
    # to drop); then tables CASCADE; then orphan sequences.
    for kind, drop_kw in (
        ("VIEW", "CASCADE"),
        ("TABLE", "CASCADE"),
        ("SEQUENCE", "CASCADE"),
    ):
        rows = conn.execute(
            "SELECT relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s "
            "  AND c.relkind = %s",
            (schema, {"VIEW": "v", "TABLE": "r", "SEQUENCE": "S"}[kind]),
        ).fetchall()
        for (name,) in rows:
            _run_with_lock_retry(
                conn, f"DROP {kind} IF EXISTS {_qualified(schema, name)} {drop_kw}"
            )
    # Drop leftover functions written by our migrations (e.g. the
    # future WORM trigger). EXCLUDE functions owned by extensions
    # — pgvector et al. install ``vector_in``, ``btree_gist_ops``,
    # etc. in public, and dropping those nukes the extension's
    # operators. The pg_depend EXISTS predicate filters them out.
    funcs = conn.execute(
        "SELECT format('%%I.%%I(%%s)', n.nspname, p.proname, "
        "pg_get_function_identity_arguments(p.oid)) "
        "FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = %s AND p.prokind = 'f' "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM pg_depend d "
        "     WHERE d.objid = p.oid AND d.deptype = 'e'"
        "  )",
        (schema,),
    ).fetchall()
    for (sig,) in funcs:
        # Drop by schema-qualified identity signature, not bare
        # name: 0244 overloads file_gripe_readonly ((text) and
        # (text, text)), and a name-only DROP raises
        # AmbiguousFunction on the pair.
        _run_with_lock_retry(conn, f"DROP FUNCTION IF EXISTS {sig} CASCADE")


def _ensure_vocab_seeds(dsn: str) -> None:
    """Re-apply every defensive vocab reseed, in dependency order.

    Each ``_ensure_*_seed`` is individually idempotent and cheap when the
    tier is intact, so this is safe to call from any path that may have
    rebuilt the schema without replaying the seeding migrations' INSERTs.
    """
    _ensure_material_seed(dsn)
    _ensure_component_seed(dsn)
    _ensure_rxn_seed(dsn)
    _ensure_design_core_seed(dsn)
    _ensure_tag_axes_seed(dsn)


def _ensure_tag_axes_seed(dsn: str) -> None:
    """Defensive reseed of ``tag_axes`` (0256) — same tail-migration
    hazard as :func:`_ensure_material_seed`: a sibling whose conftest
    lacks ``tag_axes`` in ``_PRESERVE_TABLES`` TRUNCATEs the seed out of
    the shared template, and ``apply_all`` won't replay it."""
    seed_file = MIGRATIONS_DIR / "0256_tag_axes.sql"
    if not seed_file.exists():
        return  # this checkout predates tag_axes; nothing to seed
    from precis.store.migrate import _execute_dump_sql

    with psycopg.connect(dsn, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT to_regclass('public.tag_axes') IS NOT NULL"
        ).fetchone()
        if not (exists and exists[0]):
            return  # 0256 hasn't applied yet; apply_all's own run will seed it
        n = conn.execute("SELECT count(*) FROM tag_axes").fetchone()
        if n and n[0] > 0:
            return  # seed intact — nothing to repair
        log.warning(
            "conftest: tag_axes seed missing on %r — "
            "re-applying 0256's seed directly (see _ensure_tag_axes_seed)",
            dsn,
        )
        # Same driver Migrator.apply_all uses for a migration's raw SQL
        # body (handles the file's own BEGIN/COMMIT under autocommit).
        with conn.transaction():
            with conn.cursor() as cur:
                _execute_dump_sql(cur, seed_file.read_text(encoding="utf-8"))


def _ensure_material_seed(dsn: str) -> None:
    """Defensive reseed of ``material_properties``'s ``core`` tier.

    Unlike ``kinds``/``relations`` — seeded by early migrations baked into
    ``baseline/schema.sql``'s ``COPY`` blocks, so *every* full replay or
    baseline-load restores them — the ``material`` kind's registry seed
    lives only in tail migration ``0092_material_kind.sql``'s two
    ``INSERT ... ON CONFLICT DO NOTHING`` statements. ``Migrator.apply_all``
    treats a migration it has already recorded as done and skips it
    unconditionally, so if anything ever empties this ONE table on the
    shared template (e.g. an out-of-sync sibling worktree whose older
    ``conftest.py`` lacks ``material_properties`` in its own
    ``_PRESERVE_TABLES`` and ``TRUNCATE``s it out from under this one) the
    seed never comes back on its own — every session clone descends from a
    template stuck at "table exists, zero rows" forever.

    Re-executes 0092's own SQL directly (bypassing the ``_migrations``
    ledger check) whenever the ``core`` tier is missing. Safe to call any
    time: the file is written idempotent for exactly this reason
    (``CREATE TABLE IF NOT EXISTS`` / ``ON CONFLICT ... DO NOTHING``), so a
    call that finds everything already seeded is a no-op read plus a
    harmless re-INSERT-nothing. Called once per test run (see
    ``_claim_template_maintenance``) against the shared template — every
    per-session clone inherits the fix from there.
    """
    seed_file = MIGRATIONS_DIR / "0092_material_kind.sql"
    if not seed_file.exists():
        return  # this checkout predates the material kind; nothing to seed
    from precis.store.migrate import _execute_dump_sql

    with psycopg.connect(dsn, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT to_regclass('public.material_properties') IS NOT NULL"
        ).fetchone()
        if not (exists and exists[0]):
            return  # 0092 hasn't applied yet; apply_all's own run will seed it
        core_count = conn.execute(
            "SELECT count(*) FROM material_properties WHERE status = 'core'"
        ).fetchone()
        if core_count and core_count[0] > 0:
            return  # seed intact — nothing to repair
        log.warning(
            "conftest: material_properties core seed missing on %r — "
            "re-applying 0092's seed directly (see _ensure_material_seed)",
            dsn,
        )
        # Same driver Migrator.apply_all uses for a migration's raw SQL body
        # (handles the file's own BEGIN/COMMIT under autocommit=True — see
        # the comment on that call site).
        with conn.transaction():
            with conn.cursor() as cur:
                _execute_dump_sql(cur, seed_file.read_text(encoding="utf-8"))


def _ensure_rxn_seed(dsn: str) -> None:
    """Defensive reseed of ``rxn_properties``' ``core`` tier — the ``rxn``
    kind's analogue of :func:`_ensure_material_seed`. Same rationale: the seed
    lives only in tail migration ``0157_rxn_kind.sql``'s ``INSERT ... ON
    CONFLICT DO NOTHING``, which ``Migrator.apply_all`` skips once recorded, so
    an emptied table never refills on its own.

    Re-executes 0157's own SQL directly (bypassing the ``_migrations`` ledger
    check) whenever the ``core`` tier is missing. Safe to call any time — the
    file is idempotent for exactly this reason.
    """
    seed_file = MIGRATIONS_DIR / "0157_rxn_kind.sql"
    if not seed_file.exists():
        return  # this checkout predates the rxn kind; nothing to seed
    from precis.store.migrate import _execute_dump_sql

    with psycopg.connect(dsn, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT to_regclass('public.rxn_properties') IS NOT NULL"
        ).fetchone()
        if not (exists and exists[0]):
            return  # 0157 hasn't applied yet; apply_all's own run will seed it
        core_count = conn.execute(
            "SELECT count(*) FROM rxn_properties WHERE status = 'core'"
        ).fetchone()
        if core_count and core_count[0] > 0:
            return  # seed intact — nothing to repair
        log.warning(
            "conftest: rxn_properties core seed missing on %r — re-applying "
            "0157's seed directly (see _ensure_rxn_seed)",
            dsn,
        )
        with conn.transaction():
            with conn.cursor() as cur:
                _execute_dump_sql(cur, seed_file.read_text(encoding="utf-8"))


def _ensure_design_core_seed(dsn: str) -> None:
    """Defensive reseed of the design-core presets — the scenario/
    service-environment/load-case analogue of :func:`_ensure_material_seed`.
    Same rationale: the seed lives only in tail migration
    ``0162_design_core.sql``'s ``INSERT ... ON CONFLICT DO NOTHING``
    statements, which ``Migrator.apply_all`` skips once recorded, so a
    table emptied by an out-of-sync sibling worktree never refills.

    Probed on ``design_scenarios``'s ``core`` tier (the three presets);
    re-executes 0162's own idempotent SQL when it is missing.
    """
    seed_file = MIGRATIONS_DIR / "0162_design_core.sql"
    if not seed_file.exists():
        return  # this checkout predates the design core; nothing to seed
    from precis.store.migrate import _execute_dump_sql

    with psycopg.connect(dsn, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT to_regclass('public.design_scenarios') IS NOT NULL"
        ).fetchone()
        if not (exists and exists[0]):
            return  # 0162 hasn't applied yet; apply_all's own run will seed it
        core_count = conn.execute(
            "SELECT count(*) FROM design_scenarios WHERE status = 'core'"
        ).fetchone()
        if core_count and core_count[0] > 0:
            return  # seed intact — nothing to repair
        log.warning(
            "conftest: design_scenarios core seed missing on %r — re-applying "
            "0162's seed directly (see _ensure_design_core_seed)",
            dsn,
        )
        with conn.transaction():
            with conn.cursor() as cur:
                _execute_dump_sql(cur, seed_file.read_text(encoding="utf-8"))


def _ensure_component_seed(dsn: str) -> None:
    """Defensive reseed of ``component_categories``/``component_specs``'
    ``core`` tiers — the ``component`` kind's analogue of
    :func:`_ensure_material_seed`. Same rationale: the seed lives only in
    the tail migrations' ``INSERT ... ON CONFLICT DO NOTHING`` statements,
    so it needs the same defensive reseed guard material needed (see that
    function's docstring for the full "why").

    Re-executes 0093 / 0152 / 0163's own SQL directly (bypassing the
    ``_migrations`` ledger check) whenever any of the three tiers they seed
    is missing. Safe to call any time — the files are idempotent for
    exactly this reason.
    """
    seed_files = [
        MIGRATIONS_DIR / "0093_component_kind.sql",
        MIGRATIONS_DIR / "0152_component_geometry_specs.sql",
        MIGRATIONS_DIR / "0163_component_head_form_specs.sql",
        MIGRATIONS_DIR / "0190_thread_size_st.sql",
        MIGRATIONS_DIR / "0205_bom_consolidation_roles.sql",
    ]
    seed_files = [f for f in seed_files if f.exists()]
    if not seed_files:
        return  # this checkout predates the component kind; nothing to seed
    from precis.store.migrate import _execute_dump_sql

    with psycopg.connect(dsn, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT to_regclass('public.component_categories') IS NOT NULL"
        ).fetchone()
        if not (exists and exists[0]):
            return  # 0093 hasn't applied yet; apply_all's own run will seed it
        # BOTH halves of 0093's seed, and the spec half is probed with a
        # discriminator that only 0093 can satisfy: a core spec **scoped
        # to a category**. A bare "any core spec exists" test is not
        # enough — 0152 seeds ten *universal* core specs of its own, so
        # after it runs the table is non-empty even when every one of
        # 0093's rows is missing.
        #
        # That state is reachable, and was: the baseline dump carries the
        # `_migrations` ledger but no seed rows, so a DB built from it has
        # 0093 marked applied (its INSERTs never re-run) while 0152, being
        # newer than the baseline, runs for real. Categories-only guard →
        # early return → 0093's category-scoped specs (thread_size,
        # thread_pitch, length, grade, drive_type, …) stay missing. It
        # surfaced far downstream as an se catalog derivation reporting
        # "screw needs length" for a component whose mint had silently
        # skipped exactly those four specs.
        # ``component_specs`` is seeded by THREE migrations, so each needs its
        # own discriminator — a probe that only one of them can satisfy would
        # declare the seed intact while another's rows are missing. 0163's
        # head-form specs are the case that bit: the categories and 0093's
        # category-scoped specs were both present, the guard returned early,
        # and `head_form` / `head_angle` stayed missing — surfacing far
        # downstream as a seatclamp mint reporting "skipped" for an ISO 10642
        # countersunk screw, CI-only and green locally.
        has_roles_col = conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'component_specs' "
            "AND column_name = 'spec_roles'"
        ).fetchone()
        role_probe = (
            "SELECT count(*) FROM component_specs WHERE spec_roles <> '{}'::jsonb"
            if has_roles_col and has_roles_col[0]
            else "SELECT 0"
        )
        counts = conn.execute(
            "SELECT (SELECT count(*) FROM component_categories "
            "        WHERE status = 'core'), "
            "       (SELECT count(*) FROM component_specs "
            "        WHERE status = 'core' AND category_id IS NOT NULL), "
            "       (SELECT count(*) FROM component_specs "
            "        WHERE spec_id = 'head_form'), "
            f"       ({role_probe})"
        ).fetchone()
        if counts and all(c > 0 for c in counts):
            return  # every half intact — nothing to repair
        log.warning(
            "conftest: component seed incomplete on %r (categories=%s, "
            "scoped specs=%s, head_form=%s) — re-applying the component "
            "seed migrations directly (see _ensure_component_seed)",
            dsn,
            *(counts or (None, None, None)),
        )
        with conn.transaction():
            with conn.cursor() as cur:
                for seed_file in seed_files:
                    _execute_dump_sql(cur, seed_file.read_text(encoding="utf-8"))


def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Fail at the exact test that leaves the design-core seed empty
    (``PRECIS_WATCH_SEED=1``, gr408184).

    Teardown rather than setup, so the reported nodeid is the test that DID
    it rather than the next innocent one to notice.
    """
    global _seed_probe
    if not _WATCH_SEED:
        return
    if _SEED_WATCH_EXEMPT_FIXTURES & set(getattr(item, "fixturenames", ())):
        return
    conn = _seed_probe_conn()
    if conn is None:
        return
    try:
        row = conn.execute(
            "SELECT count(*) FROM design_scenarios WHERE status = 'core'"
        ).fetchone()
    except Exception:
        # Table absent (a schema-rebuild test on its own DB) or the connection
        # died — neither is the emptying we're hunting.
        _seed_probe = None
        return
    if row is not None and row[0] == 0:
        db = conninfo_to_dict(_active_dsn()).get("dbname")
        raise AssertionError(
            f"gr408184: design_scenarios core seed EMPTY after {item.nodeid} "
            f"(db={db!r}) — this test is the offender"
        )


# ---------------------------------------------------------------------------
# @pytest.mark.needs_kind("<kind>") — tests that stay in precis-mcp but need a
# kind that ships in another package (pcb: precis-pcb, se: precis-se).
# ---------------------------------------------------------------------------

NEEDS_KIND_MARKER = (
    "needs_kind(kind): the test needs the handler of this kind, which is "
    "served by the package precis-<kind> (pcb, se). Skipped with the reason "
    '"needs the <kind> kind (precis-<kind>)" when no handler for the kind is '
    "installed; runs by itself once the package is. Search for the marker to "
    "find every test waiting for a re-integration."
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", NEEDS_KIND_MARKER)


def _kind_installed(kind: str) -> bool:
    from precis.dispatch import plugin_handler_class

    return plugin_handler_class(kind) is not None


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip every ``needs_kind`` test whose kind has no installed handler."""
    for item in items:
        for mark in item.iter_markers("needs_kind"):
            if not mark.args:
                raise pytest.UsageError(
                    f"{item.nodeid}: needs_kind takes the kind name, "
                    '@pytest.mark.needs_kind("pcb")'
                )
            kind = str(mark.args[0])
            if not _kind_installed(kind):
                item.add_marker(
                    pytest.mark.skip(reason=f"needs the {kind} kind (precis-{kind})")
                )
                break
