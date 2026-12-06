"""Offline operator-command behavior; PostgreSQL is never opened here."""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from precis.cli import port
from precis.port.runner import PortError, Runner, StepStatus


def _arguments(*words: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    port.add_parser(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["port", *words])


@pytest.mark.parametrize("command", ["check", "run", "status"])
def test_each_copy_command_accepts_a_database_override(command: str) -> None:
    args = _arguments(command, "--database-url", "test-database")
    assert args.port_command == command
    assert args.database_url == "test-database"


def test_a_numbered_step_is_accepted_only_for_run() -> None:
    assert _arguments("run", "--step", "03").step == 3
    for command in ("check", "status"):
        with pytest.raises(SystemExit) as refused:
            _arguments(command, "--step", "03")
        assert refused.value.code == 2


@pytest.mark.parametrize("command", ["check", "run", "status"])
def test_the_command_calls_the_runner_once_and_prints_its_result(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called: list[tuple[str, str, int | None]] = []
    finished = datetime(2026, 1, 1, tzinfo=UTC)
    status = StepStatus(3, "pieces", "a" * 64, finished, finished, 7)

    class Recorder:
        def check(self, address: str) -> None:
            called.append(("check", address, None))

        def run(self, address: str, step: int | None = None) -> list[StepStatus]:
            called.append(("run", address, step))
            return [status]

        def status(self, address: str) -> list[StepStatus]:
            called.append(("status", address, None))
            return [status]

    monkeypatch.setattr(port, "Runner", Recorder)
    monkeypatch.setattr(port, "resolve_dsn", lambda value: value)
    words = [command, "--database-url", "test-database"]
    if command == "run":
        words.extend(["--step", "03"])
    port.run(_arguments(*words))
    assert called == [(command, "test-database", 3 if command == "run" else None)]
    output = capsys.readouterr().out
    if command == "check":
        assert "nothing changed" in output
    else:
        assert "pieces" in output
        assert "7" in output


def test_an_operator_refusal_exits_unsuccessfully_with_the_next_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RefusingRunner:
        def check(self, address: str) -> None:
            raise PortError("Stop the service and retry precis port check.")

    monkeypatch.setattr(port, "Runner", RefusingRunner)
    monkeypatch.setattr(port, "resolve_dsn", lambda value: value)
    with pytest.raises(
        SystemExit, match="Stop the service and retry precis port check"
    ):
        port.run(_arguments("check", "--database-url", "test-database"))


def test_an_unknown_step_is_refused_before_connecting_to_a_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("an invalid step must not open a database connection")

    monkeypatch.setattr("precis.port.runner.psycopg.connect", forbidden)
    with pytest.raises(PortError, match="step"):
        Runner().run("test-database", step=99)


def test_step_checksums_distinguish_the_exact_lf_and_crlf_file_bytes(
    tmp_path: Path,
) -> None:
    source = (
        "SELECT 1;\n"
        "-- port:check empty\n"
        "SELECT 1 WHERE false;\n"
        "-- port:report\n"
        "SELECT 'rows', 0;\n"
    )
    path = tmp_path / "01_example.sql"
    checksums = []
    for content in (
        source.encode("utf-8"),
        source.replace("\n", "\r\n").encode("utf-8"),
    ):
        path.write_bytes(content)
        step = Runner(sql_dir=tmp_path).steps[0]
        assert step.checksum == hashlib.sha256(content).hexdigest()
        checksums.append(step.checksum)
    assert checksums[0] != checksums[1]


def test_a_failed_check_lists_at_most_ten_affected_rows_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "01_names.sql").write_text(
        "SELECT 1;\n-- port:check collisions\nSELECT 'collision';\n"
        "-- port:report\nSELECT 'names', 0;\n",
        encoding="utf-8",
    )
    runner = Runner(sql_dir=tmp_path)
    pending = [StepStatus(1, "names", runner.steps[0].checksum)]
    rollbacks: list[BaseException] = []

    class Cursor:
        statusmessage = None

        def fetchone(self) -> tuple[bool]:
            return (True,)

        def nextset(self) -> bool:
            return False

        def fetchmany(self, size: int) -> list[tuple[str]]:
            assert size == 10
            return [(f"affected-{i}",) for i in range(size)]

    class Connection:
        def execute(self, *args: Any, **kwargs: Any) -> Cursor:
            return Cursor()

        @contextmanager
        def transaction(self) -> Iterator[None]:
            try:
                yield
            except PortError as error:
                rollbacks.append(error)
                raise

    @contextmanager
    def connection(address: str) -> Iterator[Connection]:
        yield Connection()

    monkeypatch.setattr(runner, "_connection", connection)
    monkeypatch.setattr(runner, "_check", lambda _: pending)
    monkeypatch.setattr("mcp_dispatch_pg.migrate.Runner.migrate", lambda *a, **k: None)
    with pytest.raises(PortError, match="check collisions") as refused:
        runner.run("dbname=unused")
    assert rollbacks == [refused.value]
    assert "affected-0" in str(refused.value)
    assert "affected-9" in str(refused.value)
    assert "affected-10" not in str(refused.value)
    assert "Repair" in str(refused.value)
