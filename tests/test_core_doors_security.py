"""Security review of the core doors (sec-core-doors, 9 Dec 2026).

Each test proves one hole of the Content-backed memory/gripe/todo doors on a
copied database: the call is one the legacy path refused (or masked), and the
core path admits. The finding id in each name is the report's
(``reports/SEC-CORE-DOORS-2026-12-09.md`` in the coordinator tree). Every test
here FAILS on origin/main at the time of the review; a fix turns it green.

Fixture: the core DB pattern of ``tests/test_gripe_validate_core.py``: the
kinds are registered in ``core.type``, the pool lends the fixture connection,
and the old content tables are renamed away inside the test's transaction, so
a hole cannot be "proven" through the frozen tables.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis import user_context
from precis.config import PrecisConfig
from precis.content import gate
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.errors import Gone
from precis.oauth.store import OAuthIdentity
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.tools import core as tools_core
from precis.utils.inproc_context import TickContext, tick_context
from tests._issue_fixture import IssueFixture
from tests._issue_fixture import issue_registry as issue_registry

pytestmark = pytest.mark.db

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")

#: Text that only the hidden record carries; a body containing it leaked.
HIDDEN = "zebra-pancake-hidden"

#: A token shape the verb-boundary secret scan refuses (github token), built
#: at run time so no scanner of this repository flags the test source.
FAKE_SECRET = "gh" + "p_" + "Q7" * 18


@pytest.fixture
def core(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """A copied database serving memory, gripe and todo through Content.

    Kinds the copy holds but no core handler serves (``anki`` owned by
    another account, ``conv``) are registered too: the copy put them in
    ``core.record``, and the runtime answers "not on the new layout yet" for
    their own doors.
    """
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
        ("anki", "ak"),
        ("conv", "co"),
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
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    handlers = {
        "memory": MemoryHandler(pool, actor=ACTOR),
        "gripe": IssueFixture(pool, actor=ACTOR),
        "todo": TodoHandler(pool, actor=ACTOR),
    }
    hub = Hub(copied_database=True, handlers=handlers)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Content(content_db, actor=ACTOR)
    yield SimpleNamespace(runtime=runtime, content=content, db=content_db)


def _call(core: SimpleNamespace, verb: str, args: dict[str, Any]) -> tuple[str, bool]:
    with revision_context(actor=ACTOR):
        result = core.runtime.dispatch_with_status(verb, args)
    assert isinstance(result, tuple)
    return result


def _hidden_anki(core: SimpleNamespace) -> int:
    """Another account's flashcard: per-user data no core door serves."""
    row = core.content.put(
        "anki",
        title=f"Card {HIDDEN}",
        text=f"Front: {HIDDEN} diagnosis. Back: private answer.",
        owner="someone-else",
    )
    return int(row.id)


