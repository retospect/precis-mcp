"""Slice-1 todo-tree tests: guards, parent_id wiring, ancestry walk.

Companion to :mod:`test_todo` (the flat surface). Tests here exercise
the additions in the closed todo-tree-plan spec Slice 1:

* ``parent_id`` kwarg on ``put``
* cycle / depth / parent-kind guards
* level-gradient guard (``PRECIS_SOURCE`` source routing)
* walk-on-read ancestry on ``get(id=N)``
* ``status:done`` event emission on ``tag(add=['STATUS:done'])``
"""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.todo import TodoHandler


@pytest.fixture
def handler(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _id_of(resp_body: str) -> int:
    """Parse the created todo's id out of a put-create ack (``created todo td<id> ...`` handle, or the legacy ``id=N`` form)."""
    from tests.conftest import id_of

    return id_of(resp_body)


# ── parent_id wiring ───────────────────────────────────────────────


def test_put_with_parent_id_links_into_tree(handler: TodoHandler) -> None:
    root = handler.put(text="Build the platform.")
    root_id = _id_of(root.body)
    child = handler.put(text="Write the first paper.", parent_id=root_id)
    child_id = _id_of(child.body)
    ref = handler.store.get_ref(kind="todo", id=child_id)
    assert ref is not None and ref.parent_id == root_id


def test_put_under_missing_parent_raises_not_found(handler: TodoHandler) -> None:
    with pytest.raises(NotFound, match="parent todo id="):
        handler.put(text="orphan", parent_id=99999)


def test_put_under_non_todo_parent_rejects(handler: TodoHandler) -> None:
    # The test fixture only has the todo kind handler; use the
    # store to mint a non-todo ref so the parent-kind guard fires.
    other = handler.store.insert_ref(
        kind="memory", slug=None, title="just a memory", meta={}
    )
    with pytest.raises(BadInput, match="not a todo"):
        handler.put(text="bad", parent_id=other.id)


def test_self_parent_is_rejected_via_cycle_guard(handler: TodoHandler) -> None:
    # Direct self-reference is the trivial cycle. We can't create
    # a ref pointing at itself in one put, but we can simulate the
    # re-parent path via the underlying guard.
    from precis.todo import guards as g

    a = handler.put(text="A")
    a_id = _id_of(a.body)
    with pytest.raises(BadInput, match="cannot be its own parent"):
        g.check_no_cycle(handler.store, child_id=a_id, parent_id=a_id)


def test_cycle_via_ancestor_rejects(handler: TodoHandler) -> None:
    from precis.todo import guards as g

    a = handler.put(text="A")
    a_id = _id_of(a.body)
    b = handler.put(text="B", parent_id=a_id)
    b_id = _id_of(b.body)
    # Trying to make A a child of B would create A→B→A.
    with pytest.raises(BadInput, match="cycle"):
        g.check_no_cycle(handler.store, child_id=a_id, parent_id=b_id)


# ── depth wall ─────────────────────────────────────────────────────


def test_depth_wall_rejects_eleventh_level(handler: TodoHandler) -> None:
    """Build a 10-deep chain, then try to add an 11th — must reject."""
    parent_id: int | None = None
    last_id = 0
    for i in range(10):
        resp = handler.put(text=f"level {i}", parent_id=parent_id)
        last_id = _id_of(resp.body)
        parent_id = last_id
    with pytest.raises(BadInput, match="depth limit hit"):
        handler.put(text="too deep", parent_id=last_id)


# ── level-gradient guard ──────────────────────────────────────────


def test_owner_can_create_strategic(handler: TodoHandler) -> None:
    # Default test env has no PRECIS_SOURCE → owner.
    r = handler.put(text="Strategic intent.", meta={"rotation_root": True})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None and ref.meta.get("rotation_root") is True


def test_worker_cannot_create_strategic(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="owner-only"):
        handler.put(text="bad strategic", meta={"rotation_root": True})


# ── strategic auto-run reminder (soft hint) ───────────────────────


def test_has_auto_run_signal_detects_each_form() -> None:
    from precis.todo import guards as g

    assert g.has_auto_run_signal(None, {"llm_tier": "opus"})
    assert g.has_auto_run_signal(["executor:fetch"], None)
    assert g.has_auto_run_signal(None, {"executor": "claude_inproc"})
    assert not g.has_auto_run_signal(None, {})
    assert not g.has_auto_run_signal(None, None)


def test_strategic_lacks_auto_run_predicate() -> None:
    from precis.todo import guards as g

    # strategic with no signal → flagged
    assert g.strategic_lacks_auto_run({"rotation_root": True}, None)
    # strategic that already carries a signal → not flagged
    assert not g.strategic_lacks_auto_run(
        {"rotation_root": True, "llm_tier": "opus"}, None
    )
    assert not g.strategic_lacks_auto_run(
        {"rotation_root": True, "executor": "claude_inproc"}, None
    )
    # non-strategic → never flagged, signal or not
    assert not g.strategic_lacks_auto_run({}, None)
    assert not g.strategic_lacks_auto_run(None, None)


def test_strategic_without_auto_run_emits_reminder(hub: Hub) -> None:
    # The bare fixture builds a handler without going through
    # Handler._register_with, which is what plants self.hub in
    # production. Plant it here so emit_hint reaches the bus.
    handler = TodoHandler(hub=hub)
    handler.hub = hub
    with hub.hints.request():
        handler.put(text="A planner brief.", meta={"rotation_root": True})
        hints = hub.hints.collect()
    topics = {h.topic for h in hints}
    assert "todo.strategic.no_auto_run" in topics


def test_strategic_with_llm_tag_emits_no_reminder(hub: Hub) -> None:
    handler = TodoHandler(hub=hub)
    handler.hub = hub
    with hub.hints.request():
        handler.put(
            text="A live planner.",
            meta={"rotation_root": True, "llm_tier": "opus"},
        )
        hints = hub.hints.collect()
    topics = {h.topic for h in hints}
    assert "todo.strategic.no_auto_run" not in topics


def test_non_strategic_todo_emits_no_reminder(hub: Hub) -> None:
    handler = TodoHandler(hub=hub)
    handler.hub = hub
    with hub.hints.request():
        handler.put(text="just a leaf")
        hints = hub.hints.collect()
    topics = {h.topic for h in hints}
    assert "todo.strategic.no_auto_run" not in topics


def test_worker_can_propose_tactical(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SOURCE", "asa-dreamer")
    r = handler.put(text="proposed", tags=["proposed-tactical"])
    rid = _id_of(r.body)
    tags = {str(t) for t in handler.store.tags_for(rid)}
    assert "proposed-tactical" in tags


def test_worker_cannot_add_strategic_via_tag(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    monkeypatch.setenv("PRECIS_SOURCE", "asa-chatter")
    with pytest.raises(BadInput, match="owner-only"):
        handler.tag(id=rid, meta={"rotation_root": True})


def test_worker_cannot_remove_tactical_tag(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = handler.put(text="tactical", meta={"worker_mintable": False})
    rid = _id_of(r.body)
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="owner-only"):
        handler.tag(id=rid, meta={"worker_mintable": True})


def test_web_source_treated_as_owner(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SOURCE", "web:owner")
    r = handler.put(text="strategic from web", meta={"rotation_root": True})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None and ref.meta.get("rotation_root") is True


def test_worker_cannot_delete_strategic(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = handler.put(text="strategic root", meta={"rotation_root": True})
    rid = _id_of(r.body)
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="owner-only"):
        handler.delete(id=rid)


def test_unknown_source_defaults_to_owner(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typo in PRECIS_SOURCE must not silently demote to worker."""
    monkeypatch.setenv("PRECIS_SOURCE", "asasworker")  # missing dash
    r = handler.put(text="ok", meta={"rotation_root": True})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None and ref.meta.get("rotation_root") is True


# ── tag(meta=...) closed allowlist ─────────────────────────────────


def test_tag_meta_rejects_deliver(handler: TodoHandler) -> None:
    """``deliver`` (push target) must go through put(), not tag()."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(
        BadInput, match=r'cannot be set via create \{"path": "todo/tag"\}'
    ):
        handler.tag(id=rid, meta={"deliver": {"target": "conv:discord/g/c/t"}})


def test_tag_meta_rejects_workspace(handler: TodoHandler) -> None:
    """``workspace`` (the sandbox root) must go through put(), not tag()."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(
        BadInput, match=r'cannot be set via create \{"path": "todo/tag"\}'
    ):
        handler.tag(
            id=rid,
            meta={
                "workspace": {
                    "path": "papers/x",
                    "format": "tex",
                    "entrypoint": "main.tex",
                }
            },
        )


def test_tag_meta_rejects_arbitrary_junk_key(handler: TodoHandler) -> None:
    """An unrecognized meta key is rejected outright, not silently dropped."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(
        BadInput, match=r'cannot be set via create \{"path": "todo/tag"\}'
    ):
        handler.tag(id=rid, meta={"totally_made_up": "value"})


def test_tag_meta_allowlist_keys_still_promote(handler: TodoHandler) -> None:
    """The six allowlisted keys still write through under existing gates."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    handler.tag(id=rid, meta={"rotation_root": True})
    handler.tag(id=rid, meta={"worker_mintable": False})
    handler.tag(id=rid, meta={"llm_tier": "sonnet"})
    handler.tag(id=rid, meta={"schedule": {"cron": "0 * * * *"}})
    handler.tag(id=rid, meta={"llm_select": {"placement": "local"}})
    handler.tag(id=rid, meta={"budget_usd": 8.0})
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta.get("rotation_root") is True
    assert ref.meta.get("worker_mintable") is False
    assert ref.meta.get("llm_tier") == "sonnet"
    assert ref.meta.get("schedule", {}).get("cron") == "0 * * * *"
    assert ref.meta.get("llm_select") == {"placement": "local"}
    assert ref.meta.get("budget_usd") == 8.0


def test_tag_meta_budget_usd_rejects_non_numeric(handler: TodoHandler) -> None:
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(BadInput, match="must be a number"):
        handler.tag(id=rid, meta={"budget_usd": "lots"})


def test_tag_meta_budget_usd_rejects_negative(handler: TodoHandler) -> None:
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(BadInput, match="must be >= 0"):
        handler.tag(id=rid, meta={"budget_usd": -1.0})


# ── meta.fix.check — the code todo's prod-check line (td570413) ──────


def test_tag_meta_fix_check_writes_a_parsed_line(handler: TodoHandler) -> None:
    """``meta={'fix': {'check': '<line>'}}`` is how a check line lands on
    a code todo — the gripe_autoclose pass reads it back verbatim."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    handler.tag(id=rid, meta={"fix": {"check": 'read todo 1 contains "x"'}})
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["fix"]["check"] == 'read todo 1 contains "x"'


def test_tag_meta_fix_check_refuses_an_unparsed_line(handler: TodoHandler) -> None:
    """A line the closed grammar rejects is refused at write time, same
    as ``edit(kind='gripe', mode='fix', args={'check': …})`` does."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(BadInput, match="does not parse"):
        handler.tag(id=rid, meta={"fix": {"check": "frobnicate the refs"}})


def test_tag_meta_fix_rejects_unknown_fix_keys(handler: TodoHandler) -> None:
    """``fix`` is a closed bag — the landed sha lives in the ``landed:``
    comment, not in meta."""
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    with pytest.raises(BadInput, match="only carries 'check'"):
        handler.tag(id=rid, meta={"fix": {"landed": "abc1234"}})
    with pytest.raises(BadInput, match="must be a dict"):
        handler.tag(id=rid, meta={"fix": "not a dict"})


def test_tag_meta_fix_check_none_clears(handler: TodoHandler) -> None:
    r = handler.put(text="a leaf")
    rid = _id_of(r.body)
    handler.tag(id=rid, meta={"fix": {"check": 'read todo 1 contains "x"'}})
    handler.tag(id=rid, meta={"fix": {"check": None}})
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["fix"]["check"] is None


def test_put_meta_fix_check_validated_on_create(handler: TodoHandler) -> None:
    """The create path runs the same grammar check — a malformed line
    refuses rather than landing silently in meta."""
    with pytest.raises(BadInput, match="does not parse"):
        handler.put(text="a leaf", meta={"fix": {"check": "bogus line"}})
    r = handler.put(text="a leaf", meta={"fix": {"check": "count gripe >= 1"}})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["fix"]["check"] == "count gripe >= 1"


# ── meta.tier enum (todo-surface-naming, approved 2026-09-06) ──────


def _meta_of(handler: TodoHandler, rid: int) -> dict:
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    return ref.meta or {}


def test_put_tier_strategic_stores_facet_booleans(handler: TodoHandler) -> None:
    """``tier='strategic'`` persists as the facet booleans; the enum key
    itself never lands in storage."""
    r = handler.put(text="root", meta={"tier": "strategic"})
    meta = _meta_of(handler, _id_of(r.body))
    assert meta.get("rotation_root") is True
    assert meta.get("worker_mintable") is True
    assert "tier" not in meta


def test_put_tier_tactical_stores_facet_booleans(handler: TodoHandler) -> None:
    r = handler.put(text="tactical", meta={"tier": "tactical"})
    meta = _meta_of(handler, _id_of(r.body))
    assert meta.get("rotation_root") is False
    assert meta.get("worker_mintable") is False
    assert "tier" not in meta


def test_tag_tier_subtask_demotes_a_tactical(handler: TodoHandler) -> None:
    """Demotion overwrites both facets explicitly — a former tactical
    becomes an ordinary worker-mintable subtask."""
    r = handler.put(text="tactical", meta={"tier": "tactical"})
    rid = _id_of(r.body)
    handler.tag(id=rid, meta={"tier": "subtask"})
    meta = _meta_of(handler, rid)
    assert meta.get("rotation_root") is False
    assert meta.get("worker_mintable") is True


def test_worker_cannot_set_tier_strategic(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tier spelling rides the same owner-only gate as the raw
    booleans — a worker source is rejected identically."""
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="owner-only"):
        handler.put(text="sneaky root", meta={"tier": "strategic"})


def test_tier_unknown_value_rejected_with_options(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="not a valid tier"):
        handler.put(text="typo", meta={"tier": "strateg"})


def test_tier_recurring_rejected_with_schedule_hint(handler: TodoHandler) -> None:
    """``recurring`` is derived from ``meta.schedule`` presence, never a
    settable tier — the rejection teaches that."""
    with pytest.raises(BadInput, match="derived from"):
        handler.put(text="cron-ish", meta={"tier": "recurring"})


def test_tier_conflicts_with_explicit_facet_key(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="conflicts with explicit facet"):
        handler.put(
            text="both spellings",
            meta={"tier": "strategic", "rotation_root": True},
        )


# ── meta.llm_select (structured selection) ─────────────────


def test_llm_select_accepts_a_valid_subset(handler: TodoHandler) -> None:
    r = handler.put(
        text="planner brief",
        meta={
            "llm_tier": "opus",
            "llm_select": {
                "placement": "cloud",
                "thinking": True,
                "effort": "high",
                "temperature": 0.7,
            },
        },
    )
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta.get("llm_select") == {
        "placement": "cloud",
        "thinking": True,
        "effort": "high",
        "temperature": 0.7,
    }


def test_llm_select_accepts_a_partial_subset(handler: TodoHandler) -> None:
    """Every key is independently optional — a single knob is enough."""
    r = handler.put(
        text="planner brief",
        meta={"llm_tier": "opus", "llm_select": {"placement": "local"}},
    )
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta.get("llm_select") == {"placement": "local"}


def test_llm_select_rejects_non_dict(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="must be a dict"):
        handler.put(
            text="planner brief", meta={"llm_tier": "opus", "llm_select": "local"}
        )


def test_llm_select_rejects_unknown_key(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="unknown"):
        handler.put(
            text="planner brief",
            meta={"llm_tier": "opus", "llm_select": {"bogus": "value"}},
        )


def test_llm_select_rejects_bad_placement(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="unknown placement"):
        handler.put(
            text="planner brief",
            meta={"llm_tier": "opus", "llm_select": {"placement": "moon"}},
        )


def test_llm_select_rejects_bad_effort(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="unknown effort"):
        handler.put(
            text="planner brief",
            meta={"llm_tier": "opus", "llm_select": {"effort": "extreme"}},
        )


def test_llm_select_rejects_non_bool_thinking(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="thinking must be a bool"):
        handler.put(
            text="planner brief",
            meta={"llm_tier": "opus", "llm_select": {"thinking": "yes"}},
        )


def test_llm_select_rejects_out_of_range_temperature(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="out of range"):
        handler.put(
            text="planner brief",
            meta={"llm_tier": "opus", "llm_select": {"temperature": 3.5}},
        )


def test_llm_select_rejects_non_numeric_temperature(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="temperature must be a number"):
        handler.put(
            text="planner brief",
            meta={"llm_tier": "opus", "llm_select": {"temperature": "hot"}},
        )


# ── meta.rung (roadmap rung — "no number, no rung") ───────────────


def _rung(**overrides: object) -> dict:
    base: dict = {
        "pathway": "qu161906",
        "consumes": [
            {"capability": "qu1", "key": "positional_accuracy_nm", "value": 6.0}
        ],
        "produces": [
            {
                "capability": "qu2",
                "key": "cycle_time_s",
                "value": 0.5,
                "evidence": ["fi42"],
            }
        ],
    }
    base.update(overrides)
    return base


def test_rung_valid_shape_accepted_on_put(handler: TodoHandler) -> None:
    r = handler.put(text="rung: place one tile", meta={"rung": _rung()})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta.get("rung") == _rung()


def test_rung_produces_with_empty_evidence_refused(handler: TodoHandler) -> None:
    """Acceptance criterion 4 of bootstrap-roadmap-quest.md: a produced
    number with no citation is refused, and the message names the rule."""
    produces = [
        {"capability": "qu2", "key": "cycle_time_s", "value": 0.5, "evidence": []}
    ]
    with pytest.raises(BadInput, match="no number, no rung"):
        handler.put(text="rung", meta={"rung": _rung(produces=produces)})


def test_rung_produces_without_evidence_key_refused(handler: TodoHandler) -> None:
    produces = [{"capability": "qu2", "key": "cycle_time_s", "value": 0.5}]
    with pytest.raises(BadInput, match="no number, no rung"):
        handler.put(text="rung", meta={"rung": _rung(produces=produces)})


def test_rung_produces_with_prose_evidence_refused(handler: TodoHandler) -> None:
    """Evidence must be a HANDLE, not any non-empty string.

    Without this, ``evidence=['trust me']`` satisfies "no number, no rung"
    while citing nothing — the gate would be decorative. ``is_well_formed``
    parses against the real kind-code registry, so prose is rejected without
    hard-coding ``fi`` (a number cited to a paper is legitimate).
    """
    produces = [
        {
            "capability": "qu2",
            "key": "cycle_time_s",
            "value": 0.5,
            "evidence": ["trust me"],
        }
    ]
    with pytest.raises(BadInput, match="must be handles"):
        handler.put(text="rung", meta={"rung": _rung(produces=produces)})


def test_rung_produces_accepts_a_non_finding_handle(handler: TodoHandler) -> None:
    """The gate is "traceable", not "is a finding" — a paper handle passes."""
    produces = [
        {
            "capability": "qu2",
            "key": "cycle_time_s",
            "value": 0.5,
            "evidence": ["pa347475"],
        }
    ]
    r = handler.put(text="rung", meta={"rung": _rung(produces=produces)})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["rung"]["produces"][0]["evidence"] == ["pa347475"]


def test_rung_consumes_without_evidence_accepted(handler: TodoHandler) -> None:
    """``consumes`` entries are requirements, not claims — no evidence."""
    r = handler.put(text="rung", meta={"rung": _rung(produces=[])})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["rung"]["consumes"][0] == {
        "capability": "qu1",
        "key": "positional_accuracy_nm",
        "value": 6.0,
    }


def test_rung_consumes_with_evidence_key_refused(handler: TodoHandler) -> None:
    consumes = [{"capability": "qu1", "key": "k", "value": 1.0, "evidence": ["fi1"]}]
    with pytest.raises(BadInput, match="unknown"):
        handler.put(text="rung", meta={"rung": _rung(consumes=consumes)})


def test_rung_rejects_non_quest_pathway(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="pathway"):
        handler.put(text="rung", meta={"rung": _rung(pathway="td12")})


def test_rung_rejects_non_numeric_value(handler: TodoHandler) -> None:
    consumes = [{"capability": "qu1", "key": "k", "value": "six"}]
    with pytest.raises(BadInput, match="value must be a number"):
        handler.put(text="rung", meta={"rung": _rung(consumes=consumes)})


def test_rung_promotable_via_tag(handler: TodoHandler) -> None:
    """A rung's ``produces`` is updated on completion via ``tag(meta=)``
    without a re-put — ``rung`` is on ``TAG_META_ALLOWED_KEYS`` and the
    same evidence gate runs on that path."""
    r = handler.put(text="rung", meta={"rung": _rung(produces=[])})
    rid = _id_of(r.body)
    handler.tag(id=rid, meta={"rung": _rung()})
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["rung"]["produces"][0]["evidence"] == ["fi42"]
    bad = [{"capability": "qu2", "key": "cycle_time_s", "value": 0.5, "evidence": []}]
    with pytest.raises(BadInput, match="no number, no rung"):
        handler.tag(id=rid, meta={"rung": _rung(produces=bad)})


def test_rung_benign_required_accepted(handler: TodoHandler) -> None:
    """bootstrap-roadmap-quest.md Residual 1: ``benign: 'required'`` is the
    upward-only terminal-rung override and must be storable."""
    r = handler.put(text="rung", meta={"rung": _rung(benign="required")})
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta["rung"]["benign"] == "required"


def test_rung_benign_bool_rejected(handler: TodoHandler) -> None:
    """Only the string ``'required'`` has meaning — a bool is not it."""
    with pytest.raises(BadInput, match="unknown value"):
        handler.put(text="rung", meta={"rung": _rung(benign=True)})


def test_rung_benign_optional_rejected(handler: TodoHandler) -> None:
    """There is no downward override — ``'optional'`` is not a real value."""
    with pytest.raises(BadInput, match="unknown value"):
        handler.put(text="rung", meta={"rung": _rung(benign="optional")})


def test_rung_unknown_top_level_key_names_sorted_allowed_set(
    handler: TodoHandler,
) -> None:
    """The unknown-key rejection names the sorted allowed set — and now
    that ``benign`` joined ``_RUNG_ALLOWED_KEYS`` it appears in the list."""
    with pytest.raises(
        BadInput,
        match=r"allowed keys are \[benign, consumes, pathway, produces\]",
    ):
        handler.put(text="rung", meta={"rung": _rung(bogus="nope")})


# ── ancestry walk-on-read ─────────────────────────────────────────


def test_get_root_has_no_ancestry_section(handler: TodoHandler) -> None:
    r = handler.put(text="root")
    rid = _id_of(r.body)
    out = handler.get(id=rid)
    assert "Ancestry:" not in out.body


def test_get_descendant_includes_ancestry(handler: TodoHandler) -> None:
    root = handler.put(text="Vision: long horizon plan.")
    root_id = _id_of(root.body)
    mid = handler.put(text="Tactical: focused workstream.", parent_id=root_id)
    mid_id = _id_of(mid.body)
    leaf = handler.put(text="Draft setup paragraph.", parent_id=mid_id)
    leaf_id = _id_of(leaf.body)
    out = handler.get(id=leaf_id)
    assert "Ancestry:" in out.body
    assert f"td{root_id}" in out.body
    assert f"td{mid_id}" in out.body
    assert f"td{leaf_id}" in out.body


# ── status:done event emission ────────────────────────────────────


def test_marking_done_writes_ref_event(handler: TodoHandler) -> None:
    r = handler.put(text="something to do")
    rid = _id_of(r.body)
    before = handler.store.events_for(rid)
    assert not [e for e in before if e.event == "status:done"]
    handler.tag(id=rid, add=["STATUS:done"])
    after = handler.store.events_for(rid)
    done_events = [e for e in after if e.event == "status:done"]
    assert len(done_events) == 1
    assert done_events[0].source in ("cli", "user")  # default owner


def test_done_event_carries_caller_source(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    r = handler.put(text="leaf")
    rid = _id_of(r.body)
    # Worker-sourced STATUS:done requires an artifact under the todo
    # (see check_status_done_artifact). Mint a succeeded child job so
    # the guard is satisfied and the test exercises only the event
    # logging it cares about.
    from precis.store.types import Tag

    job = handler.store.insert_ref(kind="job", slug=None, title="dummy", parent_id=rid)
    handler.store.add_tag(
        job.id,
        Tag.parse_strict("STATUS:succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    handler.tag(id=rid, add=["STATUS:done"])
    events = [e for e in handler.store.events_for(rid) if e.event == "status:done"]
    assert events and events[0].source == "asa-worker"


@pytest.mark.parametrize("output_kind", ["memory", "draft"])
def test_worker_done_accepts_linked_mesh_output(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch, output_kind: str
) -> None:
    store = handler.store
    todo = _id_of(handler.put(text="Write a section").body)
    other = _id_of(handler.put(text="Unrelated task").body)
    if output_kind == "memory":
        memory = store.insert_ref(kind="memory", slug=None, title="Section")
        target = f"me{memory.id}"
    else:
        draft, _ = store.drafts.create_draft(
            name="mesh-output", title="Document", project_ref_id=todo
        )
        chunk = store.drafts.add_chunks(
            ref_id=draft.id, chunk_kind="paragraph", text="Section", at={"last": True}
        )[0]
        target = chunk.dc

    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    handler.link(id=other, target=target, rel="derived-into")
    with pytest.raises(BadInput, match="no artifact found"):
        handler.tag(id=todo, add=["STATUS:done"])

    handler.link(id=todo, target=target, rel="derived-into")
    handler.tag(id=todo, add=["STATUS:done"])


# ── put-create ack mentions parent ────────────────────────────────


def test_put_ack_mentions_parent(handler: TodoHandler) -> None:
    root = handler.put(text="root")
    rid = _id_of(root.body)
    child = handler.put(text="child", parent_id=rid)
    assert f"under td{rid}" in child.body


def test_put_without_parent_has_no_under_phrase(handler: TodoHandler) -> None:
    r = handler.put(text="bare")
    assert "under #" not in r.body


# ── reparent via reserved link(rel='parent') ──────────────────────


def test_reparent_via_link_moves_under_new_parent(handler: TodoHandler) -> None:
    a = handler.put(text="root A")
    a_id = _id_of(a.body)
    b = handler.put(text="root B")
    b_id = _id_of(b.body)
    leaf = handler.put(text="leaf", parent_id=a_id)
    leaf_id = _id_of(leaf.body)
    resp = handler.link(id=leaf_id, target=f"todo:{b_id}", rel="parent")
    assert f"under td{b_id}" in resp.body
    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None and ref.parent_id == b_id


def test_reparent_remove_detaches_to_root(handler: TodoHandler) -> None:
    root = handler.put(text="root")
    root_id = _id_of(root.body)
    child = handler.put(text="child", parent_id=root_id)
    child_id = _id_of(child.body)
    resp = handler.link(id=child_id, rel="parent", mode="remove")
    assert "detached" in resp.body
    ref = handler.store.get_ref(kind="todo", id=child_id)
    assert ref is not None and ref.parent_id is None


def test_reparent_rejects_cycle(handler: TodoHandler) -> None:
    a = handler.put(text="A")
    a_id = _id_of(a.body)
    b = handler.put(text="B", parent_id=a_id)
    b_id = _id_of(b.body)
    # Moving A under its own descendant B would create A→B→A.
    with pytest.raises(BadInput, match="cycle"):
        handler.link(id=a_id, target=f"todo:{b_id}", rel="parent")


def test_reparent_rejects_subtree_depth_overflow(handler: TodoHandler) -> None:
    """A 2-deep subtree can't move under a parent at depth 9."""
    # Build a chain to depth 8 (root=0 .. depth 8 = 9 nodes).
    parent_id: int | None = None
    deep_id = 0
    for i in range(9):
        resp = handler.put(text=f"chain {i}", parent_id=parent_id)
        deep_id = _id_of(resp.body)
        parent_id = deep_id
    # A subtree of height 1 (parent + one child).
    top = handler.put(text="movable top")
    top_id = _id_of(top.body)
    handler.put(text="movable child", parent_id=top_id)
    # depth(deep)=8, +1 for top, +1 for its child = 10 >= MAX_DEPTH.
    with pytest.raises(BadInput, match="move rejected"):
        handler.link(id=top_id, target=f"todo:{deep_id}", rel="parent")


def test_reparent_owner_only_guard(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    strat = handler.put(text="strategic", meta={"rotation_root": True})
    strat_id = _id_of(strat.body)
    dest = handler.put(text="dest")
    dest_id = _id_of(dest.body)
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="owner-only"):
        handler.link(id=strat_id, target=f"todo:{dest_id}", rel="parent")


def test_reparent_remove_with_wrong_current_parent_rejects(
    handler: TodoHandler,
) -> None:
    a = handler.put(text="A")
    a_id = _id_of(a.body)
    b = handler.put(text="B")
    b_id = _id_of(b.body)
    child = handler.put(text="child", parent_id=a_id)
    child_id = _id_of(child.body)
    with pytest.raises(BadInput, match="not parented under"):
        handler.link(id=child_id, target=f"todo:{b_id}", rel="parent", mode="remove")


def test_parent_edge_round_trips_in_links_view(handler: TodoHandler) -> None:
    root = handler.put(text="root")
    root_id = _id_of(root.body)
    child = handler.put(text="child", parent_id=root_id)
    child_id = _id_of(child.body)
    out = handler.get(id=child_id, view="links")
    assert "## parent" in out.body
    assert f"todo:{root_id}" in out.body
    assert "(parent)" in out.body


def test_non_parent_relation_still_stores_a_link(handler: TodoHandler) -> None:
    a = handler.put(text="A")
    a_id = _id_of(a.body)
    b = handler.put(text="B")
    b_id = _id_of(b.body)
    handler.link(id=a_id, target=f"todo:{b_id}", rel="related-to")
    out = handler.get(id=a_id, view="links")
    assert "related-to" in out.body
    # The stored link must not have leaked into the parent column.
    ref = handler.store.get_ref(kind="todo", id=a_id)
    assert ref is not None and ref.parent_id is None


# ── edit: in-place text rewrite ────────────────────────────────────


def test_edit_replaces_text_in_place(handler: TodoHandler) -> None:
    t = handler.put(text="Draft the spec.")
    tid = _id_of(t.body)
    handler.edit(id=tid, mode="replace", text="Draft the v2 spec.")
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None and ref.title == "Draft the v2 spec."


def test_edit_keeps_tree_position_and_links(handler: TodoHandler) -> None:
    root = handler.put(text="root")
    root_id = _id_of(root.body)
    child = handler.put(text="child", parent_id=root_id)
    child_id = _id_of(child.body)
    handler.edit(id=child_id, mode="replace", text="renamed child")
    ref = handler.store.get_ref(kind="todo", id=child_id)
    # Same id, same parent — edit is a rewrite, not a delete + re-put.
    assert ref is not None
    assert ref.title == "renamed child"
    assert ref.parent_id == root_id


def test_edit_rejects_blank_and_bad_mode(handler: TodoHandler) -> None:
    t = handler.put(text="something")
    tid = _id_of(t.body)
    with pytest.raises(BadInput, match="requires text"):
        handler.edit(id=tid, mode="replace", text="   ")
    with pytest.raises(BadInput, match="only supports mode='replace'"):
        handler.edit(id=tid, mode="append", text="x")


def test_put_parented_llm_tier_none_opts_out_of_dispatch(
    handler: TodoHandler,
) -> None:
    """gr474987: meta={"llm_tier": None} on a parented put parks the leaf.

    The key is absent (not stored null) and the opus default is not stamped.
    """
    parent = _id_of(handler.put(text="parent").body)
    r = handler.put(text="parked child", meta={"llm_tier": None}, parent_id=parent)
    ref = handler.store.get_ref(kind="todo", id=_id_of(r.body))
    assert ref is not None
    assert "llm_tier" not in ref.meta
    assert "stamped" not in r.body
    # control: without the opt-out the parented default still arms opus
    r2 = handler.put(text="armed child", parent_id=parent)
    ref2 = handler.store.get_ref(kind="todo", id=_id_of(r2.body))
    assert ref2 is not None and ref2.meta.get("llm_tier") == "opus"


def test_links_view_of_kind_filters_neighbours(handler: TodoHandler, hub: Hub) -> None:
    """gr472990 case b: ``args={'of_kind': K}`` keeps only links whose other
    endpoint is a ref of kind K, in both directions, parent edge included."""
    root_id = _id_of(handler.put(text="root").body)
    a_id = _id_of(handler.put(text="A", parent_id=root_id).body)
    b_id = _id_of(handler.put(text="B").body)
    from precis.handlers.gripe import GripeHandler

    g_id = _id_of(GripeHandler(hub=hub).put(text="a gripe").body)
    handler.link(id=a_id, target=f"todo:{b_id}", rel="related-to")
    handler.link(id=a_id, target=f"gripe:{g_id}", rel="related-to")

    out = handler.get(id=a_id, view="links", of_kind="gripe").body
    assert "(kind=gripe)" in out
    assert f"gripe:{g_id}" in out or f"gr{g_id}" in out
    assert f"todo:{b_id}" not in out and f"td{b_id}" not in out
    assert "## parent" not in out  # parent is a todo

    out = handler.get(id=a_id, view="links", of_kind="todo").body
    assert "## parent" in out
    assert f"gripe:{g_id}" not in out and f"gr{g_id}" not in out

    out = handler.get(id=a_id, view="links", of_kind="pathway").body
    assert "(no links to kind 'pathway')" in out


def test_links_view_rel_filters_relation(handler: TodoHandler, hub: Hub) -> None:
    """gr514335: ``args={'rel': R}`` keeps only links of relation R —
    the same narrowing draft's links view already offered, extended to
    numeric-ref kinds (a hot ref's unfiltered graph runs to hundreds of
    KB). An unknown rel is refused by ``validate_relation``."""
    a_id = _id_of(handler.put(text="A").body)
    b_id = _id_of(handler.put(text="B").body)
    c_id = _id_of(handler.put(text="C").body)
    handler.link(id=a_id, target=f"todo:{b_id}", rel="related-to")
    handler.link(id=a_id, target=f"todo:{c_id}", rel="see-also")

    out = handler.get(id=a_id, view="links", rel="see-also").body
    assert "(rel=see-also)" in out
    assert f"todo:{c_id}" in out or f"td{c_id}" in out
    assert f"todo:{b_id}" not in out and f"td{b_id}" not in out

    out = handler.get(id=a_id, view="links", rel="cites").body
    assert "(no links matching rel='cites')" in out
