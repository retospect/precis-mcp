"""The shipped templates, deterministic receipts and retry boundaries."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from precis.flow import archetypes, execution, verification, workflow
from precis.flow.runners import (
    CodeReviewStep,
    ComputeStep,
    Facts,
    Inputs,
    LlmCodeStep,
    LlmVerifyStep,
    Outcome,
)
from precis.flow.template import END_BLOCKED
from precis.load.availability import Pick


@pytest.mark.parametrize("name", archetypes.TEMPLATES)
def test_role_contract(name):
    for step in archetypes.TEMPLATES[name].values():
        assert set(step.next) == step.runner_cls.OUTCOMES
        if issubclass(step.runner_cls, ComputeStep):
            continue
        brief = archetypes.role(step.skill_or_fn)
        assert len(brief.splitlines()) <= 30
        assert "PRECIS_MCP_TOKEN" not in brief
        assert set(
            next(
                line for line in brief.splitlines() if line.startswith("OUTCOMES ")
            ).split()[1:]
        ) == set(step.next)


def test_validation_and_retry_budget():
    graph = archetypes.TEMPLATES["coding"]
    with pytest.raises(ValueError):
        replace(graph[300], tier_ladder=("unknown",))
    with pytest.raises(ValueError):
        replace(graph[300], next={"OK": 400})
    with pytest.raises(ValueError):
        archetypes.flow(graph[100])
    data: dict[str, Any] = {
        "visits": {"100": 1},
        "options": {},
        "budget_left": 20,
        "first_queued_at": "start",
    }
    label: int | str = 100
    for i, key in enumerate(["OK", "OK", "OK", "FIX", "OK", "FIX", "OK", "FIX"]):
        assert isinstance(label, int)
        step = graph[label]
        if label == 300:
            assert step.ladder(data["visits"]["300"]) == (
                ("code", "exec") if i == 2 else ("exec", "plan")
            )
        label, data = workflow.advance(
            step, "coding", data, Outcome(key, key, {"sha": str(i)})
        )
        assert data["prev"]["sha"] == str(i)
    assert label == END_BLOCKED


@pytest.mark.parametrize(
    "role,commands",
    [
        ("role-test-author", {"test_cmd": "pytest tests/x.py"}),
        ("role-coder", {"gate_cmds": ["pytest tests/x.py", "ruff check x.py"]}),
    ],
)
def test_no_vacuous_checks(role, commands):
    tests = role == "role-test-author"
    files = ["tests/x.py" if tests else "x.py"]
    answer = {"outcome": "OK", "summary": "ok", "files_changed": files}
    obs = {
        "vendor_class": "a",
        "sha": "b" * 40,
        "test_rc": 1 if tests else 0,
        "ruff_rc": 0,
        "files_changed": files,
        "red_baseline_verified": tests,
        "paths": ["tests/x.py"],
    }
    data = Inputs(role, {}, {})
    assert LlmCodeStep.post(data, Facts(answer, obs)).key == "BLOCK"
    assert LlmCodeStep.post(data, Facts({**answer, **commands}, obs)).key == "OK"
    assert (
        LlmCodeStep.post(
            data, Facts({**answer, **commands}, {**obs, "files_changed": []})
        ).key
        == "BLOCK"
    )


def test_forward_provenance_and_reject_same_vendor():
    data = Inputs("verify_quote_and_chain", {"vendor_class": "a"}, {})
    result = ComputeStep.post(
        data,
        Facts(
            {"summary": "ok", "outcome": "OK"},
            {"params_used": {}, "quote": "xyz", "vendor_class": "b"},
        ),
    )
    verify = LlmVerifyStep.pre(Inputs("verify-claim", result.receipt, {}))
    assert isinstance(verify, Inputs) and verify.exclude_vendors == {"a"}
    assert verify.prev["items"][0]["quote"] == "xyz"
    assert (
        LlmVerifyStep.post(
            verify, Facts({"outcome": "OK", "summary": "ok"}, {"vendor_class": "a"})
        ).key
        == "BLOCK"
    )
    review = CodeReviewStep.pre(Inputs("code-review", {"sha": "abc"}, {}))
    assert isinstance(review, Inputs) and not review.exclude_vendors
    assert (
        CodeReviewStep.post(
            review, Facts({"outcome": "LAND", "summary": "ok"}, {"vendor_class": "b"})
        ).key
        == "BLOCK"
    )


def test_resolved_params(monkeypatch):
    sim = SimpleNamespace(
        defaults={"a": 1, "b": 2}, run=lambda values, timeout_s: values["b"]
    )
    monkeypatch.setattr(
        execution, "entry_points", lambda **kw: [SimpleNamespace(load=lambda: sim)]
    )
    result = execution._calculation(
        Inputs("sim-run", {"params": {"b": 4}}, {"simulation": "test"}), 1
    )
    assert result["sim_results"]["test"] == {
        "params_used": {"a": 1, "b": 4},
        "output": 4,
    }


def test_mcp_launch_uses_no_local_server():
    pick = Pick("key", "claude", "test", None, "claude", "exec")
    args = verification.command(pick, writable=False)
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--mcp-config") + 1].endswith(".json")
    assert "--strict-mcp-config" in args
    compile(verification._BOOT, "launch", "exec")
    args = verification.command(replace(pick, provider="codex"), writable=False)
    assert "read-only" in args and "shell_tool" in args


def test_paper_retry_preserves_original_extraction():
    data: dict[str, Any] = {
        "visits": {"100": 1},
        "options": {"paper": "pa8"},
        "budget_left": 20,
        "first_queued_at": "start",
    }
    graph = archetypes.TEMPLATES["paper_read"]
    _, data = workflow.advance(
        graph[100],
        "paper_read",
        data,
        Outcome("OK", "extracted", {"passages": ["p1", "p2"]}),
    )
    _, data = workflow.advance(
        graph[200],
        "paper_read",
        data,
        Outcome("OK", "read", {"vendor_class": "a", "items": [{"quote": "x"}]}),
    )
    label, data = workflow.advance(
        graph[300], "paper_read", data, Outcome("RETRY", "retry")
    )
    assert label == 200 and data["prev"]["passages"] == ["p1", "p2"]


def test_bad_launch_options_rejected_before_enqueue():
    for name in ("code_review", "paper_read", "memory_garden", "sim"):
        with pytest.raises(ValueError):
            workflow.queue(None, 1, name, {})


@pytest.mark.parametrize("outcome,expected", [("BLOCK", "BLOCK"), ("OK", "OK")])
def test_garden_terminal_never_applies_after_block(monkeypatch, outcome, expected):
    from precis.flow import garden

    step = archetypes.TEMPLATES["memory_garden"][300]
    verdict = {"actions": [{"id": 1}], "outcome": "OK", "decision": "apply"}
    live: Any = SimpleNamespace(
        claim=object(),
        id=1,
        parent=1,
        state="running",
        params={"flow": "memory_garden"},
        data={
            "visits": {"300": 1},
            "options": {"notes": [{"id": 1}]},
            "budget_left": 10,
            "first_queued_at": "start",
            "prev": verdict,
        },
    )
    monkeypatch.setattr(workflow, "locked", lambda *a: live)
    decisions = []
    monkeypatch.setattr(
        garden, "apply", lambda conn, notes, proposal, v: decisions.append(v)
    )
    monkeypatch.setattr(workflow.jobrun, "event", lambda *a, **kw: 1)
    monkeypatch.setattr(workflow.jobrun, "data_put", lambda *a: True)
    monkeypatch.setattr(workflow.state_runs, "finish", lambda *a, **kw: live)
    workflow.finish(None, live, live.claim, step, Outcome(outcome, "summary"))
    assert decisions[0]["outcome"] == expected
    if outcome == "BLOCK":
        assert "decision" not in decisions[0]
