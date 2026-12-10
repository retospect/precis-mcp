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

# The gripe triage checks register from above the todocore fence, as
# scripts/todorows-diff loads them: every check below covers them too.
from precis.workers import gripe_triage_check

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


def test_plan_literals_match_their_callers() -> None:
    import ast
    import inspect

    from precis.plans import logbook, templates, todo_chain
    from precis.todocore import plan, read
    from precis.workers import gripe_dispatch

    assert check.PLAN_BUILD_OPS == gripe_dispatch._BUILD_OPS
    assert check.PLAN_BUILD_TASK_CLASS == gripe_dispatch._BUILD_TASK_CLASS
    assert check.PLAN_SOURCE_TODO_KEY == todo_chain.SOURCE_TODO_KEY
    assert check.PLAN_TERMINAL_STATUSES == gripe_dispatch._TERMINAL_STATUSES
    assert check.PRELAND_REVIEW_KEY == templates.PRELAND_REVIEW_KEY
    # This caller passes an inline literal, not a module constant.
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(logbook)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "nearest_plan_tag"
    ]
    assert len(calls) == 1
    depths = [
        ast.literal_eval(arg.value)
        for arg in calls[0].keywords
        if arg.arg == "max_depth"
    ]
    assert depths == [check.PLAN_MAX_DEPTH]
    assert check.PLAN_ROOT == plan.ROOT_TAG
    assert not set(plan.METADATA_KEYS) & read.STATE_KEYS.keys()


def test_slice_read_checks_cover_sources_gate_sentinel_and_findings() -> None:
    from precis.plans import templates

    inputs = check.Inputs(
        copied_at=datetime(2026, 12, 1, tzinfo=UTC),
        open_todos=[10],
        terminal_todos=[20],
        plan_ids=[30],
        plan_members=[10],
        review_builds=[("10", "a" * 40)],
    )
    gates = check.CHECKS["queues.pending_sha_gates"].calls(inputs)
    assert {call["pending_sha"] for call in gates} == {templates.PENDING_SHA}
    assert {
        "todo_id": 10,
        "plan_tag": "plan:30",
        "pending_sha": templates.PENDING_SHA,
    } in gates
    reviewers = check.CHECKS["data.generated_preland_reviewers"].calls(inputs)
    assert {
        "source_handle": "td10",
        "preland_review_key": templates.PRELAND_REVIEW_KEY,
    } in reviewers
    assert {
        "source_handle": "td20",
        "preland_review_key": templates.PRELAND_REVIEW_KEY,
    } in reviewers
    findings = check.CHECKS["data.review_findings_for_build"].calls(inputs)
    assert {"review_build": "10", "landed_sha": "a" * 40} in findings
    locked = check.CHECKS["locks.metadata"]
    unlocked = check.CHECKS["data.metadata"]
    assert locked.old is unlocked.old and locked.calls is unlocked.calls


def test_slice_read_checks_use_the_ported_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def capture(name: str) -> Any:
        def call(content: Any, **kwargs: Any) -> list[tuple[int]]:
            seen.append((name, kwargs))
            return [(5,)]

        return call

    for name in (
        "generated_preland_reviewers",
        "review_findings_for_build",
        "pending_sha_gates",
    ):
        monkeypatch.setattr(check.core_slices, name, capture(name))
    content: Any = object()
    assert check.CHECKS["data.generated_preland_reviewers"].new(
        content, {"source_handle": "td10", "preland_review_key": "preland_review"}
    ) == [(5,)]
    assert check.CHECKS["data.review_findings_for_build"].new(
        content, {"review_build": "10", "landed_sha": "a" * 40}
    ) == [(5,)]
    assert check.CHECKS["queues.pending_sha_gates"].new(
        content, {"todo_id": 10, "plan_tag": "plan:30", "pending_sha": "0000000"}
    ) == [(5,)]
    assert seen[-1] == (
        "pending_sha_gates",
        {"root": 30, "todo_id": 10, "pending_sha": "0000000"},
    )


