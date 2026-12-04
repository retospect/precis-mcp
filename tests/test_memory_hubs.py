"""Memory hubs: the uncapped member listing on a ``section:index`` node, the
write-path ``Next:`` link hints, and the hub columns of the export manifest."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from precis.cli.memory import SPACE_TAG, _created_id, export_memory_nodes
from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.memory import MemoryHandler
from precis.mcpd.calls import parse as parse_call
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.utils import handle_registry
from precis.utils.eye_render import (
    _NEIGHBOR_GROUP_CAP,
    _VERBATIM_CAP,
    first_hop_shape,
    render_eye,
)
from precis.utils.memory_hubs import link_hints

HUB = "section:index"


def _h(ref_id: int) -> str:
    h = handle_registry.try_format("memory", ref_id)
    assert h is not None
    return h


def _note(
    handler: MemoryHandler,
    title: str,
    body: str = "body",
    *tags: str,
    hook: str | None = None,
) -> int:
    return _created_id(
        handler.put(
            text=body,
            title=title,
            tags=[SPACE_TAG, *tags],
            meta={"hook": hook} if hook else None,
        )
    )


def _part_of(store: Store, member: int, hub: int) -> None:
    store.add_link(src_ref_id=member, dst_ref_id=hub, relation="part-of")


def test_hub_lists_every_member_one_line_with_hook(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    n = _NEIGHBOR_GROUP_CAP + 4
    hooked = _note(handler, "Hooked", "body one", hook="the hook text")
    bodied = _note(handler, "Bodied", "first line of body\nsecond")
    members = [hooked, bodied] + [_note(handler, f"M{i}") for i in range(n)]
    for m in members:
        _part_of(store, m, root)
    other = _note(handler, "Rel target")
    # a non-member group on the hub keeps the cap
    extra = [_note(handler, f"Rel {i}") for i in range(_NEIGHBOR_GROUP_CAP + 2)]
    for e in extra:
        store.add_link(src_ref_id=root, dst_ref_id=e, relation="related-to")
    del other

    out = render_eye(store, _h(root), "fisheye+1hop")

    assert f"  contains ({len(members)}):" in out
    assert "… +" not in out.split("related-to")[0]
    assert re.search(
        rf"    {_h(hooked)} — Hooked · -\d+s  \[{SPACE_TAG}\] — the hook text",
        out,
    )
    assert re.search(
        rf"    {_h(bodied)} — Bodied · -\d+s  \[{SPACE_TAG}\] — first line of body",
        out,
    )
    member_rows = [ln for ln in out.splitlines() if ln.startswith("    me")]
    assert len(member_rows) == len(members) + _NEIGHBOR_GROUP_CAP
    assert f"  related-to ({_NEIGHBOR_GROUP_CAP + 2}):" in out
    assert "    … +2 more" in out


def test_hub_member_hook_is_cut_to_about_100_chars(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    m = _note(handler, "Long", "y" * 300)
    _part_of(store, m, root)
    out = render_eye(store, _h(root), "fisheye+1hop")
    line = next(ln for ln in out.splitlines() if _h(m) in ln)
    assert line.endswith("…") and len(line.split(" — ")[-1]) <= 100


def test_non_hub_keeps_the_cap_on_contains(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Not a hub", "x")
    for i in range(_NEIGHBOR_GROUP_CAP + 3):
        _part_of(store, _note(handler, f"M{i}"), root)
    out = render_eye(store, _h(root), "fisheye+1hop")
    assert f"  contains ({_NEIGHBOR_GROUP_CAP + 3}):" in out
    assert out.count("    me") == _NEIGHBOR_GROUP_CAP
    assert "    … +3 more" in out


def test_first_hop_shape_does_not_count_hub_members_as_hidden(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    plain = _note(handler, "Plain", "x")
    for i in range(_NEIGHBOR_GROUP_CAP + 3):
        _part_of(store, _note(handler, f"H{i}"), root)
        _part_of(store, _note(handler, f"P{i}"), plain)
    shape = first_hop_shape(store, [root, plain])
    assert shape[root] == (_NEIGHBOR_GROUP_CAP + 3, 0, 0)
    assert shape[plain] == (_NEIGHBOR_GROUP_CAP + 3, _NEIGHBOR_GROUP_CAP + 3, 0)


# ── write-path hints ────────────────────────────────────────────────


def _next_calls(body: str) -> list[str]:
    return [
        ln
        for ln in body.splitlines()
        if '"path": "memory/link"' in ln or '"path": "memory/tag"' in ln
    ]


def test_put_hints_nearest_hubs_when_no_part_of(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    h1 = _note(handler, "Pump cavitation hub", "pumps cavitation impeller", HUB)
    _note(handler, "Billing hub", "invoices taxes", HUB)
    resp = handler.put(
        text="cavitation damages the impeller",
        title="Cavitation note",
        tags=[SPACE_TAG, "section:gotchas"],
    )
    out, new = resp.body, _created_id(resp)
    assert (
        f"{render_verb('link', 'memory', id=str(_h(new)), target=str(_h(h1)), rel='part-of')}"
        in out
    )
    assert out.count('"rel": "part-of"') <= 2
    # once linked, the hint goes quiet (no part-of / type / length hints)
    _part_of(store, new, h1)
    assert link_hints(handler, new) == []


def test_edit_hints_and_quiet_cases(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    # no hub in the space -> the hub-less fallback: the read-back line,
    # no leads while it is the only node
    lone = _note(handler, "Lone", "body", "section:threads")
    assert link_hints(handler, lone) == [
        (
            f"{render_verb('get', 'memory', id=str(_h(lone)), extent='fisheye+1hop+recall')}",
            "see this node's link and recall neighbourhood",
        )
    ]
    root = _note(handler, "Root", "x", HUB)
    # the hub itself is never nudged
    assert link_hints(handler, root) == []
    node = _note(handler, "Untyped", "body")
    _part_of(store, node, root)
    calls = [c for c, _d in link_hints(handler, node)]
    assert calls == [
        f"{render_verb('tag', 'memory', id=str(_h(node)), add=['section:threads'])}"
    ]
    out = handler.edit(id=node, mode="replace", text="z" * (_VERBATIM_CAP + 10)).body
    assert f"Memory too large ({_VERBATIM_CAP + 10} > {_VERBATIM_CAP} goal)." in out
    assert 'get {"path": "skill/get", "id": "how-to-split-memory"}' in out
    assert "text='<summary>'" not in out
    out = handler.edit(id=node, mode="replace", text="z" * _VERBATIM_CAP).body
    assert "Memory too large" not in out


@pytest.mark.parametrize(
    ("child_count", "is_hub", "has_parent"),
    [(8, False, True), (9, False, True), (9, True, True), (9, False, False)],
)
def test_edit_hints_subhub_only_past_eight_live_children(
    hub: Hub, child_count: int, is_hub: bool, has_parent: bool
) -> None:
    """gr548270: summary children are not weak links to prune."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    summary = _note(handler, "Summary", "body", HUB if is_hub else "section:reference")
    if has_parent:
        root = _note(handler, "Root hub", "x", HUB)
        _part_of(store, summary, root)
    for i in range(child_count):
        child = _note(handler, f"Detail {i}", "body", "section:reference")
        if i % 2:
            store.add_link(src_ref_id=summary, dst_ref_id=child, relation="contains")
        else:
            _part_of(store, child, summary)
    retired = _note(handler, "Retired detail", "body", "section:reference")
    _part_of(store, retired, summary)
    store.retire_ref(retired)

    out = handler.edit(id=summary, mode="replace", text="updated summary").body

    hint = f"{render_verb('tag', 'memory', id=str(_h(summary)), add=['section:index'])}"
    assert (hint in out) == (child_count > 8 and not is_hub), out
    if child_count > 8 and not is_hub:
        assert "9 part-of children — a hub lists them uncapped" in out, out