def _oauth(scopes: tuple[str, ...]) -> OAuthIdentity:
    return OAuthIdentity(
        user_id=2,
        grant_id=1,
        access_token_id=1,
        client_id="phone-app",
        scopes=scopes,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


# ── F1 (CRITICAL): a private-kind id smuggles a narrow credential into core ──


@pytest.mark.parametrize("kind", ["memory", "gripe", "todo"])
@pytest.mark.parametrize("view", [None, "fisheye"])
@pytest.mark.parametrize(
    "credential",
    ["oauth-learning-only", "personal-token"],
)
def test_F1_narrow_credential_cannot_read_core_records_via_a_private_id_in_a_list(
    core: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    view: str | None,
    credential: str,
) -> None:
    """A learning-only OAuth connection (phone, voice) or a personal token
    may reach the private kinds only. ``private_kind_of`` classifies the call
    by any ``learning:`` entry of an id list, so the personal gate admits it;
    on the legacy layout ``dispatch_private`` then refused the mixed shape.
    On core, ``_dispatch_with_status`` routes core kinds before it ever asks
    the private classifier, and ``ContentHandler.get`` reports the absent
    ``learning:`` handle inline and reads the rest of the list."""
    secret = core.content.put(kind, title=f"Private {kind}", text=f"{HIDDEN} {kind}")
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(user_context, "_require_account", lambda store: (2, "bb"))
    payload: dict[str, Any] = {"kind": kind, "id": ["learning:none", secret.id]}
    if view is not None:
        payload["view"] = view
    scope = (
        user_context.user_scope(2, oauth=_oauth(("learning",)))
        if credential == "oauth-learning-only"
        else user_context.user_scope(2, 7)
    )
    with scope:
        # The request boundary and the dispatch backstop share this judge.
        assert tools_core._personal_call_allowed("get", payload)
        result = tools_core._dispatch_as_user("get", payload)
    body = result if isinstance(result, str) else result.content[0].text
    assert HIDDEN not in body, body


@pytest.mark.parametrize("kind", ["memory", "gripe", "todo"])
@pytest.mark.parametrize("view", [None, "fisheye"])
@pytest.mark.parametrize("credential", ["oauth-learning-only", "personal-token"])
def test_F1_route_refuses_a_private_id_in_a_list_under_a_bound_request_credential(
    core: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    view: str | None,
    credential: str,
) -> None:
    """gr8889733 (a): the test above binds no request credential, so when
    ``gate.route`` stops working the door's own fail-closed "permissions
    were not bound" refusal still answers and it stays green. Here the
    credential is bound as the server's request guard binds it: the personal
    gate admitted the call, so a door would read the id the call names. Only
    the route refuses: the call is the private dispatcher's, which rejects
    the mixed shape and reads nothing."""
    secret = core.content.put(kind, title=f"Private {kind}", text=f"{HIDDEN} {kind}")
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(user_context, "_require_account", lambda store: (2, "bb"))
    payload: dict[str, Any] = {"kind": kind, "id": ["learning:none", secret.id]}
    if view is not None:
        payload["view"] = view
    scope = (
        user_context.user_scope(2, oauth=_oauth(("learning",)))
        if credential == "oauth-learning-only"
        else user_context.user_scope(2, 7)
    )
    with scope, tools_core.request_credential(None):
        assert callable(gate._CREDENTIAL.get())
        assert tools_core._personal_call_allowed("get", payload)
        result = tools_core._dispatch_as_user("get", payload)
    assert not isinstance(result, str) and result.isError, result
    body = result.content[0].text
    assert "private learning id" in body and "not bound" not in body, body
    assert HIDDEN not in body, body


# ── F2 (HIGH): neighbourhood reads ignore the kind gate and record owners ────


def test_F2_link_target_of_an_unserved_kind_refuses_without_echoing_it(
    core: SimpleNamespace,
) -> None:
    """``anki`` answers "not on the new layout yet" on its own door, yet
    ``memory/link`` takes any core record id as target (``_relations._record``
    checks no kind and Content reads with ``groups=None``, i.e. every owner)
    and echoes the target's title in its receipt."""
    card = _hidden_anki(core)
    note = core.content.put("memory", title="Mine", text="my note")
    direct, failed = _call(core, "get", {"id": card})
    assert failed and HIDDEN not in direct
    body, failed = _call(
        core,
        "link",
        {"kind": "memory", "id": note.id, "target": card, "relation": "related-to"},
    )
    assert HIDDEN not in body, body
    assert failed, body
    assert not core.content.links(note.id)


def test_F2_put_link_to_an_unserved_kind_writes_no_edge(
    core: SimpleNamespace,
) -> None:
    """``put(link=N)`` reads the target at full view with no kind check and
    writes the edge, which every later fisheye then renders."""
    card = _hidden_anki(core)
    body, failed = _call(
        core, "put", {"kind": "memory", "text": "pointer", "link": card}
    )
    assert failed, body
    rows = core.content.find(types="memory", limit=10)
    assert all(not core.content.links(row.id) for row in rows)


@pytest.mark.parametrize("view", ["fisheye", "links"])
def test_F2_neighbourhood_views_do_not_render_unserved_or_foreign_records(
    core: SimpleNamespace, view: str
) -> None:
    """The copy carried edges from memories, gripes and todos to anki, conv
    and message records (prod, 9 Dec: 21 anki, 33 conv, 565 message, 94
    conv_message targets). The core fisheye renders step-1 neighbours with
    ``render_summary`` and ``view=links`` names the far end's title, with no
    kind gate, no owner check and no surface mask."""
    card = _hidden_anki(core)
    talk = core.content.put("conv", title=f"Chat {HIDDEN}", text=f"{HIDDEN} said")
    note = core.content.put("memory", title="Hub", text="hub note")
    core.content.link(note.id, "related-to", card)
    core.content.link(note.id, "related-to", talk.id)
    body, failed = _call(core, "get", {"kind": "memory", "id": note.id, "view": view})
    assert not failed, body
    assert HIDDEN not in body, body


def test_F2_surface_disabled_kind_is_masked_in_a_core_fisheye(
    core: SimpleNamespace,
) -> None:
    """A scoped surface (the Slack bridge) disables kinds per turn; legacy
    rings print ``masked_ref_placeholder`` for them. The direct door honours
    the tick's disabled kinds, the core fisheye does not."""
    task = core.content.put("todo", title=f"Task {HIDDEN}", text=f"{HIDDEN} task")
    note = core.content.put("memory", title="Hub", text="hub note")
    core.content.link(note.id, "related-to", task.id)
    with tick_context(TickContext(disabled_kinds=(("todo", "not on this surface"),))):
        direct, failed = _call(core, "get", {"kind": "todo", "id": task.id})
        assert failed and HIDDEN not in direct
        body, failed = _call(
            core, "get", {"kind": "memory", "id": note.id, "view": "fisheye"}
        )
    assert not failed, body
    assert HIDDEN not in body, body


# ── F3 (HIGH): the read-only gripe carve-out opens the full core put ─────────


def test_F3_read_only_run_gripe_put_cannot_link_or_tag(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``write:none`` runs (``PRECIS_MCP_DENY_VERBS`` naming put) may still
    file a gripe (``_ro_gripe_create``). Legacy routed that put through
    ``file_gripe_readonly``: text only, 4000 chars, a stamped ``agent:<run>``
    tag, three per hour, no caller tags, links or metadata. On core the
    carve-out reaches ``IssueFixture.put`` whole: caller tags (a closed
    status), and ``link`` writes an edge onto any record, here a ``fixes``
    edge onto a todo."""
    monkeypatch.setenv("PRECIS_MCP_DENY_VERBS", "put,edit,delete,tag,link")
    task = core.content.put("todo", title="Real task", text="work")
    body, failed = _call(
        core,
        "put",
        {
            "kind": "gripe",
            "text": "looks harmless",
            "tags": ["STATUS:done", "project:ops"],
            "link": task.id,
            "rel": "fixes",
        },
    )
    incoming = core.content.links(task.id, incoming=True)
    assert not incoming, (body, incoming)
    gripes = core.content.find(types="gripe", limit=10)
    assert all("STATUS:done" not in row.tags for row in gripes), body


# ── F4 (MEDIUM): core argument names the verb-boundary secret scan misses ────


@pytest.mark.parametrize(
    "args",
    [
        {"text": "plain", "data": {"hook": FAKE_SECRET}},
        {"text": "plain", "hook": FAKE_SECRET},
    ],
    ids=["data", "hook"],
)
def test_F4_memory_put_refuses_a_secret_in_core_only_arguments(
    core: SimpleNamespace, args: dict[str, Any]
) -> None:
    """``_refuse_agent_secrets`` scans ``_SECRET_GATED_ARGS`` and ``meta``;
    core put accepts ``data`` as meta's twin and the memory data keys
    (``hook``, ``type``, ``expires``, ``order``) as top-level fields, and core
    handlers do not ``mask_secrets`` the way the legacy handlers did."""
    body, failed = _call(core, "put", {"kind": "memory", **args})
    assert failed, body
    stored = core.content.find(types="memory", limit=10, view="full")
    assert all(FAKE_SECRET not in str(row.data) for row in stored)


@pytest.mark.parametrize("address", ["explicit", "code", "bare", "handle", "tool"])
def test_F4_edit_refuses_a_secret_in_the_replacement_passage(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """Core edit splices ``old``/``new``; ``new`` is not a scanned argument
    name (``find-replace`` carries the passage in ``text``, which is)."""
    note = core.content.put("memory", title="Note", text="token: PLACEHOLDER")
    args: dict[str, Any] = {"old": "PLACEHOLDER", "new": FAKE_SECRET, "id": note.id}
    if address in ("explicit", "code"):
        args["kind"] = "memory" if address == "explicit" else "me"
    if address in ("handle", "tool"):
        args["id"] = f"me{note.id}"
    if address == "tool":
        from precis.tools import core as tools_core

        monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
        with revision_context(actor=ACTOR):
            output = tools_core._dispatch_as_user("edit", args)
        body = str(output)
        failed = not isinstance(output, str) and output.isError
    else:
        body, failed = _call(core, "edit", args)
    current = core.content.get(note.id)[0]
    assert failed and FAKE_SECRET not in body
    assert current.text == "token: PLACEHOLDER"


# ── F5 (MEDIUM): core tag door skips the workflow guards of system tags ──────


def test_F5_gripe_close_needs_a_resolved_comment_on_core(
    core: SimpleNamespace,
) -> None:
    """Legacy ``IssueFixture._require_resolved_comment`` refused a terminal
    or verify STATUS unless the newest comment starts ``resolved:``; the core
    tag door applies any STATUS value."""
    gripe = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": gripe.id, "add": ["STATUS:done"]}
    )
    assert "STATUS:done" not in core.content.get(gripe.id)[0].tags, body


def test_F5_worker_cannot_take_over_a_live_claim_on_core(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``todo.guards.check_claim_takeover`` (already able to read core) makes
    a claim a compare-and-set for worker sources. The core tag door never
    calls it: a second live claim lands beside the holder's (the pre-lease
    double claim the guard exists to stop)."""
    monkeypatch.setenv("PRECIS_SOURCE", "fleet-builder")
    task = core.content.put("todo", title="Leaf", text="work", tags=["STATUS:open"])
    core.content.tag(
        task.id,
        add=["claimed-by:alice"],
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    body, failed = _call(
        core, "tag", {"kind": "todo", "id": task.id, "add": ["claimed-by:mallory"]}
    )
    tags = core.content.get(task.id)[0].tags
    assert "claimed-by:alice" in tags and "claimed-by:mallory" not in tags, body


def test_F5_worker_cannot_lift_halt_on_core(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``todo.guards.check_halt_remove``: workers may add ``halt`` but only
    the owner lifts it. The core tag door removes it for anyone."""
    monkeypatch.setenv("PRECIS_SOURCE", "fleet-builder")
    task = core.content.put("todo", title="Halted", text="work", tags=["halt"])
    body, failed = _call(
        core, "tag", {"kind": "todo", "id": task.id, "remove": ["halt"]}
    )
    assert "halt" in core.content.get(task.id)[0].tags, body


# ── gr8888541: the edges door names destinations the caller may not read ─────


def test_gr8888541_edges_mask_a_destination_the_caller_may_not_read(
    core: SimpleNamespace,
) -> None:
    """``ContentHandler.edges`` (the memory index's parent walk) returned
    ``content.links`` as stored: a link to another account's flashcard came
    back with the card's id and title. A hidden destination keeps its edge
    and loses its id, name, title and note, as the fisheye masks it; a
    readable one is untouched, in either direction."""
    card = _hidden_anki(core)
    task = core.content.put("todo", title="Task readable", text="work")
    note = core.content.put("memory", title="Hub", text="hub note")
    # related-to is symmetrical: each edge answers in both directions.
    core.content.link(note.id, "related-to", card, note={"why": HIDDEN})
    core.content.link(note.id, "related-to", task.id)
    handler = core.runtime.hub.sibling("memory")
    with revision_context(actor=ACTOR):
        outgoing = handler.edges(note.id)
        incoming = handler.edges(note.id, incoming=True)
    assert HIDDEN not in repr([*outgoing, *incoming])
    for edges in (outgoing, incoming):
        shown = {(edge.dst, edge.dst_name, edge.title, edge.note) for edge in edges}
        assert shown == {
            (task.id, None, "Task readable", None),
            (None, None, gate.HIDDEN, None),
        }, edges


def test_gr8888541_edges_judge_every_destination_in_one_read(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The destinations are judged from one links read and one keywords-level
    get of all of them, for 1 destination and for 60: no body is loaded to
    judge a destination and no statement is issued per link."""
    lone = core.content.put("memory", title="Lone", text="one link")
    solo = core.content.put("memory", title="Solo", text="its one neighbour")
    core.content.link(lone.id, "related-to", solo.id)
    hub = core.content.put("memory", title="Hub", text="hub note")
    leaves = []
    for index in range(60):
        leaf = core.content.put("memory", title=f"Leaf {index}", text="leaf")
        core.content.link(hub.id, "related-to", leaf.id)
        leaves.append(leaf.id)
    calls: list[tuple[str, Any, dict[str, Any]]] = []
    real_get, real_links = Content.get, Content.links

    def get(self: Content, ids: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(("get", ids, kwargs))
        return real_get(self, ids, *args, **kwargs)

    def links(self: Content, ids: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(("links", ids, kwargs))
        return real_links(self, ids, *args, **kwargs)

    monkeypatch.setattr(Content, "get", get)
    monkeypatch.setattr(Content, "links", links)
    handler = core.runtime.hub.sibling("memory")
    for source, expected in ((lone.id, [solo.id]), (hub.id, leaves)):
        calls.clear()
        with revision_context(actor=ACTOR):
            edges = handler.edges(source)
        assert sorted(edge.dst for edge in edges if edge.dst) == sorted(expected)
        assert [name for name, _, _ in calls].count("links") == 1
        judged = [
            kwargs
            for name, ids, kwargs in calls
            if name == "get" and isinstance(ids, list) and set(ids) & set(expected)
        ]
        assert len(judged) == 1, calls
        assert judged[0].get("view") == "keywords", judged


def test_gr8888541_incoming_edges_mask_a_hidden_source(
    core: SimpleNamespace,
) -> None:
    """With incoming=True the far end is the record that links here: a
    hidden one is masked, not named."""
    card = _hidden_anki(core)
    note = core.content.put("memory", title="Hub", text="hub note")
    core.content.link(card, "fixes", note.id, note={"why": HIDDEN})
    handler = core.runtime.hub.sibling("memory")
    with revision_context(actor=ACTOR):
        incoming = handler.edges(note.id, incoming=True)
    assert HIDDEN not in repr(incoming)
    assert [(edge.dst, edge.dst_name, edge.title, edge.note) for edge in incoming] == [
        (None, None, gate.HIDDEN, None)
    ]


def test_gr8888541_a_per_id_credential_hides_exactly_its_destination(
    core: SimpleNamespace,
) -> None:
    """The request's credential judges each destination by id: the one it
    refuses is masked, its siblings of the same kind stay named."""
    note = core.content.put("memory", title="Hub", text="hub note")
    names = {}
    for index in range(3):
        leaf = core.content.put("memory", title=f"Leaf {index}", text="leaf")
        core.content.link(note.id, "fixes", leaf.id)
        names[leaf.id] = leaf.title
    refused = sorted(names)[1]

    def judge(kind: str, id: int) -> bool:
        return id != refused

    handler = core.runtime.hub.sibling("memory")
    with revision_context(actor=ACTOR), gate.credential(judge):
        edges = handler.edges(note.id)
    shown = {(edge.dst, edge.title) for edge in edges}
    assert shown == {
        *((ident, title) for ident, title in names.items() if ident != refused),
        (None, gate.HIDDEN),
    }, edges


def _three_doors(
    core: SimpleNamespace, hub: int, credential: Any = None
) -> tuple[list[Any], str]:
    """The hub's edges() and its fisheye text under one credential."""
    handler = core.runtime.hub.sibling("memory")

    def scope() -> Any:
        return nullcontext() if credential is None else gate.credential(credential)

    with revision_context(actor=ACTOR), scope():
        edges = handler.edges(hub)
    with scope():
        body, failed = _call(
            core, "get", {"kind": "memory", "id": hub, "view": "fisheye"}
        )
    assert not failed, body
    return edges, body


def _plain_get(core: SimpleNamespace, ident: int) -> Any:
    handler = core.runtime.hub.sibling("memory")
    with revision_context(actor=ACTOR):
        return handler.get(id=ident, mark=None)


def test_gr8888541_a_retired_destination_is_omitted_as_the_fisheye_omits_it(
    core: SimpleNamespace,
) -> None:
    """A retired destination with no live successor: edges() drops the edge,
    the fisheye renders nothing of it, and its plain get is Gone."""
    note = core.content.put("memory", title="Hub", text="hub note")
    gone = core.content.put("memory", title=f"Gone {HIDDEN}", text="old")
    kept = core.content.put("memory", title="Kept", text="live")
    core.content.link(note.id, "fixes", gone.id)
    core.content.link(note.id, "fixes", kept.id)
    core.content.retire(gone.id)
    edges, body = _three_doors(core, note.id)
    assert [(edge.dst, edge.title) for edge in edges] == [(kept.id, "Kept")], edges
    assert HIDDEN not in body and gate.HIDDEN not in body, body
    assert "Kept" in body, body
    with pytest.raises(Gone):
        _plain_get(core, gone.id)


def test_gr8888541_an_unreturned_destination_stays_masked(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live destination the batched read did not return cannot be judged:
    it keeps its edge, masked, fail closed."""
    note = core.content.put("memory", title="Hub", text="hub note")
    lost = core.content.put("memory", title=f"Lost {HIDDEN}", text="old")
    kept = core.content.put("memory", title="Kept", text="live")
    core.content.link(note.id, "fixes", lost.id)
    core.content.link(note.id, "fixes", kept.id)
    real_get = Content.get

    def get(self: Content, ids: Any, *args: Any, **kwargs: Any) -> Any:
        rows = real_get(self, ids, *args, **kwargs)
        if isinstance(ids, list) and kwargs.get("view") == "keywords":
            return [row for row in rows if row.id != lost.id]
        return rows

    monkeypatch.setattr(Content, "get", get)
    handler = core.runtime.hub.sibling("memory")
    with revision_context(actor=ACTOR):
        edges = handler.edges(note.id)
    assert HIDDEN not in repr(edges)
    assert {(edge.dst, edge.title) for edge in edges} == {
        (kept.id, "Kept"),
        (None, gate.HIDDEN),
    }, edges


@pytest.mark.parametrize("successor", ["readable", "hidden", "retired"])
def test_gr8888541_replaced_destinations_agree_across_edges_fisheye_and_get(
    core: SimpleNamespace, successor: str
) -> None:
    """A link to a replaced record answers as its successor in every door:
    a readable successor is named by edges(), the fisheye and plain get; one
    the credential refuses is masked in edges() and the fisheye; a retired
    one is omitted by both, and plain get of the original is Gone."""
    note = core.content.put("memory", title="Hub", text="hub note")
    old = core.content.put("memory", title=f"Old {HIDDEN}", text="old")
    new_title = "Successor" if successor == "readable" else f"Successor {HIDDEN}"
    new = core.content.put("memory", title=new_title, text="new")
    core.content.link(note.id, "fixes", old.id)
    core.content.retire(old.id, replaced_by=new.id)
    if successor == "retired":
        core.content.retire(new.id)

    def judge(kind: str, id: int) -> bool:
        return id != new.id

    edges, body = _three_doors(core, note.id, judge if successor == "hidden" else None)
    shown = [(edge.dst, edge.title) for edge in edges]
    assert HIDDEN not in repr(edges) and HIDDEN not in body, (edges, body)
    if successor == "readable":
        assert shown == [(new.id, "Successor")], edges
        assert "Successor" in body, body
        assert _plain_get(core, old.id) is not None
        assert "Successor" in repr(_plain_get(core, old.id))
    elif successor == "hidden":
        assert shown == [(None, gate.HIDDEN)], edges
        assert gate.HIDDEN in body, body
    else:
        assert shown == [], edges
        assert gate.HIDDEN not in body, body
        with pytest.raises(Gone):
            _plain_get(core, old.id)


# ── gr8888563: view=links judges its neighbours like edges() ────────────────


def _four_doors(core: SimpleNamespace, hub: int) -> tuple[list[Any], str, str]:
    """The hub's edges(), its fisheye text and its view=links text."""
    edges, fisheye = _three_doors(core, hub)
    links, failed = _call(core, "get", {"kind": "memory", "id": hub, "view": "links"})
    assert not failed, links
    return edges, fisheye, links


@pytest.mark.parametrize("neighbour", ["live", "replaced", "retired", "hidden"])
def test_gr8888563_get_fisheye_edges_and_links_agree_on_a_neighbour(
    core: SimpleNamespace, neighbour: str
) -> None:
    """view=links rendered a retired neighbour with no successor by id and
    title while its plain get answered Gone, the fisheye omitted it and
    edges() dropped it. The four reads now agree: a live neighbour is named
    by all; a replaced one is named as its successor by all; a retired one
    with no successor is Gone to get and absent from the other three; a
    hidden one (another account's flashcard) is refused by get and masked in
    the other three."""
    hub = core.content.put("memory", title="Hub", text="hub note")
    if neighbour == "hidden":
        other = core.content.get(_hidden_anki(core), follow=False)[0]
    else:
        title = "Neighbour" if neighbour != "retired" else f"Gone {HIDDEN}"
        other = core.content.put("memory", title=title, text="neighbour")
    core.content.link(hub.id, "fixes", other.id, note={"why": HIDDEN})
    named = other
    if neighbour == "replaced":
        named = core.content.put("memory", title="Successor", text="new")
        core.content.retire(other.id, replaced_by=named.id)
    elif neighbour == "retired":
        core.content.retire(other.id)
    edges, fisheye, links = _four_doors(core, hub.id)
    shown = [(edge.dst, edge.title) for edge in edges]
    if neighbour in ("live", "replaced"):
        assert shown == [(named.id, named.title)], edges
        for body in (fisheye, links):
            assert named.title in body and named.handle in body, body
        assert f"{hub.handle} fixes {named.handle}" in links, links
        assert named.title in repr(_plain_get(core, other.id))
        return
    assert HIDDEN not in repr(edges), edges
    assert HIDDEN not in fisheye and HIDDEN not in links, (fisheye, links)
    assert other.handle not in fisheye and other.handle not in links
    if neighbour == "retired":
        assert shown == [], edges
        assert gate.HIDDEN not in fisheye and gate.HIDDEN not in links
        assert links == f"{hub.handle}: no links", links
        with pytest.raises(Gone):
            _plain_get(core, other.id)
        return
    assert shown == [(None, gate.HIDDEN)], edges
    assert gate.HIDDEN in fisheye, fisheye
    assert links == f"{hub.handle} fixes {gate.HIDDEN}", links
    direct, failed = _call(core, "get", {"id": other.id})
    assert failed and HIDDEN not in direct, direct


def test_link_offsets_count_masked_duplicates_once_and_skip_retired_targets(
    core: SimpleNamespace,
) -> None:
    hub = core.content.put("memory", text="Hub")
    old = core.content.put("memory", title=HIDDEN, text="Removed")
    live = core.content.put("memory", title="Visible", text="Live")
    core.content.link(hub.id, "fixes", old.id)
    core.content.retire(old.id)
    for _ in range(2):
        core.content.link(hub.id, "fixes", _hidden_anki(core), note=HIDDEN)
    core.content.link(hub.id, "fixes", live.id)
    args = {"kind": "memory", "id": hub.id, "view": "links", "mark": None}
    complete, failed = _call(core, "get", args)
    assert not failed
    expected = f"{hub.handle} fixes {live.handle} — Visible"
    assert complete == f"{hub.handle} fixes {gate.HIDDEN}\n{expected}"
    assert _call(core, "get", {**args, "offset": 1}) == (expected, False)


def test_gr8888563_links_judge_every_neighbour_in_one_keywords_read(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """view=links judges its 1 or 60 neighbours from one keywords-level get
    (no bodies, no statement per link), the read edges() uses."""
    lone = core.content.put("memory", title="Lone", text="one link")
    solo = core.content.put("memory", title="Solo", text="its one neighbour")
    core.content.link(lone.id, "related-to", solo.id)
    hub = core.content.put("memory", title="Hub", text="hub note")
    leaves = []
    for index in range(60):
        leaf = core.content.put("memory", title=f"Leaf {index}", text="leaf")
        core.content.link(hub.id, "related-to", leaf.id)
        leaves.append(leaf.id)
    calls: list[tuple[Any, dict[str, Any]]] = []
    real_get = Content.get

    def get(self: Content, ids: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append((ids, kwargs))
        return real_get(self, ids, *args, **kwargs)

    monkeypatch.setattr(Content, "get", get)
    for source, expected in ((lone.id, [solo.id]), (hub.id, leaves)):
        calls.clear()
        body, failed = _call(
            core, "get", {"kind": "memory", "id": source, "view": "links"}
        )
        assert not failed, body
        assert body.count(" related-to ") == len(expected), body
        judged = [
            kwargs
            for ids, kwargs in calls
            if isinstance(ids, list) and set(ids) & set(expected)
        ]
        assert len(judged) == 1, calls
        assert judged[0].get("view") == "keywords", judged
        assert not [
            ids for ids, _ in calls if isinstance(ids, int) and ids in expected
        ], calls