def test_plan_arguments_include_roots_and_sampled_todos() -> None:
    inputs = _inputs()
    inputs.plan_ids = [10, 20]
    inputs.plan_members = [11, 21]
    assert check.CHECKS["tree.live_plan_nodes"].calls(inputs)[0]["root_ids"] == [
        10,
        20,
        1,
        2,
        3,
        4,
        *check.MISSING_IDS,
    ]
    assert check.CHECKS["tree.live_plan_ask"].calls(inputs)[0] == {
        "plan_tag": "plan:10",
        "terminal_statuses": list(check.TODO_TERMINAL_STATUSES),
    }
    assert {
        a["ref_id"] for a in check.CHECKS["tree.nearest_plan_tag"].calls(inputs)
    } >= {10, 20, 11, 21}
    assert len(check.PLAN) == 14


def test_tick_read_calls_keep_the_tick_arguments() -> None:
    from precis.workers import release_test_fixes
    from precis.workers.job_types import plan_dispatch

    inputs = _inputs()
    inputs.plan_ids = [10, 20]
    assert check.CHECKS["queues.plan_root_candidates"].calls(inputs) == [{}]
    assert check.CHECKS["tree.todo_descendants_with_root_status"].calls(inputs) == [
        {"root_ids": [10, 20, 1, 2, 3, 4, *check.MISSING_IDS]}
    ]
    calls = check.CHECKS["body.records_with_target_files_and_pieces"].calls(inputs)
    assert calls[0]["target_key"] == plan_dispatch._release.LAND_TARGET_KEY
    assert calls[0]["branch_files_key"] == plan_dispatch._templates.BRANCH_FILES_KEY
    assert calls[0]["body_kind"] == plan_dispatch.TODO_BODY_KIND
    assert calls[0]["comment_kind"] == plan_dispatch._COMMENT_KIND
    descendants = check.CHECKS["tree.tagged_todo_descendants_created_since"].calls(
        inputs
    )
    assert {call["root_id"] for call in descendants} >= {10, 20, 1, 2}
    assert all(call["tag_value"] == plan_dispatch.MINT_HOLD_TAG for call in descendants)
    assert all(call["since"] == inputs.copied_at for call in descendants)
    assert check.CHECKS["data.release_test_ownership"].calls(inputs) == [
        {
            "tests_key": release_test_fixes.TESTS_KEY,
            "carried_key": release_test_fixes.CARRIED_KEY,
        }
    ]
    reports = check.CHECKS["activity.nightly_test_gripe_report_times"].calls(inputs)
    assert {call["root"] for call in reports} == {None, 10, 20, *check.MISSING_IDS}
    assert all(
        call["test_gripe_sql"] == release_test_fixes.TEST_GRIPE_SQL for call in reports
    )
    assert check.CHECKS["data.open_breaker_asks"].calls(inputs) == [
        {"terminal_statuses": list(check.TODO_TERMINAL_STATUSES)}
    ]
    inputs.jobs = [30, 40]
    assert {
        call["job_id"]
        for call in check.CHECKS["data.live_todo_judging_job"].calls(inputs)
    } >= {30, 40}