@pytest.mark.parametrize("batch", [False, True])
def test_link_hints_new_subhub_on_the_target(hub: Hub, batch: bool) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    summary = _note(handler, "Summary", "body", "section:reference")
    _part_of(store, summary, root)
    for i in range(8):
        _part_of(store, _note(handler, f"Detail {i}"), summary)
    ninth = _note(handler, "Ninth detail")

    out = handler.link(
        id=[ninth] if batch else ninth, target=_h(summary), rel="part-of"
    ).body

    assert (
        f"{render_verb('tag', 'memory', id=str(_h(summary)), add=['section:index'])}"
        in out
    )
    assert "9 part-of children — a hub lists them uncapped" in out
    # the link ack carries only the sub-hub hint — no filing/typing extras
    assert "type this node" not in out


def test_link_hint_failure_does_not_refuse_a_committed_link(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    source, target = _note(handler, "Source"), _note(handler, "Target")
    for i in range(9):
        _part_of(store, _note(handler, f"Detail {i}"), source)

    def boom(*_a: object, **_kw: object) -> None:
        raise RuntimeError("hint resolution failed")

    monkeypatch.setattr("precis.handlers.memory.parse_link_target", boom)
    out = handler.link(id=source, target=_h(target), rel="part-of").body

    assert out.startswith("linked"), out
    assert (
        f"{render_verb('tag', 'memory', id=str(_h(source)), add=['section:index'])}"
        in out
    )
    assert store.links_for(source, direction="out", relation="part-of")


def test_thread_hints_unlinked_gotchas_of_its_hub(hub: Hub) -> None:
    """gr570724: the ``qualifies`` hints are relevance-ranked — the hub's
    ``section:gotchas`` candidates are searched lexically on the thread's
    ``title + hook`` and only the hits are offered, best match first.
    Id order hinted every gotcha in the subtree, subject or not."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    # query = "Gardener trial thread coverage recall" — AND-ed per chunk
    thread = _note(
        handler,
        "Gardener trial thread",
        "Left: resume",
        "section:threads",
        hook="coverage recall",
    )
    _part_of(store, thread, root)
    dense = _note(
        handler,
        "gardener gardener gardener trial thread coverage recall",
        "g",
        "section:gotchas",
    )
    sparse = _note(
        handler,
        "Gardener trial thread coverage recall notes",
        "g",
        "section:gotchas",
    )
    body_hit = _note(
        handler,
        "Unrelated title",
        "gardener trial thread coverage recall",
        "section:gotchas",
    )
    off = _note(handler, "Browser repro path", "clicks", "section:gotchas")
    partial = _note(
        handler,
        "Gardener trial thread coverage",
        "unrelated body",
        "section:gotchas",
    )
    runbook = _note(
        handler,
        "Gardener trial thread coverage recall",
        "r",
        "section:runbooks",
    )
    linked = _note(
        handler,
        "Gardener trial thread coverage recall linked",
        "g",
        "section:gotchas",
    )
    for g in (dense, sparse, body_hit, off, partial, runbook, linked):
        _part_of(store, g, root)
    store.add_link(src_ref_id=linked, dst_ref_id=thread, relation="qualifies")

    calls = [c for c, _d in link_hints(handler, thread)]
    qual = [c for c in calls if '"rel": "qualifies"' in c]

    want = {
        f"{render_verb('link', 'memory', id=str(_h(g)), target=str(_h(thread)), rel='qualifies')}"
        for g in (dense, sparse, body_hit)
    }
    assert set(qual) == want
    # best match first: td703300 length-normalises the lexical rank, so the
    # short chunk that is exactly the query leads and a longer title that
    # merely repeats a word no longer outranks it
    assert [parse_call(c)[2]["id"] for c in qual] == [
        _h(g) for g in (body_hit, sparse, dense)
    ]
    for g in (off, partial, runbook, linked):
        assert not any(_h(g) in c for c in qual)


def test_part_of_child_gets_no_qualifies_hint(hub: Hub) -> None:
    """gr489921: a split detail node (``part-of`` a summary node, not of
    the hub directly) inherits the summary's gotcha links — the write-path
    hint must not offer ``qualifies`` links for it, while the summary
    itself still gets them."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    summary = _note(handler, "Gardener thread", "t", "section:threads", hook="coverage")
    _part_of(store, summary, root)
    child = _note(handler, "Gardener thread — pass 2", "t", "section:threads")
    _part_of(store, child, summary)
    gotcha = _note(handler, "Gardener thread coverage", "g", "section:gotchas")
    _part_of(store, gotcha, root)

    child_calls = [c for c, _d in link_hints(handler, child)]
    assert not any('"rel": "qualifies"' in c for c in child_calls)

    parent_calls = [c for c, _d in link_hints(handler, summary)]
    assert any(_h(gotcha) in c and '"rel": "qualifies"' in c for c in parent_calls)


def test_hubless_space_ack_offers_leads_dup_line_and_roundtrip(
    hub: Hub,
) -> None:
    """gr520279: a space with no ``section:index`` hub still gets link
    advice — related-to candidates, the nearest-existing dup flag, the
    fisheye+recall read — plus the round-trip search line every space's
    put ack now carries."""
    handler = MemoryHandler(hub=hub)
    space = "SPACE:personal"
    near = _created_id(
        handler.put(
            text="cavitation erodes impeller blades",
            title="Impeller cavitation notes",
            tags=[space],
        )
    )
    resp = handler.put(
        text="impeller pitting under vibration",
        title="Pitting",
        tags=[space],
    )
    out, new = resp.body, _created_id(resp)
    assert (
        f"{render_verb('link', 'memory', id=str(_h(new)), target=str(_h(near)), rel='related-to')}"
        in out
    )
    assert (
        f"{render_verb('get', 'memory', id=str(_h(new)), extent='fisheye+1hop+recall')}"
        in out
    )
    assert 'search {"t": "memory", "q": "Pitting", "view": "index"}' in out

    # A near-duplicate put flags the nearest existing memory.
    dup = handler.put(
        text="cavitation erodes impeller blades",
        title="Impeller cavitation notes",
        tags=[space],
    )
    assert "nearest existing" in dup.body
    assert "edit it instead of keeping both" in dup.body


def test_hubless_leads_skip_targets_already_linked(hub: Hub) -> None:
    """gr702970: the edit receipt skips the target it linked by mention."""
    handler = MemoryHandler(hub=hub)
    space = "SPACE:personal"
    near = _created_id(
        handler.put(
            text="cavitation erodes impeller blades",
            title="Impeller cavitation notes",
            tags=[space],
        )
    )
    resp = handler.put(
        text="impeller pitting under vibration",
        title="Pitting",
        tags=[space],
    )
    new = _created_id(resp)
    assert f'"target": "{_h(near)}", "rel": "related-to"' in resp.body
    again = handler.edit(id=new, mode="append", text=f"See [{_h(near)}].")
    assert (
        f"added related-to {_h(new)} -> {_h(near)} (generated mention edge)"
        in again.body
    )
    assert f'"target": "{_h(near)}", "rel": "related-to"' not in again.body

    put = handler.put(
        text=f"impeller wear under pressure. See [{_h(near)}].",
        title="Wear",
        tags=[space],
    )
    assert any(
        link.dst_ref_id == near and link.meta.get("auto") == "mention"
        for link in hub.live_store.links_for(_created_id(put), direction="out")
    )
    assert f'"target": "{_h(near)}", "rel": "related-to"' not in put.body


def test_hubless_fallback_leaves_repo_dev_hub_hints_first(hub: Hub) -> None:
    """gr520279 acceptance: repo-dev behaviour unchanged — the hub
    part-of hint still leads the ack's link advice."""
    handler = MemoryHandler(hub=hub)
    hub_id = _note(handler, "Stray hub", "x", HUB)
    resp = handler.put(
        text="a stray node", title="Stray", tags=[SPACE_TAG, "section:gotchas"]
    )
    out = resp.body
    assert f'"target": "{_h(hub_id)}", "rel": "part-of"' in out
    # the hub part-of hint still leads the write-path advice — the
    # round-trip search line comes after it, no hub-less related-to
    assert out.index('"rel": "part-of"') < out.index('"view": "index"')
    assert '"rel": "related-to"' not in out


def test_memory_edges_render_in_their_documented_rings(hub: Hub) -> None:
    """gr520282: the ring placement precis-fisheye-help documents —
    ``part-of`` under Parts (the hub's members listed under
    ``contains:``), ``qualifies`` under Argument on both ends, and a
    body ``[handle]`` mention materialised as ``related-to`` under
    Notes & links."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    thread = _note(handler, "Thread", "t", "section:threads")
    gotcha = _note(handler, "Gotcha", f"see [{_h(thread)}]", "section:gotchas")
    for m in (thread, gotcha):
        _part_of(store, m, root)
    store.add_link(src_ref_id=gotcha, dst_ref_id=thread, relation="qualifies")

    gotcha_eye = render_eye(store, _h(gotcha), "fisheye+1hop")
    assert gotcha_eye.index("Parts:") < gotcha_eye.index(f"part-of: {_h(root)}")
    assert gotcha_eye.index("Argument:") < gotcha_eye.index(f"qualifies: {_h(thread)}")
    assert gotcha_eye.index("Notes & links:") < gotcha_eye.index(
        f"related-to: {_h(thread)}"
    )
    thread_eye = render_eye(store, _h(thread), "fisheye+1hop")
    assert thread_eye.index("Argument:") < thread_eye.index(
        f"qualified-by: {_h(gotcha)}"
    )
    hub_eye = render_eye(store, _h(root), "fisheye+1hop")
    # several members group under one ``contains (N):`` row header
    # (single-member groups stay inline as ``label: row``)
    assert hub_eye.index("Parts:") < hub_eye.index("contains (2):")
    assert hub_eye.index("contains (2):") < hub_eye.index(f"    {_h(thread)}")


def test_hint_failure_never_breaks_a_write(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = MemoryHandler(hub=hub)

    def boom(*_a: object, **_k: object) -> list[str]:
        raise RuntimeError("boom")

    monkeypatch.setattr("precis.utils.memory_hubs._link_hints", boom)
    assert link_hints(handler, 1) == []
    out = handler.put(text="still written", title="T", tags=[SPACE_TAG]).body
    assert out.startswith("created memory")


# ── manifest columns ────────────────────────────────────────────────


def test_manifest_carries_hub_and_qualified_columns(hub: Hub, tmp_path: Path) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    thread = _note(handler, "Thread", "t", "section:threads")
    gotcha = _note(handler, "Gotcha", "g", "section:gotchas")
    stray = _note(handler, "Stray", "s")
    _part_of(store, thread, root)
    _part_of(store, gotcha, root)
    store.add_link(src_ref_id=gotcha, dst_ref_id=thread, relation="qualifies")

    export_memory_nodes(store, tmp_path / "n")

    rows = {
        r[0]: r
        for r in (
            ln.split("\t")
            for ln in (tmp_path / "n" / "_sections.tsv")
            .read_text(encoding="utf-8")
            .splitlines()
        )
    }
    assert all(len(r) == 17 for r in rows.values())
    assert rows[_h(root)][8:10] == ["-", "0"]
    assert rows[_h(thread)][8:10] == [_h(root), "1"]
    assert rows[_h(gotcha)][8:10] == [_h(root), "0"]
    assert rows[_h(stray)][8:] == ["", "0", "", "", "", "0", "", "", ""]
    # an agent read of a node's own view stamps last_recalled_at -> accessed
    store.touch_recalled(stray)
    export_memory_nodes(store, tmp_path / "n2")
    row = next(
        ln.split("\t")
        for ln in (tmp_path / "n2" / "_sections.tsv")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.startswith(_h(stray) + "\t")
    )
    assert row[10] == datetime.now(UTC).strftime("%Y-%m-%d")


@pytest.mark.parametrize("incident_tags", [(), ("prod-incident",), ("incident",)])
def test_manifest_incident_age_uses_creation_date(
    hub: Hub, tmp_path: Path, incident_tags: tuple[str, ...]
) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    note = _note(
        handler,
        "Incident narrative",
        "Cause remains uncertain.",
        "section:reference",
        *incident_tags,
    )
    created = datetime(2026, 1, 1, tzinfo=UTC)
    updated = datetime(2026, 4, 2, tzinfo=UTC)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = %s, updated_at = %s WHERE ref_id = %s",
            (created, updated, note),
        )

    export_memory_nodes(store, tmp_path / "nodes")

    row = next(
        line.split("\t")
        for line in (tmp_path / "nodes" / "_sections.tsv")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith(_h(note) + "\t")
    )
    assert len(row) == 17
    assert row[2] == "2026-04-02"
    assert row[15] == ("2026-01-01" if "incident" in incident_tags else "")


# ── recency: ordering and the recall stamp ──────────────────────────


def test_hub_members_order_active_band_first(hub: Hub) -> None:
    """S2 (context-memory-hierarchy): a hub's ``contains`` listing heads the
    ACTIVE band — members touched < 7 days, or a ``section:threads`` member
    carrying open-work words — then the rest by recency. Open work is
    threads-scoped: a stale runbook saying "pending" stays in the tail
    (SPENT lives there too — its sha-in-main oracle needs git, so the
    server cannot compute it)."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    fresh = _note(handler, "Fresh gotcha", "f", "section:gotchas")
    open_thread = _note(
        handler, "Open thread", "Left: blocked on review", "section:threads"
    )
    mid = _note(handler, "Mid runbook", "m", "section:runbooks")
    done_thread = _note(handler, "Done thread", "Left: none", "section:threads")
    stale = _note(handler, "Stale runbook", "the pending queue", "section:runbooks")
    for m in (fresh, open_thread, mid, done_thread, stale):
        _part_of(store, m, root)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET updated_at = now() - interval '30 days' "
            "WHERE ref_id = ANY(%s)",
            ([open_thread, stale],),
        )
        conn.execute(
            "UPDATE refs SET updated_at = now() - interval '20 days' WHERE ref_id = %s",
            (done_thread,),
        )
        conn.execute(
            "UPDATE refs SET updated_at = now() - interval '10 days' WHERE ref_id = %s",
            (mid,),
        )

    want = [_h(m) for m in (fresh, open_thread, mid, done_thread, stale)]
    for out in (
        render_eye(store, _h(root), "fisheye+1hop"),
        render_eye(store, _h(root), "fisheye+1hop", q="contains"),
    ):
        contains = [ln for ln in out.splitlines() if ln.startswith("    me")]
        assert [next(h for h in want if h in ln) for ln in contains] == want


