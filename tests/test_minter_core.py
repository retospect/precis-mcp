"""The minter pass with todos on core and jobs on job.run.

On a copied database the minter dispatches one class of parent, the zero-LLM
one: a todo whose ``executor`` is a compute lane that bills no model call
(``job_inproc``, ``ssh_node``, ``devin_api``) with an explicit ``job_type``
and no ``llm_tier``. Those are the recurring watches' ticks (``graph_garden``,
``gripe_validate``, ``ci_watch``, ``autocatpath_aggregate``, the
``plan_dispatch`` tick itself), which nothing else on core turns into jobs.
Every other class is reported refused by name and left untouched.

Each test seeds records and commits them, then renames the old content tables
away inside the open transaction and poisons the old Store doors, so any old
table or Store access fails the test. The rename is never committed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from psycopg import Connection

from precis import jobapi, jobrun
from precis.jobrows.live import planning as jobrow_live
from precis.store import Store
from precis.testing import db as test_db
from precis.testing import jobrun as job_fixtures
from precis.testing.content import ACTOR, copied_ledger, register_type, registry_rows
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.todocore import read, write
from precis.workers.dispatch import run_dispatch_pass
from precis.workers.runner import BatchResult

pytestmark = pytest.mark.db

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")

GARDEN = {"executor": "job_inproc", "job_type": "graph_garden"}


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "atomic",
        "tx",
        "get_ref",
        "tags_for",
        "insert_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "remove_link",
        "append_event",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    # The old candidate read and the old parent lock (FOR UPDATE on refs,
    # gr8888066): a copied database never reaches either.
    for name in ("dispatch_candidate_parents", "lock_dispatch_parent"):
        monkeypatch.setattr(
            jobrow_live, name, Mock(side_effect=AssertionError(f"old minter {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunks")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunks")),
        ),
    )


class Core:
    """Core content and job.run on the test clone, with the old doors shut."""

    def __init__(self, store: Store, connection: Connection[Any]) -> None:
        self.store = store
        self.connection = connection
        self.current = connection
        self.content = Content(connection, actor=ACTOR)

    def todo(
        self,
        title: str,
        *,
        data: dict[str, Any] | None = None,
        tags: tuple[str, ...] = ("STATUS:open",),
        parent: int | None = None,
    ) -> int:
        return self.content.put(
            "todo", title=title, data=data, tags=list(tags), parent=parent
        ).id

    def freeze(self) -> None:
        """Commit the seeded records, then complete the copy ledger and rename
        the old tables away (neither is ever committed)."""
        self.connection.commit()
        self.connection.execute("SET LOCAL lock_timeout = '5s'")
        copied_ledger(self.connection, complete=True)
        for table in OLD_TABLES:
            self.connection.execute(
                f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test"
            )

    def run(self, *, limit: int = 50) -> BatchResult:
        return run_dispatch_pass(self.store, limit=limit)

    def runs(self, parent: int | None = None) -> list[jobapi.Run]:
        where = jobapi.Where() if parent is None else jobapi.Where(parent=parent)
        return jobrun.runs(self.connection, where, order="oldest", limit=100)

    def row(self, id: int) -> Record:
        found = read.one(self.content, id)
        assert found is not None
        return found


@pytest.fixture
def core(
    store: Store,
    job_store_connection: Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Core]:
    connection = job_store_connection
    if "todo" not in registry_rows(connection):
        register_type(connection, type="todo", code="td")
    for actor in ("minter", write.EVENT_ACTOR, jobapi.WORKER_ACTOR):
        job_fixtures.seed_actor(connection, actor)
    connection.commit()
    env = Core(store, connection)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(env.current))
    _forbid_old(store, monkeypatch)
    yield env


def _second_connection() -> Connection[Any]:
    conn = psycopg.connect(test_db._active_dsn(), connect_timeout=5)
    conn.execute("SET lock_timeout = '2s'")
    return conn


def _refused(result: BatchResult) -> dict[str, list[int]]:
    refused = result.extra.get("refused")
    assert isinstance(refused, dict)
    return refused


def test_the_tick_gets_one_run_across_two_passes_and_two_connections(
    core: Core,
) -> None:
    tick = core.todo("graph_garden tick", data=dict(GARDEN))
    core.freeze()

    first = core.run()
    assert (first.claimed, first.ok, first.failed) == (1, 1, 0)

    # A second worker on its own connection: the tick's row lock is held by
    # the first transaction, which has not committed, so it walks past.
    other = _second_connection()
    try:
        core.current = other
        second = core.run()
    finally:
        core.current = core.connection
        other.rollback()
        other.close()
    assert (second.claimed, second.ok, second.failed) == (0, 0, 0)

    # The first worker again, now seeing its own queued run.
    third = core.run()
    assert (third.claimed, third.ok, third.failed) == (0, 0, 0)

    runs = core.runs()
    assert [(r.parent, r.job_type, r.executor, r.state) for r in runs] == [
        (tick, "graph_garden", "job_inproc", "queued")
    ]
    assert runs[0].origin == "recurring"
    row = core.row(tick)
    assert read.value(row, "auto_check") == {"type": "child_job_succeeded"}
    assert read.integer(row, "tick_count") == 1
    minted = [c for c in core.content.history(tick) if c.event == "job-minted"]
    assert [(c.actor, c.payload) for c in minted] == [
        (
            "minter",
            {
                "job_id": runs[0].id,
                "job_type": "graph_garden",
                "executor": "job_inproc",
            },
        )
    ]


def test_every_other_class_is_refused_by_name_and_left_alone(core: Core) -> None:
    planner = core.todo("planner", data={"llm_tier": "opus"})
    fix = core.todo("fix", data={"executor": "claude_inproc", "job_type": "fix_gripe"})
    agent = core.todo(
        "brief", data={"executor": "claude_inproc", "job_type": "briefing"}
    )
    runner = core.todo("runner", tags=("STATUS:open", "executor:sandbox"))
    docker = core.todo(
        "sandbox", data={"executor": "claude_docker", "job_type": "sandbox_run"}
    )
    watch = core.todo("watch", data={**GARDEN, "schedule": {"every": "1d"}})
    core.freeze()
    before = {id: core.row(id) for id in (planner, fix, agent, runner, docker, watch)}

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert _refused(result) == {
        "planner": [planner],
        "fix_gripe": [fix],
        "lane:claude_inproc": [agent],
        "executor-tag": [runner],
        "lane:claude_docker": [docker],
    }
    assert core.runs() == []
    for id, row in before.items():
        after = core.row(id)
        assert (after.tags, after.data, after.state) == (row.tags, row.data, row.state)


def test_halt_recovery_is_named_as_not_run(core: Core) -> None:
    core.freeze()
    result = core.run()
    assert "halt_recovery" in result.extra
    assert "core" in str(result.extra["halt_recovery"])


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(lambda c, id: c.content.tag(id, add=["halt"]), id="halt"),
        pytest.param(
            lambda c, id: c.content.tag(id, add=["halt:tick-cap"]), id="halt-prefix"
        ),
        pytest.param(
            lambda c, id: c.content.tag(id, add=["waiting-for:spec"]), id="waiting"
        ),
        pytest.param(lambda c, id: c.content.tag(id, add=["ask-user"]), id="ask"),
        pytest.param(
            lambda c, id: c.content.tag(id, add=["child-failed"]), id="child-failed"
        ),
        pytest.param(
            lambda c, id: c.content.tag(id, add=["hold:no-dispatch"]), id="hold"
        ),
        pytest.param(lambda c, id: c.content.tag(id, add=["STATUS:done"]), id="done"),
        pytest.param(
            lambda c, id: c.content.tag(id, add=["STATUS:paused"]), id="paused"
        ),
        pytest.param(lambda c, id: c.todo("child", parent=id), id="live-child-todo"),
        pytest.param(
            lambda c, id: jobrun.put(
                c.connection, "graph_garden", "job_inproc", ACTOR, parent=id
            ),
            id="queued-child-run",
        ),
        pytest.param(
            lambda c, id: _finished_child(c, id, "succeeded"), id="succeeded-run"
        ),
        pytest.param(
            lambda c, id: _finished_child(c, id, "timed-out"), id="timed-out-run"
        ),
    ],
)
def test_a_held_or_busy_tick_is_not_a_candidate(
    core: Core, setup: Callable[[Core, int], Any]
) -> None:
    tick = core.todo("tick", data=dict(GARDEN))
    setup(core, tick)
    seeded = [r.id for r in core.runs()]
    core.freeze()

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert [r.id for r in core.runs()] == seeded


def _finished_child(core: Core, parent: int, state: str) -> None:
    number, _ = jobrun.put(
        core.connection, "graph_garden", "job_inproc", ACTOR, parent=parent
    )
    assert jobrun.close(core.connection, number, state)


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_a_failed_or_cancelled_child_run_does_not_block(core: Core, state: str) -> None:
    tick = core.todo(
        "tick", data={"executor": "ssh_node", "job_type": "autocatpath_aggregate"}
    )
    _finished_child(core, tick, state)
    core.freeze()

    result = core.run()

    assert result.ok == 1
    assert [r.state for r in core.runs(tick)].count("queued") == 1


def test_a_tick_under_a_retired_ancestor_is_skipped(core: Core) -> None:
    root = core.todo("watch root")
    mid = core.todo("project", parent=root)
    tick = core.todo("tick", data=dict(GARDEN), parent=mid)
    core.content.retire(root)
    core.freeze()

    result = core.run()

    assert (result.claimed, result.ok) == (0, 0)
    assert core.runs(tick) == []


def test_a_pending_run_of_the_type_settles_the_tick_without_a_mint(
    core: Core,
) -> None:
    jobrun.put(core.connection, "graph_garden", "job_inproc", ACTOR)
    tick = core.todo("tick", data=dict(GARDEN))
    core.freeze()

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (1, 0, 0)
    assert core.runs(tick) == []
    row = core.row(tick)
    assert "STATUS:done" in row.tags
    assert read.text(row, "skipped") == "previous pending"
    skipped = [c for c in core.content.history(tick) if c.event == "dispatch-skipped"]
    assert [(c.actor, c.payload) for c in skipped] == [
        ("minter", {"reason": "previous pending", "job_type": "graph_garden"})
    ]


@pytest.mark.parametrize(
    ("data", "why"),
    [
        ({"executor": "job_inproc", "job_type": "no_such_type"}, "unknown"),
        ({"executor": "job_inproc"}, "missing"),
        ({"executor": "ssh_node", "job_type": "graph_garden"}, "incompatible"),
    ],
)
def test_a_misconfigured_tick_halts_itself(
    core: Core, data: dict[str, Any], why: str
) -> None:
    tick = core.todo("tick", data=data)
    core.freeze()

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (1, 0, 1)
    assert "halt:bad-dispatch" in core.row(tick).tags
    assert core.runs() == []
    # Halted: the next pass leaves it alone.
    again = core.run()
    assert (again.claimed, again.failed) == (0, 0)


def test_a_tick_at_the_tick_cap_halts(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_MAX_TICKS", "3")
    tick = core.todo("tick", data=dict(GARDEN))
    write.stamp(core.content, tick, {"tick_count": 3})
    core.freeze()

    result = core.run()

    assert result.ok == 0
    assert "halt:tick-cap" in core.row(tick).tags
    assert core.runs() == []


def test_a_suspended_type_is_not_minted_and_not_halted(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "graph_garden")
    tick = core.todo("tick", data=dict(GARDEN))
    core.freeze()

    result = core.run()

    assert (result.ok, result.failed) == (0, 0)
    assert core.runs() == []
    assert core.row(tick).tags == ["STATUS:open"]


def test_core_todos_without_job_run_refuse_at_the_top(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN")
    core.todo("tick", data=dict(GARDEN))
    core.freeze()

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert "PRECIS_JOB_RUN" in str(result.extra.get("stood_down"))


def test_old_todos_with_job_run_refuse_at_the_top(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old candidate SQL finds child jobs in ``refs``; with runs elsewhere
    it would mint again every pass."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    _forbid_old(store, monkeypatch)

    result = run_dispatch_pass(store)

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert "job.run" in str(result.extra.get("stood_down"))


@pytest.mark.parametrize(
    ("meta", "names", "expected"),
    [
        ({}, [], (None, False)),
        (GARDEN, [], ("zero-llm", False)),
        (GARDEN, ["child-failed:41"], ("zero-llm", True)),
        (GARDEN, ["child-failed"], ("zero-llm", True)),
        ({**GARDEN, "llm_tier": "haiku"}, [], ("planner", False)),
        (
            {"executor": "claude_inproc", "job_type": "plan_tick"},
            [],
            ("planner", False),
        ),
        (
            {"executor": "claude_inproc", "job_type": "fix_gripe"},
            [],
            ("fix_gripe", False),
        ),
        ({"executor": "claude_inproc"}, ["ask-user:x"], ("lane:claude_inproc", True)),
        ({}, ["executor:sandbox"], ("executor-tag", False)),
        (GARDEN, ["claimed-by:someone"], ("zero-llm", False)),
    ],
)
def test_the_class_and_hold_rule_reads_old_values_and_core_names_alike(
    meta: dict[str, Any], names: list[str], expected: tuple[Any, bool]
) -> None:
    """The rule ``todocore.check``'s ``minter.class_and_hold`` applies to both sides."""
    from precis.todocore import minter
    from precis.workers.executors import ZERO_LLM_EXECUTORS

    got = (
        minter.class_of(meta, names, ZERO_LLM_EXECUTORS),
        minter.held_by(names),
    )
    assert got == expected


