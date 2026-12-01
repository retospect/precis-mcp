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

from precis.dispatch import Hub
from precis.handlers.plan import PlanHandler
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
    assert store.links_for(paper_id) == []


def test_prefixed_handle_and_path_edits_reconcile(
    store: Store, runtime_with_store: PrecisRuntime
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

    # A path-form id resolves only inside the handler; the receipt's
    # ref_id carries the node to the sync.
    out = dispatch(
        "edit",
        {
            "kind": "taxon",
            "id": "zirconium standard",
            "__extras__": {"meta": {"definition": "no sources named now"}},
        },
    )
    assert "[error:" not in out
    assert store.links_for(paper_id) == []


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
