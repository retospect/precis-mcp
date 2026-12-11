"""A document kind keeps its body as ordered pieces under one thing.

A throwaway kind declared here (as tests/test_mcpd_wrapper_core.py does with
Example) runs on a core database with the old Store doors poisoned and the old
content tables renamed away, so any old-layout read or write fails the test.
"""

from __future__ import annotations

import json
import runpy
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.derived import derive
from mcp_dispatch_pg.pool import Holder
from mcp_dispatch_pg.registry import link_type_put, type_put
from mcp_dispatch_pg.work import work_done, work_take

import precis.content as api
import precis.content.kinds as kinds_package
from precis import default_tags
from precis.content import gate, registry
from precis.content.document import DocumentHandler, Piece
from precis.content.handler import ConnectionSource
from precis.content.kinds.memory import MemoryHandler
from precis.embedder import MockEmbedder
from precis.errors import BadInput, Denied, Gone, NotFound, Unsupported
from precis.mcpd import _inventory as inventory
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    FAKE_EMBEDDER,
    forbid_old_doors,
    modules_on_path,
    old_tables_renamed,
    registry_rows,
)

THING, PARA, HEAD = "doctest", "doctest_para", "doctest_head"
OTHER, CAPTION = "doctest_other", "doctest_caption"
GENERATOR = Path(__file__).resolve().parents[1] / "scripts/gen_mcpd_wrappers.py"
TEXTS = [
    "Introduction alpha",
    "Methods beta",
    "Results gamma",
    "Discussion delta",
    "Closing epsilon",
]


class DocTest(DocumentHandler):
    type = THING
    code = "zdoc"
    piece_types = (PARA, HEAD)
    spec = replace(MemoryHandler.spec, kind=THING, title="Document test")


@pytest.fixture
def handler(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> DocTest:
    # A paragraph may sit under a heading (the copied nested shape) and under
    # another kind's thing (a piece type shared between kinds).
    for slug, code, parents in (
        (THING, "zdoc", []),
        (OTHER, "zdo", []),
        (HEAD, "zdh", [THING]),
        (PARA, "zdp", [THING, OTHER, HEAD]),
        # Not a piece type of DocTest: a record a copy may hang under a piece.
        (CAPTION, "zdc", [HEAD]),
    ):
        type_put(
            content_db,
            slug=slug,
            code=code,
            module="content-test",
            history=True,
            derive=["vector"],
            parents=parents,
        )
    if "related-to" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="related-to")
    forbid_old_doors(store, monkeypatch)
    old_tables_renamed(content_db)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    _drain(content, content_db)  # the seeded namespace tags' own work
    return DocTest(cast(ConnectionSource, pool), actor=ACTOR)


def _put(handler: DocTest, texts: list[str] = TEXTS, title: str = "A paper") -> int:
    pieces = [{"type": HEAD, "text": texts[0]}, *({"text": t} for t in texts[1:])]
    response = handler.put(title=title, text="Abstract", pieces=pieces)
    assert response.ref_id is not None
    return response.ref_id


def _body(handler: DocTest, thing: int) -> list[Record]:
    return handler.pieces(thing, limit=1000)


def _drain(content: Content, connection: psycopg.Connection[Any]) -> list[int]:
    """Do what `precis derive run` does for vectors; return the records taken."""
    holder = Holder("test", "drain", "1")
    taken = work_take(connection, "vector", holder, 100, timedelta(minutes=5))
    for work in taken:
        row = content.get(work.record)[0]
        derive(
            connection,
            record=row.id,
            of_hash=row.hash,
            actor=ACTOR,
            vector=MockEmbedder(dim=8).embed_one(row.text or ""),
            embedder=FAKE_EMBEDDER,
            part="body",
        )
        work_done(connection, row.id, "vector", holder)
    return sorted(work.record for work in taken)


def _edit(handler: DocTest, thing: int, texts: list[str]) -> str:
    """Replace the body; the first of TEXTS stays the heading wherever it goes."""
    pieces = [{"type": HEAD if t == TEXTS[0] else PARA, "text": t} for t in texts]
    return handler.edit(id=thing, pieces=pieces).body


