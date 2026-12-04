"""The mcpd proof seed corpus is realistic, stable, and queryable."""

from __future__ import annotations

from precis.store import Store
from precis.store.types import TODO_BODY_KIND
from tests._mcpd_seed import _GRIPES, _MEMORIES, _PAPERS, _TODOS, seed


def _single_chunk_text(store: Store, ref_id: int, chunk_kind: str) -> str:
    chunks = store.chunks.list_chunks_for_ref_by_kind(ref_id, chunk_kind)
    assert len(chunks) == 1
    return chunks[0].text


def test_seed_returns_stable_handles(store: Store) -> None:
    handles = seed(store)

    assert handles == {
        "papers": {
            spec.slug: f"pa{index}" for index, spec in enumerate(_PAPERS, start=1)
        },
        "memories": {
            spec.key: f"me{index}" for index, spec in enumerate(_MEMORIES, start=13)
        },
        "todos": {
            spec.key: f"td{index}" for index, spec in enumerate(_TODOS, start=19)
        },
        "gripes": {
            spec.key: f"gr{index}" for index, spec in enumerate(_GRIPES, start=23)
        },
    }


def test_seed_populates_papers_with_abstracts(store: Store) -> None:
    handles = seed(store)

    assert len(handles["papers"]) == 12
    calibration_abstracts = 0
    for spec in _PAPERS:
        ref = store.get_ref(kind="paper", id=spec.slug)
        assert ref is not None
        assert ref.title == spec.title
        assert ref.year == spec.year
        abstract = _single_chunk_text(store, ref.id, "card_abstract")
        assert abstract == spec.abstract
        calibration_abstracts += "calibration" in abstract.lower()
    assert calibration_abstracts == 2
    assert len({spec.title for spec in _PAPERS}) == 12
    assert len({spec.abstract for spec in _PAPERS}) == 12

    hits = store.chunks.search_chunks(q="calibration", mode="lexical", kind="paper")
    assert {ref.id for _chunk, ref, _score in hits} == {
        int(handles["papers"]["seed-calibration-review-2023"].removeprefix("pa")),
        int(handles["papers"]["seed-calibration-transfer-2024"].removeprefix("pa")),
    }


def test_seed_populates_numeric_kinds_and_statuses(store: Store) -> None:
    handles = seed(store)

    for spec in _MEMORIES:
        ref_id = int(handles["memories"][spec.key].removeprefix("me"))
        ref = store.get_ref(kind="memory", id=ref_id)
        assert ref is not None
        assert ref.title == spec.title
        assert _single_chunk_text(store, ref_id, "memory_body") == spec.body

    statuses = []
    for spec in _TODOS:
        ref_id = int(handles["todos"][spec.key].removeprefix("td"))
        ref = store.get_ref(kind="todo", id=ref_id)
        assert ref is not None
        assert ref.title == spec.title
        assert ref.prio == spec.prio
        assert _single_chunk_text(store, ref_id, TODO_BODY_KIND) == spec.body
        tags = {str(tag) for tag in store.tags_for(ref_id)}
        assert f"STATUS:{spec.status}" in tags
        statuses.append(spec.status)
    assert statuses.count("open") == 3
    assert statuses.count("done") == 1

    for spec in _GRIPES:
        ref_id = int(handles["gripes"][spec.key].removeprefix("gr"))
        ref = store.get_ref(kind="gripe", id=ref_id)
        assert ref is not None
        assert ref.title == spec.title
        assert _single_chunk_text(store, ref_id, "gripe_body") == spec.body


def test_seed_uses_three_topic_tags_and_one_link(store: Store) -> None:
    handles = seed(store)

    open_tags: set[str] = set()
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT t.value FROM tags t "
            "JOIN ref_tags rt ON rt.tag_id = t.tag_id "
            "WHERE t.namespace = 'OPEN'"
        ).fetchall()
        open_tags = {str(row[0]) for row in rows}

    assert open_tags == {
        "topic:calibration",
        "topic:spectroscopy",
        "project:bench-upgrade",
    }

    memory_id = int(handles["memories"]["literature-synthesis"].removeprefix("me"))
    paper_id = int(handles["papers"]["seed-calibration-review-2023"].removeprefix("pa"))
    links = store.links_for(memory_id, direction="out", relation="cites")
    assert len(links) == 1
    assert links[0].dst_ref_id == paper_id
