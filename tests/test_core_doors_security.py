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
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.oauth.store import OAuthIdentity
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.tools import core as tools_core
from precis.utils.inproc_context import TickContext, tick_context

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
        "gripe": GripeHandler(pool, actor=ACTOR),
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
    carve-out reaches ``GripeHandler.put`` whole: caller tags (a closed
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


def test_F4_edit_refuses_a_secret_in_the_replacement_passage(
    core: SimpleNamespace,
) -> None:
    """Core edit splices ``old``/``new``; ``new`` is not a scanned argument
    name (``find-replace`` carries the passage in ``text``, which is)."""
    note = core.content.put("memory", title="Note", text="token: PLACEHOLDER")
    args = {"old": "PLACEHOLDER", "new": FAKE_SECRET}
    body, failed = _call(core, "edit", {"kind": "memory", "id": note.id, **args})
    current = core.content.get(note.id)[0]
    assert FAKE_SECRET not in (current.text or ""), body


# ── F5 (MEDIUM): core tag door skips the workflow guards of system tags ──────


def test_F5_gripe_close_needs_a_resolved_comment_on_core(
    core: SimpleNamespace,
) -> None:
    """Legacy ``GripeHandler._require_resolved_comment`` refused a terminal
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
