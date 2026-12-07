"""scripts/todorows-diff: arguments, counting, the report and the read-only connection."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from precis.store import Store
from precis.testing import db
from precis.todocore import check

COPIED = ["--copied-at", "2026-12-06T21:56:00+00:00"]


def test_data_of_literals_match_their_callers() -> None:
    from precis.todo import guards
    from precis.workers.executors import ZERO_LLM_EXECUTORS, claude_inproc

    assert check.ROTATION_ROOT_KEY == guards.META_ROTATION_ROOT
    assert check.WORKER_MINTABLE_KEY == guards.META_WORKER_MINTABLE
    assert check.DECOMPOSE_ATTEMPTED_KEY == claude_inproc._DECOMPOSE_ATTEMPTED_KEY
    assert set(check.ZERO_LLM_EXECUTORS) == ZERO_LLM_EXECUTORS


def test_status_of_literals_match_their_callers() -> None:
    from precis.todo import (
        BLOCKER_TERMINAL_STATUSES,
        TERMINAL_TODO_STATUSES,
        blocker_terminal_sql,
    )
    from precis.workers import gripe_triage

    assert set(check.TODO_TERMINAL_STATUSES) == TERMINAL_TODO_STATUSES
    assert set(check.BLOCKER_TERMINAL_STATUSES) == BLOCKER_TERMINAL_STATUSES
    assert blocker_terminal_sql() == check.BLOCKER_TERMINAL_SQL
    assert set(check.GRIPE_SETTLED_STATUSES) == set(gripe_triage._RETO_SETTLED_STATUSES)
    assert check.RULING_ASK_TAG == gripe_triage.RULING_ASK_TAG


def test_blockers_of_literals_match_their_callers() -> None:
    from precis.plans import red_waiver
    from precis.todo import blocked, blocker_terminal_sql
    from precis.todocore import links
    from precis.workers import factory_rescue

    assert blocked._open_blocker_predicate() == check.OPEN_BLOCKER_SQL
    assert f"l.relation = '{links.BLOCKED_BY}'" in check.OPEN_BLOCKER_SQL
    assert blocker_terminal_sql() == check.BLOCKER_TERMINAL_SQL
    assert (
        set(check.BLOCKER_TERMINAL_STATUSES) == factory_rescue.BLOCKER_TERMINAL_STATUSES
    )
    assert set(check.TODO_TERMINAL_STATUSES) == red_waiver.TERMINAL_TODO_STATUSES


def test_tags_of_literals_match_their_callers() -> None:
    from precis.todo import guards
    from precis.todocore import tags
    from precis.workers import gripe_dispatch

    assert check.ROUTE_BUILDER_TAG == gripe_dispatch.ROUTE_BUILDER_TAG
    assert tags.CLAIM_NAMESPACE + ":" == guards.CLAIM_PREFIX
    assert check.NOBODY.startswith(guards.CLAIM_PREFIX)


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
        inputs: Any, call: check.Call, o: Any, n: Any, content: Any, conn: Any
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
    conn = check.connect(db._active_dsn())
    try:
        check.begin(conn, timeout_seconds=5)
        assert conn.execute("SHOW transaction_isolation").fetchone() == (
            "repeatable read",
        )
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("CREATE TEMP TABLE todorows_diff_probe (x int)")
    finally:
        conn.rollback()
        conn.close()


def test_every_check_runs_both_sides_without_error(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    from mcp_dispatch_pg import Content
    from mcp_dispatch_pg.registry import link_type_put

    from precis.testing.content import ACTOR, register_type, registry_rows

    for slug, code in (("todo", "td"), ("gripe", "gr")):
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    api = Content(content_db, actor=ACTOR)
    link_type_put(content_db, slug="blocked-by")
    root = api.put("todo", title="root", data={"schedule": {"cron": "* * * * *"}})
    leaf = api.put(
        "todo",
        title="leaf",
        parent=root.id,
        tags=["STATUS:done", "PRIO:1", "halt"],
        data={"executor": "ssh_node", "parked": {"why": "x"}, "budget_usd": 2},
    )
    blocker = api.put(
        "todo",
        title="ask blocker",
        tags=["ask-user"],
        data={"ask": {"kind": "approval"}, "pending_land": {}, "op": "ci_red_digest"},
    )
    api.link(root.id, "blocked-by", blocker.id)
    api.link(leaf.id, "blocked-by", root.id)
    api.state(leaf.id, "factory.last_parked_at", "2026-12-01T10:00:00+00:00")
    api.tag(leaf.id, add=["attempt:2", "route:builder"])
    api.tag(
        leaf.id,
        add=["claimed-by:w"],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    inputs = check.Inputs(
        copied_at=datetime(2026, 12, 6, tzinfo=UTC),
        open_todos=[root.id, leaf.id],
        claims={leaf.id: ["claimed-by:w"]},
    )
    for name, one in check.CHECKS.items():
        outcome = check.compare(one, content_db, api, inputs)
        assert outcome.errors == 0, (name, outcome.error_examples)


def test_difference_shows_only_what_differs() -> None:
    old = ((1, "a"), (2, "b"), (3, "c"))
    new = ((1, "a"), (2, "x"), (4, "d"))
    assert check.difference(old, new) == (
        "only old (3, 'c'); only new (4, 'd'); 2: [1] old='b' new='x'"
    )
    assert check.difference((1, None), (1, 2)) == "[1] old=None new=2"
    assert check.difference(None, (1,)) == "old=None new=(1,)"
    assert check._brief({"ref_ids": list(range(9)), "key": "k"}) == (
        "(ref_ids=<9 ids>, key='k')"
    )


def test_tag_differences_name_their_reason() -> None:
    rows = [
        (1, "OPEN", "claimed-by:a", True),
        (1, "OPEN", "attempt:2", False),
        (2, "OPEN", "cluster:x", False),
        (3, "FLAG", "fix:y", False),
        (4, "OPEN", "SPACE:work", False),
        (5, "OPEN", "halt", False),
    ]
    why = check._why_only_old
    assert str(why(1, "claimed-by:a", rows, set())).startswith("an expired tagging")
    assert why(1, "attempt:2", rows, set()) == "a tag the copy cut"
    assert str(why(2, "cluster:x", rows, {2})).startswith("a cluster tag on a done")
    assert why(2, "cluster:x", rows, set()) is None
    assert str(why(4, "SPACE:work", rows, set())).startswith("an OPEN value spelled")
    assert why(5, "halt", rows, set()) is None
    assert str(check._why_only_new(3, "fix:y", rows)).startswith("a FLAG tag")
    assert str(check._why_only_new(6, "plan-root", rows)).startswith("the plan-root")
    assert check._why_only_new(5, "halt", rows) is None


def test_resolved_dependent_difference_checks_the_actual_count_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def dependents(content: Any, ids: list[int], **filters: Any) -> Any:
        assert ids == [100]
        assert filters["outside"] == check.BLOCKER_TERMINAL_STATUSES
        return [
            (SimpleNamespace(src=100), SimpleNamespace(id=1)),
            (SimpleNamespace(src=100), SimpleNamespace(id=2)),
        ]

    def resolved(conn: Any, *, ref_ids: list[int]) -> list[tuple[int]]:
        assert ref_ids == [1, 2]
        return [(1,)]

    monkeypatch.setattr(check.links, "dependents", dependents)
    monkeypatch.setattr(check.diff, "resolved_records", resolved)
    reason: Any = check._resolved_dependents
    args = (_inputs(), {"ref_ids": [100]})
    assert reason(*args, [(100, 1)], [(100, 2)], None, None) == (
        "resolved_at set on a dependent whose STATUS is not terminal"
    )
    assert reason(*args, [], [(100, 2)], None, None) is None
    assert reason(*args, [(100, 1)], [(100, 3)], None, None) is None


def test_an_empty_tag_part_reads_as_unnamed() -> None:
    old = {(1, "thread:"), (2, "thread:"), (3, ":")}
    new = {(1, "thread:unnamed"), (3, ":unnamed")}
    assert check._unnamed(old, new) == {(1, "thread:")}


def test_functions_per_snapshot_must_be_positive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        check._arguments(_args("--functions-per-snapshot", "0"))
    assert "1 or more" in capsys.readouterr().err
    assert check._arguments(_args()).functions_per_snapshot == 1