@pytest.mark.db
def test_put_with_five_pieces_reads_back_in_order(
    handler: DocTest, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    thing = _put(handler)
    body = _body(handler, thing)
    assert [row.text for row in body] == TEXTS
    assert [row.type for row in body] == [HEAD, PARA, PARA, PARA, PARA]
    assert {row.root for row in body} == {thing}
    # The thing is embedded inline; its pieces are left to the derive drain.
    assert [v.record for v in content.vectors(thing)] == [thing]
    assert content.vectors([row.id for row in body]) == []
    assert _drain(content, content_db) == sorted(row.id for row in body)
    text = handler.get(id=thing).body
    assert [text.index(t) for t in TEXTS] == sorted(text.index(t) for t in TEXTS)
    assert "pieces 1–5 of 5" in text and "Next:" not in text


@pytest.mark.db
def test_an_edit_that_changes_one_piece_keeps_the_other_four(
    handler: DocTest, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    thing = _put(handler)
    before = _body(handler, thing)
    other = _put(handler, ["Elsewhere"], title="Another paper")
    content.link(other, "related-to", before[3].id)
    _drain(content, content_db)

    changed = [*TEXTS[:2], "Results gamma, revised", *TEXTS[3:]]
    assert "kept 4, added 1, retired 1, moved 0" in _edit(handler, thing, changed)

    after = _body(handler, thing)
    assert [row.text for row in after] == changed
    kept = [0, 1, 3, 4]
    assert [after[i].id for i in kept] == [before[i].id for i in kept]
    assert after[2].id != before[2].id
    # Only the changed piece is queued; the kept four keep their vectors.
    assert _drain(content, content_db) == [after[2].id]
    current = {
        v.record: v.current for v in content.vectors([before[i].id for i in kept])
    }
    assert current == {before[i].id: True for i in kept}
    # A link to a kept piece still resolves; the old wording follows to the new.
    assert [link.dst for link in content.links(other)] == [before[3].id]
    assert TEXTS[3] in handler.get(id=before[3].handle).body
    replaced = handler.get(id=before[2].handle).body
    assert f"was replaced by {after[2].handle}" in replaced


@pytest.mark.db
def test_reordering_moves_pieces_and_a_removal_without_successor_is_gone(
    handler: DocTest,
) -> None:
    thing = _put(handler)
    before = {row.text: row.id for row in _body(handler, thing)}
    # Content places only "after a sibling", so a new first piece costs one move.
    first = ["Prologue", *TEXTS]
    assert "kept 5, added 1, retired 0, moved 1" in _edit(handler, thing, first)
    after = _body(handler, thing)
    assert [row.text for row in after] == first
    assert [row.id for row in after[1:]] == [before[t] for t in TEXTS]

    swapped = [TEXTS[0], TEXTS[2], TEXTS[1], TEXTS[3]]
    assert "kept 4, added 0, retired 2, moved 1" in _edit(handler, thing, swapped)
    after = _body(handler, thing)
    assert [row.text for row in after] == swapped
    assert [row.id for row in after] == [before[t] for t in swapped]
    gone = content_handle(handler, before[TEXTS[4]])
    with pytest.raises(Gone):
        handler.get(id=gone)


def content_handle(handler: DocTest, id: int) -> str:
    with handler._request() as content:
        return content.get(id, follow=False)[0].handle


@pytest.mark.db
def test_append_adds_one_piece_at_the_end(handler: DocTest) -> None:
    thing = _put(handler)
    response = handler.put(id=thing, pieces=[{"text": "Postscript zeta"}])
    body = _body(handler, thing)
    assert [row.text for row in body] == [*TEXTS, "Postscript zeta"]
    assert response.result_ids == [body[-1].id]
    with pytest.raises(BadInput, match="cannot combine with an append"):
        handler.put(id=thing, text="x", pieces=[{"text": "y"}])


@pytest.mark.db
def test_a_plain_read_is_bounded_and_contents_list_handles(handler: DocTest) -> None:
    texts = [f"Paragraph {n} body" for n in range(25)]
    thing = _put(handler, texts)
    handle = content_handle(handler, thing)
    first = handler.get(id=thing).body
    assert "pieces 1–20 of 25" in first and "Paragraph 19 body" in first
    assert "Paragraph 20 body" not in first
    next_call = {"path": f"{THING}/get", "id": handle, "offset": 20, "limit": 20}
    assert f"get {json.dumps(next_call)}" in first.split("\nNext:\n", 1)[1]
    rest = handler.get(id=thing, offset=20).body
    assert "pieces 21–25 of 25" in rest and "Next:" not in rest
    contents = handler.get(id=thing, view="contents", limit=3).body
    body = _body(handler, thing)
    for n, row in enumerate(body[:3], 1):
        assert f"{n}. {row.handle} · {row.type} — Paragraph {n - 1} body" in contents
    assert body[3].handle not in contents
    # A piece is read by its own handle and names its thing.
    piece = handler.get(id=body[4].handle).body
    assert "Paragraph 4 body" in piece and f"In {handle}" in piece


@pytest.mark.parametrize(
    ("selector", "call"),
    [
        ("zdoc7~3", {"id": "zdoc7", "offset": 3, "limit": 1}),
        ("zdoc7~2..4", {"id": "zdoc7", "offset": 2, "limit": 3}),
        ("zdoc7/toc", {"id": "zdoc7", "view": "contents"}),
        (
            "zdoc7~2..4/toc",
            {"id": "zdoc7", "view": "contents", "offset": 2, "limit": 3},
        ),
        # Review repro: a range wider than max_read got an unexecutable limit.
        ("zdoc7~0..250", {"id": "zdoc7", "offset": 0, "limit": 200}),
    ],
)
def test_an_old_selector_refuses_with_the_exact_new_call(
    selector: str, call: dict[str, Any]
) -> None:
    pool = Mock()
    handler = DocTest(pool, actor=ACTOR)
    with pytest.raises(BadInput) as refused:
        handler.get(id=selector)
    assert refused.value.next == f"get {json.dumps({'path': f'{THING}/get', **call})}"
    if selector.endswith("~0..250"):
        assert "read the rest from offset 200 up to 250" in str(refused.value)
    pool.connection.assert_not_called()


@pytest.mark.parametrize(
    ("pieces", "match"),
    [
        ("text", "must be a list"),
        ([{"text": "a", "page": 1}], "page not available"),
        ([{"type": "memory", "text": "a"}], "not a piece of"),
        ([{"text": " "}], "needs text or a title"),
        ([{"text": "x" * 100_001}], "exceeds 100000 characters"),
        ([{"text": "x"}] * 1001, "at most 1000 pieces"),
    ],
)
def test_a_bad_body_refuses_before_borrowing_a_connection(
    pieces: Any, match: str
) -> None:
    pool = Mock()
    handler = DocTest(pool, actor=ACTOR)
    with pytest.raises(BadInput, match=match):
        handler.put(text="t", pieces=pieces)
    pool.connection.assert_not_called()


@pytest.mark.db
def test_search_folds_a_piece_hit_under_its_thing(handler: DocTest) -> None:
    first = _put(handler, ["Opening", "A zebra crossing", "Another zebra"], "First")
    second = _put(handler, ["Zebra herd", "Plain"], "Second")
    _put(handler, ["Nothing here"], "Third")
    found = handler.search(q="zebra", mode="words")
    assert sorted(found.result_ids or []) == sorted([first, second])
    pieces = {row.text: row.handle for row in _body(handler, first)}
    assert f"in {pieces['A zebra crossing']}" in found.body
    # limit counts things, not records.
    page = handler.search(q="zebra", mode="words", limit=1)
    assert page.result_count == 1 and '"offset": 1' in page.body
    rest = handler.search(q="zebra", mode="words", limit=1, offset=1)
    assert set((page.result_ids or []) + (rest.result_ids or [])) == {first, second}
    # Thing filters apply to the folded things.
    handler.tag(id=second, add=["topic:herd"])
    tagged = handler.search(q="zebra", mode="words", tags=["topic:herd"])
    assert tagged.result_ids == [second]


@pytest.mark.db
def test_find_in_document_searches_one_body(handler: DocTest) -> None:
    first = _put(handler, ["Opening", "A zebra crossing", "Plain", "Another zebra"])
    _put(handler, ["Zebra elsewhere"], "Second")
    body = _body(handler, first)
    found = handler.search(under=first, q="zebra", mode="words")
    assert sorted(found.result_ids or []) == sorted([body[1].id, body[3].id])
    ordered = handler.search(under=content_handle(handler, first), limit=2)
    assert ordered.result_ids == [body[0].id, body[1].id]
    with pytest.raises(BadInput, match="under takes a doctest handle"):
        handler.search(under=body[0].handle, q="zebra")


@pytest.mark.db
def test_retiring_the_thing_retires_its_pieces_and_restore_brings_them_back(
    handler: DocTest,
) -> None:
    thing = _put(handler)
    _edit(handler, thing, TEXTS[:4])  # the last piece leaves the body first
    live = _body(handler, thing)
    handler.delete(id=thing)
    with pytest.raises(Gone):
        handler.get(id=live[0].handle)
    assert len(handler.pieces(thing, retired=True)) == 5
    handler.delete(id=thing, restore=True)
    assert [row.id for row in _body(handler, thing)] == [row.id for row in live]


@pytest.mark.db
def test_a_copied_piece_is_read_by_its_old_handle(
    handler: DocTest, content: Content
) -> None:
    if not hasattr(DocumentHandler, "declared_arguments"):
        pytest.skip(
            "lane s1-names-slugs (old handles as names) has not landed; "
            "a piece's old handle resolves once ids resolve handle:<id>"
        )
    # The copy keeps a piece's old handle pc<old id> as a name (port-copy.md).
    thing = content.put(THING, title="Copied paper", text="Abstract")
    piece = content.put(
        PARA, text="Copied paragraph", under=thing.id, names=[("handle", "pc4242")]
    )
    read = handler.get(id="pc4242")
    assert read.ref_id == piece.id
    assert "Copied paragraph" in read.body and f"In {thing.handle}" in read.body


@pytest.mark.db
def test_an_owned_copied_paragraph_follows_to_its_revision(
    handler: DocTest, content: Content
) -> None:
    """Review repro: the copy gives pieces their thing's owner; a revision
    put without one could not be the successor, so the old handle died."""
    thing = content.put(THING, title="Owned", text="Abstract", owner=ACTOR)
    pieces = [
        content.put(PARA, text=text, under=thing.id, owner=ACTOR)
        for text in ("One", "Two", "Three")
    ]
    other = _put(handler, ["Elsewhere"], title="Citing paper")
    content.link(other, "related-to", pieces[1].id)
    body = [{"type": PARA, "text": t} for t in ("One", "Two, revised", "Three")]
    assert "kept 2, added 1, retired 1" in handler.edit(id=thing.id, pieces=body).body
    after = _body(handler, thing.id)
    assert after[1].owner == ACTOR
    assert content.get(pieces[1].id, follow=False)[0].replaced_by == after[1].id
    # The incoming link now reads through to the revision.
    assert [link.dst for link in content.links(other)] == [after[1].id]
    followed = handler.get(id=pieces[1].handle).body
    assert f"was replaced by {after[1].handle}" in followed
    assert "Two, revised" in followed


@pytest.mark.db
def test_a_nested_body_refuses_whole_replacement_before_writing(
    handler: DocTest, content: Content
) -> None:
    """Review repro: a copied paragraph under its heading; replacing the body
    with the paragraph alone retired the heading and stranded the paragraph."""
    thing = content.put(THING, title="Nested", text="Abstract")
    heading = content.put(HEAD, text="Heading", under=thing.id)
    content.put(PARA, text="Child", under=thing.id, parent=heading.id)
    before = [(row.id, row.retired_at) for row in _body(handler, thing.id)]
    with pytest.raises(Unsupported, match="nested pieces"):
        handler.edit(id=thing.id, pieces=[{"type": PARA, "text": "Child"}])
    assert [(row.id, row.retired_at) for row in _body(handler, thing.id)] == before


@pytest.mark.db
@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({"mode": "find-replace"}, "cannot combine with pieces"),
        ({"expect": "0" * 64}, "expect cannot combine with pieces"),
    ],
)
def test_a_body_edit_refuses_mode_and_expect(
    handler: DocTest, arguments: dict[str, Any], match: str
) -> None:
    """Review repros: find-replace with pieces=[] retired the whole body; a
    body-only expect checked a hash that body edits never change."""
    thing = _put(handler)
    with pytest.raises(BadInput, match=match):
        handler.edit(id=thing, pieces=[], **arguments)
    assert [row.text for row in _body(handler, thing)] == TEXTS