@pytest.mark.parametrize(
    "name",
    [
        "queues.plan_root_candidates",
        "tree.todo_descendants_with_root_status",
        "body.records_with_target_files_and_pieces",
        "tree.tagged_todo_descendants_created_since",
        "data.live_todo_judging_job",
        "data.release_test_ownership",
        "activity.nightly_test_gripe_report_times",
        "tree.first_related_live_gripe",
        "data.open_breaker_asks",
    ],
)
def test_tick_checks_call_old_reader_with_sampled_arguments(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    module, function = name.split(".")
    reader = check.CHECKS[name]
    calls = reader.calls(_inputs())
    assert calls

    # _old captures the function, so inspect its actual SQL parameters on a
    # cursor double rather than replacing the module attribute after capture.
    class Connection:
        def execute(self, query: str, args: Any = ()) -> Any:
            assert "SELECT" in query
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    for call in calls:
        connection: Any = Connection()
        assert reader.old(connection, call) in ([], None)


def test_tick_piece_reasons_do_not_hide_unrelated_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.todocore import read

    row = SimpleNamespace(
        id=1,
        type="todo",
        state={read.ATTEMPT_KEY: 2},
        data={},
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        edited_at=None,
        retired_at=None,
    )
    content = SimpleNamespace(get=lambda ids, **kw: [row] if 1 in ids else [])
    monkeypatch.setattr(check, "_changed_on_core", lambda *a: None)
    monkeypatch.setattr(
        check, "_old_tag_rows", lambda *a: [(1, "OPEN", "attempt:2", False)]
    )
    monkeypatch.setattr(check, "_closed_gripes", lambda *a: set())
    monkeypatch.setattr(check.comments, "pieces", lambda *a, **kw: [])
    expected: Any = check.CHECKS["body.records_with_target_files_and_pieces"].expected
    old = [(1, "main", ["attempt:2"], ["a.py"], 10, "todo_body", "File: a.py")]
    new = [(1, "main", ["attempt:2"], ["a.py"], 0, "todo_body", "File: a.py")]
    assert expected(_inputs(), {"ref_ids": [1]}, old, new, content, _Conn()) == (
        "the copy assigned todo pieces document positions"
    )
    changed = [(1, "other", ["attempt:2"], ["a.py"], 0, "todo_body", "File: a.py")]
    assert expected(_inputs(), {"ref_ids": [1]}, old, changed, content, _Conn()) is None


def test_tick_piece_job_omission_must_explain_the_entire_difference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = SimpleNamespace(get=lambda ids, **kw: [])
    monkeypatch.setattr(check, "_changed_on_core", lambda *a: None)
    monkeypatch.setattr(
        check.identity, "kind_and_retired", lambda *a, **kw: ("job", None)
    )
    monkeypatch.setattr(check, "_old_tag_rows", lambda *a: [])
    monkeypatch.setattr(check, "_closed_gripes", lambda *a: set())
    monkeypatch.setattr(check.comments, "pieces", lambda *a, **kw: [])
    expected: Any = check.CHECKS["body.records_with_target_files_and_pieces"].expected
    old: list[tuple[Any, ...]] = [(2, None, [], None, None, None, None)]
    assert (
        expected(_inputs(), {"ref_ids": [2]}, old, [], content, _Conn())
        == check.JOB_LEFT_OUT
    )
    assert expected(_inputs(), {"ref_ids": [2]}, old, [(3,)], content, _Conn()) is None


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


def test_the_gripe_triage_checks_register_from_above_the_fence() -> None:
    """todocore never imports the worker; the script loads its checks."""
    names = {c.name for c in gripe_triage_check.TRIAGE_READS}
    assert names == {
        "queues.open_gripes_for_claim",
        "queues.gripes_missing_dispatch_inputs",
        "body.gripe_reports_with_asks",
    }
    assert names <= set(check.CHECKS)
    script = Path(__file__).parents[1] / "scripts" / "todorows-diff"
    assert "import precis.workers.gripe_triage_check" in script.read_text(
        encoding="utf-8"
    )


def test_list_prints_every_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main(["--list"]) == 0
    assert capsys.readouterr().out.split() == list(check.CHECKS)


def test_every_check_names_an_existing_todorows_function() -> None:
    from precis import todorows
    from precis.todocore import minter
    from precis.workers.job_types import plan_dispatch

    for name in check.CHECKS:
        module, function = name.split(".")
        if module == "plan_dispatch":
            assert function == "load"
            assert callable(plan_dispatch._load)
            continue
        if module == "minter":
            # One rule over two todorows reads, so no single function names it.
            assert function == "class_and_hold"
            assert callable(minter.class_of)
            assert callable(minter.held_by)
            continue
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


def test_compare_replaces_a_snapshot_older_than_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 10.0, 70.0, 80.0, 200.0, 210.0])
    monkeypatch.setattr(check.time, "monotonic", lambda: next(clock))
    renewed: list[int] = []
    fake = check.Check(
        "fake.check", lambda i: [{"ref_id": x} for x in (1, 2, 3)], _same, _same
    )
    conn: Any = _Conn()
    content: Any = None
    outcome = check.compare(
        fake,
        conn,
        content,
        _inputs(),
        renew=lambda: renewed.append(1),
        snapshot_seconds=60,
    )
    # Opened at 0; call 1 at 10 keeps it; call 2 at 70 renews (reopened at
    # 80); call 3 at 200 renews again.
    assert outcome.equal == 3
    assert len(renewed) == 2


def _same(_: Any, call: check.Call) -> Any:
    return call["ref_id"]


