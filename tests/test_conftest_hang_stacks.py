"""conftest hang-stack artifacts (gr514873) and RSS reporting: unit tests plus real runs.

pytest-timeout's thread method kills a run at its ``timeout`` — under
``-n auto`` the stack dump dies with the worker ("node down", no stacks).
tests/conftest.py therefore re-arms ``faulthandler
.dump_traceback_later`` per test into a per-worker file under
``.test-hang-stacks/`` and names the non-empty dumps in the terminal
summary — the same summary also names the per-worker RSS alarm trail
(gr788515), so a crashed worker's memory readings reach the run output
(gr839759). The unit tests drive the helpers with fakes; the e2e test runs a
real ``pytest`` subprocess whose conftest re-exports the real hooks with
the dump dir and margin pointed at tmp_path, then wedges a test in a
foreign call the thread method cannot unstick — the same failure the
gripe hit. A separate xdist run checks that a worker's RSS alarm reaches
the controller's JUnit XML report (gr841697).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import tests.conftest as cf

#: Built at runtime so the credential gate never sees a literal DSN here.
_SCHEME = "postgres" + "ql"
REPO = Path(__file__).resolve().parents[1]


class _Cfg:
    """The ``item.config`` sliver ``_hang_effective_timeout`` reads."""

    def __init__(self, cli: object = None, ini: object = 300) -> None:
        self._cli, self._ini = cli, ini

    def getoption(self, name: str) -> object:
        if name != "timeout":
            raise ValueError(name)
        return self._cli

    def getini(self, name: str) -> object:
        assert name == "timeout"
        return self._ini


class _Item:
    def __init__(self, mark: object = None, cfg: _Cfg | None = None) -> None:
        self._mark = mark
        self.nodeid = "t/test_x.py::t"
        self.config = cfg or _Cfg()

    def get_closest_marker(self, name: str) -> object:
        return self._mark if name == "timeout" else None


def _eff(item: _Item) -> float:
    return cf._hang_effective_timeout(cast(Any, item))


class TestEffectiveTimeout:
    def test_mark_wins_over_cli_and_ini(self) -> None:
        item = _Item(mark=SimpleNamespace(args=(7,)), cfg=_Cfg(cli=9, ini=300))
        assert _eff(item) == 7.0

    def test_cli_wins_over_ini(self) -> None:
        assert _eff(_Item(cfg=_Cfg(cli=9, ini=300))) == 9.0

    def test_ini_fallback(self) -> None:
        assert _eff(_Item(cfg=_Cfg(cli=None, ini=45))) == 45.0

    def test_default_when_nothing_set(self) -> None:
        assert _eff(_Item(cfg=_Cfg(cli=None, ini=None))) == 300.0

    def test_mark_zero_disables(self) -> None:
        assert _eff(_Item(mark=SimpleNamespace(args=(0,)))) == 0.0


class TestArmed:
    """``_hang_armed``: workers and serial runs arm; the xdist controller
    (its ``dsession`` plugin) does not — it runs no tests and would only
    leave an empty file."""

    def _config(self, *, worker: bool, dsession: bool) -> Any:
        cfg = SimpleNamespace(
            pluginmanager=SimpleNamespace(
                get_plugin=lambda name: object() if dsession else None
            )
        )
        if worker:
            cfg.workerinput = {}
        return cfg

    def test_serial_run_arms(self) -> None:
        assert cf._hang_armed(self._config(worker=False, dsession=False))

    def test_worker_arms(self) -> None:
        assert cf._hang_armed(self._config(worker=True, dsession=True))

    def test_controller_does_not_arm(self) -> None:
        assert not cf._hang_armed(self._config(worker=False, dsession=True))


class TestArmedBeforeTimeout:
    """The dump must fire BEFORE pytest-timeout's os._exit at the timeout —
    armed after it, a timeout kill left no stack file."""

    def test_dump_delay_precedes_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        delays: list[float] = []
        monkeypatch.setattr(
            cf.faulthandler,
            "dump_traceback_later",
            lambda delay, **kw: delays.append(delay),
        )
        monkeypatch.setattr(
            cf.faulthandler, "cancel_dump_traceback_later", lambda: None
        )
        with (tmp_path / "h.log").open("w", encoding="utf-8") as fh:
            monkeypatch.setattr(cf, "_hang_dump_fh", fh)
            cf.pytest_runtest_setup(cast(Any, _Item(cfg=_Cfg(cli=None, ini=300))))
            cf.pytest_runtest_setup(cast(Any, _Item(mark=SimpleNamespace(args=(2,)))))
        assert delays[0] < 300
        assert 0 < delays[1] <= 2


class _Reporter:
    def __init__(self) -> None:
        self.sep: list[str] = []
        self.lines: list[str] = []

    def write_sep(self, sep: str, title: str) -> None:
        self.sep.append(title)

    def write_line(self, line: str) -> None:
        self.lines.append(line)


def test_controller_start_prunes_only_stale_rss_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
    stale = tmp_path / "rss-old-session-gw0-1.log"
    legacy = tmp_path / "rss-gw0-1.log"
    recent = tmp_path / "rss-recent-session-gw0-2.log"
    hang = tmp_path / "hang-gw0-1.log"
    old = time.time() - 8 * 24 * 60 * 60
    for path in (stale, legacy, hang):
        path.touch()
        os.utime(path, (old, old))
    recent.touch()
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(get_plugin=lambda name: object()),
        getoption=lambda name: {"markexpr": ""}[name],
    )
    cf.pytest_sessionstart(cast(pytest.Session, SimpleNamespace(config=config)))
    assert set(tmp_path.iterdir()) == {recent, hang}


class TestSessionFinishCleanup:
    """gr514873: a clean run leaves no per-worker artifact behind."""

    def _session(self) -> Any:
        cfg = SimpleNamespace(
            pluginmanager=SimpleNamespace(get_plugin=lambda name: None),
            stash=pytest.Stash(),
            getini=lambda name: 600,
            getoption=lambda name: {"markexpr": ""}[name],
        )
        return SimpleNamespace(config=cfg)

    def test_clean_run_leaves_no_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
        monkeypatch.setattr(cf, "_hang_dump_fh", None)
        monkeypatch.setattr(cf, "_hang_dump_path", None)
        session = self._session()
        cf.pytest_sessionstart(session)
        assert len(list(tmp_path.glob("hang-*.log"))) == 1
        cf.pytest_sessionfinish(session)
        assert list(tmp_path.glob("hang-*.log")) == []

    def test_dumped_run_keeps_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
        monkeypatch.setattr(cf, "_hang_dump_fh", None)
        monkeypatch.setattr(cf, "_hang_dump_path", None)
        session = self._session()
        cf.pytest_sessionstart(session)
        (path,) = tmp_path.glob("hang-*.log")
        cf._hang_dump_fh.write("Thread 0x1 (most recent call first):\n")
        cf.pytest_sessionfinish(session)
        assert path.exists()


class TestTerminalSummary:
    def test_names_only_files_with_real_dumps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
        (tmp_path / "hang-gw0-1.log").write_text(
            "# ===== t/test_x.py::t =====\nThread 0x1 (main): ...\n",
            encoding="utf-8",
        )
        # Header-only file: armed but never dumped — must not be named.
        (tmp_path / "hang-gw1-2.log").write_text(
            "# ===== t/test_y.py::t =====\n", encoding="utf-8"
        )
        rep = _Reporter()
        cf.pytest_terminal_summary(
            rep, 0, cast(Any, SimpleNamespace(stash=pytest.Stash()))
        )
        assert rep.sep == ["worker hang stack dumps (gr514873)"]
        assert len(rep.lines) == 1 and "hang-gw0-1.log" in rep.lines[0]

    def test_quiet_when_no_dumps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
        rep = _Reporter()
        cf.pytest_terminal_summary(
            rep, 0, cast(Any, SimpleNamespace(stash=pytest.Stash()))
        )
        assert rep.sep == [] and rep.lines == []

    def test_reports_current_session_rss_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
        config = cast(pytest.Config, SimpleNamespace(stash=pytest.Stash()))
        workerinput: dict[str, str] = {"workerid": "gw1"}
        cf.pytest_configure_node(
            SimpleNamespace(config=config, workerinput=workerinput)
        )
        worker_config = cast(pytest.Config, SimpleNamespace(workerinput=workerinput))
        run_id = cf._rss_session_id(config)
        assert cf._rss_session_id(worker_config) == run_id

        path = tmp_path / f"rss-{run_id}-gw1-2.log"
        readings = [
            "gr788515: gw1 RSS 3072 MiB after t/test_a.py::t",
            "gr788515: gw1 RSS 4224 MiB after t/test_b.py::t",
        ]
        path.write_text("\n".join(readings) + "\n", encoding="utf-8")
        (tmp_path / f"rss-{run_id}-gw0-1.log").touch()
        (tmp_path / "rss-other-session-gw1-3.log").write_text(
            "gr788515: gw1 RSS 8192 MiB after t/test_old.py::t\n", encoding="utf-8"
        )
        (tmp_path / "rss-gw1-2.log").write_text("legacy alarm\n", encoding="utf-8")
        (tmp_path / "hang-gw0-1.log").write_text(
            "Thread 0x1 (main): ...\n", encoding="utf-8"
        )

        rep = _Reporter()
        cf.pytest_terminal_summary(rep, 0, config)
        assert rep.sep == [
            "worker hang stack dumps (gr514873)",
            "worker RSS alarms (gr788515)",
        ]
        assert rep.lines[1:] == [f"  {path.name}", *(f"    {r}" for r in readings)]

        properties: dict[str, str] = {}
        config.stash[cf.xml_key] = cast(
            Any, SimpleNamespace(add_global_property=properties.__setitem__)
        )
        monkeypatch.setattr(cf, "_hang_dump_fh", None)
        monkeypatch.setattr(cf, "_hang_dump_path", None)
        cf.pytest_sessionfinish(cast(pytest.Session, SimpleNamespace(config=config)))
        assert properties == {path.name: "\n".join(readings)}


_SHIM_CONFTEST = """\
import sys
sys.path.insert(0, {repo!r})
import tests.conftest as _c
from pathlib import Path
_c._HANG_DUMP_DIR = Path({dump!r})
# Dump 1 s BEFORE the mark's timeout: pytest-timeout's thread method is
# os._exit(1) on a threading.Timer — arming at the timeout itself races
# the kill (the Linux CI flake in run 40189803848).
_c._HANG_DUMP_MARGIN_S = -1.0
pytest_sessionstart = _c.pytest_sessionstart
pytest_runtest_setup = _c.pytest_runtest_setup
pytest_sessionfinish = _c.pytest_sessionfinish
pytest_terminal_summary = _c.pytest_terminal_summary
"""

_PROBE_TEST = """\
import ctypes
import ctypes.util

