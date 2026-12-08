"""Gripe parity arguments, sampling, differences and read-only safeguards."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Record

from precis.port import gripe_parity as parity
from precis.todocore import check
from precis.utils.db import with_tcp_keepalive

COPIED_AT = datetime(2026, 12, 6, tzinfo=UTC)


def _arguments(*extra: str) -> list[str]:
    return [
        "--database-url",
        "postgresql:///parity_test",
        "--report",
        "report.md",
        "--copied-at",
        COPIED_AT.isoformat(),
        *extra,
    ]


def test_database_url_is_required_even_with_an_environment_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql:///unused_test")
    with pytest.raises(SystemExit) as stopped:
        parity._arguments(_arguments()[2:])
    assert stopped.value.code == 2
    assert "--database-url" in capsys.readouterr().err


def test_naive_copy_time_and_nonpositive_timeout_refuse(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        parity._arguments([*_arguments()[:-1], "2026-12-06T00:00:00"])
    assert "time zone offset" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        parity._arguments(_arguments("--timeout", "0"))
    assert "1 or more" in capsys.readouterr().err
    args = parity._arguments(_arguments("--timeout", "5", "--seed", "7"))
    assert (args.timeout, args.seed, args.report, args.copied_at) == (
        5,
        7,
        Path("report.md"),
        COPIED_AT,
    )


class _Connection:
    def transaction(self) -> Any:
        return nullcontext()


def test_comparison_and_report_count_only_differences_and_failed_calls() -> None:
    inputs = check.Inputs(copied_at=COPIED_AT, open_gripes=[1, 2, 3, 4])

    def old(conn: Any, call: check.Call) -> Any:
        if call["ref_id"] == 4:
            raise RuntimeError("failed read")
        return "before" if call["ref_id"] in (2, 3) else "equal"

    def new(content: Any, call: check.Call) -> Any:
        return "after" if call["ref_id"] in (2, 3) else "equal"

    def expected(
        inputs: Any, call: check.Call, old: Any, new: Any, content: Any, conn: Any
    ) -> str | None:
        return "a gripe edited on core after the copy" if call["ref_id"] == 2 else None

    item = check.Check("body", check._ids, old, new, expected)
    outcome = check.compare(item, _Connection(), None, inputs)  # type: ignore[arg-type]
    assert (
        outcome.calls,
        outcome.equal,
        sum(outcome.expected.values()),
        outcome.unexpected,
        outcome.errors,
    ) == (6, 3, 1, 1, 1)
    report = parity.report([outcome], inputs, 7)
    assert "| `body` | 6 | 3 | 1 | 1 | 1 |" in report
    assert "old='before' new='after'" in report
    assert "RuntimeError: failed read" in report
    assert "Expected, a gripe edited on core after the copy: 1" in report
    assert "Sample: 4 open gripes, 0 closed gripes, 2 missing ids." in report
    assert "equal'" not in report


def test_report_limits_examples_to_five() -> None:
    inputs = check.Inputs(copied_at=COPIED_AT, open_gripes=list(range(1, 12)))
    item = check.Check("comments", check._ids, lambda c, q: "old", lambda c, q: "new")
    outcome = check.compare(item, _Connection(), None, inputs)  # type: ignore[arg-type]
    assert outcome.unexpected == 13
    assert len(outcome.unexpected_examples) == 5
    assert parity.report([outcome], inputs, 0).count("old='old' new='new'") == 5


def _record(id: int, **changes: Any) -> Record:
    return (
        Record(
            id=id,
            handle=f"gr{id}",
            type="gripe",
            title="Title",
            text="Body",
            data={},
            root=None,
            parent=None,
            pos=None,
            owner=None,
            created_at=COPIED_AT - timedelta(days=1),
            created_by="unknown",
            edited_at=None,
            edited_by=None,
            retired_at=None,
            replaced_by=None,
            hash=b"h" * 32,
            blob=None,
            bytes=None,
            tags=[],
            state={},
        )
        if not changes
        else replace(_record(id), **changes)
    )


def test_sample_includes_all_open_both_closed_statuses_and_two_missing_ids() -> None:
    content = Mock()
    content.find.side_effect = lambda **kw: (
        [_record(1), _record(2)]
        if kw.get("without")
        else [_record(i) for i in range(10, 160)]
        if kw["tags"] == ["STATUS:done"]
        else [_record(i) for i in range(200, 350)]
    )
    first = parity.sample(content, copied_at=COPIED_AT, seed=7)
    second = parity.sample(content, copied_at=COPIED_AT, seed=7)
    assert first.open_gripes == [1, 2]
    assert len(first.closed_gripes) == len(set(first.closed_gripes)) == 200
    assert first.closed_gripes == second.closed_gripes
    assert any(id < 160 for id in first.closed_gripes)
    assert any(id >= 200 for id in first.closed_gripes)
    assert first.every()[-2:] == list(check.MISSING_IDS)
    assert all(call.kwargs["types"] == "gripe" for call in content.find.call_args_list)


def test_comment_reader_pages_in_position_order() -> None:
    content = Mock()
    content.find.side_effect = [
        [_record(i) for i in range(1000)],
        [_record(1001)],
    ]
    rows = parity._comments(content, {"ref_id": 9})
    assert len(rows) == 1001
    assert content.find.call_args_list[1].kwargs == {
        "limit": 1000,
        "offset": 1000,
        "types": "gripe_comment",
        "under": 9,
        "order": "pos",
        "view": "full",
    }


def test_comment_count_differences_omit_the_unchanged_comments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = Mock()
    conn.transaction.side_effect = nullcontext
    conn.execute.return_value.fetchall.return_value = [("unchanged comment",)]
    content = Mock()
    content.find.return_value = [
        _record(2, text="unchanged comment"),
        _record(3, text="extra comment"),
    ]
    monkeypatch.setattr(parity, "_gripe", lambda content, call: _record(1))
    item = replace(parity.CHECKS[1], calls=lambda inputs: [{"ref_id": 1}])
    outcome = check.compare(item, conn, content, check.Inputs(copied_at=COPIED_AT))
    assert outcome.unexpected == 1
    assert "only new (1, 'extra comment')" in outcome.unexpected_examples[0]
    assert "unchanged comment" not in outcome.unexpected_examples[0]


def test_core_tag_projection_uses_open_names_and_the_status_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        parity,
        "_gripe",
        lambda content, call: _record(1, tags=["STATUS:done", "topic:core", "flag"]),
    )
    assert parity._new_tags(Mock(), {"ref_id": 1}) == [("flag",), ("topic:core",)]
    assert parity._new_status(Mock(), {"ref_id": 1}) == [("STATUS:done",)]


@pytest.mark.parametrize("event", ("created", "edited", "commented", "unchanged"))
def test_core_changes_have_named_reasons(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    after = COPIED_AT + timedelta(seconds=1)
    row = _record(1)
    if event == "created":
        row = replace(row, created_at=after)
    elif event == "edited":
        row = replace(row, edited_at=after)
    monkeypatch.setattr(parity, "_gripe", lambda content, call: row)
    monkeypatch.setattr(
        parity,
        "_comments",
        lambda content, call: (
            [_record(2, created_at=after)] if event == "commented" else []
        ),
    )
    reason = parity._changed(
        check.Inputs(copied_at=COPIED_AT), {"ref_id": 1}, "old", "new", Mock(), Mock()
    )
    assert reason == (
        None if event == "unchanged" else f"a gripe {event} on core after the copy"
    )


def test_connection_and_begin_reuse_the_existing_read_only_safeguards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parity.connect is check.connect
    assert parity.begin is check.begin
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = ("on",)
    opening = Mock(return_value=conn)
    monkeypatch.setattr(psycopg, "connect", opening)
    assert parity.connect("postgresql:///parity_test") is conn
    opening.assert_called_once_with(
        with_tcp_keepalive("postgresql:///parity_test"),
        autocommit=False,
        connect_timeout=10,
    )
    assert conn.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
    assert conn.read_only is True
    parity.begin(conn, timeout_seconds=5)
    conn.rollback.assert_called_once_with()
    assert conn.execute.call_args_list[0].args[0] == (
        "SET LOCAL default_transaction_read_only = on"
    )
    assert "5s" in str(conn.execute.call_args_list[1].args[0])
    assert conn.execute.call_args_list[2].args[0] == "SHOW transaction_read_only"


@pytest.mark.parametrize("reported", (("off",), None))
def test_begin_refuses_a_server_not_reporting_read_only(reported: Any) -> None:
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = reported
    with pytest.raises(RuntimeError, match="not read-only"):
        parity.begin(conn, timeout_seconds=5)
    assert conn.rollback.call_count == 2


@pytest.mark.parametrize("clean", (True, False))
def test_command_rolls_back_closes_reports_and_sets_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean: bool
) -> None:
    conn = Mock()
    monkeypatch.setattr(parity, "connect", lambda url: conn)
    monkeypatch.setattr(parity, "begin", Mock())
    monkeypatch.setattr(parity, "Content", Mock())
    monkeypatch.setattr(
        parity, "sample", lambda *a, **k: check.Inputs(copied_at=COPIED_AT)
    )
    monkeypatch.setattr(
        check,
        "compare",
        lambda item, *a: check.Outcome(
            item.name, calls=1, equal=int(clean), unexpected=int(not clean)
        ),
    )
    destination = tmp_path / "parity.md"
    assert parity.main(_arguments("--report", str(destination))) == (0 if clean else 1)
    conn.rollback.assert_called_once_with()
    conn.close.assert_called_once_with()
    assert "# gripe-parity" in destination.read_text(encoding="utf-8")


def test_connection_failure_still_produces_a_failed_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        parity, "connect", Mock(side_effect=RuntimeError("failed read"))
    )
    destination = tmp_path / "parity.md"
    assert parity.main(_arguments("--report", str(destination))) == 1
    assert "RuntimeError: failed read" in destination.read_text(encoding="utf-8")