def test_judging_job_check_scans_core_todos_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scans: list[int] = []

    def judges(content: Any) -> dict[int, list[int]]:
        scans.append(1)
        return {30: [7]}

    monkeypatch.setattr(check.core_tick, "judges_by_job", judges)
    reader = check.CHECKS["data.live_todo_judging_job"]
    content: Any = object()
    assert [reader.new(content, {"job_id": j}) for j in (30, 40, 30)] == [
        (1,),
        None,
        (1,),
    ]
    assert scans == [1]
    inputs = _inputs()
    inputs.jobs = list(range(1000, 1000 + 2 * check.SCAN_CALLS))
    assert len(reader.calls(inputs)) == check.SCAN_CALLS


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

    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    api = Content(content_db, actor=ACTOR)
    # An earlier test of the session may have committed it already.
    if not content_db.execute(
        "SELECT 1 FROM core.link_type WHERE slug = %s", ("blocked-by",)
    ).fetchone():
        link_type_put(content_db, slug="blocked-by")
    # An earlier test of the session may have committed it already.
    if not content_db.execute(
        "SELECT 1 FROM core.link_type WHERE slug = %s", ("related-to",)
    ).fetchone():
        link_type_put(content_db, slug="related-to")
    root = api.put(
        "todo",
        title="root",
        tags=["plan-root"],
        data={"schedule": {"cron": "* * * * *"}},
    )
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
    subject = api.put("gripe", title="plan subject")
    api.link(root.id, "related-to", subject.id)
    nested = api.put("todo", title="nested root", parent=root.id, tags=["plan-root"])
    nested_leaf = api.put(
        "todo", title="nested member", parent=nested.id, data={"gate": None}
    )
    api.put(
        "todo", title="untagged plan member", parent=root.id, data={"op": "run_slice"}
    )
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
        plan_ids=[root.id, nested.id],
        plan_members=[leaf.id, nested_leaf.id],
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


def _plan_api() -> Any:
    """Small core tree for reason tests that run without PostgreSQL."""
    from mcp_dispatch_pg import TreeHop

    rows = {}
    for id, parent, names in (
        (10, None, ["plan-root"]),
        (11, 10, []),
        (20, 10, ["plan-root"]),
        (21, 20, []),
        (30, None, []),
    ):
        rows[id] = SimpleNamespace(
            id=id,
            parent=parent,
            tags=names,
            type="todo",
            retired_at=None,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
            edited_at=None,
        )

    def tree(ids: Any, *, down: bool = False, depth: int = 1) -> Any:
        asked = [ids] if isinstance(ids, int) else ids
        hops = [TreeHop(id, 0, None) for id in asked if id in rows]
        seen = {h.id for h in hops}
        for level in range(1, depth + 1):
            previous = [h.id for h in hops if h.depth == level - 1]
            fresh = [
                TreeHop(
                    r.id,
                    level,
                    r.parent
                    if down
                    else next(id for id in previous if rows[id].parent == r.id),
                )
                for r in rows.values()
                if r.id not in seen
                and (
                    r.parent in previous
                    if down
                    else any(rows[id].parent == r.id for id in previous)
                )
            ]
            hops.extend(fresh)
            seen.update(h.id for h in fresh)
            if not fresh:
                break
        return hops

    return SimpleNamespace(
        get=lambda ids, **kw: [rows[id] for id in ids if id in rows],
        tree=tree,
        rows=rows,
    )


def test_plan_difference_reasons_replay_membership_and_reject_other_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _plan_api()
    old_tags = [
        (10, "plan:10"),
        (11, None),
        (20, "plan:10"),
        (20, "plan:20"),
        (21, "plan:10"),
        (30, "plan:approved"),
    ]
    monkeypatch.setattr(check.diff, "plan_taggings", lambda *a, **k: old_tags)
    monkeypatch.setattr(check.status, "status_pairs", lambda *a, **k: [])
    monkeypatch.setattr(
        check.tree, "ancestor_ids_of", lambda *a, **k: [(id,) for id in api.rows]
    )
    one = check.CHECKS["tree.live_plan_nodes"]
    call = {"root_ids": [10, 20]}
    old = [(10, 10), (10, 20), (10, 21), (20, 20)]
    new = one.new(api, call)
    assert new == [(10, 10), (10, 11), (20, 20), (20, 21)]
    reason = one.expected(_inputs(), call, old, new, api, None)  # type: ignore[arg-type]
    assert (
        reason is not None
        and "nearer nested" in reason
        and "without an old plan tag" in reason
    )
    assert "verdict" not in reason  # An unrelated invalid tag is outside this call.
    assert one.expected(_inputs(), call, old + [(10, 999)], new, api, None) is None  # type: ignore[arg-type]
    # An unrelated edit is also outside the call and must not hide a bad delta.
    api.rows[30].edited_at = datetime(2026, 12, 7, tzinfo=UTC)
    assert one.expected(_inputs(), call, old + [(10, 999)], new, api, None) is None  # type: ignore[arg-type]


