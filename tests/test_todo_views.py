"""Slice-1 todo-tree view tests: roots, strategic, tree, doable,
waiting, blocked, ask-user.

Each view is exercised through ``TodoHandler.search`` / ``TodoHandler.get``
so the test verifies both the renderer (``_todo_views``) and the
handler-side dispatch wiring.
"""

from __future__ import annotations

import ast
import re
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.handlers.todo import TodoHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.workers.job_types.run_slice import _generator_close


@pytest.fixture
def handler(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _id_of(body: str) -> int:
    from tests.conftest import id_of

    return id_of(body)


def _denonce(body: str) -> str:
    from tests.conftest import denonce

    return denonce(body)


# ── view='roots' ──────────────────────────────────────────────────


def test_roots_empty_state(handler: TodoHandler) -> None:
    out = handler.search(view="roots")
    assert "no strategic todos yet" in out.body


def test_roots_lists_one_strategic(handler: TodoHandler) -> None:
    r = handler.put(text="Build the platform.", meta={"rotation_root": True})
    rid = _id_of(r.body)
    out = handler.search(view="roots")
    assert f"td{rid}" in out.body
    assert "Build the platform." in out.body


def test_roots_shows_next_pick_marker(handler: TodoHandler) -> None:
    a = handler.put(text="A strategic.", meta={"rotation_root": True})
    a_id = _id_of(a.body)
    # An open leaf under A → A is "active" → marked next pick.
    handler.put(text="A leaf to do.", parent_id=a_id)
    out = handler.search(view="roots")
    assert "← next pick" in out.body


# ── view='strategic' ──────────────────────────────────────────────


def test_strategic_lists_tacticals_under_root(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    tac = handler.put(
        text="Tactical work.", parent_id=root_id, meta={"worker_mintable": False}
    )
    tac_id = _id_of(tac.body)
    handler.put(text="leaf 1", parent_id=tac_id)
    handler.put(text="leaf 2", parent_id=tac_id)
    out = handler.search(view="strategic")
    assert f"td{root_id}" in out.body
    assert f"td{tac_id}" in out.body
    # 2 leaves, both open → 2/2 open
    assert "[2/2 open]" in out.body


# ── view='tree' ───────────────────────────────────────────────────


def test_tree_renders_descendants(handler: TodoHandler) -> None:
    root = handler.put(text="Root.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    child = handler.put(text="Child A.", parent_id=root_id)
    child_id = _id_of(child.body)
    grand = handler.put(text="Grand A.", parent_id=child_id)
    grand_id = _id_of(grand.body)
    out = handler.get(id=root_id, view="tree")
    assert "Root." in out.body
    assert "Child A." in out.body
    assert "Grand A." in out.body
    assert f"td{root_id}" in out.body
    assert f"td{child_id}" in out.body
    assert f"td{grand_id}" in out.body


def test_tree_renders_status_icons(handler: TodoHandler) -> None:
    root = handler.put(text="Root.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    done = handler.put(text="Done leaf.", parent_id=root_id)
    done_id = _id_of(done.body)
    handler.tag(id=done_id, add=["STATUS:done"])
    out = handler.get(id=root_id, view="tree")
    # ``✓`` is the done icon per the plan's tree render.
    assert "✓" in out.body


# ── view='doable' ─────────────────────────────────────────────────


def test_doable_lists_open_leaf(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    leaf = handler.put(text="A doable thing.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    out = handler.search(view="doable")
    assert "A doable thing." in out.body
    assert f"td{leaf_id}" in out.body


def test_doable_header_singular_leaf(handler: TodoHandler) -> None:
    """1 doable leaf → singular 'leaf', not the 'leafves' typo."""
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="Only one.", parent_id=root_id)
    out = handler.search(view="doable")
    assert "# 1 doable leaf" in out.body
    assert "leafves" not in out.body


def test_doable_header_plural_leaves(handler: TodoHandler) -> None:
    """2+ doable leaves → 'leaves', not the 'leafves' typo."""
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="First.", parent_id=root_id)
    handler.put(text="Second.", parent_id=root_id)
    out = handler.search(view="doable")
    assert "# 2 doable leaves" in out.body
    assert "leafves" not in out.body


def test_doable_skips_done_leaves(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    leaf = handler.put(text="Already done.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    handler.tag(id=leaf_id, add=["STATUS:done"])
    out = handler.search(view="doable")
    assert "Already done." not in out.body


def test_doable_skips_waiting_leaves(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    leaf = handler.put(
        text="Waiting on reviewer.",
        parent_id=root_id,
        tags=["waiting-for:reviewer"],
    )
    out = handler.search(view="doable")
    assert "Waiting on reviewer." not in out.body
    _ = leaf  # silence unused


def test_doable_skips_plan_control_nodes(handler: TodoHandler) -> None:
    """A gate / loop / generator / phase node is evaluated by the plan tick,
    never worked: listing one as a claimable leaf invites "mark it done",
    which opens the gate early (gr559623). A plain task beside it stays."""
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    held = handler.put(text="Resume DBOWN on the ninth.", parent_id=root_id)
    held_id = _id_of(held.body)
    gate = handler.put(
        text="not before 2026-11-09Z",
        parent_id=held_id,
        meta={
            "gate": {"kind": "not-before", "args": {"ts": "2026-11-09T00:00:00Z"}},
            "llm_tier": None,
        },
    )
    gate_id = _id_of(gate.body)
    handler.put(
        text="A phase that closes itself.",
        parent_id=root_id,
        meta={"auto_close": True, "llm_tier": None},
    )
    plain = handler.put(text="A plain task.", parent_id=root_id)
    plain_id = _id_of(plain.body)
    out = handler.search(view="doable")
    assert f"td{gate_id}" not in out.body
    assert "not before 2026-11-09Z" not in out.body
    assert "A phase that closes itself." not in out.body
    assert f"td{plain_id}" in out.body


def test_doable_skips_paused_subtree(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    branch = handler.put(text="A paused branch.", parent_id=root_id)
    branch_id = _id_of(branch.body)
    handler.tag(id=branch_id, add=["STATUS:paused"])
    leaf = handler.put(text="Under a pause.", parent_id=branch_id)
    out = handler.search(view="doable")
    assert "Under a pause." not in out.body
    _ = leaf


def test_doable_skips_blocked_by_open_target(runtime_with_store: PrecisRuntime) -> None:
    handler = runtime_with_store.hub.handler_for("todo")
    assert isinstance(handler, TodoHandler)
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    blocker = handler.put(text="Blocker leaf.", parent_id=root_id)
    blocker_id = _id_of(blocker.body)
    leaf = handler.put(text="Downstream leaf.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    assert "Downstream leaf." in handler.search(view="doable").body
    # Replay the generator brief's link recipe with IDs from the put receipts.
    brief = "\n".join(_generator_close(root_id))
    example = re.search(r"`(link\([^`]+\))`", brief)
    assert example is not None
    call = ast.parse(
        example[1]
        .replace("<waiting id>", str(leaf_id))
        .replace("<prerequisite id>", str(blocker_id)),
        mode="eval",
    ).body
    assert isinstance(call, ast.Call)
    assert isinstance(call.func, ast.Name)
    assert call.func.id == "link"
    kwargs = {
        kw.arg: ast.literal_eval(kw.value) for kw in call.keywords if kw.arg is not None
    }
    assert kwargs["kind"] == "todo"
    assert kwargs["id"] == f"td{leaf_id}"
    runtime_with_store.dispatch("link", kwargs)
    out = handler.search(view="doable")
    assert "Downstream leaf." not in out.body
    # Marking the blocker done unblocks the downstream leaf.
    handler.tag(id=blocker_id, add=["STATUS:done"])
    out2 = handler.search(view="doable")
    assert "Downstream leaf." in out2.body


def test_doable_under_subtree_filter(handler: TodoHandler) -> None:
    root_a = handler.put(text="Strategic A.", meta={"rotation_root": True})
    root_a_id = _id_of(root_a.body)
    root_b = handler.put(text="Strategic B.", meta={"rotation_root": True})
    root_b_id = _id_of(root_b.body)
    leaf_a = handler.put(text="A leaf.", parent_id=root_a_id)
    leaf_b = handler.put(text="B leaf.", parent_id=root_b_id)
    _ = leaf_a, leaf_b
    out = handler.search(view="doable", args={"under": root_a_id})
    assert "A leaf." in out.body
    assert "B leaf." not in out.body


@pytest.mark.parametrize("spelling", ["args", "kwarg"])
def test_doable_under_via_search_verb(
    runtime_with_store: Any, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """gr461375: the ``search`` verb itself must forward ``args={'under': N}``
    (it used to drop it, returning unrelated leaves); ``under=N`` too."""
    from precis.tools import core

    rt = runtime_with_store
    monkeypatch.setattr(core, "_get_runtime", lambda: rt)
    h = rt.hub.handler_for("todo")
    root_a_id = _id_of(h.put(text="Strategic A.", meta={"rotation_root": True}).body)
    h.put(text="A1 leaf.", parent_id=root_a_id)
    root_b_id = _id_of(h.put(text="Strategic B.", meta={"rotation_root": True}).body)
    h.put(text="B1 leaf.", parent_id=root_b_id)
    extra: dict[str, Any] = (
        {"args": {"under": root_a_id}} if spelling == "args" else {"under": root_a_id}
    )
    out = core.search(kind="todo", view="doable", **extra)
    body = out if isinstance(out, str) else str(out)
    assert "A1 leaf." in body
    assert "B1 leaf." not in body


def test_doable_honours_tags(handler: TodoHandler) -> None:
    """gr568264: view='doable' applies tags= to the leaf set instead of
    accepting and dropping it."""
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    tagged = handler.put(text="Tagged leaf.", parent_id=root_id, tags=["spec:alpha"])
    untagged = handler.put(text="Untagged leaf.", parent_id=root_id)
    tagged_id = _id_of(tagged.body)
    untagged_id = _id_of(untagged.body)
    out = handler.search(view="doable", tags=["spec:alpha"])
    assert "Tagged leaf." in out.body
    assert f"td{tagged_id}" in out.body
    assert "Untagged leaf." not in out.body
    assert f"td{untagged_id}" not in out.body


def test_doable_tags_negation(handler: TodoHandler) -> None:
    """gr568354 grammar reaches the doable view: '!tag' excludes."""
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="Tagged leaf.", parent_id=root_id, tags=["spec:alpha"])
    handler.put(text="Untagged leaf.", parent_id=root_id)
    out = handler.search(view="doable", tags=["!spec:alpha"])
    assert "Untagged leaf." in out.body
    assert "Tagged leaf." not in out.body


def test_doable_tags_compose_with_under(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="Tagged leaf.", parent_id=root_id, tags=["spec:alpha"])
    handler.put(text="Untagged leaf.", parent_id=root_id)
    out = handler.search(view="doable", args={"under": root_id}, tags=["spec:alpha"])
    assert "Tagged leaf." in out.body
    assert "Untagged leaf." not in out.body


def test_doable_tags_no_match(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="A leaf.", parent_id=root_id)
    out = handler.search(view="doable", tags=["spec:no-such"])
    assert "no doable leaves" in out.body


def test_doable_tags_bare_bang_refused(handler: TodoHandler) -> None:
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="negates exactly one tag"):
        handler.search(view="doable", tags=["!"])


def _mem(hub: Hub, title: str) -> int:
    """Mint one memory ref; returns its ref_id."""
    from precis.cli.memory import SPACE_TAG, _created_id
    from precis.handlers.memory import MemoryHandler

    r = MemoryHandler(hub=hub).put(text="spec body", title=title, tags=[SPACE_TAG])
    return _created_id(r)


def test_doable_under_memory_resolves_plan_of(
    handler: TodoHandler, hub: Hub, store: Store
) -> None:
    """gr568264: a memory handle in under= scopes to the plan-of todo's
    subtree — the "next doable slice in programme X" recipe."""
    spec = _mem(hub, "Spec alpha")
    plan_id = _id_of(handler.put(text="Alpha plan root.").body)
    handler.put(text="Alpha leaf.", parent_id=plan_id)
    store.add_link(src_ref_id=plan_id, dst_ref_id=spec, relation="plan-of")
    other_id = _id_of(handler.put(text="Other root.").body)
    handler.put(text="Other leaf.", parent_id=other_id)
    out = handler.search(view="doable", args={"under": f"me{spec}"})
    assert "Alpha leaf." in out.body
    assert "Other leaf." not in out.body


def test_doable_under_memory_unions_part_of_spec_roots(
    handler: TodoHandler, hub: Hub, store: Store
) -> None:
    """A programme root unions its own plan-of todo with every part-of
    spec root's plan-of todo."""
    programme = _mem(hub, "Kinetics programme")
    spec = _mem(hub, "Spec beta")
    store.add_link(src_ref_id=spec, dst_ref_id=programme, relation="part-of")
    plan_p = _id_of(handler.put(text="Programme plan.").body)
    handler.put(text="P leaf.", parent_id=plan_p)
    store.add_link(src_ref_id=plan_p, dst_ref_id=programme, relation="plan-of")
    plan_s = _id_of(handler.put(text="Spec plan.").body)
    handler.put(text="S leaf.", parent_id=plan_s)
    store.add_link(src_ref_id=plan_s, dst_ref_id=spec, relation="plan-of")
    stray = _id_of(handler.put(text="Stray root.").body)
    handler.put(text="Stray leaf.", parent_id=stray)
    out = handler.search(view="doable", args={"under": f"me{programme}"})
    assert "P leaf." in out.body
    assert "S leaf." in out.body
    assert "Stray leaf." not in out.body


def test_doable_under_todo_handle_still_scopes_one_subtree(
    handler: TodoHandler,
) -> None:
    root_a = _id_of(handler.put(text="Strategic A.").body)
    handler.put(text="A leaf.", parent_id=root_a)
    root_b = _id_of(handler.put(text="Strategic B.").body)
    handler.put(text="B leaf.", parent_id=root_b)
    out = handler.search(view="doable", args={"under": f"td{root_a}"})
    assert "A leaf." in out.body
    assert "B leaf." not in out.body


def test_doable_under_memory_without_plan_of_refused(
    handler: TodoHandler, hub: Hub
) -> None:
    from precis.errors import BadInput

    spec = _mem(hub, "Spec orphan")
    with pytest.raises(BadInput, match="no plan-of todos"):
        handler.search(view="doable", args={"under": f"me{spec}"})


def test_doable_under_wrong_kind_refused(handler: TodoHandler, hub: Hub) -> None:
    from precis.errors import BadInput
    from tests._refs import insert_gripe

    gid = insert_gripe(handler.store, "Not a todo or memory").id
    with pytest.raises(BadInput, match="a todo id or a memory handle"):
        handler.search(view="doable", args={"under": f"gr{gid}"})


# ── scope= subtree filter (gr817804) ──────────────────────────────


def test_scope_narrows_q_search_to_the_todo_subtree(
    handler: TodoHandler,
) -> None:
    """gr817804: ``scope='td<N>'`` narrows a q= search to that todo's
    ``parent_id`` subtree — the per-kind ``scope=<handle>`` spelling the
    slim schema advertises on every kind."""
    root_a = _id_of(handler.put(text="Strategic A.").body)
    handler.put(text="quokka needle A", parent_id=root_a)
    root_b = _id_of(handler.put(text="Strategic B.").body)
    handler.put(text="quokka needle B", parent_id=root_b)
    out = handler.search(q="quokka needle", mode="lexical", scope=f"td{root_a}")
    assert "needle A" in out.body
    assert "needle B" not in out.body


def test_scope_int_and_nested_args_spellings(handler: TodoHandler) -> None:
    root = _id_of(handler.put(text="Strategic.").body)
    handler.put(text="quokka leaf", parent_id=root)
    other = _id_of(handler.put(text="Other.").body)
    handler.put(text="quokka stray", parent_id=other)
    for scope in (root, f"td{root}", f"todo:{root}"):
        out = handler.search(q="quokka", mode="lexical", scope=scope)
        assert "quokka leaf" in out.body, scope
        assert "quokka stray" not in out.body, scope
    out = handler.search(q="quokka", mode="lexical", args={"scope": root})
    assert "quokka leaf" in out.body
    assert "quokka stray" not in out.body


def test_scope_memory_handle_unions_plan_of_subtrees(
    handler: TodoHandler, hub: Hub, store: Store
) -> None:
    """A memory scope unions the ``plan-of`` todo subtrees hanging off
    it — the same resolution ``view='doable'``'s ``under=`` runs."""
    spec = _mem(hub, "Spec scope")
    plan_id = _id_of(handler.put(text="Plan root.").body)
    handler.put(text="quokka plan leaf", parent_id=plan_id)
    store.add_link(src_ref_id=plan_id, dst_ref_id=spec, relation="plan-of")
    stray = _id_of(handler.put(text="Stray root.").body)
    handler.put(text="quokka stray leaf", parent_id=stray)
    out = handler.search(q="quokka", mode="lexical", scope=f"me{spec}")
    assert "quokka plan leaf" in out.body
    assert "quokka stray leaf" not in out.body


def test_scope_dead_or_non_todo_root_refused(handler: TodoHandler) -> None:
    from precis.errors import NotFound

    root = _id_of(handler.put(text="Strategic.").body)
    handler.delete(id=root, reason="done")
    with pytest.raises(NotFound):
        handler.search(q="quokka", mode="lexical", scope=root)


def test_scope_on_doable_folds_to_under(handler: TodoHandler) -> None:
    """``view='doable'``'s own subtree scope is ``under=`` — ``scope=``
    is the same narrowing spelled the slim-schema way."""
    root_a = _id_of(handler.put(text="Strategic A.").body)
    handler.put(text="A leaf.", parent_id=root_a)
    root_b = _id_of(handler.put(text="Strategic B.").body)
    handler.put(text="B leaf.", parent_id=root_b)
    out = handler.search(view="doable", scope=f"td{root_a}")
    assert "A leaf." in out.body
    assert "B leaf." not in out.body


def test_scope_and_under_together_refused(handler: TodoHandler) -> None:
    from precis.errors import BadInput

    root = _id_of(handler.put(text="Strategic.").body)
    with pytest.raises(BadInput, match="pass one"):
        handler.search(view="doable", scope=f"td{root}", under=root)


def test_scope_on_a_view_without_a_subtree_channel_refused(
    handler: TodoHandler,
) -> None:
    """The status renderers have no ref-id channel — refuse rather
    than silently widening to every live todo."""
    from precis.errors import BadInput

    root = _id_of(handler.put(text="Strategic.").body)
    with pytest.raises(BadInput, match="scope= is not supported"):
        handler.search(view="active", scope=f"td{root}")


def test_scope_conflict_between_dict_q_and_args(handler: TodoHandler) -> None:
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="q=.*args=.*disagree"):
        handler.search(q='{"scope": "td1"}', args={"scope": "td2"})


def test_scope_wrong_kind_names_the_expected_refs(handler: TodoHandler) -> None:
    from precis.errors import BadInput
    from tests._refs import insert_gripe

    gid = insert_gripe(handler.store, "Not a todo or memory").id
    with pytest.raises(BadInput, match="scope='gr.*is a gripe ref"):
        handler.search(q="quokka", mode="lexical", scope=f"gr{gid}")


def test_scope_with_count_view_counts_only_the_subtree(
    handler: TodoHandler,
) -> None:
    root_a = _id_of(handler.put(text="Strategic A.").body)
    handler.put(text="Leaf A.", parent_id=root_a)
    root_b = _id_of(handler.put(text="Strategic B.").body)
    handler.put(text="Leaf B.", parent_id=root_b)
    out = handler.search(view="count", scope=f"td{root_a}")
    assert out.body.startswith("# 2 todo"), out.body


def test_scope_survives_the_dispatch_gate(runtime_with_store: Any) -> None:
    """The gripe's exact shape through the ``search`` verb: ``scope=``
    is a slim-schema param, so dispatch used to refuse it before the
    handler ever ran — now the subtree filter applies."""
    rt = runtime_with_store
    h = rt.hub.handler_for("todo")
    root_a = _id_of(h.put(text="Strategic A.").body)
    h.put(text="quokka needle A", parent_id=root_a)
    root_b = _id_of(h.put(text="Strategic B.").body)
    h.put(text="quokka needle B", parent_id=root_b)
    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "todo",
            "q": "quokka needle",
            "mode": "lexical",
            "scope": f"td{root_a}",
            "page_size": 3,
            "page": 1,
        },
    )
    assert not is_error, body
    assert "needle A" in body
    assert "needle B" not in body


@pytest.mark.parametrize("view", ["index", "flat"])
def test_scope_filters_flat_rows_before_limit(
    runtime_with_store: Any, view: str
) -> None:
    rt = runtime_with_store
    handler = rt.hub.handler_for("todo")
    root = _id_of(handler.put(text="Scoped root.").body)
    handler.put(text="Reto ruling answer inside", parent_id=root)
    handler.put(text="Reto ruling answer outside one")
    handler.put(text="Reto ruling answer outside two")
    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "todo",
            "q": "Reto ruling answer",
            "scope": f"td{root}",
            "view": view,
            "page_size": 2,
            "page": 1,
        },
    )
    assert not is_error, body
    assert "answer inside" in body
    assert "answer outside" not in body


# ── q={'under': N} misroute (gr678249) ─────────────────────────────


def test_doable_q_dict_under_folds_to_args(handler: TodoHandler) -> None:
    """gr678249: ``q={'under': N}`` on view='doable' used to drop the
    filter silently and return the global queue. The dict reads as a
    misrouted args= — the subtree scope applies and the reading is
    announced."""
    root_a_id = _id_of(
        handler.put(text="Strategic A.", meta={"rotation_root": True}).body
    )
    handler.put(text="A leaf.", parent_id=root_a_id)
    root_b_id = _id_of(
        handler.put(text="Strategic B.", meta={"rotation_root": True}).body
    )
    handler.put(text="B leaf.", parent_id=root_b_id)
    q_dict: Any = {"under": root_a_id}
    out = handler.search(view="doable", q=q_dict)
    assert out.body.startswith(f"interpreted: q={{'under': {root_a_id}}}")
    assert "A leaf." in out.body
    assert "B leaf." not in out.body


def test_doable_q_json_string_under_folds_to_args(handler: TodoHandler) -> None:
    """The wire shape: ``_coerce_str_arg`` re-serializes a dict q= to
    the JSON string before dispatch — it decodes to the same reading."""
    root_a_id = _id_of(
        handler.put(text="Strategic A.", meta={"rotation_root": True}).body
    )
    handler.put(text="A leaf.", parent_id=root_a_id)
    root_b_id = _id_of(
        handler.put(text="Strategic B.", meta={"rotation_root": True}).body
    )
    handler.put(text="B leaf.", parent_id=root_b_id)
    out = handler.search(view="doable", q=f'{{"under": {root_a_id}}}')
    assert "interpreted:" in out.body
    assert "A leaf." in out.body
    assert "B leaf." not in out.body


def test_doable_under_via_q_dict_search_verb(
    runtime_with_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr678249's exact repro through the ``search`` verb itself — the
    dict q= arrives re-serialized and still scopes the subtree."""
    from precis.tools import core

    rt = runtime_with_store
    monkeypatch.setattr(core, "_get_runtime", lambda: rt)
    h = rt.hub.handler_for("todo")
    root_a_id = _id_of(h.put(text="Strategic A.", meta={"rotation_root": True}).body)
    h.put(text="A1 leaf.", parent_id=root_a_id)
    root_b_id = _id_of(h.put(text="Strategic B.", meta={"rotation_root": True}).body)
    h.put(text="B1 leaf.", parent_id=root_b_id)
    out = core.search(kind="todo", view="doable", q={"under": root_a_id})
    body = out if isinstance(out, str) else str(out)
    assert "A1 leaf." in body
    assert "B1 leaf." not in body


def test_doable_q_dict_unknown_key_refused(handler: TodoHandler) -> None:
    """A q= dict key that is no declared args= key refuses like a
    nested args= key — no silent drop."""
    from precis.errors import BadInput

    q_dict: Any = {"bogus": 1}
    with pytest.raises(BadInput, match="not accepted by todo.search"):
        handler.search(view="doable", q=q_dict)


def test_doable_q_dict_and_args_under_disagree(handler: TodoHandler) -> None:
    from precis.errors import BadInput

    q_dict: Any = {"under": 1}
    with pytest.raises(BadInput, match="disagree"):
        handler.search(view="doable", q=q_dict, args={"under": 2})


def test_args_under_on_non_doable_view_refused(handler: TodoHandler) -> None:
    """``args={'under': N}`` on a view that never read it used to be
    dropped silently — refuse like the under= kwarg already does."""
    from precis.errors import BadInput

    for view in ("active", None):
        with pytest.raises(BadInput, match="requires view='doable'"):
            handler.search(view=view, args={"under": 1})


def test_q_dict_under_on_non_doable_view_refused(handler: TodoHandler) -> None:
    """``q={'under': N}`` folds to args= first, so a non-doable view
    gets the same refusal as the args= spelling."""
    from precis.errors import BadInput

    q_dict: Any = {"under": 1}
    with pytest.raises(BadInput, match="requires view='doable'"):
        handler.search(view="active", q=q_dict)


# ── view='waiting' ────────────────────────────────────────────────


def test_waiting_shows_tagged_leaves(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(
        text="Wait on reviewer feedback.",
        parent_id=root_id,
        tags=["waiting-for:reviewer-tanaka"],
    )
    out = handler.search(view="waiting")
    assert "Wait on reviewer feedback." in out.body
    assert "waiting-for:reviewer-tanaka" in out.body


def test_waiting_drops_closed_leaves(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="Still waiting.", parent_id=root_id, tags=["waiting-for:reto"])
    done = handler.put(text="Answered.", parent_id=root_id, tags=["waiting-for:reto"])
    handler.tag(id=_id_of(done.body), add=["STATUS:done"])

    out = handler.search(view="waiting")

    assert "Still waiting." in out.body
    assert "Answered." not in out.body


# ── view='blocked' ────────────────────────────────────────────────


def test_blocked_lists_only_actively_blocked(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    blocker = handler.put(text="Blocker.", parent_id=root_id)
    blocker_id = _id_of(blocker.body)
    leaf = handler.put(text="Blocked leaf.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    handler.link(id=leaf_id, target=f"todo:{blocker_id}", rel="blocked-by")
    out = handler.search(view="blocked")
    assert "Blocked leaf." in out.body
    # Resolving the blocker should drop the leaf from the view.
    handler.tag(id=blocker_id, add=["STATUS:done"])
    out2 = handler.search(view="blocked")
    assert "Blocked leaf." not in out2.body


def test_blocked_includes_status_blocked_without_a_link(
    handler: TodoHandler,
) -> None:
    """A leaf tagged ``STATUS:blocked`` with no ``blocked-by`` link recorded
    must surface in ``view='blocked'`` — it's excluded from ``doable`` (only
    open/doing pass), so before the union it was parked on NO triage surface
    at all: not doable, not blocked, not waiting, not attention. The render
    flags the missing edge so the fix (record the blocker) is taught inline."""
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    leaf = handler.put(text="Linklessly blocked leaf.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    handler.tag(id=leaf_id, add=["STATUS:blocked"])

    out = handler.search(view="blocked")
    assert "Linklessly blocked leaf." in out.body
    assert "nothing recorded" in out.body

    # And it leaves the view when unblocked.
    handler.tag(id=leaf_id, add=["STATUS:open"])
    out2 = handler.search(view="blocked")
    assert "Linklessly blocked leaf." not in out2.body

    # Terminal states leave the view too (STATUS: is closed-prefix
    # replace, so blocked → done swaps the value).
    handler.tag(id=leaf_id, add=["STATUS:blocked"])
    handler.tag(id=leaf_id, add=["STATUS:done"])
    out3 = handler.search(view="blocked")
    assert "Linklessly blocked leaf." not in out3.body


# ── view='ask-user' ───────────────────────────────────────────────


def test_ask_user_lists_open_asks(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(
        text="Cite Tanaka or skip?",
        parent_id=root_id,
        tags=["ask-user"],
    )
    out = handler.search(view="ask-user")
    assert "Cite Tanaka or skip?" in out.body


def test_ask_user_skips_done(handler: TodoHandler) -> None:
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    ask = handler.put(text="Resolved ask.", parent_id=root_id, tags=["ask-user"])
    ask_id = _id_of(ask.body)
    handler.tag(id=ask_id, add=["STATUS:done"])
    out = handler.search(view="ask-user")
    assert "Resolved ask." not in out.body


def test_asking_reto_alias_removed(handler: TodoHandler) -> None:
    """The deprecated ``view='asking-reto'`` alias was removed
    (2026-06-19) — it is now an unknown view, not a silent fall-through
    to ask-user. See docs/backlog/identity-and-access.md."""
    from precis.errors import Unsupported

    with pytest.raises(Unsupported, match="unknown view"):
        handler.search(view="asking-reto")


# ── unknown view rejection ────────────────────────────────────────


def test_unknown_view_rejected_with_options(handler: TodoHandler) -> None:
    from precis.errors import Unsupported

    with pytest.raises(Unsupported, match="unknown view"):
        handler.search(view="frobnicate")


def test_search_view_queue_hint_names_the_working_spellings(
    handler: TodoHandler,
) -> None:
    """gr513891: 'queue' exists only as the deprecated ``id='/queue'``
    path alias — the search refusal names it plus the canonical
    ``view='active'`` instead of only listing the vocabulary."""
    from precis.errors import Unsupported

    with pytest.raises(Unsupported, match="unknown view") as ei:
        handler.search(view="queue")
    assert "view='active'" in (ei.value.next or "")
    assert "id='/queue'" in (ei.value.next or "")


def test_search_view_open_hint_names_active(handler: TodoHandler) -> None:
    """'open' is the same path-only spelling — refusal points at
    ``view='active'`` (the open+doing+blocked union)."""
    from precis.errors import Unsupported

    with pytest.raises(Unsupported, match="unknown view") as ei:
        handler.search(view="open")
    assert "view='active'" in (ei.value.next or "")


def test_search_view_recent_hint_names_the_path(handler: TodoHandler) -> None:
    """'recent' is a get() path view, not a search view."""
    from precis.errors import Unsupported

    with pytest.raises(Unsupported, match="unknown view") as ei:
        handler.search(view="recent")
    assert "id='/recent'" in (ei.value.next or "")


def test_get_with_search_view_redirects_to_search(handler: TodoHandler) -> None:
    # gr48523: get(kind='todo', view='projects') is a search view on the
    # wrong verb — redirect explicitly instead of the generic "requires id=".
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="search view") as ei:
        handler.get(view="projects")
    assert "search(kind='todo', view='projects')" in (ei.value.next or "")
    # doable too (another search-only view)
    with pytest.raises(BadInput, match="search view"):
        handler.get(view="doable")


# ── view='full' alias (gr511440) ─────────────────────────────────


def test_get_view_full_reads_as_default(handler: TodoHandler) -> None:
    """gr511440: ``view='full'`` is the default card under another name —
    run it and say so with the ``interpreted:`` line (the same fold
    job/memory/gripe already do) instead of refusing."""
    r = handler.put(text="finish the report")
    rid = _id_of(r.body)
    plain = handler.get(id=rid)
    full = handler.get(id=rid, view="full")
    # denonce: the record frame's per-response nonce differs per read (gr739333)
    assert (
        _denonce(full.body) == f"interpreted: view='full' read as the default view\n"
        f"{_denonce(plain.body)}"
    )
    assert "finish the report" in full.body


def test_get_view_full_needs_an_id(handler: TodoHandler) -> None:
    """``view='full'`` is not a search view on todo — with no id the call
    still gets the 'requires id=' refusal, not a silent list."""
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="require id="):
        handler.get(view="full")


# ── view='body' (gr554136) ───────────────────────────────────────


def test_get_view_body_returns_the_details_body_uncapped(
    handler: TodoHandler,
) -> None:
    """gr554136: ``view='body'`` is the bounded read — title + the
    untruncated ``todo_body``; the comment timeline stays behind
    ``view='comments'``."""
    details = "acceptance: " + "detail line\n" * 300
    r = handler.put(text="Body view fixture.", body=details)
    rid = _id_of(r.body)
    handler.put(id=rid, text="a comment")
    out = handler.get(id=rid, view="body")
    assert "Body view fixture." in out.body
    assert details in out.body
    assert "a comment" not in out.body


def test_get_view_body_needs_an_id(handler: TodoHandler) -> None:
    """``view='body'`` is a single-ref read — no id gets the same
    requires-id refusal as 'comments'."""
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="require"):
        handler.get(view="body")


def test_eye_cut_marker_names_the_body_view(handler: TodoHandler) -> None:
    """gr554136: a todo whose eye body cuts at the verbatim cap names
    ``view='body'`` — the bare get is no promised route to the whole
    body (its comments+links can push the card over the byte budget)."""
    from precis.utils.eye_render import _VERBATIM_CAP

    details = "detail line\n" * (_VERBATIM_CAP // 10)
    r = handler.put(text="Eye-cut fixture.", body=details)
    rid = _id_of(r.body)
    eye = handler.get(id=rid, view="fisheye").body
    assert "… cut:" in eye
    assert f"get(kind='todo', id='td{rid}', view='body')" in eye


def test_fitted_default_card_names_the_body_view(
    runtime_with_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr554136: when the whole card (body + comments + links) won't fit
    the byte budget, the fitted card's ``next:`` names ``view='body'`` —
    the read that returns the details body alone."""
    rt = runtime_with_store
    h = rt.hub.handler_for("todo")
    rid = _id_of(h.put(text="Fitted card fixture.", body="d" * 4000).body)
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "1500")
    body, is_error = rt.dispatch_with_status("get", {"kind": "todo", "id": rid})
    assert is_error is False
    assert "… truncated: showing" in body
    assert f"get(kind='todo', id={rid}, view='body')" in body


# ── view='scratch' (gr605672) ────────────────────────────────────────


def _scratch_mem(hub: Hub, text: str, owner: str) -> int:
    """Mint one task-owned scratch memory; returns its ref_id."""
    from precis.cli.memory import _created_id
    from precis.handlers.memory import MemoryHandler

    r = MemoryHandler(hub=hub).put(text=text, scratch_for=owner)
    return _created_id(r)


def test_scratch_view_lists_owned_nodes(handler: TodoHandler, hub: Hub) -> None:
    rid = _id_of(handler.put(text="Fix the thing.").body)
    a = _scratch_mem(hub, "probe: first-line claim A", f"td{rid}")
    b = _scratch_mem(hub, "dead end: claim B", f"td{rid}")
    out = handler.get(id=rid, view="scratch")
    assert f"# 2 scratch nodes owned by td{rid}" in out.body
    assert f"me{a}" in out.body
    assert f"me{b}" in out.body
    assert "probe: first-line claim A" in out.body
    assert "dead end: claim B" in out.body


def test_scratch_view_excludes_other_tasks_and_other_spaces(
    handler: TodoHandler, hub: Hub
) -> None:
    """The owner tag is the partition: another task's scratch, ownerless
    scratch, and a node tagged ``scratch-for:`` without ``SPACE:scratch``
    all stay out of the listing."""
    from precis.cli.memory import _created_id
    from precis.handlers.memory import MemoryHandler

    rid = _id_of(handler.put(text="Task one.").body)
    other = _id_of(handler.put(text="Task two.").body)
    _scratch_mem(hub, "mine", f"td{rid}")
    _scratch_mem(hub, "theirs", f"td{other}")
    _created_id(MemoryHandler(hub=hub).put(text="ownerless", tags=["SPACE:scratch"]))
    _created_id(
        MemoryHandler(hub=hub).put(text="not scratch", tags=[f"scratch-for:td{rid}"])
    )
    out = handler.get(id=rid, view="scratch")
    assert "# 1 scratch node" in out.body
    assert "mine" in out.body
    assert "theirs" not in out.body
    assert "ownerless" not in out.body
    assert "not scratch" not in out.body


def test_scratch_view_empty_state(handler: TodoHandler) -> None:
    rid = _id_of(handler.put(text="No scratch here.").body)
    out = handler.get(id=rid, view="scratch")
    assert f"td{rid} owns no scratch" in out.body
    assert "scratch_for" in out.body


def test_scratch_view_requires_id(handler: TodoHandler) -> None:
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="requires id="):
        handler.get(view="scratch")


def test_scratch_view_in_unknown_view_options(handler: TodoHandler) -> None:
    from precis.errors import Unsupported

    rid = _id_of(handler.put(text="A todo.").body)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="frobnicate")
    assert "scratch" in (exc.value.options or [])


