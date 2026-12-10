"""The shared search door: package-backed selection and SQL-free contracts."""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from importlib.metadata import version
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

import precis.content as api
from precis.content._search import FAN_OUT_ONLY
from precis.content.handler import ConnectionSource
from precis.content.kinds.memory import MemoryHandler
from precis.errors import BadInput, Unsupported
from precis.testing.content import (
    ACTOR,
    register_type,
    seed_created_at,
    seed_expired_tagging,
    seed_presentation,
    seed_vector,
)
from precis.utils.search_merge import SearchHit
from tests.test_content_handler import NoteHandler


@pytest.fixture
def record() -> Record:
    return Record(
        id=1,
        handle="cn1",
        type=NoteHandler.type,
        title="Title",
        text="Exact body",
        data={},
        root=None,
        parent=None,
        pos=None,
        owner=ACTOR,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        created_by=ACTOR,
        edited_at=None,
        edited_by=None,
        retired_at=None,
        replaced_by=None,
        hash=b"h" * 32,
        blob=None,
        bytes=None,
        tags=[],
        state={},
    )


@pytest.fixture
def handler(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> MemoryHandler:
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return MemoryHandler(cast(ConnectionSource, pool), actor=ACTOR)


@pytest.fixture
def stub(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[MemoryHandler, Mock]:
    connection = SimpleNamespace(transaction=nullcontext)
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    content = Mock(spec=Content)
    content._embed = object()
    content.find.return_value = []
    content.links.return_value = []
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return MemoryHandler(cast(ConnectionSource, pool), actor=ACTOR), content


@pytest.mark.parametrize(
    ("spelling", "by"),
    [
        ("words", "words"),
        ("lexical", "words"),
        ("meaning", "meaning"),
        ("semantic", "meaning"),
        ("both", "both"),
        ("hybrid", "both"),
        (None, "both"),
        (" LEXICAL ", "words"),
    ],
)
def test_current_and_package_mode_spellings_choose_the_same_package_path(
    stub: tuple[MemoryHandler, Mock], spelling: str | None, by: str
) -> None:
    handler, content = stub
    handler.search(q="term", mode=spelling)
    assert content.find.call_count == 1
    assert content.find.call_args.kwargs["by"] == by
    assert content.find.call_args.kwargs["types"] == "memory"


REFUSED = (
    "page_size",
    "page",
    "status",
    "link",
    "sort",
    "group_by",
    "agg",
    "closed_since",
    "closed_until",
    "exclude_ref_ids",
    "include_ref_ids",
    "semantic_exclude_ref_ids",
    "chunk_scope",
    "include_speculative",
    "id_min",
    "id_max",
    "project",
    "tag_prefixes",
    "comments",
    "_cohort_scope",
    "scope",
    "depth",
    "space",
    "min_chars",
    "min_reads",
    "detector",
    "members",
    "query_vec",
    "recency",
    "quotas",
    "facets",
    "header",
    "body",
    "near",
    "among",
    "retired",
    "order",
    "mark",
    "types",
)


@pytest.mark.parametrize("argument", REFUSED)
@pytest.mark.parametrize("door", ["search", "search_hits"])
def test_an_unbuilt_argument_refuses_by_name_even_when_null(
    stub: tuple[MemoryHandler, Mock], argument: str, door: str
) -> None:
    handler, content = stub
    if door == "search_hits" and argument in FAN_OUT_ONLY:
        # The fan-out's own names are mapped or dropped, never refused.
        assert handler.search_hits(**{argument: None}) == []
        return
    with pytest.raises(BadInput, match=argument):
        getattr(handler, door)(**{argument: None})
    content.find.assert_not_called()


@pytest.mark.parametrize("mode", ["literal", "verbatim", "typo", "", 1])
def test_unbuilt_modes_refuse_their_name(
    stub: tuple[MemoryHandler, Mock], mode: Any
) -> None:
    with pytest.raises(BadInput, match="mode") as caught:
        stub[0].search(q="term", mode=mode)
    assert repr(mode) in str(caught.value)


@pytest.mark.parametrize(
    "arguments",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"offset": -1},
        {"offset": "1"},
        {"q": 3},
        {"tags": "SPACE:repo-dev"},
        {"without": [None]},
        {"count": 1},
        {"count": ""},
        {"view": ""},
        {"since": "yesterday"},
        {"until": 1},
        {"parent": False},
    ],
)
def test_malformed_arguments_raise_bad_input(
    stub: tuple[MemoryHandler, Mock], arguments: dict[str, Any]
) -> None:
    with pytest.raises(BadInput):
        stub[0].search(**arguments)


