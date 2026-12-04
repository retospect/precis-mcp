"""Tests for the dream_agent worker (Slice-3 dispatch unification)."""

from __future__ import annotations

from pathlib import Path

import pytest

from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.utils.claude_agent import AgentResult, ClaudeAgentError
from precis.workers.dream_agent import (
    _apply_fisheye,
    _apply_quest_anchor,
    _gate_enabled,
    _load_persona,
    _load_prompt,
    eligible,
    run_dream_pass,
)


def test_gate_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_DREAM_AGENT", raising=False)
    assert _gate_enabled() is False


def test_eligible_false_without_gate_or_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_DREAM_AGENT", raising=False)
    monkeypatch.delenv("PRECIS_MCP_CONFIG", raising=False)
    assert eligible() is False


def test_eligible_false_when_gate_on_but_mcp_config_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The env flag alone is not enough — the §A scheduler cadence must not
    claim on a process that can't reach MCP, or that worker wins the lease and
    burns the fire for nothing (a dream's whole deliverable is precis tool
    calls). Replaces the old missing-SOUL skip: the persona is packaged now,
    so its absence is never a reason not to dream."""
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_MCP_CONFIG", str(tmp_path / "missing-mcp.json"))
    assert eligible() is False


def test_eligible_true_without_any_soul_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The de-asa change: no soul file anywhere, and the dream still runs."""
    mcp = tmp_path / "mcp.json"
    mcp.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_MCP_CONFIG", str(mcp))
    assert eligible() is True


def test_persona_is_the_packaged_file() -> None:
    """The packaged persona-neutral dreamer prompt, not the operator's chat
    persona."""
    persona = _load_persona()
    assert persona is not None
    assert "dreaming pass over a research corpus" in persona


