"""Tests for ``scripts/lib/coverage_manifest.py`` — manifest completeness,
private outcome receipts (direct ``report.nodeid`` failed tests, worker-crash &
collection aborts), shard receipts, sharded ``coverage combine`` (preserving
per-test contexts), atomic local snapshot publish, and step-summary visibility
(gr8889226).
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import coverage
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "lib" / "coverage_manifest.py"
IMPACTED_SCRIPT = REPO / "scripts" / "impacted-tests"


def _load_mod() -> Any:
    spec = importlib.util.spec_from_file_location("coverage_manifest", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_impacted_mod() -> Any:
    loader = importlib.machinery.SourceFileLoader(
        "impacted_tests_cov", str(IMPACTED_SCRIPT)
    )
    spec = importlib.util.spec_from_loader("impacted_tests_cov", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_cov_db(db_path: Path, lines_by_ctx: dict[str, dict[str, list[int]]]) -> None:
    """Create a real SQLite ``.coverage`` DB with per-test contexts."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    data = coverage.CoverageData(basename=str(db_path))
    for ctx, file_lines in lines_by_ctx.items():
        data.set_context(ctx)
        data.add_lines(file_lines)
    data.write()


def _write_outcome(
    path: Path,
    *,
    collected: int = 10,
    reported: int | None = None,
    collection_errors: int = 0,
    worker_crashes: int = 0,
    interrupted: bool = False,
    failed_tests: list[str] | None = None,
    version: int = 1,
) -> Path:
    """Write a v1 ``_CoverageOutcomePlugin`` JSON receipt."""
    payload = {
        "version": version,
        "collected": collected,
        "reported": collected if reported is None else reported,
        "collection_errors": collection_errors,
        "worker_crashes": worker_crashes,
        "interrupted": interrupted,
        "failed_tests": list(failed_tests or []),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------------------
# Outcome receipt inspection & completeness semantics
# ---------------------------------------------------------------------------


def test_write_manifest_requires_completion_receipt(tmp_path: Path) -> None:
    """Item 5: ``coverage_manifest.py <db>`` / ``write_manifest(db, root)``
    without a completion outcome receipt must NEVER certify ``complete: true``.
    Certifying an existing DB without a receipt would mark an interrupted or
    failed DB complete with ``failed_tests: []``."""
    mod = _load_mod()
    src = tmp_path / "src" / "a.py"
    src.parent.mkdir(parents=True)
    src.write_text("x = 1\n", encoding="utf-8")
    db = tmp_path / ".coverage"
    _write_cov_db(db, {"tests/test_a.py::test_1|run": {"src/a.py": [1]}})

    # 1. Direct write_manifest without outcome -> partial (refuses complete: true)
    manifest_no_receipt = mod.write_manifest(db, tmp_path)
    assert manifest_no_receipt["complete"] is False
    assert manifest_no_receipt["partial"] is True
    assert manifest_no_receipt["failed_tests"] == []
    assert "missing completion outcome receipt" in manifest_no_receipt["partial_reason"]
    assert mod.is_complete_manifest(manifest_no_receipt) is False
    assert (
        manifest_no_receipt["files"]["src/a.py"]
        == hashlib.sha256(src.read_bytes()).hexdigest()
    )
    assert manifest_no_receipt["contexts"] == 1

    # 2. Documented CLI `coverage_manifest.py <db>` without --outcome -> partial
    rc = mod.main(["coverage_manifest.py", str(db), "--root", str(tmp_path)])
    assert rc == 0
    cli_manifest = json.loads(
        (tmp_path / ".coverage.precis.json").read_text(encoding="utf-8")
    )
    assert cli_manifest["complete"] is False
    assert cli_manifest["partial"] is True
    assert mod.is_complete_manifest(cli_manifest) is False

    # 3. Even --suite-outcome success --pytest-exit 0 without --outcome -> partial
    rc_no_receipt = mod.main(
        [
            "coverage_manifest.py",
            str(db),
            "--root",
            str(tmp_path),
            "--suite-outcome",
            "success",
            "--pytest-exit",
            "0",
        ]
    )
    assert rc_no_receipt == 0
    cli_no_receipt = json.loads(
        (tmp_path / ".coverage.precis.json").read_text(encoding="utf-8")
    )
    assert cli_no_receipt["complete"] is False
    assert cli_no_receipt["partial"] is True

    # 4. With a valid completion receipt -> complete: true
    receipt = _write_outcome(tmp_path / "outcome.json", collected=1, reported=1)
    manifest_ok = mod.write_manifest(
        db,
        tmp_path,
        suite_outcome="success",
        pytest_exit=0,
        outcome=receipt,
    )
    assert manifest_ok["complete"] is True
    assert manifest_ok["partial"] is False
    assert manifest_ok["failed_tests"] == []
    assert mod.is_complete_manifest(manifest_ok) is True


def test_write_manifest_exit_1_with_outcome_is_complete_with_failed_nodeids(
    tmp_path: Path,
) -> None:
    """gr8889226: when pytest exits 1 with a valid outcome receipt and no abort
    errors, every collected test ran to an outcome -> complete=True,
    partial=False, and failed_tests records the exact failing node ids."""
    mod = _load_mod()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _write_cov_db(
        tmp_path / ".coverage", {"tests/test_a.py::test_1|run": {"src/a.py": [1]}}
    )
    receipt = _write_outcome(
        tmp_path / "outcome.json",
        collected=500,
        reported=500,
        failed_tests=["tests/test_job_swap_4.py::test_queue_ttl"],
    )

    manifest = mod.write_manifest(
        tmp_path / ".coverage",
        tmp_path,
        suite_outcome="failure",
        pytest_exit=1,
        outcome=receipt,
    )
    assert manifest["complete"] is True
    assert manifest["partial"] is False
    assert manifest["failed_tests"] == ["tests/test_job_swap_4.py::test_queue_ttl"]


def test_write_manifest_failure_without_outcome_or_with_worker_crash_is_partial(
    tmp_path: Path,
) -> None:
    """Missing outcome receipt on exit 1, non-0/1 exit, cancelled outcome,
    exit 1 with empty failed_tests, or xdist worker crash all mark the
    manifest partial."""
    mod = _load_mod()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _write_cov_db(
        tmp_path / ".coverage", {"tests/test_a.py::test_1|run": {"src/a.py": [1]}}
    )

    # Exit 1 without outcome receipt -> failed tests unknown -> partial
    m_no_outcome = mod.write_manifest(
        tmp_path / ".coverage", tmp_path, pytest_exit=1, outcome=None
    )
    assert m_no_outcome["complete"] is False
    assert m_no_outcome["partial"] is True
    assert "missing completion outcome receipt" in m_no_outcome["partial_reason"]

    # Exit 1 with receipt that recorded no failed tests -> partial
    receipt_empty_fail = _write_outcome(
        tmp_path / "empty_fail.json", collected=5, reported=5, failed_tests=[]
    )
    m_empty_fail = mod.write_manifest(
        tmp_path / ".coverage",
        tmp_path,
        suite_outcome="failure",
        pytest_exit=1,
        outcome=receipt_empty_fail,
    )
    assert m_empty_fail["complete"] is False
    assert m_empty_fail["partial"] is True
    assert "without any recorded failed test node id" in m_empty_fail["partial_reason"]

    # Exit 2 (interrupted/crash) -> partial
    receipt_ok = _write_outcome(tmp_path / "ok.json", collected=5, reported=5)
    m_exit2 = mod.write_manifest(
        tmp_path / ".coverage", tmp_path, pytest_exit=2, outcome=receipt_ok
    )
    assert m_exit2["complete"] is False
    assert m_exit2["partial"] is True

    # Cancelled suite outcome -> partial
    m_cancel = mod.write_manifest(
        tmp_path / ".coverage",
        tmp_path,
        suite_outcome="cancelled",
        outcome=receipt_ok,
    )
    assert m_cancel["complete"] is False
    assert m_cancel["partial"] is True

    # Outcome receipt with xdist worker crash -> partial
    receipt_crash = _write_outcome(
        tmp_path / "crash.json",
        collected=10,
        reported=9,
        worker_crashes=1,
        failed_tests=["tests/test_x.py::test_hang"],
    )
    m_crash = mod.write_manifest(
        tmp_path / ".coverage", tmp_path, pytest_exit=1, outcome=receipt_crash
    )
    assert m_crash["complete"] is False
    assert m_crash["partial"] is True
    assert "worker crashed" in m_crash["partial_reason"]


def test_inspect_outcome_early_stop_and_malformed_receipt_are_partial(
    tmp_path: Path,
) -> None:
    """An early stop (``reported < collected`` or ``interrupted: true``),
    unsupported version, or missing structured fields must be marked partial."""
    mod = _load_mod()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _write_cov_db(
        tmp_path / ".coverage", {"tests/test_a.py::test_1|run": {"src/a.py": [1]}}
    )

    # Early stop: 50 collected, only 5 reached an outcome (exit 1)
    early_receipt = _write_outcome(
        tmp_path / "early.json",
        collected=50,
        reported=5,
        interrupted=True,
        failed_tests=["tests/test_a.py::test_fifth"],
    )
    m_early = mod.write_manifest(
        tmp_path / ".coverage",
        tmp_path,
        suite_outcome="failure",
        pytest_exit=1,
        outcome=early_receipt,
    )
    assert m_early["complete"] is False
    assert m_early["partial"] is True
    assert "5/50" in m_early["partial_reason"]

    # Malformed / missing fields receipt -> refused as partial
    bad_receipt = tmp_path / "bad.json"
    bad_receipt.write_text('{"version": 1, "collected": 5}\n', encoding="utf-8")
    m_bad = mod.write_manifest(
        tmp_path / ".coverage",
        tmp_path,
        suite_outcome="failure",
        pytest_exit=1,
        outcome=bad_receipt,
    )
    assert m_bad["complete"] is False
    assert m_bad["partial"] is True
    assert "missing or malformed structured fields" in m_bad["partial_reason"]


def test_inspect_outcome_parametrized_pipe_nodeid_and_hash_are_preserved(
    tmp_path: Path,
) -> None:
    """Direct ``report.nodeid`` values (including parametrized ids with ``|``)
    are preserved verbatim, and ``db_sha256`` + ``contexts`` are recorded."""
    mod = _load_mod()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    pipe_id = (
        "tests/ingest/test_marker.py::TestMatchCaptions::"
        "test_caption_dressings_bind[FIGURE 3 | Atomic structure of the interface.]"
    )
    _write_cov_db(
        tmp_path / ".coverage",
        {
            "tests/test_a.py::test_1|run": {"src/a.py": [1]},
            f"{pipe_id}|run": {"src/a.py": [1]},
        },
    )
    receipt = _write_outcome(
        tmp_path / "receipt.json",
        collected=20,
        reported=20,
        collection_errors=0,
        worker_crashes=0,
        interrupted=False,
        failed_tests=[pipe_id],
    )
    manifest = mod.write_manifest(
        tmp_path / ".coverage",
        tmp_path,
        suite_outcome="failure",
        pytest_exit=1,
        outcome=receipt,
    )
    assert manifest["complete"] is True
    assert manifest["partial"] is False
    assert manifest["failed_tests"] == [pipe_id]
    assert (
        manifest["db_sha256"]
        == hashlib.sha256((tmp_path / ".coverage").read_bytes()).hexdigest()
    )
    assert manifest["contexts"] == 2


def test_conftest_coverage_outcome_plugin_records_direct_nodeids_for_all_failed_phases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: ``_CoverageOutcomePlugin`` records ``report.nodeid`` directly
    for failed ``setup``, ``call``, and ``teardown`` reports into the private
    JSON receipt (``PRECIS_COVERAGE_OUTCOME_FILE``), independent of JUnit XML
    or ``--junit-prefix`` display-name rewriting, so ``measured_tests``
    excludes every failed test instead of accepting it as evidence."""
    from tests.conftest import _COVERAGE_OUTCOME_ENV, _CoverageOutcomePlugin

    class _FakePM:
        def __init__(self, dsession: object | None = None) -> None:
            self._dsession = dsession

        def get_plugin(self, name: str) -> object | None:
            return self._dsession if name == "dsession" else None

    def _rep(nodeid: str, when: str, outcome: str) -> Any:
        return SimpleNamespace(
            nodeid=nodeid,
            when=when,
            passed=outcome == "passed",
            failed=outcome == "failed",
            skipped=outcome == "skipped",
        )

    receipt_path = tmp_path / "private" / "outcome.json"
    monkeypatch.setenv(_COVERAGE_OUTCOME_ENV, str(receipt_path))

    # No JUnit XML plugin in stash at all (and would be unaffected by --junit-prefix ci)
    cfg: Any = SimpleNamespace(
        stash={},
        pluginmanager=_FakePM(SimpleNamespace(_failed_nodes_count=0, shouldstop=False)),
    )
    plug = _CoverageOutcomePlugin(cfg)
    ids = [
        "tests/test_a.py::test_pass",
        "tests/test_a.py::test_skip",
        "tests/test_a.py::test_setup_err",
        "tests/test_job_swap_4.py::test_queue_ttl[a|b]",
        "tests/test_c.py::test_teardown_err",
    ]
    plug.pytest_xdist_node_collection_finished(None, ids)
    plug.pytest_runtest_logreport(_rep("tests/test_a.py::test_pass", "setup", "passed"))
    plug.pytest_runtest_logreport(_rep("tests/test_a.py::test_pass", "call", "passed"))
    plug.pytest_runtest_logreport(
        _rep("tests/test_a.py::test_pass", "teardown", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_a.py::test_skip", "setup", "skipped")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_a.py::test_skip", "teardown", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_a.py::test_setup_err", "setup", "failed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_a.py::test_setup_err", "teardown", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_job_swap_4.py::test_queue_ttl[a|b]", "setup", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_job_swap_4.py::test_queue_ttl[a|b]", "call", "failed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_job_swap_4.py::test_queue_ttl[a|b]", "teardown", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_c.py::test_teardown_err", "setup", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_c.py::test_teardown_err", "call", "passed")
    )
    plug.pytest_runtest_logreport(
        _rep("tests/test_c.py::test_teardown_err", "teardown", "failed")
    )
    # Synthetic xdist crash report (when="???") must NOT enter failed_tests or reported
    plug.pytest_runtest_logreport(_rep("tests/test_a.py::test_pass", "???", "failed"))
    sess: Any = SimpleNamespace(testscollected=5, shouldstop=False, shouldfail=False)
    plug.pytest_sessionfinish(sess)

    assert receipt_path.is_file()
    written = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert written == {
        "version": 1,
        "collected": 5,
        "reported": 5,
        "collection_errors": 0,
        "worker_crashes": 0,
        "interrupted": False,
        "failed_tests": [
            "tests/test_a.py::test_setup_err",
            "tests/test_c.py::test_teardown_err",
            "tests/test_job_swap_4.py::test_queue_ttl[a|b]",
        ],
    }

    # End-to-end: manifest written from this receipt causes impacted-tests'
    # measured_tests() to exclude all three failed tests (exact node ids,
    # never prefixed like ci/tests/...).
    mod = _load_mod()
    impacted = _load_impacted_mod()
    src = tmp_path / "src" / "only_failed.py"
    src.parent.mkdir(parents=True)
    src.write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
    db = tmp_path / ".coverage"
    _write_cov_db(
        db,
        {
            "tests/test_a.py::test_setup_err|setup": {"src/only_failed.py": [1]},
            "tests/test_job_swap_4.py::test_queue_ttl[a|b]|run": {
                "src/only_failed.py": [2]
            },
            "tests/test_c.py::test_teardown_err|teardown": {"src/only_failed.py": [3]},
        },
    )
    manifest = mod.write_manifest(
        db,
        tmp_path,
        suite_outcome="failure",
        pytest_exit=1,
        outcome=receipt_path,
    )
    assert manifest["complete"] is True
    assert manifest["failed_tests"] == written["failed_tests"]

    data = coverage.CoverageData(basename=str(db))
    data.read()
    cdb = impacted.CoverageDB(
        state="ok",
        note="ok",
        data=data,
        manifest=manifest["files"],
        failed_tests=frozenset(manifest["failed_tests"]),
    )
    assert impacted.measured_tests(cdb, "src/only_failed.py", {1, 2, 3}) == set()


def test_conftest_coverage_outcome_plugin_emits_structured_junit_properties(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``tests/conftest.py::_CoverageOutcomePlugin`` records post-selection
    collected count, distinct terminal outcomes, collection errors, worker
    crashes, and early-stop state onto the JUnit XML global properties when
    present."""
    from _pytest.junitxml import xml_key

    from tests.conftest import _COVERAGE_OUTCOME_ENV, _CoverageOutcomePlugin

    monkeypatch.delenv(_COVERAGE_OUTCOME_ENV, raising=False)

    class _FakeXml:
        def __init__(self) -> None:
            self.props: dict[str, str] = {}

        def add_global_property(self, name: str, value: object) -> None:
            self.props[name] = str(value)

    class _FakePM:
        def __init__(self, dsession: object | None = None) -> None:
            self._dsession = dsession

        def get_plugin(self, name: str) -> object | None:
            return self._dsession if name == "dsession" else None

    def _rep(nodeid: str, when: str, outcome: str) -> Any:
        return SimpleNamespace(
            nodeid=nodeid,
            when=when,
            passed=outcome == "passed",
            failed=outcome == "failed",
            skipped=outcome == "skipped",
        )

    # 1. Completed run: 3 collected (pass, setup-error + teardown, call-fail + teardown-error)
    xml_ok = _FakeXml()
    cfg_ok: Any = SimpleNamespace(
        stash={xml_key: xml_ok},
        pluginmanager=_FakePM(SimpleNamespace(_failed_nodes_count=0, shouldstop=False)),
    )
    plug_ok = _CoverageOutcomePlugin(cfg_ok)
    ids = ["t.py::test_pass", "t.py::test_setup_err", "t.py::test_double_fail"]
    plug_ok.pytest_xdist_node_collection_finished(None, ids)
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_pass", "setup", "passed"))
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_pass", "call", "passed"))
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_pass", "teardown", "passed"))
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_setup_err", "setup", "failed"))
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_setup_err", "teardown", "passed"))
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_double_fail", "setup", "passed"))
    plug_ok.pytest_runtest_logreport(_rep("t.py::test_double_fail", "call", "failed"))
    plug_ok.pytest_runtest_logreport(
        _rep("t.py::test_double_fail", "teardown", "failed")
    )
    sess_ok: Any = SimpleNamespace(testscollected=3, shouldstop=False, shouldfail=False)
    plug_ok.pytest_sessionfinish(sess_ok)
    assert xml_ok.props == {
        "precis_collected": "3",
        "precis_reported": "3",
        "precis_collection_errors": "0",
        "precis_worker_crashes": "0",
        "precis_interrupted": "0",
    }

    # 2. Worker crash after 1 of 3 tests: synthetic when="???" report must NOT
    #    count as a completed test outcome, and worker_crashes + interrupted fire.
    xml_bad = _FakeXml()
    cfg_bad: Any = SimpleNamespace(
        stash={xml_key: xml_bad},
        pluginmanager=_FakePM(SimpleNamespace(_failed_nodes_count=1, shouldstop=True)),
    )
    plug_bad = _CoverageOutcomePlugin(cfg_bad)
    plug_bad.pytest_xdist_node_collection_finished(None, ids)
    plug_bad.pytest_runtest_logreport(_rep("t.py::test_pass", "call", "passed"))
    plug_bad.pytest_testnodedown(None, error="worker crashed")
    plug_bad.pytest_handlecrashitem("t.py::test_setup_err", None, None)
    plug_bad.pytest_runtest_logreport(_rep("t.py::test_setup_err", "???", "failed"))
    sess_bad: Any = SimpleNamespace(
        testscollected=3, shouldstop=False, shouldfail=False
    )
    plug_bad.pytest_sessionfinish(sess_bad)
    assert xml_bad.props == {
        "precis_collected": "3",
        "precis_reported": "1",
        "precis_collection_errors": "0",
        "precis_worker_crashes": "1",
        "precis_interrupted": "1",
    }


def test_conftest_coverage_outcome_plugin_only_registered_for_coverage_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``tests/conftest.py`` runs in every test process on every host, so
    ``_CoverageOutcomePlugin`` must be registered ONLY when the coverage
    producer's switch (``PRECIS_COVERAGE_RUN=1``) is on (controller process).
    On every plain run conftest registers nothing new."""
    import tests.conftest as conftest
    from tests._timing import COVERAGE_ENV

    monkeypatch.delenv("PRECIS_TEST_AUTOBRIDGE", raising=False)
    monkeypatch.delenv("PRECIS_SLICE_ID", raising=False)

    class _FakePM:
        def __init__(self) -> None:
            self.registered: dict[str, object] = {}

        def has_plugin(self, name: str) -> bool:
            return name in self.registered

        def register(self, plugin: object, name: str | None = None) -> str:
            key = name or repr(plugin)
            self.registered[key] = plugin
            return key

    def _make_cfg(*, workerinput: dict[str, Any] | None = None) -> Any:
        attrs: dict[str, Any] = {
            "pluginmanager": _FakePM(),
            "addinivalue_line": lambda _name, _line: None,
            "getoption": lambda _name, default=None: default,
        }
        if workerinput is not None:
            attrs["workerinput"] = workerinput
        return SimpleNamespace(**attrs)

    # 1. Plain run (PRECIS_COVERAGE_RUN unset): registers nothing.
    monkeypatch.delenv(COVERAGE_ENV, raising=False)
    cfg_plain = _make_cfg()
    conftest.pytest_configure(cfg_plain)
    assert cfg_plain.pluginmanager.registered == {}
    assert not cfg_plain.pluginmanager.has_plugin("_precis_coverage_outcome")

    # 2. Switch explicitly off (PRECIS_COVERAGE_RUN=0): registers nothing.
    monkeypatch.setenv(COVERAGE_ENV, "0")
    cfg_off = _make_cfg()
    conftest.pytest_configure(cfg_off)
    assert cfg_off.pluginmanager.registered == {}

    # 3. Coverage producer controller (PRECIS_COVERAGE_RUN=1): registers plugin.
    monkeypatch.setenv(COVERAGE_ENV, "1")
    cfg_cov = _make_cfg()
    conftest.pytest_configure(cfg_cov)
    assert list(cfg_cov.pluginmanager.registered) == ["_precis_coverage_outcome"]
    assert isinstance(
        cfg_cov.pluginmanager.registered["_precis_coverage_outcome"],
        conftest._CoverageOutcomePlugin,
    )

    # 4. Coverage producer xdist worker (workerinput set): never registers.
    cfg_worker = _make_cfg(workerinput={"workerid": "gw0"})
    conftest.pytest_configure(cfg_worker)
    assert cfg_worker.pluginmanager.registered == {}


def test_plain_session_does_not_register_coverage_outcome_plugin(
    request: pytest.FixtureRequest,
) -> None:
    """In a real plain pytest session (``PRECIS_COVERAGE_RUN`` unset), the
    live pluginmanager has no ``_precis_coverage_outcome`` /
    ``_CoverageOutcomePlugin`` registered. On a coverage-producer controller
    (``PRECIS_COVERAGE_RUN=1`` without ``workerinput``) it is registered."""
    import tests.conftest as conftest
    from tests._timing import COVERAGE_ENV

    want = (
        os.environ.get(COVERAGE_ENV) == "1"
        and getattr(request.config, "workerinput", None) is None
    )
    pm = request.config.pluginmanager
    assert pm.has_plugin("_precis_coverage_outcome") is want
    assert (
        any(isinstance(p, conftest._CoverageOutcomePlugin) for p in pm.get_plugins())
        is want
    )


# ---------------------------------------------------------------------------
# write_shard_meta + combine_shards
# ---------------------------------------------------------------------------


def _stage_shard(
    mod: Any,
    shards_dir: Path,
    repo: Path,
    shard: int,
    total: int,
    *,
    suite_outcome: str,
    pytest_exit: int | None,
    lines_by_ctx: dict[str, dict[str, list[int]]] | None = None,
    failed_tests: list[str] | None = None,
    worker_crashes: int = 0,
    interrupted: bool = False,
) -> Path:
    sdir = shards_dir / f"coverage-db-shard-{shard}"
    sdir.mkdir(parents=True, exist_ok=True)
    cov_path = sdir / f".coverage.shard-{shard}"
    if lines_by_ctx is not None:
        _write_cov_db(cov_path, lines_by_ctx)
    outcome_path = sdir / f"coverage-outcome-{shard}.json"
    _write_outcome(
        outcome_path,
        collected=100,
        reported=100,
        worker_crashes=worker_crashes,
        interrupted=interrupted,
        failed_tests=failed_tests,
    )
    exit_file = sdir / ".coverage-suite-exit"
    if pytest_exit is not None:
        exit_file.write_text(f"{pytest_exit}\n", encoding="utf-8")
    mod.write_shard_meta(
        shard=shard,
        total_shards=total,
        suite_outcome=suite_outcome,
        exit_file=exit_file,
        coverage_file=cov_path,
        outcome=outcome_path,
        root=repo,
        out_path=sdir / f"shard-status-{shard}.json",
    )
    return sdir


def test_combine_shards_preserves_contexts_and_records_failed_nodeids(
    tmp_path: Path,
) -> None:
    """Combining sharded DBs preserves every per-test context on shared and
    disjoint lines; a shard with 1 tracer-flaky failure (exit 1) still yields
    COMPLETE with the failing test node id in manifest['failed_tests']."""
    mod = _load_mod()
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "shared.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (repo / "src" / "only2.py").write_text("z = 9\n", encoding="utf-8")

    shards_dir = tmp_path / "shards"
    _stage_shard(
        mod,
        shards_dir,
        repo,
        1,
        2,
        suite_outcome="success",
        pytest_exit=0,
        lines_by_ctx={"tests/test_a.py::test_alpha|run": {"src/shared.py": [1, 2]}},
    )
    _stage_shard(
        mod,
        shards_dir,
        repo,
        2,
        2,
        suite_outcome="failure",
        pytest_exit=1,
        lines_by_ctx={
            "tests/test_b.py::test_beta|run": {
                "src/shared.py": [2, 3],
                "src/only2.py": [1],
            }
        },
        failed_tests=["tests/test_b.py::test_flaky_under_tracer"],
    )

    out_db = repo / ".coverage"
    summary = tmp_path / "summary.md"
    gh_out = tmp_path / "gh_output.txt"

    rc = mod.main(
        [
            "coverage_manifest.py",
            "--combine",
            str(shards_dir),
            "--expected-shards",
            "2",
            "--out",
            str(out_db),
            "--root",
            str(repo),
            "--summary",
            str(summary),
            "--github-output",
            str(gh_out),
        ]
    )
    assert rc == 0

    # Combined SQLite DB preserves per-test contexts across shards
    combined = coverage.CoverageData(basename=str(out_db))
    combined.read()
    by_line = combined.contexts_by_lineno("src/shared.py")
    assert set(by_line[1]) == {"tests/test_a.py::test_alpha|run"}
    assert set(by_line[2]) == {
        "tests/test_a.py::test_alpha|run",
        "tests/test_b.py::test_beta|run",
    }
    assert set(by_line[3]) == {"tests/test_b.py::test_beta|run"}
    assert set(combined.contexts_by_lineno("src/only2.py")[1]) == {
        "tests/test_b.py::test_beta|run"
    }

    # Manifest says COMPLETE (partial: false) and records exact failing node id
    manifest = json.loads((repo / ".coverage.precis.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is True
    assert manifest["partial"] is False
    assert manifest["shards"] == {"expected": 2, "completed": [1, 2], "incomplete": []}
    assert manifest["contexts"] == 2
    assert manifest["failed_tests"] == ["tests/test_b.py::test_flaky_under_tracer"]

    outputs = dict(
        line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
    )
    assert outputs["complete"] == "true"
    assert outputs["has_db"] == "true"
    assert outputs["artifact_name"] == "precis-coverage-db"
    assert outputs["failed_count"] == "1"
    assert outputs["any_shard_red"] == "true"

    summary_text = summary.read_text(encoding="utf-8")
    assert "COMPLETE with test failures" in summary_text
    assert "tests/test_b.py::test_flaky_under_tracer" in summary_text


def test_combine_shards_marks_partial_and_names_failing_shards(tmp_path: Path) -> None:
    """Missing shard (timeout) and crashed shard (exit 2) yield PARTIAL,
    route upload to precis-coverage-db-partial, and name every incomplete
    shard and its reason in $GITHUB_STEP_SUMMARY."""
    mod = _load_mod()
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    shards_dir = tmp_path / "shards"
    _stage_shard(
        mod,
        shards_dir,
        repo,
        1,
        3,
        suite_outcome="success",
        pytest_exit=0,
        lines_by_ctx={"tests/test_a.py::test_1|run": {"src/a.py": [1]}},
    )
    # Shard 2 crashed with pytest exit 2
    _stage_shard(
        mod,
        shards_dir,
        repo,
        2,
        3,
        suite_outcome="failure",
        pytest_exit=2,
        lines_by_ctx={"tests/test_b.py::test_2|run": {"src/a.py": [1]}},
    )
    # Shard 3 missing altogether (e.g. timed out)

    out_db = repo / ".coverage"
    summary = tmp_path / "summary.md"
    gh_out = tmp_path / "gh_output.txt"

    res = mod.combine_shards(
        shards_dir,
        expected_shards=3,
        out_db=out_db,
        root=repo,
        summary_path=summary,
        github_output=gh_out,
    )
    assert res["complete"] is False
    assert res["partial"] is True
    assert res["has_db"] is True
    assert res["artifact_name"] == "precis-coverage-db-partial"

    manifest = json.loads((repo / ".coverage.precis.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is False
    assert manifest["partial"] is True
    assert manifest["shards"] == {"expected": 3, "completed": [1], "incomplete": [2, 3]}
    assert "shard 2" in manifest["partial_reason"]
    assert "shard 3" in manifest["partial_reason"]

    outputs = dict(
        line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
    )
    assert outputs["complete"] == "false"
    assert outputs["has_db"] == "true"
    assert outputs["artifact_name"] == "precis-coverage-db-partial"

    summary_text = summary.read_text(encoding="utf-8")
    assert "PARTIAL (1/3 shards complete" in summary_text
    assert "| 2 | NO |" in summary_text
    assert "| 3 | NO |" in summary_text
    assert "precis-coverage-db-partial" in summary_text


def test_combine_shards_handles_corrupt_db_and_zero_usable(tmp_path: Path) -> None:
    mod = _load_mod()
    repo = tmp_path / "repo"
    repo.mkdir()
    shards_dir = tmp_path / "shards"
    sdir = shards_dir / "coverage-db-shard-1"
    sdir.mkdir(parents=True)
    cov_path = sdir / ".coverage.shard-1"
    cov_path.write_bytes(b"not a sqlite file")
    outcome_path = _write_outcome(
        sdir / "coverage-outcome-1.json", collected=5, reported=5
    )
    exit_file = sdir / ".coverage-suite-exit"
    exit_file.write_text("0\n", encoding="utf-8")
    mod.write_shard_meta(
        shard=1,
        total_shards=1,
        suite_outcome="success",
        exit_file=exit_file,
        coverage_file=cov_path,
        outcome=outcome_path,
        root=repo,
        out_path=sdir / "shard-status-1.json",
    )

    gh_out = tmp_path / "gh_output.txt"
    summary = tmp_path / "summary.md"
    res = mod.combine_shards(
        shards_dir,
        expected_shards=1,
        out_db=repo / ".coverage",
        root=repo,
        summary_path=summary,
        github_output=gh_out,
    )
    assert res["manifest"] is None
    assert res["complete"] is False
    assert res["has_db"] is False
    assert res["artifact_name"] is None
    outputs = dict(
        line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
    )
    assert outputs["complete"] == "false"
    assert outputs["has_db"] == "false"
    assert outputs["artifact_name"] == ""
    assert "coverage DB missing or unreadable" in summary.read_text(encoding="utf-8")


def test_combine_shards_distinguishes_download_failure_from_missing_upload(
    tmp_path: Path,
) -> None:
    """Follow-up: check.yml captures ``gh run download`` errors per shard into
    ``download-error-<k>.txt`` so ``combine_shards`` reports a download failure
    distinctly from a shard that never uploaded."""
    mod = _load_mod()
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    shards_dir = tmp_path / "shards"
    _stage_shard(
        mod,
        shards_dir,
        repo,
        1,
        3,
        suite_outcome="success",
        pytest_exit=0,
        lines_by_ctx={"tests/test_a.py::test_1|run": {"src/a.py": [1]}},
    )
    # Shard 2 failed during download (HTTP 502)
    (shards_dir / "download-error-2.txt").write_text(
        "exit 1: HTTP 502 Bad Gateway\n", encoding="utf-8"
    )
    # Shard 3 never uploaded (no valid artifacts found)
    (shards_dir / "download-error-3.txt").write_text(
        "exit 1: no valid artifacts found\n", encoding="utf-8"
    )

    summary = tmp_path / "summary.md"
    res = mod.combine_shards(
        shards_dir,
        expected_shards=3,
        out_db=repo / ".coverage",
        root=repo,
        summary_path=summary,
    )
    assert res["complete"] is False
    by_shard = {s["shard"]: s for s in res["shards"]}
    assert by_shard[2]["suite_outcome"] == "download-failed"
    assert "HTTP 502 Bad Gateway" in by_shard[2]["incomplete_reason"]
    assert by_shard[3]["suite_outcome"] == "missing"
    assert "not uploaded" in by_shard[3]["incomplete_reason"]

    summary_text = summary.read_text(encoding="utf-8")
    assert "| 2 | NO | download-failed |" in summary_text
    assert "HTTP 502 Bad Gateway" in summary_text
    assert "| 3 | NO | missing |" in summary_text

    # Verify check.yml records download errors into download-error-${k}.txt
    wf = yaml.safe_load(
        (REPO / ".github/workflows/check.yml").read_text(encoding="utf-8")
    )
    dl_step = next(
        s
        for s in wf["jobs"]["coverage-db"]["steps"]
        if "gh run download" in s.get("run", "")
    )
    assert "download-error-" in dl_step["run"]


# ---------------------------------------------------------------------------
# Local producer: scripts/test --coverage (fake docker, no container daemon)
# ---------------------------------------------------------------------------

_SCRIPTS_TEST_LIBS = (
    "compose-project.sh",
    "docker-disk.sh",
    "gate-slot.sh",
    "lock-holder.sh",
    "prewarm-pycache.py",
    "coverage_manifest.py",
)

_FAKE_COV_DOCKER = r"""#!/usr/bin/env bash
set -u
args=("$@")
case "${args[0]:-}" in
  run)
    printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
    printf 'overlay 209715200 1048576 104857600 1%% /\n'
    exit 0
    ;;
  ps)
    exit 0
    ;;
  compose)
    verb=""
    cov_file=""
    outcome_file=""
    env_next=0
    env_vars=()
    for i in "${!args[@]}"; do
      a="${args[$i]}"
      if [ "$env_next" = 1 ]; then
        env_vars+=("$a")
        env_next=0
      elif [ "$a" = "-e" ]; then
        env_next=1
      fi
      if [ -z "$verb" ]; then
        case "$a" in up|run|down) verb="$a" ;; esac
      fi
      case "$a" in
        COVERAGE_FILE=*) cov_file="${a#COVERAGE_FILE=}" ;;
        PRECIS_COVERAGE_OUTCOME_FILE=*) outcome_file="${a#PRECIS_COVERAGE_OUTCOME_FILE=}" ;;
      esac
    done
    if [ "$verb" = "run" ]; then
      if [ -n "${FAKE_ENV_LOG:-}" ]; then
        printf '%s\n' "${env_vars[@]}" > "$FAKE_ENV_LOG"
      fi
      if [ -n "${FAKE_COV_SRC:-}" ]; then
        target_cov="${cov_file:-/app/.coverage}"
        target_cov="${target_cov#/app/}"
        cp "$FAKE_COV_SRC" "$PWD/$target_cov"
      fi
      if [ -n "${FAKE_OUTCOME_SRC:-}" ] && [ -n "$outcome_file" ]; then
        target_o="${outcome_file#/app/}"
        cp "$FAKE_OUTCOME_SRC" "$PWD/$target_o"
      fi
      exit "${FAKE_RUN_RC:-0}"
    fi
    exit 0
    ;;