def test_scratch_view_survives_dispatch(runtime_with_store: Any) -> None:
    """The view routes through the dispatcher's get verb, not only the
    handler — the shape a closing agent actually issues."""
    rt = runtime_with_store
    h = rt.hub.handler_for("todo")
    rid = _id_of(h.put(text="Dispatch-scratch fixture.").body)
    mh = rt.hub.handler_for("memory")
    mh.put(text="probe via dispatch", scratch_for=f"td{rid}")
    body = rt.dispatch("get", {"kind": "todo", "id": rid, "view": "scratch"})
    assert "probe via dispatch" in str(body)
    assert f"td{rid}" in str(body)


# ── view='raw' (universal debug view) ─────────────────────────────


def test_raw_view_dumps_meta_and_columns(handler: TodoHandler) -> None:
    r = handler.put(
        text="Recurring watch.",
        meta={"executor": "claude_inproc", "schedule": {"every": "1h"}},
    )
    rid = _id_of(r.body)
    out = handler.get(id=rid, view="raw")
    # Behavioural meta keys — invisible in the default render — appear here.
    assert "executor" in out.body
    assert "claude_inproc" in out.body
    # The schedule (canonicalised to cron at write time) is visible too.
    assert "schedule" in out.body
    assert "cron" in out.body
    # Scalar columns + title are present.
    assert f"id: {rid}" in out.body
    assert "kind: todo" in out.body
    assert "Recurring watch." in out.body


