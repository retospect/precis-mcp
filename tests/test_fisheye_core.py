"""Memory and gripe reads on the copied database, by the spelling core serves.

gr8887968: the documented ``extent`` spelling was refused without the call
that replaces it, a plain read showed nothing of the record's neighbourhood
(it is now the depth-1 fisheye),
and a meaning search over an unindexed embedding partition refused instead
of answering by words. Reads run through the runtime door with the old
content tables renamed away, as in ``tests/test_gripe_validate_core.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp.types import CallToolResult, TextContent
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis.config import PrecisConfig
from precis.content import EmbedderAdapter, copied_layout_kinds
from precis.content.handler import ContentHandler
from precis.dispatch import Hub, _try
from precis.embedder import MockEmbedder
from precis.handlers.gripe import GripeHandler as OldGripeHandler
from precis.handlers.memory import MemoryHandler as OldMemoryHandler
from precis.mcpd.host import get_host, retired_refusal
from precis.runtime import PrecisRuntime
from precis.skill_audit import dry_run
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import (
    ACTOR,
    FAKE_EMBEDDER,
    register_type,
    registry_rows,
)

#: The old content tables, renamed away for each database test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PRECIS_CORE_KINDS", ",".join(copied_layout_kinds()))
    get_host.cache_clear()
    yield
    get_host.cache_clear()


def _refusal(arguments: dict[str, Any]) -> str:
    result = get_host().execute("get", arguments)
    assert isinstance(result, CallToolResult) and result.isError, result
    part = result.content[0]
    assert isinstance(part, TextContent)
    return part.text


@pytest.mark.parametrize(
    ("arguments", "served_call"),
    [
        (
            {"path": "memory/get", "id": "me12", "extent": "fisheye+2hop"},
            {"path": "memory/get", "id": "me12", "view": "fisheye", "depth": 2},
        ),
        (
            {"path": "memory/get", "id": "me12", "extent": "fisheye"},
            {"path": "memory/get", "id": "me12", "view": "fisheye", "depth": 1},
        ),
        (
            {"path": "memory/get", "id": "me12", "view": "fisheye+1hop+recall"},
            {"path": "memory/get", "id": "me12", "view": "fisheye", "depth": 1},
        ),
        (
            {"path": "gripe/get", "id": "gr7", "extent": "summary"},
            {"path": "gripe/get", "id": "gr7", "view": "summary"},
        ),
        (
            {"path": "memory/get", "id": "me12", "extent": "verbatim", "ring": {}},
            {"path": "memory/get", "id": "me12", "view": "full"},
        ),
        # Review repro: kwd and verbatim on view lost the handle in a generic
        # signature error.
        (
            {"path": "memory/get", "id": "me12", "view": "kwd"},
            {"path": "memory/get", "id": "me12", "view": "keywords"},
        ),
        (
            {"path": "gripe/get", "id": "gr7", "view": "verbatim"},
            {"path": "gripe/get", "id": "gr7", "view": "full"},
        ),
        (
            {"path": "todo/get", "id": "td3", "extent": "fisheye+1hop"},
            {"path": "todo/get", "id": "td3", "view": "fisheye", "depth": 1},
        ),
    ],
)
def test_a_retired_spelling_names_the_exact_served_call(
    served: None, arguments: dict[str, Any], served_call: dict[str, Any]
) -> None:
    text = _refusal(arguments)
    assert text.startswith("[error:BadInput]")
    assert f"next: get {json.dumps(served_call)}" in text
    # The named call is served: it resolves on the same host.
    assert not dry_run("get", served_call)[1]


def test_the_corrected_call_says_what_is_cut(served: None) -> None:
    text = _refusal(
        {"path": "memory/get", "id": "me1", "extent": "fisheye+1hop+recall", "ring": {}}
    )
    assert "ring and +recall have no equivalent" in text


def test_served_views_that_share_a_ladder_label_stay_valid() -> None:
    for view in ("full", "summary", "keywords", "fisheye"):
        assert ContentHandler.retired_call("get", {"id": "me1", "view": view}) is None


def test_every_ladder_label_has_a_served_replacement() -> None:
    from precis.content.handler import _RUNGS
    from precis.utils.callform import EYE_LABELS

    assert _RUNGS.keys() >= EYE_LABELS


@pytest.mark.parametrize("enabled", ["", ",".join(copied_layout_kinds())])
def test_the_audit_judges_the_copied_layout_on_either_process_layout(
    monkeypatch: pytest.MonkeyPatch, enabled: str
) -> None:
    """Review repro: todo moved to core while a fixed list called it legacy,
    so precis-todo-help's extent example passed the audit. The audit reads
    the kind registry, which the runtime switch is validated against."""
    from precis.skill_audit import retired_core_calls

    monkeypatch.setenv("PRECIS_CORE_KINDS", enabled)
    get_host.cache_clear()
    text = (
        'get {"path": "todo/get", "id": "td1", "extent": "fisheye+1hop"}\n'
        'get {"path": "paper/get", "id": "pa1", "extent": "fisheye"}\n'
    )
    assert [e.path for e, _ in retired_core_calls(text)] == ["todo/get"]
    todo = {"path": "todo/get", "id": "td1", "extent": "fisheye+1hop"}
    # The host refuses only where it serves the core wrapper.
    assert (retired_refusal("get", todo) is not None) is bool(enabled)
    assert retired_refusal("get", {**todo, "path": "paper/get"}) is None
    get_host.cache_clear()


# ------------------------------------------------------------ the database


@pytest.fixture
def runtime(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[PrecisRuntime]:
    types = registry_rows(content_db)
    for slug, code in (("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    for relation in ("related-to", "cites"):
        if relation not in registry_rows(content_db, links=True):
            link_type_put(content_db, slug=relation)
    monkeypatch.setenv("PRECIS_CORE_KINDS", ",".join(copied_layout_kinds()))
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    hub = Hub(store=store)
    assert _try(OldMemoryHandler, hub=hub) is not None
    assert _try(OldGripeHandler, hub=hub) is not None
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    # Nothing may commit the borrowed transaction: the renames must roll back.
    monkeypatch.setattr(
        content_db, "commit", Mock(side_effect=AssertionError("commit"))
    )
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    with revision_context(actor=ACTOR):
        yield rt
    monkeypatch.undo()


def _get(runtime: PrecisRuntime, kind: str, **arguments: Any) -> str:
    body, failed = runtime.dispatch_with_status("get", {"kind": kind, **arguments})
    assert not failed, body
    return body


def _handler(runtime: PrecisRuntime, kind: str) -> ContentHandler:
    return cast(ContentHandler, runtime.hub.sibling(kind))


def _chain(content: Content) -> tuple[Any, Any, Any]:
    """focus cites near; near cites far; far is two steps away."""
    focus = content.put("memory", title="Focus", text="Focus body")
    near = content.put("memory", title="Near", text="Near body")
    far = content.put("memory", title="Far", text="Far body")
    content.link(focus.id, "cites", near.id)
    content.link(near.id, "cites", far.id)
    return focus, near, far


@pytest.mark.db
def test_a_plain_get_is_byte_for_byte_the_depth_one_fisheye(
    runtime: PrecisRuntime, content: Content
) -> None:
    """Review of 87a7cee8c: the plain get ran its own walk and rendering.
    It is the explicit depth-1 fisheye, through the handler and the runtime."""
    focus, near, far = _chain(content)
    handler = _handler(runtime, "memory")
    plain = handler.get(id=focus.handle).body
    assert plain == handler.get(id=focus.handle, view="fisheye", depth=1).body
    assert plain == _get(runtime, "memory", id=focus.handle, view="fisheye", depth=1)
    assert plain == _get(runtime, "memory", id=focus.handle)
    assert "### Step 1 via cites" in plain and near.handle in plain
    assert far.handle not in plain
    gripe = content.put("gripe", title="Broken", text="Broken body")
    other = content.put("gripe", title="Related", text="Related body")
    content.put("gripe_comment", under=gripe.id, text="first comment")
    content.link(gripe.id, "related-to", other.id)
    both = (
        _get(runtime, "gripe", id=gripe.handle),
        _get(runtime, "gripe", id=gripe.handle, view="fisheye", depth=1),
    )
    assert both[0] == both[1]
    assert other.handle in both[0] and "first comment" in both[0]


@pytest.mark.db
def test_view_full_is_the_plain_record_beside_neighbours(
    runtime: PrecisRuntime, content: Content
) -> None:
    focus = content.put("memory", title="Focus", text="Focus body")
    near = content.put("memory", title="Near", text="Near body")
    content.link(focus.id, "cites", near.id)
    full = _handler(runtime, "memory").get(id=focus.handle, view="full").body
    assert full == f"# {focus.handle} — Focus\n\nFocus body"


@pytest.mark.db
def test_an_explicit_depth_or_view_wins(
    runtime: PrecisRuntime, content: Content
) -> None:
    focus, _, far = _chain(content)
    handler = _handler(runtime, "memory")
    deep = handler.get(id=focus.handle, depth=2).body
    assert "### Step 1 via cites" in deep and "### Step 2 via cites" in deep
    assert far.handle in deep
    assert handler.get(id=focus.handle, view="fisheye", depth=2).body == deep
    summary = handler.get(id=focus.handle, view="summary").body
    assert "### Step" not in summary


@pytest.mark.db
def test_an_explicit_fisheye_defaults_to_depth_one(
    runtime: PrecisRuntime, content: Content
) -> None:
    """Depth stays 1 (Reto): a fisheye with no depth is one step."""
    focus, near, far = _chain(content)
    handler = _handler(runtime, "memory")
    eye = handler.get(id=focus.handle, view="fisheye").body
    assert "### Step 1 via cites" in eye and near.handle in eye
    assert "### Step 2" not in eye and far.handle not in eye
    assert eye == handler.get(id=focus.handle, view="fisheye", depth=1).body
    assert eye == _get(runtime, "memory", id=focus.handle, view="fisheye")


def test_the_served_depth_text_says_default_one() -> None:
    from precis.mcpd.kinds import gripe_core, memory_core, todo_core

    for module in (memory_core, gripe_core, todo_core):
        doc = module.WRAPPER.get.__doc__ or ""
        assert "default 1." in doc and "default 2." not in doc, module.__name__


@pytest.mark.db
def test_a_list_of_handles_reads_full(runtime: PrecisRuntime, content: Content) -> None:
    focus = content.put("memory", title="Focus", text="Focus body")
    near = content.put("memory", title="Near", text="Near body")
    content.link(focus.id, "cites", near.id)
    body = _handler(runtime, "memory").get(id=[focus.handle, near.handle]).body
    assert body == (
        f"# {focus.handle} — Focus\n\nFocus body\n\n# {near.handle} — Near\n\nNear body"
    )


@pytest.mark.db
def test_a_comment_piece_named_by_its_own_handle_reads_full(
    runtime: PrecisRuntime, content: Content
) -> None:
    gripe = content.put("gripe", title="Parent", text="Parent body")
    piece = content.put("gripe_comment", under=gripe.id, text="the piece")
    handler = _handler(runtime, "gripe")
    plain = handler.get(id=piece.handle).body
    assert plain == handler.get(id=piece.handle, view="full").body
    assert "the piece" in plain and "### Step" not in plain


@pytest.mark.db
def test_meaning_search_over_an_unindexed_partition_answers_by_words(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = content.put("gripe", title="Saffron", text="Saffron gripe")
    monkeypatch.setattr(
        api,
        "_configured_embedder",
        lambda connection: EmbedderAdapter(MockEmbedder(dim=8, model=FAKE_EMBEDDER)),
    )
    real = Content.find

    def refusing(self: Content, **kw: Any) -> Any:
        if kw.get("by", "both") != "words":
            # The library's own refusal, raised the same way: inside a savepoint.
            with content_db.transaction():
                content_db.execute(
                    "DO $$ BEGIN RAISE EXCEPTION 'Embedding partition "
                    "core.embedding_gripe row count exceeded 20000. Build "
                    "core.index for this embedder in its own transaction before "
                    "broad meaning search'; END $$"
                )
        return real(self, **kw)

    monkeypatch.setattr(Content, "find", refusing)
    body, failed = runtime.dispatch_with_status(
        "search", {"kind": "gripe", "q": "saffron"}
    )
    assert not failed, body
    assert body.startswith("Meaning search cannot run yet")
    assert "searched by words only" in body and row.handle in body
    other, failed = runtime.dispatch_with_status(
        "search", {"kind": "gripe", "q": "saffron", "mode": "meaning"}
    )
    assert not failed and row.handle in other


@pytest.mark.db
def test_a_plain_get_shows_no_neighbour_the_gate_refuses(
    runtime: PrecisRuntime, content: Content
) -> None:
    """A credential admitting the record and one neighbour: the plain get is
    the gated depth-1 fisheye, and nothing of a refused neighbour shows."""
    from precis.content import gate

    gripe = content.put("gripe", title="Named", text="Named body")
    allowed = content.put("gripe", title="Allowed", text="Allowed body")
    secret = content.put("memory", title="Outside", text="Outside the grant")
    content.link(gripe.id, "related-to", allowed.id)
    content.link(gripe.id, "related-to", secret.id)
    admitted = {gripe.id, allowed.id}
    with gate.credential(lambda kind, id: id in admitted):
        plain = _get(runtime, "gripe", id=gripe.handle)
        eye = _get(runtime, "gripe", id=gripe.handle, view="fisheye", depth=1)
    assert plain == eye
    assert plain.startswith(f"# {gripe.handle} — Named\n\nNamed body")
    assert allowed.handle in plain
    assert secret.handle not in plain and "Outside" not in plain


@pytest.mark.db
def test_a_linked_record_retired_without_successor_is_not_shown(
    runtime: PrecisRuntime, content: Content
) -> None:
    """Review of 87a7cee8c: the bespoke walk read a retired linked record
    by id and previewed it, though its own get answers Gone."""
    focus = content.put("memory", title="Focus", text="Focus body")
    gone = content.put("memory", title="Retired", text="retired body")
    content.link(focus.id, "cites", gone.id)
    content.retire(gone.id)
    body = _handler(runtime, "memory").get(id=focus.handle).body
    assert "retired body" not in body and gone.handle not in body


@pytest.mark.db
def test_legacy_only_arguments_leave_the_corrected_call(
    runtime: PrecisRuntime, content: Content, served: None
) -> None:
    """Review-2 repro: the retry kept q (the legacy group selector), which the
    core wrapper refuses; direct runtime and CLI calls got a generic refusal."""
    from precis.utils.callform import render

    row = content.put("memory", title="Two hops", text="x")
    arguments = {"id": row.handle, "extent": "fisheye+2hop", "q": "paper:cites"}
    served_call: dict[str, Any] = {
        "path": "memory/get",
        "id": row.handle,
        "view": "fisheye",
        "depth": 2,
    }
    text = _refusal({"path": "memory/get", **arguments})
    assert f"next: {render('get', **served_call)}" in text
    assert "`q` has no equivalent here and is cut" in text
    assert not dry_run("get", served_call)[1]
    body, failed = runtime.dispatch_with_status("get", {"kind": "memory", **arguments})
    assert failed and f"next: {render('get', **served_call)}" in body


@pytest.mark.db
@pytest.mark.parametrize("copied", [False, True])
def test_a_mixed_list_reads_full_through_both_splitters(
    runtime: PrecisRuntime,
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    copied: bool,
) -> None:
    """Review-2 repro: heterogeneous id lists were split into scalar calls
    (_dispatch_mixed_get, or _dispatch_copied on a copied database), which
    then expanded each neighbourhood."""
    monkeypatch.setattr(runtime.hub, "copied_database", copied)
    memory = content.put("memory", title="Mem", text="Mem body")
    gripe = content.put("gripe", title="Gr", text="Gr body")
    content.link(memory.id, "related-to", gripe.id)
    body, failed = runtime.dispatch_with_status(
        "get", {"id": [memory.handle, gripe.handle]}
    )
    assert not failed, body
    assert "### Step" not in body
    assert "Mem body" in body and "Gr body" in body


@pytest.mark.db
def test_a_limit_alone_keeps_the_default_depth(
    runtime: PrecisRuntime, content: Content
) -> None:
    """Review-2 repro: limit without a view read the fisheye at depth 2."""
    focus = content.put("memory", title="A", text="a")
    near = content.put("memory", title="B", text="b")
    far = content.put("memory", title="C", text="c")
    content.link(focus.id, "cites", near.id)
    content.link(near.id, "cites", far.id)
    body = _handler(runtime, "memory").get(id=focus.handle, limit=10).body
    assert near.handle in body and far.handle not in body
