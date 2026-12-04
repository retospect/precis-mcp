"""Dispatch-level mention reconciliation after ref-backed writes (gr746600).

``sync_write_mentions`` runs after every put/edit whose handler does not
own its mention sync. These tests pin its receipt-address ladder: a batch
of handle ids under an explicit ``kind=``, a ``kind:``-prefixed handle, a
handler-resolved ``ref_id`` and a plan node's ``pe<N>`` chunk handle —
spellings dispatch leaves unrewritten, which ``get_ref``'s cite-key
string path alone cannot resolve.
"""

from __future__ import annotations

import re

import pytest

from precis.dispatch import Hub
from precis.handlers.plan import PlanHandler
from precis.handlers.taxon import TaxonHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.utils.handle_registry import format_handle
from tests._refs import insert_gripe


def _paper_handle(store: Store, slug: str) -> tuple[int, str]:
    ref = store.insert_ref(kind="paper", slug=slug, title="Evidence")
    return ref.id, format_handle("paper", ref.id)


def test_batch_edit_handles_reconcile_mentions(
    store: Store, runtime_with_store: PrecisRuntime
) -> None:
    paper_id, paper_handle = _paper_handle(store, "batch-evidence")
    first = insert_gripe(store, "first grouse")
    second = insert_gripe(store, "second grouse")
    dispatch = runtime_with_store.dispatch
    out = dispatch(
        "edit",
        {
            "kind": "gripe",
            "id": [f"gr{first.id}", f"gr{second.id}"],
            "title": f"grounded in [{paper_handle}]",
        },
    )
    assert "[error:" not in out
    edges = store.links_for(paper_id, direction="in")
    assert {edge.src_ref_id for edge in edges} == {first.id, second.id}
    assert {edge.meta["auto"] for edge in edges} == {"mention"}

    out = dispatch(
        "edit",
        {
            "kind": "gripe",
            "id": [f"gr{first.id}", f"gr{second.id}"],
            "title": "no sources named",
        },
    )
    assert "[error:" not in out
    # gr826807: the dropped mentions' edges stay, each hinted in the ack.
    edges = store.links_for(paper_id, direction="in")
    assert {edge.src_ref_id for edge in edges} == {first.id, second.id}
    assert out.count("came from a mention you just removed") == 2


@pytest.mark.parametrize(
    "address", ["zirconium standard", "material standards/zirconium standard"]
)
def test_prefixed_handle_and_path_edits_reconcile(
    address: str, store: Store, runtime_with_store: PrecisRuntime
) -> None:
    paper_id, paper_handle = _paper_handle(store, "prefixed-evidence")
    dispatch = runtime_with_store.dispatch
    out = dispatch(
        "put",
        {
            "kind": "taxon",
            "text": "zirconium standard — a definition without sources.",
            "__extras__": {"dedup": False},
        },
    )
    assert "[error:" not in out
    m = re.search(r"\btn(\d+)\b", out)
    assert m is not None, f"no taxon handle in ack: {out!r}"
    node_id = int(m.group(1))

    taxon = TaxonHandler(hub=Hub(store=store))
    parent = taxon.put(
        text="material standards — specifications for materials.", dedup=False
    )
    parent_handle = re.search(r"\btn\d+\b", parent.body)
    assert parent_handle is not None, parent.body
    taxon.link(id=node_id, target=parent_handle[0], rel="specialises")

    # A kind:-prefixed handle id reaches the handler (and the sync)
    # unrewritten; the handle decoder resolves it kind-checked.
    out = dispatch(
        "edit",
        {
            "kind": "taxon",
            "id": f"taxon:tn{node_id}",
            "__extras__": {"meta": {"definition": f"grounded in [{paper_handle}]"}},
        },
    )
    assert "[error:" not in out
    (edge,) = store.links_for(paper_id, direction="in")
    assert edge.src_ref_id == node_id
    assert edge.meta["auto"] == "mention"

    # Both term and path addresses have a pre-edit snapshot.
    out = dispatch(
        "edit",
        {
            "kind": "taxon",
            "id": address,
            "__extras__": {"meta": {"definition": "no sources named now"}},
        },
    )
    assert "[error:" not in out
    (edge,) = store.links_for(paper_id, direction="in")
    assert edge.src_ref_id == node_id
    assert f"came from a mention you just removed: {paper_handle}." in out


def test_plan_node_edit_reconciles_mentions(
    store: Store, runtime_with_store: PrecisRuntime
) -> None:
    paper_id, paper_handle = _paper_handle(store, "plan-evidence")
    plan = PlanHandler(hub=Hub(store=store))
    project = store.insert_ref(kind="todo", slug=None, title="proj").id
    plan.put(id="p", title="Doc", project=project)
    ack = plan.put(id="p", text="first node", at={"last": True}).body
    m = re.search(r"pe\d+", ack)
    assert m is not None, f"no plan node handle in ack: {ack!r}"
    node = m.group(0)

    dispatch = runtime_with_store.dispatch
    out = dispatch(
        "edit", {"kind": "plan", "id": node, "text": f"grounded in [{paper_handle}]"}
    )
    assert "[error:" not in out
    chunk = store.drafts.get_draft_chunk(node, kind="plan")
    assert chunk is not None
    (edge,) = store.links_for(paper_id, direction="in")
    assert edge.src_ref_id == chunk.ref_id
    assert edge.meta["auto"] == "mention"

    # Editing the mention out keeps the generated edge and hints at it
    # (gr826807) — the removal call names the plan by its slug, the only
    # spelling the plan link door resolves.
    out = dispatch("edit", {"kind": "plan", "id": node, "text": "no sources named"})
    assert "[error:" not in out
    (edge,) = store.links_for(paper_id, direction="in")
    assert edge.src_ref_id == chunk.ref_id
    assert (
        f"this link came from a mention you just removed: {paper_handle}. "
        "Keep it (default) or drop it: "
        'create {"path": "plan/link", "id": "p", "target": "<handle>", "rel": "related-to", "mode": "remove"}'
    ) in out

    # The hinted call works against the plan door.
    ack = plan.link(id="p", target=paper_handle, rel="related-to", mode="remove").body
    assert "-1 link" in ack
    assert store.links_for(paper_id, direction="in") == []


def test_make_edit_hints_at_a_removable_tree_edge(
    store: Store, runtime_with_store: PrecisRuntime
) -> None:
    paper_id, paper_handle = _paper_handle(store, "assembly-evidence")
    dispatch = runtime_with_store.dispatch
    slug = "assembly"
    assert "[error:" not in dispatch("put", {"kind": "make", "id": slug})
    made = dispatch(
        "put", {"kind": "make", "id": slug, "text": f"Fit per [{paper_handle}]"}
    )
    step = re.search(r"\bmk\d+\b", made)
    assert step is not None, made
    receipt = dispatch("edit", {"kind": "make", "id": step[0], "text": "Fit the part"})
    assert f"came from a mention you just removed: {paper_handle}." in receipt
    (edge,) = store.links_for(paper_id, direction="in")
    ref = store.get_ref(kind="make", id=slug)
    assert ref is not None and edge.src_ref_id == ref.id
    receipt = dispatch(
        "link",
        {
            "kind": "make",
            "id": slug,
            "target": paper_handle,
            "rel": "related-to",
            "mode": "remove",
        },
    )
    assert "-1 link" in receipt
    assert store.links_for(paper_id, direction="in") == []
