"""Follow-ups to the gate pipeline (gr8888386, gr8888384).

Owner authority comes from the credential a request authenticated with; a
record the caller may not see ends a fisheye walk on its branch; a claim the
tag door wrote counts for the takeover rule; a search scope named by id is
judged like one named by handle.

Fixture and helpers: ``tests/test_core_gate_pipeline.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from precis import principal, slice_tokens
from precis.content import gate
from precis.mcp_identity import SCOPE_TOKEN_ID, SCOPE_USER_ID
from precis.testing.content import ACTOR, register_type
from precis.tools import core as tools_core
from tests._issue_fixture import issue_registry as issue_registry
from tests.test_core_gate_pipeline import (
    HIDDEN,
    DiaryHandler,
    _call,
    _cap,
    _oauth,
    _stamped,
    _tool,
    core,
)

pytestmark = pytest.mark.db

__all__ = ["core"]


# ── a. owner authority comes from the credential ─────────────────────────────

#: Each credential class the transport stamps, and whether it is the owner.
_CLASSES: dict[str, tuple[dict[str, Any], bool]] = {
    "static-install-token": ({principal.SCOPE_INSTALL: True}, True),
    "oauth-mcp-full": (_oauth("mcp:full"), False),
    "oauth-private-kind": (_oauth("gtd"), False),
    "slice-token": ({slice_tokens.SCOPE_SLICE_ID: "td41j1"}, False),
    "slice-reader-grant": (
        {
            slice_tokens.SCOPE_SLICE_ID: "td41j1",
            slice_tokens.SCOPE_GRANT_SCOPE: "reader",
        },
        False,
    ),
    "personal-token": ({SCOPE_USER_ID: 7, SCOPE_TOKEN_ID: 3}, False),
    "capability-read-only": (_cap("read"), False),
    "capability-write-scoped": (_cap("read", "write:gripe", "write:todo"), False),
}


def test_a_web_session_is_not_the_owner(no_source: None) -> None:
    """A browser write binds ``user:<abbrev>``: a network caller, not a
    principal named as the owner."""
    with principal.bind("user:rs"), gate.credential(None):
        assert gate.principal().owner is False


@pytest.fixture
def no_source(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No declared source at all: the old rule read it as the owner.

    Registers both vars with ``monkeypatch`` before deleting them so a test
    that writes ``os.environ`` directly (e.g. ``declare_operator_source``)
    cannot leak ``PRECIS_SOURCE=cli`` into later tests in the same worker
    (gr8889488).
    """
    for name in ("PRECIS_SOURCE", "PRECIS_CURRENT_SOURCE"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    yield


@pytest.mark.parametrize(
    ("process", "job", "owner"),
    [
        (None, None, False),
        ("", None, False),
        ("cli", None, True),
        ("CLI", None, True),
        ("user", None, True),
        (None, "cli", True),
        ("cli", "plan_tick", False),
        (None, "plan_tick", False),
        (None, "asa_bot", False),
        ("precis-worker", None, False),
        ("fleet-builder", None, False),
        ("asa-bot", None, False),
        ("web:owner", None, False),
        ("typo-source", None, False),
    ],
)
def test_a_local_caller_is_the_owner_by_a_declared_owner_source_only(
    no_source: None,
    monkeypatch: pytest.MonkeyPatch,
    process: str | None,
    job: str | None,
    owner: bool,
) -> None:
    """No request, no credential: owner only when every source the caller
    declares (PRECIS_SOURCE, PRECIS_CURRENT_SOURCE) is cli or user. Declaring
    none, a job or an unknown name is not the owner."""
    if process is not None:
        monkeypatch.setenv("PRECIS_SOURCE", process)
    if job is not None:
        monkeypatch.setenv("PRECIS_CURRENT_SOURCE", job)
    with gate.credential(None):
        assert gate.principal().owner is owner


def test_a_job_bound_in_process_is_not_the_owner(
    no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick context's source is the one the write principal names too."""
    from precis.utils.inproc_context import TickContext, tick_context

    monkeypatch.setenv("PRECIS_SOURCE", "cli")
    with tick_context(TickContext(source="asa_bot")), gate.credential(None):
        assert principal.current() == "worker:asa_bot"
        assert gate.principal().owner is False
    with gate.credential(None):
        assert gate.principal().owner is True


def test_one_resolver_names_and_judges_a_local_caller(
    no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert principal.local_sources() == ()
    assert principal.current() == "worker:cli"
    monkeypatch.setenv("PRECIS_SOURCE", "precis-worker")
    assert principal.current() == "worker:precis-worker"
    monkeypatch.setenv("PRECIS_CURRENT_SOURCE", "plan_tick")
    assert principal.local_sources() == ("plan_tick", "precis-worker")
    assert principal.current() == "worker:plan_tick"


@pytest.mark.parametrize("source", [None, "cli", "plan_tick"])
def test_a_served_request_with_no_credential_is_never_the_owner(
    no_source: None, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    """A network request or a stdio session that bound no principal is not
    the owner, whatever source its process declares."""
    from mcp.server.lowlevel.server import request_ctx

    if source is not None:
        monkeypatch.setenv("PRECIS_SOURCE", source)
    for request in (SimpleNamespace(scope={"type": "http"}), None):
        token = request_ctx.set(cast(Any, SimpleNamespace(request=request)))
        try:
            with gate.credential(None):
                assert gate.principal().owner is False, (source, request)
        finally:
            request_ctx.reset(token)


@pytest.mark.parametrize(
    ("command", "declared"),
    [("tools", "cli"), ("eval", "cli"), ("repl", "cli"), ("worker", None)],
)
def test_the_operator_commands_declare_the_command_line(
    no_source: None,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    declared: str | None,
) -> None:
    import os

    from precis.cli.main import declare_operator_source

    declare_operator_source(command)
    assert os.environ.get("PRECIS_SOURCE") == declared
    monkeypatch.setenv("PRECIS_SOURCE", "fleet-wave")
    declare_operator_source(command)
    assert os.environ["PRECIS_SOURCE"] == "fleet-wave"


def _owner_under(stamps: dict[str, Any]) -> bool:
    bound = tools_core._ctx_principal(_stamped(stamps), None, "get")
    with principal.bind(bound), gate.credential(None):
        return gate.principal().owner


@pytest.mark.parametrize("name", sorted(_CLASSES))
def test_owner_authority_is_the_credential_s_not_the_environment_s(
    no_source: None, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    stamps, owner = _CLASSES[name]
    assert _owner_under(stamps) is owner, name
    monkeypatch.setenv("PRECIS_SOURCE", "cli")
    assert _owner_under(stamps) is owner, name


def _claimed_and_halted(core: SimpleNamespace) -> Any:
    issue = core.content.put("todo", title="Leaf", text="work", tags=["halt"])
    core.content.tag(
        issue.id,
        add=["claimed-by:alice"],
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    return issue


def test_a_write_scoped_capability_takes_over_no_claim_and_lifts_no_halt(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, no_source: None
) -> None:
    issue = _claimed_and_halted(core)
    stamp = _cap("read", "write:todo")
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(tools_core, "_asgi_scope", lambda ctx: stamp)
    for change in ({"add": ["claimed-by:mallory"]}, {"remove": ["halt"]}):
        body, failed = _tool("tag", {"kind": "todo", "id": issue.id, **change})
        assert failed, (change, body)
    tags = core.content.get(issue.id)[0].tags
    assert "claimed-by:alice" in tags and "halt" in tags, tags
    assert "claimed-by:mallory" not in tags, tags


def test_the_install_token_takes_over_a_claim_and_lifts_halt(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, no_source: None
) -> None:
    issue = _claimed_and_halted(core)
    stamp = {principal.SCOPE_INSTALL: True}
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: core.runtime)
    monkeypatch.setattr(tools_core, "_asgi_scope", lambda ctx: stamp)
    body, failed = _tool(
        "tag",
        {
            "kind": "todo",
            "id": issue.id,
            "add": ["claimed-by:owner"],
            "remove": ["halt"],
        },
    )
    assert not failed, body
    tags = core.content.get(issue.id)[0].tags
    assert "claimed-by:owner" in tags and "halt" not in tags, tags


# ── b. a hidden record ends the walk on its branch ───────────────────────────


def test_a_fisheye_walks_no_further_through_a_record_the_caller_may_not_see(
    core: SimpleNamespace,
) -> None:
    """Step 1 hidden (a kind no door serves), step 2 visible behind it: the
    caller sees the placeholder and nothing beyond it, not even the label of
    a second step. A visible branch beside it still walks to step 2."""
    hub = core.content.put("memory", title="Hub", text="hub note")
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    beyond = core.content.put("memory", title=f"Beyond {HIDDEN}", text=HIDDEN)
    core.content.link(hub.id, "related-to", card.id)
    core.content.link(card.id, "fixes", beyond.id)
    door = core.handlers["memory"]
    body = door.get(id=hub.id, view="fisheye", depth=2).body
    assert gate.HIDDEN in body, body
    assert HIDDEN not in body and beyond.handle not in body, body
    assert "Step 2" not in body and "fixes" not in body, body

    friend = core.content.put("memory", title="Friend", text="friend note")
    far = core.content.put("memory", title="Far note", text="far")
    core.content.link(hub.id, "related-to", friend.id)
    core.content.link(friend.id, "related-to", far.id)
    body = door.get(id=hub.id, view="fisheye", depth=2).body
    assert "Far note" in body and "Step 2 via related-to" in body, body
    assert HIDDEN not in body and beyond.handle not in body, body
    assert "fixes" not in body, body


def test_a_record_reached_through_a_visible_record_too_stays_in_the_walk(
    core: SimpleNamespace,
) -> None:
    hub = core.content.put("memory", title="Hub", text="hub note")
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    friend = core.content.put("memory", title="Friend", text="friend note")
    shared = core.content.put("memory", title="Shared far", text="shared")
    core.content.link(hub.id, "related-to", card.id)
    core.content.link(hub.id, "related-to", friend.id)
    core.content.link(card.id, "fixes", shared.id)
    core.content.link(friend.id, "related-to", shared.id)
    body = core.handlers["memory"].get(id=hub.id, view="fisheye", depth=3).body
    assert "Shared far" in body and "Step 2 via related-to" in body, body
    assert "fixes" not in body, body


# ── c. a claim the tag door wrote is a live claim ────────────────────────────


def test_a_claim_added_through_the_tag_door_is_not_taken_over_by_a_worker(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = core.content.put("gripe", title="Open", text="bug", tags=["STATUS:open"])
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": issue.id, "add": ["claimed-by:alice"]}
    )
    assert not failed, body
    monkeypatch.setenv("PRECIS_SOURCE", "fleet-builder")
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": issue.id, "add": ["claimed-by:mallory"]}
    )
    assert failed and "already claimed by 'alice'" in body, body
    claims = [t for t in core.content.get(issue.id)[0].tags if t.startswith("claimed")]
    assert claims == ["claimed-by:alice"]
    body, failed = _call(
        core, "tag", {"kind": "gripe", "id": issue.id, "add": ["claimed-by:alice"]}
    )
    assert not failed, body


# ── d. a search scope by id is judged like one by handle ─────────────────────


@pytest.mark.parametrize("scope", ["under", "parent"])
@pytest.mark.parametrize("count", [False, True])
def test_a_search_scope_by_id_the_caller_may_not_read_answers_as_absent(
    core: SimpleNamespace, scope: str, count: bool
) -> None:
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    extra = {"count": True} if count else {"mode": "words"}
    body, failed = _call(core, "search", {"kind": "memory", scope: card.id, **extra})
    absent, _ = _call(core, "search", {"kind": "memory", scope: 999999999, **extra})
    assert failed, body
    assert body.replace(str(card.id), "N") == absent.replace("999999999", "N"), (
        body,
        absent,
    )


# ── fix round 1 ──────────────────────────────────────────────────────────────


def test_a_refused_halt_lift_names_who_may_lift_it(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, no_source: None
) -> None:
    issue = _claimed_and_halted(core)
    monkeypatch.setenv("PRECIS_SOURCE", "fleet-builder")
    body, failed = _call(
        core, "tag", {"kind": "todo", "id": issue.id, "remove": ["halt"]}
    )
    assert failed, body
    assert "install bearer or the command line on the host" in body, body
    assert "web or cli" not in body, body


@pytest.fixture
def diary(core: SimpleNamespace) -> Any:
    """The owned toy kind, read as its owner "reader"; it nests anything."""
    register_type(core.db, type=DiaryHandler.type, code=DiaryHandler.code)
    return DiaryHandler(core.pool, actor=ACTOR, viewer="reader")


def _put(core: SimpleNamespace, title: str, **placement: Any) -> Any:
    return core.content.put(DiaryHandler.type, title=title, text=title, **placement)


def test_a_sibling_of_a_seen_record_reached_only_through_a_hidden_one_stays_out(
    core: SimpleNamespace, diary: Any
) -> None:
    """beyond is a sibling of friend, but the walk reached it at step 2 only
    by the hidden card's link: neither it nor that hop may show."""
    hub = _put(core, "Hub", owner="reader")
    thing = _put(core, "Thing")
    friend = _put(core, "Friend", under=thing.id)
    beyond = _put(core, f"Beyond {HIDDEN}", under=thing.id)
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    core.content.link(hub.id, "related-to", card.id)
    core.content.link(hub.id, "related-to", friend.id)
    core.content.link(card.id, "fixes", beyond.id)
    body = diary.get(id=hub.id, view="fisheye", depth=2).body
    assert "Friend" in body and gate.HIDDEN in body, body
    assert HIDDEN not in body and beyond.handle not in body, body
    assert "sibling" not in body and "fixes" not in body, body


def test_a_chain_with_nothing_hidden_shows_every_ancestor(
    core: SimpleNamespace, diary: Any
) -> None:
    grand = _put(core, "Grand visible")
    middle = _put(core, "Middle visible", under=grand.id)
    child = _put(core, "Child", under=grand.id, parent=middle.id, owner="reader")
    for depth in (1, 2):
        body = diary.get(id=child.id, view="fisheye", depth=depth).body
        assert gate.HIDDEN not in body, body
        assert grand.handle in body and middle.handle in body, (depth, body)
        assert "Step 1 via parent" in body, body


def test_no_ancestor_above_a_hidden_ancestor_shows(
    core: SimpleNamespace, diary: Any
) -> None:
    grand = _put(core, f"Grand {HIDDEN}")
    middle = _put(core, "Middle", under=grand.id, owner="someone-else")
    child = _put(core, "Child", under=grand.id, parent=middle.id, owner="reader")
    for depth in (1, 2):
        body = diary.get(id=child.id, view="fisheye", depth=depth).body
        assert gate.HIDDEN in body, body
        assert HIDDEN not in body and grand.handle not in body, (depth, body)
    # A small limit can leave the hidden ancestor out of the returned chain
    # while the one above it stays in: still not shown.
    body = diary.get(id=child.id, view="fisheye", depth=1, limit=2).body
    assert HIDDEN not in body and grand.handle not in body, body
    core.content.link(child.id, "related-to", grand.id)
    body = diary.get(id=child.id, view="fisheye", depth=1).body
    assert HIDDEN in body and "Step 1 via related-to" in body, body


def test_a_seen_record_with_many_siblings_keeps_its_own_link_in_the_walk(
    core: SimpleNamespace, diary: Any
) -> None:
    hub = _put(core, "Hub", owner="reader")
    thing = _put(core, "Thing")
    near = _put(core, "Near", under=thing.id)
    for n in range(6):
        _put(core, f"Sibling {n}", under=thing.id)
    far = _put(core, "Far note")
    card = core.content.put("anki", title="Card", text="answer", owner="someone-else")
    core.content.link(hub.id, "related-to", card.id)
    core.content.link(hub.id, "related-to", near.id)
    core.content.link(near.id, "related-to", far.id)
    body = diary.get(id=hub.id, view="fisheye", depth=2, limit=5).body
    assert gate.HIDDEN in body and "Far note" in body, body
    assert "Step 2 via related-to" in body, body
