"""The web doors that reached core content without the gate (9 Dec 2026).

One section per door, each with a regression test that failed before its
fix:

- gr8888536: ``POST /tags/delete`` stripped a tag from every core record
  carrying it with no gate check. Every record now passes check_read and
  one check_write per kind per page; a record the caller may not change
  keeps the tag and the answer counts it.
- gr8888538: ``POST /refs/<kind>/<id>/undelete`` restored a core record with
  no gate check. The record now passes check_read as the call's own subject
  and the restore passes check_write; a read-only server refuses.
- gr8888539: the cad and structure pages read their saved products with
  Content bound as the worker. They now bind the viewer's own authority and
  the gate judges the design the products hang under.

Fixture: the core pattern of ``tests/test_memory_w2.py``: the store's pool
lends the test connection, the hub serves the selected core kinds, and the
web route is called with a bare request carrying that runtime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.config import PrecisConfig
from precis.content import gate
from precis.content.kinds.memory import MemoryHandler
from precis.dispatch import Hub, _try
from precis.errors import Denied, NotFound
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type, registry_rows

if TYPE_CHECKING:
    from fastapi import Request

#: The web viewer the tests read as; records it owns carry this owner.
VIEWER = "user:viewer"
#: The tag every test wipes.
TAG = "topic:erase"


@pytest.fixture
def core_runtime(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[PrecisRuntime]:
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("todo_comment", "tcm"),
        ("gripe", "gr"),
        ("gripe_comment", "gcm"),
        ("anki", "ak"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    # gripe is selected but not booted: a kind the hub left out (as a
    # boot-time disable does) has no door here.
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    for name in (
        "PRECIS_KINDS_DISABLED",
        "PRECIS_MCP_READ_ONLY",
        "PRECIS_MCP_SERVE_READ_ONLY",
        "PRECIS_MCP_DENY_VERBS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    from precis.handlers.memory import MemoryHandler as BootMemory
    from precis.handlers.todo import TodoHandler as BootTodo

    hub = Hub(store=store)
    for boot in (BootMemory, BootTodo):
        assert _try(boot, hub=hub) is not None
    with revision_context(actor=ACTOR):
        yield PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.undo()


@pytest.fixture
def web_request(core_runtime: PrecisRuntime) -> Request:
    from fastapi import Request

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/tags/delete",
            "query_string": b"",
            "headers": [],
            "app": SimpleNamespace(state=SimpleNamespace(runtime=core_runtime)),
        }
    )


@pytest.fixture
def as_viewer(store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Read every web door as VIEWER: the login the auth middleware binds for
    the request (profiles.viewing_as) and the account it names."""
    from precis import profiles

    monkeypatch.setattr(
        store, "get_web_user", lambda login: SimpleNamespace(abbrev="viewer")
    )
    with profiles.viewing_as("viewer-login"):
        yield


def _wipe(web_request: Request) -> Any:
    from precis_web.routes import tags

    return asyncio.run(
        tags.delete_tag(web_request, namespace="OPEN", value=TAG, q="", back="")
    )