def test_raw_view_caps_the_links_section(handler: TodoHandler) -> None:
    """gr489582: view='raw' exists to read meta — a heavily-linked ref used
    to dump every link inline (a quest rendered ~250 KB). The section is
    capped with a pointer at view='links', like the bare-get append."""
    r = handler.put(text="Hub todo.")
    rid = _id_of(r.body)
    for i in range(30):
        leaf = handler.put(text=f"leaf {i}")
        handler.link(id=rid, target=f"todo:{_id_of(leaf.body)}")
    out = handler.get(id=rid, view="raw")
    assert "Links (20 of 30):" in out.body
    assert "view='links'" in out.body


def test_raw_view_in_unknown_view_options(handler: TodoHandler) -> None:
    """The 'unknown view' error now advertises 'raw' (it is a base view),
    so an agent that guessed a bad view name has a working recovery path."""
    from precis.errors import Unsupported

    r = handler.put(text="A todo.")
    rid = _id_of(r.body)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="frobnicate")
    assert "raw" in (exc.value.options or [])


# ── view='meta' (gr573038) ───────────────────────────────────────


def test_get_view_meta_returns_the_meta_dict(handler: TodoHandler) -> None:
    """gr573038: ``view='meta'`` serves the ref's ``meta`` dict as JSON —
    prod sessions kept re-issuing the refused call (the card shows
    title/body/tags, never the behavioural keys)."""
    r = handler.put(
        text="Meta view fixture.",
        meta={"llm_tier": "sonnet", "workspace": {"lane": "kimi"}},
    )
    rid = _id_of(r.body)
    out = handler.get(id=rid, view="meta")
    assert f"# todo {rid} — meta" in out.body
    assert '"llm_tier": "sonnet"' in out.body
    assert '"lane": "kimi"' in out.body