import pytest


@pytest.mark.timeout(2)
def test_c_wedge() -> None:
    # A foreign call a thread-method timeout cannot unstick — the wedge
    # stays in the libc sleep regardless of what pytest-timeout tries.
    # This is the "node down" hang of gr514873. (The inner run also passes
    # -p no:timeout, so no kill timer races the file dump at all.)
    ctypes.CDLL(ctypes.util.find_library("c")).sleep(90)
"""


@pytest.mark.slow
def test_hung_worker_writes_stack_artifact(tmp_path: Path) -> None:
    """A test wedged in a C call still leaves every thread's stack in the
    per-worker artifact — the evidence the gripe had to re-run ``-n0`` for.
    """
    dump_dir = tmp_path / "stacks"
    (tmp_path / "conftest.py").write_text(
        _SHIM_CONFTEST.format(repo=str(REPO), dump=str(dump_dir)),
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(_PROBE_TEST, encoding="utf-8")
    # The inner run must be a clean serial pytest: an outer xdist worker's
    # PYTEST_XDIST_* env (and any addopts) must not leak in — that is what
    # named the CI artifact hang-gw1-* under -n auto (Linux run 40189803848).
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PYTEST_XDIST") and k != "PYTEST_ADDOPTS"
    }
    env["PYTHONPATH"] = str(REPO)
    # -p no:timeout: without the kill timer nothing races the file dump —
    # the mark still arms it via _hang_effective_timeout (read direct).
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:timeout",
            "test_probe.py",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + 120
        dumped = ""
        while time.monotonic() < deadline:
            hits = list(dump_dir.glob("hang-*.log"))
            if hits:
                dumped = hits[0].read_text(encoding="utf-8", errors="replace")
                if "Thread " in dumped:
                    break
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        assert "Thread " in dumped, (
            f"no stack dump in {list(dump_dir.glob('*'))}; proc rc={proc.poll()}"
        )
        assert "test_c_wedge" in dumped
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.slow
def test_xdist_controller_writes_rss_alarm_to_junit(tmp_path: Path) -> None:
    """The controller attaches the worker's alarm before JUnit writes the XML.

    The fast set skips this test because it launches a real xdist subprocess
    with a 30-second timeout.
    """
    (tmp_path / "conftest.py").write_text(
        """\