def test_plan_difference_report_measures_subtree_before_nested_cut() -> None:
    api = _plan_api()
    one = check.Check(
        "tree.live_plan_nodes",
        lambda i: [{"root_ids": [10]}],
        lambda c, a: [(10, 10), (10, 11)],
        check.CHECKS["tree.live_plan_nodes"].new,
    )
    outcome = check.compare(one, _Conn(), api, _inputs())  # type: ignore[arg-type]
    assert outcome.clean and outcome.equal == 1 and outcome.largest_subtree == 4
    assert (
        "Largest subtree walked by `tree.live_plan_nodes`: 4 records"
        in check.report([outcome], _inputs(), 1)
    )


def test_plan_difference_names_changed_retired_and_missing_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _plan_api()
    monkeypatch.setattr(check.diff, "plan_taggings", lambda *a, **k: [(30, None)])
    monkeypatch.setattr(check.status, "status_pairs", lambda *a, **k: [])
    monkeypatch.setattr(check.tree, "ancestor_ids_of", lambda *a, **k: [(30,)])
    one = check.CHECKS["tree.ancestor_ids_of"]
    args: Any = (_inputs(), {"ref_ids": [30]}, [(30,)], [], api, None)
    api.tree = lambda *a, **k: []
    api.rows[30].retired_at = datetime(2026, 12, 7, tzinfo=UTC)
    assert "changed on core" in str(one.expected(*args))
    api.rows[30].retired_at = datetime(2026, 12, 2, tzinfo=UTC)
    # Claim's plain ancestor walk retains retired records, as the old SQL did.
    assert one.expected(*args) is None
    del api.rows[30]
    assert "retired or missing" in str(one.expected(*args))


def test_plan_difference_reasons_distinguish_invalid_tags_from_nearer_roots() -> None:
    api = _plan_api()
    chains = check.plan.ancestors(api, [10, 11, 20, 21, 30])
    why = check._plan_change_reasons
    assert (
        why(
            {10: ["plan:10"], 11: ["plan:10"], 20: ["plan:20"], 21: ["plan:20"]}, chains
        )
        == set()
    )
    for invalid in ("plan:approved", "plan:30", "plan:20", "plan:010"):
        reasons = why({11: [invalid]}, {11: chains[11]})
        assert len(reasons) == 1 and "no ancestor core plan root" in next(iter(reasons))
    assert why({21: ["plan:10"]}, {21: chains[21]}) == {
        "a nearer nested plan root now owns the todo"
    }
    assert why({}, {11: chains[11]}) == {
        "a todo without an old plan tag now belongs by tree position"
    }


def test_plan_list_readers_page_and_preserve_null_key_presence() -> None:
    from unittest.mock import Mock, call

    from precis.todocore import plan

    rows = [
        SimpleNamespace(id=id, data={"gate": None}, state={}) for id in range(1, 1002)
    ]
    api: Any = SimpleNamespace(find=Mock(side_effect=[rows[:1000], rows[1000:]]))
    assert plan.metadata_candidates(api, outside=("done", "won't-do")) == [
        (r.id, {"gate": None}) for r in rows
    ]
    # Only the open set: the caller drops terminal todos anyway.
    without = ["STATUS:done", "STATUS:won't-do"]
    assert api.find.call_args_list == [
        call(types="todo", limit=1000, offset=0, without=without),
        call(types="todo", limit=1000, offset=1000, without=without),
    ]
    api.find.reset_mock(side_effect=True)
    api.find.side_effect = [rows[:1000], rows[1000:]]
    assert plan.live_roots(api) == list(range(1, 1002))
    assert api.find.call_args_list == [
        call(types="todo", limit=1000, offset=0, tags=["plan-root"]),
        call(types="todo", limit=1000, offset=1000, tags=["plan-root"]),
    ]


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