@pytest.mark.parametrize(
    "view",
    [
        "count",
        "ids",
        "list",
        "body",
        "reads",
        "shape",
        "smells",
        "rulings",
        "meta",
        "fisheye",
        "toc",
    ],
)
def test_unbuilt_views_refuse_by_name(
    stub: tuple[MemoryHandler, Mock], view: str
) -> None:
    with pytest.raises(BadInput, match=view):
        stub[0].search(view=view)


def test_no_embedder_refuses_meaning_and_discloses_both_even_on_an_empty_page(
    stub: tuple[MemoryHandler, Mock],
) -> None:
    handler, content = stub
    content._embed = None
    with pytest.raises(Unsupported, match="embedder") as caught:
        handler.search(q="term", mode="meaning")
    assert "configure" in str(caught.value)
    content.find.assert_not_called()
    result = handler.search(q="term", mode="both")
    assert "Meaning search is off" in result.body
    assert content.find.call_args.kwargs["by"] == "words"
    assert "Meaning search is off" not in handler.search(mode="meaning").body


@pytest.mark.parametrize("q", [None, "", "  ", "*"])
def test_match_all_spellings_use_the_listing_path(
    stub: tuple[MemoryHandler, Mock], q: str | None
) -> None:
    stub[0].search(q=q)
    assert stub[1].find.call_args.kwargs["q"] is None


def test_a_package_filter_error_keeps_the_present_bad_input_class(
    stub: tuple[MemoryHandler, Mock],
) -> None:
    stub[1].find.side_effect = ValueError("where key unknown is not declared")
    with pytest.raises(BadInput, match="unknown"):
        stub[0].search(where={"unknown": True})


def test_query_counts_refuse_instead_of_answering_the_unrelated_filtered_total(
    stub: tuple[MemoryHandler, Mock],
) -> None:
    with pytest.raises(BadInput, match="q with count"):
        stub[0].search(q="term", count=True)
    with pytest.raises(BadInput, match="count"):
        stub[0].search_hits(count=True)
    stub[1].find.assert_not_called()


def test_hits_keep_the_package_score_order_handle_and_snippet(
    stub: tuple[MemoryHandler, Mock],
    record: Record,
) -> None:
    handler, content = stub
    # A memory search finds memory rows; the gate judges each one it lists.
    memory = replace(record, type="memory")
    rows = [
        replace(memory, rank=0.032, snippet="package <b>term</b>"),
        replace(memory, id=2, handle="cn2", rank=0.016),
    ]
    content.find.return_value = rows
    response = handler.search(q="term")
    hits = handler.search_hits(q="term")
    assert response.result_ids == [hit.ref_id for hit in hits] == [1, 2]
    assert [hit.score for hit in hits] == [0.032, 0.016]
    assert [hit.uhandle for hit in hits] == ["cn1", "cn2"]
    assert all(isinstance(hit, SearchHit) for hit in hits)
    assert (
        "package <b>term</b>" in response.body
        and "package <b>term</b>" in hits[0].preview
    )
    content._embed = None
    assert "Meaning search is off" in handler.search_hits(q="term")[0].preview


def test_a_full_page_echoes_every_selector_in_a_replayable_next_call(
    stub: tuple[MemoryHandler, Mock],
    record: Record,
) -> None:
    handler, content = stub
    # A memory search finds memory rows; the gate judges each one it lists.
    content.find.return_value = [replace(record, type="memory")]
    # The under scope is a record this door may read: one of a served kind.
    content.get.return_value = [replace(record, type="memory")]
    arguments: dict[str, Any] = dict(
        q="term",
        mode="lexical",
        tags=["SPACE:repo-dev"],
        without=["STATUS:done"],
        since="2026-01-01T00:00:00Z",
        until=datetime(2026, 2, 1, tzinfo=UTC),
        under="cn1",
        parent=1,
        owner="account",
        where={"key": "value"},
        view="full",
        limit=1,
        offset=4,
    )
    response = handler.search(**arguments)
    assert "\n\nNext:\n" in response.body
    next_call = json.loads(response.body.rsplit("\tsearch ", 1)[1])
    assert next_call.pop("t") == "memory"
    assert next_call["offset"] == 5
    assert next_call == {
        **arguments,
        "until": arguments["until"].isoformat(),
        "offset": 5,
    }
    handler.search(**next_call)
    assert content.find.call_args.kwargs["offset"] == 5
    assert content.find.call_args.kwargs["under"] == 1
    assert content.find.call_args.kwargs["since"].tzinfo == UTC
    assert "Next:" not in handler.search(limit=2).body


