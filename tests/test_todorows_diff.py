"""scripts/todorows-diff: arguments, counting, the report and the read-only connection."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest

from precis.store import Store
from precis.testing import db
from precis.todocore import check

COPIED = ["--copied-at", "2026-12-06T21:56:00+00:00"]


def _args(*extra: str) -> list[str]:
    return [
        "identity.title",
        "--database-url",
        "postgresql:///x",
        "--report",
        "r.md",
        *COPIED,
        *extra,
    ]


def test_the_database_url_has_no_default(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        check._arguments(["identity.title", "--report", "r.md", *COPIED])
    assert stop.value.code == 2
    assert "--database-url" in capsys.readouterr().err


def test_arguments_refuse_unknown_functions_and_naive_times(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        check._arguments(["identity.nope", *_args()[1:]])
    assert "No check for identity.nope" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        check._arguments([*_args()[:-2], "--copied-at", "2026-12-06T21:56:00"])
    assert "time zone offset" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        check._arguments(_args()[1:])
    assert "Name the functions" in capsys.readouterr().err
    args = check._arguments(_args("--timeout", "5"))
    assert (args.functions, args.timeout, args.report) == (
        ["identity.title"],
        5,
        Path("r.md"),
    )


def test_list_prints_every_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main(["--list"]) == 0
    assert capsys.readouterr().out.split() == list(check.CHECKS)


def test_every_check_names_an_existing_todorows_function() -> None:
    from precis import todorows

    for name in check.CHECKS:
        module, function = name.split(".")
        assert callable(getattr(getattr(todorows, module), function)), name


class _Conn:
    def transaction(self) -> Any:
        return nullcontext()


def _inputs() -> check.Inputs:
    return check.Inputs(
        copied_at=datetime(2026, 12, 6, tzinfo=UTC), open_todos=[1, 2, 3, 4]
    )


def test_compare_counts_equal_expected_unexpected_and_failed_calls() -> None:
    answers = {1: ("a", "a"), 2: ("a", "b"), 3: ("a", "c")}

    def old(conn: Any, call: check.Call) -> Any:
        if call["ref_id"] == 4:
            raise RuntimeError("boom")
        return answers.get(call["ref_id"], (None, None))[0]

    def new(content: Any, call: check.Call) -> Any:
        return answers.get(call["ref_id"], (None, None))[1]

    def expected(
        inputs: Any, call: check.Call, o: Any, n: Any, content: Any
    ) -> str | None:
        return "known" if n == "b" else None

    fake = check.Check(
        "fake.check", lambda i: [{"ref_id": x} for x in i.every()], old, new, expected
    )
    outcome = check.compare(fake, _Conn(), None, _inputs())  # type: ignore[arg-type]
    assert (outcome.calls, outcome.equal, outcome.unexpected, outcome.errors) == (
        6,
        3,
        1,
        1,
    )
    assert outcome.expected == {"known": 1}
    assert "old='a' new='c'" in outcome.unexpected_examples[0]
    assert "RuntimeError: boom" in outcome.error_examples[0]
    assert not outcome.clean
    text = check.report([outcome], _inputs(), 7)
    assert "| `fake.check` | 6 | 3 | 1 | 1 | 1 |" in text
    assert (
        "Expected, known: 1" in text and "Unexpected: 1" in text and "Errors: 1" in text
    )


def test_lists_and_tuples_compare_alike() -> None:
    assert check._normal([(1, {"b": 2, "a": [1]})]) == check._normal(
        ((1, {"a": (1,), "b": 2}),)
    )


def test_the_connection_is_read_only_repeatable_read(store: Store) -> None:
    conn = check.connect(db._active_dsn(), timeout_seconds=5)
    try:
        assert conn.execute("SHOW transaction_isolation").fetchone() == (
            "repeatable read",
        )
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("CREATE TEMP TABLE todorows_diff_probe (x int)")
    finally:
        conn.rollback()
        conn.close()
