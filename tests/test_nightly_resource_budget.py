"""Nightly telemetry must not change suite selection or hide its exit status."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import cast

import pytest
import yaml

# These private APIs follow the pytest version in uv.lock, not the minimum in
# pyproject.toml. When updating that pin, run this file via scripts/test and
# verify that Expression.evaluate still accepts the MarkMatcher built from
# pytest marks, so the assertion uses the same -m semantics as the suite.
from _pytest.mark import MarkMatcher
from _pytest.mark.expression import Expression

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only bash coverage-shell harness"
)


def _coverage_step() -> dict:
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/check.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    return next(
        step for step in jobs["coverage-db-shard"]["steps"] if step.get("id") == "suite"
    )


def _coverage_script() -> str:
    script = _coverage_step()["run"]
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
elif command == "jq":
    data = json.loads(sys.stdin.read())
    key = sys.argv[sys.argv.index("--arg") + 2]
    for item in data[key]:
        print(item)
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
    for command in ("free", "df", "vmstat", "jq", "uv"):
        executable = directory / command
        executable.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} {command} "$@"\n',
            encoding="utf-8",
        )
        executable.chmod(0o755)
    return os.environ | {
        "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
        "NIGHTLY_TEST_STATE": str(directory),
        "SHARD": "2",
        "TOTAL_SHARDS": "10",
        "SHARD_FILES": json.dumps({"2": ["tests/test_alpha.py", "tests/test_beta.py"]}),
    }


@pytest.mark.parametrize("suite_exit", [0, 23], ids=["passing-suite", "failing-suite"])
def test_coverage_monitor_preserves_suite_result_and_reaps_child(
    tmp_path: Path, suite_exit: int
) -> None:
    environment = _fake_commands(tmp_path) | {
        "NIGHTLY_TEST_EXIT": str(suite_exit),
    }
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
        assert (tmp_path / ".coverage-suite-exit").read_text(
            encoding="utf-8"
        ).strip() == str(suite_exit)
        pid = int(monitor_pid.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

        arguments = json.loads(
            (tmp_path / "suite-args.json").read_text(encoding="utf-8")
        )
        arguments = arguments[arguments.index("pytest") + 1 :]
        # Use pytest's marker semantics on the arguments emitted by check.yml.
        marker_options = [
            index
            for index, argument in enumerate(arguments)
            if argument in {"-m", "--markexpr"}
            or argument.startswith(("-m=", "--markexpr="))
        ]
        assert len(marker_options) == 1, arguments
        option_index = marker_options[0]
        option = arguments[option_index]
        expression = Expression.compile(
            option.split("=", 1)[1] if "=" in option else arguments[option_index + 1]
        )
        for slow_marks in ((), ("slow",)):
            for exclusion_marks in (
                (),
                ("no_cov",),
                ("nightly",),
                ("no_cov", "nightly"),
            ):
                marks = slow_marks + exclusion_marks
                matcher = MarkMatcher.from_markers(
                    getattr(pytest.mark, name).mark for name in marks
                )
                assert expression.evaluate(matcher) == (not exclusion_marks), marks
        assert "--cov=src" in arguments
        assert "--cov-context=test" in arguments
        assert "--junitxml=coverage-junit.xml" in arguments
        shard_idx = arguments.index("--shard")
        assert arguments[shard_idx + 1] == "2/10"
        assert "tests/test_alpha.py" in arguments
        assert "tests/test_beta.py" in arguments
        assert not any(
            argument.startswith(("--ignore", "--deselect", "--timeout"))
            or argument in {"-k", "--lf", "--last-failed"}
            for argument in arguments
        )
    finally:
        if monitor_pid.exists():
            try:
                os.kill(int(monitor_pid.read_text(encoding="utf-8")), signal.SIGKILL)
            except ProcessLookupError:
                pass


class _FakeWorkerConfig:
    def __init__(self) -> None:
        self.option = type("_O", (), {"maxprocesses": None})()
        self.pluginmanager = self

    def hasplugin(self, name: str) -> bool:
        return name == "xdist"

    def getoption(self, name: str, default: object = None) -> object:
        if name == "maxprocesses":
            return self.option.maxprocesses
        return None if name == "--shard" else ""


def test_coverage_run_caps_workers_at_two(monkeypatch: pytest.MonkeyPatch) -> None:
    import tests.conftest as conftest

    monkeypatch.setenv("PRECIS_COVERAGE_RUN", "1")
    monkeypatch.setattr(conftest._worker_budget, "cgroup_limit_bytes", lambda: None)
    for requested, want in [(4, 2), (2, 2), (1, 1), (None, 2)]:
        config = _FakeWorkerConfig()
        config.option.maxprocesses = requested
        gen = conftest.pytest_cmdline_main(cast("pytest.Config", config))
        next(gen)
        try:
            assert config.option.maxprocesses == want
        finally:
            with pytest.raises(StopIteration):
                next(gen)


def test_coverage_db_states_no_worker_count() -> None:
    """gr831477: the traced worker count has one source — the
    PRECIS_COVERAGE_RUN cap in tests/conftest.py. The suite step arms the
    cap through its env and passes no -n/--numprocesses/--maxprocesses of
    its own: it still passed `-n 4` after the cap became two, a second
    spelling that had already drifted. addopts' `-n auto` supplies the
    parallelism the cap bounds."""
    step = _coverage_step()
    assert step.get("env", {}).get("PRECIS_COVERAGE_RUN") == "1", (
        "the suite step no longer arms tests/conftest.py's worker cap"
    )
    argv = shlex.split(step["run"])
    argv = argv[argv.index("pytest") + 1 :]
    worker_flags = [
        arg
        for arg in argv
        if (arg.startswith("-n") and not arg.startswith("--"))
        or arg.startswith(("--numprocesses", "--maxprocesses"))
    ]
    assert not worker_flags, (
        "check.yml states a traced worker count that drifts from "
        f"tests/conftest.py's cap (gr831477): {worker_flags}"
    )
    addopts = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )["tool"]["pytest"]["ini_options"]["addopts"]
    assert "-n auto" in addopts, "the suite needs addopts' -n auto to parallelise"