def test_targets_only_core_sees_from_the_target_end_are_expected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Old stored 20 -> 1 and 30 -> 2 (target -> root); root 2 had no row.
    stored = [(20, 1), (30, 2), (1, 10)]
    monkeypatch.setattr(check.diff, "related_edges", lambda conn, ref_ids: stored)
    conn: Any = None
    old: list[Any] = [(1, [10], [], [5])]
    new: list[Any] = [(1, [10, 20], [], [5]), (2, [30], [], None)]
    assert check._related_from_target(conn, old, new) == check.RELATED_FROM_TARGET
    # A link stored root -> target is a real difference.
    stored.append((1, 20))
    assert check._related_from_target(conn, old, new) is None
    stored.pop()
    # So is any other change, such as a build.
    changed: list[Any] = [(1, [10, 20], [], [6]), (2, [30], [], None)]
    assert check._related_from_target(conn, old, changed) is None
    # And a target only old returns.
    assert check._related_from_target(conn, new, old) is None


def test_a_gripe_changed_after_the_copy_by_tag_comment_or_time() -> None:
    from unittest.mock import Mock

    copied = datetime(2026, 12, 6, tzinfo=UTC)
    gripe: Any = SimpleNamespace(
        id=1,
        type="gripe",
        created_at=copied - timedelta(days=9),
        edited_at=None,
        retired_at=None,
    )
    todo: Any = SimpleNamespace(
        id=2,
        type="todo",
        created_at=copied + timedelta(days=1),
        edited_at=None,
        retired_at=None,
    )
    content: Any = Mock()
    content.tags.return_value = [SimpleNamespace(set_at=copied - timedelta(days=1))]
    content.find.return_value = []
    assert not check._gripes_changed(content, [gripe, todo], copied)
    assert not check._gripes_changed(content, [todo], copied)
    content.tags.return_value = [SimpleNamespace(set_at=copied + timedelta(hours=1))]
    assert check._gripes_changed(content, [gripe], copied)
    content.tags.return_value = []
    content.find.return_value = [SimpleNamespace(id=9)]
    assert check._gripes_changed(content, [gripe], copied)
    assert content.find.call_args.kwargs["since"] == copied


def test_score_supersedes_differences_from_the_copy_are_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    conn: Any = None
    inputs = check.Inputs(copied_at=datetime(2026, 12, 6, tzinfo=UTC))
    content: Any = Mock()
    present = {10, 11, 12}
    content.get.side_effect = lambda ids, **kw: [
        SimpleNamespace(id=i, retired_at=None) for i in ids if i in present
    ]

    def run(edges: list[Any], core: list[int], old: float, new: float) -> Any:
        monkeypatch.setattr(check.diff, "supersedes_edges", lambda c, ref_id: edges)
        content.links.return_value = [SimpleNamespace(dst=d) for d in core]
        return check._score_supersedes(
            inputs, {"ref_id": 1}, (old,), (new,), content, conn
        )

    # Old counted nothing; the edge was stored superseded-by from 10 to 1.
    inverse = [("superseded-by", 10, 1, True)]
    assert run(inverse, [10], 16.0, 32.0) == check.SUPERSEDES_INVERSE
    # Old counted two edges to records the copy left out.
    gone = [("supersedes", 1, 98, False), ("supersedes", 1, 99, False)]
    assert run(gone, [], 41.797, 41.797 / 3) == check.SUPERSEDES_OMITTED
    # Two old rows for one pair became one edge.
    twice = [("supersedes", 1, 11, False), ("supersedes", 1, 11, False)]
    assert run(twice, [11], 3.0, 2.0) == check.SUPERSEDES_COLLAPSED
    # A difference beyond the duplicates factor stays unexpected.
    assert run(inverse, [10], 16.0, 33.0) is None
    # So does a core edge the old data does not explain.
    assert run(inverse, [10, 12], 16.0, 48.0) is None


