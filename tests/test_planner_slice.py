"""Tests for the planner-coroutine slice: meta.llm_tier guards, dispatch
pickup, prompt builder, and the three guardrails.

The actual ``claude -p`` spawn is mocked via ``PRECIS_CLAUDE_BIN``
pointing at a stub script — exercised in ``test_claude_inproc.py``.
This file covers the surfaces the planner relies on without
shelling out.
"""

from __future__ import annotations

import re

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.todo import TodoHandler
from precis.store import Store
from precis.store.types import Tag
from precis.workers import planner_guardrails
from precis.workers.planner_prompt import (
    _build_skill_index,
    _build_system_prompt,
    _build_user_prompt,
    _load_ref_body,
    _render_ancestry_toon,
)


@pytest.fixture
def handler(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _id_of(body: str) -> int:
    match = re.search(r'"id": (\d+)', body)
    assert match is not None, body
    return int(match[1])


# ── meta.llm_tier / executor:* tag guards ──────────────────────────


def test_put_accepts_known_llm_models(handler: TodoHandler) -> None:
    """The sanctioned planner tiers pass the closed-vocab guard."""
    for model in ["opus", "sonnet", "haiku", "local"]:
        r = handler.put(text=f"{model} task", meta={"llm_tier": model})
        assert '"id": ' in r.body


def test_put_rejects_unknown_llm_model(handler: TodoHandler) -> None:
    """Typos and unknown models reject at write time, not silently."""
    with pytest.raises(BadInput, match="llm_tier"):
        handler.put(text="bad model", meta={"llm_tier": "opos"})


def test_tag_rejects_unknown_llm_model(handler: TodoHandler) -> None:
    """Same closed-vocab discipline applies on tag(meta=...)."""
    r = handler.put(text="task")
    rid = _id_of(r.body)
    with pytest.raises(BadInput, match="llm_tier"):
        handler.tag(id=rid, meta={"llm_tier": "gpt-5"})


# ── dispatch picks up meta.llm_tier-set todos ──────────────────────


def test_dispatch_picks_up_llm_tagged_todo(handler: TodoHandler, store: Store) -> None:
    """A meta.llm_tier-set leaf is dispatchable without meta.executor."""
    from precis.workers.dispatch import _candidate_parent_ids

    r = handler.put(text="dispatchable", meta={"llm_tier": "sonnet"})
    rid = _id_of(r.body)
    ids = _candidate_parent_ids(store, limit=10)
    assert rid in ids


def test_dispatch_skips_llm_tagged_with_open_child(
    handler: TodoHandler, store: Store
) -> None:
    """Parent with a live (open) child todo yields — coroutine pattern."""
    from precis.workers.dispatch import _candidate_parent_ids

    parent = handler.put(text="parent", meta={"llm_tier": "opus"})
    parent_id = _id_of(parent.body)
    # First sweep: parent is a candidate.
    assert parent_id in _candidate_parent_ids(store, limit=10)
    # Spawn a child.
    handler.put(text="child", parent_id=parent_id, meta={"llm_tier": "sonnet"})
    # Now parent yields — child is the candidate, parent is not.
    ids = _candidate_parent_ids(store, limit=10)
    assert parent_id not in ids


def test_dispatch_re_picks_up_after_children_done(
    handler: TodoHandler, store: Store
) -> None:
    """When all open children resolve, parent re-becomes a candidate."""
    from precis.workers.dispatch import _candidate_parent_ids

    parent = handler.put(text="parent", meta={"llm_tier": "opus"})
    parent_id = _id_of(parent.body)
    child = handler.put(text="child", parent_id=parent_id, meta={"llm_tier": "sonnet"})
    child_id = _id_of(child.body)
    # Parent yields.
    assert parent_id not in _candidate_parent_ids(store, limit=10)
    # Child resolves.
    handler.tag(id=child_id, add=["STATUS:done"])
    # Parent re-becomes candidate.
    assert parent_id in _candidate_parent_ids(store, limit=10)


def test_dispatch_skips_untagged_todos(handler: TodoHandler, store: Store) -> None:
    """No meta.llm_tier, no executor:*, no meta.executor → not dispatchable."""
    from precis.workers.dispatch import _candidate_parent_ids

    r = handler.put(text="ordinary doable, not auto-run")
    rid = _id_of(r.body)
    ids = _candidate_parent_ids(store, limit=10)
    assert rid not in ids


def test_dispatch_skips_with_halt_reason(handler: TodoHandler, store: Store) -> None:
    """``halt:cost-cap`` blocks dispatch the same as bare halt."""
    from precis.workers.dispatch import _candidate_parent_ids

    r = handler.put(text="halted", meta={"llm_tier": "sonnet"})
    rid = _id_of(r.body)
    store.add_tag(rid, Tag.open("halt:cost-cap"), set_by="system")
    ids = _candidate_parent_ids(store, limit=10)
    assert rid not in ids


# ── prompt builder ─────────────────────────────────────────────────


def test_system_prompt_contains_pinned_skill_and_index() -> None:
    """Cached layer carries precis-todo-tree-help + the skill index header."""
    out = _build_system_prompt(store=None)
    assert "Available skills" in out
    # Pinned skill header line.
    assert "precis-todo-tree-help" in out
    # Planner contract section header.
    assert "Planner contract" in out


def test_system_prompt_states_no_shell_container_host_access() -> None:
    """gr333433: the cached system prompt must tell the tick, explicitly,
    that it has no shell/container/host access and must never claim to
    have performed a physical or external action — the contract line a
    prod incident showed was missing (a tick claimed to have "verified
    the runtime is a fresh docker container" and "wrote /data/hello.txt"
    on a todo it had no capability to execute, then self-tagged
    STATUS:done with zero child jobs spawned)."""
    out = _build_system_prompt(store=None)
    assert "no shell, container, or host access" in out
    assert "never assert it happened" in out
    assert "verdict: halt" in out
    assert "halt-class: blocked" in out
    assert "blocked-on: executor-capability" in out


def test_skill_index_lists_active_skill_slugs() -> None:
    """The boot index lists active skill **slugs**, not their summaries.

    It used to emit `slug — summary` per skill: 22,409 chars, 42% of a system
    prompt that was itself 98.6% of the tick payload. Summaries moved behind
    `get(kind='skill', id=...)`, which the index header already pointed at.
    Budget + shape are pinned in tests/test_planner_prompt_budget.py.
    """
    out = _build_skill_index(store=None)
    assert "precis-todo-tree-help" in out
    assert "precis-decomposition-help" in out
    # A skill with no `summary:` front-matter is still not advertised.
    from precis.handlers.skill import _load_skills_map
    from precis.utils.skill_common import parse_frontmatter

    undocumented = [
        slug
        for slug, raw in _load_skills_map().items()
        if not (parse_frontmatter(raw).summary or "").strip()
    ]
    for slug in undocumented:
        assert slug not in out, f"undocumented skill leaked into the index: {slug}"


def test_ancestry_toon_renders_chain() -> None:
    """TOON list with id, title, from for each ancestor level."""
    chain = [
        {"id": 100, "title": "Strategic root", "level": "strategic"},
        {"id": 420, "title": "Tactical work", "level": "tactical"},
        {"id": 6647, "title": "Leaf", "level": "subtask"},
    ]
    out = _render_ancestry_toon(chain, leaf_id=6647)
    assert "ancestry: [3]{id,title,from}" in out
    assert "#100,Strategic root,owner" in out
    assert "#420,Tactical work,owner" in out
    assert "#6647,Leaf,planner" in out


def test_ancestry_toon_handles_root_self() -> None:
    """Root leaf renders the single-level chain correctly."""
    chain = [{"id": 7, "title": "Just me", "level": None}]
    out = _render_ancestry_toon(chain, leaf_id=7)
    assert "ancestry: [1]" in out


# ── body loading (the brief lives in refs.title) ──────────────────


def test_load_ref_body_reads_todo_title(handler: TodoHandler, store: Store) -> None:
    """A todo's brief lives in refs.title — _load_ref_body must return it.

    Regression for the brief-blindness bug: todos emit no body chunk, so
    reading only ``chunks`` handed the planner an empty body.
    """
    brief = (
        "NOx to Ammonia\n\n"
        + "Build a tightly coupled DFT-operando-MS design loop. " * 40
    )
    r = handler.put(text=brief, meta={"llm_tier": "opus"})
    rid = _id_of(r.body)
    body = _load_ref_body(store, rid)
    assert "tightly coupled DFT-operando-MS design loop" in body


def test_user_prompt_body_not_empty_for_todo(
    handler: TodoHandler, store: Store
) -> None:
    """The ## Body section of the planner prompt carries the real brief."""
    r = handler.put(
        text="NOx to Ammonia\n\nThe real brief is long and very specific.",
        meta={"llm_tier": "opus"},
    )
    rid = _id_of(r.body)
    user = _build_user_prompt(store, ref_id=rid, model="opus")
    assert "## Body" in user
    body_section = user.split("## Body", 1)[1]
    assert "The real brief is long and very specific." in body_section
    assert "(empty)" not in body_section


def test_load_ref_body_excludes_tag_overflow(
    handler: TodoHandler, store: Store
) -> None:
    """The planner's own overflowed ask-user question (a tag_overflow
    chunk on the ref) must NOT be read back as part of the brief."""
    r = handler.put(text="Genuine brief text here.", meta={"llm_tier": "opus"})
    rid = _id_of(r.body)
    with store.pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
                "VALUES (%s, 0, 'tag_overflow', %s, '{}'::jsonb)",
                (rid, "ask-user: Body is empty — what shape should this take?"),
            )
    body = _load_ref_body(store, rid)
    assert "Genuine brief text here." in body
    assert "Body is empty" not in body