@pytest.mark.db
def test_a_piece_edit_keeps_the_body_limits_and_leaves_vectors_to_the_drain(
    handler: DocTest, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    thing = _put(handler)
    piece = _body(handler, thing)[1]
    _drain(content, content_db)
    with pytest.raises(BadInput, match="may not exceed 100000"):
        handler.edit(id=piece.handle, text="x" * 100_001)
    with pytest.raises(BadInput, match="may not exceed 100000"):
        handler.edit(id=piece.handle, old="beta", new="x" * 100_001)
    assert content.get(piece.id)[0].text == TEXTS[1]
    handler.edit(id=piece.handle, text="Methods beta, revised")
    assert content.get(piece.id)[0].text == "Methods beta, revised"
    assert content.vectors(piece.id) == []
    assert _drain(content, content_db) == [piece.id]


@pytest.mark.db
def test_search_pages_count_documents_of_this_kind_only(
    handler: DocTest, content: Content
) -> None:
    """Review repro: fifty matching pieces of one document hid the second
    document and its continuation; another kind's roots took page slots."""
    crowded = _put(handler, ["Opening", *(f"zebra {n}" for n in range(50))], "A")
    lone = _put(handler, ["Opening", "one zebra"], "B")
    foreign = content.put(OTHER, title="Other kind", text="Abstract")
    for n in range(60):
        content.put(PARA, text=f"zebra zebra {n}", under=foreign.id)
    found = handler.search(q="zebra", mode="words", limit=10)
    assert sorted(found.result_ids or []) == sorted([crowded, lone])
    first = handler.search(q="zebra", mode="words", limit=1)
    assert first.result_count == 1 and '"offset": 1' in first.body
    second = handler.search(q="zebra", mode="words", limit=1, offset=1)
    assert set((first.result_ids or []) + (second.result_ids or [])) == {
        crowded,
        lone,
    }
    assert '"offset": 2' not in second.body


@pytest.mark.db
def test_search_says_when_the_horizon_cuts_a_page(
    handler: DocTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two occurrences outrank one, so the first twenty ranked records are A's.
    crowded = _put(handler, ["Opening", *(f"zebra zebra {n}" for n in range(30))])
    _put(handler, ["Opening", "zebra"], "B")
    monkeypatch.setattr(DocTest, "search_horizon", 20)
    capped = handler.search(q="zebra", mode="words", limit=2)
    assert capped.result_ids == [crowded]
    assert "Searched the first 20 ranked matches" in capped.body
    assert '"offset"' not in capped.body


@pytest.mark.db
def test_find_in_document_honours_the_view_and_a_star_query_lists(
    handler: DocTest,
) -> None:
    thing = _put(handler, ["Opening", "A zebra crossing\nsecond line"])
    full = handler.search(under=thing, q="zebra", mode="words", view="full")
    assert "second line" in full.body and "### " in full.body
    listing = handler.search(q="*")
    plain = handler.search()
    assert listing.result_ids == plain.result_ids
    assert listing.body == plain.body


@pytest.mark.db
def test_a_record_of_any_type_under_a_piece_blocks_whole_replacement(
    handler: DocTest, content: Content
) -> None:
    """Review 2 repro: the nested guard read declared piece types only, so a
    heading with an undeclared caption under it was retired and the caption
    cut off the thing."""
    thing = content.put(THING, title="Captioned", text="Abstract")
    heading = content.put(HEAD, text="Heading", under=thing.id)
    caption = content.put(CAPTION, text="Caption", under=thing.id, parent=heading.id)
    with pytest.raises(Unsupported, match=f"nested pieces \\({caption.handle}"):
        handler.edit(id=thing.id, pieces=[])
    tree = content.find(under=thing.id, limit=10)
    assert isinstance(tree, list)
    assert [row.id for row in tree] == [heading.id, caption.id]


@pytest.mark.db
def test_hybrid_search_pages_are_disjoint_and_cover_every_document(
    handler: DocTest, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review 2 repro: the default (words + meaning) ranking was read with a
    pool that grew with the page, so page two repeated a document of page
    one and another was never shown."""
    assert content._embed is not None  # the default mode fuses both ranks
    documents = [
        _put(
            handler,
            [
                f"zebra {'stripe ' * (n % 7)}note {n}",
                *(f"zebra {n} {m}" for m in range(4)),
            ],
            title=f"Doc {n}",
        )
        for n in range(60)
    ]
    while _drain(content, content_db):
        pass
    calls: list[dict[str, Any]] = []
    find = Content.find

    def spy(self: Content, **arguments: Any) -> Any:
        if arguments.get("q") is not None:
            calls.append({k: arguments[k] for k in ("limit", "offset")})
        return find(self, **arguments)

    shown: list[int] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Content, "find", spy)
        for offset in range(0, 70, 10):
            page = handler.search(q="zebra", limit=10, offset=offset)
            shown.extend(page.result_ids or [])
    assert len(shown) == len(set(shown))
    assert sorted(shown) == sorted(documents)
    # One ranked read, the same for every page.
    assert calls and all(call == calls[0] for call in calls)


@pytest.mark.db
def test_an_append_with_session_default_tags_tags_the_new_piece(
    handler: DocTest, content: Content
) -> None:
    """Review 2 repro: dispatch merges PRECIS_DEFAULT_TAGS into every put of a
    note-like kind, and the append refused the injected tags."""
    thing = _put(handler)
    before = sorted(content.get(thing)[0].tags)
    arguments: dict[str, Any] = {"id": thing, "pieces": [{"text": "Postscript"}]}
    assert default_tags.apply_to_put_args(arguments, ("session:s2",))
    response = handler.put(**arguments)
    body = _body(handler, thing)
    assert [row.text for row in body] == [*TEXTS, "Postscript"]
    assert response.result_ids == [body[-1].id]
    assert "session:s2" in content.get(body[-1].id)[0].tags
    assert sorted(content.get(thing)[0].tags) == before


@pytest.mark.db
def test_the_protected_writers_refuse_another_kinds_root(
    handler: DocTest, content: Content
) -> None:
    """Review 2 repro: _replace_pieces trusted its root, so another kind's
    thing sharing a piece type lost its pieces."""
    foreign = content.put(OTHER, title="Other kind", text="Abstract")
    piece = content.put(PARA, text="Foreign paragraph", under=foreign.id)
    with handler._request() as bound:
        with pytest.raises(BadInput, match=f"not a {THING}"):
            handler._replace_pieces(bound, foreign, [])
        with pytest.raises(BadInput, match=f"not a {THING}"):
            handler._append_pieces(bound, foreign.id, [{"text": "Intruder"}])
        with pytest.raises(BadInput, match=f"not a {THING}"):
            handler._replace_pieces(bound, piece, [])
    assert content.get(piece.id, follow=False)[0].retired_at is None
    found = content.find(under=foreign.id, limit=10)
    assert isinstance(found, list) and [row.id for row in found] == [piece.id]


@pytest.mark.db
def test_the_protected_writers_validate_typed_and_mixed_pieces(
    handler: DocTest, content: Content
) -> None:
    """Review 2 repro: an all-Piece list skipped validation; a mixed list
    refused its Piece as a non-object."""
    thing = _put(handler)
    with handler._request() as bound:
        root = bound.get(thing, follow=False)[0]
        for bad, match in (
            (Piece("memory", None, "x"), "not a piece of"),
            (Piece(PARA, None, " "), "needs text or a title"),
            (Piece(PARA, None, "x" * 100_001), "exceeds 100000"),
        ):
            with pytest.raises(BadInput, match=match):
                handler._replace_pieces(bound, root, [bad])
            with pytest.raises(BadInput, match=match):
                handler._put_document(bound, title="t", text="", pieces=[bad])
        mixed: list[Piece | dict[str, Any]] = [
            Piece(HEAD, None, TEXTS[0]),
            {"text": "Mixed second"},
        ]
        change = handler._replace_pieces(bound, root, mixed)
    assert change.kept == 1 and change.added == 1
    assert [row.text for row in _body(handler, thing)] == [TEXTS[0], "Mixed second"]


@pytest.mark.db
def test_find_in_document_lists_an_untitled_piece_by_its_first_line(
    handler: DocTest,
) -> None:
    """Review 2 repro: the listing read a projection without text, so an
    untitled paragraph showed an empty first line."""
    thing = _put(handler, ["Opening words", "Second paragraph\nmore"])
    body = _body(handler, thing)
    listing = handler.search(under=thing).body
    assert f"- {body[1].handle} · {PARA} — Second paragraph" in listing
    assert f"- {body[0].handle} · {HEAD} — Opening words" in listing


def test_the_generated_wrapper_has_the_document_arguments(tmp_path: Path) -> None:
    # The registry finds a kind by its module: this one names the class above.
    module = (
        f"from {__name__} import DocTest\n\n\n"
        "class DocTestKind(DocTest):\n"
        "    spec = DocTest.spec\n"
    )
    with modules_on_path(kinds_package, tmp_path / "kinds", {THING: module}):
        cls = registry.handler_class(THING)
        assert issubclass(cls, DocTest)
        assert inventory.content_handlers([THING]) == {THING: cls}
        put = inventory.argument_set(cls, "put")
        edit = inventory.argument_set(cls, "edit")
        get = inventory.argument_set(cls, "get")
        assert {"pieces", "id"} <= put.keys() and "pieces" in edit
        assert {"offset", "limit"} <= get.keys()
        generate = runpy.run_path(str(GENERATOR))["main"]
        arguments = ["--core", "--kind", THING, "--out", str(tmp_path / "out")]
        assert generate(arguments) == 0
        text = (tmp_path / "out" / f"{THING}_core.py").read_text(encoding="utf-8")
        assert "pieces: list[dict[str, Any]] | None = None" in text
        assert "offset: int | None = None" in text
        assert '"contents"' in text
        assert generate([*arguments, "--check"]) == 0


# ── a piece's authority is its root's (train A review, finding 1) ────────────

SECRET, SOMEONE = "Unreadable zanzibar words", "someone-else"
FAKE_SECRET = "gh" + "p_" + "Q7" * 18


def _foreign_piece(content: Content) -> Record:
    """A paragraph (a piece type DocTest keeps) under an unserved kind's thing."""
    foreign = content.put(OTHER, title="Foreign thing", text="Abstract", owner=SOMEONE)
    return content.put(
        PARA, title="Secret title", text=SECRET, under=foreign.id, owner=SOMEONE
    )


def _as(monkeypatch: pytest.MonkeyPatch, **who: Any) -> None:
    """Every request after this runs as the given caller."""
    monkeypatch.setattr(gate, "principal", lambda **kw: gate.Principal(**who))


@pytest.mark.db
def test_a_piece_under_an_unserved_kind_stays_hidden_everywhere(
    handler: DocTest, content: Content
) -> None:
    """Review repro (a): the gate keyed a piece type to DocTest, so a
    paragraph under an unserved kind's thing read as a DocTest record."""
    piece = _foreign_piece(content)
    thing = _put(handler)
    own = _body(handler, thing)[1]
    hub = content.get(thing)[0]
    content.link(thing, "related-to", piece.id)
    content.link(thing, "related-to", own.id)
    for view in ("fisheye", "links"):
        body = handler.get(id=hub.handle, view=view).body
        assert SECRET not in body and "Secret title" not in body, view
        assert piece.handle not in body and own.handle in body, view
    for target in (piece.handle, piece.id):
        with pytest.raises(NotFound):
            handler.link(id=hub.handle, relation="related-to", target=target)
        with pytest.raises(NotFound):
            handler.put(text="A note", link=target)
        with pytest.raises(BadInput, match="under requires a readable"):
            handler.search(under=target)
        with pytest.raises(BadInput, match="parent requires a readable"):
            handler.search(parent=target)
        with pytest.raises(BadInput, match="parent requires a readable"):
            handler.search(q="zanzibar", parent=target)
    with pytest.raises(NotFound):
        handler.get(id=piece.handle)
    assert handler.record_type(piece.id) is None
    assert handler.record_type(own.id) == PARA
    assert [link.dst for link in content.links(thing)] == sorted([piece.id, own.id])


def _kind(slug: str, *, private: bool) -> type[DocumentHandler]:
    return cast(
        type[DocumentHandler],
        type(
            f"Kind_{slug}",
            (DocumentHandler,),
            {
                "type": slug,
                "code": "zdoc" if slug == THING else "zdo",
                "piece_types": (PARA,),
                "owner_private": private,
                "spec": replace(MemoryHandler.spec, kind=slug, title=slug),
            },
        ),
    )


@pytest.mark.db
@pytest.mark.parametrize("restricted", [THING, OTHER])
@pytest.mark.parametrize("how", ["owner_private", "disabled", "credential"])
def test_two_document_kinds_sharing_a_piece_type_judge_it_by_its_root(
    handler: DocTest,
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    restricted: str,
    how: str,
) -> None:
    """Review repro (b): with both kinds served, whichever sorted last owned
    "paragraph", leaking the restricted kind's pieces or hiding the other's.
    Both orders (the restricted kind sorting first and last), each gate."""
    allowed = OTHER if restricted == THING else THING
    classes = {
        restricted: _kind(restricted, private=how == "owner_private"),
        allowed: _kind(allowed, private=False),
    }
    served = registry.handler_class
    monkeypatch.setattr(api, "core_kinds", lambda: frozenset({"memory", THING, OTHER}))
    monkeypatch.setattr(
        registry, "handler_class", lambda kind: classes.get(kind) or served(kind)
    )
    assert PARA not in gate._declared()
    rows: dict[str, tuple[Record, Record]] = {}
    for slug in (restricted, allowed):
        thing = content.put(slug, title=f"{slug} thing", text="Abstract", owner=SOMEONE)
        text = SECRET if slug == restricted else "Readable paragraph"
        piece = content.put(PARA, text=text, under=thing.id, owner=SOMEONE)
        rows[slug] = (thing, piece)
    hub, shown = rows[allowed]
    _, hidden = rows[restricted]
    content.link(hub.id, "related-to", hidden.id)
    content.link(hub.id, "related-to", shown.id)
    _as(
        monkeypatch,
        disabled=frozenset({restricted} if how == "disabled" else ()),
        credential=(lambda kind, id: kind != restricted)
        if how == "credential"
        else None,
    )
    door = classes[allowed](handler._pool, actor=ACTOR)
    for view in ("fisheye", "links"):
        body = door.get(id=hub.handle, view=view).body
        assert SECRET not in body and hidden.handle not in body, (view, body)
        assert shown.handle in body, (view, body)
    assert door.record_type(hidden.id) is None
    assert door.record_type(shown.id) == PARA
    with door._request():
        verdicts = gate.check_read(door._principal(), [hidden, shown], door=door)
    assert verdicts[0] is not None and verdicts[1] is None
    with pytest.raises(NotFound):
        door.link(id=hub.handle, relation="related-to", target=hidden.handle)
    # Named through its own kind's door, the piece is judged by its root too.
    other = classes[restricted](handler._pool, actor=ACTOR)
    with pytest.raises(NotFound):
        other.get(id=hidden.handle)
    assert classes[allowed](handler._pool, actor=ACTOR).get(id=shown.handle).body


@pytest.mark.db
def test_a_fisheye_reads_the_roots_of_its_pieces_in_one_statement(
    handler: DocTest, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate reads every root of a batch at once: the same statements for
    one piece neighbour as for sixty, and none for a batch without pieces."""

    def hub(count: int) -> tuple[int, str]:
        thing = _put(handler, ["Hub opening"], title=f"Hub {count}")
        source = _put(handler, [f"Piece {n}" for n in range(count)], title="Source")
        pieces = _body(handler, source)
        for row in pieces:
            content.link(thing, "related-to", row.id)
        return thing, pieces[-1].handle

    small, large = hub(1), hub(60)
    sent: list[int] = []
    get = Content.get

    def counted(self: Content, *args: Any, **kw: Any) -> list[Record]:
        sent.append(1)
        return get(self, *args, **kw)

    monkeypatch.setattr(Content, "get", counted)

    def statements(hub: tuple[int, str]) -> int:
        before = len(sent)
        body = handler.get(id=hub[0], view="fisheye", depth=1, limit=70).body
        assert hub[1] in body and gate.HIDDEN not in body, body
        return len(sent) - before

    assert statements(small) == statements(large)
    with handler._request():
        before = len(sent)
        hub_row = content.get(small[0])
        assert len(sent) == before + 1
        assert gate.check_read(handler._principal(), hub_row, door=handler) == [None]
        assert len(sent) == before + 1


# ── DocumentHandler's own doors ask the gate (train A review, finding 2) ─────


@pytest.mark.db
def test_a_read_only_run_writes_no_body(
    handler: DocTest, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    thing = _put(handler)
    _as(monkeypatch, read_only=True)
    with pytest.raises(Denied):
        handler.put(id=thing, pieces=[{"text": "Appended"}])
    with pytest.raises(Denied):
        handler.put(title="New", pieces=[{"text": "Created"}])
    assert [row.text for row in _body(handler, thing)] == TEXTS
    assert content.find(types=THING, count=True) == 1


@pytest.mark.db
def test_a_body_write_refuses_system_tags(handler: DocTest) -> None:
    thing = _put(handler)
    with pytest.raises(BadInput, match="system-owned"):
        handler.put(id=thing, pieces=[{"text": "x"}], tags=["DREAM:consolidated"])
    assert [row.text for row in _body(handler, thing)] == TEXTS


@pytest.mark.db
@pytest.mark.parametrize("system", [False, True], ids=["caller", "system"])
def test_a_body_write_refuses_a_user_secret_tag(
    handler: DocTest, content: Content, system: bool
) -> None:
    """An append's tags pass check_write, which refuses the tag for the system
    principal too (gr8888969); a new thing's are refused by its put."""
    thing = _put(handler)
    handler._system = system
    for name in ("user_secret:alice", "USER-SECRET:alice"):
        with pytest.raises(BadInput, match="not enforced on the new layout"):
            handler.put(id=thing, pieces=[{"text": "x"}], tags=[name])
        with pytest.raises(BadInput, match="not enforced on the new layout"):
            handler.put(title="New", pieces=[{"text": "y"}], tags=[name])
    assert [row.text for row in _body(handler, thing)] == TEXTS
    assert content.find(types=THING, count=True) == 1


@pytest.mark.db
def test_a_body_write_masks_a_credential(handler: DocTest, content: Content) -> None:
    piece = {"title": f"key {FAKE_SECRET}", "text": f"token {FAKE_SECRET}"}
    thing = handler.put(title="Keys", pieces=[piece]).ref_id
    assert thing is not None
    handler.put(id=thing, pieces=[piece])
    stored = _body(handler, thing)
    assert len(stored) == 2
    handler.edit(id=thing, pieces=[piece, {"text": f"more {FAKE_SECRET}"}])
    stored = [*stored, *_body(handler, thing)]
    for row in stored:
        assert FAKE_SECRET not in f"{row.title} {row.text}"
    assert "<redacted:" in (stored[-1].text or "")


@pytest.mark.db
def test_an_owner_private_document_answers_absent_to_everyone_else(
    handler: DocTest, content: Content
) -> None:
    class PrivateDoc(DocTest):
        owner_private = True

    # The door's caller has no viewer, so SOMEONE's records are not theirs.
    door = PrivateDoc(handler._pool, actor=ACTOR)
    thing = content.put(THING, title="Private", text="Abstract", owner=SOMEONE)
    piece = content.put(PARA, text=SECRET, under=thing.id, owner=SOMEONE)
    for call in (
        lambda: door.get(id=thing.handle),
        lambda: door.get(id=piece.handle),
        lambda: door.pieces(thing.id),
        lambda: door.put(id=thing.id, pieces=[{"text": "Intruder"}]),
        lambda: door.edit(id=thing.id, pieces=[{"text": "Intruder"}]),
        lambda: door.edit(id=piece.handle, text="Intruder"),
    ):
        with pytest.raises(NotFound):
            call()
    for scope in (thing.id, thing.handle):
        with pytest.raises(BadInput, match="under"):
            door.search(under=scope)
    body = door.search(q="zanzibar").body
    assert thing.handle not in body and SECRET not in body
    assert door.record_type(piece.id) is None
    found = content.find(under=thing.id, limit=10)
    assert isinstance(found, list) and [row.id for row in found] == [piece.id]


@pytest.mark.db
def test_a_document_listing_shows_no_thing_the_credential_refuses(
    handler: DocTest,
) -> None:
    """gr8888540 for this kind: the things a search lists (plain, folded with
    piece hits) were produced by a query, so the per-id credential applies."""
    shown = _put(handler, ["Quokka shown paragraph"], title="Shown paper")
    refused = _put(handler, ["Quokka refused paragraph"], title="Refused paper")
    handles = {thing: content_handle(handler, thing) for thing in (shown, refused)}

    def judge(kind: str, id: int) -> bool:
        return id != refused

    with gate.credential(judge):
        for body in (
            handler.search().body,
            handler.search(q="quokka", mode="words").body,
        ):
            assert handles[refused] not in body and "Refused paper" not in body
            assert "refused paragraph" not in body, body
            assert handles[shown] in body, body
        with pytest.raises(BadInput, match="under"):
            handler.search(under=refused, q="quokka")
