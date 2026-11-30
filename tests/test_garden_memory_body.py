"""The proposer's memory-body mode (gr560762): the one-action contract,
the pinned checklist, the fisheye+1hop input, and the ask →
memory-review todo path. DB-backed (``store`` fixture); the LLM is never
called — the router is monkeypatched or ``propose=`` returns a
deterministic verdict.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from precis.graph.garden import candidates as cand
from precis.graph.garden import proposer
from precis.graph.garden.proposals import key_block
from precis.graph.garden.proposer import (
    MEMORY_ACTIONS,
    MEMORY_PROMPT_VERSION,
    PROMPT_VERSION,
    Verdict,
    _prompt_for,
)
from precis.graph.garden.runner import _file_review_todo, run_garden_tick
from precis.ingest.skill_template import IncludeError
from precis.store import Store
from precis.store.types import ChunkInsert, Tag
from precis.utils.llm import router
from precis.utils.llm.router import LlmResult, Tier
from precis.utils.memory_reconcile import (
    memory_body_checklist,
    memory_reconciliation_policy,
)


def _memory(store: Store, title: str, body: str = "The verified route.") -> int:
    ref = store.insert_ref(kind="memory", slug=None, title=title, meta={})
    store.chunks.insert_chunks(
        ref.id, [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "memory_body"})]
    )
    store.add_tag(ref.id, Tag.open("section:reference"), set_by="system")
    return int(ref.id)


def _result(text: str) -> LlmResult:
    return LlmResult(
        text=text,
        cost_usd=None,
        turns_used=None,
        model="m",
        tier=Tier.MEDIUM,
        stop_reason="stop",
    )


def _candidate(rid: int, detector: str = "anchor_rot") -> cand.GardenCandidate:
    return cand.GardenCandidate(
        detector=detector,
        action=MEMORY_ACTIONS[detector][0],
        target_kind="ref",
        target_id=rid,
        title="A fixture memory",
    )


# ── action parsing ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reply", "accept", "action", "overrides", "ask"),
    [
        (
            {
                "action": "rewrite",
                "reason": "anchor moved",
                "ops": [{"find": "old", "text": "new, verified 2026-11-10"}],
            },
            True,
            "rewrite",
            {"ops": [{"find": "old", "text": "new, verified 2026-11-10"}]},
            None,
        ),
        # Invalid ops never override the detector's anchored ops.
        (
            {"action": "rewrite", "reason": "r", "ops": [{"find": "old"}]},
            True,
            "rewrite",
            {},
            None,
        ),
        (
            {"action": "rewrite", "reason": "r", "ops": "delete it"},
            True,
            "rewrite",
            {},
            None,
        ),
        (
            {"action": "no-change", "reason": "body already records it"},
            False,
            None,
            {},
            None,
        ),
        # Out-of-family and missing actions read as no-change.
        ({"action": "merge", "reason": "r"}, False, None, {}, None),
        ({"action": "invented", "reason": "r"}, False, None, {}, None),
        ({"reason": "r"}, False, None, {}, None),
        ({"accept": True, "rationale": "legacy shape"}, False, None, {}, None),
        (
            {"action": "ask", "reason": "which ruling is in force?"},
            False,
            None,
            {},
            "which ruling is in force?",
        ),
        # An ask without a reason degenerates to a plain reject.
        ({"action": "ask"}, False, None, {}, None),
    ],
)
def test_one_action_parsing(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    reply: dict[str, Any],
    accept: bool,
    action: str | None,
    overrides: dict[str, Any],
    ask: str | None,
) -> None:
    rid = _memory(store, "A standing fact")
    result = _result(json.dumps(reply))
    monkeypatch.setattr(router, "route", lambda _req: result)
    verdict = proposer.propose_llm(store, _candidate(rid))
    assert verdict.error is None
    assert verdict.accept is accept
    assert verdict.action == action
    assert verdict.payload_overrides == overrides
    assert verdict.ask == ask


@pytest.mark.parametrize(
    ("detector", "reply", "action", "overrides"),
    [
        (
            "negative_undated",
            {"action": "qualify", "reason": "r", "caveat": "until 2026-11-03"},
            "qualify",
            {"caveat": "until 2026-11-03"},
        ),
        (
            "negative_undated",
            {"action": "qualify", "reason": "r", "qualifies_from": "me42"},
            "qualify",
            {"qualifies_from": "me42"},
        ),
        (
            "thread_shape",
            {"action": "supersede", "reason": "r", "successor": "me7"},
            "supersede",
            {"successor": "me7"},
        ),
        ("thread_shape", {"action": "retire", "reason": "r"}, "retire", {}),
        # A detector's own action set bounds the payload actions:
        # thread_shape cannot rewrite even though the contract lists it.
        ("thread_shape", {"action": "rewrite", "reason": "r"}, None, {}),
    ],
)
def test_one_action_families(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    detector: str,
    reply: dict[str, Any],
    action: str | None,
    overrides: dict[str, Any],
) -> None:
    rid = _memory(store, "A standing fact")
    result = _result(json.dumps(reply))
    monkeypatch.setattr(router, "route", lambda _req: result)
    verdict = proposer.propose_llm(store, _candidate(rid, detector))
    assert verdict.accept is (action is not None)
    assert verdict.action == action
    assert verdict.payload_overrides == overrides


# ── the pinned checklist and the fisheye input ────────────────────


def test_memory_prompt_pins_the_checklist_and_the_fisheye() -> None:
    prompt = _prompt_for(_candidate(1), eye="EYE-MARK")
    for heading in (
        "## The memory-body checklist",
        "## Choose the disagreement shape",
        "## Rewrite to the standard of done",
    ):
        assert heading in prompt
    assert 'the payload actions are "rewrite"' in prompt
    assert '"fisheye": "EYE-MARK"' in prompt
    assert prompt.count(memory_reconciliation_policy()) == 1


def test_s5_handle_rule_is_pinned() -> None:
    """The gotchas row: a handle resolving to a dated gripe/todo counts as
    the dated case — 3 of 3 false alarms in the 2026-11-03 calibration
    came from not resolving the handle."""
    assert "handle resolving to a dated gripe/todo counts" in memory_body_checklist()
    prompt = _prompt_for(_candidate(1))
    assert "handle resolving to a dated gripe/todo counts" in prompt


def test_prompt_fails_loudly_when_the_checklist_loses_a_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom() -> str:
        raise IncludeError(
            "doc include: section 'the-memory-body-checklist' not found "
            "in 'precis-fix-memory-gripe-help'"
        )

    monkeypatch.setattr(proposer, "memory_body_checklist", _boom)
    with pytest.raises(IncludeError):
        _prompt_for(_candidate(1))


def test_propose_carries_the_nodes_fisheye(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The markers must ride the eye render alone: a body past
    # EXCERPT_CHARS leaves a tail the bounded excerpt never shows, and
    # the me<id> [memory] head only exists inside the render — so a
    # regression to excerpt-only input fails here.
    tail = "the tail only the fisheye reaches"
    body = "pad " * 200 + tail
    rid = _memory(store, "A standing fact", body)
    captured: list[str] = []

    def capture(req: Any) -> LlmResult:
        captured.append(req.prompt)
        return _result(json.dumps({"action": "no-change", "reason": "stands"}))

    monkeypatch.setattr(router, "route", capture)
    verdict = proposer.propose_llm(store, _candidate(rid))
    assert verdict.accept is False
    (prompt,) = captured
    # '"fisheye":' is the JSON field — '"fisheye"' alone also matches the
    # contract's prose.
    assert f'"fisheye": "me{rid} [memory] A standing fact' in prompt
    assert tail in prompt


def test_memory_prompt_separates_candidate_summary_from_node_title(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr748553: the compact detector's generated summary ("meNNN owes a
    compaction plan (history)") rode the prompt under the bare key
    "title", so the judge quoted it as the node's title and asked a human
    to rewrite a title that already satisfied the shape rule. The summary
    must be labelled candidate_title, beside the node's real node_title."""
    rid = _memory(store, "Factory bringup follows the runbook")
    summary = f"me{rid} owes a compaction plan (history)"
    candidate = replace(
        _candidate(rid, detector="compact"),
        title=summary,
        evidence={"reasons": ["history"], "history_density": 0.5},
        payload={"base_sha": "abc123"},
    )
    captured: list[str] = []

    def capture(req: Any) -> LlmResult:
        captured.append(req.prompt)
        return _result(json.dumps({"action": "no-change", "reason": "stands"}))

    monkeypatch.setattr(router, "route", capture)
    verdict = proposer.propose_llm(store, candidate)
    assert verdict.accept is False
    (prompt,) = captured
    candidate_json = prompt.split("\nCandidate:\n")[1]
    assert f'"candidate_title": "{summary}"' in candidate_json
    assert '"node_title": "Factory bringup follows the runbook"' in candidate_json
    # The bare key is gone from the candidate JSON — the generated summary
    # is no longer quotable as the node's title.
    assert '"title":' not in candidate_json