# ── guardrails ────────────────────────────────────────────────────


def test_guardrails_allow_fresh_parent(handler: TodoHandler, store: Store) -> None:
    """A brand-new meta.llm_tier-set parent passes all three checks."""
    r = handler.put(text="fresh", meta={"llm_tier": "sonnet"})
    rid = _id_of(r.body)
    verdict = planner_guardrails.check_parent(store, parent_ref_id=rid)
    assert verdict.allow is True


def test_guardrails_halt_on_tick_cap(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once tick_count >= PRECIS_MAX_TICKS, parent gets halt:tick-cap."""
    monkeypatch.setenv("PRECIS_MAX_TICKS", "3")
    r = handler.put(text="prone-to-loop", meta={"llm_tier": "sonnet"})
    rid = _id_of(r.body)
    # Push tick count to the cap.
    for _ in range(3):
        planner_guardrails.bump_tick_count(store, rid)
    verdict = planner_guardrails.check_parent(store, parent_ref_id=rid)
    assert verdict.allow is False
    assert verdict.halt_tag == "halt:tick-cap"
    # Tag landed on the ref.
    from precis.workers.dispatch import _candidate_parent_ids

    assert rid not in _candidate_parent_ids(store, limit=10)


def _log_spend(
    store: Store, ref_id: int | None, cost: float, *, billed: float | None = None
) -> None:
    """Record spend in ``llm_call_log`` — the ledger the caps actually read.

    These tests used to hand-write ``meta={'cost_usd': ...}`` onto a job ref
    instead. That field was never written by any production code path, so the
    fixture invented the data the assertion then verified: the caps read $0.00
    in prod and never fired, while the suite stayed green. Seed the real
    ledger, or the test proves nothing.

    ``billed`` stamps ``billed_usd`` directly; ``None`` leaves the pre-0272
    shape (NULL — the daily ceiling falls back to ``cost_usd``).
    """
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO llm_call_log "
            "(source, transport, model, cost_usd, billed_usd, ref_id) "
            "VALUES ('plan_tick', 'claude_agent', 'claude-opus-5-5', %s, %s, %s)",
            (cost, billed, ref_id),
        )
        conn.commit()


def test_guardrails_halt_on_cost_cap(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When logged spend for the todo >= cap, parent gets halt:cost-cap."""
    monkeypatch.setenv("PRECIS_MAX_TODO_USD", "1.0")
    r = handler.put(text="expensive parent", meta={"llm_tier": "opus"})
    rid = _id_of(r.body)
    _log_spend(store, rid, 1.5)
    verdict = planner_guardrails.check_parent(store, parent_ref_id=rid)
    assert verdict.allow is False
    assert verdict.halt_tag == "halt:cost-cap"


def test_guardrails_skip_on_daily_ceiling(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When daily billed cost >= PRECIS_DAILY_COST_CEILING, dispatch is
    paused (but the parent is NOT individually halted — round-wide pause).

    The ceiling sums ``billed_usd`` (gr549279): the first spend below has
    a nominal ``cost_usd`` of $10 — over the $5 ceiling — but billed $0
    (a subscription ``claude_p`` burst), so dispatch proceeds; the second
    bills real dollars and trips it.

    Setup: keep the per-todo and per-tree caps loose, push global cost
    against a DIFFERENT parent so the parent-under-test has $0 of its own
    cost and only the daily-ceiling branch fires.
    """
    monkeypatch.setenv("PRECIS_DAILY_COST_CEILING", "5.0")
    monkeypatch.setenv("PRECIS_MAX_TODO_USD", "1000.0")
    monkeypatch.setenv("PRECIS_MAX_TREE_USD", "1000.0")
    other = handler.put(text="big spender", meta={"llm_tier": "opus"})
    _log_spend(store, _id_of(other.body), 10.0, billed=0.0)
    r = handler.put(text="cheap parent", meta={"llm_tier": "sonnet"})
    rid = _id_of(r.body)
    # gr549279: nominal $10 is over the $5 ceiling but billed $0 is not —
    # a subscription claude_p burst must not pause dispatch.
    verdict = planner_guardrails.check_parent(store, parent_ref_id=rid)
    assert verdict.allow is True
    # Billed spend over the ceiling pauses dispatch — and the parent is
    # NOT individually halted (round-wide pause).
    _log_spend(store, _id_of(other.body), 6.0, billed=6.0)
    verdict = planner_guardrails.check_parent(store, parent_ref_id=rid)
    assert verdict.allow is False
    # No per-parent halt: the global ceiling is round-scoped.
    assert verdict.halt_tag is None


def test_generated_child_defaults_to_llm_opus_root_does_not(
    handler: TodoHandler, store: Store
) -> None:
    """A parented (generated) todo auto-gets meta.llm_tier=.opus. → dispatchable; a
    deliberately-created root does not (keeps the no-auto-run reminder)."""
    from precis.workers.dispatch import _candidate_parent_ids

    root = _id_of(handler.put(text="deliberate root").body)
    child = _id_of(handler.put(text="generated child", parent_id=root).body)
    ids = _candidate_parent_ids(store, limit=50)
    assert child in ids  # parented → auto llm_tier=opus → runs
    assert root not in ids  # root → no default → not auto-run


def test_llm_tier_stamp_announced_in_create_ack(handler: TodoHandler) -> None:
    """The parented-write default arms billed compute — the create ack must
    say so (a write receipt states consequential state the server added; a
    silent stamp is a surprising side effect). An explicit tier, and a
    root create, stay unannounced."""
    root = _id_of(handler.put(text="deliberate root").body)

    stamped = handler.put(text="generated child", parent_id=root)
    assert "llm_tier='opus' stamped" in stamped.body
    assert "llm_tier" in stamped.body

    explicit = handler.put(
        text="explicit tier child", parent_id=root, meta={"llm_tier": "haiku"}
    )
    assert "stamped" not in explicit.body

    plain_root = handler.put(text="another root")
    assert "stamped" not in plain_root.body


def test_parented_auto_check_leaf_exempt_from_llm_tier_default(
    handler: TodoHandler, store: Store
) -> None:
    """gr311333: a parented ``meta.auto_check`` leaf must NOT get the
    auto-``llm_tier='opus'`` stamp — it's meant to sit inert until its
    evaluator resolves it, not become a ``plan_tick`` dispatch candidate
    (which would both defeat the parking and silently bill opus)."""
    from precis.workers.dispatch import _candidate_parent_ids

    root = _id_of(handler.put(text="deliberate root").body)
    leaf = _id_of(
        handler.put(
            text="[auto] wait for something",
            parent_id=root,
            meta={
                "auto_check": {"type": "time_past", "at": "2099-01-01T00:00:00+00:00"}
            },
        ).body
    )
    ref = store.get_ref(kind="todo", id=leaf)
    assert ref is not None
    assert "llm_tier" not in ref.meta
    ids = _candidate_parent_ids(store, limit=50)
    assert leaf not in ids  # parked auto_check leaf → never auto-dispatched


def test_user_prompt_surfaces_anchor_chunk(hub: Hub, store: Store) -> None:
    """A change-request todo with meta.anchor='dc<id>' must put the
    anchored chunk's text in the agent's prompt — so it acts on that
    chunk instead of yielding ask-user 'which paragraph?' (the
    see-chunk-0 loop)."""
    from precis.handlers.draft import DraftHandler

    draft = DraftHandler(hub=hub)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    draft.put(id="d1", title="T", project=proj)
    dref = store.get_ref(kind="draft", id="d1")
    assert dref is not None
    title_h = store.drafts.reading_order(dref.id)[0].handle
    draft.put(
        id="d1",
        chunk_kind="paragraph",
        text="The quick brown fox paragraph to remove.",
        at={"after": title_h},
    )
    para_h = next(
        c.handle
        for c in store.drafts.reading_order(dref.id)
        if c.text.startswith("The quick")
    )
    todo = store.insert_ref(kind="todo", slug=None, title="remove this paragraph")
    store.stamp_ref_meta(todo.id, {"anchor": para_h})

    prompt = _build_user_prompt(store, ref_id=todo.id, model="opus")
    assert para_h in prompt
    assert "The quick brown fox paragraph to remove." in prompt
    assert "Act on THIS chunk" in prompt


def test_planner_prompt_carries_fisheye_ring_on_anchor(
    hub: Hub, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persona-threads Level-1: an anchored section gets a fisheye+1hop block — its
    reference ring (here a cited paper) — that the planner otherwise lacks.
    Default-ON; PRECIS_PLANNER_FISHEYE=0 removes it."""
    from precis.handlers.draft import DraftHandler

    monkeypatch.delenv("PRECIS_PLANNER_FISHEYE", raising=False)  # default-ON
    paper = store.insert_ref(kind="paper", slug="ringpaper", title="A Ring Paper")
    draft = DraftHandler(hub=hub)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    draft.put(id="d1", title="T", project=proj)
    dref = store.get_ref(kind="draft", id="d1")
    assert dref is not None
    title_h = store.drafts.reading_order(dref.id)[0].handle
    draft.put(
        id="d1",
        chunk_kind="paragraph",
        text=f"This section builds on paper:{paper.id}.",
        at={"after": title_h},
    )
    para = next(
        c
        for c in store.drafts.reading_order(dref.id)
        if c.text.startswith("This section")
    )
    todo = store.insert_ref(kind="todo", slug=None, title="review section")
    store.stamp_ref_meta(todo.id, {"anchor": para.handle})

    prompt = _build_user_prompt(store, ref_id=todo.id, model="opus")
    assert "## Fisheye" in prompt
    assert "ringpaper" in prompt  # the ring resolved the cited paper

    monkeypatch.setenv("PRECIS_PLANNER_FISHEYE", "0")
    assert "## Fisheye" not in _build_user_prompt(store, ref_id=todo.id, model="opus")


def test_user_prompt_anchor_missing_chunk(hub: Hub, store: Store) -> None:
    """An anchor pointing at a nonexistent chunk tells the agent to ask a
    grounded question, not guess."""
    todo = store.insert_ref(kind="todo", slug=None, title="fix it")
    store.stamp_ref_meta(todo.id, {"anchor": "dc999999"})
    prompt = _build_user_prompt(store, ref_id=todo.id, model="opus")
    assert "dc999999" in prompt and "no longer exists" in prompt


def test_anchor_block_lists_linked_connections(hub: Hub, store: Store) -> None:
    """The anchor block feeds the agent what's linked to the chunk
    (provenance / dream-memories), so it works with the context."""
    from precis.handlers.draft import DraftHandler

    draft = DraftHandler(hub=hub)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    draft.put(id="d2", title="T", project=proj)
    dref = store.get_ref(kind="draft", id="d2")
    assert dref is not None
    title_h = store.drafts.reading_order(dref.id)[0].handle
    draft.put(
        id="d2",
        chunk_kind="paragraph",
        text="A claim to support.",
        at={"after": title_h},
    )
    para = next(
        c for c in store.drafts.reading_order(dref.id) if c.text.startswith("A claim")
    )
    mem = store.insert_ref(kind="memory", slug=None, title="Supporting evidence")
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO links (src_ref_id, src_chunk_id, dst_ref_id, relation, set_by) "
            "VALUES (%s, %s, %s, 'derived-from', 'agent')",
            (dref.id, para.chunk_id, mem.id),
        )
    todo = store.insert_ref(kind="todo", slug=None, title="support this claim")
    store.stamp_ref_meta(todo.id, {"anchor": para.handle})

    prompt = _build_user_prompt(store, ref_id=todo.id, model="opus")
    assert "Linked to this chunk" in prompt
    assert f"memory:{mem.id}" in prompt and "Supporting evidence" in prompt


# ── draft identity surfaced in the planner prompt ──────────────────


def test_draft_identity_in_user_prompt(handler: TodoHandler, store: Store) -> None:
    """A todo whose project owns a draft (via the draft-of link on the
    project root) surfaces 'You are editing draft …' — even from a child,
    resolved by walking parents up to the linked root."""
    from precis.handlers.draft import DraftHandler

    proj = handler.put(text="Write the CO2 paper.", meta={"rotation_root": True})
    pid = _id_of(proj.body)
    DraftHandler(hub=Hub(store=store)).put(
        id="co2draft", title="CO2 in MOFs", project=pid
    )
    child = handler.put(text="tighten the intro", parent_id=pid)
    cid = _id_of(child.body)

    prompt = _build_user_prompt(store, ref_id=cid, model="opus")
    assert "## Draft" in prompt
    assert "CO2 in MOFs" in prompt
    assert "id=co2draft" in prompt


def test_no_draft_identity_without_draft(handler: TodoHandler, store: Store) -> None:
    t = handler.put(text="a plain todo with no draft")
    prompt = _build_user_prompt(store, ref_id=_id_of(t.body), model="opus")
    assert "## Draft" not in prompt


def test_glossary_block_lists_active_abbrevs(
    handler: TodoHandler, store: Store
) -> None:
    """The editor prompt proactively lists the draft's active abbreviations
    (short + long) so the agent writes with the established vocabulary."""
    from precis.handlers.draft import DraftHandler

    proj = handler.put(text="Write the CO2 paper.", meta={"rotation_root": True})
    pid = _id_of(proj.body)
    dh = DraftHandler(hub=Hub(store=store))
    dh.put(id="co2draft", title="CO2 in MOFs", project=pid)
    dh.put(
        id="co2draft",
        chunk_kind="term",
        text="metal-organic framework",
        meta={"short": "MOF"},
    )
    child = handler.put(text="tighten the intro", parent_id=pid)

    prompt = _build_user_prompt(store, ref_id=_id_of(child.body), model="opus")
    assert "## Glossary" in prompt
    assert "glossary: [1]{short,long,handle}" in prompt  # TOON header
    assert "MOF,metal-organic framework," in prompt  # TOON row
    assert '"chunk_kind": "term"' in prompt  # define-new hint


def test_no_glossary_block_when_no_terms(handler: TodoHandler, store: Store) -> None:
    """A draft with no glossary terms emits no Glossary block."""
    from precis.handlers.draft import DraftHandler

    proj = handler.put(text="Write the CO2 paper.", meta={"rotation_root": True})
    pid = _id_of(proj.body)
    DraftHandler(hub=Hub(store=store)).put(id="co2draft2", title="CO2", project=pid)
    child = handler.put(text="tighten the intro", parent_id=pid)
    prompt = _build_user_prompt(store, ref_id=_id_of(child.body), model="opus")
    assert "## Glossary" not in prompt
