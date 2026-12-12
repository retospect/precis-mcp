"""Pytest fixtures (sync, psycopg 3).

Phase 1 fixtures: hub, runtime — stateless. Used by all tests that
don't touch the DB.

Phase 2 fixtures: store — postgres-backed. Tests that exercise the
store layer take ``store`` directly.

Test-DB lifecycle
-----------------

``precis_test`` (owner ``precis_test``, password set in
``PRECIS_TEST_PG_URL``) is a **template**, never the database a
test touches. Every pytest process — the session at ``-n0``, each
xdist worker at ``-n6`` — clones it into a private
``precis_test_<uuid>`` at session start and drops it at session
end (``_initialise_test_db``). That clone is the cross-process
isolation boundary: no test can fail because a sibling session or
worker shares its physical DB.

Template maintenance runs once per run (first worker claims it
under an advisory lock) and is keyed by a sha256 fingerprint over
the discovered migration files, stamped into the template's
``COMMENT ON DATABASE``. A stamp match skips ``apply_all``, the
truncate and the vocab seeds — no per-run migrations. A cold or
stale template is rebuilt by loading the cached dump at
``./.precis-test-schema-<fp>.sql`` (written after each maintenance
run, gitignored), falling back to ``apply_all`` +
truncate + seeds when no dump matches — including the
``rebuild_on_checksum_mismatch`` path (gr479991) for a draft
edited or renumbered since the template applied it. The whole
fixture is skipped when the session collected no ``db``-marked
item: a no-DB selection pays no lock, no maintenance and no
``CREATE DATABASE``.

Within a process, per-test isolation is by ``TRUNCATE … CASCADE``
of every data table at ``store`` fixture entry — fast (ms scale),
and preserves the seeded vocabulary tables (``kinds``,
``chunk_kinds``, ``relations``, ``actors``, ``providers``,
``embedders``, ``summarizers``) the migration
installs and that almost every handler test depends on.

Why not ephemeral DBs per test? Per-test CREATE DATABASE +
migrations costs ~1 s × hundreds of tests = unusable for tight
loops. TRUNCATE+CASCADE costs sub-millisecond and gives the same
isolation guarantee.

Order dependence is probed, not assumed away: ``scripts/test
--random`` runs the selection under pytest-randomly (seed
printed; ``PRECIS_RANDOM_SEED=N`` reproduces an order). A test
that only passes in declaration order violates this contract —
per-worker clone across processes, per-test TRUNCATE within one.

Setup (one-time, as the postgres superuser):

    CREATE ROLE precis_test WITH LOGIN PASSWORD '<pw>';
    CREATE DATABASE precis_test OWNER precis_test;
    \\c precis_test
    CREATE EXTENSION vector;
    CREATE EXTENSION btree_gist;
    CREATE EXTENSION pgcrypto;   -- secrets vault (migration 0059)
    GRANT ALL ON SCHEMA public TO precis_test;

Then export:

    PRECIS_TEST_PG_URL=postgresql://precis_test:<pw>@host.docker.internal:5432/precis_test

pgvector + btree_gist are pre-installed because they're "untrusted"
extensions only superuser can ``CREATE EXTENSION``. The migrations
use ``IF NOT EXISTS`` so they're no-ops once installed.

Rolled-back fixtures and the pool
---------------------------------
A test that stages state inside ``store.pool.connection()`` and rolls it
back at the end (``conn.rollback()`` — transactional DDL, a NOT VALID
CHECK, marker rows such as ``chunk_embeddings_kind_ready``) sees that
state on that connection only. Any read run through a *different* pooled
connection — a second ``store.pool.connection()`` checkout, or a
``Store`` method that checks one out itself — sees the committed state,
not the staged one. Probes of uncommitted state (``_ann_route``,
``ann_route_plan`` against a marker the test just inserted) must take
the same ``conn`` (gr515078).

Connection-leak guard
---------------------
Per-worker DB isolation means a worker's tests run sequentially against
its own clone, so a connection left open by one test blocks the next
test's TRUNCATE for the full ``lock_timeout`` (the ~5 s "setup" stalls
that used to show in ``--durations``). The ``store`` fixture diffs live
backends across each test and, by default, **fails** a test that leaks
one (``PRECIS_TEST_LEAKCHECK`` → ``report``/``off`` to soften). The
boot-time oracle-sync daemon (``dispatch.boot`` F11) was the one real
offender; it's disabled session-wide via ``PRECIS_ORACLE_AUTO_REINGEST``.
"""

from __future__ import annotations

import faulthandler
import fnmatch
import importlib.util
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
import uuid
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