def test_structural_prompt_keeps_the_legacy_title_key() -> None:
    """The gr748553 relabel is memory-body mode only: structural candidates
    keep the byte-legacy "title" key their pinned prompt head assumes."""
    candidate = cand.GardenCandidate(
        detector="dup_pair", action="merge", target_kind="ref", target_id=1, title="t"
    )
    candidate_json = _prompt_for(candidate).split("\nCandidate:\n")[1]
    assert '"title": "t"' in candidate_json
    assert "candidate_title" not in candidate_json


def test_memory_prompt_version_covers_the_checklist() -> None:
    assert MEMORY_PROMPT_VERSION == "garden-propose.memory.v6"
    assert MEMORY_PROMPT_VERSION != PROMPT_VERSION


# ── prompt-version block and the ask path (runner) ────────────────


def _title_shape_candidate(store: Store) -> tuple[int, cand.GardenCandidate]:
    rid = _memory(store, "ship_trap")
    (candidate,) = cand.title_shape_candidates(store)
    return rid, candidate


def _silence_review_due(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep review debt out of a title_shape test: a review_due no-change
    now stamps the memory considered, which trips the freshness skip and
    shadows the title_shape key lifecycle these tests pin (gr732278)."""
    monkeypatch.setattr(cand, "review_due_candidates", lambda *a, **k: [])


def test_no_change_closes_the_key_under_the_prompt_version(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _silence_review_due(monkeypatch)
    rid, candidate = _title_shape_candidate(store)
    tick = run_garden_tick(
        store,
        passes=("memory-review",),
        propose=lambda _s, c: Verdict(accept=False, rationale="stands"),
    )
    assert tick.rejected >= 1
    reviews = store.reviews_for("ref", rid)
    rejections = [r for r in reviews if r.verdict == "rejected"]
    assert rejections, "no-change must record a proposer rejection"
    note = json.loads(rejections[0].note)
    assert note["garden"]["proposer_reject"] is True
    assert note["garden"]["prompt"] == MEMORY_PROMPT_VERSION
    assert (
        key_block(
            store, "ref", rid, candidate.key, prompt_version=MEMORY_PROMPT_VERSION
        )
        == "rejected"
    )
    # A new prompt version is a new judge: the key re-opens for it.
    assert (
        key_block(
            store, "ref", rid, candidate.key, prompt_version="garden-propose.memory.v3"
        )
        is None
    )
    # The next tick does not re-ask under the same version.
    before = len(store.reviews_for("ref", rid))
    again = run_garden_tick(
        store,
        passes=("memory-review",),
        propose=lambda _s, c: Verdict(accept=False, rationale="stands"),
    )
    assert again.skipped_rejected >= 1
    assert len(store.reviews_for("ref", rid)) == before


def test_ask_files_a_memory_review_todo_by_smell_class(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _silence_review_due(monkeypatch)
    rid, _candidate_ = _title_shape_candidate(store)

    def _ask(s: Store, c: cand.GardenCandidate) -> Verdict:
        if c.detector != "title_shape":
            return Verdict(accept=False, rationale="not the target")
        return Verdict(accept=False, ask="which title does the body support?")

    tick = run_garden_tick(store, passes=("memory-review",), propose=_ask)
    assert tick.asked == 1
    from precis.utils.memory_hubs import review_todos

    todos = review_todos(store, [rid])
    assert todos, "ask must file a memory-review todo pointing at the memory"
    handle = todos[rid].split(":")[0]
    todo_id = int(handle.removeprefix("td"))
    todo = store.fetch_refs_by_ids([todo_id])[todo_id]
    # title_shape is a shape smell: the mechanical tier.
    assert todo.meta.get("llm_tier") == "sonnet"
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT relation FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
            (todo_id, rid),
        ).fetchone()
    assert link is not None and link[0] == "raises-concern-about"
    # The key closes under this prompt version; the next tick adds no todo.
    rejections = [r for r in store.reviews_for("ref", rid) if r.verdict == "rejected"]
    notes = [json.loads(r.note)["garden"] for r in rejections]
    assert any(n.get("reason") == "asked" for n in notes)
    again = run_garden_tick(store, passes=("memory-review",), propose=_ask)
    assert again.asked == 0
    assert again.skipped_rejected >= 1
    assert review_todos(store, [rid])[rid].count(",") == 0


@pytest.mark.parametrize(
    ("status", "retry", "expected"),
    [
        ("done", {}, 1),
        ("done", {"payload": {"base_sha": "abc1234"}}, 2),
        ("done", {"payload": {"base_sha": "abc123"}}, 1),
        ("done", {"detector": "anchor_rot"}, 2),
        ("done", {"payload": {}, "evidence": {}}, 2),
        ("won't-do", {}, 2),
        ("auto-timeout", {}, 2),
    ],
)
def test_review_todo_dedupes_completed_matching_content(
    store: Store, status: str, retry: dict[str, Any], expected: int
) -> None:
    _, candidate = _title_shape_candidate(store)
    candidate = replace(candidate, payload={}, evidence={"content_sha": "abc123"})
    verdict = Verdict(accept=False, ask="which title does the body support?")
    _file_review_todo(store, candidate, verdict)
    (todo,) = store.list_refs(kind="todo", tags=["memory-review"], limit=10)
    store.add_tag(
        todo.id, Tag.parse_strict(f"STATUS:{status}", kind="todo"), set_by="system"
    )

    _file_review_todo(store, replace(candidate, **retry), verdict)

    assert (
        len(store.list_refs(kind="todo", tags=["memory-review"], limit=10)) == expected
    )


def test_ask_tier_for_content_smells(store: Store) -> None:
    """Content smells dispatch the review on opus."""
    from precis.graph.garden.runner import _ASK_LLM_TIERS

    assert _ASK_LLM_TIERS["anchor_rot"] == "opus"
    assert _ASK_LLM_TIERS["source_drift"] == "opus"
    assert _ASK_LLM_TIERS["thread_shape"] == "sonnet"


def _close_with_comment(
    store: Store, todo_id: int, text: str, *, principal: str | None = "personal:reto"
) -> None:
    """Close a review todo done and append a comment; the default principal
    is a human token's, ``None`` or ``worker:<source>`` a machine's."""
    store.add_tag(
        todo_id, Tag.parse_strict("STATUS:done", kind="todo"), set_by="system"
    )
    meta: dict[str, Any] = {"chunk_kind": "todo_comment"}
    if principal is not None:
        meta["principal"] = principal
    store.chunks.insert_chunks(todo_id, [ChunkInsert(ord=5, text=text, meta=meta)])


def _ruled_review_todo(
    store: Store, sha: str | None, *, ask: str = "which title does the body support?"
) -> int:
    """Mint a memory-review todo closed done with a human "leave untouched"
    comment; ``sha=None`` mints the pre-pin body shape. Returns the memory."""
    rid = _memory(store, f"ship_trap_{sha or 'unpinned'}")
    candidate = cand.GardenCandidate(
        detector="title_shape",
        action=MEMORY_ACTIONS["title_shape"][0],
        target_kind="ref",
        target_id=rid,
        title="A fixture memory",
        payload={},
        evidence={"content_sha": sha} if sha else {},
    )
    verdict = Verdict(accept=False, ask=ask)
    _file_review_todo(store, candidate, verdict)
    from precis.utils.memory_hubs import review_todos

    handle = review_todos(store, [rid])[rid]
    todo_id = int(handle.split(":")[0].removeprefix("td"))
    _close_with_comment(store, todo_id, "leave it untouched; it is historical record.")
    return rid


def test_leave_untouched_ruling_holds_across_detectors(store: Store) -> None:
    """gr813703: a done review ruled "leave untouched" at this sha is not
    re-asked by another detector."""
    _, candidate = _title_shape_candidate(store)
    candidate = replace(candidate, payload={}, evidence={"content_sha": "abc123"})
    verdict = Verdict(accept=False, ask="which title does the body support?")
    _file_review_todo(store, candidate, verdict)
    (todo,) = store.list_refs(kind="todo", tags=["memory-review"], limit=10)
    _close_with_comment(
        store, todo.id, "Ruling: leave it untouched; it is historical record."
    )

    _file_review_todo(store, replace(candidate, detector="compact"), verdict)
    assert len(store.list_refs(kind="todo", tags=["memory-review"], limit=10)) == 1

    changed = replace(candidate, detector="compact", evidence={"content_sha": "def456"})
    _file_review_todo(store, changed, verdict)
    assert len(store.list_refs(kind="todo", tags=["memory-review"], limit=10)) == 2


@pytest.mark.parametrize(
    "comment",
    ["No — compact it; do not leave it untouched.", "Do not just leave it untouched."],
)
def test_leave_untouched_ask_and_rejecting_comment_are_not_a_ruling(
    store: Store, comment: str
) -> None:
    """gr813703 review: the generated ask proposing "leave untouched" and a
    closing comment rejecting that option must not suppress the re-ask."""
    _, candidate = _title_shape_candidate(store)
    candidate = replace(candidate, payload={}, evidence={"content_sha": "abc123"})
    verdict = Verdict(accept=False, ask="Should we leave it untouched?")
    _file_review_todo(store, candidate, verdict)
    (todo,) = store.list_refs(kind="todo", tags=["memory-review"], limit=10)
    _close_with_comment(store, todo.id, comment)

    _file_review_todo(store, replace(candidate, detector="compact"), verdict)
    assert len(store.list_refs(kind="todo", tags=["memory-review"], limit=10)) == 2


def test_leave_untouched_ruling_needs_a_human_comment(store: Store) -> None:
    """gr813703 review: a worker comment is not the reviewer's ruling."""
    _, candidate = _title_shape_candidate(store)
    candidate = replace(candidate, payload={}, evidence={"content_sha": "abc123"})
    verdict = Verdict(accept=False, ask="which title does the body support?")
    _file_review_todo(store, candidate, verdict)
    (todo,) = store.list_refs(kind="todo", tags=["memory-review"], limit=10)
    _close_with_comment(
        store,
        todo.id,
        "leave it untouched; it is historical record.",
        principal="worker:garden",
    )

    _file_review_todo(store, replace(candidate, detector="compact"), verdict)
    assert len(store.list_refs(kind="todo", tags=["memory-review"], limit=10)) == 2


def test_leave_untouched_ruling_requires_the_exact_pin(store: Store) -> None:
    """gr813703 review: the ruling holds only at the exact content pin — an
    unpinned legacy todo or a ruling at another sha does not suppress."""
    from precis.graph.garden.runner import _leave_untouched_ruled

    assert not _leave_untouched_ruled(store, _ruled_review_todo(store, None), "abc123")
    assert not _leave_untouched_ruled(
        store, _ruled_review_todo(store, "def456"), "abc123"
    )
    assert _leave_untouched_ruled(store, _ruled_review_todo(store, "abc123"), "abc123")


def test_leave_untouched_ruling_uses_generated_pin(store: Store) -> None:
    from precis.graph.garden.runner import (
        _completed_review_filed,
        _leave_untouched_ruled,
    )

    rid = _ruled_review_todo(
        store,
        "def456",
        ask="Compare with:\nDetector: compact\nPinned content sha: abc123",
    )
    assert not _leave_untouched_ruled(store, rid, "abc123")
    assert not _completed_review_filed(store, rid, "compact", "abc123")
    assert _leave_untouched_ruled(store, rid, "def456")
    assert _completed_review_filed(store, rid, "title_shape", "def456")


def test_leave_untouched_ruling_reversed_by_a_later_comment(store: Store) -> None:
    """gr813703 review: only the todo's last human comment is the ruling."""
    _, candidate = _title_shape_candidate(store)
    candidate = replace(candidate, payload={}, evidence={"content_sha": "abc123"})
    verdict = Verdict(accept=False, ask="which title does the body support?")
    _file_review_todo(store, candidate, verdict)
    (todo,) = store.list_refs(kind="todo", tags=["memory-review"], limit=10)
    _close_with_comment(store, todo.id, "leave it untouched, it is historical.")
    store.chunks.insert_chunks(
        todo.id,
        [
            ChunkInsert(
                ord=6,
                text="On reflection, compact it.",
                meta={"chunk_kind": "todo_comment", "principal": "install"},
            )
        ],
    )

    _file_review_todo(store, replace(candidate, detector="compact"), verdict)
    assert len(store.list_refs(kind="todo", tags=["memory-review"], limit=10)) == 2
