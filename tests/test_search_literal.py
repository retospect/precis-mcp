"""gr503537: ``search(mode='literal')`` — exact substring over chunk text.

``mode='literal'`` is the ILIKE leg: case-insensitive substring match
over ``chunks.text`` with ``%`` / ``_`` escaped, same kind/tag/retired
fences as the other legs. ``mode='verbatim'`` is keyword containment
plus a phrase substring fallback whenever :func:`_verbatim_backstop`
bounds the scan — ref-scoped or ref-id-set (gr518172), and the memory
corpus unscoped (gr662452).
"""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.handlers.memory import MemoryHandler
from precis.store import Store
from tests.conftest import id_of


def _memory(store: Store) -> MemoryHandler:
    return MemoryHandler(hub=Hub(store=store))


def test_literal_finds_exact_substring(store: Store) -> None:
    """The gripe's shape: a filename literal in a body is a literal hit.
    Since gr662452 the memory corpus carries the verbatim substring
    backstop unscoped too — a verbatim dedup check now finds it as well."""
    memory = _memory(store)
    path = "./src/precis/cli/memory_mirror.py"
    mid = id_of(memory.put(text=f"the mirror writes files under {path} daily").body)

    literal = {h.ref_id for h in memory.search_hits(q=path, mode="literal")}
    assert mid in literal
    verbatim = {h.ref_id for h in memory.search_hits(q=path, mode="verbatim")}
    assert mid in verbatim


@pytest.mark.parametrize("mode", ["lexical", "verbatim"])
def test_memory_search_finds_digits_inside_body_handle(store: Store, mode: str) -> None:
    memory = _memory(store)
    mid = id_of(
        memory.put(title="Retirement evidence", text="Prior evidence: [me199973].").body
    )
    memory.put(title="Other evidence", text="Prior evidence: [me199974].")

    rendered = memory.search(q="199973", mode=mode, scope="body")
    assert rendered.result_ids == [mid]
    assert [hit.ref_id for hit in memory.search_hits(q="199973", mode=mode)] == [mid]
    assert memory.search(q="199973", mode=mode, scope="title").result_count == 0


@pytest.mark.parametrize("mode", ["lexical", "verbatim", "hybrid"])
def test_memory_search_finds_full_handle_inside_body_url(hub: Hub, mode: str) -> None:
    """gr826545: PostgreSQL indexes a URL as a token, not each path component."""
    memory = MemoryHandler(hub=hub)
    mid = id_of(
        memory.put(
            title="Actuation notes",
            text="See https://example.invalid/memory/me338226 for the record.",
        ).body
    )
    assert memory.search(q="me338226", mode=mode).result_ids == [mid]
    assert memory.search(q="me338226", mode=mode, scope="title").result_count == 0


def test_memory_hybrid_search_finds_reported_body_terms(hub: Hub) -> None:
    memory = MemoryHandler(hub=hub)
    mid = id_of(
        memory.put(
            title="Prototype notes",
            text="The Mechacard uses a neodymium solenoid for bead actuation during lysis.",
        ).body
    )
    query = "neodymium solenoid bead actuation mechacard lysis"
    assert memory.search(q=query, mode="hybrid").result_ids == [mid]


@pytest.mark.parametrize("mode", ["lexical", "verbatim"])
def test_memory_search_finds_full_handle_in_body(store: Store, mode: str) -> None:
    """gr826786: a handle query must find the body that cites it even
    when the handle sits inside a larger alphanumeric token — tsvector
    can never surface ``me199973`` out of ``wibbleme199973``, so only
    the substring path can pass. The ``gr`` spelling pins that the
    scan covers every two-letter handle prefix, not just ``me``."""
    memory = _memory(store)
    mid = id_of(
        memory.put(
            title="Embedded evidence", text="Prior evidence: wibbleme199973."
        ).body
    )
    grid = id_of(
        memory.put(title="Gripe evidence", text="Dup-suggest: wibblegr199973.").body
    )
    memory.put(title="Other evidence", text="Prior evidence: [me199974].")

    rendered = memory.search(q="me199973", mode=mode, scope="body")
    assert rendered.result_ids == [mid]
    assert [hit.ref_id for hit in memory.search_hits(q="me199973", mode=mode)] == [mid]
    assert memory.search(q="gr199973", mode=mode, scope="body").result_ids == [grid]
    assert memory.search(q="me199973", mode=mode, scope="title").result_count == 0


def test_literal_requires_the_phrase(store: Store) -> None:
    """literal requires the phrase verbatim; words apart don't match."""
    memory = _memory(store)
    mid = id_of(memory.put(text="alpha in the head … and beta in the tail").body)
    literal = {h.ref_id for h in memory.search_hits(q="alpha beta", mode="literal")}
    assert mid not in literal


def test_literal_percent_is_data(store: Store) -> None:
    memory = _memory(store)
    hit = id_of(memory.put(text="discount was 50% off list").body)
    other = id_of(memory.put(text="discount was 50000 off list").body)

    found = {h.ref_id for h in memory.search_hits(q="50% off", mode="literal")}
    assert hit in found
    assert other not in found


def test_literal_scoped_by_tags(store: Store) -> None:
    memory = _memory(store)
    tagged = id_of(memory.put(text="holds xyzzy-marker", tags=["topic:a"]).body)
    id_of(memory.put(text="holds xyzzy-marker", tags=["topic:b"]).body)

    hits = memory.search(q="xyzzy-marker", mode="literal", tags=["topic:a"])
    assert f"memory {tagged}" in hits.body
    assert "1 memory" in hits.body


def test_literal_blank_query_returns_nothing(store: Store) -> None:
    memory = _memory(store)
    memory.put(text="anything at all")
    assert memory.search_hits(q="   ", mode="literal") == []


@pytest.mark.parametrize("mode", ["lexical", "verbatim", "hybrid"])
def test_memory_search_finds_bracketed_handle_in_body(store: Store, mode: str) -> None:
    """gr826868: ``[me34465]`` in a body is found by its bracketed spelling."""
    memory = _memory(store)
    mid = id_of(
        memory.put(title="Cites handle", text="Superseded by [me34465] today.").body
    )
    memory.put(title="Other", text="Superseded by [me34466] today.")
    assert memory.search(q="[me34465]", mode=mode, scope="body").result_ids == [mid]