def test_band_order_failure_falls_back_to_recency(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils import memory_hubs

    store, handler = hub.live_store, MemoryHandler(hub=hub)
    # a stale thread with open work would head the list on a good band read
    ids = [_note(handler, "T0", "Left: blocked", "section:threads")] + [
        _note(handler, f"M{i}") for i in range(2)
    ]
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET updated_at = now() - interval '10 days' WHERE ref_id = %s",
            (ids[0],),
        )

    def boom(*_a: object, **_k: object) -> dict[int, str]:
        raise RuntimeError("boom")

    monkeypatch.setattr(memory_hubs, "_member_texts", boom)
    # the band read failed soft: plain recency order, the stale thread last
    assert memory_hubs.band_order(store, ids)[-1] == ids[0]
    # and a whole-store fault returns the input order
    monkeypatch.setattr(memory_hubs, "recency_stamps", boom)
    assert memory_hubs.band_order(store, ids) == ids


def test_hub_members_newest_first_by_greatest_of_view_recall_update(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    old, mid, new = (_note(handler, t) for t in ("Old", "Mid", "New"))
    for m in (old, mid, new):
        _part_of(store, m, root)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET updated_at = now() - interval '30 days' "
            "WHERE ref_id = ANY(%s)",
            ([old, mid, new],),
        )
        conn.execute(
            "UPDATE refs SET updated_at = now() - interval '10 days' WHERE ref_id = %s",
            (new,),
        )
        # an agent recall makes the oldest-updated node the freshest
        conn.execute(
            "UPDATE refs SET last_recalled_at = now() - interval '1 day' "
            "WHERE ref_id = %s",
            (old,),
        )
        conn.execute(
            "UPDATE refs SET last_viewed_at = now() - interval '5 days' "
            "WHERE ref_id = %s",
            (mid,),
        )

    out = render_eye(store, _h(root), "fisheye+1hop")

    order = [h for h in (_h(old), _h(mid), _h(new)) if h in out]
    assert sorted(order, key=out.index) == [_h(old), _h(mid), _h(new)]


