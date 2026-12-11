"""The tick's gate and release helpers respect the core content boundary."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from precis import jobapi, settings
from precis.plans import gates, release
from precis.workers.job_types import plan_dispatch as tick
from tests.test_todocore_tick_writes import _node, tick_core

__all__ = ["tick_core"]


@pytest.fixture
def release_core(tick_core: Any) -> Any:
    env = tick_core

    def tree(ids: list[int], **kwargs: Any) -> list[Any]:
        assert not kwargs.get("down")
        hops: dict[int, Any] = {}
        for id in ids:
            depth = 0
            while id in env.rows and id not in hops:
                hops[id] = SimpleNamespace(id=id, depth=depth)
                id = env.rows[id].parent
                depth += 1
        return list(hops.values())

    env.core.tree.side_effect = tree
    env.store.has_tag = Mock(side_effect=AssertionError("old tag read"))
    return env


@pytest.mark.parametrize("status", ["done", "open"])
def test_answer_gate_reads_core_status_and_latest_comment(
    release_core: Any, status: str
) -> None:
    env = release_core
    todo = env.core.put("todo", title="ask", tags=[f"STATUS:{status}"])
    answer = env.core.put("todo_comment", under=todo.id, text=" answer: proceed")
    verdict = gates.evaluate(env.store, {"kind": "answer"}, todo_id=todo.id)
    assert verdict.open
    env.core.put("todo_comment", under=todo.id, text="A later question.")
    verdict = gates.evaluate(env.store, {"kind": "answer"}, todo_id=todo.id)
    assert verdict.open == (status == "done")
    answer.retired_at = env.now
    verdict = gates.evaluate(env.store, {"kind": "answer"}, todo_id=todo.id)
    assert verdict.open == (status == "done")


def test_answer_gate_missing_or_retired_todo_is_closed(release_core: Any) -> None:
    env = release_core
    todo = env.core.put("todo", title="ask", tags=["STATUS:done"])
    todo.retired_at = env.now
    for id in (todo.id, todo.id + 1):
        verdict = gates.evaluate(env.store, {"kind": "answer"}, todo_id=id)
        assert not verdict.open and "not found" in verdict.why


def test_gate_board_read_refuses_only_when_a_board_needs_resolving(
    release_core: Any,
) -> None:
    env = release_core
    malformed = gates.evaluate(env.store, {"kind": "drc-clean"}, todo_id=1)
    assert not malformed.open and "needs args.board" in malformed.why
    pending = gates.evaluate(
        env.store, {"kind": "drc-clean", "args": {"board": "pb1"}}, todo_id=1
    )
    assert not pending.open and "PCB content reads are not on core yet" in pending.why


def test_release_facts_follow_core_plan_ancestry(release_core: Any) -> None:
    env = release_core
    facts = {"rN": "r1", "sha": "abcdef123456", "deploy_started_at": "later"}
    root = env.core.put("todo", tags=["plan-root"], data={"release": facts})
    child = env.core.put("todo", parent=root.id)
    assert release.plan_root(env.store, child.id) == root.id
    assert release.release_of(env.store, child.id) == facts
    assert (
        release.deploy_started(env.store, child.id)
        == "release r1's deploy started at later"
    )
    assert release.pinned_host(env.store, child.id) is None
    orphan = env.core.put("todo")
    assert release.plan_root(env.store, orphan.id) == orphan.id
    assert release.release_of(env.store, orphan.id) is None
    root.retired_at = env.now
    assert release.release_of(env.store, child.id) is None


def test_release_answer_uses_latest_answer_piece_not_latest_comment(
    release_core: Any,
) -> None:
    env = release_core
    ask = env.core.put("todo")
    env.core.put("todo_comment", under=ask.id, text="answer: earlier")
    newest = env.core.put("todo_comment", under=ask.id, text=" ANSWER: later ")
    env.core.put("todo_comment", under=ask.id, text="An unrelated later note.")
    assert release._newest_answer(env.store, ask.id) == "later"
    newest.retired_at = env.now
    assert release._newest_answer(env.store, ask.id) == "earlier"
    assert release._newest_answer(env.store, ask.id + 10) is None


@pytest.mark.parametrize("count", [0, 1])
def test_release_ci_rerun_reads_jobapi(
    release_core: Any, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    env = release_core
    counted = Mock(return_value=[SimpleNamespace(n=count)])
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "count", counted)
    assert release.ci_rerun_fired(env.store, "run") == bool(count)
    counted.assert_called_once_with(
        env.connection, jobapi.Where(idem_key="ci_rerun:run")
    )


def test_auto_approval_without_work_does_not_refuse(release_core: Any) -> None:
    env = release_core
    todo = env.core.put("todo")
    assert release.auto_answer_approval(env.store, todo.id) == (False, "")
    env.core.put.assert_called_once()
    env.core.tag.assert_not_called()


def _approval(env: Any) -> Any:
    root = env.core.put(
        "todo",
        tags=["plan-root"],
        data={"release": {"rN": "r1", "sha": "abcdef123456"}},
    )
    deploy = env.core.put("todo", parent=root.id, data={"op": "release_deploy"})
    return env.core.put(
        "todo",
        parent=root.id,
        tags=["ask-user"],
        data={
            "ask": {
                "kind": "approval",
                "options": release.approval_options("r1"),
                "blocks": f"td{deploy.id}",
            }
        },
    )


def test_auto_approval_preserves_human_answer_without_old_reads(
    release_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = release_core
    ask = _approval(env)
    env.core.put("todo_comment", under=ask.id, text="answer: hold")
    monkeypatch.setattr(settings, "invalidate", lambda key: None)
    monkeypatch.setattr(settings, "get_bool", lambda *args, **kwargs: True)
    assert release.auto_answer_approval(env.store, ask.id) == (False, "")
    env.core.tag.assert_not_called()


def test_auto_approval_resurface_is_quiet_for_existing_tag(
    release_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = release_core
    ask = _approval(env)
    monkeypatch.setattr(settings, "invalidate", lambda key: None)
    monkeypatch.setattr(settings, "get_bool", lambda *args, **kwargs: False)
    monkeypatch.setattr(release, "read_ci_verdicts", lambda *args: [])
    monkeypatch.setattr(release, "read_round", lambda *args: None)
    assert release.auto_answer_approval(env.store, ask.id) == (False, "")
    env.core.tag.assert_not_called()
    ask.tags.remove("ask-user")
    note = release._resurface_approval_ask(env.store, ask.id, "disarmed", now=env.now)
    assert note == f"re-tagged td{ask.id} ask-user: disarmed"
    assert ask.tags == ["ask-user"]
    pieces = [row for row in env.rows.values() if row.type == "todo_comment"]
    assert len(pieces) == 1 and pieces[0].text.startswith("needs a human:")
    ask.tags.remove("ask-user")
    release._resurface_approval_ask(env.store, ask.id, "disarmed", now=env.now)
    assert [row for row in env.rows.values() if row.type == "todo_comment"] == pieces


def test_auto_approval_writes_core_answer_and_removes_ask_tag(
    release_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = release_core
    ask = _approval(env)
    monkeypatch.setattr(settings, "invalidate", lambda key: None)
    monkeypatch.setattr(settings, "get_bool", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        release,
        "_newest_sha_verdict",
        lambda *args: {"verdict": "green", "run_id": "run", "at": "later"},
    )
    monkeypatch.setattr(
        release,
        "_open_round_record",
        lambda *args: ({"n": 1, "state": "green"}, "", False),
    )
    assert release._auto_answer_approval(env.store, ask.id, now=env.now) == (
        True,
        f"auto-answered td{ask.id}: deploy r1 at abcdef123456",
    )
    assert ask.tags == []
    pieces = [row for row in env.rows.values() if row.type == "todo_comment"]
    assert len(pieces) == 1
    assert pieces[0].text.startswith("answer: deploy r1 ")
    assert pieces[0].root == ask.id
    assert release._auto_answer_approval(env.store, ask.id, now=env.now) == (False, "")


@pytest.mark.parametrize("mode", ["live", "invalid", "dry"])
def test_dispatch_refuses_unported_validator_only_when_it_would_run(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    env = tick_core
    row = env.core.put("todo", title="task", tags=["STATUS:open"])
    node = _node(row.id)
    node.meta = {"op": "fixture_task"}
    plan = tick._Plan([node.id], {node.id: node}, {})
    params = {"unexpected": True} if mode == "invalid" else {}
    validator = Mock(side_effect=AssertionError("unported validator ran"))
    mint = Mock(side_effect=AssertionError("job minted before validation"))
    spec = SimpleNamespace(
        params_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        validate_submit=validator,
        compatible_executors=frozenset({"job_inproc"}),
    )
    monkeypatch.setattr(tick, "_resolve_op", lambda n: ("fixture_task", dict(params)))
    monkeypatch.setattr(tick, "_dispatchable", lambda plan, n: True)
    monkeypatch.setattr(tick, "_excluded", lambda plan, n: False)
    monkeypatch.setattr(tick, "_started_slices", lambda *args, **kwargs: {})
    monkeypatch.setattr(tick, "_hub_pin", lambda *args: None)
    monkeypatch.setattr(tick, "get_job_type", lambda name: spec)
    monkeypatch.setattr(tick, "_mint_job", mint)
    monkeypatch.setattr(tick._lanes, "deny_paths_for", lambda store: ())
    monkeypatch.setattr(tick._lanes, "repo_refusal", lambda *args: None)
    monkeypatch.setattr(tick._governs, "governed_skill_paths", lambda: ())
    result = tick.PassResult(dry_run=mode == "dry")
    writer = tick._Writer(env.store, mode == "dry")
    if mode == "live":
        with pytest.raises(RuntimeError, match="submit validator has no core contract"):
            tick._step_dispatch(plan, writer, result, (), now=env.now)
    else:
        tick._step_dispatch(plan, writer, result, (), now=env.now)
        if mode == "invalid":
            assert "fixture_task not dispatched" in result.dispatch_holds[node.id]
        else:
            assert any("would dispatch fixture_task" in note for note in result.notes)
    validator.assert_not_called()
    mint.assert_not_called()