def test_no_env_var_can_swap_the_persona(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The retired `PRECIS_DREAM_SOUL_PATH` override stays retired: the
    persona pairs with the packaged workflow prompt (Step 6d/6e), so a site
    file that drifted from it would misbrief the one pass whose entire
    output is judgement calls."""
    soul = tmp_path / "SOUL.md"
    soul.write_text("# site persona", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_SOUL_PATH", str(soul))
    assert _load_persona() != "# site persona"


def test_apply_fisheye_appends_kind_diverse_draw(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dream eye-draw (default-ON) appends fresh memories/papers/patents as a
    fisheye working set; PRECIS_DREAM_FISHEYE=0 leaves the prompt untouched."""
    monkeypatch.delenv("PRECIS_DREAM_FISHEYE", raising=False)
    store.insert_ref(kind="memory", slug=None, title="a recent dreamable note")
    store.insert_ref(kind="paper", slug="freshpaper", title="A Fresh Paper")

    out = _apply_fisheye("DREAM DIRECTIVE", store)
    assert "DREAM DIRECTIVE" in out
    assert "Fresh material to dream over" in out
    assert "a recent dreamable note" in out
    assert "A Fresh Paper" in out  # rendered by handle+title, not the slug

    monkeypatch.setenv("PRECIS_DREAM_FISHEYE", "0")
    assert _apply_fisheye("DREAM DIRECTIVE", store) == "DREAM DIRECTIVE"


def test_apply_fisheye_noop_on_empty_corpus(store: Store) -> None:
    # no memories/papers/patents → prompt unchanged (never a spurious block)
    assert _apply_fisheye("D", store) == "D"


def test_apply_fisheye_skips_family_stub_patents(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A family-stub patent (biblio-only, no body chunks) is not drawn into
    the fisheye — it would waste the dream's one patent slot on a
    near-empty summary. A non-stub patent still is."""
    monkeypatch.delenv("PRECIS_DREAM_FISHEYE", raising=False)
    store.insert_ref(
        kind="patent",
        slug="stubpat",
        title="A Stub Family Patent",
        meta={"family_stub": True},
    )
    store.insert_ref(
        kind="patent",
        slug="realpat",
        title="A Real Patent",
        meta={},
    )

    out = _apply_fisheye("DREAM DIRECTIVE", store)
    assert "A Real Patent" in out
    assert "A Stub Family Patent" not in out


def test_apply_fisheye_degrades_gracefully_when_only_stubs_exist(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When every recent patent is a family stub, the draw simply comes up
    short on patents (no crash, no spurious near-empty entry)."""
    monkeypatch.delenv("PRECIS_DREAM_FISHEYE", raising=False)
    store.insert_ref(
        kind="patent",
        slug="stubpat1",
        title="Stub Patent One",
        meta={"family_stub": True},
    )
    store.insert_ref(
        kind="patent",
        slug="stubpat2",
        title="Stub Patent Two",
        meta={"family_stub": True},
    )
    store.insert_ref(kind="memory", slug=None, title="a recent dreamable note")

    out = _apply_fisheye("DREAM DIRECTIVE", store)
    assert "Stub Patent One" not in out
    assert "Stub Patent Two" not in out
    assert "a recent dreamable note" in out


def test_apply_quest_anchor_injects_block_naming_active_quest(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When an active quest exists, the nudge appends a block naming it,
    seeding one anchor via `like="quest:<id>"` while keeping the other free."""
    from types import SimpleNamespace
    from typing import cast

    from precis.quest import allocator
    from precis.store import Ref

    monkeypatch.delenv("PRECIS_DREAM_QUEST_ANCHOR", raising=False)
    monkeypatch.setattr(allocator, "active_quest_ids", lambda s: [42])
    fake_ref = cast(
        Ref, SimpleNamespace(id=42, slug="catalyst-quest", title="Catalyst Quest")
    )
    monkeypatch.setattr(store, "get_ref", lambda **kw: fake_ref)

    out, quest_handle = _apply_quest_anchor("DREAM DIRECTIVE", store)
    assert "DREAM DIRECTIVE" in out
    assert "This cycle's quest anchor: Catalyst Quest  (quest:42)" in out
    assert '"like": "quest:42"' in out
    assert "FREE-ROAMING" in out
    assert "not a fence" in out
    assert quest_handle == "quest:42"


def test_apply_quest_anchor_noop_when_no_active_quests(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.quest import allocator

    monkeypatch.delenv("PRECIS_DREAM_QUEST_ANCHOR", raising=False)
    monkeypatch.setattr(allocator, "active_quest_ids", lambda s: [])
    assert _apply_quest_anchor("DREAM DIRECTIVE", store) == ("DREAM DIRECTIVE", None)


def test_apply_quest_anchor_noop_when_disabled(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.quest import allocator

    monkeypatch.setenv("PRECIS_DREAM_QUEST_ANCHOR", "0")
    monkeypatch.setattr(allocator, "active_quest_ids", lambda s: [42])
    assert _apply_quest_anchor("DREAM DIRECTIVE", store) == ("DREAM DIRECTIVE", None)


def test_pass_skips_when_gate_off(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRECIS_DREAM_AGENT", raising=False)
    result = run_dream_pass(store)
    assert result.claimed == 0
    assert result.ok == 0


def test_packaged_prompt_is_the_persona_neutral_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No override → the packaged dreaming workflow loads, and it carries
    # the precis closed DREAM: axis but none of the operator persona
    # (asa applies persona via the system prompt, not this file).
    monkeypatch.delenv("PRECIS_DREAM_PROMPT_PATH", raising=False)
    prompt = _load_prompt()
    assert prompt is not None
    assert prompt.startswith("DREAM CYCLE")
    assert "DREAM:speculative" in prompt
    assert "user:asa" not in prompt


def test_packaged_prompt_carries_thread_directive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # opus-4.8 on the dream pass gains a "pursue threads worth returning
    # to" directive — captured as ``dream-thread`` memories, capped +
    # dedup'd + explicitly speculative so it never clogs the doable
    # rotation. ``dream-thread`` (open tag) replaced the bare ``thread:``
    # tag, an empty-valued collision with the gripe ``thread:<slug>``
    # axis (gr504795); a closed ``DREAM:thread`` can't work — closed-axis
    # replace semantics make it mutually exclusive with DREAM:speculative.
    monkeypatch.delenv("PRECIS_DREAM_PROMPT_PATH", raising=False)
    prompt = _load_prompt()
    assert prompt is not None
    # The directive is present and lands as a memory, not a todo.
    assert "dream-thread" in prompt
    assert "Thread worth returning to" in prompt
    assert "WHY IT MIGHT MATTER LATER" in prompt
    # Anti-noise constraints: capped to a handful, dedup'd, speculative,
    # and never a todo (so the doable rotation stays clean). New threads
    # tag ``dream-thread``; the dedup pass still scans the legacy bare
    # ``thread:`` set until the one-off sweep strips it.
    assert "at most THREE" in prompt
    assert '"tags": ["dream-thread", "DREAM:speculative"]' in prompt
    assert 'search {"t": "memory", "tags": ["dream-thread"]' in prompt
    assert 'search {"t": "memory", "tags": ["thread:"]' in prompt
    assert '"tags": ["thread:", "DREAM:speculative"]' not in prompt
    assert "DREAM:speculative" in prompt
    assert "Never mint a ``kind='todo'``" in prompt


def test_dream_default_model_is_big_not_frontier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The dream pass runs on the router's BIG tier, which resolves through
    # the operator-authored ``llm.chain.big`` (local-first). It was FRONTIER
    # until the bill made the case: FRONTIER has no ``llm.chain.frontier``
    # row, so it fell through to the compiled opus default and cost $1,313
    # over 30 days for an hourly speculative-association pass that nothing
    # downstream waits on. An explicit PRECIS_DREAM_AGENT_MODEL pin still wins.
    from precis.utils.llm.router import Tier, resolve_model
    from precis.workers.dream_agent import _default_model

    monkeypatch.delenv("PRECIS_MODEL_SONNET", raising=False)
    assert _default_model() == resolve_model(Tier.BIG)
    assert _default_model() != resolve_model(Tier.FRONTIER)


def test_override_prompt_wins_over_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "site-dream.md"
    override.write_text("SITE-SPECIFIC DREAM PROMPT", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_PROMPT_PATH", str(override))
    assert _load_prompt() == "SITE-SPECIFIC DREAM PROMPT"


def test_falls_back_to_packaged_prompt_when_override_missing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unset override no longer skips the pass — it dispatches with the
    # packaged prompt.
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.delenv("PRECIS_DREAM_PROMPT_PATH", raising=False)

    captured: dict = {}

    def _fake(*args, **kw) -> AgentResult:
        captured["prompt"] = args[0] if args else kw.get("prompt")
        return AgentResult(
            final_text="dreamed.", cost_usd=0.0, duration_s=1, turns_used=1
        )

    monkeypatch.setattr("precis.utils.llm.router.call_claude_agent", _fake)
    result = run_dream_pass(store)
    assert result.claimed == 1 and result.ok == 1
    assert "DREAM CYCLE" in captured["prompt"]


def test_happy_path_dispatches_with_files(
    store: Store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = tmp_path / "dream-prompt.md"
    prompt.write_text("DREAM CYCLE — do dream things.", encoding="utf-8")
    mcp = tmp_path / "mcp.json"
    mcp.write_text("{}", encoding="utf-8")

    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_DREAM_PROMPT_PATH", str(prompt))
    monkeypatch.setenv("PRECIS_MCP_CONFIG", str(mcp))

    captured: dict = {}

    def _fake(*args, **kw) -> AgentResult:
        captured["prompt"] = args[0] if args else kw.get("prompt")
        captured["system_prompt"] = kw.get("system_prompt")
        captured["mcp_config"] = kw.get("mcp_config")
        captured["disallowed"] = kw.get("disallowed_tools")
        return AgentResult(
            final_text="dreamed.", cost_usd=0.02, duration_s=10, turns_used=5
        )

    monkeypatch.setattr("precis.utils.llm.router.call_claude_agent", _fake)
    result = run_dream_pass(store)
    assert result.claimed == 1
    assert result.ok == 1
    assert result.failed == 0
    # Prompt body landed.
    assert "DREAM CYCLE" in captured["prompt"]
    # The packaged dreamer persona rides as system_prompt *text* (no soul
    # file on disk anywhere); mcp_config is still a Path.
    assert isinstance(captured["system_prompt"], str)
    assert "dreaming pass over a research corpus" in captured["system_prompt"]
    assert isinstance(captured["mcp_config"], Path)
    # WebFetch / WebSearch disabled.
    assert "WebFetch" in captured["disallowed"]
    assert "WebSearch" in captured["disallowed"]
    # The mcp__precis__ mutate verbs are NOT tool-name denied anymore:
    # Step 7's correction flow edits/retires/contradicts-links the dream's
    # OWN DREAM-tagged memories. The box moved server-side — the verbs are
    # denied in the spawned serve except under the memory:DREAM exemption
    # (env_overlay test below).
    for verb in (
        "mcp__precis__edit",
        "mcp__precis__delete",
        "mcp__precis__link",
    ):
        assert verb not in captured["disallowed"]
    assert "mcp__precis__put" not in captured["disallowed"]
    assert "mcp__precis__tag" not in captured["disallowed"]


def test_pass_counts_failure_on_dispatch_error(
    store: Store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = tmp_path / "dream-prompt.md"
    prompt.write_text("dream.", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_DREAM_PROMPT_PATH", str(prompt))

    def _err(*a, **kw):
        raise ClaudeAgentError("bad", stdout="", stderr="model died")

    monkeypatch.setattr("precis.utils.llm.router.call_claude_agent", _err)
    result = run_dream_pass(store)
    assert result.claimed == 1
    assert result.failed == 1


# ── Slice B: agentlog provenance node per tick ───────────────────────


def test_run_dream_pass_opens_and_finalizes_agentlog(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick mints an agentlog node (source='dream') carrying lens +
    quest_anchor metadata, threads its id via ``env_overlay`` onto the
    dispatched ``LlmRequest``, and stamps cost/turn telemetry at finalize."""
    from precis import agentlog
    from precis.workers import dream_agent as da

    prompt_path = tmp_path / "dream-prompt.md"
    prompt_path.write_text("DREAM CYCLE.", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_DREAM_PROMPT_PATH", str(prompt_path))
    monkeypatch.delenv("PRECIS_DREAM_AGENT_MODEL", raising=False)

    # Pin the lens/quest-anchor draws so the metadata is deterministic —
    # the threading itself is exercised by the lens/quest-anchor unit tests.
    monkeypatch.setattr(da, "_apply_lens", lambda p, s: (p, "oracle:scientists~2"))
    monkeypatch.setattr(da, "_apply_fisheye", lambda p, s: p)
    monkeypatch.setattr(da, "_apply_quest_anchor", lambda p, s: (p, "quest:7"))

    opened: dict = {}
    real_open_log = agentlog.open_log

    def _fake_open_log(store_arg, **kw):
        log_id = real_open_log(store_arg, **kw)
        opened["kwargs"] = kw
        opened["log_id"] = log_id
        return log_id

    monkeypatch.setattr(agentlog, "open_log", _fake_open_log)

    finalized: dict = {}
    real_finalize_log = agentlog.finalize_log

    def _fake_finalize_log(store_arg, **kw):
        finalized.update(kw)
        return real_finalize_log(store_arg, **kw)

    monkeypatch.setattr(agentlog, "finalize_log", _fake_finalize_log)

    captured: dict = {}

    def _fake(*args, **kw) -> AgentResult:
        captured["env_overlay"] = kw.get("env_overlay")
        captured["blob"] = f"{args!r}{kw!r}"
        return AgentResult(
            final_text="dreamed.", cost_usd=0.05, duration_s=12.5, turns_used=4
        )

    monkeypatch.setattr("precis.utils.llm.router.call_claude_agent", _fake)

    monkeypatch.setenv("PRECIS_DREAM_AGENT_MODEL", "sonnet")
    result = run_dream_pass(store)
    assert result.claimed == 1 and result.ok == 1

    # open_log: source + lens/quest_anchor metadata.
    assert opened["kwargs"]["source"] == "dream"
    assert opened["kwargs"]["meta_extra"] == {
        "lens": "oracle:scientists~2",
        "quest_anchor": "quest:7",
    }
    log_id = opened["log_id"]

    # env_overlay threads PRECIS_CURRENT_AGENTLOG onto the dispatched
    # request, alongside the run's verb deny (gr503441), the pinned model tier
    # (like plan_tick) and — added by the router — the producing job (gr537773).
    from precis.workers.envelope import DENY_VERBS_ENV

    assert captured["env_overlay"] == {
        agentlog.ENV_VAR: str(log_id),
        "PRECIS_CURRENT_MODEL": "sonnet",
        "PRECIS_CURRENT_SOURCE": "dream",
        DENY_VERBS_ENV: "edit,delete,link",
        da._DREAM_EXEMPT_ENV: "memory:DREAM",
    }

    # The provenance-handle footer is injected into the dispatched prompt so
    # each memory cites `agentlog:<id>` and auto-links back to the tick node.
    assert f"agentlog:{log_id}" in captured["blob"]

    # finalize_log: status + cost/turn telemetry.
    assert finalized["log_id"] == log_id
    assert finalized["status"] == "ok"
    meta_extra = finalized["meta_extra"]
    assert meta_extra["cost_usd"] == 0.05
    assert meta_extra["turns"] == 4
    assert meta_extra["duration_s"] == 12.5

    ref = store.get_ref(kind="agentlog", id=log_id)
    assert ref is not None
    assert ref.meta["source"] == "dream"
    assert ref.meta["status"] == "ok"
    assert ref.meta["cost_usd"] == 0.05
    assert ref.meta["lens"] == "oracle:scientists~2"
    assert ref.meta["quest_anchor"] == "quest:7"


def test_run_dream_pass_finalizes_agentlog_on_dispatch_error(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed dispatch still finalizes the tick's agentlog node — the
    provenance record must not be left dangling on a failure."""
    from precis import agentlog

    prompt_path = tmp_path / "dream-prompt.md"
    prompt_path.write_text("dream.", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_DREAM_PROMPT_PATH", str(prompt_path))

    opened: dict = {}
    real_open_log = agentlog.open_log

    def _fake_open_log(store_arg, **kw):
        log_id = real_open_log(store_arg, **kw)
        opened["log_id"] = log_id
        return log_id

    monkeypatch.setattr(agentlog, "open_log", _fake_open_log)

    def _err(*a, **kw):
        raise ClaudeAgentError("bad", stdout="", stderr="model died")

    monkeypatch.setattr("precis.utils.llm.router.call_claude_agent", _err)
    result = run_dream_pass(store)
    assert result.claimed == 1 and result.failed == 1

    ref = store.get_ref(kind="agentlog", id=opened["log_id"])
    assert ref is not None
    assert ref.meta.get("status") is not None
    assert ref.meta.get("ended_at")


# ── gr503441: the dream carries its verb deny in env_overlay ─────────


def test_dream_env_overlay_carries_verb_deny(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``disallowed_tools`` only lands in claude's tool-NAME deny (typed
    profile). The profile-independent leg is ``PRECIS_MCP_DENY_VERBS`` in
    the spawned serve's env — derived from the same tool list so the two
    can't drift."""
    from precis.workers import dream_agent as da
    from precis.workers.envelope import DENY_VERBS_ENV

    prompt_path = tmp_path / "dream-prompt.md"
    prompt_path.write_text("dream.", encoding="utf-8")
    monkeypatch.setenv("PRECIS_DREAM_AGENT", "1")
    monkeypatch.setenv("PRECIS_DREAM_PROMPT_PATH", str(prompt_path))

    captured: dict = {}

    def _fake(*args, **kw) -> AgentResult:
        captured["env_overlay"] = kw.get("env_overlay")
        return AgentResult(
            final_text="dreamed.", cost_usd=0.0, duration_s=1, turns_used=1
        )

    monkeypatch.setattr("precis.utils.llm.router.call_claude_agent", _fake)
    result = run_dream_pass(store)
    assert result.claimed == 1

    overlay = captured["env_overlay"]
    assert overlay is not None
    assert overlay[DENY_VERBS_ENV] == "edit,delete,link"
    assert overlay[da._DREAM_EXEMPT_ENV] == "memory:DREAM"


def test_dream_deny_env_refuses_edit_in_dispatch(
    runtime_with_store: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the env the dream's spawned serve inherits, an ``edit`` call
    is refused at the verb layer — the envelope message, under either MCP
    profile."""
    from precis.workers import dream_agent as da
    from precis.workers.envelope import DENY_VERBS_ENV

    monkeypatch.setenv(DENY_VERBS_ENV, da._DREAM_DENIED_VERBS)
    body, is_error = runtime_with_store.dispatch_with_status(
        "edit", {"kind": "memory", "id": 1, "text": "x"}
    )
    assert is_error is True
    assert "Denied" in body
    assert "permission envelope" in body


# ── lens selection (persona-from-oracle + process fallback) ─────────


def test_process_lens_prob_default_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.workers.dream_agent import _process_lens_prob

    monkeypatch.delenv("PRECIS_DREAM_PROCESS_PROB", raising=False)
    assert _process_lens_prob() == 0.15
    monkeypatch.setenv("PRECIS_DREAM_PROCESS_PROB", "0.5")
    assert _process_lens_prob() == 0.5
    monkeypatch.setenv("PRECIS_DREAM_PROCESS_PROB", "nonsense")
    assert _process_lens_prob() == 0.15


def test_dream_lens_names_default_and_commalist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.workers.dream_agent import _dream_lens_names

    monkeypatch.delenv("PRECIS_DREAM_LENS", raising=False)
    assert _dream_lens_names() == ["sci"]
    monkeypatch.setenv("PRECIS_DREAM_LENS", "sci, art")
    assert _dream_lens_names() == ["sci", "art"]


def test_select_lens_block_process_branch(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Force the process branch: it must return the Disney lens block and
    # never touch the oracle.
    from precis.workers import dream_agent as da

    monkeypatch.setenv("PRECIS_DREAM_PROCESS_PROB", "1")

    def _boom(*a, **kw):  # pragma: no cover — must not be called
        raise AssertionError("oracle draw should be skipped in process branch")

    monkeypatch.setattr(da, "draw_lens_entry", _boom)
    result = da._select_lens_block(store)
    assert result is not None
    block, lens_id = result
    assert "Disney creativity strategy" in block
    assert lens_id.startswith("process:")


def test_select_lens_block_oracle_branch(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from precis.store import ChunkRow, Ref
    from precis.utils.oracle_lens import LensDraw
    from precis.workers import dream_agent as da

    monkeypatch.setenv("PRECIS_DREAM_PROCESS_PROB", "0")
    fake = LensDraw(
        ref=cast(Ref, SimpleNamespace(id=1, slug="scientists", title="Scientists")),
        block=cast(
            ChunkRow,
            SimpleNamespace(
                id=11,
                ord=6,
                text="Take Shannon's stance.",
                meta={"section_path": ["Shannon"]},
            ),
        ),
        from_favoured=True,
    )
    monkeypatch.setattr(da, "draw_lens_entry", lambda *a, **kw: fake)
    result = da._select_lens_block(store)
    assert result is not None
    block, lens_id = result
    assert block.startswith("## This cycle's lens: Shannon")
    assert "Take Shannon's stance." in block
    assert lens_id == "oracle:scientists~6"


def test_apply_lens_unlensed_when_no_oracle(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers import dream_agent as da

    monkeypatch.setenv("PRECIS_DREAM_PROCESS_PROB", "0")
    monkeypatch.setattr(da, "draw_lens_entry", lambda *a, **kw: None)
    out = da._apply_lens("DIRECTIVE", store)
    assert out == ("DIRECTIVE", None)


# ── the dispatch call form: the dream's box is unchanged ─────────────────


def test_dream_box_is_verb_level_and_names_no_precis_tool() -> None:
    from precis.workers import dream_agent as da

    """The dream may write (``create``), retire its own dreams (``destroy``)
    and tag them, so its tool-name deny names no precis tool at all; the box
    is the verb deny plus the ``memory:DREAM`` exemption, which the host
    applies to the legacy verb derived from a ``create``/``destroy`` path."""
    assert not any(t.startswith("mcp__precis__") for t in da._DREAM_DISALLOWED_TOOLS)
    verbs = set(da._DREAM_DENIED_VERBS.split(","))
    assert verbs == {"edit", "delete", "link"}
    assert not verbs & {"put", "tag"}
    assert da._DREAM_EXEMPT_VALUE == "memory:DREAM"