def test_hub_listing_is_capped_with_a_more_line_and_reads_hooks_in_one_query(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils import eye_render

    monkeypatch.setattr(eye_render, "_HUB_LIST_CAP", 5)
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root", "x", HUB)
    members = []
    for i in range(9):
        members.append(_note(handler, f"M{i}", f"first line {i}\nsecond"))
        _part_of(store, members[-1], root)

    # Every chunk read of a ref, by either store door, with the id asked for.
    seen: list[int] = []
    for name in ("list_chunks_for_ref", "list_chunks_for_ref_by_kind"):

        def spy(
            ref_id: int, *a: Any, _orig: Any = getattr(store.chunks, name), **k: Any
        ) -> Any:
            seen.append(ref_id)
            return _orig(ref_id, *a, **k)

        monkeypatch.setattr(store.chunks, name, spy)
    out = render_eye(store, _h(root), "fisheye+1hop")

    assert "  contains (9):" in out
    assert out.count("    me") == 5
    assert (
        f"… +4 more · {render_verb('get', 'memory', id=str(_h(root))).removesuffix('}')}"
        in out
    )
    assert '"q": "contains"' in out
    assert out.splitlines()[-1].startswith("search within:")
    assert "first line" in out
    # no per-member chunk reads; the focal node's own body is read at most once
    assert not set(seen) & set(members)
    assert seen.count(root) <= 1


def test_first_hop_shape_ignores_inbound_edges_from_retired_sources(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    target = _note(handler, "Target", "x")
    gone_src = _note(handler, "Gone src", "x")
    gone_dst = _note(handler, "Gone dst", "x")
    store.add_link(src_ref_id=gone_src, dst_ref_id=target, relation="related-to")
    store.add_link(src_ref_id=target, dst_ref_id=gone_dst, relation="related-to")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET retired_at = now() WHERE ref_id = ANY(%s)",
            ([gone_src, gone_dst],),
        )
    # inbound from retired source: unremovable, not counted; outbound: counted
    assert first_hop_shape(store, [target])[target] == (0, 0, 1)


def test_first_hop_shape_does_not_count_supersedes_tombstones(hub: Hub) -> None:
    """precis-memory-help's merge recipe: link the survivor ``supersedes`` the
    old node, then delete it — that edge is the record, not a dead end."""
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    survivor = _note(handler, "Survivor", "x")
    merged = _note(handler, "Merged away", "x")
    gone = _note(handler, "Gone dst", "x")
    store.add_link(src_ref_id=survivor, dst_ref_id=merged, relation="supersedes")
    store.add_link(src_ref_id=survivor, dst_ref_id=gone, relation="related-to")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET retired_at = now() WHERE ref_id = ANY(%s)",
            ([merged, gone],),
        )
    # the supersedes tombstone is not counted; the related-to dead end is
    assert first_hop_shape(store, [survivor])[survivor] == (0, 0, 1)


