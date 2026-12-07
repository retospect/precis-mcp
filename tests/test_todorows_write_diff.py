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