esac
exit 0
"""


def _stage_scripts_test(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    tree = tmp_path / "tree"
    (tree / "scripts" / "lib").mkdir(parents=True)
    (tree / "docker" / "dev").mkdir(parents=True)
    (tree / "src").mkdir()
    (tree / "tests").mkdir()
    shutil.copy2(REPO / "scripts" / "test", tree / "scripts" / "test")
    for lib in _SCRIPTS_TEST_LIBS:
        shutil.copy2(REPO / "scripts" / "lib" / lib, tree / "scripts" / "lib" / lib)
    (tree / "docker" / "dev" / "compose.yaml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    (tree / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tree / "tests" / "test_flaky.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tree)], check=True)

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    docker = fakebin / "docker"
    docker.write_text(_FAKE_COV_DOCKER, encoding="utf-8")
    docker.chmod(0o755)

    scrub = (
        "PRECIS_TEST_",
        "PRECIS_COMPOSE",
        "PRECIS_GATE_",
        "PRECIS_COVERAGE_",
        "FAKE_",
        "UV_WITH",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(scrub)}
    env["PATH"] = f"{fakebin}{os.pathsep}{os.environ['PATH']}"
    env["TMPDIR"] = str(tmp_path)
    return tree, env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX scripts/test harness")
def test_scripts_test_coverage_completed_red_run_writes_complete_manifest_with_failed_id(
    tmp_path: Path,
) -> None:
    """``scripts/test --coverage`` passes a private mounted outcome receipt so
    a completed run with a test failure (exit 1) writes ``complete: true``,
    ``partial: false`` and records the exact failing node id in
    ``failed_tests``, published atomically via ``.coverage.current``."""
    tree, env = _stage_scripts_test(tmp_path)
    staged_cov = tmp_path / "produced.coverage"
    _write_cov_db(staged_cov, {"tests/test_flaky.py::test_pass|run": {"src/a.py": [1]}})
    staged_outcome = _write_outcome(
        tmp_path / "produced.outcome.json",
        collected=10,
        reported=10,
        failed_tests=["tests/test_flaky.py::test_one"],
    )
    env["FAKE_COV_SRC"] = str(staged_cov)
    env["FAKE_OUTCOME_SRC"] = str(staged_outcome)
    env["FAKE_RUN_RC"] = "1"
    cov_env_log = tmp_path / "cov-run-env.txt"
    env["FAKE_ENV_LOG"] = str(cov_env_log)

    cp = subprocess.run(
        ["bash", "scripts/test", "--coverage", "--fast", "tests/test_flaky.py"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert cp.returncode == 1
    cov_vars = cov_env_log.read_text(encoding="utf-8").splitlines()
    assert "PRECIS_COVERAGE_RUN=1" in cov_vars
    assert any(
        v.startswith("PRECIS_COVERAGE_OUTCOME_FILE=/app/.coverage.runs/.stage-")
        for v in cov_vars
    )
    assert (tree / ".coverage").is_file()
    assert (tree / ".coverage.current").is_symlink()
    manifest = json.loads((tree / ".coverage.precis.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is True
    assert manifest["partial"] is False
    assert manifest["failed_tests"] == ["tests/test_flaky.py::test_one"]
    assert (
        manifest["db_sha256"]
        == hashlib.sha256((tree / ".coverage").read_bytes()).hexdigest()
    )
    # Staging directory was renamed into an immutable run dir (none left behind)
    assert not list((tree / ".coverage.runs").glob(".stage-*"))

    # Plain `scripts/test` (without --coverage) must NOT pass PRECIS_COVERAGE_RUN.
    plain_env_log = tmp_path / "plain-run-env.txt"
    plain_env = {
        k: v
        for k, v in env.items()
        if k not in ("FAKE_COV_SRC", "FAKE_OUTCOME_SRC", "FAKE_RUN_RC")
    }
    plain_env["FAKE_ENV_LOG"] = str(plain_env_log)
    cp_plain = subprocess.run(
        ["bash", "scripts/test", "--fast", "tests/test_flaky.py"],
        cwd=tree,
        env=plain_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert cp_plain.returncode == 0
    plain_vars = plain_env_log.read_text(encoding="utf-8").splitlines()
    assert not any(v.startswith("PRECIS_COVERAGE_") for v in plain_vars)

    # check.yml's coverage-db-shard suite step sets both switches and receipt
    # step consumes --outcome.
    wf = yaml.safe_load(
        (REPO / ".github/workflows/check.yml").read_text(encoding="utf-8")
    )
    suite_step = next(
        s for s in wf["jobs"]["coverage-db-shard"]["steps"] if s.get("id") == "suite"
    )
    assert suite_step["env"]["PRECIS_COVERAGE_RUN"] == "1"
    assert "PRECIS_COVERAGE_OUTCOME_FILE" in suite_step["env"]
    receipt_step = next(
        s for s in wf["jobs"]["coverage-db-shard"]["steps"] if s.get("id") == "receipt"
    )
    assert "--outcome" in receipt_step["run"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX scripts/test harness")
def test_scripts_test_coverage_independent_of_caller_junit_options(
    tmp_path: Path,
) -> None:
    """Items 2 & 3: caller-supplied ``--junit-xml=result.xml``,
    ``--junit-prefix ci``, or an absolute ``--junitxml /tmp/...`` path never
    interfere with the private mounted outcome receipt."""
    tree, env = _stage_scripts_test(tmp_path)
    staged_cov = tmp_path / "produced.coverage"
    _write_cov_db(staged_cov, {"tests/test_flaky.py::test_pass|run": {"src/a.py": [1]}})
    staged_outcome = _write_outcome(
        tmp_path / "produced.outcome.json",
        collected=4,
        reported=4,
        failed_tests=["tests/test_flaky.py::test_one"],
    )
    env["FAKE_COV_SRC"] = str(staged_cov)
    env["FAKE_OUTCOME_SRC"] = str(staged_outcome)
    env["FAKE_RUN_RC"] = "1"

    for extra_args in (
        ["--junit-xml=result.xml", "--junit-prefix", "ci"],
        ["--junitxml", str(tmp_path / "host-outside-app.xml")],
    ):
        cp = subprocess.run(
            [
                "bash",
                "scripts/test",
                "--coverage",
                "--fast",
                *extra_args,
                "tests/test_flaky.py",
            ],
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert cp.returncode == 1, cp.stderr
        manifest = json.loads(
            (tree / ".coverage.precis.json").read_text(encoding="utf-8")
        )
        assert manifest["complete"] is True
        assert manifest["partial"] is False
        assert manifest["failed_tests"] == ["tests/test_flaky.py::test_one"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX scripts/test harness")
def test_scripts_test_coverage_concurrent_fast_runs_never_cross_certify(
    tmp_path: Path,
) -> None:
    """Item 1: two honest ``scripts/test --fast --coverage`` runs in one tree
    generate each manifest beside its invocation-private DB and publish the
    finished pair atomically, so a green run A can NEVER certify a red run B's
    ``.coverage`` bytes with ``failed_tests: []``."""
    tree, env = _stage_scripts_test(tmp_path)
    cov_a = tmp_path / "a.coverage"
    _write_cov_db(cov_a, {"tests/test_flaky.py::test_a_pass|run": {"src/a.py": [1]}})
    sha_a = hashlib.sha256(cov_a.read_bytes()).hexdigest()
    out_a = _write_outcome(
        tmp_path / "a.outcome.json", collected=5, reported=5, failed_tests=[]
    )

    cov_b = tmp_path / "b.coverage"
    _write_cov_db(
        cov_b,
        {
            "tests/test_flaky.py::test_b_fail|run": {"src/a.py": [1]},
            "tests/test_flaky.py::test_b_extra|run": {"src/a.py": [1]},
        },
    )
    sha_b = hashlib.sha256(cov_b.read_bytes()).hexdigest()
    assert sha_a != sha_b
    out_b = _write_outcome(
        tmp_path / "b.outcome.json",
        collected=5,
        reported=5,
        failed_tests=["tests/test_flaky.py::test_b_fail"],
    )

    # Interleave A and B across the exact window where HEAD moved to `.coverage`
    # before running coverage_manifest.py: wrap coverage_manifest.py in `tree`
    # so A pauses right after pytest exits until B finishes publishing.
    b_done = tmp_path / "b.done"
    a_entered = tmp_path / "a.entered"
    real_manifest = tree / "scripts" / "lib" / "coverage_manifest.py"
    orig_manifest = tree / "scripts" / "lib" / "_coverage_manifest_real.py"
    real_manifest.rename(orig_manifest)
    real_manifest.write_text(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "if os.environ.get('FAKE_ROLE') == 'A':\n"
        f"    Path({str(a_entered)!r}).write_text('1', encoding='utf-8')\n"
        f"    deadline = time.monotonic() + 10.0\n"
        f"    while not Path({str(b_done)!r}).exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('_cm', {str(orig_manifest)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "raise SystemExit(mod.main(sys.argv))\n",
        encoding="utf-8",
    )

    env_a = {
        **env,
        "FAKE_ROLE": "A",
        "FAKE_COV_SRC": str(cov_a),
        "FAKE_OUTCOME_SRC": str(out_a),
        "FAKE_RUN_RC": "0",
    }
    env_b = {
        **env,
        "FAKE_ROLE": "B",
        "FAKE_COV_SRC": str(cov_b),
        "FAKE_OUTCOME_SRC": str(out_b),
        "FAKE_RUN_RC": "1",
    }

    proc_a = subprocess.Popen(
        ["bash", "scripts/test", "--coverage", "--fast", "tests/test_flaky.py"],
        cwd=tree,
        env=env_a,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # Wait until A is inside coverage_manifest.py (post-pytest), then run B
        # all the way through to publish before releasing A.
        import time

        deadline = time.monotonic() + 10.0
        while not a_entered.exists() and time.monotonic() < deadline:
            assert proc_a.poll() is None, proc_a.communicate()
            time.sleep(0.02)
        assert a_entered.exists(), "run A did not reach coverage_manifest.py"

        cp_b = subprocess.run(
            ["bash", "scripts/test", "--coverage", "--fast", "tests/test_flaky.py"],
            cwd=tree,
            env=env_b,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert cp_b.returncode == 1, cp_b.stderr
        b_done.write_text("1", encoding="utf-8")

        out_stdout, out_stderr = proc_a.communicate(timeout=15)
        assert proc_a.returncode == 0, out_stderr or out_stdout
    finally:
        b_done.write_text("1", encoding="utf-8")
        if proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=5)

    # Every published snapshot directory must pair its exact DB hash with its
    # own failed_tests — A's green receipt never certified B's red DB.
    expected_by_sha = {
        sha_a: [],
        sha_b: ["tests/test_flaky.py::test_b_fail"],
    }
    run_dirs = [
        p
        for p in (tree / ".coverage.runs").iterdir()
        if p.is_dir() and p.name.startswith("run-")
    ]
    assert len(run_dirs) == 2
    seen_shas: set[str] = set()
    for rdir in run_dirs:
        db_sha = hashlib.sha256((rdir / ".coverage").read_bytes()).hexdigest()
        man = json.loads((rdir / ".coverage.precis.json").read_text(encoding="utf-8"))
        assert man["db_sha256"] == db_sha
        assert man["complete"] is True
        assert man["failed_tests"] == expected_by_sha[db_sha]
        seen_shas.add(db_sha)
    assert seen_shas == {sha_a, sha_b}

    # And impacted-tests' _resolve_db_snapshot resolves root/.coverage to one
    # consistent immutable snapshot pair.
    impacted = _load_impacted_mod()
    resolved_db, resolved_man = impacted._resolve_db_snapshot(tree / ".coverage")
    assert resolved_db.parent == resolved_man.parent
    cur_sha = hashlib.sha256(resolved_db.read_bytes()).hexdigest()
    cur_man = json.loads(resolved_man.read_text(encoding="utf-8"))
    assert cur_man["db_sha256"] == cur_sha
    assert cur_man["failed_tests"] == expected_by_sha[cur_sha]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX scripts/test harness")
def test_scripts_test_coverage_setup_failure_never_certifies_stale_db(
    tmp_path: Path,
) -> None:
    """If setup fails before pytest starts (or before pytest writes a DB) while
    an old ``.coverage`` already exists, ``scripts/test --coverage`` must NEVER
    certify that stale DB against the current source bytes."""
    tree, env = _stage_scripts_test(tmp_path)
    old_cov = tree / ".coverage"
    _write_cov_db(old_cov, {"tests/test_old.py::test_stale|run": {"src/a.py": [1]}})
    old_bytes = old_cov.read_bytes()

    # 1. Pre-pytest failure (missing path preflight exits 2 before container)
    cp_pre = subprocess.run(
        ["bash", "scripts/test", "--coverage", "tests/does_not_exist.py"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert cp_pre.returncode == 2
    assert old_cov.read_bytes() == old_bytes
    assert not (tree / ".coverage.precis.json").exists()

    # 2. Container exits non-zero before pytest writes a coverage DB
    env_fail = {**env, "FAKE_RUN_RC": "1"}
    cp_preflight = subprocess.run(
        ["bash", "scripts/test", "--coverage", "--fast", "tests/test_flaky.py"],
        cwd=tree,
        env=env_fail,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert cp_preflight.returncode == 1
    assert old_cov.read_bytes() == old_bytes
    assert not (tree / ".coverage.precis.json").exists()
    assert not list((tree / ".coverage.runs").glob(".stage-*"))