def test_get_view_meta_renders_the_write_time_keys_too(
    handler: TodoHandler,
) -> None:
    """Meta the write path stamps itself (``filed_by``) shows up as well —
    the view is the whole dict, not just caller-supplied keys."""
    r = handler.put(text="No meta fixture.")
    rid = _id_of(r.body)
    out = handler.get(id=rid, view="meta")
    assert '"filed_by"' in out.body


def test_get_view_meta_needs_an_id(handler: TodoHandler) -> None:
    """``view='meta'`` is a single-ref read — no id gets the same
    requires-id refusal as 'body' (an id-less get(view='meta') is the
    kind-wide introspection inventory, served on search)."""
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="require"):
        handler.get(view="meta")


def test_get_view_meta_in_unknown_view_options(handler: TodoHandler) -> None:
    """A near-miss spelling ('metta') gets 'meta' as the nearest option,
    so the next call lands on the working view."""
    from precis.errors import Unsupported

    r = handler.put(text="A todo.")
    rid = _id_of(r.body)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="metta")
    assert "meta" in (exc.value.options or [])
    # gr613469: next is a list — the corrected call leads, the prose
    # follows; either may carry the view='meta' spelling.
    next_text = " ".join(
        [exc.value.next] if isinstance(exc.value.next, str) else (exc.value.next or [])
    )
    assert "view='meta'" in next_text