# ── view='members' paged listing (gr538449/gr538490) ───────────────────


def _member_rows(body: str) -> list[str]:
    return [ln for ln in body.splitlines() if ln.startswith("- ")]


def _next_offset(body: str) -> int:
    m = re.search(r'"offset": (\d+)', body)
    assert m is not None, body
    return int(m.group(1))


def test_members_view_pages_under_the_cap_with_a_next_line(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr538449: a hub's member list must enumerate in cap-sized chunks.
    Each page ends in ``next:`` with the offset of the first unshown
    member; pages never overlap or skip, so the walk reaches every
    member."""
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "700")
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    members = [_note(handler, f"Member {i}", f"body of member {i}") for i in range(12)]
    for m in members:
        _part_of(store, m, root)

    seen: list[str] = []
    body = handler.get(id=root, view="members").body
    while True:
        assert len(body.encode("utf-8")) <= 700
        rows = _member_rows(body)
        assert rows and not (set(seen) & set(rows))
        seen += rows
        if "next:" not in body:
            break
        body = handler.get(id=root, view="members", offset=_next_offset(body)).body
    assert len(seen) == len(members)
    # ref_id order — stable even when a mid-walk read bumps recency
    assert seen[0].startswith(f"- Member 0 ({_h(members[0])}")
    assert seen[-1].startswith(f"- Member {len(members) - 1} ({_h(members[-1])}")


def test_members_view_shows_title_hook_and_size(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    hooked = _note(handler, "Hooked", "body", hook="the hook text")
    bodied = _note(handler, "Bodied", "first line of body\nrest")
    for m in (hooked, bodied):
        _part_of(store, m, root)
    out = handler.get(id=root, view="members").body
    assert "2 part-of members" in out
    assert "the hook text" in out
    assert "first line of body" in out


def test_members_view_args_are_validated_and_refused_elsewhere(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    _part_of(store, _note(handler, "M", "x"), root)
    with pytest.raises(BadInput, match="non-negative"):
        handler.get(id=root, view="members", offset=-1)
    with pytest.raises(BadInput, match="non-negative"):
        handler.get(id=root, view="members", offset="two")
    with pytest.raises(BadInput, match="positive integer"):
        handler.get(id=root, view="members", depth=0)
    # offset on any other get shape is refused, never silently dropped
    with pytest.raises(BadInput, match="only apply"):
        handler.get(id=root, offset=2)
    with pytest.raises(BadInput, match="only apply"):
        handler.get(id=root, view="links", offset=2)
    out = handler.get(id=root, view="members", offset=99).body
    assert "no members past offset 99" in out
    assert 'next: get {"path": "memory/get"' in out
    leaf = _note(handler, "Leaf", "x")
    assert "has no part-of members" in handler.get(id=leaf, view="members").body


def test_members_view_depth_bounds_the_subtree(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    summary = _note(handler, "Summary", "s")
    detail = _note(handler, "Detail", "d")
    direct = _note(handler, "Direct", "d")
    _part_of(store, summary, root)
    _part_of(store, detail, summary)
    _part_of(store, direct, root)
    whole = handler.get(id=root, view="members").body
    assert {"- Summary", "- Detail", "- Direct"} == {
        ln.split(" (")[0] for ln in _member_rows(whole)
    }
    top = handler.get(id=root, view="members", depth=1).body
    assert {"- Summary", "- Direct"} == {ln.split(" (")[0] for ln in _member_rows(top)}
    assert "depth" in top.splitlines()[0]


def test_members_view_offset_past_the_first_page(hub: Hub) -> None:
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    _part_of(store, _note(handler, "M", "x"), root)
    out = handler.get(id=root, view="members", offset=1)
    assert "no members past offset 1" in out.body


def test_hub_eye_over_cap_names_the_members_continuation(
    runtime_with_store: PrecisRuntime, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr538449/gr538490: when a hub's fisheye+1hop exceeds the context
    cap, the fitted tail names the paged member listing as the way to
    read every member — not just a dead-end 'narrow' marker."""
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "700")
    store, handler = hub.live_store, MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    for i in range(10):
        _part_of(store, _note(handler, f"M{i}", f"body {i}"), root)
    out = runtime_with_store.dispatch(
        "get", {"kind": "memory", "id": root, "extent": "fisheye+1hop"}, fold=True
    )
    assert "… truncated" in out
    assert f"next: {render_verb('get', 'memory', id=root, view='members')}" in out


def test_members_page_size(hub: Hub) -> None:
    handler = MemoryHandler(hub=hub)
    root = _note(handler, "Root hub", "x", HUB)
    members = [_note(handler, f"Member {i}") for i in range(5)]
    for member in members:
        _part_of(hub.live_store, member, root)
    first = handler.get(id=root, view="members", page_size=3)
    assert len(_member_rows(first.body)) == 3
    assert _next_offset(first.body) == 3
    assert '"page_size": 3' in first.body
    second = handler.get(id=root, view="members", page_size=3, offset=3)
    assert len(_member_rows(second.body)) == 2
    assert not set(first.result_ids or []) & set(second.result_ids or [])
