"""Disposable writer checks: fail-closed guard, rollback scopes and normalization."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis.plans import templates
from precis.todocore import writecheck


class _Connection:
    def __init__(self, setting: str | None = None) -> None:
        self.setting = setting
        self.queries: list[str] = []
        self.transactions: list[dict[str, Any]] = []
        self.rolled_back = 0
        self.closed = False

    def execute(self, query: Any, args: Any = None) -> Any:
        self.queries.append(str(query))
        if query == "SELECT now()":
            return SimpleNamespace(
                fetchone=lambda: (datetime(2026, 12, 1, tzinfo=UTC),)
            )
        return SimpleNamespace(fetchone=lambda: (self.setting,))

    @contextmanager
    def transaction(self, **kwargs: Any) -> Iterator[None]:
        self.transactions.append(kwargs)
        try:
            yield
        finally:
            if kwargs.get("force_rollback"):
                self.rolled_back += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("setting", [None, "", "off", "true", "ON"])
def test_guard_refuses_without_exact_database_opt_in(setting: str | None) -> None:
    connection: Any = _Connection(setting)
    with pytest.raises(RuntimeError, match="disposable database only"):
        writecheck.require_enabled(connection)
    assert connection.queries == ["SELECT current_setting('precis.write_check', true)"]
    assert connection.transactions == []


def test_guard_accepts_only_the_enabled_disposable_database() -> None:
    writecheck.require_enabled(_Connection("on"))  # type: ignore[arg-type]


def _args(*extra: str) -> list[str]:
    return ["--database-url", "postgresql:///disposable", "--report", "r.md", *extra]


def test_argument_defaults_and_case_selection() -> None:
    args = writecheck._arguments(_args())
    assert (args.cases, args.sample, args.timeout, args.report) == (
        list(writecheck.CASES),
        20,
        60,
        Path("r.md"),
    )
    args = writecheck._arguments([writecheck.CASES[0], *_args("--sample", "3")])
    assert args.cases == [writecheck.CASES[0]] and args.sample == 3


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--report", "r.md"],
        _args("--sample", "0"),
        _args("--timeout", "0"),
        ["unknown", *_args()],
    ],
)
def test_arguments_refuse_missing_url_and_invalid_values(args: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        writecheck._arguments(args)
    assert stopped.value.code == 2


def test_help_explains_the_database_guard(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        writecheck._arguments(["--help"])
    assert stopped.value.code == 0
    text = capsys.readouterr().out
    assert "precis.write_check = on" in text and "disposable" in text


def test_list_does_not_connect(capsys: pytest.CaptureFixture[str]) -> None:
    assert writecheck.main(["--list"]) == 0
    assert capsys.readouterr().out.splitlines() == list(writecheck.CASES)


def test_main_refuses_before_sampling_or_running_writers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _Connection()
    monkeypatch.setattr(writecheck.psycopg, "connect", lambda *a, **k: connection)

    def sample(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("must refuse before sampling")

    monkeypatch.setattr(writecheck.diff, "write_sample_gripes", sample)
    assert writecheck.main(_args()) == 1
    assert "precis.write_check must be on" in capsys.readouterr().err
    assert connection.closed and connection.rolled_back


@pytest.mark.parametrize("core", [False, True])
@pytest.mark.parametrize("fails", [False, True])
def test_every_side_uses_force_rollback_on_success_and_failure(
    monkeypatch: pytest.MonkeyPatch, core: bool, fails: bool
) -> None:
    connection: Any = _Connection("on")

    def mint(*args: Any, **kwargs: Any) -> templates.PlanMint:
        if fails:
            raise ValueError("writer refused")
        return templates.PlanMint(10, {"root": 10})

    monkeypatch.setattr(templates, "mint_gripe_fix_direct", mint)
    monkeypatch.setattr(writecheck, "old_mint", lambda *args: {"root": {}})
    monkeypatch.setattr(writecheck, "core_mint", lambda *args: {"root": {}})
    if fails:
        with pytest.raises(ValueError, match="writer refused"):
            writecheck.run_side(
                connection, writecheck.CASES[0], 7, core=core, timeout=1
            )
    else:
        assert writecheck.run_side(
            connection, writecheck.CASES[0], 7, core=core, timeout=1
        ).value == {"root": {}}
    assert connection.transactions == [{"force_rollback": True}]
    assert connection.rolled_back == 1


def test_a_writer_cannot_open_a_second_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg

    connection: Any = _Connection("on")

    def mint(*args: Any, **kwargs: Any) -> templates.PlanMint:
        psycopg.connect("postgresql:///elsewhere")
        raise AssertionError("unreachable")

    monkeypatch.setattr(templates, "mint_gripe_fix_direct", mint)
    with pytest.raises(RuntimeError, match="another connection"):
        writecheck.run_side(connection, writecheck.CASES[0], 7, core=True, timeout=1)
    assert connection.rolled_back == 1


def _node(id: int, **kwargs: Any) -> dict[str, Any]:
    return {
        "id": id,
        "type": "todo",
        "title": "node",
        "parent": None,
        "data": {},
        "state": {},
        "tags": ["STATUS:open"],
        "text": "",
        "comments": [],
        "links": [],
        **kwargs,
    }


def test_core_score_uses_the_old_transactions_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection: Any = _Connection("on")
    old_clock = datetime(2026, 12, 1, tzinfo=UTC)
    seen = []

    def scorer(content: Any, id: int, now: datetime) -> float:
        seen.append(now)
        return 2.0

    def mint(*args: Any, **kwargs: Any) -> templates.PlanMint:
        writecheck.core_score.score(None, 7, datetime(2026, 12, 2, tzinfo=UTC))  # type: ignore[arg-type]
        return templates.PlanMint(10, {"root": 10})

    monkeypatch.setattr(writecheck.core_score, "score", scorer)
    monkeypatch.setattr(templates, "mint_gripe_fix_direct", mint)
    monkeypatch.setattr(writecheck, "core_mint", lambda *args: {"root": {}})
    writecheck.run_side(
        connection, writecheck.CASES[0], 7, core=True, timeout=1, score_at=old_clock
    )
    assert seen == [old_clock]
    assert writecheck.core_score.score is scorer


def test_normalization_matches_ids_tree_links_body_comments_and_state() -> None:
    old = [
        _node(
            10,
            tags=["STATUS:open", "plan:10"],
            data={"dispatch": {"severity": 2}, "filed_by": {"actor": "old"}},
        ),
        _node(
            20,
            parent=10,
            tags=["STATUS:open", "plan:10"],
            text="review td10",
            comments=["todo:10"],
            links=[("blocked-by", 10)],
            data={"generate": {"from": "td10"}, "budget": 10},
        ),
    ]
    core = [
        _node(
            100,
            tags=["STATUS:open", "plan-root"],
            state={"factory.dispatch": {"severity": 2}},
        ),
        _node(
            200,
            parent=100,
            text="review td100",
            comments=["todo:100"],
            links=[("blocked-by", 100)],
            data={"generate": {"from": "td100"}, "budget": 10},
        ),
    ]
    left = writecheck.normalize(old, {"root": 10, "review": 20}, core=False)
    right = writecheck.normalize(core, {"root": 100, "review": 200}, core=True)
    assert left == right
    assert left["review"]["plan"] == "root"
    assert left["review"]["meta"]["budget"] == 10
    assert left["review"]["links"] == [("blocked-by", "root")]


def test_missing_or_misplaced_root_tag_is_not_normalized_away() -> None:
    ids = {"root": 10, "build": 20}
    nodes = [_node(10, tags=["STATUS:open", "plan-root"]), _node(20, parent=10)]
    correct = writecheck.normalize(nodes, ids, core=True)
    assert correct["build"]["plan"] == "root"
    nodes[1]["tags"].append("plan-root")
    wrong = writecheck.normalize(nodes, ids, core=True)
    assert writecheck.differing_fields(correct, wrong) == ["build.plan"]
    nodes[0]["tags"] = ["STATUS:open"]
    assert writecheck.normalize(nodes, ids, core=True)["root"]["plan"] is None
    assert writecheck.normalize([], ids, core=True)["root"] == {"missing": True}


def test_real_review_briefs_normalize_handles_hidden_refs_and_call_ids() -> None:
    old = templates._reviewer_brief(20, preland=True)
    core = templates._reviewer_brief(200, preland=True)
    assert old != core
    assert writecheck._replace(old, {20: "build"}) == writecheck._replace(
        core, {200: "build"}
    )


def _snapshot(value: dict[str, Any]) -> writecheck.Snapshot:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    return writecheck.Snapshot(value, now)


def test_comparison_counts_both_sides_and_report_does_not_copy_source_prose() -> None:
    calls = []

    def run(gripe: int, core: bool) -> writecheck.Snapshot:
        calls.append((gripe, core))
        if gripe == 3 and not core:
            raise ValueError("private source prose")
        title = "private source prose" if gripe == 2 and core else "node"
        return _snapshot({"root": {"title": title}})

    outcome = writecheck.compare("fake", [1, 2, 3], run)
    assert (outcome.calls, outcome.equal, outcome.unexpected, outcome.errors) == (
        3,
        1,
        1,
        1,
    )
    assert calls[-2:] == [(3, False), (3, True)]
    text = writecheck.report([outcome], seed=2, sample=3)
    assert "| `fake` | 3 | 1 | 0 | 1 | 1 |" in text
    assert "sample 2: root.title" in text and "sample 3: old: ValueError" in text
    assert "private source prose" not in text
    assert all(reason in text for reason in writecheck.EXPECTED)
    assert not outcome.clean


def test_score_precision_and_empty_samples_are_reported() -> None:
    outcome = writecheck.compare(
        "fake",
        [1],
        lambda gripe, core: _snapshot({"root": {"meta": 2.0 + (1e-12 if core else 0)}}),
    )
    assert outcome.clean and outcome.equal == 1
    empty = writecheck.compare("fake", [], lambda gripe, core: _snapshot({}))
    assert not empty.clean and empty.errors == 1


def test_tick_mutations_compare_state_split_tags_and_new_comments() -> None:
    old_before = writecheck.normalize(
        [_node(10, tags=["STATUS:open", "write-check:removed"], comments=["old"])],
        {"todo": 10},
        core=False,
    )
    old_after = writecheck.normalize(
        [
            _node(
                10,
                tags=["STATUS:open", "write-check:added"],
                comments=["old", "dispatch: write-check append"],
                data={
                    "write_check": {"value": True},
                    "dispatch": {"write_check": True},
                },
            )
        ],
        {"todo": 10},
        core=False,
    )
    core_before = writecheck.normalize(
        [
            _node(
                100,
                tags=["STATUS:open", "write-check:removed"],
                comments=["different copied history"],
                state={"core.updated_at": "2026-12-01T00:00:00Z"},
            )
        ],
        {"todo": 100},
        core=True,
    )
    core_after = writecheck.normalize(
        [
            _node(
                100,
                tags=["STATUS:open", "write-check:added"],
                comments=["different copied history", "dispatch: write-check append"],
                data={"write_check": {"value": True}},
                state={
                    "core.updated_at": "2026-12-01T00:00:00Z",
                    "factory.dispatch": {"write_check": True},
                },
            )
        ],
        {"todo": 100},
        core=True,
    )
    delta = writecheck.tick_delta(old_before, old_after)
    assert delta == writecheck.tick_delta(core_before, core_after)
    assert delta["todo"]["added_tags"] == ["write-check:added"]
    assert delta["todo"]["removed_tags"] == ["write-check:removed"]
    assert delta["todo"]["comments"] == ["dispatch: write-check append"]
    core_after["todo"]["meta"]["dispatch"] = {"write_check": False}
    assert writecheck.differing_fields(
        delta, writecheck.tick_delta(core_before, core_after)
    ) == ["todo.meta"]


def test_tick_completion_normalization_keeps_event_payload_and_status() -> None:
    before = writecheck.normalize([_node(10)], {"todo": 10}, core=False)
    after = writecheck.normalize(
        [_node(10, tags=["STATUS:done"])], {"todo": 10}, core=False
    )
    delta = writecheck.tick_delta(before, after)
    delta["todo"]["events"] = [("status:done", {"subtree_settled": True})]
    assert delta["todo"]["added_tags"] == ["STATUS:done"]
    assert delta["todo"]["removed_tags"] == ["STATUS:open"]
    wrong = {"todo": {**delta["todo"], "events": [("status:done", None)]}}
    assert writecheck.differing_fields(delta, wrong) == ["todo.events"]


def test_slice_outcome_normalizes_attempt_storage_but_checks_the_increment() -> None:
    def snapshot(
        *, core: bool, attempt: int, status: str, pending: bool
    ) -> dict[str, Any]:
        return writecheck.normalize(
            [
                _node(
                    10,
                    tags=[
                        f"STATUS:{status}",
                        *([] if core else [f"attempt:{attempt}"]),
                    ],
                    state={writecheck.read.ATTEMPT_KEY: attempt} if core else {},
                    data={"pending_land": {"head": "a" * 40}}
                    if pending
                    else ({} if core else {"pending_land": None}),
                    comments=[] if pending else ["handoff: outcome"],
                )
            ],
            {"todo": 10},
            core=core,
        )

    old = writecheck.slice_delta(
        snapshot(core=False, attempt=2, status="doing", pending=True),
        snapshot(core=False, attempt=3, status="open", pending=False),
    )
    core_before = snapshot(core=True, attempt=2, status="doing", pending=True)
    core_after = snapshot(core=True, attempt=3, status="open", pending=False)
    assert old == writecheck.slice_delta(core_before, core_after)
    assert old["todo"]["attempt"] == (2, 3)
    assert old["todo"]["removed_meta"] == ["pending_land"]
    core_after["todo"]["state"][writecheck.read.ATTEMPT_KEY] = 4
    assert writecheck.differing_fields(
        old, writecheck.slice_delta(core_before, core_after)
    ) == ["todo.attempt"]


def test_slice_resolution_compares_gripe_status_and_new_comment() -> None:
    before = writecheck.normalize(
        [_node(10), _node(20, type="gripe")], {"todo": 10, "gripe": 20}, core=False
    )
    after = writecheck.normalize(
        [
            _node(10, tags=["STATUS:done"], comments=["landed: aaaaaaaaa — repair"]),
            _node(
                20,
                type="gripe",
                tags=["STATUS:verify"],
                comments=["resolved: aaaaaaaaa — repair"],
            ),
        ],
        {"todo": 10, "gripe": 20},
        core=False,
    )
    value = writecheck.slice_delta(before, after)
    assert value["todo"]["added_tags"] == ["STATUS:done"]
    assert value["gripe"]["added_tags"] == ["STATUS:verify"]
    assert value["gripe"]["comments"] == ["resolved: aaaaaaaaa — repair"]
    wrong = {**value, "gripe": {**value["gripe"], "added_tags": ["STATUS:done"]}}
    assert writecheck.differing_fields(value, wrong) == ["gripe.added_tags"]


def test_slice_sampling_is_open_live_and_follows_fix_edges() -> None:
    from precis.todorows import diff

    calls: list[tuple[str, Any]] = []

    class Capture:
        def execute(self, query: str, args: Any) -> Any:
            calls.append((query, args))
            return SimpleNamespace(fetchall=lambda: [])

    connection: Any = Capture()
    assert diff.write_sample_slice_todos(connection, limit=3, seed=7) == []
    assert "r.retired_at IS NULL" in calls[-1][0]
    assert "t.value = 'open'" in calls[-1][0]
    assert calls[-1][1] == (7, 3)
    assert (
        diff.write_sample_gripe_fixes(
            connection,
            limit=4,
            seed=8,
            gripe_settled=["done", "verify"],
            todo_terminal=["done"],
        )
        == []
    )
    query, args = calls[-1]
    assert "l.relation = 'fixes'" in query and "g.kind = 'gripe'" in query
    assert "g.retired_at IS NULL AND t.retired_at IS NULL" in query
    assert "gs.value <> ALL(%s) AND ts.value <> ALL(%s)" in query
    assert args == (["done", "verify"], ["done"], 8, 4)


def test_gripe_fix_sampling_keeps_pairs_whose_gripe_status_core_shares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [(1, 10, "open"), (2, 20, "fixing"), (3, 30, "open"), (4, 40, "open")]
    seen: dict[str, Any] = {}

    def sample(connection: Any, **kwargs: Any) -> list[Any]:
        seen.update(kwargs)
        return rows

    monkeypatch.setattr(writecheck.diff, "write_sample_gripe_fixes", sample)
    core = {
        1: SimpleNamespace(status="open"),
        2: SimpleNamespace(status="wontfix"),  # retired on core since the copy
        3: SimpleNamespace(status="open"),
    }
    monkeypatch.setattr(writecheck.read, "records", lambda content, ids: core)
    monkeypatch.setattr(writecheck.core_status, "status", lambda row: row.status)
    monkeypatch.setattr(writecheck, "Content", lambda conn, actor: None)
    connection: Any = None
    assert writecheck._unchanged_gripe_fixes(connection, 1, 5) == [(1, 10, "open")]
    assert writecheck._unchanged_gripe_fixes(connection, 5, 5) == [
        (1, 10, "open"),
        (3, 30, "open"),
    ]
    assert seen["limit"] == 20 and "verify" in seen["gripe_settled"]


@pytest.mark.parametrize("core", [False, True])
@pytest.mark.parametrize("case", ["run_slice.outcome", "land_slice.resolution"])
def test_slice_write_cases_call_the_actual_outcome_and_resolution_helpers(
    monkeypatch: pytest.MonkeyPatch, core: bool, case: str
) -> None:
    from precis.plans.templates import BUILD_FLOOR_KEY, BUILD_REF_KEY, PENDING_LAND_KEY
    from precis.workers.job_types import land_slice, run_slice

    connection: Any = _Connection("on")
    calls: list[tuple[Any, ...]] = []

    monkeypatch.setattr(
        run_slice,
        "_stamp_todo",
        lambda store, todo, fields: calls.append(("stamp", todo, fields)),
    )
    monkeypatch.setattr(
        run_slice,
        "release_todo",
        lambda store, todo, lane: calls.append(("release", todo, lane)),
    )
    monkeypatch.setattr(
        run_slice,
        "_append_comment",
        lambda store, todo, text: calls.append(("comment", todo, text)),
    )
    monkeypatch.setattr(
        land_slice,
        "_record_land",
        lambda store, todo, sha, subject: calls.append(("land", todo, sha, subject)),
    )
    monkeypatch.setattr(
        land_slice,
        "_resolve_gripe",
        lambda store, gripe, sha, detail, **kwargs: calls.append(
            ("resolve", gripe, sha, kwargs)
        ),
    )
    monkeypatch.setattr(writecheck, "core_mint", lambda *args: {})
    monkeypatch.setattr(writecheck, "old_mint", lambda *args: {})

    writecheck.run_side(
        connection,
        case,
        20 if case == "land_slice.resolution" else 10,
        fix_todo=10 if case == "land_slice.resolution" else None,
        core=core,
        timeout=1,
    )
    assert calls[0] == ("stamp", 10, {PENDING_LAND_KEY: {"head": "a" * 40}})
    if case == "run_slice.outcome":
        assert calls[1][2][BUILD_REF_KEY] == {"head": "a" * 40, "status": "failed"}
        assert calls[2:] == [
            ("release", 10, None),
            ("comment", 10, "handoff: write-check outcome"),
        ]
    else:
        assert calls[1] == ("stamp", 10, {BUILD_FLOOR_KEY: 1})
        assert calls[2][0:3] == ("land", 10, "a" * 40)
        assert calls[3] == ("resolve", 20, "a" * 40, {"status": "verify"})
    assert connection.transactions == [{"force_rollback": True}]


def test_ask_normalization_checks_parent_membership_body_and_blocker() -> None:
    old = writecheck.normalize(
        [
            _node(10, tags=["plan:10", "STATUS:open"], links=[("blocked-by", 20)]),
            _node(
                20,
                parent=10,
                tags=["plan:10", "STATUS:open", "ask-user", "showstopper"],
                text="Choose a ruling for td10.",
                data={"ask": {"blocks": "td10"}},
            ),
        ],
        {"todo": 10, "ask": 20},
        core=False,
    )
    core = writecheck.normalize(
        [
            _node(100, tags=["plan-root", "STATUS:open"], links=[("blocked-by", 200)]),
            _node(
                200,
                parent=100,
                tags=["STATUS:open", "ask-user", "showstopper"],
                text="Choose a ruling for td100.",
                data={"ask": {"blocks": "td100"}},
            ),
        ],
        {"todo": 100, "ask": 200},
        core=True,
    )
    assert old["ask"] == core["ask"]
    assert old["ask"]["parent"] == old["ask"]["plan"] == "todo"
    assert old["todo"]["links"] == core["todo"]["links"] == [("blocked-by", "ask")]
    core["ask"]["parent"] = None
    assert writecheck.differing_fields(old, core) == ["ask.parent"]


def test_open_todo_sampling_and_event_readbacks_stay_in_diff() -> None:
    from precis.todorows import diff

    class Capture:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def execute(self, query: str, args: Any) -> Any:
            self.calls.append((query, args))
            return SimpleNamespace(fetchall=lambda: [])

    connection: Any = Capture()
    assert diff.write_sample_todos(connection, limit=4, seed=7) == []
    query, args = connection.calls[-1]
    assert "'done', 'won''t-do', 'auto-timeout'" in query
    assert "depth <= 10" in query and "ORDER BY w.origin, w.depth DESC" in query
    assert args == (False, 7, 4)
    diff.write_sample_todos(connection, limit=2, seed=3, roots_only=True)
    assert connection.calls[-1][1] == (True, 3, 2)
    diff.written_events(connection, ref_ids=[10], core=False)
    assert "FROM ref_events" in connection.calls[-1][0]
    diff.written_events(connection, ref_ids=[10], core=True)
    assert "FROM core.event" in connection.calls[-1][0]


@pytest.mark.parametrize("core", [False, True])
@pytest.mark.parametrize("has_real_job", [False, True])
def test_tick_ask_loads_the_sampled_root_and_uses_its_synthetic_newest_run(
    monkeypatch: pytest.MonkeyPatch, core: bool, has_real_job: bool
) -> None:
    from precis.workers.job_types import plan_dispatch as tick

    connection: Any = _Connection("on")
    root = tick._Node(
        id=10,
        kind="todo",
        parent_id=None,
        title="root",
        meta={},
        status="open",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        prio=None,
        depth=0,
        root=10,
        children=[20] if has_real_job else [],
    )
    real_job = tick._Node(
        id=20,
        kind="job",
        parent_id=10,
        title="existing run",
        meta={},
        status="failed",
        # Also later than the fake transaction clock: max must cover both.
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
        prio=None,
        depth=1,
        root=10,
    )
    plan = tick._Plan(
        roots=[10],
        nodes={10: root, **({20: real_job} if has_real_job else {})},
        blockers={},
    )
    loads = []

    def load(store: Any, roots: list[int]) -> tick._Plan:
        loads.append((writecheck.read.on_core("todo"), roots))
        return plan

    def mint(store: Any, loaded: tick._Plan, node: tick._Node, *args: Any) -> int:
        assert loaded is plan and node is root
        newest = loaded.jobs(node)[-1]
        assert newest.id == -1
        assert newest.created_at > (
            real_job.created_at if has_real_job else datetime(2026, 12, 1, tzinfo=UTC)
        )
        assert newest.meta == {} and newest.status == "failed"
        return 30

    def snapshot(*args: Any) -> dict[str, Any]:
        return {"todo": {"links": [("blocked-by", "ask")]}, "ask": {"parent": "todo"}}

    monkeypatch.setattr(tick, "_load", load)
    monkeypatch.setattr(tick, "_mint_ask", mint)
    monkeypatch.setattr(writecheck, "old_mint", snapshot)
    monkeypatch.setattr(writecheck, "core_mint", snapshot)
    value = writecheck.run_side(
        connection,
        "plan_dispatch._mint_ask",
        10,
        core=core,
        timeout=1,
        todo_root=10,
    ).value
    assert loads == [(core, [10])]
    assert value == {
        "ask": {"parent": "todo", "blocking_links": [("todo", "blocked-by", "ask")]}
    }
    assert connection.transactions == [{"force_rollback": True}]
