"""Shared tag, link and retirement doors; database setup lives in helpers."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.content import Link

import precis.content as api
from precis._result_budget import fit_result_body
from precis.content import registry
from precis.content._relations import render_links
from precis.content.handler import ConnectionSource, ContentHandler
from precis.content.kinds.memory import MemoryHandler
from precis.errors import BadInput, Gone, NotFound, ResultBudgetExceeded
from precis.protocol import KindSpec
from precis.testing.content import ACTOR, data_counts, register_type


class NoteHandler(ContentHandler):
    type = "content-note"
    code = "cn"
    spec = KindSpec(kind=type, title="Note", description="A toy prose kind.")


@pytest.fixture
def handler(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> MemoryHandler:
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return MemoryHandler(cast(ConnectionSource, pool), actor=ACTOR)


@pytest.mark.parametrize(
    ("door", "argument"),
    [
        *[
            ("tag", name)
            for name in ("reason", "ttl_days", "expires_at", "expires", "note")
        ],
        *[
            ("link", name)
            for name in ("mode", "meta", "reason", "lazy", "create", "mint_lazy")
        ],
        *[
            ("delete", name)
            for name in (
                "reason",
                "dry_run",
                "superseded_by",
                "force",
                "scan_mentions",
                "infer_successor",
                "migrate_links",
                "repair_todos",
                "receipt",
                "options",
            )
        ],
    ],
)
def test_an_unsupported_argument_refuses_by_name_before_connecting(
    door: str, argument: str
) -> None:
    pool = Mock()
    handler = MemoryHandler(pool, actor=ACTOR)
    with pytest.raises(BadInput, match=argument):
        getattr(handler, door)(**{argument: None})
    pool.connection.assert_not_called()


@pytest.mark.parametrize("operation", ["add", "remove"])
@pytest.mark.parametrize(
    "name",
    [
        "STALE:retracted-premise",
        "retracted-premise",
        "DREAM:acquire",
        "DREAM:consolidated",
        "acquire",
        "consolidated",
        "AUDIT:missing-route",
        "SRC:primary",
        "CACHE:fresh",
        "DENSITY:dense",
    ],
)
def test_a_detector_or_provenance_tag_refuses_by_name(
    operation: str, name: str
) -> None:
    pool = Mock()
    handler = MemoryHandler(pool, actor=ACTOR)
    with pytest.raises(BadInput, match=name):
        handler.tag(id=1, **{operation: [name]})
    pool.connection.assert_not_called()


@pytest.mark.parametrize(
    "name", ["", "two words", "topic:", ":value", "a:b:c", "x" * 201]
)
def test_a_malformed_tag_refuses_before_connecting(name: str) -> None:
    pool = Mock()
    with pytest.raises(BadInput, match="add"):
        MemoryHandler(pool, actor=ACTOR).tag(id=1, add=[name])
    pool.connection.assert_not_called()


@pytest.mark.parametrize("door", ["tag", "link", "delete"])
def test_a_new_mutation_door_requires_arguments(door: str) -> None:
    pool = Mock()
    with pytest.raises(BadInput):
        getattr(MemoryHandler(pool, actor=ACTOR), door)()
    pool.connection.assert_not_called()


def test_relation_and_rel_cannot_both_be_supplied() -> None:
    pool = Mock()
    with pytest.raises(BadInput, match="relation or rel"):
        MemoryHandler(pool, actor=ACTOR).link(
            id=1, target=2, relation="cites", rel="cites"
        )
    pool.connection.assert_not_called()


def test_link_rendering_orients_inverse_names_deduplicates_and_keeps_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = cast(Record, SimpleNamespace(id=1, handle="cn1", title="Source"))
    target = cast(
        Record,
        SimpleNamespace(
            id=2,
            handle="cn2",
            title="Target",
            type="memory",
            owner=None,
            retired_at=None,
        ),
    )
    handler = MemoryHandler(Mock(), actor=ACTOR)
    symmetric = Link(1, 1, "related-to", 2, None, "Target", None, 1, None)
    citation = Link(2, 1, "cited-by", 2, None, "Target", "Evidence\ncontinued", 1, None)
    unpaired = Link(3, 1, "see-also", 2, None, "Target", None, 1, None)
    content = Mock(spec=Content)
    content.links.side_effect = lambda id, incoming=False: (
        [symmetric, citation, unpaired] if incoming else [symmetric]
    )
    content.get.return_value = [target]
    monkeypatch.setattr(
        api,
        "link_types",
        lambda content: {
            "related-to": (None, True),
            "cites": ("cited-by", False),
            "cited-by": (None, False),
            "see-also": (None, False),
        },
    )
    assert render_links(handler, content, source).splitlines() == [
        "cn1 related-to cn2 — Target",
        "cn1 cites cn2 — Target; note: Evidence continued",
        "cn1 incoming see-also cn2 — Target",
    ]
    content.get.assert_called_once_with([2], view="keywords", follow=False, mark=None)


@pytest.mark.db
def test_a_tag_can_be_added_and_removed_with_the_resulting_tags_reported(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", text="A tagged record")
    added = handler.tag(id=row.handle, add=["topic:alpha", "plain"])
    assert set(content.get(row.id)[0].tags) == {"topic:alpha", "plain"}
    assert "Tags: plain, topic:alpha" in added.body
    removed = handler.tag(id=row.id, remove=["topic:alpha"])
    assert content.get(row.id)[0].tags == ["plain"]
    assert "Removed topic:alpha" in removed.body and "Tags: plain" in removed.body


@pytest.mark.db
def test_a_batch_tags_every_record_or_none_when_one_handle_is_absent(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    first = content.put("memory", text="First")
    second = content.put("memory", text="Second")
    before = data_counts(content_db)
    with pytest.raises(NotFound, match="absent"):
        handler.tag(id=[first.handle, "me999999999", second.id], add=["topic:atomic"])
    assert content.get(first.id)[0].tags == content.get(second.id)[0].tags == []
    assert data_counts(content_db) == before
    result = handler.tag(id=[first.handle, second.id], add=["topic:atomic"])
    assert result.result_ids == [first.id, second.id]
    assert all(
        row.tags == ["topic:atomic"] for row in content.get([first.id, second.id])
    )


@pytest.mark.db
@pytest.mark.parametrize("namespace", ["STATUS", "PRIO", "alert-state"])
def test_a_single_valued_namespace_replaces_and_names_its_earlier_value(
    handler: MemoryHandler, content: Content, namespace: str
) -> None:
    row = content.put("memory", text="Single", tags=[f"{namespace}:old"])
    result = handler.tag(id=row.id, add=[f"{namespace}:new"])
    assert content.get(row.id)[0].tags == [f"{namespace}:new"]
    assert f"Replaced {namespace}:old" in result.body
    assert f"Tags: {namespace}:new" in result.body


@pytest.mark.db
def test_an_open_namespace_keeps_several_values(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", text="Open", tags=["topic:first"])
    result = handler.tag(id=row.id, add=["topic:second", "topic:third"])
    assert set(content.get(row.id)[0].tags) == {
        "topic:first",
        "topic:second",
        "topic:third",
    }
    assert "Replaced" not in result.body


@pytest.mark.db
def test_removing_an_absent_tag_says_so_and_creates_nothing(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    row = content.put("memory", text="Unchanged", tags=["plain"])
    before = data_counts(content_db)
    result = handler.tag(id=row.id, remove=["topic:absent"])
    assert "topic:absent: not present; unchanged" in result.body
    assert content.get(row.id)[0].tags == ["plain"]
    assert data_counts(content_db) == before


@pytest.mark.db
def test_a_link_and_its_note_are_read_from_both_sides_under_the_true_names(
    handler: MemoryHandler, content: Content
) -> None:
    first = content.put("memory", title="First", text="First body")
    second = content.put("memory", title="Second", text="Second body")
    result = handler.link(
        id=first.handle, relation="cites", target=second.id, note="Evidence"
    )
    forward = f"{first.handle} cites {second.handle} — Second; note: Evidence"
    backward = f"{second.handle} cited-by {first.handle} — First; note: Evidence"
    assert forward in result.body and backward in result.body
    assert handler.get(id=first.id, view="links").body == forward
    assert handler.get(id=second.id, view="links").body == backward
    assert content.links(first.id, types="cites")[0].note == "Evidence"
    repeated = handler.link(id=first.id, relation="cites", target=second.id)
    assert forward in repeated.body and backward in repeated.body


@pytest.mark.parametrize(
    "args",
    [
        {"id": "me1", "view": "links", "offset": value}
        for value in (True, -1, 0.5, "1", None)
    ]
    + [
        {"id": ["me1", "me2"], "view": "links", "offset": 1},
        {"id": "me1", "view": "full", "offset": 1},
    ],
)
def test_link_offset_needs_one_memory_and_a_nonnegative_integer(
    args: dict[str, Any],
) -> None:
    pool = Mock()
    with pytest.raises(BadInput, match="offset"):
        MemoryHandler(pool, actor=ACTOR).get(**args)
    pool.connection.assert_not_called()


@pytest.mark.db
def test_link_page_reserves_redirect_and_does_not_skip_an_oversized_edge(
    handler: MemoryHandler, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = content.put("memory", text="Old")
    focus = content.put("memory", text="New")
    content.retire(old.id, replaced_by=focus.id)
    for title in ("First", "界" * 150):
        target = content.put("memory", title=title, text="Target")
        content.link(focus.id, "cites", target.id)
    response = handler.get(id=old.handle, view="links", mark=None)
    assert response.budget_fit is not None
    page = response.budget_fit(250)
    assert page.startswith(f"{old.handle} was replaced by {focus.handle}.\n\n")
    assert "First" in page and f'"id": "{focus.handle}"' in page
    assert '"offset": 1' in page
    size = len(page.encode())
    assert response.budget_fit(size) == page
    assert response.budget_fit(len(response.body.encode())) == response.body
    suffix = "\n[hint] résumé"
    monkeypatch.setenv(
        "PRECIS_TOOL_RESULT_CONTEXT_BYTES", str(size + len(suffix.encode()))
    )
    fitted = fit_result_body(
        response.body + suffix,
        verb="get",
        kind="memory",
        context_limited=True,
        targeted_hint=None,
        structured_fit=response.budget_fit,
        suffix=suffix,
    )
    assert fitted == page + suffix
    with pytest.raises(ResultBudgetExceeded):
        response.budget_fit(size - 1)
    rest = handler.get(id=focus.handle, view="links", offset=1, mark=None)
    assert "界" * 150 in rest.body
    assert rest.budget_fit is not None
    with pytest.raises(ResultBudgetExceeded):
        rest.budget_fit(250)


@pytest.mark.db
def test_an_inverse_name_stores_the_same_canonical_link(
    handler: MemoryHandler, content: Content
) -> None:
    first = content.put("memory", text="First")
    second = content.put("memory", text="Second")
    handler.link(id=first.id, rel="cites", target=second.handle)
    original = content.links(first.id, types="cites")[0]
    handler.link(id=second.id, relation="cited-by", target=first.id)
    assert content.links(first.id, types="cites")[0].id == original.id
    assert len(content.links(second.id, types="cited-by")) == 1


@pytest.mark.db
def test_an_unknown_relation_lists_the_installations_known_relations(
    handler: MemoryHandler, content: Content
) -> None:
    first = content.put("memory", text="First")
    second = content.put("memory", text="Second")
    with pytest.raises(BadInput, match="unknown relation") as failure:
        handler.link(id=first.id, relation="unknown-relation", target=second.id)
    assert failure.value.options == sorted(api.link_types(content))
    assert "cites" in str(failure.value) and "cited-by" in str(failure.value)
    assert content.links(first.id, types="cites") == []


@pytest.mark.db
@pytest.mark.parametrize(
    "target", ["me999999999", "skill:uncreated", "file:uncreated", "part:uncreated"]
)
def test_an_absent_target_refuses_by_name_and_creates_nothing(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
    target: str,
) -> None:
    row = content.put("memory", text="Source")
    before = data_counts(content_db)
    with pytest.raises(NotFound, match="target"):
        handler.link(id=row.id, relation="cites", target=target)
    assert data_counts(content_db) == before


@pytest.mark.db
def test_a_target_can_be_an_existing_name_on_another_kind(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_type(content_db, type=NoteHandler.type, code=NoteHandler.code)
    # The other kind is one this layout serves: a target of a kind no door
    # serves is refused as absent.
    entries = {
        **registry.entries(),
        NoteHandler.type: registry.KindEntry(
            kind=NoteHandler.type,
            code=NoteHandler.code,
            storage="core",
            handler=(__name__, "NoteHandler"),
        ),
    }
    monkeypatch.setattr(registry, "entries", lambda: entries)
    source = content.put("memory", text="Source")
    target = content.put(
        NoteHandler.type,
        title="Named note",
        text="Note",
        names=[("local", "named-note")],
    )
    handler.link(id=source.id, relation="cites", target="local:named-note")
    assert content.links(source.id, types="cites")[0].dst == target.id
    assert (
        f"cites {target.handle} — Named note"
        in handler.get(id=source.id, view="links").body
    )


@pytest.mark.db
def test_removing_one_link_removes_it_from_both_sides_and_keeps_other_relations(
    handler: MemoryHandler, content: Content
) -> None:
    first = content.put("memory", text="First")
    second = content.put("memory", text="Second")
    handler.link(id=first.id, relation="cites", target=second.id)
    handler.link(id=first.id, relation="supports", target=second.id)
    result = handler.link(
        id=second.id, relation="cited-by", target=first.id, remove=True
    )
    assert "Removed" in result.body
    assert content.links(first.id, types="cites") == []
    assert content.links(second.id, types="cited-by") == []
    assert "cites" not in handler.get(id=first.id, view="links").body
    assert "cited-by" not in handler.get(id=second.id, view="links").body
    assert len(content.links(first.id, types="supports")) == 1


@pytest.mark.db
def test_a_symmetric_link_is_shown_once_and_an_unpaired_incoming_link_is_labelled(
    handler: MemoryHandler, content: Content
) -> None:
    first = content.put("memory", title="First", text="First")
    second = content.put("memory", title="Second", text="Second")
    handler.link(id=first.id, relation="related-to", target=second.id)
    assert (
        handler.get(id=first.id, view="links").body
        == f"{first.handle} related-to {second.handle} — Second"
    )
    assert (
        handler.get(id=second.id, view="links").body
        == f"{second.handle} related-to {first.handle} — First"
    )
    handler.link(id=first.id, relation="see-also", target=second.id)
    assert (
        f"{second.handle} incoming see-also {first.handle}"
        in handler.get(id=second.id, view="links").body
    )


@pytest.mark.db
def test_delete_retires_and_find_no_longer_returns_the_record(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", text="Retire me")
    result = handler.delete(id=row.handle)
    assert "Retired" in result.body and '"restore": true' in result.body
    assert content.get(row.id, follow=False)[0].retired_at is not None
    with handler._request():
        assert row.id not in [hit.id for hit in handler._find()]
    with pytest.raises(Gone, match="retired"):
        handler.get(id=row.id)


@pytest.mark.db
def test_replaced_by_makes_get_explain_and_read_the_successor(
    handler: MemoryHandler, content: Content
) -> None:
    old = content.put("memory", text="Old body")
    successor = content.put(
        "memory", text="Successor body", names=[("local", "successor")]
    )
    handler.delete(id=old.id, replaced_by="local:successor")
    assert content.get(old.id, follow=False)[0].replaced_by == successor.id
    result = handler.get(id=old.handle)
    assert f"replaced by {successor.handle}" in result.body
    assert "Successor body" in result.body
    with handler._request():
        assert old.id not in [hit.id for hit in handler._find()]


@pytest.mark.db
@pytest.mark.parametrize("successor_state", ["absent", "retired", "self", "other-kind"])
def test_an_invalid_successor_refuses_without_retiring_the_subject(
    handler: MemoryHandler,
    content: Content,
    content_db: psycopg.Connection[Any],
    successor_state: str,
) -> None:
    row = content.put("memory", text="Keep live")
    successor = content.put("memory", text="Successor")
    if successor_state == "retired":
        content.retire(successor.id)
    if successor_state == "other-kind":
        register_type(content_db, type=NoteHandler.type, code=NoteHandler.code)
        successor = content.put(NoteHandler.type, text="Another kind")
    target = (
        "me999999999"
        if successor_state == "absent"
        else row.id
        if successor_state == "self"
        else successor.id
    )
    with pytest.raises((NotFound, Gone, BadInput), match="replaced_by"):
        handler.delete(id=row.id, replaced_by=target)
    assert content.get(row.id, follow=False)[0].retired_at is None


@pytest.mark.db
def test_restore_brings_back_the_original_body_tags_and_links_and_clears_the_redirect(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", text="Original body", tags=["topic:kept"])
    target = content.put("memory", text="Linked target")
    successor = content.put("memory", text="Successor")
    handler.link(id=row.id, relation="cites", target=target.id, note="Preserved")
    handler.delete(id=row.id, replaced_by=successor.id)
    result = handler.delete(id=row.handle, restore=True)
    assert f"Restored {row.handle}" in result.body
    restored = content.get(row.id, follow=False)[0]
    assert restored.retired_at is None and restored.replaced_by is None
    assert restored.tags == ["topic:kept"]
    assert "Original body" in handler.get(id=row.id).body
    assert "note: Preserved" in handler.get(id=row.id, view="links").body
    assert f"cited-by {row.handle}" in handler.get(id=target.id, view="links").body
    with handler._request():
        assert row.id in [hit.id for hit in handler._find()]


@pytest.mark.db
def test_a_toy_kind_inherits_all_three_doors_without_defining_them(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    register_type(content_db, type=NoteHandler.type, code=NoteHandler.code)
    toy = NoteHandler(handler._pool, actor=ACTOR)
    row = content.put(NoteHandler.type, text="Toy body")
    target = content.put("memory", text="Memory target")
    toy.tag(id=row.id, add=["topic:toy"])
    assert content.get(row.id)[0].tags == ["topic:toy"]
    toy.link(id=row.handle, relation="cites", target=target.handle)
    assert f"cites {target.handle}" in toy.get(id=row.id, view="links").body
    toy.delete(id=row.id)
    with pytest.raises(Gone, match="retired"):
        toy.get(id=row.id)
    toy.delete(id=row.id, restore=True)
    assert "Toy body" in toy.get(id=row.id).body
    assert not {"tag", "link", "delete"} & NoteHandler.__dict__.keys()