# ── gr547804: get view aliases and the unknown-view vocabulary ─────


def test_get_view_brief_reads_as_the_card(handler: TodoHandler) -> None:
    """gr547804: 'brief' has one reading — the card already is the
    brief and carries the ``tags:`` line — so the get runs it and
    names the reading."""
    r = handler.put(text="Tagged todo.", tags=["project:x"])
    rid = _id_of(r.body)
    body = handler.get(id=rid, view="brief").body
    assert "interpreted: view='brief' read as the default view" in body
    assert "Tagged todo." in body
    assert "project:x" in body


def test_get_view_tags_lists_the_ref_tags(handler: TodoHandler) -> None:
    """gr752798: 'tags' is the base tag-set read (gr613470), not a fold
    to the card — a caller reading the tags of many todos pays for the
    tags, not every full body."""
    r = handler.put(text="Tagged todo.", tags=["project:x"])
    rid = _id_of(r.body)
    body = handler.get(id=rid, view="tags").body
    assert f"# todo {rid} — tags" in body
    assert "STATUS:open" in body
    assert "project:x" in body
    assert "interpreted:" not in body
    assert "Tagged todo." not in body


def test_get_view_status_reads_as_the_card(handler: TodoHandler) -> None:
    todo_id = _id_of(handler.put(text="Check todo status.").body)
    handler.tag(id=todo_id, add=["STATUS:doing"])
    plain = handler.get(id=todo_id)
    assert "STATUS:doing" in plain.body
    status = handler.get(id=todo_id, view="status")
    assert _denonce(status.body) == (
        "interpreted: view='status' read as the default view\n" + _denonce(plain.body)
    )


def test_get_view_card_reads_as_the_default(handler: TodoHandler) -> None:
    """gr735602: the todo skills call a plain get "the todo card", so
    ``view='card'`` kept arriving from real callers and was refused as
    unknown — it has one reading, the default card, and folds like
    'full'/'brief'/'status'."""
    todo_id = _id_of(handler.put(text="Card alias todo.", tags=["project:x"]).body)
    plain = handler.get(id=todo_id)
    out = handler.get(id=todo_id, view="card")
    assert _denonce(out.body) == (
        "interpreted: view='card' read as the default view\n" + _denonce(plain.body)
    )


def test_get_unknown_view_names_the_todo_get_views(handler: TodoHandler) -> None:
    """gr547804: an unknown get view lists todo's own get views —
    'comments' and 'tree' on top of the base views — and its ``next=``
    names the plain get plus where the list views live."""
    from precis.errors import Unsupported

    r = handler.put(text="A todo.")
    rid = _id_of(r.body)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="frobnicate")
    options = exc.value.options or []
    assert options.count("full") == 1
    assert (
        "body" in options
        and "comments" in options
        and "tree" in options
        and "raw" in options
    )
    nxt = str(exc.value.next)
    assert "get(kind='todo'" in nxt and "search(kind='todo'" in nxt


def test_get_search_view_still_redirects_to_search(handler: TodoHandler) -> None:
    """A search view on get keeps the base's search redirect — the
    unknown-view vocabulary must not shadow it (gr48523)."""
    from precis.errors import BadInput

    r = handler.put(text="A todo.")
    rid = _id_of(r.body)
    with pytest.raises(BadInput, match="search view"):
        handler.get(view="doable")