# ── gr8888536: delete a tag everywhere ───────────────────────────────────────


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_keeps_another_owners_record_of_an_owner_private_kind(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the fix the other owner's record lost the tag too."""
    monkeypatch.setattr(MemoryHandler, "owner_private", True)
    mine = content.put("memory", text="Mine", tags=[TAG], owner=VIEWER)
    theirs = content.put("memory", text="Theirs", tags=[TAG], owner="user:other")

    response = _wipe(web_request)

    assert TAG not in content.get(mine.id)[0].tags
    assert TAG in content.get(theirs.id)[0].tags
    assert response.status_code == 403
    page = bytes(response.body).decode()
    assert "Removed topic:erase from 1 records" in page
    assert f"1 × {gate.HIDDEN}" in page


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_follows_the_tag_verb_for_another_owners_shared_record(
    web_request: Request, content: Content
) -> None:
    """A kind that is not owner-private lets the viewer tag another owner's
    record through its own tag door; the wipe gives the same answer."""
    theirs = content.put("memory", text="Theirs", tags=[TAG], owner="user:other")

    response = _wipe(web_request)

    assert response.status_code == 303
    assert TAG not in content.get(theirs.id)[0].tags


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_keeps_records_of_a_kind_not_served_here(
    web_request: Request, content: Content
) -> None:
    """A copied kind no core door serves (its old tables are frozen) is not
    the web's to change. Before the fix its tag was stripped."""
    card = content.put("anki", title="Card", tags=[TAG], owner=VIEWER)
    theirs = content.put("anki", title="Card", tags=[TAG], owner="user:other")
    mine = content.put("memory", text="Mine", tags=[TAG], owner=VIEWER)

    response = _wipe(web_request)

    assert TAG in content.get(card.id, follow=False)[0].tags
    assert TAG in content.get(theirs.id, follow=False)[0].tags
    assert TAG not in content.get(mine.id)[0].tags
    assert response.status_code == 403
    page = bytes(response.body).decode()
    assert "1 × anki: not served here" in page
    # Another owner's record of an unserved kind is not named (review #5).
    assert f"1 × {gate.HIDDEN}" in page


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_uses_only_the_doors_the_hub_booted(
    web_request: Request, core_runtime: PrecisRuntime, content: Content
) -> None:
    """gripe is selected but the hub did not boot it. Before the review fix
    the wipe built every selected kind's door through hub.sibling: a 500
    KeyError for gripe, and a lazily registered handler otherwise."""
    gripe = content.put("gripe", text="Not booted", tags=[TAG], owner=VIEWER)
    mine = content.put("memory", text="Mine", tags=[TAG], owner=VIEWER)
    before = dict(core_runtime.hub.handlers)

    response = _wipe(web_request)

    assert dict(core_runtime.hub.handlers) == before
    assert TAG in content.get(gripe.id, follow=False)[0].tags
    assert TAG not in content.get(mine.id)[0].tags
    assert response.status_code == 403
    assert "1 × gripe: not served here" in bytes(response.body).decode()


@pytest.mark.parametrize("namespace", ["OPEN", "FLAG"])
@pytest.mark.parametrize(
    "value", ["STATUS:open", "PRIO:P0", "DREAM:speculative", "EMBED:x", "LLM:x"]
)
def test_tag_wipe_refuses_a_protected_name_spelled_as_open_or_flag(
    monkeypatch: pytest.MonkeyPatch, namespace: str, value: str
) -> None:
    """Core stores one flat name, so OPEN 'STATUS:open' is STATUS:open. Before
    the review fix it passed the namespace check and was wiped everywhere."""
    from fastapi import HTTPException

    from precis_web.routes import tags

    forbidden = Mock(side_effect=AssertionError("store accessed"))
    monkeypatch.setattr(tags, "get_store", forbidden)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            tags.delete_tag(Mock(), namespace=namespace, value=value, q="", back="")
        )
    assert error.value.status_code == 400
    forbidden.assert_not_called()


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_keeps_records_of_a_kind_gated_off_this_surface(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "memory")
    mine = content.put("memory", text="Mine", tags=[TAG], owner=VIEWER)

    response = _wipe(web_request)

    assert TAG in content.get(mine.id)[0].tags
    assert response.status_code == 403
    assert "memory (not available on this surface)" in bytes(response.body).decode()


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_keeps_a_tag_a_kind_rule_refuses(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """todo's OwnerLifts: only an owner caller clears ``halt``. Before the fix
    a non-owner caller's wipe cleared it."""
    from precis import principal
    from precis_web.routes import tags

    # Pin an owner ambient env (PRECIS_SOURCE=cli) so the test proves the gate
    # actually consults principal.holds_owner_authority() rather than passing
    # by accident when PRECIS_SOURCE is unset (gr8889488).
    monkeypatch.setenv("PRECIS_SOURCE", "cli")
    monkeypatch.delenv("PRECIS_CURRENT_SOURCE", raising=False)
    monkeypatch.setattr(principal, "holds_owner_authority", lambda: False)
    todo = content.put("todo", text="Halted", tags=["halt"], owner=VIEWER)

    response = asyncio.run(
        tags.delete_tag(web_request, namespace="OPEN", value="halt", q="", back="")
    )

    assert "halt" in content.get(todo.id)[0].tags
    assert response.status_code == 403
    assert "owner-only" in bytes(response.body).decode()


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_tag_wipe_on_a_read_only_server_changes_nothing(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    mine = content.put("memory", text="Mine", tags=[TAG], owner=VIEWER)

    with pytest.raises(Denied, match="read-only"):
        _wipe(web_request)

    assert TAG in content.get(mine.id)[0].tags


def test_tag_wipe_still_refuses_a_protected_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from precis_web.routes import tags

    forbidden = Mock(side_effect=AssertionError("store accessed"))
    monkeypatch.setattr(tags, "get_store", forbidden)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            tags.delete_tag(Mock(), namespace="STATUS", value="open", q="", back="")
        )
    assert error.value.status_code == 400
    forbidden.assert_not_called()


def test_tag_wipe_judges_writes_once_per_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2001 records are three pages: three check_write calls, not 2001."""
    from precis_web.routes import tags

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    monkeypatch.delenv("PRECIS_MCP_READ_ONLY", raising=False)
    connection = Mock()
    connection.transaction.return_value = nullcontext()
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    door = MemoryHandler(store.pool, actor=ACTOR)
    runtime = SimpleNamespace(
        hub=SimpleNamespace(copied_database=True, handler_for=lambda kind: door)
    )
    monkeypatch.setattr(tags, "get_store", lambda request: store)
    monkeypatch.setattr(tags, "get_runtime", lambda request: runtime)
    monkeypatch.setattr(tags, "web_viewer", lambda store: VIEWER, raising=False)
    monkeypatch.setattr(tags, "human_write_context", lambda request: nullcontext())
    rows = [
        SimpleNamespace(id=ident, type="memory", owner=VIEWER)
        for ident in range(1, 2002)
    ]
    backend = Mock(spec=Content)
    backend.find.side_effect = lambda **kw: rows[kw["offset"] : kw["offset"] + 1000]
    monkeypatch.setattr(api, "bind", Mock(return_value=backend))
    check = Mock(wraps=gate.check_write)
    monkeypatch.setattr(gate, "check_write", check)

    response = asyncio.run(
        tags.delete_tag(Mock(), namespace="OPEN", value=TAG, q="", back="")
    )

    assert response.status_code == 303
    assert [len(call.args[1].subjects) for call in check.call_args_list] == [
        1000,
        1000,
        1,
    ]
    assert [len(call.args[0]) for call in backend.tag.call_args_list] == [1000, 1000, 1]


# ── gr8888538: undelete ──────────────────────────────────────────────────────


def _undelete(web_request: Request, ref_id: int) -> Any:
    from precis_web.routes import refs

    return asyncio.run(refs.undelete(web_request, "memory", ref_id))


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_undelete_refuses_another_owners_record_of_an_owner_private_kind(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the fix the other owner's record was restored."""
    monkeypatch.setattr(MemoryHandler, "owner_private", True)
    theirs = content.put("memory", text="Theirs", owner="user:other")
    content.retire(theirs.id)
    mine = content.put("memory", text="Mine", owner=VIEWER)
    content.retire(mine.id)

    with pytest.raises(NotFound, match="memory.*not found"):
        _undelete(web_request, theirs.id)
    assert content.get(theirs.id, follow=False)[0].retired_at is not None

    assert _undelete(web_request, mine.id).status_code == 303
    assert content.get(mine.id, follow=False)[0].retired_at is None


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_undelete_refuses_a_kind_gated_off_this_surface(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "memory")
    row = content.put("memory", text="Mine", owner=VIEWER)
    content.retire(row.id)

    with pytest.raises(NotFound):
        _undelete(web_request, row.id)
    assert content.get(row.id, follow=False)[0].retired_at is not None


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_undelete_on_a_read_only_server_restores_nothing(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    row = content.put("memory", text="Mine", owner=VIEWER)
    content.retire(row.id)

    with pytest.raises(Denied, match="read-only"):
        _undelete(web_request, row.id)
    assert content.get(row.id, follow=False)[0].retired_at is not None


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_undelete_passes_check_write(
    web_request: Request, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restore is a write the gate judges, with the record as its subject."""
    row = content.put("memory", text="Mine", owner=VIEWER)
    content.retire(row.id)
    check = Mock(side_effect=Denied("refused by the gate", next="stop"))
    monkeypatch.setattr(gate, "check_write", check)

    with pytest.raises(Denied, match="refused by the gate"):
        _undelete(web_request, row.id)
    assert content.get(row.id, follow=False)[0].retired_at is not None
    (write,) = [call.args[1] for call in check.call_args_list]
    assert write.verb == "delete"
    assert [subject.id for subject in write.subjects] == [row.id]


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_undelete_judges_the_request_credential(
    web_request: Request, content: Content
) -> None:
    """No transport judged this route's credential, so the read check is the
    full one. Before the review fix (asked=True) a credential that admits
    nothing still restored the record."""
    row = content.put("memory", text="Mine", owner=VIEWER)
    content.retire(row.id)

    with gate.credential(lambda kind, ident: False), pytest.raises(NotFound):
        _undelete(web_request, row.id)
    assert content.get(row.id, follow=False)[0].retired_at is not None


@pytest.mark.db
@pytest.mark.usefixtures("as_viewer")
def test_undelete_of_a_kind_the_hub_did_not_boot_is_absent(
    web_request: Request, core_runtime: PrecisRuntime, content: Content
) -> None:
    """Before the review fix hub.sibling('gripe') raised KeyError (a 500)."""
    from precis_web.routes import refs

    row = content.put("gripe", text="Not booted", owner=VIEWER)
    content.retire(row.id)
    before = dict(core_runtime.hub.handlers)

    with pytest.raises(NotFound, match="gripe.*not found"):
        asyncio.run(refs.undelete(web_request, "gripe", row.id))
    assert dict(core_runtime.hub.handlers) == before
    assert content.get(row.id, follow=False)[0].retired_at is not None


# ── gr8888539: cad and structure product readers ─────────────────────────────

#: Each page reader that bound Content as the worker: (route module, reader,
#: its products function, the parent kind, what a refusal answers).
READERS: list[tuple[str, str, str, str, Any]] = [
    ("cad", "_recent_proposals", "recent_proposals", "cad", []),
    ("cad", "_proposal_by_job", "proposal_by_id", "cad", None),
    ("cad", "_discussion_thread", "discussion_thread", "cad", []),
    ("structure", "_latest_proposal", "latest_proposal", "structure", None),
]


def _reader(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    reader_name: str,
    function: str,
    empty: Any,
) -> tuple[Any, Mock, Mock, Any]:
    """The reader, its products function and the bind spy, on a run layout."""
    import importlib

    from precis import jobapi

    module = importlib.import_module(f"precis_web.routes.{module_name}")
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    connection = Mock()
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    store.get_web_user.return_value = SimpleNamespace(abbrev="viewer")
    produced = Mock(return_value=empty)
    monkeypatch.setattr(module.products, function, produced)
    bound = Mock(return_value=Mock(spec=Content))
    monkeypatch.setattr(api, "bind", bound)
    # The worker binding imported bind into the route module; spy there too,
    # so a reader that still binds its own way is seen, not crashed.
    monkeypatch.setattr(module, "bind", bound, raising=False)
    reader = getattr(module, reader_name)
    if function == "proposal_by_id":
        return (lambda store, ref_id: reader(store, ref_id, 9)), produced, bound, store
    return reader, produced, bound, store


@pytest.mark.parametrize(
    ("module_name", "reader", "function", "kind", "empty"), READERS
)
def test_product_readers_bind_the_viewers_own_authority(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    reader: str,
    function: str,
    kind: str,
    empty: Any,
) -> None:
    """Before the fix every reader bound actor='worker' with no viewer."""
    from precis import profiles

    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    read, produced, bound, store = _reader(
        monkeypatch, module_name, reader, function, empty
    )

    with profiles.viewing_as("viewer-login"):
        read(store, 7)

    assert bound.call_count == 1
    assert bound.call_args.kwargs == {"actor": VIEWER, "viewer": VIEWER}
    store.get_web_user.assert_called_once_with("viewer-login")
    produced.assert_called_once()
    assert bound.return_value in produced.call_args.args


@pytest.mark.parametrize(
    ("module_name", "reader", "function", "kind", "empty"), READERS
)
def test_product_readers_refuse_a_parent_kind_gated_off_this_surface(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    reader: str,
    function: str,
    kind: str,
    empty: Any,
) -> None:
    """The gate judges the design the products hang under; before the fix a
    surface with the kind gated off still read its products."""
    from precis import profiles

    monkeypatch.setenv("PRECIS_KINDS_DISABLED", kind)
    read, produced, bound, store = _reader(
        monkeypatch, module_name, reader, function, empty
    )

    with profiles.viewing_as("viewer-login"):
        assert read(store, 7) == empty

    bound.assert_not_called()
    produced.assert_not_called()


def test_product_readers_without_a_viewer_act_as_the_request_not_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With auth off nobody is identified: the request's own actor, never the
    worker's."""
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    read, _produced, bound, store = _reader(
        monkeypatch, "cad", "_recent_proposals", "recent_proposals", []
    )

    with revision_context(actor="cli"):
        read(store, 7)

    assert bound.call_args.kwargs == {"actor": "cli", "viewer": None}


class _OneConnectionPool:
    """A pool of one: a second checkout while one is held is the deadlock."""

    def __init__(self) -> None:
        self.held = False
        self.connection_object = Mock()

    def connection(self) -> Any:
        from contextlib import contextmanager

        @contextmanager
        def lend() -> Iterator[Any]:
            if self.held:
                raise AssertionError("second checkout from a pool of one")
            self.held = True
            try:
                yield self.connection_object
            finally:
                self.held = False

        return lend()


@pytest.mark.parametrize(
    ("module_name", "reader", "function", "kind", "empty"), READERS
)
def test_product_readers_resolve_the_viewer_before_borrowing(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    reader: str,
    function: str,
    kind: str,
    empty: Any,
) -> None:
    """Resolving the viewer reads the account through the same pool. Before
    the review fix the readers held a connection meanwhile: with a pool of
    one, a second checkout that never comes."""
    from precis import profiles

    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    read, produced, bound, store = _reader(
        monkeypatch, module_name, reader, function, empty
    )
    pool = _OneConnectionPool()
    store.pool = pool

    def account(login: str) -> SimpleNamespace:
        with pool.connection():
            return SimpleNamespace(abbrev="viewer")

    store.get_web_user.side_effect = account

    with profiles.viewing_as("viewer-login"):
        read(store, 7)

    assert bound.call_args.args == (pool.connection_object,)
    assert bound.call_args.kwargs == {"actor": VIEWER, "viewer": VIEWER}
    produced.assert_called_once()