# gr495146: an OpenMP runtime reads OMP_STACKSIZE once, when the first
# OMP carrier in its process initialises — on macOS (512 KB default
# worker stack) a floor set after that init is too late, and tblite
# segfaulted in its error callback. Tests no longer dlopen tblite
# (tests/_tblite.py probes it with find_spec), but the floor must still
# precede third-party and project imports because conftest is the
# earliest code an xdist worker runs: whichever process ends up loading
# tblite reads the value its environ held at init — a Linux worker's
# in-process calculator reads this worker's environ, and the spawned
# IsolatedTBLite child on a torch-bearing darwin leg is a fresh
# interpreter that inherits this os.environ at spawn.
# relax._xtb_calculator keeps its own setdefault for non-pytest callers.
os.environ.setdefault("OMP_STACKSIZE", "1G")
# gr8889115: force UV_NO_SYNC=1 unconditionally for the whole pytest session
# before third-party/project imports and before any test runs, so every child
# that inherits os.environ cannot sync the writable container venv mid-suite
# under live xdist workers.
os.environ["UV_NO_SYNC"] = "1"
# gr829798: concurrent native threads may put the hosted macOS runners
# under memory pressure. The xdist crash alone cannot establish the cause.
# Apply the defaults before imports can initialise NumPy's BLAS backend.
# To raise the OpenMP cap above two, set both OMP_NUM_THREADS and
# OMP_THREAD_LIMIT before starting pytest.
if sys.platform == "darwin":
    for _var in (
        "OMP_NUM_THREADS",
        "OMP_THREAD_LIMIT",
        "OPENBLAS_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ.setdefault(_var, "2")

import pytest
from _pytest.junitxml import xml_key

from precis.config import PrecisConfig
from precis.dispatch import Hub, boot
from precis.hints import HintBus
from precis.runtime import PrecisRuntime
from tests import _env_guard, _testmon_shim, _worker_budget
from tests._network import _no_outbound_network  # noqa: F401 (autouse fixture)
from tests._node import require_node  # noqa: F401  (fixture for needs_node)
from tests._repo_git import require_repo_git  # noqa: F401  (fixture for needs_repo_git)
from tests._timing import COVERAGE_ENV

# The database fixtures live in the ``precis.testing`` plugin so the test trees
# of precis's plugin packages can load them too (``pytest_plugins =
# ["precis.testing"]``). This tree loads the same plugin; the names below are
# what its tests import from here (``from tests.conftest import id_of``).
pytest_plugins = ["precis.testing"]

from precis.testing.db import (  # noqa: F401
    MIGRATIONS_DIR,
    PG_TEST_DSN,
    _active_dsn,
    _drop_all_public_objects,
    _dsn_with_db,
    _pg_available,
    _provision_vault_key,
    _truncate_data_tables,
    chunk_handle,
    denonce,
    id_of,
    record_handle,
    unframe,
)

# Test DSN. Default targets the local-dev convention
# (postgres at host.docker.internal:5432, role + db both
# ``precis_test``); override via env when running elsewhere.
# struct_relax mints refuse loudly when PRECIS_DFT_NODE is unset (no
# node-literal default since the 2026-08-29 spruce retirement); deploy always
# renders it in prod, so tests get a stand-in. Module-level (not a fixture):
# struct_relax captures the env into ``_NODE`` at import, which happens at
# collection — before any session fixture runs. Tests of the unset behavior
# monkeypatch ``struct_relax._NODE`` / delenv per-test.
os.environ.setdefault("PRECIS_DFT_NODE", "dft-test-node")
# The server's default tool surface is ``dispatch``. The suite's server tests
# were written against the seven typed verb tools, which stay selectable for
# one more release, so the suite pins that surface here, before
# ``precis.server`` is first imported (it registers its tools at import). The
# dispatch surface has its own tests (``tests/test_mcpd_*``,
# ``test_token_budget_dispatch.py``); ``test_dispatch_profile_is_default``
# clears the pin to read the default. The pin goes when ``typed`` is deleted.
os.environ.setdefault("PRECIS_MCP_PROFILE", "typed")


log = logging.getLogger(__name__)


# --- hang-stack artifacts (gr514873) --------------------------------------
# pytest-timeout's thread method (pyproject ``timeout_method = "thread"``)
# fails a test that outlives ``timeout = 300`` — but under ``-n auto`` its
# stack dump goes to the *worker's* captured stderr, which xdist drops when
# the wedged process has to be SIGKILLed ("node down", no stacks — three
# container runs to isolate the gripe's hang). So each worker ALSO writes
# every thread's stack to its own artifact file: armed per-test at the
# item's effective timeout + margin (a test that the injected fail can't
# unstick keeps dumping every interval), then ``pytest_terminal_summary``
# on the controller names the files in the run's output — no re-running
# ``-n0 --timeout=120`` to diagnose.
_HANG_DUMP_DIR = Path(__file__).resolve().parent.parent / ".test-hang-stacks"
_RSS_LOG_RETENTION_S = 7 * 24 * 60 * 60
#: Seconds added to a test's effective timeout before the file dump fires;
#: negative = BEFORE it. pytest-timeout's thread method os._exit(1)s the
#: worker AT the timeout, so a dump armed after it never ran — a timeout
#: kill left no stack. Firing early gets the stack on disk first (and still
#: covers C-level hangs / lock wedging the injected fail cannot unstick).
_HANG_DUMP_MARGIN_S = -5
_hang_dump_fh: Any = None  # this process's open artifact handle
_hang_dump_path: Path | None = None  # its path, for the clean-run unlink


def _hang_worker_name(config: pytest.Config) -> str:
    """Name from ``workerinput`` — only a real xdist worker carries it.
    ``PYTEST_XDIST_WORKER`` is set in worker env and leaks into any
    subprocess a test spawns, mislabelling a serial child's artifact."""
    workerinput = getattr(config, "workerinput", None)
    return str(workerinput["workerid"]) if workerinput is not None else "main"


def _hang_armed(config: pytest.Config) -> bool:
    """Workers and serial runs arm; the xdist controller never runs tests
    (its ``dsession`` plugin marks it) and would only leave an empty file."""
    return getattr(config, "workerinput", None) is not None or (
        config.pluginmanager.get_plugin("dsession") is None
    )


def _hang_effective_timeout(item: pytest.Item) -> float:
    """The timeout pytest-timeout will enforce on this item: its
    ``@pytest.mark.timeout(N)`` wins, then ``--timeout``, then the ini.
    0/None disables the arm (the mark's own way to opt out)."""
    mark = item.get_closest_marker("timeout")
    if mark is not None and mark.args:
        return float(mark.args[0])
    try:
        cli = item.config.getoption("timeout")
    except (AttributeError, ValueError):
        cli = None
    if cli:
        return float(cli)
    ini = item.config.getini("timeout")
    return float(ini) if ini else 300.0


def _prune_stale_rss_logs() -> None:
    """Keep recent alarms for diagnosis and expire old logs across sessions."""
    cutoff = time.time() - _RSS_LOG_RETENTION_S
    for path in _HANG_DUMP_DIR.glob("rss-*.log"):
        # Another session may have already removed this file.
        with suppress(OSError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                path.unlink()


def pytest_sessionstart(session: pytest.Session) -> None:
    """Open this process's hang artifact and arm the collection-phase dump.

    The ini ``faulthandler_timeout`` (600) covers collection; each test's
    setup then re-arms at its own effective timeout + margin — there is
    only one ``dump_traceback_later`` timer per process, so the per-test
    arm replaces both this and the builtin plugin's."""
    global _hang_dump_fh, _hang_dump_path
    _env_guard.record_session_start(session)
    _testmon_shim.report_checked_targets(session.config)
    if getattr(session.config, "workerinput", None) is None:
        _prune_stale_rss_logs()
    if not _hang_armed(session.config):
        return
    try:
        _HANG_DUMP_DIR.mkdir(exist_ok=True)
        path = (
            _HANG_DUMP_DIR
            / f"hang-{_hang_worker_name(session.config)}-{os.getpid()}.log"
        )
        _hang_dump_fh = path.open("w", encoding="utf-8")
        _hang_dump_path = path
    except OSError:
        return
    try:
        fh_timeout = float(session.config.getini("faulthandler_timeout") or 600)
        faulthandler.dump_traceback_later(fh_timeout, file=_hang_dump_fh, repeat=True)
    except (ValueError, OSError):
        pass


def pytest_runtest_setup(item: pytest.Item) -> None:
    if _hang_dump_fh is None:
        return
    timeout_s = _hang_effective_timeout(item)
    faulthandler.cancel_dump_traceback_later()
    if timeout_s <= 0:
        return
    _hang_dump_fh.write(f"\n# ===== {item.nodeid} =====\n")
    _hang_dump_fh.flush()
    faulthandler.dump_traceback_later(
        max(timeout_s + _HANG_DUMP_MARGIN_S, 1.0), file=_hang_dump_fh, repeat=True
    )


_DSN_PASSWORD_RE = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(@)", re.I)


def _redact_dsn_passwords(text: str) -> str:
    """``scheme://user:secret@host`` -> ``scheme://user:***@host`` (gr523994:
    a dump held the test DB URL with its inline password)."""
    return _DSN_PASSWORD_RE.sub(r"\1***\2", text)


def _hang_redact_file(path: Path) -> None:
    """Rewrite ``path`` with DSN passwords masked. faulthandler writes
    straight to the fd, so redaction can only happen after the fact."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        redacted = _redact_dsn_passwords(text)
        if redacted != text:
            path.write_text(redacted, encoding="utf-8")
    except OSError:
        pass


_COVERAGE_OUTCOME_ENV = "PRECIS_COVERAGE_OUTCOME_FILE"


class _CoverageOutcomePlugin:
    """Record post-selection collection, terminal test outcomes, exact failed
    node ids, collection errors, and xdist worker crashes so
    ``scripts/lib/coverage_manifest.py`` decides run completeness from a
    private structured receipt independent of JUnit formatting."""

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.collected_ids: set[str] = set()
        self.reported_ids: set[str] = set()
        self.failed_ids: set[str] = set()
        self.collection_errors = 0
        self.worker_crashes = 0
        self.crash_items = 0

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        if session.items:
            self.collected_ids.update(item.nodeid for item in session.items)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(
        self, node: Any, ids: Sequence[str]
    ) -> None:
        self.collected_ids.update(ids)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.collection_errors += 1

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        # xdist's handle_crashitem emits a synthetic report with when="???".
        # That signals a worker crash, not a completed test outcome.
        if report.when == "???":
            return
        if report.when == "call" or (report.when == "setup" and not report.passed):
            self.reported_ids.add(report.nodeid)
        if report.when in ("setup", "call", "teardown") and report.failed:
            self.failed_ids.add(report.nodeid)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: object | None) -> None:
        if error is not None:
            self.worker_crashes += 1

    @pytest.hookimpl(optionalhook=True)
    def pytest_handlecrashitem(self, crashitem: str, report: Any, sched: Any) -> None:
        self.crash_items += 1

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        collected = (
            len(self.collected_ids)
            if self.collected_ids
            else int(getattr(session, "testscollected", 0))
        )
        reported = (
            len(self.reported_ids & self.collected_ids)
            if self.collected_ids
            else len(self.reported_ids)
        )
        dsession = self.config.pluginmanager.get_plugin("dsession")
        failed_nodes = (
            int(getattr(dsession, "_failed_nodes_count", 0))
            if dsession is not None
            else 0
        )
        worker_crashes = max(self.worker_crashes, self.crash_items, failed_nodes)
        interrupted = bool(
            session.shouldstop
            or session.shouldfail
            or (dsession is not None and getattr(dsession, "shouldstop", False))
        )
        failed_tests = sorted(self.failed_ids)

        outcome_file = os.environ.get(_COVERAGE_OUTCOME_ENV)
        if outcome_file:
            out_path = Path(outcome_file)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            payload = (
                json.dumps(
                    {
                        "version": 1,
                        "collected": collected,
                        "reported": reported,
                        "collection_errors": self.collection_errors,
                        "worker_crashes": worker_crashes,
                        "interrupted": interrupted,
                        "failed_tests": failed_tests,
                    },
                    indent=1,
                    sort_keys=True,
                )
                + "\n"
            )
            fd, tmp_name = tempfile.mkstemp(
                dir=out_path.parent, prefix=".coverage-outcome.tmp-"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp_name, out_path)
            except BaseException:
                Path(tmp_name).unlink(missing_ok=True)
                raise

        xml = self.config.stash.get(xml_key, None)
        if xml is not None:
            xml.add_global_property("precis_collected", str(collected))
            xml.add_global_property("precis_reported", str(reported))
            xml.add_global_property(
                "precis_collection_errors", str(self.collection_errors)
            )
            xml.add_global_property("precis_worker_crashes", str(worker_crashes))
            xml.add_global_property("precis_interrupted", "1" if interrupted else "0")


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    _env_guard.verify_session_end(session)
    # The controller owns the XML report. Attach the history before pytest
    # writes it so the nightly shard's JUnit artifact carries the readings.
    xml = session.config.stash.get(xml_key, None)
    if xml is not None:
        for alarm_path, readings in _rss_history(session.config):
            xml.add_global_property(alarm_path.name, "\n".join(readings))

    global _hang_dump_fh, _hang_dump_path
    faulthandler.cancel_dump_traceback_later()
    if _hang_dump_fh is not None:
        _hang_dump_fh.close()
        _hang_dump_fh = None
    path, _hang_dump_path = _hang_dump_path, None
    if path is not None:
        _hang_redact_file(path)
    if path is not None and not _hang_dumped(path):
        # Clean run: only per-test headers, no stacks. Delete so logs do
        # not pile up and the summary never re-reports an old file.
        path.unlink(missing_ok=True)


def _hang_dumped(path: Path) -> bool:
    """The file caught a real dump — not just the per-test ``# =====``
    headers every worker writes. faulthandler's dump body starts each
    thread section with ``Thread ``."""
    try:
        return "Thread " in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


_RSS_SESSION_ID = pytest.StashKey[str]()


def _rss_session_id(config: pytest.Config) -> str:
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        return str(workerinput["precis_rss_session_id"])
    if _RSS_SESSION_ID not in config.stash:
        config.stash[_RSS_SESSION_ID] = uuid.uuid4().hex
    return config.stash[_RSS_SESSION_ID]


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    node.workerinput["precis_rss_session_id"] = _rss_session_id(node.config)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    _env_guard.collect_worker_drift(node)


def _rss_history(config: pytest.Config) -> Iterator[tuple[Path, list[str]]]:
    session_id = _rss_session_id(config)
    for path in sorted(_HANG_DUMP_DIR.glob(f"rss-{session_id}-*.log")):
        try:
            readings = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if readings:
            yield path, readings


def pytest_terminal_summary(
    terminalreporter: Any, exitstatus: int, config: pytest.Config
) -> None:
    """Name captured hang stacks and print this session's RSS alarms.

    The controller can read worker files even when xdist reports a crash
    without its cause. Thresholded teardown readings can miss an in-test
    spike or a kill before the next sample (gr839759).
    """
    hits = [p for p in sorted(_HANG_DUMP_DIR.glob("hang-*.log")) if _hang_dumped(p)]
    for p in hits:  # a killed worker never reached its own sessionfinish
        _hang_redact_file(p)
    if hits:
        terminalreporter.write_sep("=", "worker hang stack dumps (gr514873)")
        for p in hits:
            terminalreporter.write_line(f"  {p} — every thread's stack")
    rss_hits = list(_rss_history(config))
    if rss_hits:
        terminalreporter.write_sep("=", "worker RSS alarms (gr788515)")
        for path, readings in rss_hits:
            terminalreporter.write_line(f"  {path.name}")
            for reading in readings:
                terminalreporter.write_line(f"    {reading}")
    _env_guard.report_terminal_summary(terminalreporter, config)


_rss_alarmed_mb: float | None = None


def _record_worker_rss(item: pytest.Item) -> None:
    global _rss_alarmed_mb
    try:
        grown = _worker_budget.rss_alarm(_rss_alarmed_mb)
    except Exception:
        # A raise here skips teardown_exact, which cascades "previous item was
        # not torn down properly" onto every later item — telemetry must never
        # break teardown (gr788515: a test's os.sysconf patch did exactly that).
        return
    if grown is None:
        return
    worker = _hang_worker_name(item.config)
    session_id = _rss_session_id(item.config)
    path = _HANG_DUMP_DIR / f"rss-{session_id}-{worker}-{os.getpid()}.log"
    # Close each append so the evidence survives a worker kill and pytest capture.
    message = _redact_dsn_passwords(
        f"gr788515: {worker} RSS {grown:.0f} MiB after {item.nodeid}"
    )
    try:
        with path.open("a", encoding="utf-8") as report:
            report.write(f"{message}\n")
    except Exception as exc:
        item.warn(pytest.PytestWarning(f"{message} (cannot write {path}: {exc})"))
    _rss_alarmed_mb = grown


def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Cancel the per-test hang dump and record the worker's RSS. (The design-core
    seed watch's teardown half lives in ``precis.testing.db``.)"""
    faulthandler.cancel_dump_traceback_later()
    _record_worker_rss(item)


def pytest_addoption(
    parser: pytest.Parser, pluginmanager: pytest.PytestPluginManager
) -> None:
    # gr514909 + gr514400: ``-p no:xdist`` unloads pytest-xdist, but addopts'
    # ``-n auto --max-worker-restart=0`` (pyproject) and any injected ``-nN``
    # (scripts/test's default -n6) then fail the arg parse — "unrecognized
    # arguments: -n" — before a single test could run serially. Options
    # added here register before the final parse, so no-op stand-ins for
    # the xdist names let the args parse and the run just goes single-process.
    # A blocked ``-p no:xdist`` leaves no plugin registered under "xdist"
    # when initial conftests load; when xdist IS active its real options
    # exist already and these are never added (a duplicate -n would raise).
    if pluginmanager.get_plugin("xdist") is None:
        shim = parser.getgroup(
            "xdist-shim",
            "no-op stand-ins for pytest-xdist options when the plugin is "
            "disabled (-p no:xdist) — the run is serial either way",
        )
        # _addoption, not addoption: lowercase short options are reserved
        # for pytest core and plugins, and -n is exactly the plugin flag
        # being stood in for — public addoption() refuses it on purpose.
        shim._addoption(
            "-n",
            "--numprocesses",
            metavar="N",
            default=None,
            help="pytest-xdist is disabled; accepted and ignored (serial run)",
        )
        shim.addoption(
            "--max-worker-restart",
            metavar="N",
            default=None,
            help="pytest-xdist is disabled; accepted and ignored",
        )
    parser.addoption(
        "--shard",
        default=None,
        metavar="K/N",
        help="Run only shard K of N (1-based). The partition is by test "
        "FILE: each file's path is hashed (crc32) into one of N buckets, "
        "so the N shards partition the suite exactly, a file's tests stay "
        "together (module fixtures build once per gate, not once per "
        "shard), and any subset of shards is reproducible on its own. CI "
        "(check.yml) hands each Linux shard only its own files to "
        "collect; a bare --shard run skips non-shard files at collection "
        "(pytest_ignore_collect), and the deselect in "
        "pytest_collection_modifyitems stays the partition's safety net.",
    )


def _load_shard_pins() -> dict[int, dict[str, int]]:
    """``{n: {test file: 0-based shard}}`` from tests/shard_weights.json, the
    time-balanced file pins, one table per shard count CI runs — the
    gate's 10 and the macOS `test-other` legs' 2
    (scripts/shard-weights regenerates it; scripts/ci-shard-plan picks
    the count). Missing file → no pins."""
    path = Path(__file__).parent / "shard_weights.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        int(n): {k: int(v) for k, v in t.items()} for n, t in data["tables"].items()
    }


_SHARD_PINS = _load_shard_pins()


def shard_index(nodeid: str, n: int) -> int:
    """0-based shard for ``nodeid`` under an ``n``-way split, by FILE: the
    key is the node id's path part, pinned through the table for ``n``
    (only when shard_weights.json has one), else crc32 — not ``hash()``:
    Python salts str hashes per process, and xdist workers each collect
    independently — every process must agree on the partition. File-level
    so a module's tests stay together and module-scoped fixtures build
    once per gate, not once per shard; scripts/lib/shard_partition.py
    carries the same function for the workflow side
    (tests/test_ci_shards.py pins them equal). Each id maps to exactly
    one shard, so the shards partition the suite whatever the pins say."""
    path = nodeid.split("::", 1)[0]
    pinned = _SHARD_PINS.get(n, {}).get(path)
    if pinned is not None:
        return pinned
    return zlib.crc32(path.encode("utf-8")) % n


def parse_shard(spec: str) -> tuple[int, int]:
    """``"K/N"`` → ``(K, N)`` with ``1 <= K <= N``; raises ``pytest.UsageError``
    on anything else."""
    try:
        k_s, n_s = spec.split("/", 1)
        k, n = int(k_s), int(n_s)
    except ValueError:
        raise pytest.UsageError(f"--shard expects K/N, got {spec!r}") from None
    if n < 1 or not 1 <= k <= n:
        raise pytest.UsageError(f"--shard {spec!r}: need 1 <= K <= N")
    return k, n


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Collect only this ``--shard``'s test files; skip the rest pre-import.

    Without a file list — check.yml's macOS ``test-other`` legs run a
    bare ``pytest --shard K/2`` — every xdist worker collected the whole
    ~2.4k-file suite, and module import plus assertion-rewrite alone ate
    most of the leg's 180-min timeout (run 46774897447, gr830681). The
    key here is the file's path exactly as ``shard_index`` sees it in a
    node id (``path.relative_to(rootpath)``), so collection keeps only
    what the deselect would have kept. Explicitly named file args are
    initial paths — pytest skips this hook for them — and stay covered
    by the deselect in ``pytest_collection_modifyitems`` below."""
    spec = config.getoption("--shard")
    if not spec or collection_path.is_dir():
        return None
    if collection_path.suffix != ".py" or not any(
        fnmatch.fnmatch(collection_path.name, pattern)
        for pattern in config.getini("python_files")
    ):
        return None
    k, n = parse_shard(spec)
    try:
        rel = collection_path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    if shard_index(rel, n) != k - 1:
        return True
    return None


# --- slice-lane bare-suite refusal (gr626270) --------------------------------
# A builder session (``run_slice.slice_env`` stamps ``PRECIS_SLICE_ID``)
# runs its pytest on the slice host: the host venv is not the gate's
# container, and one ``uv run pytest -n6 tests/`` held the lane's box at
# load ~30 for an hour while ``scripts/test``'s containerised path went
# unused. A lane's pytest is only the land lint's named-file steps; a
# bare selection — the no-arg default, or any directory arg — is
# refused here, before collection. Inside ``scripts/test``'s container
# the var is absent by construction (only ``PRECIS_TEST_ENV`` /
# ``PRECIS_TEST_PASSENV`` forwards env in), and the in-container
# ``PRECIS_TEST_PG_URL`` vetoes the check even if it is forwarded, so
# the gate's own full-suite runs never trip it.
_SLICE_SUITE_REFUSAL = (
    "refused: a bare full-suite pytest on a builder lane (gr626270). "
    "Run `scripts/test <paths>` for the tests your diff touches, "
    "`scripts/test` for the whole suite; host-side `uv run pytest` is "
    "only for the land lint's named-file steps "
    "(`uv run pytest -n0 tests/<file>.py`)."
)


def _arg_is_named_test(arg: Any) -> bool:
    """``arg`` (a ``config.args`` entry) selects a test FILE — the land
    lint's ``uv run pytest <file>`` shape: an existing file or a path
    that names one (``tests/x.py``, ``tests/x.py::Test::test``)."""
    path = Path(str(arg).split("::", 1)[0])
    return path.suffix == ".py" or path.is_file()


def _refuse_bare_suite_on_a_slice(config: pytest.Config) -> None:
    """Exit a pytest run under a slice session unless every collection
    arg names a test file (see the section comment above)."""
    if not os.environ.get("PRECIS_SLICE_ID"):
        return
    if os.environ.get("PRECIS_TEST_PG_URL"):
        return  # inside scripts/test's container; the lane env never sets this
    args = [str(a) for a in getattr(config, "args", [])]
    if args and all(_arg_is_named_test(a) for a in args):
        return
    pytest.exit(_SLICE_SUITE_REFUSAL, returncode=int(pytest.ExitCode.USAGE_ERROR))


# --- lock-pin skew refusal (gr564507) -----------------------------------------
# pytest-inner.sh's preflight runs check-lock-pins.py, but that check only
# WARNS: a stale precis-dev image (autocatpath 0.43.0 baked while uv.lock
# pinned 0.48.0) printed the warning and then ran a 31-minute full suite that
# failed against the wrong engine — the environment, not the change, at
# fault. A warning nobody can act on mid-run is not a gate, so the suite
# itself refuses here for scripts/test, at pytest_configure — before collection
# and before any fixture touches the database (scripts/test has already started the
# throwaway precis-test-db container by then; that step belongs to the
# runner, not to pytest). The same check governs: the module the preflight
# runs is imported and its `stale_packages` decides, so this refusal can
# never disagree with the warning it replaces. Only an install the checker
# itself accepts repairs it: for a git-pinned dep the installed dist must
# record the locked commit in direct_url.json — a rebuild
# (scripts/build-image) records that commit. A local wheel is diagnostic
# only. The ship gate and direct pytest invocations own their environment
# setup separately. In particular, pre-qland's source-only lint must be
# able to land engine-pin bumps before the next test image is built.
# Opt-out PRECIS_LOCK_SKEW_ALLOW=1 exists for diagnosing the environment
# itself; a verdict it lets through is not authoritative.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_CHECK_LOCK_PINS_PATH = _REPO_ROOT / "scripts" / "lib" / "check-lock-pins.py"
_UV_LOCK_PATH = _REPO_ROOT / "uv.lock"

_InstalledState = tuple[str, str | None]


class _LockSkewCheckError(RuntimeError):
    """The skew check could not produce a verdict."""


_LOCK_SKEW_REFUSAL = """refused: installed package(s) differ from uv.lock:
  {stale}
builder image stale: coordinator task
On a fleet builder, report this refusal as the final handoff line:
tests: NOT RUN — builder image stale: coordinator task
This environment predates the lockfile, so a test verdict under it is not
authoritative (gr564507: a warned-but-continuing run burned 31 minutes and
failed against the stale engine, not the change under test).
repair:  scripts/build-image precis-dev — the durable fix. For a git-pinned
         dep the check accepts only an install that records the locked
         commit in direct_url.json; a rebuild bakes exactly that, a local
         wheel never does. The private catpath fetch reads the host's
         `gh auth token` (GH_TOKEN -> BuildKit secret; never an image layer
         or the container env). Credential missing -> `gh auth login` (or
         export GH_TOKEN) and rebuild; without it the fetch fails.
diagnose only:  PRECIS_LOCK_SKEW_ALLOW=1 skips this refusal — under
         scripts/test forward it with
         PRECIS_TEST_ENV="PRECIS_LOCK_SKEW_ALLOW=1" scripts/test ... —
         e.g. for the local-wheel UV_WITH overlay. A verdict under the
         override is not authoritative."""

_LOCK_SKEW_UNVERIFIED = """refused: the uv.lock skew check could not run — {why}.
An unverified environment cannot produce an authoritative test verdict, so
the run stops here rather than trust a check that failed silently.
repair:  fix the cause named above and rerun. To diagnose the environment
         itself: PRECIS_LOCK_SKEW_ALLOW=1 — under scripts/test forward it
         with PRECIS_TEST_ENV="PRECIS_LOCK_SKEW_ALLOW=1" scripts/test ... —
         a verdict under the override is not authoritative."""


def _load_lock_pin_checker() -> Any:
    """Import scripts/lib/check-lock-pins.py (outside ``src`` — no package)."""
    spec = importlib.util.spec_from_file_location(
        "precis_check_lock_pins", _CHECK_LOCK_PINS_PATH
    )
    if spec is None or spec.loader is None:
        raise _LockSkewCheckError(f"cannot load {_CHECK_LOCK_PINS_PATH}")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        raise _LockSkewCheckError(f"{_CHECK_LOCK_PINS_PATH}: {exc}") from exc
    return mod


def _lock_pin_stale(
    installed: Callable[[str], _InstalledState | None] | None = None,
) -> list[str]:
    """Installed runtime dists whose version/commit disagrees with uv.lock.

    Detection delegates to the checker's own ``stale_packages`` — the list
    is the preflight warning's, bit for bit — then each entry is classified
    from ``locked_pins`` + the installed state: a *version* skew (installed
    version absent from the lock) versus a *revision* skew at the locked
    version (wrong git commit — a wheel records none and can never pass).
    ``installed`` injects the per-name ``(version, commit)`` lookup for
    tests; ``None`` reads this process's real distributions. Any failure to
    verify raises ``_LockSkewCheckError``: an unchecked environment is not
    a clean one.
    """
    if not _CHECK_LOCK_PINS_PATH.is_file():
        raise _LockSkewCheckError(f"checker missing: {_CHECK_LOCK_PINS_PATH}")
    if not _UV_LOCK_PATH.is_file():
        raise _LockSkewCheckError(f"lockfile missing: {_UV_LOCK_PATH}")
    mod = _load_lock_pin_checker()
    read_state = installed or mod.installed_state

    def lookup(name: str) -> _InstalledState | None:
        try:
            return read_state(name)
        except Exception as exc:
            raise _LockSkewCheckError(
                f"cannot read installed metadata (including direct_url.json) for {name}"
            ) from exc

    try:
        lock_text = _UV_LOCK_PATH.read_text(encoding="utf-8")
        pins = mod.locked_pins(lock_text)
        stale = mod.stale_packages(lock_text, lookup)
        enriched = []
        for line in stale:
            name = line.split(" (", 1)[0]
            state = lookup(name)
            if state is None:  # stale_packages only lists installed dists
                enriched.append(line + " — version skew")
                continue
            version = mod._public(state[0])
            commits = [c for v, c in pins.get(name, []) if v == version]
            if commits:
                locked = next((c for c in commits if c), "?")
                line += (
                    f" — revision skew at locked version {version}: installed "
                    f"commit {state[1] or 'none recorded'}, uv.lock pins {locked}"
                )
            else:
                line += " — version skew"
            enriched.append(line)
        return enriched
    except _LockSkewCheckError:
        raise
    except Exception as exc:
        raise _LockSkewCheckError(f"checker failed: {exc!r}") from exc


def _refuse_skewed_engine_image(
    installed: Callable[[str], _InstalledState | None] | None = None,
) -> None:
    """Exit the run when the env's runtime pins disagree with uv.lock."""
    if os.environ.get("PRECIS_LOCK_SKEW_ALLOW") == "1":
        return
    try:
        stale = _lock_pin_stale(installed)
    except _LockSkewCheckError as exc:
        pytest.exit(
            _LOCK_SKEW_UNVERIFIED.format(why=exc),
            returncode=int(pytest.ExitCode.USAGE_ERROR),
        )
    if stale:
        pytest.exit(
            _LOCK_SKEW_REFUSAL.format(stale="\n  ".join(stale)),
            returncode=int(pytest.ExitCode.USAGE_ERROR),
        )


def _check_canonical_test_image() -> None:
    # scripts/test always exports this setting, including when bridging is
    # disabled. The cache key may be empty, so it cannot identify the runner.
    if "PRECIS_TEST_AUTOBRIDGE" in os.environ:
        _refuse_skewed_engine_image()


@pytest.hookimpl(hookwrapper=True)
def pytest_cmdline_main(config: pytest.Config) -> Iterator[None]:
    # xdist builds its worker specs in this hook, before pytest_configure.
    # Three traced workers at the observed ~5.4 GB RSS each leave no room
    # for PostgreSQL and the OS on the 16 GB hosted runner (gr829660).
    if os.environ.get(COVERAGE_ENV) == "1" and config.pluginmanager.hasplugin("xdist"):
        requested = config.getoption("maxprocesses")
        config.option.maxprocesses = min(requested, 2) if requested else 2
    # gr788515: keep workers x ~5 GB inside the container's mem_limit.
    fit = _worker_budget.max_workers(_worker_budget.cgroup_limit_bytes())
    if fit is not None and config.pluginmanager.hasplugin("xdist"):
        requested = config.getoption("maxprocesses")
        config.option.maxprocesses = min(requested, fit) if requested else fit
    yield


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    _testmon_shim.force_impact_selection(config)
    _check_canonical_test_image()
    _refuse_bare_suite_on_a_slice(config)
    config.addinivalue_line(
        "markers",
        "allow_network: explicitly permit outbound Python sockets for an integration test; "
        "prefer injected transports. Nanopub publication remains blocked.",
    )
    # gr558530: testmon crashes on extensionless files; no-op without testmon.
    _testmon_shim.install()
    # Register structured JUnit completeness tracking ONLY on coverage-producer
    # runs (PRECIS_COVERAGE_RUN=1, set by scripts/test --coverage and
    # check.yml's coverage-db-shard); every other run registers nothing new.
    if (
        os.environ.get(COVERAGE_ENV) == "1"
        and getattr(config, "workerinput", None) is None
        and not config.pluginmanager.has_plugin("_precis_coverage_outcome")
    ):
        config.pluginmanager.register(
            _CoverageOutcomePlugin(config), "_precis_coverage_outcome"
        )
    config.addinivalue_line(
        "markers",
        "db: test requires a reachable PostgreSQL server at "
        "PRECIS_TEST_PG_URL (default postgresql://localhost/precis_test). "
        "Auto-skipped when unreachable.",
    )
    config.addinivalue_line(
        "markers",
        "slow: heavy compute/E2E test (10s+); a large share of suite "
        "wall-clock lives in the marked cluster. Deselected by default in "
        "every LOCAL lane — `scripts/test --fast`, `scripts/test --impacted` "
        "(gr261537) and, since this marker's cluster grew, the ship gate "
        "itself (`scripts/ship --slow` or PRECIS_GATE_SLOW=1 restores the "
        "full set). The marked cluster is still run on every push by "
        "check.yml's 10 Linux shards (they deselect only `nightly`) and by "
        "the nightly matrix. See docs/conventions/testing.md.",
    )
    config.addinivalue_line(
        "markers",
        "mp_live: calls the live Materials Project API (needs "
        "PRECIS_MP_API_KEY). Opt-in: skipped unless the -m expression names "
        "mp_live, so no default lane, gate or CI shard touches the network.",
    )
    config.addinivalue_line(
        "markers",
        "no_cov: cannot run under the coverage tracer (a native crash or "
        "OOM that takes the xdist worker down with it — gr543576; or a "
        "throughput assert whose measured CPU the tracer inflates — "
        "gr701510). Only "
        "check.yml's coverage-db job deselects it (-m 'not no_cov'); every "
        "other lane, the nightly full shape included, still runs it.",
    )
    config.addinivalue_line(
        "markers",
        "nightly: too heavy for the ship gate (>=30 s CI — the bar was "
        ">240 s before me580555's 5-minute gate-fast leg made it moot; "
        "moved to the nightly run). check.yml's gate shape (ci/**, "
        "release/** and PR) deselects it with -m 'not nightly' in both "
        "legs — the blocking gate-fast selection and the soak shards; "
        "the full "
        "shape (schedule, workflow_dispatch full=true) and local "
        "scripts/test / scripts/nightly carry no -m filter, so it still "
        "runs there. Items are auto-tagged 'slow' below, so every local "
        "-m 'not slow' lane skips them as well. See "
        "docs/conventions/testing.md.",
    )


def pytest_collection_finish(session: pytest.Session) -> None:
    _testmon_shim.report_checked_targets(session.config, items=session.items)


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Auto-tag every test that uses ``store`` / ``hub`` / ``runtime_with_store``
    with the ``db`` marker. Lets ``-m 'not db'`` deselect the whole
    DB suite in environments that opt out."""
    db_fixtures = {
        "store",
        "hub",
        "hub_no_embedder",
        "runtime_with_store",
        "fresh_db",
    }
    mp_live_opted_in = "mp_live" in (config.getoption("markexpr", "") or "")
    for item in items:
        fixturenames = getattr(item, "fixturenames", ())
        if db_fixtures.intersection(fixturenames):
            item.add_marker(pytest.mark.db)
        # Nightly-only implies heavy: tag `slow` so the -m 'not slow' local
        # lanes (--fast, --impacted, --selected, the local gate) skip it too.
        if item.get_closest_marker("nightly") is not None:
            item.add_marker(pytest.mark.slow)
        if not mp_live_opted_in and item.get_closest_marker("mp_live") is not None:
            item.add_marker(pytest.mark.skip(reason="opt-in live MP test: -m mp_live"))

    spec = config.getoption("--shard")
    if spec:
        k, n = parse_shard(spec)
        keep = [it for it in items if shard_index(it.nodeid, n) == k - 1]
        drop = [it for it in items if shard_index(it.nodeid, n) != k - 1]
        if drop:
            config.hook.pytest_deselected(items=drop)
        items[:] = keep


# ---------------------------------------------------------------------------
# Stateless fixtures (no DB)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_connection_scope() -> Iterator[None]:
    """Undo any read-scope signal a test leaves behind (gr512233 review).

    ``current_scope()`` reads process-global state: the
    ``PRECIS_MCP_SERVE_READ_ONLY`` env var, the ``_serve_read_only``
    flag ``server._restrict_to_read_verbs`` sets, and the boot probe's
    ``_boot_read_only`` verdict. Tests exercise all three in-process
    with no serve/boot teardown, so a leak would scope every later
    test on the same xdist worker ``read`` — gripe puts get Denied and
    skill serves come out fenced, red only under some orderings.
    """
    yield
    import precis.runtime.scope as _scope

    os.environ.pop(_scope.SERVE_READ_ONLY_ENV, None)
    _scope._serve_read_only = False
    _scope._boot_read_only = False


@pytest.fixture(autouse=True)
def _claim_any_job_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """The claim SQL leaves rows of a job_type with no installed spec alone;
    the claim tests queue invented types ('demo', ...), so the suite lifts that
    restriction. ``tests/test_plugin_absent_kinds.py`` puts it back."""
    from precis.workers.executors import _common

    monkeypatch.setattr(_common, "installed_job_types", lambda: None)


@pytest.fixture(autouse=True)
def _gate_preflight_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite runs without the gate images or docker: the land/run
    submit preflight (gr701559) and the gate probes read present."""
    monkeypatch.setenv("PRECIS_GATE_PREFLIGHT", "off")


@pytest.fixture(autouse=True)
def _release_deploy_clock_outside_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin ``release_deploy``'s clock to midday UTC (gr697664): its dispatch
    hold reads the wall clock against ``release.no_release_windows``, so a
    suite run at 03:30Z would otherwise hold every deploy dispatch a test
    expects. The hold's own tests override ``_utcnow``."""
    from datetime import UTC, datetime

    from precis.workers.job_types import release_deploy

    monkeypatch.setattr(
        release_deploy, "_utcnow", lambda: datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    )


@pytest.fixture(autouse=True)
def _reset_bg_share_ticks() -> Iterator[None]:
    """Zero the per-process background-share tick (td656098) so a claim
    test never lands on the 1-in-10 reserved pick by accumulated count."""
    from precis.workers.executors import _common

    _common._bg_share_ticks.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_design_tree_caches() -> Iterator[None]:
    """Clear ``design_tree``'s ``@cache``d export reads around each test.

    ``load_export``/``leaf_ids`` are process-global caches over the
    packaged ``design_rules.json``; a test that monkeypatches
    ``load_export`` (or one that just runs after such a test) would
    otherwise see the other ordering's leaf vocabulary on the same
    xdist worker. Captured by reference at setup: at teardown the
    module attribute can still hold the test's patch."""
    from precis import design_tree

    load_export, leaf_ids = design_tree.load_export, design_tree.leaf_ids
    load_export.cache_clear()
    leaf_ids.cache_clear()
    yield
    load_export.cache_clear()
    leaf_ids.cache_clear()


@pytest.fixture
def hints() -> HintBus:
    """Standalone HintBus for tests that exercise it directly."""
    return HintBus()


@pytest.fixture
def hub_stateless() -> Hub:
    """Stateless hub — calc only. Used by phase 1 tests."""
    return boot(store=None)


@pytest.fixture
def runtime_stateless(hub_stateless: Hub) -> PrecisRuntime:
    """Runtime with no store. Phase 1 tests use this."""
    return PrecisRuntime(config=PrecisConfig(), hub=hub_stateless)


# Backwards-compat aliases for existing phase-1 tests.
@pytest.fixture
def registry(hub_stateless: Hub) -> Hub:
    return hub_stateless


@pytest.fixture
def runtime(runtime_stateless: PrecisRuntime) -> PrecisRuntime:
    return runtime_stateless