def test_get_every_served_view_still_serves(handler: TodoHandler) -> None:
    """r180 red (827fd1adf regression): the gr547804 unknown-view raise
    sat in front of the base-class router and refused the eye extents
    ('fisheye', 'fisheye+1hop'). Enumerate every view spelling
    ``get(kind='todo', id=N, view=…)`` serves — none may hit the
    "unknown view" refusal."""
    from precis.errors import PrecisError, Unsupported

    r = handler.put(text="View enumeration todo.", tags=["project:x"])
    rid = _id_of(r.body)
    served = (
        # Card aliases (read as the default view).
        "full",
        "brief",
        "tags",
        "status",
        "card",
        # Todo's own get views.
        "comments",
        "tree",
        "body",
        "scratch",
        # Base views (links/log/raw/history/diff).
        "links",
        "log",
        "raw",
        "history",
        "diff",
        # Eye ladder + recall — routed to eye() in the base class.
        "kwd",
        "summary",
        "verbatim",
        "fisheye",
        "fisheye+1hop",
        "fisheye+2hop",
        "fisheye+1hop+recall",
    )
    for view in served:
        try:
            resp = handler.get(id=rid, view=view)
        except Unsupported as exc:
            assert "unknown view" not in str(exc), (
                f"view={view!r} regressed to 'unknown view': {exc}"
            )
        except PrecisError:
            # A routed pre-existing refusal (e.g. view='diff' without
            # since=) is fine — it is not the 'unknown view' regression.
            pass
        else:
            assert resp.body is not None, f"view={view!r} returned no body"
    # The regression's own spellings must render, not merely route.
    assert handler.get(id=rid, view="fisheye").body
    assert handler.get(id=rid, view="fisheye+1hop").body


def test_doable_excludes_child_failed_parents(
    handler: TodoHandler, store: Store
) -> None:
    """Slice-5: a parent carrying child-failed:N shouldn't be doable.

    The parent's owner has to decide retry/switch/give-up before the
    leaf re-enters the doable rotation."""
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="parent of failed job")
    rid = id_of(r.body)
    # Pre-flight: the parent IS doable.
    out_before = handler.search(view="doable")
    assert f"td{rid}" in out_before.body
    # Bubble a child-failed tag on it.
    store.add_tag(rid, Tag.open("child-failed:999"), set_by="system")
    out = handler.search(view="doable")
    assert f"td{rid}" not in out.body


def test_attention_view_empty_when_nothing_pending(
    handler: TodoHandler, store: Store
) -> None:
    out = handler.search(view="attention")
    assert "no todos need attention" in out.body
    assert "view='doable'" in out.body


def test_attention_view_lists_ask_user_leaves(
    handler: TodoHandler, store: Store
) -> None:
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="Need the owner's call on Tanaka 2024")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("ask-user"), set_by="agent")
    out = handler.search(view="attention")
    assert "Ask user (1)" in out.body
    assert f"td{rid}" in out.body
    assert "Need the owner" in out.body


def test_attention_view_lists_child_failed_parents(
    handler: TodoHandler, store: Store
) -> None:
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="Fix the rate-limit gripe")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("child-failed:143"), set_by="system")
    # Add a job_event so the digest can quote a reason.
    from precis.store.types import ChunkInsert

    job = store.insert_ref(
        kind="job", slug=None, title="fix attempt", meta={}, parent_id=rid
    )
    # Use the store's chunk-insert path so chunk_kind lands correctly.
    store.chunks.insert_chunks(
        job.id,
        [
            ChunkInsert(
                ord=0, text="claude -p exited 2", meta={"chunk_kind": "job_event"}
            )
        ],
    )
    # The bubble tag references the synthetic job_id 143, not the
    # one we just inserted. Test focuses on the parent surface; the
    # reason lookup uses the tag's job_id which won't have an event
    # chunk — so the reason placeholder shows.
    _ = job
    out = handler.search(view="attention")
    assert "Child-failed parents (1)" in out.body
    assert f"td{rid}" in out.body
    assert "jo143" in out.body


def test_attention_view_unions_both_signals(handler: TodoHandler, store: Store) -> None:
    from precis.store.types import Tag
    from tests.conftest import id_of

    a = handler.put(text="Ask the owner")
    a_id = id_of(a.body)
    store.add_tag(a_id, Tag.open("ask-user"), set_by="agent")
    b = handler.put(text="Failed child")
    b_id = id_of(b.body)
    store.add_tag(b_id, Tag.open("child-failed:99"), set_by="system")

    out = handler.search(view="attention")
    assert "2 todos need attention" in out.body
    assert "Ask user (1)" in out.body
    assert "Child-failed parents (1)" in out.body


def test_doable_excludes_halted_leaves(handler: TodoHandler, store: Store) -> None:
    """Halt tag pulls a leaf out of the doable rotation.

    Owner adds ``halt`` → the worker / chatter never proposes the
    leaf again until the owner lifts the tag.
    """
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="paused work")
    rid = id_of(r.body)
    out_before = handler.search(view="doable")
    assert f"td{rid}" in out_before.body
    store.add_tag(rid, Tag.open("halt"), set_by="user")
    out = handler.search(view="doable")
    assert f"td{rid}" not in out.body


def test_attention_view_lists_halted_leaves(handler: TodoHandler, store: Store) -> None:
    """Halted leaves surface under the attention view.

    Since doable hides them, attention is where they have to land
    or they vanish from every chatter surface.
    """
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="Need a thought before resuming")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("halt"), set_by="user")
    out = handler.search(view="attention")
    assert "Halted (1)" in out.body
    assert f"td{rid}" in out.body
    assert "Need a thought" in out.body


def test_attention_view_renders_halt_reason_under_title(
    handler: TodoHandler, store: Store
) -> None:
    """A ``halt:<reason>`` tag prints its reason under the title —
    without it a halted leaf shows no *why* (gr503440)."""
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="ran over the cost cap")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("halt:cost-cap"), set_by="system")

    out = handler.search(view="attention")

    assert "Halted (1)" in out.body
    assert "reason: cost-cap" in out.body


def test_attention_view_omits_reason_line_on_bare_halt(
    handler: TodoHandler, store: Store
) -> None:
    """Bare ``halt`` carries no reason → no reason line."""
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="owner-parked")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("halt"), set_by="user")

    out = handler.search(view="attention")

    assert "Halted (1)" in out.body
    assert "reason:" not in out.body


def test_attention_view_shows_granted_budget_on_a_halted_todo(
    handler: TodoHandler, store: Store
) -> None:
    """A ``meta.budget_usd`` grant is visible next to a cost-cap halt.

    Otherwise the grant is invisible: the owner would have to ``get()``
    the todo separately to confirm it landed.
    """
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="expensive but wanted", meta={"budget_usd": 8.0})
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("halt:cost-cap"), set_by="system")

    out = handler.search(view="attention")

    assert "Halted (1)" in out.body
    assert "budget: $8.00 (granted)" in out.body


def test_attention_view_omits_budget_line_when_no_grant(
    handler: TodoHandler, store: Store
) -> None:
    """No ``meta.budget_usd`` ⇒ no budget line (the pre-existing halt shape)."""
    from precis.store.types import Tag
    from tests.conftest import id_of

    r = handler.put(text="halted, no grant")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("halt:cost-cap"), set_by="system")

    out = handler.search(view="attention")

    assert "Halted (1)" in out.body
    assert "budget:" not in out.body