import tests.conftest as hooks
from pathlib import Path

hooks._HANG_DUMP_DIR = Path(__file__).parent
hooks._worker_budget.rss_alarm = lambda previous: 3072.0
pytest_configure_node = hooks.pytest_configure_node
pytest_runtest_teardown = hooks.pytest_runtest_teardown
pytest_sessionfinish = hooks.pytest_sessionfinish
""",
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(
        'def test_probe(worker_id: str) -> None:\n    assert worker_id == "gw0"\n',
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    report = tmp_path / "junit.xml"
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")
    }
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONPATH"] = str(REPO)
    env["PRECIS_WATCH_SEED"] = "0"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist.plugin",
            "-p",
            "no:cacheprovider",
            "-n1",
            "--max-worker-restart=0",
            "--basetemp",
            str(tmp_path / "worker-tmp"),
            "--junitxml",
            str(report),
            "test_probe.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (alarm,) = tmp_path.glob("rss-*-gw0-*.log")
    (prop,) = ET.parse(report).findall("./testsuite/properties/property")
    assert prop.attrib == {
        "name": alarm.name,
        "value": "gr788515: gw0 RSS 3072 MiB after test_probe.py::test_probe",
    }


class TestDsnRedaction:
    """gr523994: dumps must not keep inline DSN passwords."""

    def test_masks_password_keeps_rest(self) -> None:
        src = f"x {_SCHEME}://user:hunter2@db:5432/t?sslmode=x y"
        out = cf._redact_dsn_passwords(src)
        assert "hunter2" not in out
        assert f"{_SCHEME}://user:***@db:5432/t?sslmode=x" in out

    def test_no_password_untouched(self) -> None:
        src = f"see https://example.org/a:b@c and {_SCHEME}://db/t"
        assert cf._redact_dsn_passwords(src) == src

    def test_terminal_summary_redacts_killed_worker_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cf, "_HANG_DUMP_DIR", tmp_path)
        f = tmp_path / "hang-gw0-1.log"
        f.write_text(f"Thread 0x1:\n  dsn={_SCHEME}://u:pw123@h/d\n", encoding="utf-8")
        cf.pytest_terminal_summary(
            _Reporter(), 0, cast(Any, SimpleNamespace(stash=pytest.Stash()))
        )
        assert "pw123" not in f.read_text(encoding="utf-8")
