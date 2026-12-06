"""Offline operator-command behavior; PostgreSQL is never opened here."""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import psycopg
import pytest
from psycopg.pq import DiagnosticField

from precis.cli import port
from precis.port.runner import (
    PortError,
    Runner,
    StepStatus,
    _conninfo,
    _server_diagnostics,
)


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
        def __init__(self, **options: Any) -> None:
            pass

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
        def __init__(self, **options: Any) -> None:
            pass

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


def test_server_diagnostics_include_available_fields_and_bound_detail() -> None:
    detail = "Failing row contains (" + "é" * 400 + ")."
    error = psycopg.errors.CheckViolation(
        "server error with a full row that must not be printed",
        info={
            DiagnosticField.MESSAGE_PRIMARY: b'new row violates check constraint "positive_value"',
            DiagnosticField.CONSTRAINT_NAME: b"positive_value",
            DiagnosticField.TABLE_NAME: b"constraint_probe",
            DiagnosticField.COLUMN_NAME: b"value",
            DiagnosticField.MESSAGE_DETAIL: detail.encode("utf-8"),
            DiagnosticField.STATEMENT_POSITION: b"42",
        },
    )
    assert _server_diagnostics(error) == (
        'SQLSTATE: 23514; message: new row violates check constraint "positive_value"; '
        "constraint: positive_value; table: constraint_probe; column: value; "
        f"DETAIL: {detail[:300]}; statement position: 42"
    )


def test_server_diagnostics_omit_unavailable_optional_fields() -> None:
    error = psycopg.errors.SyntaxError(
        info={DiagnosticField.MESSAGE_PRIMARY: b'syntax error at or near "FROM"'}
    )
    assert _server_diagnostics(error) == (
        'SQLSTATE: 42601; message: syntax error at or near "FROM"'
    )


def test_installed_steps_are_contiguous_and_have_no_log_copy() -> None:
    assert [(step.step, step.name) for step in Runner().steps] == [
        (1, "registries"),
        (2, "things"),
        (3, "pieces"),
        (4, "links"),
        (5, "names"),
        (6, "tags"),
        (7, "blobs"),
        (8, "derived"),
        (9, "state"),
    ]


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


def _step_file(directory: Path, number: int, name: str = "example") -> None:
    (directory / f"{number:02d}_{name}.sql").write_text(
        f"SELECT {number};\n-- port:check empty\nSELECT 1 WHERE false;\n"
        "-- port:report\nSELECT 'rows', 0;\n",
        encoding="utf-8",
    )


def test_missing_step_numbers_are_allowed_and_present_steps_keep_number_order(
    tmp_path: Path,
) -> None:
    for number in (10, 7, 1, 3):
        _step_file(tmp_path, number)
    assert [s.step for s in Runner(sql_dir=tmp_path).steps] == [1, 3, 7, 10]


def test_two_files_cannot_claim_the_same_step_number(tmp_path: Path) -> None:
    _step_file(tmp_path, 1)
    _step_file(tmp_path, 1, "duplicate")
    with pytest.raises(PortError, match="uniquely numbered"):
        Runner(sql_dir=tmp_path)


def test_sparse_step_numbers_run_resume_and_enforce_the_pending_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_dispatch_pg.migrate import Runner as CoreRunner

    for number in (1, 7, 10):
        _step_file(tmp_path, number)
    runner = Runner(sql_dir=tmp_path)
    finished_steps = {1}
    now = datetime(2026, 1, 1, tzinfo=UTC)

    def statuses(connection: Any) -> list[StepStatus]:
        return [
            StepStatus(s.step, s.name, s.checksum, now, now, 0)
            if s.step in finished_steps
            else StepStatus(s.step, s.name, s.checksum)
            for s in runner.steps
        ]

    connection = MagicMock()
    connection.transaction.side_effect = nullcontext

    def execute(query: str, params: Any = None, **kwargs: Any) -> MagicMock:
        cursor = MagicMock()
        cursor.statusmessage = "SELECT 1"
        cursor.nextset.return_value = False
        cursor.fetchone.return_value = (
            (True,) if "pg_try_advisory_lock" in query else None
        )
        cursor.fetchall.return_value = [("rows", 0)]
        cursor.fetchmany.return_value = []
        if query.startswith("UPDATE port.step"):
            finished_steps.add(params[1])
        return cursor

    connection.execute.side_effect = execute
    monkeypatch.setattr(runner, "_connection", lambda address: nullcontext(connection))
    monkeypatch.setattr(runner, "_check", statuses)
    monkeypatch.setattr(runner, "_status", statuses)
    monkeypatch.setattr(runner, "_exclusive", lambda connection: None)
    monkeypatch.setattr(CoreRunner, "migrate", lambda *args, **kwargs: None)
    with pytest.raises(PortError, match="Run step 07 before step 10"):
        runner.run("dbname=test_database", step=10)
    assert [s.step for s in runner.run("dbname=test_database", step=7)] == [7]
    assert runner.run("dbname=test_database", step=7) == []
    assert [s.step for s in runner.run("dbname=test_database")] == [10]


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