def test_halt_remove_is_owner_only(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workers can ADD halt (escalation) but only owner removes it."""
    from precis.errors import BadInput
    from precis.store.types import Tag
    from tests.conftest import id_of

    # Pre-tag from the owner side so the row already carries halt.
    r = handler.put(text="halted by owner")
    rid = id_of(r.body)
    store.add_tag(rid, Tag.open("halt"), set_by="user")

    # Worker source: removing halt is rejected.
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="halt"):
        handler.tag(id=rid, remove=["halt"])

    # Worker source: ADDING halt to a different ref is allowed —
    # that's the escalation path.
    r2 = handler.put(text="worker-escalated")
    r2id = id_of(r2.body)
    handler.tag(id=r2id, add=["halt"])

    # Owner can remove. Reset env to default (owner).
    monkeypatch.delenv("PRECIS_SOURCE", raising=False)
    handler.tag(id=rid, remove=["halt"])
    out = handler.search(view="doable")
    assert f"td{rid}" in out.body


def test_tree_view_includes_child_jobs(handler: TodoHandler) -> None:
    """Slice-5: kind='job' children show up under their todo parent
    in view='tree', distinguished by a gear marker."""
    from tests.conftest import id_of

    r = handler.put(text="Parent todo")
    rid = id_of(r.body)
    job = handler.store.insert_ref(
        kind="job", slug=None, title="fix_gripe attempt", meta={}, parent_id=rid
    )
    out = handler.get(id=rid, view="tree")
    assert f"jo{job.id}" in out.body
    assert "fix_gripe attempt" in out.body
    # Gear glyph distinguishes the job row from todo rows.
    assert "⚙" in out.body


# ── Next: trailer hint round-trips ──


def _dispatch(handler: TodoHandler) -> Any:
    def _call(verb: str, kwargs: dict[str, Any]) -> object:
        kwargs = dict(kwargs)
        kwargs.pop("kind", None)
        return getattr(handler, verb)(**kwargs)

    return _call


def test_projects_hint_round_trips(handler: TodoHandler) -> None:
    """``render_projects``'s ``get(...view='tree')`` hint used to advertise
    a bareword ``id=N``; it now interpolates the first listed project's id."""
    from tests.hintcheck import assert_hints_round_trip

    root = handler.put(
        text="Project goal",
        meta={
            "rotation_root": True,
            "workspace": {"path": "projects/hintcheck", "format": "tex"},
        },
    )
    root_id = _id_of(root.body)
    out = handler.search(view="projects")
    hints = assert_hints_round_trip(out.body, _dispatch(handler), whole_body=True)
    tree_hints = [h for h in hints if "view='tree'" in h]
    assert tree_hints, f"expected a view='tree' hint: {hints!r}"
    assert f"id={root_id}" in tree_hints[0]


def test_strategic_hint_round_trips(handler: TodoHandler) -> None:
    """``render_strategic``'s drill-in hint used to advertise a bareword
    ``id=N``; it now interpolates the first strategic root's id."""
    from tests.hintcheck import assert_hints_round_trip

    root = handler.put(text="Strategic root.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    handler.put(text="A tactical child.", parent_id=root_id)
    out = handler.search(view="strategic")
    hints = assert_hints_round_trip(out.body, _dispatch(handler), whole_body=True)
    tree_hints = [h for h in hints if "view='tree'" in h]
    assert tree_hints, f"expected a view='tree' hint: {hints!r}"
    assert f"id={root_id}" in tree_hints[0]


def test_doable_hints_round_trip(handler: TodoHandler) -> None:
    """``render_doable``'s three hints used to advertise a bareword
    ``id=N``; the claim hint's ``<self>`` placeholder stays a template
    but the description now tells the caller to substitute it, and the
    id is a real leaf id (any id above)."""
    from tests.hintcheck import assert_hints_round_trip

    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    leaf = handler.put(text="A doable thing.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    out = handler.search(view="doable")
    hints = assert_hints_round_trip(out.body, _dispatch(handler), whole_body=True)
    assert any(f"id={leaf_id}" in h for h in hints), hints
    claim_hints = [h for h in hints if "claimed-by" in h]
    assert claim_hints, f"expected a claimed-by hint: {hints!r}"
    assert f"id={leaf_id}" in claim_hints[0]
    assert "<self>" in claim_hints[0]  # still a template — see next test


def test_doable_claim_placeholder_rejected_if_pasted_verbatim(
    handler: TodoHandler,
) -> None:
    """Copying ``claimed-by:<self>`` verbatim (ignoring the hint's
    "replace <self>" instruction) must fail loudly, not silently
    persist a garbage claim owner the nursery's stale-claim detector
    then reads."""
    from precis.errors import BadInput

    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    leaf = handler.put(text="A doable thing.", parent_id=root_id)
    leaf_id = _id_of(leaf.body)
    with pytest.raises(BadInput, match="placeholder"):
        handler.tag(id=leaf_id, add=["claimed-by:<self>"])


def test_ask_user_hints_round_trip(handler: TodoHandler) -> None:
    """``render_ask_user``'s two hints used to advertise a bareword
    ``id=N``; both now interpolate the first pending ask's real id."""
    from tests.hintcheck import assert_hints_round_trip

    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    root_id = _id_of(root.body)
    ask = handler.put(text="Cite Tanaka or skip?", parent_id=root_id, tags=["ask-user"])
    ask_id = _id_of(ask.body)
    out = handler.search(view="ask-user")
    hints = assert_hints_round_trip(out.body, _dispatch(handler), whole_body=True)
    assert any(f"id={ask_id}" in h for h in hints), hints


def test_attention_hints_round_trip_and_child_failed_uses_real_tag_value(
    handler: TodoHandler, store: Store
) -> None:
    """Every ``id=N`` bareword is now a real id, and the
    ``remove=['child-failed:...']`` hint carries the actual tag
    *value* the producer wrote (a bare job id), not the ``jb<id>``
    handle rendered on the page — pasting the handle used to silently
    clear nothing."""
    from precis.store.types import Tag
    from tests.hintcheck import assert_hints_round_trip

    r = handler.put(text="Fix the rate-limit gripe")
    rid = _id_of(r.body)
    store.add_tag(rid, Tag.open("child-failed:4711"), set_by="system")

    out = handler.search(view="attention")
    hints = assert_hints_round_trip(out.body, _dispatch(handler), whole_body=True)
    cf_hints = [h for h in hints if "child-failed" in h]
    assert cf_hints, f"expected a child-failed removal hint: {hints!r}"
    assert f"id={rid}" in cf_hints[0]
    # The bare job id (as producers write it), not the ``jb4711`` handle.
    assert "child-failed:4711" in cf_hints[0]
    assert "jb4711" not in cf_hints[0]


# ── flat views on view= + deprecated /path aliases (todo-surface-
#    naming, approved 2026-09-06) ──────────────────────────────────


def test_search_view_active_is_the_open_union(handler: TodoHandler) -> None:
    """``view='active'`` = open + doing + blocked + paused +
    auto-timeout — the union the '/open' path used to render."""
    open_id = _id_of(handler.put(text="still open").body)
    doing_id = _id_of(handler.put(text="in progress").body)
    handler.tag(id=doing_id, add=["STATUS:doing"])
    done_id = _id_of(handler.put(text="finished").body)
    handler.tag(id=done_id, add=["STATUS:done"])

    out = handler.search(view="active")
    assert "still open" in out.body
    assert "in progress" in out.body
    assert "finished" not in out.body
    assert str(open_id) in out.body


def test_search_view_doing_and_done_are_literal(handler: TodoHandler) -> None:
    doing_id = _id_of(handler.put(text="working on it").body)
    handler.tag(id=doing_id, add=["STATUS:doing"])
    done_id = _id_of(handler.put(text="wrapped up").body)
    handler.tag(id=done_id, add=["STATUS:done"])

    doing = handler.search(view="doing")
    assert "working on it" in doing.body
    assert "wrapped up" not in doing.body
    done = handler.search(view="done")
    assert "wrapped up" in done.body
    assert "working on it" not in done.body


def test_open_path_aliases_active_with_deprecation_pointer(
    handler: TodoHandler,
) -> None:
    """The '/open' path still renders (same union), plus one line
    pointing at the canonical ``view='active'`` spelling."""
    handler.put(text="alias survivor")
    out = handler.get(id="/open")
    assert "alias survivor" in out.body
    assert "deprecated alias" in out.body
    assert "view='active'" in out.body


def test_blocked_path_aliases_the_tree_aware_view(handler: TodoHandler) -> None:
    """'/blocked' now lands on the richer blocked view (blocked-by
    links + STATUS:blocked union), not the old bare status list."""
    rid = _id_of(handler.put(text="stuck leaf").body)
    handler.tag(id=rid, add=["STATUS:blocked"])
    out = handler.get(id="/blocked")
    assert "stuck leaf" in out.body
    assert "view='blocked'" in out.body  # deprecation pointer


# ── gr453861: executor todo with no minted child ──────────────────


def _age_todo(store: Store, ref_id: int, minutes: int) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - make_interval(mins => %s) "
            "WHERE ref_id = %s",
            (minutes, ref_id),
        )


_EXECUTOR_META = {"executor": "claude_inproc", "job_type": "diagnose_gripe"}


def test_unminted_detector_flags_old_executor_todo_without_child(
    handler: TodoHandler, store: Store
) -> None:
    from precis.todo.views import _attention_unminted

    rid = _id_of(handler.put(text="Diagnose it", meta=_EXECUTOR_META).body)
    _age_todo(store, rid, 45)
    hits = _attention_unminted(store)
    assert [h["id"] for h in hits] == [rid]
    assert hits[0]["age_min"] >= 45
    assert f"td{rid}" in handler.search(view="attention").body


def test_unminted_detector_ignores_young_childful_and_plain_todos(
    handler: TodoHandler, store: Store
) -> None:
    from precis.store.types import Tag
    from precis.todo.views import _attention_unminted

    young = _id_of(handler.put(text="young", meta=_EXECUTOR_META).body)
    _age_todo(store, young, 5)
    with_child = _id_of(handler.put(text="has child", meta=_EXECUTOR_META).body)
    _age_todo(store, with_child, 45)
    job = store.insert_ref(
        kind="job", slug=None, title="j", meta={}, parent_id=with_child
    )
    store.add_tag(
        job.id, Tag.closed("STATUS", "queued"), set_by="system", replace_prefix=True
    )
    plain = _id_of(handler.put(text="no executor").body)
    _age_todo(store, plain, 45)
    assert _attention_unminted(store) == []


def test_unminted_detector_ignores_parent_waiting_on_live_child_todo(
    handler: TodoHandler, store: Store
) -> None:
    """Autocatpath aggregate shape: executor todo, no job, open seed todo."""
    from precis.store.types import Tag
    from precis.todo.views import _attention_unminted

    parent = _id_of(handler.put(text="agg", meta=_EXECUTOR_META).body)
    _age_todo(store, parent, 45)
    seed = store.insert_ref(
        kind="todo", slug=None, title="seed", meta={}, parent_id=parent
    )
    assert _attention_unminted(store) == []
    # Once the seed resolves, the parent is a genuine stalled mint again.
    store.add_tag(
        seed.id, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )
    assert [h["id"] for h in _attention_unminted(store)] == [parent]


def test_unminted_detector_ignores_recurring_todo(
    handler: TodoHandler, store: Store
) -> None:
    """A cron todo (meta.schedule) has no live job between ticks by design."""
    from precis.todo.views import _attention_unminted

    meta = {**_EXECUTOR_META, "schedule": {"cron": "0 5 * * *"}}
    rid = _id_of(handler.put(text="news poll", meta=meta).body)
    _age_todo(store, rid, 45)
    assert _attention_unminted(store) == []


def test_flat_and_index_views_list_parent_and_status(handler: TodoHandler) -> None:
    """gr489581: a flat enumeration with parent/status columns — the gap
    that forced raw SQL for 'parentless open todos starting with X'."""
    a = handler.put(text="parent root")
    aid = _id_of(a.body)
    b = handler.put(text="cite check child", parent_id=aid)
    bid = _id_of(b.body)
    done = handler.put(text="finished")
    handler.tag(id=_id_of(done.body), add=["STATUS:done"])
    for spelling in ("flat", "index"):
        out = handler.search(view=spelling)
        assert "id | status | parent | title" in out.body
        assert f"{bid} | open | {aid}" in out.body
        assert f"{_id_of(done.body)} | done" not in out.body


# ── gr781824: view='index'/'flat' honour tags=/q= ────────────────────


def test_flat_index_honours_tags(handler: TodoHandler) -> None:
    """gr781824: ``search(kind='todo', view='index', tags=[...])`` used
    to drop the filter and return the newest live todos regardless of
    tag — the call ``me762522``/``me766775`` teach for the
    waiting-on-Reto list."""
    tagged = handler.put(text="voice session item", tags=["reto:ask"])
    tid = _id_of(tagged.body)
    untagged = handler.put(text="unrelated release poll")
    uid = _id_of(untagged.body)
    for spelling in ("flat", "index"):
        out = handler.search(view=spelling, tags=["reto:ask"])
        assert f"{tid} | open" in out.body
        assert "voice session item" in out.body
        assert f"{uid} | open" not in out.body
        assert "unrelated release poll" not in out.body


def test_flat_index_tags_and_compose(handler: TodoHandler) -> None:
    """The gripe's second call: tags AND, and both filters apply at once."""
    hit = handler.put(text="voice session item", tags=["reto:ask", "project:memory"])
    hid = _id_of(hit.body)
    handler.put(text="voice session item", tags=["reto:ask"])
    handler.put(text="voice session item", tags=["project:memory"])
    out = handler.search(view="index", tags=["reto:ask", "project:memory"])
    assert f"{hid} | open" in out.body
    assert out.body.count("voice session item") == 1


def test_flat_index_honours_q(handler: TodoHandler) -> None:
    """``q=`` narrows the flat listing: every whitespace-split term
    must appear in the title (the view='reto-queue' reading)."""
    hit = handler.put(text="voice session item for Reto")
    hid = _id_of(hit.body)
    handler.put(text="news poll tick")
    out = handler.search(view="index", q="voice session item")
    assert f"{hid} | open" in out.body
    assert "news poll tick" not in out.body
    # every term must match — a partial-term row stays out
    out = handler.search(view="index", q="voice nonexistent")
    assert f"{hid} | open" not in out.body


def test_flat_status_pin_lifts_live_exclusion(handler: TodoHandler) -> None:
    """``tags=['STATUS:done']`` on the flat view is an explicit status
    reading — the implicit live-status filter lifts rather than making
    the pin unmatchable (the ``_apply_status_default`` convention)."""
    done = handler.put(text="a closed item")
    did = _id_of(done.body)
    handler.tag(id=did, add=["STATUS:done"])
    out = handler.search(view="index", tags=["STATUS:done"])
    assert f"{did} | done" in out.body


def test_flat_status_lists_honour_tags(handler: TodoHandler) -> None:
    """``view='active'|'doing'|'done'`` take the same tags= channel."""
    tagged = handler.put(text="tagged active item", tags=["reto:ask"])
    _id_of(tagged.body)
    handler.put(text="untagged active item")
    out = handler.search(view="active", tags=["reto:ask"])
    assert "tagged active item" in out.body
    assert "untagged active item" not in out.body
    done = handler.put(text="tagged done item", tags=["reto:ask"])
    did = _id_of(done.body)
    handler.tag(id=did, add=["STATUS:done"])
    out = handler.search(view="done", tags=["reto:ask"])
    assert "tagged done item" in out.body
    assert "tagged active item" not in out.body


def test_tree_views_refuse_dropped_filters(handler: TodoHandler) -> None:
    """Views that cannot read q=/tags= refuse rather than silently
    widen to every live todo — the gr781824 drop, refused loudly."""
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="tags=.*not supported"):
        handler.search(view="reto-queue", tags=["reto:ask"])
    with pytest.raises(BadInput, match="q=.*not supported"):
        handler.search(view="doable", q="voice")
    with pytest.raises(BadInput, match="does not read tags="):
        handler.search(view="waiting", tags=["reto:ask"])
    with pytest.raises(BadInput, match="does not read q="):
        handler.search(view="roots", q="voice")
    with pytest.raises(BadInput, match="does not read"):
        handler.search(view="asks", q="voice", tags=["reto:ask"])


# ── rotation fence (retire-dossier slice 2) ─────────────────────────


def _mk_quest_and_direction(store: Store) -> tuple[int, int]:
    """A quest with one direction todo (root ``part-of`` the quest) and a
    nested child direction. Returns ``(quest_id, direction_ref_id)``."""
    import re

    from precis.dispatch import Hub as _Hub
    from precis.handlers.quest import QuestHandler
    from precis.quest.directions import add_direction, read_direction_forest

    resp = QuestHandler(hub=_Hub(store=store)).put(text="A striving")
    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None
    qid = int(m.group(1))
    add_direction(store, qid, "a direction")
    add_direction(store, qid, "a nested direction", parent="a direction")
    root = read_direction_forest(store, qid)[0]
    assert root.ref_id is not None
    return qid, root.ref_id


def test_direction_todos_never_enter_doable_queue_or_nursery(
    handler: TodoHandler, store: Store
) -> None:
    """Directions are the quest's attempt tree, not work: absent from
    ``view='doable'`` and ``view='queue'`` (the active union), the
    doable footer counts, and the nursery's todo detectors."""
    qid, dir_id = _mk_quest_and_direction(store)
    # a real doable leaf alongside, so the lists aren't empty
    root = handler.put(text="Strategic.", meta={"rotation_root": True})
    handler.put(text="A doable leaf.", parent_id=_id_of(root.body))

    for view in ("doable", "active", "doing", "blocked"):
        body = handler.search(view=view).body
        assert f"td{dir_id}" not in body
        assert "a direction" not in body
    # the deprecated '/queue' path alias renders the same active union
    body = handler.get(id="/queue").body
    assert f"td{dir_id}" not in body
    assert "a direction" not in body
    doable = handler.search(view="doable").body
    assert "A doable leaf." in doable

    # the nursery sweep surfaces nothing for the direction tree — its
    # root has no rotation_root ancestor yet is no orphan
    from precis.workers.nursery import _detect_orphans

    orphan_ids = {s.ref_id for s in _detect_orphans(store)}
    assert dir_id not in orphan_ids
    assert "a direction" not in {s.title for s in _detect_orphans(store)}


def test_direction_todos_not_in_open_todo_servers(
    handler: TodoHandler, store: Store
) -> None:
    """``gaps.quest_momentum``: a todo that ``serves`` AND is a direction
    counts as a direction — never as an open todo server."""
    from precis.quest.directions import direction_ref_ids
    from precis.quest.gaps import quest_momentum

    qid, dir_id = _mk_quest_and_direction(store)
    # a direction that also (stray) carries a serves edge to the quest
    store.add_link(src_ref_id=dir_id, dst_ref_id=qid, relation="serves")
    m = quest_momentum(store, qid)
    assert dir_id in direction_ref_ids(store, qid)
    assert m.open_todo_servers == 0


def test_recent_lists_handles(store: Store) -> None:
    from precis.dispatch import Hub
    from precis.handlers.todo import TodoHandler

    h = TodoHandler(hub=Hub(store=store))
    h.put(text="recent handle probe")
    body = h.get(id="/recent").body
    rows = [ln.strip() for ln in body.splitlines() if "recent handle probe" in ln]
    assert rows and rows[0].startswith("td"), body
