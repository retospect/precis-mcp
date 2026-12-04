"""``get(kind='draft', view='cited-papers')`` against a real store
(gr725269): a cited stub with a DOI and a held paper without one come
back as rows with the right codes, citing chunk and next calls. The
collation itself is pinned DB-free in ``tests/test_citation_table.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.handlers.draft import DraftHandler
from tests.workers._helpers import seed_chunk, seed_ref


@pytest.fixture
def draft(hub: Hub) -> DraftHandler:
    return DraftHandler(hub=hub)


def test_cited_papers_view_lists_each_cited_paper(
    store: Any, draft: DraftHandler
) -> None:
    stub = seed_ref(store, title="Stub Landmark", kind="paper")
    store.insert_ref_identifiers(
        stub,
        [
            ("doi", "10.1000/stub-landmark", "manual"),
            ("cite_key", "stub2020", "manual"),
        ],
    )
    held = seed_ref(store, title="Held Paper", kind="paper")
    store.insert_ref_identifiers(held, [("cite_key", "held2021", "manual")])
    seed_chunk(store, ref_id=held, text="grounding passage")

    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    draft.put(id="cited-basic", title="Dossier", project=proj)
    ref = store.get_ref(kind="draft", id="cited-basic")
    tail = store.drafts.reading_order(ref.id)[-1]
    draft.put(
        id="cited-basic",
        chunk_kind="paragraph",
        text=f"A landmark result [pa{stub}]. Another [pa{held}].",
        at={"after": tail.dc},
    )
    para = store.drafts.reading_order(ref.id)[-1]

    body = draft.get(id="cited-basic", view="cited-papers").body
    assert "2 cited" in body
    assert f"pa{stub}" in body and f"pa{held}" in body
    assert para.dc in body
    assert "never" in body and "no_doi" in body
    assert 'create {"path": "paper/put", "doi": "10.1000/stub-landmark"}' in body
    assert '"check": "unchecked"' in body

    only = draft.get(
        id="cited-basic", view="cited-papers", args={"only": "missing"}
    ).body
    assert f"pa{stub}" in only
    assert "showing only=missing (1)" in only
