"""Nightly telemetry must not change suite selection or hide its exit status."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
import yaml

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only bash coverage-shell harness"
)


def _coverage_script() -> str:
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/check.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    script = next(
        step["run"]
        for step in jobs["coverage-db"]["steps"]
        if step.get("id") == "suite"
    )
    assert isinstance(script, str)
    return script


def _fake_commands(directory: Path) -> dict[str, str]:
    fake = directory / "fake_command.py"
    fake.write_text(
        """import json
import os
import signal
import sys
import time
from pathlib import Path

state = Path(os.environ["NIGHTLY_TEST_STATE"])
command = sys.argv[1]
if command == "vmstat":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    ready = state / "monitor.ready"
    ready.write_text(str(os.getpid()), encoding="utf-8")
    ready.replace(state / "monitor.pid")
    while True:
        signal.pause()
elif command == "uv":
    deadline = time.monotonic() + 5
    while not (state / "monitor.pid").exists():
        if time.monotonic() >= deadline:
            sys.exit(99)
        time.sleep(0.01)
    (state / "suite-args.json").write_text(json.dumps(sys.argv[2:]), encoding="utf-8")
    sys.exit(int(os.environ["NIGHTLY_TEST_EXIT"]))
""",
        encoding="utf-8",
    )
    for command in ("free", "df", "vmstat", "uv"):
        executable = directory / command
        executable.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} {command} "$@"\n',
            encoding="utf-8",
        )
        executable.chmod(0o755)
    return os.environ | {
        "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
        "NIGHTLY_TEST_STATE": str(directory),
    }


@pytest.mark.parametrize("suite_exit", [0, 23], ids=["passing-suite", "failing-suite"])
def test_coverage_monitor_preserves_suite_result_and_reaps_child(
    tmp_path: Path, suite_exit: int
) -> None:
    environment = _fake_commands(tmp_path) | {"NIGHTLY_TEST_EXIT": str(suite_exit)}
    monitor_pid = tmp_path / "monitor.pid"
    try:
        result = subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-e",
                "-o",
                "pipefail",
                "-c",
                _coverage_script(),
            ],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        assert result.returncode == suite_exit, result.stderr
        pid = int(monitor_pid.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

        arguments = json.loads(
            (tmp_path / "suite-args.json").read_text(encoding="utf-8")
        )
        arguments = arguments[arguments.index("pytest") + 1 :]
        # The map is the fast-test selector's input: the `nightly` (>=30 s)
        # cluster is what cannot finish under the tracer (check.yml's note).
        assert arguments[arguments.index("-m") + 1] == "not no_cov and not nightly"
        assert "--cov=src" in arguments
        assert "--cov-context=test" in arguments
        assert "--junitxml=coverage-junit.xml" in arguments
        assert not any(
            argument.startswith(("--ignore", "--deselect", "--shard", "--timeout"))
            or argument in {"-k", "--lf", "--last-failed"}
            for argument in arguments
        )
    finally:
        if monitor_pid.exists():
            try:
                os.kill(int(monitor_pid.read_text(encoding="utf-8")), signal.SIGKILL)
            except ProcessLookupError:
                pass


class _FakeItem:
    """Just enough pytest.Item for pytest_collection_modifyitems."""

    def __init__(
        self, nodeid: str, marks: set[str] | None = None, fixtures: tuple[str, ...] = ()
    ) -> None:
        self.nodeid = nodeid
        self._marks = set(marks or ())
        self.fixturenames = fixtures

    def get_closest_marker(self, name: str) -> object | None:
        return object() if name in self._marks else None

    def add_marker(self, marker: object) -> None:
        self._marks.add(getattr(marker, "name", str(marker)))


class _FakeCollectConfig:
    def __init__(self) -> None:
        self.deselected: list[str] = []
        self.hook = self
        self.option = type("_O", (), {"maxprocesses": None})()
        self.pluginmanager = self

    def pytest_deselected(self, items: list[_FakeItem]) -> None:
        self.deselected.extend(item.nodeid for item in items)

    def hasplugin(self, name: str) -> bool:
        return name == "xdist"

    def getoption(self, name: str, default: object = None) -> object:
        if name == "maxprocesses":
            return self.option.maxprocesses
        return None if name == "--shard" else ""


def test_coverage_run_keeps_slow_items(monkeypatch: pytest.MonkeyPatch) -> None:
    import tests.conftest as conftest

    monkeypatch.setenv("PRECIS_COVERAGE_RUN", "1")
    items = [_FakeItem("tests/a.py::test_slow", marks={"slow"})]
    config = _FakeCollectConfig()
    conftest.pytest_collection_modifyitems(
        cast("pytest.Config", config), cast("list[pytest.Item]", items)
    )

    assert [item.nodeid for item in items] == ["tests/a.py::test_slow"]
    assert config.deselected == []


def test_coverage_run_caps_workers_at_two(monkeypatch: pytest.MonkeyPatch) -> None:
    import tests.conftest as conftest

    monkeypatch.setenv("PRECIS_COVERAGE_RUN", "1")
    monkeypatch.setattr(conftest._worker_budget, "cgroup_limit_bytes", lambda: None)
    for requested, want in [(4, 2), (2, 2), (1, 1), (None, 2)]:
        config = _FakeCollectConfig()
        config.option.maxprocesses = requested
        gen = conftest.pytest_cmdline_main(cast("pytest.Config", config))
        next(gen)
        try:
            assert config.option.maxprocesses == want
        finally:
            with pytest.raises(StopIteration):
                next(gen)
