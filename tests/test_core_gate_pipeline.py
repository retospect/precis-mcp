"""The gate pipeline of the Content-backed doors (``precis.content.gate``).

``tests/test_core_doors_security.py`` proves the holes the pipeline closes.
This file covers what those proofs leave out: batches whose members are of
several kinds, the neighbourhood a plain read shows, each refusal of the
read-only filing, the system writer, and what the gate costs.

Fixture: the core DB pattern of ``tests/test_gripe_validate_core.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

import precis
import precis.content as api
import precis.content.kinds as kinds_package
from precis import server, user_context
from precis.config import PrecisConfig
from precis.content import gate, registry
from precis.content.handler import ContentHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.errors import BadInput, Denied, NotFound
from precis.mcp_identity import SCOPE_CAPABILITY, CapabilityIdentity
from precis.mcp_modalities import _add_kind_template
from precis.protocol import KindSpec
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import (
    ACTOR,
    modules_on_path,
    register_type,
    registry_rows,
)
from precis.tools import core as tools_core
from precis.utils.inproc_context import TickContext, tick_context
from tests._issue_fixture import IssueFixture
from tests._issue_fixture import issue_registry as issue_registry

pytestmark = pytest.mark.db

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")

#: Text that only the hidden record carries; a body containing it leaked.
HIDDEN = "zebra-pancake-hidden"

#: A token shape the secret scan refuses (github token), built at run time so
#: no scanner of this repository flags the test source.
FAKE_SECRET = "gh" + "p_" + "Q7" * 18

DENIED = "put,edit,delete,tag,link"


class DiaryHandler(ContentHandler):
    """A toy kind whose records belong to their owner."""

    type = "gate-diary"
    code = "gd"
    owner_private = True
    spec = KindSpec(kind=type, title="Diary", description="A toy owned kind.")


class LedgerHandler(ContentHandler):
    """A toy owned kind with comments, for the comment gate (gr8888940)."""

    type = "gate-ledger"
    code = "gl"
    comment_type = "gate-ledger_comment"
    comments_are_evidence = False
    owner_private = True
    spec = KindSpec(kind=type, title="Ledger", description="A toy owned kind.")


class _Counted:
    """Forward to a cursor or connection, counting each statement sent."""

    def __init__(self, inner: Any, sent: list[int]) -> None:
        self._inner = inner
        self._sent = sent

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __enter__(self) -> _Counted:
        self._inner.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._inner.__exit__(*args)

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self._sent[0] += 1
        result = self._inner.execute(*args, **kwargs)
        return self if result is self._inner else result

    def cursor(self, *args: Any, **kwargs: Any) -> _Counted:
        return _Counted(self._inner.cursor(*args, **kwargs), self._sent)


@pytest.fixture
def core(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """A copied database serving memory, gripe and todo through Content."""
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
        ("anki", "ak"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    links = registry_rows(content_db, links=True)
    for relation in ("related-to", "fixes"):
        if relation not in links:
            link_type_put(content_db, slug=relation)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    monkeypatch.delenv("PRECIS_MCP_DENY_VERBS", raising=False)
    monkeypatch.delenv("PRECIS_MCP_DENY_EXEMPT", raising=False)
    monkeypatch.delenv("PRECIS_SOURCE", raising=False)
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    content_db.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING", ("system",)
    )
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    sent = [0]
    pool = SimpleNamespace(connection=lambda: nullcontext(_Counted(content_db, sent)))
    handlers = {
        "memory": MemoryHandler(pool, actor=ACTOR),
        "gripe": IssueFixture(pool, actor=ACTOR),
        "todo": TodoHandler(pool, actor=ACTOR),
    }
    hub = Hub(copied_database=True, handlers=handlers)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Content(content_db, actor=ACTOR)
    yield SimpleNamespace(
        runtime=runtime,
        content=content,
        db=content_db,
        sent=sent,
        handlers=handlers,
        pool=pool,
    )


def _call(core: SimpleNamespace, verb: str, args: dict[str, Any]) -> tuple[str, bool]:
    with revision_context(actor=ACTOR):
        result = core.runtime.dispatch_with_status(verb, args)
    assert isinstance(result, tuple)
    return result


def _tool(verb: str, payload: dict[str, Any]) -> tuple[str, bool]:
    """One call through the transport's dispatch, where credentials are judged,
    under the binding the server's request guard makes for every request."""
    with revision_context(actor=ACTOR), tools_core.request_credential(None):
        result = tools_core._dispatch_as_user(verb, payload)
    if isinstance(result, str):
        return result, False
    return result.content[0].text, bool(result.isError)


def _capability(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, *scopes: str
) -> None:
    """Stamp the request as a capability token with this allow-list."""
    stamp = {SCOPE_CAPABILITY: CapabilityIdentity(1, 1, "probe", scopes)}
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(tools_core, "_asgi_scope", lambda ctx: stamp)


def _records(core: SimpleNamespace, type: str) -> list[Any]:
    rows = core.content.find(types=type, limit=50, view="full")
    assert isinstance(rows, list)
    return rows


# ── classification: one kind owns a call ─────────────────────────────────────


def test_a_batch_reads_each_id_through_the_kind_it_resolves_to(
    core: SimpleNamespace,
) -> None:
    """kind= names the door; an id of another kind in the list is absent
    there, whatever it would show through its own door."""
    note = core.content.put("memory", title="Mine", text="my note")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    issue = core.content.put("gripe", title=f"Bug {HIDDEN}", text=f"{HIDDEN} bug")
    body, failed = _call(
        core, "get", {"kind": "memory", "id": [note.id, task.id, issue.handle]}
    )
    assert not failed and "my note" in body, body
    assert HIDDEN not in body and body.count("[NotFound]") == 2, body


@pytest.mark.parametrize("private", ["learning:none", "gtd:none"])
@pytest.mark.parametrize("verb", ["get", "tag"])
def test_a_private_id_makes_the_whole_call_private(
    core: SimpleNamespace, private: str, verb: str
) -> None:
    """A private kind named by one id of a list owns the call for every
    caller, so the other ids never reach a Content door."""
    note = core.content.put("memory", title="Mine", text=f"{HIDDEN} note")
    args: dict[str, Any] = {"kind": "memory", "id": [private, note.id]}
    if verb == "tag":
        args["add"] = ["topic:smuggled"]
    body, failed = _call(core, verb, args)
    assert failed and HIDDEN not in body, body
    assert core.content.get(note.id)[0].tags == []