def test_memory_listing_is_one_line_and_keeps_only_its_index_namespaces(
    stub: tuple[MemoryHandler, Mock],
    record: Record,
) -> None:
    stub[1].find.return_value = [
        replace(
            record,
            type="memory",  # a memory listing's row, as the gate judges it
            title="Two\nlines",
            data={"hook": "A\nhook"},
            tags=[
                "SPACE:repo-dev",
                "section:gotchas",
                "STATUS:open",
                "project:memory",
                "private:noise",
            ],
        )
    ]
    body = stub[0].search().body
    assert len(body.splitlines()) == 1
    assert all(
        text in body
        for text in ("cn1", "Two lines", "A hook", "SPACE:repo-dev", "section:gotchas")
    )
    assert "private:noise" not in body
    assert stub[1].find.call_args.kwargs["view"] == "keywords"


@pytest.mark.db
def test_a_listing_is_newest_first_and_offset_pages_it(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    rows = [
        content.put("memory", title=title, text=title)
        for title in ("Old", "Middle", "New")
    ]
    for day, row in enumerate(rows, 1):
        seed_created_at(content_db, row.id, datetime(2026, 1, day, tzinfo=UTC))
    first = handler.search(limit=2)
    assert first.result_ids == [rows[2].id, rows[1].id]
    assert first.body.endswith('"t": "memory"}')
    last = handler.search(limit=2, offset=2)
    assert last.result_ids == [rows[0].id] and "Next:" not in last.body


@pytest.mark.db
def test_words_find_both_title_and_body_and_keep_the_package_snippet(
    handler: MemoryHandler,
    content: Content,
) -> None:
    title = content.put("memory", title="Saffron", text="A flower")
    body = content.put("memory", title="A spice", text="Saffron grows here")
    content.put("memory", title="Unrelated", text="An unrelated record")
    response = handler.search(q="saffron", mode="words")
    assert set(response.result_ids or []) == {title.id, body.id}
    assert "<b>" in response.body


@pytest.mark.db
def test_meaning_finds_the_nearest_of_three_with_the_fake_embedder(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    rows = [
        content.put("memory", title=str(i), text=text)
        for i, text in enumerate(("red", "green", "blue"))
    ]
    for row, text in zip(rows, ("red", "green", "blue"), strict=True):
        seed_vector(content_db, row, text)
    result = handler.search(q="green", mode="meaning", limit=3)
    assert result.result_ids and result.result_ids[0] == rows[1].id


@pytest.mark.db
def test_both_ranks_the_record_found_by_words_and_meaning_first(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    both = content.put("memory", title="Saffron", text="Saffron saffron")
    words = content.put("memory", title="Spice", text="Saffron")
    meaning = content.put("memory", title="Other", text="Other")
    for row, text in ((both, "saffron"), (words, "distant"), (meaning, "saffron")):
        seed_vector(content_db, row, text)
    response = handler.search(q="saffron", mode="both", limit=3)
    hits = handler.search_hits(q="saffron", mode="both", limit=3)
    assert response.result_ids == [hit.ref_id for hit in hits]
    assert response.result_ids[0] == both.id
    assert hits[0].score > hits[-1].score


@pytest.mark.db
def test_tag_names_pass_as_written_and_without_excludes_a_carried_tag(
    handler: MemoryHandler,
    content: Content,
) -> None:
    keep = content.put("memory", text="Keep", tags=["SPACE:repo-dev", "topic"])
    content.put("memory", text="Drop", tags=["SPACE:repo-dev", "STATUS:done"])
    content.put("memory", text="Other", tags=["SPACE:research"])
    assert handler.search(
        tags=["SPACE:repo-dev"], without=["STATUS:done"]
    ).result_ids == [keep.id]
    assert handler.search(tags=["topic"]).result_ids == [keep.id]


@pytest.mark.db
def test_an_expired_tagging_does_not_match_or_count(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    row = content.put("memory", text="Expired", tags=["STATUS:open"])
    seed_expired_tagging(
        content_db,
        record=row.id,
        tag="STATUS:open",
        at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    assert handler.search(tags=["STATUS:open"]).result_ids == []
    assert handler.search(count="STATUS").body == "{}"
    assert handler.search(without=["STATUS:open"]).result_ids == [row.id]


@pytest.mark.db
def test_since_and_until_include_their_boundaries_for_listings_and_ranked_hits(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    rows = [content.put("memory", text="Saffron") for _ in range(3)]
    for day, row in enumerate(rows, 1):
        seed_created_at(content_db, row.id, datetime(2026, 1, day, tzinfo=UTC))
    window: dict[str, Any] = {
        "since": "2026-01-02T00:00:00Z",
        "until": "2026-01-02T00:00:00Z",
    }
    assert handler.search(**window).result_ids == [rows[1].id]
    assert handler.search(q="saffron", mode="words", **window).result_ids == [
        rows[1].id
    ]


@pytest.mark.db
def test_a_retired_record_is_absent_from_listing_words_and_meaning(
    handler: MemoryHandler,
    content: Content,
) -> None:
    row = content.put("memory", text="Saffron")
    content.retire(row.id)
    assert handler.search().result_ids == []
    assert handler.search(q="saffron", mode="words").result_ids == []
    assert handler.search(q="saffron", mode="meaning").result_ids == []


@pytest.mark.db
def test_an_edit_replaces_the_old_word_matches(
    handler: MemoryHandler,
    content: Content,
) -> None:
    row = content.put("memory", title="Title", text="Saffron")
    handler.edit(id=row.id, text="Cinnamon")
    assert handler.search(q="cinnamon", mode="words").result_ids == [row.id]
    assert handler.search(q="saffron", mode="words").result_ids == []


@pytest.mark.db
def test_an_edit_replaces_the_old_meaning_vector(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    if version("mcp-dispatch-pg") in ("0.1.0a1", "0.1.0a2"):
        pytest.xfail("package embeds at write time from 0.1.0a3")
    edited = content.put("memory", text="Saffron")
    other = content.put("memory", text="Cinnamon")
    handler.edit(id=edited.id, text="Cinnamon")
    expected = content.find(types="memory", q="Cinnamon", by="meaning")
    assert isinstance(expected, list)
    assert {row.id for row in expected} == {edited.id, other.id}
    assert expected[0].rank == pytest.approx(1.0)
    assert expected[1].rank == pytest.approx(1.0)
    assert handler.search(q="Cinnamon", mode="meaning").result_ids == [
        row.id for row in expected
    ]


@pytest.mark.db
def test_count_answers_a_number_or_numbers_per_namespace_value(
    handler: MemoryHandler,
    content: Content,
) -> None:
    for status in ("open", "open", "done"):
        content.put("memory", text=status, tags=[f"STATUS:{status}"])
    assert handler.search(count=True).body == "3"
    assert json.loads(handler.search(count="STATUS").body) == {"open": 2, "done": 1}
    assert handler.search(tags=["STATUS:open"], count=True).body == "2"


@pytest.mark.db
def test_view_changes_the_hit_level_and_keeps_kind_hooks(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    row = content.put("memory", title="Title", text="Complete original body")
    seed_presentation(
        content_db, row, summary="Stored synopsis", keywords=["keyword-term"]
    )
    summary = handler.search(view="summary").body
    keywords = handler.search(view="keywords").body
    full = handler.search(view="full").body
    assert "Stored synopsis" in summary and "Complete original body" not in summary
    assert "keyword-term" in keywords and "Stored synopsis" not in keywords
    assert "Complete original body" in full and row.handle in full


@pytest.mark.db
def test_an_unknown_where_key_is_refused_by_the_package(
    handler: MemoryHandler,
) -> None:
    with pytest.raises(BadInput, match="unknown"):
        handler.search(where={"unknown": "value"})


@pytest.mark.db
def test_owner_under_and_parent_are_package_filters_for_the_toy_kind(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_type(content_db, type=NoteHandler.type, code=NoteHandler.code)
    root = content.put(NoteHandler.type, title="Root", owner=ACTOR)
    child = content.put(NoteHandler.type, text="Saffron", under=root.id, owner=ACTOR)
    nested = content.put(
        NoteHandler.type, text="Nested", under=root.id, parent=child.id
    )
    content.put(NoteHandler.type, text="Saffron elsewhere")
    content.put("memory", text="Saffron of another kind")
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    handler = NoteHandler(cast(ConnectionSource, pool), actor=ACTOR)
    assert "search" not in NoteHandler.__dict__
    assert handler.search(
        q="saffron", mode="words", under=root.handle, owner=ACTOR
    ).result_ids == [child.id]
    assert handler.search(parent=child.handle).result_ids == [nested.id]
    assert (
        handler.search_hits(q="saffron", mode="words", under=root.id)[0].ref_id
        == child.id
    )