def test_score_cluster_tag_left_on_a_closed_gripe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    conn: Any = None
    inputs = check.Inputs(copied_at=datetime(2026, 12, 6, tzinfo=UTC))
    content: Any = Mock()
    content.get.return_value = [SimpleNamespace(id=1, tags=["STATUS:done"])]
    rows = [(1, "OPEN", "cluster:dark-factory", False)]
    monkeypatch.setattr(check, "_old_tag_rows", lambda c, ids: rows)
    monkeypatch.setattr(check, "_closed_gripes", lambda c, ids: {1})
    call = {"ref_id": 1}
    assert (
        check._score_cluster_left(inputs, call, (3.0,), (1.0,), content, conn)
        == "a cluster tag on a done or wontfix gripe, left on the old tables"
    )
    # Any other ratio is not the factory multiplier.
    assert (
        check._score_cluster_left(inputs, call, (2.0,), (1.0,), content, conn) is None
    )
    # An open gripe keeps its cluster tag on core: unexpected.
    monkeypatch.setattr(check, "_closed_gripes", lambda c, ids: set())
    assert (
        check._score_cluster_left(inputs, call, (3.0,), (1.0,), content, conn) is None
    )


def test_claim_reasons_name_changed_neighbours_new_blockers_and_direction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copied = datetime(2026, 12, 6, tzinfo=UTC)
    inputs = check.Inputs(copied_at=copied)
    chain = [SimpleNamespace(id=2), SimpleNamespace(id=1)]
    edges: dict[str, list[Any]] = {
        "related-to": [SimpleNamespace(src=1, dst=9)],
        "blocked-by": [SimpleNamespace(src=9, dst=5)],
    }
    content: Any = SimpleNamespace(
        links=lambda ids, types: [e for e in edges[types] if e.src in ids]
    )
    monkeypatch.setattr(check.core_claim, "ancestors", lambda c, ids: {2: chain})
    monkeypatch.setattr(
        check.read,
        "records",
        lambda c, ids: {
            id: SimpleNamespace(created_at=copied, edited_at=None, retired_at=None)
            for id in ids
        },
    )
    changed: list[Any] = [None]
    monkeypatch.setattr(check, "_changed_on_core", lambda *a: changed[0])
    old_blocks: list[Any] = [(1, 9, 5, True)]
    monkeypatch.setattr(check.diff, "blocker_edges", lambda conn, ref_ids: old_blocks)
    stored: list[Any] = [(1, 9)]
    monkeypatch.setattr(check.diff, "related_edges", lambda conn, ref_ids: stored)

    conn: Any = None

    def reason(old: Any, new: Any) -> Any:
        return check._claim_reasons(inputs, {"ref_ids": [2]}, old, new, content, conn)

    row = (2, 9, 5, "todo", "open")
    # Retired or re-statused on core after the copy.
    changed[0] = check.GRIPE_CHANGED
    assert reason([row], []) == check.GRIPE_CHANGED
    changed[0] = None
    # Same neighbourhood, nothing changed: unexpected.
    assert reason([row], []) is None
    # A blocker core has and the old tables do not.
    old_blocks.clear()
    assert reason([], [row]) == check.BLOCKER_ADDED
    # Stored as "5 blocks 9" on the old tables: the old reader missed it.
    old_blocks.append((1, 9, 5, False))
    assert reason([], [row]) == check.INVERSE_SPELLED
    old_blocks[:] = [(1, 9, 5, True)]
    # An only-new source whose old link ran from the gripe's end.
    stored[:] = [(9, 1)]
    assert reason([], [row]) == check.RELATED_FROM_TARGET
    # Equal rows need no reason.
    assert reason([row], [row]) is None


def test_first_related_gripe_stored_from_its_own_end_is_expected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check, "_changed_on_core", lambda *a: None)
    monkeypatch.setattr(check.read, "records", lambda c, ids: {})
    stored: list[Any] = [(9, 2)]
    monkeypatch.setattr(check.diff, "related_edges", lambda conn, ref_ids: stored)
    reason = check._tick_read_reasons("tree.first_related_live_gripe")
    content: Any = None
    conn: Any = None

    def why(old: Any, new: Any) -> Any:
        return reason(_inputs(), {"root_id": 2}, old, new, content, conn)

    assert why(None, (9,)) == check.RELATED_FROM_TARGET
    stored.append((2, 9))  # also stored from the root: the old reader saw it
    assert why(None, (9,)) is None