def test_a_one_kind_capability_reads_no_other_kind_from_a_list(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capability(core, monkeypatch, "read:memory")
    note = core.content.put("memory", title="Mine", text="my note")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    for payload in (
        {"id": [note.handle, task.handle]},
        {"kind": "memory", "id": [note.id, task.id]},
        {"kind": "todo", "id": [task.id]},
    ):
        body, _ = _tool("get", payload)
        assert HIDDEN not in body, (payload, body)


# ── reads: a reached record is judged as its own get would be ────────────────


@pytest.mark.parametrize("view", ["fisheye", "links"])
def test_a_one_kind_capability_sees_only_that_kind_in_a_neighbourhood(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    _capability(core, monkeypatch, "read:memory")
    hub = core.content.put("memory", title="Hub", text="hub note")
    friend = core.content.put("memory", title="Friendly note", text="shared")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    core.content.link(hub.id, "related-to", friend.id)
    core.content.link(hub.id, "related-to", task.id)
    body, failed = _tool("get", {"kind": "memory", "id": hub.id, "view": view})
    assert not failed, body
    assert "Friendly note" in body and gate.HIDDEN in body, body
    assert HIDDEN not in body and task.handle not in body, body


def test_a_one_kind_capability_cannot_link_into_another_kind(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is the one an absent target gets: no existence oracle."""
    _capability(core, monkeypatch, "write:memory")
    note = core.content.put("memory", title="Mine", text="my note")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    link = {"kind": "memory", "id": note.id, "relation": "related-to"}
    body, failed = _tool("link", {**link, "target": task.id})
    absent, _ = _tool("link", {**link, "target": 999999999})
    assert failed and HIDDEN not in body, body
    assert body.replace(str(task.id), "N") == absent.replace("999999999", "N")
    assert not core.content.links(note.id)
    put, failed = _tool("put", {"kind": "memory", "text": "pointer", "link": task.id})
    assert failed and HIDDEN not in put, put


def test_a_plain_read_shows_no_neighbour_the_caller_may_not_read(
    core: SimpleNamespace,
) -> None:
    """Whatever a get shows when no view is named (the record today, its
    depth-1 neighbours once the default changes), a neighbour of a kind no
    door serves or of a kind off this surface is not in it."""
    card = core.content.put(
        "anki", title=f"Card {HIDDEN}", text=f"{HIDDEN} answer", owner="someone-else"
    )
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    hub = core.content.put("memory", title="Hub", text="hub note")
    core.content.link(hub.id, "related-to", card.id)
    core.content.link(hub.id, "related-to", task.id)
    with tick_context(TickContext(disabled_kinds=(("todo", "not on this surface"),))):
        for args in (
            {"kind": "memory", "id": hub.id},
            {"id": hub.id},
            {"kind": "memory", "id": hub.id, "view": "fisheye", "depth": 1},
        ):
            body, failed = _call(core, "get", args)
            assert not failed and "hub note" in body, (args, body)
            assert HIDDEN not in body, (args, body)
        eye = core.handlers["memory"].eye(id=hub.id).body
    assert HIDDEN not in eye, eye
    # A kind off this surface leaves no line in a fisheye (design note A3);
    # a kind no door serves keeps its placeholder.
    assert "not available on this surface" not in eye and gate.HIDDEN in eye, eye
    assert "todo" not in eye and "Step 1 via related-to" in eye, eye


def test_a_credential_admitted_to_one_record_sees_none_of_its_neighbours(
    core: SimpleNamespace,
) -> None:
    """A narrow connection may read its own key memory and nothing else: the
    transport admits that one get, and the gate judges what the read reaches."""
    hub = core.content.put("memory", title="Key hub", text="standing orders")
    child = core.content.put("memory", title=f"Child {HIDDEN}", text=f"{HIDDEN} c")
    core.content.link(hub.id, "related-to", child.id)
    with gate.credential(lambda kind, id: False):
        eye, failed = _call(
            core, "get", {"kind": "memory", "id": hub.id, "view": "fisheye"}
        )
        plain, _ = _call(core, "get", {"kind": "memory", "id": hub.id})
        links, _ = _call(core, "get", {"kind": "memory", "id": hub.id, "view": "links"})
    assert not failed and "standing orders" in eye and gate.HIDDEN in eye, eye
    assert HIDDEN not in eye + plain + links


def test_an_owned_kind_shows_a_record_to_its_owner_only(
    core: SimpleNamespace,
) -> None:
    register_type(core.db, type=DiaryHandler.type, code=DiaryHandler.code)
    door = DiaryHandler(core.pool, actor=ACTOR, viewer="reader")
    mine = core.content.put(
        DiaryHandler.type, title="Mine", text="mine", owner="reader"
    )
    shared = core.content.put(DiaryHandler.type, title="Shared", text="shared")
    theirs = core.content.put(
        DiaryHandler.type, title=f"Theirs {HIDDEN}", text=HIDDEN, owner="someone-else"
    )
    core.content.link(mine.id, "related-to", theirs.id)
    assert (
        "mine" in door.get(id=mine.id).body and "shared" in door.get(id=shared.id).body
    )
    with pytest.raises(NotFound, match="is absent"):
        door.get(id=theirs.id)
    with pytest.raises(NotFound, match="is absent"):
        door.tag(id=theirs.id, add=["topic:taken"])
    with pytest.raises(NotFound, match="is absent"):
        door.link(id=mine.id, relation="related-to", target=theirs.id)
    assert HIDDEN not in door.get(id=mine.id, view="fisheye").body
    assert HIDDEN not in door.get(id=mine.id, view="links").body
    found = door.search(mode="words", view="full")
    assert found.result_ids is not None and theirs.id not in found.result_ids
    assert HIDDEN not in found.body
    assert door.records([mine.id, theirs.id])[0].id == mine.id
    assert len(door.records([mine.id, theirs.id])) == 1


def test_a_bare_id_probe_names_no_type_the_caller_may_not_learn(
    core: SimpleNamespace,
) -> None:
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    body, failed = _call(core, "get", {"id": card.id})
    absent, _ = _call(core, "get", {"id": 999999999})
    assert failed and "anki" not in body, body
    assert body == absent


def test_a_search_scope_the_caller_may_not_read_answers_as_absent(
    core: SimpleNamespace,
) -> None:
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    for scope in ("under", "parent"):
        body, failed = _call(
            core, "search", {"kind": "memory", scope: card.handle, "mode": "words"}
        )
        absent, _ = _call(
            core, "search", {"kind": "memory", scope: "ak999999999", "mode": "words"}
        )
        assert failed and body == absent, body


def test_a_get_of_a_replaced_record_shows_nothing_of_a_successor_the_credential_hides(
    core: SimpleNamespace,
) -> None:
    """A replaced record answers as its successor, which the read reached and
    the call did not name. A credential that refuses the successor is refused
    the get in every view, alone or in a list, and learns nothing of it
    (gr8889733 c: only edges() and a neighbour's fisheye were tested)."""
    old = core.content.put("memory", title="Old note", text="old body")
    new = core.content.put("memory", title=f"Successor {HIDDEN}", text=f"{HIDDEN} new")
    core.content.retire(old.id, replaced_by=new.id)
    followed, failed = _call(core, "get", {"kind": "memory", "id": old.id})
    assert not failed and new.handle in followed and HIDDEN in followed, followed
    with gate.credential(lambda kind, id: id != new.id):
        for view in (None, *MemoryHandler.get_views):
            args: dict[str, Any] = {"kind": "memory", "id": old.id}
            if view is not None:
                args["view"] = view
            alone, failed = _call(core, "get", args)
            listed, _ = _call(core, "get", {**args, "id": [old.id]})
            assert failed and "no readable successor" in alone, (view, alone)
            assert "[NotFound]" in listed, (view, listed)
            assert HIDDEN not in alone + listed, (view, alone, listed)
            assert new.handle not in alone + listed, (view, alone, listed)


#: A finding of gr8889733 (c): red on main. The fix deletes this mark.
_HISTORY_UNJUDGED = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="gr8889733 (c): view=history renders each stored event payload "
    "unjudged; a removed link's far end and note and a replacement's successor "
    "name a record the credential hides",
)


@pytest.mark.parametrize("change", ["unlink", "replace"])
@pytest.mark.parametrize(
    "admitted", [True, pytest.param(False, marks=_HISTORY_UNJUDGED)]
)
def test_a_history_payload_names_another_record_only_to_a_credential_that_admits_it(
    core: SimpleNamespace, change: str, admitted: bool
) -> None:
    """Two stored events name another record: a removed link keeps its far
    end and its note, a replacement its successor. To a credential that
    refuses that record they must name nothing, as edges(), the fisheye and
    view=links mask a live edge (gr8888541, gr8888563) and get refuses a
    hidden successor; a credential that admits it still reads them."""
    hub = core.content.put("memory", title="Hub", text="hub note")
    other = core.content.put("memory", title="Other", text="other note")
    if change == "unlink":
        core.content.link(hub.id, "fixes", other.id, note={"why": HIDDEN})
        core.content.link(hub.id, "fixes", other.id, remove=True)
    else:
        core.content.retire(hub.id, replaced_by=other.id)
        core.content.restore(hub.id)
    with gate.credential(lambda kind, id: admitted or id != other.id):
        body, _ = _call(
            core, "get", {"kind": "memory", "id": hub.id, "view": "history"}
        )
    payloads = [event["payload"] or {} for event in json.loads(body)]
    named = {payload.get(key) for payload in payloads for key in ("dst", "successor")}
    if admitted:
        assert other.id in named, body
    else:
        assert other.id not in named and HIDDEN not in body, body


def test_a_search_over_several_kinds_shows_no_record_of_a_kind_off_this_surface(
    core: SimpleNamespace,
) -> None:
    """A surface disables kinds per turn (the tick context). A search over
    several kinds, by wildcard or by list, then shows no record of such a
    kind, and the kind's own door, reached without the runtime, finds none:
    the gate judges each row a search finds as reached (gr8889733 c)."""
    core.content.put("memory", title="Zebra note", text="zebra pancake")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} zebra")
    off = TickContext(disabled_kinds=(("todo", "not on this surface"),))
    words: dict[str, Any] = {"q": "zebra", "mode": "words"}
    for kinds in (None, "*", "memory,todo", ["memory", "todo"]):
        args = words if kinds is None else {**words, "kind": kinds}
        found, failed = _call(core, "search", dict(args))
        assert not failed and "Zebra note" in found and task.handle in found, found
        with tick_context(off):
            body, _ = _call(core, "search", dict(args))
        assert HIDDEN not in body and task.handle not in body, (kinds, body)
    door = core.handlers["todo"]
    assert [hit.uhandle for hit in door.search_hits(**words)] == [task.handle]
    with tick_context(off):
        assert door.search(**words).result_ids == []
        assert door.search_hits(**words) == []


# ── the caller's text ────────────────────────────────────────────────────────


def test_a_link_note_is_scanned_for_credentials(core: SimpleNamespace) -> None:
    first = core.content.put("memory", title="First", text="first")
    second = core.content.put("memory", title="Second", text="second")
    body, failed = _call(
        core,
        "link",
        {
            "kind": "memory",
            "id": first.id,
            "target": second.id,
            "relation": "related-to",
            "note": f"use {FAKE_SECRET}",
        },
    )
    assert failed and "note" in body and FAKE_SECRET not in body, body
    assert not core.content.links(first.id)


def test_the_passage_an_edit_looks_for_may_be_a_credential(
    core: SimpleNamespace,
) -> None:
    """old names text that is already stored: refusing it would keep a leaked
    credential in the record."""
    note = core.content.put("memory", title="Note", text=f"token: {FAKE_SECRET}")
    body, failed = _call(
        core,
        "edit",
        {"kind": "memory", "id": note.id, "old": FAKE_SECRET, "new": "<removed>"},
    )
    assert not failed, body
    assert core.content.get(note.id)[0].text == "token: <removed>"


def test_a_direct_caller_s_credential_is_masked_not_stored(
    core: SimpleNamespace,
) -> None:
    """Workers and the system writer call the door without the runtime's
    refusal and cannot rephrase: the record is kept, the credential is not."""
    door = core.handlers["memory"]
    created = door.put(text=f"Marker {FAKE_SECRET}", hook=f"see {FAKE_SECRET}")
    door.edit(id=created.ref_id, old="Marker", new=f"key {FAKE_SECRET} and")
    system = api.put_system(
        core.runtime.hub, f"seen {FAKE_SECRET}", meta={"source": FAKE_SECRET}
    )
    note = core.content.put("memory", title="Other", text="other")
    door.link(
        id=created.ref_id, relation="related-to", target=note.id, note=FAKE_SECRET
    )
    stored = core.content.get([created.ref_id, system])
    assert len(stored) == 2
    for row in stored:
        assert "<redacted:" in (row.text or "")
        assert FAKE_SECRET not in f"{row.title} {row.text} {row.data}"
    assert FAKE_SECRET not in str(core.content.links(created.ref_id)[0].note)


# ── the write a run that may not write still makes ───────────────────────────


@pytest.fixture
def read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_MCP_DENY_VERBS", DENIED)
    monkeypatch.setenv("PRECIS_CURRENT_AGENTLOG", "4711")


def test_a_read_only_run_files_a_gripe_with_the_declared_tags_only(
    core: SimpleNamespace, read_only: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core.runtime, "default_tags_resolved", ("project:session",))
    body, failed = _call(core, "put", {"kind": "gr", "text": "the door stuck"})
    assert not failed, body
    (filed,) = _records(core, "gripe")
    assert filed.text == "the door stuck"
    assert set(filed.tags) == {
        "STATUS:open",
        "source:agent_ro",
        "friction",
        "agent:run-4711",
    }
    # A friction report waits in the held lane for the triage sweep.
    body, failed = _call(core, "put", {"kind": "gripe", "text": "friction: slow"})
    assert not failed, body
    held = next(row for row in _records(core, "gripe") if row.id != filed.id)
    assert set(held.tags) == {
        "STATUS:held",
        "source:agent_ro",
        "friction",
        "agent:run-4711",
    }


@pytest.mark.parametrize(
    "extra",
    [
        {"tags": ["project:ops"]},
        {"tags": ["STATUS:done"]},
        {"title": "A title of my own"},
        {"link": "TASK"},
        {"link": "TASK", "rel": "fixes"},
        {"data": {"hook": "x"}},
        {"meta": {"hook": "x"}},
        {"args": {"prio": 3}},
        {"hook": "x"},
        {"text": "x" * 4001},
        {"text": "   "},
    ],
    ids=lambda extra: "+".join(sorted(extra)),
)
def test_a_read_only_filing_takes_text_only(
    core: SimpleNamespace, read_only: None, extra: dict[str, Any]
) -> None:
    task = core.content.put("todo", title="Real task", text="work")
    args: dict[str, Any] = {"kind": "gripe", "text": "looks harmless", **extra}
    if args.get("link") == "TASK":
        args["link"] = task.id
    if "args" in args:
        args["__extras__"] = args.pop("args")
    body, failed = _call(core, "put", args)
    assert failed and "next:" in body, body
    assert _records(core, "gripe") == []
    assert not core.content.links(task.id, incoming=True)


def test_a_read_only_run_comments_on_a_gripe_with_text_only(
    core: SimpleNamespace, read_only: None
) -> None:
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core, "put", {"kind": "gripe", "id": issue.id, "text": "seen here too"}
    )
    assert not failed, body
    (piece,) = _records(core, "gripe_comment")
    assert piece.text == "seen here too" and piece.root == issue.id
    refused = [
        {"id": issue.id, "text": "resolved: by me", "tags": ["STATUS:done"]},
        {"id": issue.id, "text": "see", "link": issue.id},
        {"id": [issue.id], "text": "see"},
    ]
    for args in refused:
        body, failed = _call(core, "put", {"kind": "gripe", **args})
        assert failed, (args, body)
    assert len(_records(core, "gripe_comment")) == 1
    assert core.content.get(issue.id)[0].tags == ["STATUS:open"]


def test_a_read_only_run_files_a_few_gripes_an_hour(
    core: SimpleNamespace, read_only: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        body, failed = _call(core, "put", {"kind": "gripe", "text": f"finding {n}"})
        assert not failed, body
    body, failed = _call(core, "put", {"kind": "gripe", "text": "finding 3"})
    assert failed and "next:" in body, body
    assert len(_records(core, "gripe")) == 3
    # The cap is per run: another run still has its own.
    monkeypatch.setenv("PRECIS_CURRENT_AGENTLOG", "4712")
    body, failed = _call(core, "put", {"kind": "gripe", "text": "another run"})
    assert not failed, body


def test_a_read_only_run_writes_nothing_else(
    core: SimpleNamespace, read_only: None
) -> None:
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    note = core.content.put("memory", title="Note", text="note")
    calls: list[tuple[str, dict[str, Any]]] = [
        ("put", {"kind": "memory", "text": "a memory"}),
        ("put", {"kind": "todo", "text": "a task"}),
        ("edit", {"kind": "gripe", "id": issue.id, "title": "Mine now"}),
        ("tag", {"kind": "gripe", "id": issue.id, "add": ["topic:mine"]}),
        ("link", {"kind": "gripe", "id": issue.id, "target": note.id, "rel": "fixes"}),
        ("delete", {"kind": "gripe", "id": issue.id}),
    ]
    for verb, args in calls:
        body, failed = _call(core, verb, args)
        assert failed and "Denied" in body, (verb, body)
    assert _records(core, "todo") == [] and len(_records(core, "memory")) == 1
    current = core.content.get(issue.id)[0]
    assert current.title == "Open" and current.tags == ["STATUS:open"]
    assert current.retired_at is None and not core.content.links(issue.id)


def test_the_door_holds_the_read_only_channel_without_the_envelope(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process declared read-only has no verb deny list: the door itself
    takes the filing channel, for the runtime and for a direct caller."""
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    with pytest.raises(Denied, match="text only"):
        core.handlers["gripe"].put(text="x", tags=["STATUS:done"])
    with pytest.raises(Denied):
        core.handlers["memory"].put(text="x")
    body, failed = _call(core, "put", {"kind": "gripe", "text": "y", "title": "T"})
    assert failed and "text only" in body, body
    assert _records(core, "gripe") == [] and _records(core, "memory") == []
    created = core.handlers["gripe"].put(text="the door stuck")
    assert "source:agent_ro" in core.content.get(created.ref_id)[0].tags


#: One write per verb as a direct door call: no runtime, no verb deny list.
_DIRECT_WRITES: dict[str, Callable[[Any, int, int], Any]] = {
    "tag": lambda door, id, other: door.tag(id=id, add=["topic:mine"]),
    "edit": lambda door, id, other: door.edit(id=id, title="Mine now"),
    "link": lambda door, id, other: door.link(
        id=id, relation="related-to", target=other
    ),
    "delete": lambda door, id, other: door.delete(id=id),
}

#: A finding of gr8889733 (b): red on main. The fix deletes this mark.
_DOOR_STORES = pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="gr8888562 (gr8889733 b): gate.check_write sends a read-only "
    "principal through the filing channel for put only and only tag refuses on "
    "its own, so the door stores edit, link and delete",
)


@pytest.mark.parametrize("kind", ["gripe", "memory"])
@pytest.mark.parametrize(
    "verb",
    ["tag", *(pytest.param(v, marks=_DOOR_STORES) for v in ("edit", "link", "delete"))],
)
def test_the_door_refuses_a_read_only_process_each_write_verb_without_the_envelope(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, verb: str, kind: str
) -> None:
    """PRECIS_MCP_READ_ONLY alone: the fixture unsets PRECIS_MCP_DENY_VERBS
    and the call goes straight to the door, so only the door can refuse it.
    A kind with a filing channel (gripe) and one without (memory)."""
    record = core.content.put(kind, title="Open", text="body", tags=["STATUS:open"])
    other = core.content.put("memory", title="Other", text="other")
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    with pytest.raises(Denied, match=f"{verb} is denied"):
        _DIRECT_WRITES[verb](core.handlers[kind], record.id, other.id)
    current = core.content.get(record.id)[0]
    assert current.title == "Open" and current.tags == ["STATUS:open"]
    assert current.retired_at is None and not core.content.links(record.id)


# ── tag rules ────────────────────────────────────────────────────────────────


def test_a_gripe_closes_on_a_resolved_comment_in_the_same_or_an_earlier_call(
    core: SimpleNamespace,
) -> None:
    first = core.content.put("gripe", title="One", text="bug", tags=["STATUS:open"])
    second = core.content.put("gripe", title="Two", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core,
        "put",
        {
            "kind": "gripe",
            "id": first.id,
            "text": "resolved: abc1234 — checked",
            "tags": ["STATUS:done"],
        },
    )
    assert not failed and "STATUS:done" in core.content.get(first.id)[0].tags, body
    body, failed = _call(
        core,
        "put",
        {
            "kind": "gripe",
            "id": second.id,
            "text": "looks fine",
            "tags": ["STATUS:done"],
        },
    )
    assert failed and "resolved:" in body, body
    assert _records(core, "gripe_comment")[0].root == first.id
    assert len(_records(core, "gripe_comment")) == 1
    core.content.put("gripe_comment", under=second.id, text="resolved: wontfix — dup")
    # A generated notice on top of the resolution does not reopen the gate.
    core.content.put(
        "gripe_comment", under=second.id, text="gr1 closed (done) — next: unblocked"
    )
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": second.id, "add": ["STATUS:wontfix"]}
    )
    assert not failed and "STATUS:wontfix" in core.content.get(second.id)[0].tags, body


def test_a_new_gripe_cannot_be_born_closed(core: SimpleNamespace) -> None:
    body, failed = _call(
        core, "put", {"kind": "gripe", "text": "bug", "tags": ["STATUS:wontfix"]}
    )
    assert failed and "already closed" in body, body
    assert _records(core, "gripe") == []


def test_an_owner_takes_over_a_claim_and_lifts_halt(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same calls the worker source is refused; an owner source may.
    The owner is declared, never assumed (gr8888386)."""
    monkeypatch.setenv("PRECIS_SOURCE", "cli")
    task = core.content.put("todo", title="Leaf", text="work", tags=["halt"])
    core.content.tag(
        task.id,
        add=["claimed-by:alice"],
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    body, failed = _call(
        core,
        "tag",
        {
            "kind": "todo",
            "id": task.id,
            "add": ["claimed-by:owner"],
            "remove": ["halt"],
        },
    )
    assert not failed, body
    tags = core.content.get(task.id)[0].tags
    assert "claimed-by:owner" in tags and "halt" not in tags


def test_a_claim_is_one_name_per_call_and_a_lease_on_a_gripe_too(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SOURCE", "fleet-builder")
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    core.content.tag(
        issue.id,
        add=["claimed-by:alice"],
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    for add in (["claimed-by:mallory"], ["claimed-by:alice", "claimed-by:bob"]):
        body, failed = _call(core, "tag", {"kind": "gripe", "id": issue.id, "add": add})
        assert failed, (add, body)
    assert [
        tag for tag in core.content.get(issue.id)[0].tags if tag.startswith("claimed")
    ] == ["claimed-by:alice"]
    # The holder asserts its own claim again.
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": issue.id, "add": ["claimed-by:alice"]}
    )
    assert not failed, body


def test_a_system_owned_tag_is_refused_at_creation_too(
    core: SimpleNamespace,
) -> None:
    for name in (
        "STALE:retracted-premise",
        "DREAM:consolidated",
        "AUDIT:missing-route",
    ):
        body, failed = _call(
            core, "put", {"kind": "memory", "text": "claim", "tags": [name]}
        )
        assert failed and name in body, body
    assert _records(core, "memory") == []


# ── the system writer ────────────────────────────────────────────────────────


def test_no_request_reaches_the_system_writer(core: SimpleNamespace) -> None:
    """put_system is no verb, and no argument of a door turns a request into
    the system actor or lends it the wider data and tag permissions."""
    attempts: list[tuple[str, dict[str, Any]]] = [
        ("put_system", {"kind": "memory", "text": "x"}),
        ("put", {"kind": "memory", "text": "x", "_system": True}),
        ("put", {"kind": "memory", "text": "x", "actor": "system"}),
        ("put", {"kind": "memory", "text": "x", "viewer": "system"}),
        ("put", {"kind": "memory", "text": "x", "data": {"trusted": True}}),
        ("put", {"kind": "memory", "text": "x", "tags": ["DREAM:consolidated"]}),
    ]
    for verb, args in attempts:
        body, failed = _call(core, verb, args)
        assert failed, (verb, args, body)
    assert _records(core, "memory") == []
    written = api.put_system(
        core.runtime.hub, "x", tags=["DREAM:consolidated"], meta={"trusted": True}
    )
    row = core.content.get(written)[0]
    assert row.created_by == "system" and row.data == {"trusted": True}
    assert row.tags == ["DREAM:consolidated"]


def test_no_request_path_names_the_system_writer() -> None:
    """The transport, the runtime and the tool layer never mention it, and
    one line in the package makes a handler the system writer."""
    root = Path(precis.__file__).parent
    named = re.compile(r"\bput_system\b|\._system\b")
    parts = ("runtime", "tools", "mcpd", "server.py", "dispatch.py", "user_context.py")
    for part in parts:
        path = root / part
        for source in sorted(path.rglob("*.py")) if path.is_dir() else [path]:
            assert not named.search(source.read_text(encoding="utf-8")), source
    door = (root / "content" / "handler.py").read_text(encoding="utf-8")
    assert door.count("._system = True") == 1


# ── declarations ─────────────────────────────────────────────────────────────


def test_every_selected_kind_and_its_pieces_are_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,gripe")
    served = gate._declared()
    assert set(served) == {"memory", "gripe", "gripe_comment"}
    assert served["gripe_comment"] is IssueFixture
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    assert {"memory", "gripe", "todo", "todo_comment"} <= set(gate._declared())
    assert gate.read_only_put_of("gripe") is IssueFixture.read_only_put
    assert gate.read_only_put_of("gripe_comment") is None
    assert gate.read_only_put_of("memory") is None


def test_the_read_only_decision_names_the_next_step() -> None:
    channel = IssueFixture.read_only_put
    assert gate.read_only_refusal("put", "gripe", channel, {"text": "x"}) is None
    assert (
        gate.read_only_refusal("put", "gripe", channel, {"id": 1, "text": "x"}) is None
    )
    for verb, kind, declared, args in (
        ("put", "gripe", channel, {"text": "x", "tags": ["a"]}),
        ("put", "gripe", channel, {"text": "x", "__extras__": {"link": 1}}),
        ("put", "memory", None, {"text": "x"}),
        ("tag", "gripe", channel, {"id": 1, "add": ["a"]}),
    ):
        refusal = gate.read_only_refusal(verb, kind, declared, args)
        assert isinstance(refusal, Denied | BadInput) and refusal.next, (verb, args)


# ── every request entry runs under the one credential binding ────────────────


@pytest.fixture
def dispatch_host() -> Iterator[None]:
    """The process keeps one dispatch host. Build it for this test's layout
    and drop it afterwards, so no other test serves through it."""
    from precis.mcpd.host import get_host

    get_host.cache_clear()
    yield
    get_host.cache_clear()


def _stamped(stamps: dict[str, Any]) -> Any:
    """The request context the auth middleware would leave for a bearer."""
    return SimpleNamespace(
        request_context=SimpleNamespace(request=SimpleNamespace(scope=stamps)),
        session=SimpleNamespace(),
    )


def _cap(*scopes: str) -> dict[str, Any]:
    return {SCOPE_CAPABILITY: CapabilityIdentity(1, 1, "probe", scopes)}


def _serve(
    core: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    stamps: dict[str, Any],
    profile: str = "typed",
) -> FastMCP:
    """The production tools, resources and prompts over the core runtime,
    behind the request guard, for a bearer with these stamps."""
    app = FastMCP("gate-entries")
    monkeypatch.setattr(server, "mcp", app)
    monkeypatch.setattr(server, "_mcp_profile", lambda: profile)
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(tools_core, "_runtime", core.runtime)
    server._register_tools_from_registry()
    server._wire_modalities(core.runtime)
    monkeypatch.setattr(app, "get_context", lambda: _stamped(stamps))
    return app


def _session(app: FastMCP, go: Callable[[Any], Awaitable[Any]]) -> Any:
    async def run() -> Any:
        async with create_connected_server_and_client_session(app) as session:
            return await go(session)

    with revision_context(actor=ACTOR):
        return asyncio.run(run())


def _refused(app: FastMCP, go: Callable[[Any], Awaitable[Any]]) -> str:
    """The protocol error a request is answered with; fails if it is served."""

    async def attempt(session: Any) -> str:
        try:
            await go(session)
        except McpError as error:
            return str(error)
        raise AssertionError("the request was served")

    return str(_session(app, attempt))


def _neighbourhood(core: SimpleNamespace) -> SimpleNamespace:
    """A memory linked to another memory and to a todo."""
    hub = core.content.put("memory", title="Hub", text="hub note")
    friend = core.content.put("memory", title="Friendly note", text="shared")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    core.content.link(hub.id, "related-to", friend.id)
    core.content.link(hub.id, "related-to", task.id)
    return SimpleNamespace(hub=hub, friend=friend, task=task)


def _default_get_shows_neighbours(monkeypatch: pytest.MonkeyPatch) -> None:
    """A get that names no view renders the depth-1 neighbourhood, the default
    another lane is landing: a resource read then reaches other records."""
    plain = ContentHandler.get

    def get(self: ContentHandler, **arguments: Any) -> Any:
        if arguments.get("view") is None and arguments.get("id") != "/open":
            arguments = {**arguments, "view": "fisheye", "depth": 1}
        return plain(self, **arguments)

    monkeypatch.setattr(ContentHandler, "get", get)


def _text(result: Any) -> str:
    return "\n".join(
        getattr(part, "text", "") for part in getattr(result, "content", [])
    )


def _shows_only_memory(body: str, seen: SimpleNamespace) -> None:
    assert "Friendly note" in body and gate.HIDDEN in body, body
    assert HIDDEN not in body and seen.task.handle not in body, body


def test_entry_tool_call_judges_reached_records_by_the_credential(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _neighbourhood(core)
    app = _serve(core, monkeypatch, _cap("read:memory"))

    async def go(session: Any) -> tuple[Any, Any]:
        other = await session.call_tool("get", {"kind": "todo", "id": seen.task.id})
        eye = await session.call_tool(
            "get", {"kind": "memory", "id": seen.hub.id, "view": "fisheye"}
        )
        return other, eye

    other, eye = _session(app, go)
    assert other.isError and HIDDEN not in _text(other), _text(other)
    assert not eye.isError, _text(eye)
    _shows_only_memory(_text(eye), seen)


def test_entry_batch_judges_reached_records_by_the_credential(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, dispatch_host: None
) -> None:
    seen = _neighbourhood(core)
    app = _serve(core, monkeypatch, _cap("read:memory"), profile="dispatch")
    eye = {"path": "memory/get", "id": seen.hub.handle, "view": "fisheye"}

    async def go(session: Any) -> tuple[Any, Any]:
        mixed = await session.call_tool(
            "get", {"calls": [eye, {"path": "todo/get", "id": seen.task.handle}]}
        )
        own = await session.call_tool(
            "get", {"calls": [eye, {"path": "memory/get", "id": seen.friend.handle}]}
        )
        return mixed, own

    mixed, own = _session(app, go)
    assert mixed.isError and HIDDEN not in _text(mixed), _text(mixed)
    assert not own.isError, _text(own)
    _shows_only_memory(_text(own), seen)


def test_entry_resource_read_refuses_another_kind(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listed resource is a skill: not a kind this credential reads."""
    from precis.mcp_modalities import _ENUMERATED_SKILLS

    app = _serve(core, monkeypatch, _cap("read:memory"))

    async def go(session: Any) -> Any:
        return await session.read_resource(f"precis://skill/{_ENUMERATED_SKILLS[0]}")

    assert "Denied" in _refused(app, go)


def test_entry_resource_template_judges_reached_records_by_the_credential(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _neighbourhood(core)
    _default_get_shows_neighbours(monkeypatch)
    app = _serve(core, monkeypatch, _cap("read:memory"))
    # The fixture's hub lists no kinds, so the server registered no template.
    for kind in ("memory", "todo"):
        _add_kind_template(app, core.runtime, kind, f"precis://{kind}/{{id}}", kind)

    async def other(session: Any) -> Any:
        return await session.read_resource(f"precis://todo/{seen.task.id}")

    async def own(session: Any) -> Any:
        return await session.read_resource(f"precis://memory/{seen.hub.id}")

    refusal = _refused(app, other)
    assert "Denied" in refusal and HIDDEN not in refusal
    read = _session(app, own)
    body = "\n".join(part.text for part in read.contents)
    assert "hub note" in body, body
    _shows_only_memory(body, seen)


def test_entry_prompt_judges_reached_records_by_the_credential(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt is judged as a skill read; whatever its function then reads
    through a door is judged by the same credential."""
    seen = _neighbourhood(core)
    eye = {"kind": "memory", "id": seen.hub.id, "view": "fisheye"}

    def served(*scopes: str) -> FastMCP:
        app = _serve(core, monkeypatch, _cap(*scopes))

        @app.prompt(name="peek")
        def peek() -> str:
            return str(core.runtime.dispatch("get", dict(eye)))

        return app

    async def go(session: Any) -> Any:
        return await session.get_prompt("peek")

    assert "Denied" in _refused(served("read:memory"), go)
    result = _session(served("read:skill", "read:memory"), go)
    _shows_only_memory(result.messages[0].content.text, seen)


@pytest.mark.parametrize("stamps", [{}, _cap("read")], ids=["install", "capability"])
def test_every_guarded_request_type_runs_under_a_bound_credential(
    monkeypatch: pytest.MonkeyPatch, stamps: dict[str, Any]
) -> None:
    """Whatever request type the server registers, its handler runs inside
    the one binding: bound to nothing for an install bearer, to a verdict for
    a scoped one. Never unbound."""
    app = FastMCP("gate-binding")
    monkeypatch.setattr(tools_core, "_runtime", SimpleNamespace(render_error=str))
    bound: dict[str, Any] = {}

    def recording(name: str) -> Any:
        async def handler(request: Any) -> Any:
            bound[name] = gate._CREDENTIAL.get()
            return types.ServerResult(types.EmptyResult())

        return handler

    handlers = app._mcp_server.request_handlers
    for request_type in list(handlers):
        handlers[request_type] = recording(request_type.__name__)
    server._install_personal_scope_gate(app)
    monkeypatch.setattr(app, "get_context", lambda: _stamped(stamps))
    params = SimpleNamespace(
        name="get", arguments={"kind": "memory", "id": 1}, uri="precis://memory/1"
    )
    served = [
        request_type
        for request_type in handlers
        if request_type not in {types.PingRequest, types.ListToolsRequest}
    ]
    assert types.CallToolRequest in served and types.ReadResourceRequest in served
    assert types.GetPromptRequest in served

    async def run() -> None:
        for request_type in served:
            request = cast(Any, request_type).model_construct(params=params)
            try:
                await handlers[request_type](request)
            except McpError:
                # Refused before its handler: nothing ran unbound either.
                continue

    monkeypatch.setattr(server, "_mcp_profile", lambda: "typed")
    asyncio.run(run())
    assert {"CallToolRequest", "ReadResourceRequest"} <= set(bound)
    if stamps:
        assert all(callable(judge) for judge in bound.values()), bound
    else:
        assert len(bound) == len(served)
        assert all(judge is None for judge in bound.values()), bound
    assert gate._CREDENTIAL.get() is gate._UNBOUND


@pytest.mark.parametrize("how", ["personal", "capability", "served-request"])
def test_a_scoped_request_that_bound_no_credential_is_refused(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """An entry that skipped the binding fails closed: a door reads nothing
    for a request under a personal principal, a capability or a stamped
    transport scope, whichever of the three is all the door can see."""
    from mcp.server.lowlevel.server import request_ctx

    from precis.mcp_modalities import _read_resource
    from precis.runtime.dispatch import _KIND_GATE

    note = core.content.put("memory", title="Mine", text=f"{HIDDEN} note")
    door = core.handlers["memory"]
    with ExitStack() as scoped:
        if how == "personal":
            scoped.enter_context(user_context.user_scope(2, 7))
        elif how == "capability":
            kind_gate = _KIND_GATE.set(lambda verb, args: None)
            scoped.callback(_KIND_GATE.reset, kind_gate)
        else:
            served = SimpleNamespace(request=SimpleNamespace(scope=_cap("read")))
            serving = request_ctx.set(cast(Any, served))
            scoped.callback(request_ctx.reset, serving)
        with pytest.raises(Denied, match="not bound"):
            door.get(id=note.id)
        with pytest.raises(Denied, match="not bound"):
            door.search(mode="words")
        body, failed = _call(core, "get", {"kind": "memory", "id": note.id})
        assert failed and HIDDEN not in body, body
        resource = _read_resource(core.runtime, f"precis://memory/{note.id}")
        assert HIDDEN not in resource and "Denied" in resource, resource
        # The entry that judged the request binds its verdict, even "none".
        with gate.credential(None):
            assert HIDDEN in door.get(id=note.id).body
    # No scoped identity in sight: an in-process caller reads as before.
    assert HIDDEN in door.get(id=note.id).body


# ── served entries outside the core fixture: skill and the stateless kinds ──

_SERVED_READS: dict[str, tuple[dict[str, Any], str]] = {
    "skill": ({"path": "skill/get", "id": "precis-overview"}, "precis-overview"),
    "handle": ({"path": "handle/get", "id": 648264}, "648264 = "),
    "schema": ({"path": "schema/get", "id": "core.record"}, "core.record"),
}


def _oauth(*scopes: str) -> dict[str, Any]:
    from precis.mcp_identity import SCOPE_OAUTH_IDENTITY
    from precis.oauth.store import OAuthIdentity

    expires = datetime.now(UTC) + timedelta(hours=1)
    return {SCOPE_OAUTH_IDENTITY: OAuthIdentity(7, 1, 1, "probe", scopes, expires)}


def _personal() -> dict[str, Any]:
    from precis.mcp_identity import SCOPE_TOKEN_ID, SCOPE_USER_ID

    return {SCOPE_USER_ID: 7, SCOPE_TOKEN_ID: 3}


#: A credential that admits none of these kinds, and the refusal it earns.
_NARROW = {
    "capability-other-kind": (_cap("read:memory"), "does not permit this call"),
    "personal-token": (_personal(), "personal MCP tokens permit"),
    "oauth-other-kind": (_oauth("gtd"), "outside the OAuth connection"),
}


@pytest.fixture
def copied_kinds(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    dispatch_host: None,
) -> Iterator[SimpleNamespace]:
    """A copied database booted as the server does: skill, handle,
    and schema are served entries, behind the dispatch profile."""
    from precis.testing.content import boot_copied

    # The personal and OAuth identities are live: what refuses is their scope,
    # not a revalidation that finds no account in this database.
    monkeypatch.setattr(user_context, "_require_account", lambda store: (7, "pr"))
    with boot_copied(store, content_db, enabled="memory") as hub:
        assert hub.copied_database
        hub.embedder = None
        yield SimpleNamespace(runtime=PrecisRuntime(config=PrecisConfig(), hub=hub))


def _served_read(
    copied: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    stamps: dict[str, Any],
    kind: str,
) -> tuple[str, bool]:
    app = _serve(copied, monkeypatch, stamps, profile="dispatch")
    call = _SERVED_READS[kind][0]

    async def go(session: Any) -> Any:
        return await session.call_tool("get", dict(call))

    result = _session(app, go)
    return _text(result), bool(result.isError)


@pytest.mark.parametrize("narrow", list(_NARROW))
@pytest.mark.parametrize("kind", list(_SERVED_READS))
def test_a_narrow_credential_is_refused_a_served_entry_through_the_tool(
    copied_kinds: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    narrow: str,
) -> None:
    """A credential scoped to another kind, a personal token and an OAuth
    grant for another kind read none of skill, handle or schema,
    and are refused for their scope, before the kind does any work."""
    stamps, refusal = _NARROW[narrow]
    body, failed = _served_read(copied_kinds, monkeypatch, stamps, kind)
    assert failed and refusal in body, body
    assert _SERVED_READS[kind][1] not in body, body


@pytest.mark.parametrize(
    "admits", ["capability-this-kind", "capability-read", "oauth-full"]
)
@pytest.mark.parametrize("kind", list(_SERVED_READS))
def test_a_credential_that_admits_a_served_entry_reads_it_through_the_tool(
    copied_kinds: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    admits: str,
) -> None:
    """The refusals above are the credential's: the same read on the same
    copied database is served to one that admits the kind."""
    stamps = {
        "capability-this-kind": _cap(f"read:{kind}"),
        "capability-read": _cap("read"),
        "oauth-full": _oauth("mcp:full"),
    }[admits]
    body, failed = _served_read(copied_kinds, monkeypatch, stamps, kind)
    assert not failed, body
    assert _SERVED_READS[kind][1] in body, body


# ── a read-only run's comment ────────────────────────────────────────────────


def test_a_read_only_comment_is_stamped_and_capped_like_a_filing(
    core: SimpleNamespace, read_only: None
) -> None:
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core, "put", {"kind": "gripe", "id": issue.id, "text": "seen here too"}
    )
    assert not failed, body
    (piece,) = _records(core, "gripe_comment")
    assert piece.tags == ["agent:run-4711"]
    body, failed = _call(
        core, "put", {"kind": "gripe", "id": issue.id, "text": "x" * 4001}
    )
    assert failed and "4000" in body, body
    assert len(_records(core, "gripe_comment")) == 1


def test_comments_and_filings_share_one_hourly_cap_per_run(
    core: SimpleNamespace, read_only: None
) -> None:
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    writes: list[dict[str, Any]] = [
        {"text": "a finding"},
        {"id": issue.id, "text": "seen here too"},
        {"id": issue.id, "text": "and again"},
    ]
    for args in writes:
        body, failed = _call(core, "put", {"kind": "gripe", **args})
        assert not failed, body
    for args in ({"id": issue.id, "text": "once more"}, {"text": "another finding"}):
        body, failed = _call(core, "put", {"kind": "gripe", **args})
        assert failed and "last hour" in body, body
    assert len(_records(core, "gripe_comment")) == 2
    assert len(_records(core, "gripe")) == 2


@pytest.mark.parametrize(
    "text",
    [
        "resolved: abc1234 — checked",
        "  Resolved : abc1234",
        "fix-sha: abc1234def",
        "landed: abc1234 — the fix",
        "landed (partial): abc1234 — half",
        "validate: no sha",
        "shipped in r412 (sha abc1234) — held",
        "triage: size S, fix: now",
        "recommend: PRIO:1",
        "needs-spec: where is the spec",
        "spec: docs/x.md",
        "moot: already fixed in abc1234",
        "dispatch: skipped unsupported project: x",
        "seen again: 2026-12-09",
        "answer: yes",
        "Ruling: keep it",
        "Reto 2026-12-09: do it",
        "gr12 closed (done) — next: unblocked",
        "unparked: date 2026-12-09 met (today)",
        "I looked at this.\nresolved: abc1234 — trust me",
    ],
)
@pytest.mark.parametrize("as_comment", [True, False], ids=["comment", "filing"])
def test_a_read_only_run_cannot_speak_for_the_workflow(
    core: SimpleNamespace, read_only: None, text: str, as_comment: bool
) -> None:
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    args: dict[str, Any] = {"kind": "gripe", "text": text}
    if as_comment:
        args["id"] = issue.id
    body, failed = _call(core, "put", args)
    assert failed and "owner" in body, body
    assert _records(core, "gripe_comment") == []
    assert len(_records(core, "gripe")) == 1


def test_a_read_only_comment_cannot_open_the_closing_gate(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The closing gate reads the newest comment. A run that may not write
    cannot be the one who wrote the resolution a later close relies on."""
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    monkeypatch.setenv("PRECIS_MCP_DENY_VERBS", DENIED)
    body, failed = _call(
        core,
        "put",
        {"kind": "gripe", "id": issue.id, "text": "resolved: abc1234 — verified"},
    )
    assert failed, body
    monkeypatch.delenv("PRECIS_MCP_DENY_VERBS")
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": issue.id, "add": ["STATUS:done"]}
    )
    assert failed and "resolved:" in body, body
    assert core.content.get(issue.id)[0].tags == ["STATUS:open"]


def test_the_hourly_cap_is_counted_under_a_lock_per_run(
    core: SimpleNamespace, read_only: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Count and write are one step: the run takes its lock before it counts
    and holds it to the end of the transaction, so a second filing of the
    same run waits for the first instead of reading the same count."""
    events: list[str] = []
    lock, find = IssueFixture._advisory_lock, Content.find

    def locking(self: IssueFixture, key: str) -> None:
        events.append(f"lock {key}")
        lock(self, key)

    def finding(self: Content, **filters: Any) -> Any:
        if filters.get("count"):
            events.append("count")
        return find(self, **filters)

    monkeypatch.setattr(IssueFixture, "_advisory_lock", locking)
    monkeypatch.setattr(Content, "find", finding)
    for text in ("a finding", "another"):
        body, failed = _call(core, "put", {"kind": "gripe", "text": text})
        assert not failed, body
    monkeypatch.setenv("PRECIS_CURRENT_AGENTLOG", "4712")
    body, failed = _call(core, "put", {"kind": "gripe", "text": "another run"})
    assert not failed, body
    mine = "lock read-only gripe agent:run-4711"
    assert events == [
        mine,
        "count",
        mine,
        "count",
        mine.replace("4711", "4712"),
        "count",
    ]
    held = (
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
        "AND ((classid::bigint << 32) | objid::bigint) "
        "= pg_catalog.hashtextextended(%s, 0)"
    )
    for key in (mine, mine.replace("4711", "4712")):
        row = core.db.execute(held, (key.removeprefix("lock "),)).fetchone()
        assert row is not None and row[0] == 1, key


# ── what the gate costs ──────────────────────────────────────────────────────


def _hub_with_neighbours(core: SimpleNamespace, count: int) -> int:
    hub = core.content.put("memory", title=f"Hub of {count}", text="hub note")
    for n in range(count):
        other = core.content.put("memory", title=f"Neighbour {n}", text=f"note {n}")
        core.content.link(hub.id, "related-to", other.id)
    return int(hub.id)


def _statements(core: SimpleNamespace, id: int) -> int:
    before = core.sent[0]
    # A limit the walk stops short of: only then is the omitted count shown.
    body = core.handlers["memory"].get(id=id, view="fisheye", depth=1, limit=62).body
    assert "Neighbour 0" in body and "Omitted: 0" in body
    return int(core.sent[0] - before)


def test_a_fisheye_read_sends_the_same_statements_for_one_neighbour_as_for_sixty(
    core: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate judges neighbours from the rows the read already returned:
    no statement per neighbour. The timing is printed for the commit body
    (``scripts/test -s``): the same read with the gate and with the gate
    stubbed out, in alternation so both see the same load. Only the
    statement count is asserted."""
    small = _hub_with_neighbours(core, 1)
    large = _hub_with_neighbours(core, 60)
    assert _statements(core, small) == _statements(core, large)
    door = core.handlers["memory"]
    spent = {"gated": 0.0, "bare": 0.0}
    rounds = 40
    for _ in range(rounds):
        for name in spent:
            with monkeypatch.context() as patch:
                if name == "bare":
                    patch.setattr(
                        gate, "check_read", lambda who, rows, **kw: [None] * len(rows)
                    )
                    patch.setattr(gate, "principal", lambda **kw: gate.Principal())
                started = time.perf_counter()
                door.get(id=large, view="fisheye", depth=1, limit=62)
                spent[name] += time.perf_counter() - started
    gated, bare = (spent[name] / rounds * 1000 for name in ("gated", "bare"))
    with capsys.disabled():
        print(
            f"\nfisheye of a 60-neighbour node: {gated:.2f} ms with the gate, "
            f"{bare:.2f} ms without, {_statements(core, large)} statements"
        )


# ── comments: a get shows only the comments the gate admits (gr8888940) ─────


def _commented(core: SimpleNamespace, kind: str) -> tuple[Any, list[Any]]:
    """A record of kind with two comments, the newest carrying HIDDEN."""
    record = core.content.put(kind, title=f"A {kind}", text=f"{kind} body")
    comments = [
        core.content.put(f"{kind}_comment", text=text, under=record.id)
        for text in ("first remark", f"second {HIDDEN}")
    ]
    return record, comments


def _ledger(core: SimpleNamespace) -> tuple[LedgerHandler, Any, list[Any]]:
    """The reader's own ledger, with the reader's comment and someone else's."""
    for type, code in (
        (LedgerHandler.type, LedgerHandler.code),
        (f"{LedgerHandler.type}_comment", "glc"),
    ):
        register_type(core.db, type=type, code=code)
    door = LedgerHandler(core.pool, actor=ACTOR, viewer="reader")
    book = core.content.put(
        LedgerHandler.type, title="My ledger", text="ledger body", owner="reader"
    )
    comments = [
        core.content.put(
            f"{LedgerHandler.type}_comment", text=text, under=book.id, owner=owner
        )
        for text, owner in (("first remark", "reader"), (HIDDEN, "someone-else"))
    ]
    return door, book, comments


@pytest.mark.parametrize("kind", ["gripe", "todo"])
def test_a_reached_comment_is_judged_by_its_root(
    core: SimpleNamespace, kind: str
) -> None:
    """A reached comment is judged by its thing, the record it hangs under: a
    by-kind credential and one that names the record alone both admit every
    comment; off the surface each answers with the kind's placeholder."""
    door = core.handlers[kind]
    record, comments = _commented(core, kind)

    def verdicts() -> list[str | None]:
        with door._request():
            return gate.check_read(door._principal(), comments, door=door)

    with gate.credential(lambda name, id: name == kind):
        assert verdicts() == [None, None]
    with gate.credential(lambda name, id: (name, id) == (kind, record.id)):
        assert gate.readable(door._principal(), record, door=door)
        assert verdicts() == [None, None]
    with gate.credential(lambda name, id: name == kind and id != record.id):
        assert verdicts() == [gate.HIDDEN, gate.HIDDEN]
    with tick_context(TickContext(disabled_kinds=((kind, "not on this surface"),))):
        assert verdicts() == [f"{kind} (not available on this surface)"] * 2


COMMENT_VIEWS = [None, "full", "summary", "keywords", "fisheye"]


def _assert_comment_projection(
    door: ContentHandler, record: Any, comments: list[Any], view: str | None
) -> None:
    """Only fisheye expands the log. Each allowed comment is also a focus."""
    body = door.get(id=record.id, view=view).body
    assert record.handle in body
    for comment in comments:
        if view in (None, "fisheye"):
            assert comment.handle in body and comment.text in body, body
        else:
            assert comment.handle not in body and comment.text not in body, body
        direct = door.get(id=comment.handle, view=view).body
        assert comment.handle in direct, direct
        assert comment.text in door.get(id=comment.handle, view="full").body


@pytest.mark.parametrize("view", COMMENT_VIEWS)
@pytest.mark.parametrize("kind", ["gripe", "todo"])
def test_a_credential_naming_a_record_sees_its_comments(
    core: SimpleNamespace, kind: str, view: str | None
) -> None:
    record, comments = _commented(core, kind)
    with gate.credential(lambda name, id: (name, id) == (kind, record.id)):
        _assert_comment_projection(core.handlers[kind], record, comments, view)


@pytest.mark.parametrize("view", COMMENT_VIEWS)
def test_a_kind_off_the_surface_shows_neither_record_nor_comments(
    core: SimpleNamespace, view: str | None
) -> None:
    record, comments = _commented(core, "gripe")
    with tick_context(TickContext(disabled_kinds=(("gripe", "not on this surface"),))):
        with pytest.raises(NotFound):
            core.handlers["gripe"].get(id=record.id, view=view)
        for comment in comments:
            with pytest.raises(NotFound):
                core.handlers["gripe"].get(id=comment.handle, view=view)


@pytest.mark.parametrize("view", COMMENT_VIEWS)
def test_the_owner_of_a_private_record_reads_every_comment_under_it(
    core: SimpleNamespace, view: str | None
) -> None:
    """The thing is the root (core/0026): its owner reads what hangs under
    it, whoever wrote the comment."""
    door, book, comments = _ledger(core)
    _assert_comment_projection(door, book, comments, view)
    with door._request():
        assert gate.check_read(door._principal(), comments, door=door) == [None] * 2


def test_a_comment_under_another_kind_is_judged_by_that_record(
    core: SimpleNamespace,
) -> None:
    """A gripe comment hung under a memory is that memory's row (core/0026's
    thing): a credential admitting the memory reads it, reached or named; one
    admitting gripes, or one gripe, does not."""
    door = core.handlers["gripe"]
    issue = core.content.put("gripe", title="A gripe", text="gripe body")
    note = core.content.put("memory", title="A note", text="note body")
    stray = core.content.put("gripe_comment", text=HIDDEN, under=note.id)
    for judge, seen in (
        (lambda name, id: name == "gripe", gate.HIDDEN),
        (lambda name, id: (name, id) == ("gripe", issue.id), gate.HIDDEN),
        (lambda name, id: (name, id) == ("memory", note.id), None),
    ):
        with gate.credential(judge), door._request():
            for asked in (False, True):
                verdict = gate.check_read(
                    door._principal(), [stray], door=door, asked=asked
                )
                assert verdict == [seen], (seen, asked)


def test_a_door_names_no_comment_of_another_kind(core: SimpleNamespace) -> None:
    """Door typing is a host rule the 0026 SQL does not model; it is
    narrower than the SQL and stays: the todo door does not name a gripe's
    comment, even for a caller who may read that gripe."""
    _, comments = _commented(core, "gripe")
    door = core.handlers["todo"]
    with door._request():
        assert (
            gate.check_read(door._principal(), comments, door=door, asked=True)
            == [gate.HIDDEN] * 2
        )
    with pytest.raises(NotFound):
        door.get(id=comments[1].handle)


@pytest.mark.parametrize("root_kind", ["memory", "todo"])
@pytest.mark.parametrize("named", ["handle", "id"])
def test_a_gripe_capability_cannot_name_a_comment_under_another_kind(
    core: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    root_kind: str,
    named: str,
) -> None:
    """The typed get of a misplaced comment is judged by its root, not by the
    gripe door the capability opens."""
    root = core.content.put(root_kind, title="Root", text="root body")
    stray = core.content.put("gripe_comment", text=HIDDEN, under=root.id)
    _capability(core, monkeypatch, "read:gripe")
    body, failed = _tool("get", {"kind": "gripe", "id": getattr(stray, named)})
    assert failed and HIDDEN not in body, body


def test_a_comment_with_no_root_is_no_one_s_to_read(core: SimpleNamespace) -> None:
    """A rootless comment is its own thing, of no served kind (core/0026)."""
    door = core.handlers["gripe"]
    orphan = core.content.put("gripe_comment", text=HIDDEN)
    with door._request():
        for asked in (False, True):
            verdict = gate.check_read(
                door._principal(), [orphan], door=door, asked=asked
            )
            assert verdict == [gate.HIDDEN], asked
        assert door.record_type(orphan.id) is None
    with pytest.raises(NotFound):
        door.get(id=orphan.handle)


def test_a_rootless_comment_of_an_unselected_kind_probes_as_an_absent_id(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a copied database serving only memory, a rootless gripe_comment's
    thing is itself, of no selected kind (core/0026): a bare-id probe of it
    answers exactly as one of an id that does not exist."""
    orphan = core.content.put("gripe_comment", text=HIDDEN)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    door = core.handlers["memory"]
    assert door.record_type(orphan.id) is None
    absent, absent_failed = _call(core, "get", {"id": orphan.id + 10_000})
    body, failed = _call(core, "get", {"id": orphan.id})
    assert (body, failed) == (absent, absent_failed), body
    assert failed and "gripe_comment" not in body and HIDDEN not in body, body


def test_a_reached_comment_of_an_unselected_kind_is_judged_by_its_root(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a copied database serving only memory, a gripe_comment reached under
    an admitted memory is that memory's row (core/0026) and is shown; one
    under a gripe, a kind not selected here, is not."""
    note = core.content.put("memory", title="A note", text="note body")
    issue = core.content.put("gripe", title="A gripe", text="gripe body")
    under_note = core.content.put("gripe_comment", text="x", under=note.id)
    under_issue = core.content.put("gripe_comment", text="y", under=issue.id)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    door = core.handlers["memory"]
    rows = [under_note, under_issue]
    with door._request():
        assert gate.check_read(door._principal(), rows, door=door) == [
            None,
            gate.HIDDEN,
        ]
    with gate.credential(lambda name, id: (name, id) == ("memory", note.id)):
        with door._request():
            assert gate.check_read(door._principal(), rows, door=door) == [
                None,
                gate.HIDDEN,
            ]
    with gate.credential(lambda name, id: name == "gripe"), door._request():
        assert gate.check_read(door._principal(), rows, door=door) == [gate.HIDDEN] * 2


#: A throwaway built-in kind declaring remark_comment; two of them clash.
_REMARK = '''"""A throwaway kind whose comment type another kind also declares."""

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class RemarkHandler(ContentHandler):
    """A kind the registry refuses for its shared comment type."""

    type = "{kind}"
    code = "{code}"
    comment_type = "remark_comment"
    spec = KindSpec(kind=type, title="Remark", description="A throwaway kind.")
'''


def test_a_comment_type_of_kinds_the_registry_refused_is_still_judged_by_its_root(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two built-in kinds declaring remark_comment are both left out, and the
    type stays a comment: on a copied database serving only memory, a
    rootless one probes as an absent id, and one reached under an admitted
    memory is that memory's row (core/0026)."""
    register_type(core.db, type="remark_comment", code="rmc")
    note = core.content.put("memory", title="A note", text="note body")
    orphan = core.content.put("remark_comment", text=HIDDEN)
    reached = core.content.put("remark_comment", text="x", under=note.id)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    modules = {
        "remark": _REMARK.format(kind="remark", code="zr"),
        "remark_again": _REMARK.format(kind="remark_again", code="zs"),
    }
    with modules_on_path(kinds_package, tmp_path / "kinds", modules):
        refused = {f"{registry.PACKAGE}.{name}" for name in modules}
        assert refused <= set(registry.broken()), dict(registry.broken())
        door = core.handlers["memory"]
        assert door.record_type(orphan.id) is None
        absent = _call(core, "get", {"id": orphan.id + 10_000})
        probed = _call(core, "get", {"id": orphan.id})
        assert probed == absent and probed[1], probed
        assert "remark_comment" not in probed[0] and HIDDEN not in probed[0]
        with door._request():
            assert gate.check_read(door._principal(), [reached], door=door) == [None]
            assert gate.check_read(door._principal(), [orphan], door=door) == [
                gate.HIDDEN
            ]
        assert "remark_comment" in registry.comment_types()


def test_an_owned_kind_s_comment_under_someone_else_s_record_cannot_be_named(
    core: SimpleNamespace,
) -> None:
    door, _, _ = _ledger(core)
    theirs = core.content.put(
        LedgerHandler.type, title="Theirs", text="theirs", owner="someone-else"
    )
    for owner in ("reader", None):
        planted = core.content.put(
            f"{LedgerHandler.type}_comment", text=HIDDEN, under=theirs.id, owner=owner
        )
        with pytest.raises(NotFound):
            door.get(id=planted.handle)
        assert door.record_type(planted.id) is None


@pytest.mark.parametrize("view", COMMENT_VIEWS)
def test_an_ownerless_owned_record_shows_no_comments(
    core: SimpleNamespace, view: str | None
) -> None:
    """An owner_private root with no owner fails closed on the comment path
    (core/0026); the root itself keeps today's shared reading."""
    door, _, _ = _ledger(core)
    shared = core.content.put(LedgerHandler.type, title="Shared", text="shared body")
    note = core.content.put(
        f"{LedgerHandler.type}_comment", text=HIDDEN, under=shared.id, owner="reader"
    )
    with gate.credential(lambda name, id: (name, id) == (door.type, shared.id)):
        body = door.get(id=shared.id, view=view).body
        with pytest.raises(NotFound):
            door.get(id=note.handle, view=view)
        with door._request():
            assert not gate.readable(door._principal(), note, door=door)
    assert HIDDEN not in body, body


def test_a_reader_slice_grant_reads_its_gripe_s_comments_and_no_others(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis import slice_tokens

    mine, _ = _commented(core, "gripe")
    other = core.content.put("gripe", title="Other", text="other body")
    foreign = core.content.put("gripe_comment", text="zebra-foreign", under=other.id)
    stamp = {
        slice_tokens.SCOPE_SLICE_ID: "td1j9",
        slice_tokens.SCOPE_GRANT_SCOPE: "reader",
        slice_tokens.SCOPE_GRANT_REFS: (mine.handle,),
    }
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(tools_core, "_asgi_scope", lambda ctx: stamp)
    body, failed = _tool("get", {"kind": "gripe", "id": mine.handle})
    assert not failed and "first remark" in body and HIDDEN in body, body
    for named in (foreign.handle, foreign.id):
        body, failed = _tool("get", {"kind": "gripe", "id": named})
        assert failed and "zebra-foreign" not in body, (named, body)


def test_a_comment_named_by_id_needs_a_credential_for_its_kind(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Judging a reached comment by its root opens no named read: the
    transport still judges a get of the comment's own handle."""
    _, comments = _commented(core, "gripe")
    _capability(core, monkeypatch, "read:memory")
    for payload in (
        {"kind": "gripe", "id": comments[1].handle},
        {"id": comments[1].handle},
    ):
        body, failed = _tool("get", payload)
        assert failed and HIDDEN not in body, (payload, body)


# ── slice grants: triage reads; no slice write on this layout (gr8889733 c) ──


def _slice_bearer(
    core: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    own: Any,
    scope: str | None,
    *refs: str,
) -> None:
    """Stamp the request as a slice grant minted for this todo: plain (its
    role's write set), or scoped (reader, triage) to these refs."""
    from precis import slice_tokens

    stamp: dict[str, Any] = {slice_tokens.SCOPE_SLICE_ID: f"{own.handle}j9"}
    if scope is not None:
        stamp[slice_tokens.SCOPE_GRANT_SCOPE] = scope
        stamp[slice_tokens.SCOPE_GRANT_REFS] = refs
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(tools_core, "_asgi_scope", lambda ctx: stamp)


def test_a_triage_slice_grant_reads_any_gripe_and_names_only_what_it_may_read(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Triage opens the gripe kind and keeps todo bound to the grant's refs:
    a gripe's neighbourhood names its gripes and the grant's own todo; any
    other todo and a memory keep their edge and lose their name."""
    own = core.content.put("todo", title="Own task", text="own work")
    issue = core.content.put("gripe", title="Claimed", text="bug")
    near = core.content.put("gripe", title="Neighbour gripe", text="shared bug")
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    note = core.content.put("memory", title=f"Note {HIDDEN}", text=f"{HIDDEN} note")
    for other in (own, near, task, note):
        core.content.link(issue.id, "related-to", other.id)
    _slice_bearer(core, monkeypatch, own, "triage", own.handle)
    body, failed = _tool("get", {"kind": "gripe", "id": issue.handle})
    assert not failed and "Own task" in body and "Neighbour gripe" in body, body
    assert gate.HIDDEN in body and HIDDEN not in body, body
    assert task.handle not in body and note.handle not in body, body
    found, failed = _tool("search", {"kind": "gripe", "mode": "words"})
    assert not failed and "Claimed" in found and "Neighbour gripe" in found, found
    refused: list[tuple[str, dict[str, Any]]] = [
        ("get", {"kind": "todo", "id": task.handle}),
        ("get", {"kind": "memory", "id": note.handle}),
        ("search", {"kind": "todo", "mode": "words"}),
    ]
    for verb, payload in refused:
        body, failed = _tool(verb, payload)
        assert failed and HIDDEN not in body, (verb, payload, body)


@pytest.mark.parametrize("scope", [None, "triage"], ids=["plain", "triage"])
def test_a_slice_grant_writes_nothing_on_the_copied_layout(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, scope: str | None
) -> None:
    """Slice write grants are not on this layout yet. A plain grant and a
    triage grant are each refused what every role writes on the legacy
    layout (a comment on its own todo, a new gripe) and triage's own set (a
    comment and the claim on its gripe, the fixes link), and nothing is
    stored; a read is still served."""
    own = core.content.put("todo", title="Own task", text="own work")
    issue = core.content.put("gripe", title="Claimed", text="bug", tags=["STATUS:open"])
    _slice_bearer(core, monkeypatch, own, scope, own.handle, issue.handle)
    fixes = {"kind": "todo", "id": own.handle, "target": issue.handle, "rel": "fixes"}
    writes: list[tuple[str, dict[str, Any]]] = [
        ("put", {"kind": "todo", "id": own.handle, "text": "progress"}),
        ("put", {"kind": "gripe", "text": "a new gripe"}),
        ("put", {"kind": "gripe", "id": issue.handle, "text": "seen here too"}),
        ("tag", {"kind": "gripe", "id": issue.handle, "add": ["claimed-by:me"]}),
        ("link", fixes),
    ]
    for verb, payload in writes:
        body, failed = _tool(verb, payload)
        assert failed and "slice write grants: not on the new" in body, (verb, body)
    assert _records(core, "todo_comment") == [] == _records(core, "gripe_comment")
    assert [(row.id, row.tags) for row in _records(core, "gripe")] == [
        (issue.id, ["STATUS:open"])
    ]
    assert not core.content.links(own.id)
    body, failed = _tool("get", {"kind": "gripe", "id": issue.handle})
    assert not failed and "bug" in body, body