def test_host_modules_keep_their_order_and_fixture_subsets_keep_their_layouts() -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    from precis.modules import host_modules

    for subset, expected in (
        (None, ["core", "job", "precis_content"]),
        (("job",), ["core", "job"]),
        (("precis_content",), ["core", "precis_content"]),
        ((), ["core"]),
    ):
        assert [
            module.name for module in CoreRunner(host_modules(only=subset)).modules
        ] == expected


def test_status_names_pending_module_files_and_counts_kept_registry_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    runner = Runner()
    connection = MagicMock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchone.return_value = (7,)
    monkeypatch.setattr(runner, "_connection", lambda _: nullcontext(connection))
    monkeypatch.setattr(runner, "_status", lambda _: [])
    monkeypatch.setattr(runner, "_exists", lambda *args: True)
    monkeypatch.setattr(
        CoreRunner,
        "status",
        lambda *args: [
            SimpleNamespace(
                applied=False,
                migration=SimpleNamespace(module="job", version=1, name="tables"),
            )
        ],
    )
    assert runner.status("dbname=test") == []
    output = capsys.readouterr().out
    assert "migration job/0001_tables: pending" in output
    assert "registry rows kept with differences: 7" in output
    connection.execute.assert_any_call("SET TRANSACTION READ ONLY")


def test_check_prints_the_step_one_decisions_without_writing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = Runner()
    connection = MagicMock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchall.return_value = [
        ("job", "job", 4),
        ("agentlog", "agentlog", 3),
        ("retired", "memory", 2),
        ("metadata", "todo", 1),
    ]
    monkeypatch.setattr(runner, "_connection", lambda _: nullcontext(connection))
    monkeypatch.setattr(runner, "_check", lambda _: [])
    runner.check("dbname=unused")
    queries = [call.args[0] for call in connection.execute.call_args_list]
    assert queries[0] == "SET TRANSACTION READ ONLY"
    assert len(queries) == 2
    assert queries[1].startswith("WITH left_out AS (SELECT ref_id, kind, reason")
    assert "CREATE" not in queries[1]
    assert capsys.readouterr().out.splitlines() == [
        "planned left out things job job: 4",
        "planned left out things agentlog agentlog: 3",
        "planned left out things retired memory: 2",
        "planned left out things metadata todo: 1",
    ]


def test_status_reprints_completed_step_reports(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    runner = Runner()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    step = runner.steps[0]
    connection = MagicMock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchall.return_value = [
        (1, "left out things retired memory", 2)
    ]
    statuses = [StepStatus(step.step, step.name, step.checksum, now, now, 0)]
    monkeypatch.setattr(runner, "_connection", lambda _: nullcontext(connection))
    monkeypatch.setattr(runner, "_status", lambda _: statuses)
    monkeypatch.setattr(runner, "_exists", lambda _, name: name == "port.report")
    monkeypatch.setattr(CoreRunner, "status", lambda *args: [])
    assert runner.status("dbname=unused") == statuses
    connection.execute.assert_any_call(
        "SELECT step, label, amount FROM port.report ORDER BY step, ordinal"
    )
    assert "01 left out things retired memory: 2" in capsys.readouterr().out


def test_the_copy_adds_its_time_limits_and_keeps_the_options_the_operator_gave() -> (
    None
):
    from psycopg.conninfo import conninfo_to_dict

    plain = str(conninfo_to_dict(_conninfo("dbname=old"))["options"])
    assert "statement_timeout" in plain and "lock_timeout" in plain
    given = str(
        conninfo_to_dict(_conninfo("dbname=old options='-c role=owner_role'"))[
            "options"
        ]
    )
    assert given.startswith(plain)
    assert given.endswith("-c role=owner_role")


def test_the_command_passes_each_named_role_to_the_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class Recorder:
        def __init__(self, ignore_roles: Any = ()) -> None:
            seen["roles"] = list(ignore_roles)

        def check(self, address: str) -> None:
            seen["address"] = address

    monkeypatch.setattr(port, "Runner", Recorder)
    monkeypatch.setattr(port, "resolve_dsn", lambda given: "dbname=old")
    parser = argparse.ArgumentParser()
    port.add_parser(parser.add_subparsers(dest="command"))
    port.run(
        parser.parse_args(
            ["port", "check", "--ignore-role", "monitor", "--ignore-role", "probe"]
        )
    )
    assert seen == {"roles": ["monitor", "probe"], "address": "dbname=old"}