# ── review 1 (FIX) reproductions ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kinds", "job_run"),
    [("", ""), ("memory,todo,gripe", ""), ("", "1")],
    ids=["both-off", "jobs-off", "todos-off"],
)
def test_a_copied_database_without_both_switches_stands_down_first(
    core: Core, monkeypatch: pytest.MonkeyPatch, kinds: str, job_run: str
) -> None:
    """Finding 1: with the ledger complete and the switches off the old path
    reached halt recovery and the FOR UPDATE on frozen refs."""
    core.todo("tick", data=dict(GARDEN))
    core.freeze()
    monkeypatch.setenv("PRECIS_CORE_KINDS", kinds)
    monkeypatch.setenv("PRECIS_JOB_RUN", job_run)

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert result.extra.get("stood_down")
    assert core.runs() == []


def test_an_unreadable_ledger_stands_down_and_leaves_the_transaction_usable(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.port.runner import Runner

    tick = core.todo("tick", data=dict(GARDEN))
    core.freeze()

    def slow(self: Any, conn: Any) -> bool:
        conn.execute("SELECT pg_sleep(1)")
        return True

    monkeypatch.setattr(Runner, "copied", slow)
    core.connection.execute("SET LOCAL statement_timeout = '50ms'")
    try:
        result = core.run()
    finally:
        core.connection.execute("SET LOCAL statement_timeout = 0")

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert "unreadable" in str(result.extra.get("stood_down"))
    assert core.row(tick).tags == ["STATUS:open"]
    assert core.runs() == []


def test_a_zero_budget_grant_halts_at_zero_spend(core: Core) -> None:
    """Finding 3: the old guard's ``>=`` halts ``budget_usd=0`` before any spend."""
    tick = core.todo("tick", data={**GARDEN, "budget_usd": 0})
    core.freeze()

    result = core.run()

    assert result.ok == 0
    assert "halt:cost-cap" in core.row(tick).tags
    assert core.runs() == []


def test_a_tree_over_its_budget_halts_the_tick(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: siblings' spend counts against the tree, retired ones too."""
    monkeypatch.setenv("PRECIS_MAX_TREE_USD", "1.0")
    root = core.todo("watch root")
    spent = core.todo("an earlier tick", parent=root)
    tick = core.todo("tick", data=dict(GARDEN), parent=root)
    core.content.retire(spent)
    core.connection.execute(
        "INSERT INTO llm_call_log (ts, source, transport, model, cost_usd, ref_id) "
        "VALUES (now(), 'plan_tick', 'claude_agent', 'claude-opus-5-5', 1.5, %s)",
        (spent,),
    )
    core.freeze()

    result = core.run()

    assert result.ok == 0
    assert "halt:tree-cost-cap" in core.row(tick).tags
    assert core.runs() == []


def test_two_workers_on_two_ticks_of_one_coalesced_type_mint_once(
    core: Core,
) -> None:
    """Finding 4: each worker held a different tick, saw no committed run and
    minted; the per-type lock makes the pending check and the mint one step."""
    first = core.todo("first tick", data=dict(GARDEN))
    second = core.todo("second tick", data=dict(GARDEN))
    core.freeze()

    assert core.run(limit=1).ok == 1  # the first tick, not committed

    other = _second_connection()
    try:
        core.current = other
        raced = core.run()
    finally:
        core.current = core.connection
        other.rollback()
        other.close()
    assert (raced.claimed, raced.ok, raced.failed) == (0, 0, 0)

    settled = core.run()
    assert (settled.claimed, settled.ok, settled.failed) == (1, 0, 0)
    live = [r for r in core.runs() if r.state in jobapi.LIVE]
    assert [(r.parent, r.job_type) for r in live] == [(first, "graph_garden")]
    row = core.row(second)
    assert "STATUS:done" in row.tags
    assert read.text(row, "skipped") == "previous pending"


@pytest.mark.parametrize("params", ["broken", 3, ["a"]])
def test_malformed_params_halt_instead_of_minting_defaults(
    core: Core, params: Any
) -> None:
    """Finding 5: a present, non-object ``params`` was minted as ``{}``."""
    tick = core.todo("tick", data={**GARDEN, "params": params})
    core.freeze()

    result = core.run()

    assert (result.claimed, result.ok, result.failed) == (1, 0, 1)
    assert "halt:bad-dispatch" in core.row(tick).tags
    assert core.runs() == []


def test_null_params_mint_with_none(core: Core) -> None:
    tick = core.todo("tick", data={**GARDEN, "params": None})
    core.freeze()

    assert core.run().ok == 1
    assert [r.params for r in core.runs(tick)] == [{}]


def test_a_busy_or_claimed_planner_is_not_counted_as_refused(core: Core) -> None:
    """Finding 6: refusals were counted before the common gates."""
    from datetime import UTC, datetime, timedelta

    busy = core.todo("busy planner", data={"llm_tier": "opus"})
    jobrun.put(core.connection, "plan_tick", "claude_inproc", ACTOR, parent=busy)
    claimed = core.todo("claimed planner", data={"llm_tier": "opus"})
    core.content.tag(
        claimed,
        add=["claimed-by:someone"],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    idle = core.todo("idle planner", data={"llm_tier": "opus"})
    core.freeze()

    result = core.run()

    assert _refused(result) == {"planner": [idle]}
    assert result.extra["refused_n"] == {"planner": 1}
