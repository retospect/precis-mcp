"""The request gates of ``precis.server`` judge the dispatch form as they judge
its legacy twin.

Every scope gate (personal and OAuth tokens, capability tokens, slice grants),
the thread hop for scoped writes and the ``--read-only`` kind gate are written
in the seven legacy verbs. Under ``PRECIS_MCP_PROFILE=dispatch`` a request is
``create {"path": "memory/put", ...}`` or ``{"calls": [...]}``; the server turns
it back with ``precis.mcpd.gates.request_calls``. This file proves, per gate and
per token class:

- the decision for a new-form call equals the decision for its legacy twin
  (a hand-written table of both forms; a table that never refused or never
  allowed in some gate would prove nothing, so that is checked too);
- anything the adapter cannot judge is refused, and a batch is refused whole
  when one item is;
- over a real in-memory MCP session with the production guard installed, a
  refused request never reaches core, and the allowed ones do.

``--read-only`` is tested the same way: ``kind_refusal`` per item, ``create``
gone, a batch with one outside kind refused whole.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp_dispatch import GET, Plugin, action

from precis import calllat, mcp_identity, server, slice_tokens
from precis.acting_user import BRIDGE_READ_KINDS_ENV
from precis.mcp_identity import CapabilityIdentity
from precis.mcpd import host as host_module
from precis.mcpd import texts
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.tools import register_dispatch_tools
from precis.oauth.store import OAuthIdentity
from precis.runtime import PrecisRuntime
from precis.tools import core
from precis.user_context import current_principal
from tests.mcpd_stub import STUB_KINDS, FakeCore, text_of

REFS = frozenset({"td900", "gr800"})


class Skill(Plugin):
    """Guides (a slice grant reads them)."""

    @action(GET)
    def get(self, call: Any, *, id: str | None = None) -> str:
        """Read a guide.

        Args:
            id: The guide.
        """
        return call.verb("get", "skill", id=id)


@pytest.fixture(autouse=True)
def dispatch_server(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> Host:
    """The dispatch profile, a stub host (no wrappers, no database), core's
    seven verbs replaced where a test installs ``fake``."""
    host = Host(build_dispatch({**STUB_KINDS, "skill": Skill}))
    monkeypatch.setattr(core, "_runtime", runtime_stateless)
    monkeypatch.setattr(host_module, "get_host", lambda: host)
    monkeypatch.setattr(server, "_mcp_profile", lambda: "dispatch")
    return host


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCore:
    return FakeCore().install(monkeypatch)


# --------------------------------------------------------------- the tokens


def _oauth(*scopes: str) -> OAuthIdentity:
    return OAuthIdentity(
        user_id=7,
        grant_id=3,
        access_token_id=9,
        client_id="test-client",
        scopes=scopes,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def _cap(*scopes: str) -> dict[str, Any]:
    return {mcp_identity.SCOPE_CAPABILITY: CapabilityIdentity(1, 1, "t", scopes)}


def _slice(scope: str) -> dict[str, Any]:
    return {
        slice_tokens.SCOPE_GRANT_SCOPE: scope,
        slice_tokens.SCOPE_GRANT_REFS: REFS,
    }


#: token class -> the trusted ASGI stamps the auth middleware would set
TOKENS: dict[str, dict[str, Any]] = {
    "install": {},
    "slice-reader": _slice("reader"),
    "slice-triage": _slice("triage"),
    "cap-read": _cap("read"),
    "cap-read-memory": _cap("read:memory"),
    "cap-write-memory": _cap("write:memory"),
    "cap-write-gripe+read": _cap("write:gripe", "read"),
    "personal": {mcp_identity.SCOPE_USER_ID: 7, mcp_identity.SCOPE_TOKEN_ID: 11},
    "oauth-full": {mcp_identity.SCOPE_OAUTH_IDENTITY: _oauth("mcp:full")},
    "oauth-gtd": {mcp_identity.SCOPE_OAUTH_IDENTITY: _oauth("gtd")},
    "oauth-none": {mcp_identity.SCOPE_OAUTH_IDENTITY: _oauth()},
}
SCOPED = [name for name in TOKENS if name != "install"]


def _ctx(stamps: dict[str, Any]) -> Any:
    return SimpleNamespace(
        request_context=SimpleNamespace(request=SimpleNamespace(scope=stamps)),
        session=SimpleNamespace(),
    )


def _request(name: str, arguments: Any) -> types.CallToolRequest:
    return types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )


def refusal(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    token: str,
    name: str,
    arguments: Any,
) -> str | None:
    """What ``guarded`` would answer for this request: the personal gate for a
    personal or OAuth principal, else the capability gate and then the slice
    gate. ``None`` is allowed."""
    monkeypatch.setattr(server, "_mcp_profile", lambda: profile)
    ctx = _ctx(TOKENS[token])
    request = _request(name, arguments)
    with core._ctx_user_scope(ctx):
        personal = current_principal() is not None
    if personal:
        return server._personal_request_refusal(request, ctx)
    return server._capability_request_refusal(
        request, ctx
    ) or server._slice_request_refusal(request, ctx)


# ----------------------------------------------------- old form, new form
# (id, legacy verb, legacy arguments, new tool, new arguments). Both forms are
# written out by hand: a fault in the adapter cannot hide in a derived table.

Row = tuple[str, str, dict[str, Any], str, dict[str, Any]]

ROWS: list[Row] = [
    (
        "get-skill",
        "get",
        {"kind": "skill", "id": "precis-overview"},
        "get",
        {"path": "skill/get", "id": "precis-overview"},
    ),
    (
        "get-skill-learning-help",
        "get",
        {"kind": "skill", "id": "precis-learning-help"},
        "get",
        {"path": "skill/get", "id": "precis-learning-help"},
    ),
    (
        "get-python",
        "get",
        {"kind": "python", "id": "main::run_slice.submit"},
        "get",
        {"path": "python/get", "id": "main::run_slice.submit"},
    ),
    (
        "get-memory",
        "get",
        {"kind": "memory", "id": "me1"},
        "get",
        {"path": "memory/get", "id": "me1"},
    ),
    (
        "get-memory-view",
        "get",
        {"kind": "memory", "id": "me1", "view": "full"},
        "get",
        {"path": "memory/get", "id": "me1", "view": "full"},
    ),
    (
        "get-paper",
        "get",
        {"kind": "paper", "id": "pa1"},
        "get",
        {"path": "paper/get", "id": "pa1"},
    ),
    (
        "get-todo-own",
        "get",
        {"kind": "todo", "id": "td900"},
        "get",
        {"path": "todo/get", "id": "td900"},
    ),
    (
        "get-todo-other",
        "get",
        {"kind": "todo", "id": "td901"},
        "get",
        {"path": "todo/get", "id": "td901"},
    ),
    (
        "get-todo-comments",
        "get",
        {"kind": "todo", "id": "td900", "view": "comments", "args": {"last": 3}},
        "get",
        {"path": "todo/get", "id": "td900", "view": "comments", "last": 3},
    ),
    (
        "get-todo-extra-folded-into-args",
        "get",
        {"kind": "todo", "id": "td900", "args": {"bogus": 1}},
        "get",
        {"path": "todo/get", "id": "td900", "bogus": 1},
    ),
    (
        "get-todo-q",
        "get",
        {"kind": "todo", "id": "td900", "q": "x"},
        "get",
        {"path": "todo/get", "id": "td900", "q": "x"},
    ),
    (
        "get-gripe-in-refs",
        "get",
        {"kind": "gripe", "id": "gr800"},
        "get",
        {"path": "gripe/get", "id": "gr800"},
    ),
    (
        "get-gripe-outside-refs",
        "get",
        {"kind": "gripe", "id": "gr801"},
        "get",
        {"path": "gripe/get", "id": "gr801"},
    ),
    (
        "get-learning",
        "get",
        {"kind": "learning", "id": "/activity", "args": {"days": 14}},
        "get",
        {"path": "learning/get", "id": "/activity", "days": 14},
    ),
    (
        "get-profile",
        "get",
        {"kind": "profile", "id": "me"},
        "get",
        {"path": "profile/get", "id": "me"},
    ),
    (
        "get-gtd",
        "get",
        {"kind": "gtd", "id": "gt1"},
        "get",
        {"path": "gtd/get", "id": "gt1"},
    ),
    (
        "get-static-calc",
        "get",
        {"kind": "calc", "q": "1+1"},
        "get",
        {"path": "calc/eval", "q": "1+1"},
    ),
    (
        "search-memory",
        "search",
        {"kind": "memory", "q": "x"},
        "search",
        {"t": "memory", "q": "x"},
    ),
    (
        "search-memory-narrowed",
        "search",
        {"kind": "memory", "q": "x", "mode": "lexical", "page_size": 3},
        "search",
        {"t": "memory", "q": "x", "mode": "lexical", "page_size": 3},
    ),
    (
        "search-skill",
        "search",
        {"kind": "skill", "q": "x"},
        "search",
        {"t": "skill", "q": "x"},
    ),
    ("search-no-kind", "search", {"q": "x"}, "search", {"q": "x"}),
    (
        "search-star",
        "search",
        {"kind": "*", "q": "x"},
        "search",
        {"t": "*", "q": "x"},
    ),
    (
        "search-comma-covered",
        "search",
        {"kind": "python,md", "q": "x"},
        "search",
        {"t": "python,md", "q": "x"},
    ),
    (
        "search-comma-memory-paper",
        "search",
        {"kind": "memory,paper", "q": "x"},
        "search",
        {"t": "memory,paper", "q": "x"},
    ),
    (
        "search-comma-memory-skill",
        "search",
        {"kind": "memory,skill", "q": "x"},
        "search",
        {"t": "memory,skill", "q": "x"},
    ),
    (
        "search-gripe",
        "search",
        {"kind": "gripe", "q": "x"},
        "search",
        {"t": "gripe", "q": "x"},
    ),
    (
        "search-todo-args",
        "search",
        {"kind": "todo", "view": "reto-queue", "args": {"page": 2}},
        "search",
        {"t": "todo", "view": "reto-queue", "page": 2},
    ),
    (
        "put-memory",
        "put",
        {"kind": "memory", "title": "a", "text": "x"},
        "create",
        {"path": "memory/put", "title": "a", "text": "x"},
    ),
    (
        "put-memory-extra-folded-into-args",
        "put",
        {"kind": "memory", "text": "x", "args": {"scope": "me"}},
        "create",
        {"path": "memory/put", "text": "x", "scope": "me"},
    ),
    (
        "put-gripe-new",
        "put",
        {"kind": "gripe", "text": "a new one"},
        "create",
        {"path": "gripe/put", "text": "a new one"},
    ),
    (
        "put-gripe-comment",
        "put",
        {"kind": "gripe", "id": "gr800", "text": "review: done"},
        "create",
        {"path": "gripe/put", "id": "gr800", "text": "review: done"},
    ),
    (
        "put-todo-own",
        "put",
        {"kind": "todo", "id": "td900", "text": "x"},
        "create",
        {"path": "todo/put", "id": "td900", "text": "x"},
    ),
    (
        "put-gtd",
        "put",
        {"kind": "gtd", "text": "capture"},
        "create",
        {"path": "gtd/put", "text": "capture"},
    ),
    (
        "edit-memory",
        "edit",
        {"kind": "memory", "id": "me1", "find": "a", "text": "b"},
        "create",
        {"path": "memory/edit", "id": "me1", "find": "a", "text": "b"},
    ),
    (
        "edit-gripe",
        "edit",
        {"kind": "gripe", "id": "gr800", "text": "x"},
        "create",
        {"path": "gripe/edit", "id": "gr800", "text": "x"},
    ),
    (
        "tag-gripe-status",
        "tag",
        {"kind": "gripe", "id": "gr801", "add": ["STATUS:wip"]},
        "create",
        {"path": "gripe/tag", "id": "gr801", "add": ["STATUS:wip"]},
    ),
    (
        "tag-todo-status",
        "tag",
        {"kind": "todo", "id": "td900", "add": ["STATUS:done"]},
        "create",
        {"path": "todo/tag", "id": "td900", "add": ["STATUS:done"]},
    ),
    (
        "tag-memory",
        "tag",
        {"kind": "memory", "id": "me1", "add": ["x"]},
        "create",
        {"path": "memory/tag", "id": "me1", "add": ["x"]},
    ),
    (
        "tag-stray-key",
        "tag",
        {"kind": "gripe", "id": "gr801", "add": ["STATUS:wip"], "bogus": 1},
        "create",
        {"path": "gripe/tag", "id": "gr801", "add": ["STATUS:wip"], "bogus": 1},
    ),
    (
        "link-claim",
        "link",
        {"kind": "todo", "id": "td900", "target": "gr800", "rel": "fixes"},
        "create",
        {"path": "todo/link", "id": "td900", "target": "gr800", "rel": "fixes"},
    ),
    (
        "link-other",
        "link",
        {"kind": "gripe", "id": "gr800", "target": "td900", "rel": "blocks"},
        "create",
        {"path": "gripe/link", "id": "gr800", "target": "td900", "rel": "blocks"},
    ),
    (
        "delete-gripe",
        "delete",
        {"kind": "gripe", "id": "gr800"},
        "destroy",
        {"path": "gripe/delete", "id": "gr800"},
    ),
    (
        "delete-memory",
        "delete",
        {"kind": "memory", "id": "me1"},
        "destroy",
        {"path": "memory/delete", "id": "me1"},
    ),
    (
        "delete-gtd",
        "delete",
        {"kind": "gtd", "id": "gt1"},
        "destroy",
        {"path": "gtd/delete", "id": "gt1"},
    ),
]


@pytest.mark.parametrize("token", SCOPED)
@pytest.mark.parametrize("row", ROWS, ids=lambda r: r[0])
def test_a_new_form_call_is_judged_as_its_legacy_twin(
    monkeypatch: pytest.MonkeyPatch, token: str, row: Row
) -> None:
    _id, verb, legacy, tool, arguments = row
    old = refusal(monkeypatch, "typed", token, verb, legacy)
    new = refusal(monkeypatch, "dispatch", token, tool, arguments)
    assert (new is None) == (old is None), (token, old, new)


def test_the_table_exercises_both_outcomes_in_every_scoped_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table that only ever allowed (or only ever refused) in a gate would
    make the parity above vacuous."""
    outcomes: dict[str, set[bool]] = {name: set() for name in SCOPED}
    for _id, verb, legacy, _tool, _arguments in ROWS:
        for token in SCOPED:
            old = refusal(monkeypatch, "typed", token, verb, legacy)
            outcomes[token].add(old is None)
    for token in ("slice-reader", "slice-triage", "cap-read", "cap-read-memory"):
        assert outcomes[token] == {True, False}, token
    for token in ("cap-write-memory", "cap-write-gripe+read", "personal"):
        assert outcomes[token] == {True, False}, token
    assert outcomes["oauth-gtd"] == {True, False}


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r[0])
def test_an_install_token_is_not_gated_in_either_form(
    monkeypatch: pytest.MonkeyPatch, row: Row
) -> None:
    _id, verb, legacy, tool, arguments = row
    assert refusal(monkeypatch, "typed", "install", verb, legacy) is None
    assert refusal(monkeypatch, "dispatch", "install", tool, arguments) is None


# ------------------------------------------------ anchors for the matrix
# Equality of two decisions proves nothing if both were wrong; these pin the
# decisions the capability grammar is known for.


def _allowed(
    monkeypatch: pytest.MonkeyPatch, token: str, tool: str, arguments: Any
) -> bool:
    return refusal(monkeypatch, "dispatch", token, tool, arguments) is None


@pytest.mark.parametrize(
    ("tool", "arguments", "allowed"),
    [
        ("get", {"path": "memory/get", "id": "me1"}, True),
        ("get", {"path": "paper/get", "id": "pa1"}, False),
        ("search", {"t": "memory", "q": "x"}, True),
        ("search", {"t": "paper", "q": "x"}, False),
        ("search", {"t": "*", "q": "x"}, False),
        ("search", {"t": "memory,paper", "q": "x"}, False),
        ("search", {"t": "memory,memory", "q": "x"}, True),
        ("search", {"q": "x"}, False),
        ("create", {"path": "memory/put", "text": "x"}, False),
        ("destroy", {"path": "memory/delete", "id": "me1"}, False),
    ],
)
def test_a_read_kind_token_reaches_only_reads_of_that_kind(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: Any, allowed: bool
) -> None:
    assert _allowed(monkeypatch, "cap-read-memory", tool, arguments) is allowed


@pytest.mark.parametrize(
    ("tool", "arguments", "allowed"),
    [
        ("get", {"path": "memory/get", "id": "me1"}, True),
        ("search", {"t": "*", "q": "x"}, True),
        ("search", {"q": "x"}, True),
        ("search", {"t": "memory,paper", "q": "x"}, True),
        ("create", {"path": "memory/put", "text": "x"}, False),
        ("destroy", {"path": "memory/delete", "id": "me1"}, False),
    ],
)
def test_a_bare_read_token_reads_everything_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: Any, allowed: bool
) -> None:
    assert _allowed(monkeypatch, "cap-read", tool, arguments) is allowed


@pytest.mark.parametrize(
    ("tool", "arguments", "allowed"),
    [
        ("create", {"path": "memory/put", "text": "x"}, True),
        ("create", {"path": "memory/edit", "id": "me1", "text": "x"}, True),
        ("create", {"path": "gripe/put", "text": "x"}, False),
        ("create", {"path": "paper/put", "text": "x"}, False),
        ("destroy", {"path": "memory/delete", "id": "me1"}, True),
        ("destroy", {"path": "paper/delete", "id": "pa1"}, False),
    ],
)
def test_a_write_kind_token_writes_only_that_kind(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: Any, allowed: bool
) -> None:
    assert _allowed(monkeypatch, "cap-write-memory", tool, arguments) is allowed


@pytest.mark.parametrize(
    ("token", "tool", "arguments", "allowed"),
    [
        ("slice-reader", "get", {"path": "skill/get", "id": "precis-overview"}, True),
        ("slice-reader", "get", {"path": "memory/get", "id": "me1"}, False),
        ("slice-reader", "get", {"path": "todo/get", "id": "td901"}, False),
        ("slice-reader", "create", {"path": "gripe/put", "text": "x"}, False),
        ("slice-reader", "destroy", {"path": "gripe/delete", "id": "gr800"}, False),
        ("slice-triage", "destroy", {"path": "gripe/delete", "id": "gr800"}, False),
        ("slice-triage", "create", {"path": "memory/put", "text": "x"}, False),
        ("personal", "get", {"path": "memory/get", "id": "me1"}, False),
        ("oauth-none", "get", {"path": "memory/get", "id": "me1"}, False),
    ],
)
def test_slice_and_personal_anchors(
    monkeypatch: pytest.MonkeyPatch,
    token: str,
    tool: str,
    arguments: Any,
    allowed: bool,
) -> None:
    assert _allowed(monkeypatch, token, tool, arguments) is allowed


# --------------------------------------------------------- the adversarial


#: shapes the adapter cannot judge: every scoped gate must refuse them
UNJUDGEABLE: list[tuple[str, Any]] = [
    ("get", {"path": "memory/put", "text": "x"}),
    ("get", {"path": "memory/delete", "id": "me1"}),
    ("get", {"path": "memory/edit", "id": "me1"}),
    ("get", {"path": "memory/tag", "id": "me1", "add": ["x"]}),
    ("create", {"path": "memory/get", "id": "me1"}),
    ("create", {"path": "memory/delete", "id": "me1"}),
    ("create", {"path": "memory/search", "q": "x"}),
    ("destroy", {"path": "memory/put", "text": "x"}),
    ("destroy", {"path": "memory/get", "id": "me1"}),
    ("search", {"path": "memory/get", "q": "x"}),
    ("search", {"path": "memory/search", "q": "x"}),
    ("create", {"text": "x"}),
    ("create", {"path": "", "text": "x"}),
    ("create", {"path": "  ", "text": "x"}),
    ("create", {"path": "memory", "text": "x"}),
    ("create", {"path": "memory/put/extra", "text": "x"}),
    ("create", {"path": "/memory/put", "text": "x"}),
    ("create", {"path": "memory//put", "text": "x"}),
    ("create", {"path": "../memory/put", "text": "x"}),
    ("create", {"path": "memory/pu t", "text": "x"}),
    ("create", {"path": 7, "text": "x"}),
    ("create", {"path": ["memory/put"], "text": "x"}),
    ("create", {"path": None, "text": "x"}),
    ("get", {"id": "me1"}),
    ("get", {"kind": "memory", "id": "me1"}),
    ("get", {"path": "memory/get", "id": "me1", "args": "x"}),
    ("get", {"path": "memory/get", "id": "me1", "args": ["path"]}),
    ("search", {"t": 7, "q": "x"}),
    ("search", {"t": ["memory"], "q": "x"}),
    ("search", {"t": "", "q": "x"}),
    ("search", {"t": "  ", "q": "x"}),
    ("put", {"kind": "memory", "text": "x"}),
    ("edit", {"kind": "memory", "id": "me1", "text": "x"}),
    ("delete", {"kind": "memory", "id": "me1"}),
    ("tag", {"kind": "memory", "id": "me1", "add": ["x"]}),
    ("link", {"kind": "memory", "id": "me1", "target": "me2"}),
    ("precis", {"command": 'get {"path": "memory/get", "id": "me1"}'}),
    ("share", {"path": "memory/get"}),
    ("anything", {"path": "memory/get"}),
    ("", {"path": "memory/get"}),
    # a batch the registry cannot read, or one with a call it cannot judge
    ("get", {"calls": []}),
    ("get", {"calls": "not json"}),
    ("get", {"calls": [1]}),
    ("get", {"calls": ["get"]}),
    ("get", {"calls": [{"path": "memory/get"}] * 21}),
    ("get", {"calls": [{"path": "memory/get", "id": "me1"}], "path": "memory/get"}),
    ("get", {"calls": [{"calls": [{"path": "memory/get"}]}]}),
    ("get", {"calls": [{"path": "memory/put", "text": "x"}]}),
    ("create", {"calls": [{"path": "memory/get", "id": "me1"}]}),
]


@pytest.mark.parametrize("token", SCOPED)
@pytest.mark.parametrize(
    ("tool", "arguments"), UNJUDGEABLE, ids=lambda x: json.dumps(x, default=str)[:60]
)
def test_what_the_adapter_cannot_judge_is_refused_by_every_scoped_gate(
    monkeypatch: pytest.MonkeyPatch, token: str, tool: str, arguments: Any
) -> None:
    assert refusal(monkeypatch, "dispatch", token, tool, arguments) is not None


@pytest.mark.parametrize("token", SCOPED)
def test_a_legacy_tool_name_is_refused_in_the_dispatch_profile(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """The old tools do not exist under ``dispatch``; a gate must not wave
    their name through on the strength of the legacy tables."""
    for _id, verb, legacy, _tool, _arguments in ROWS:
        if verb in ("get", "search"):
            continue  # a tool of both forms: judged by its arguments
        assert refusal(monkeypatch, "dispatch", token, verb, legacy) is not None, verb


#: ``create`` with a path whose action is not a legacy verb name is judged as
#: the tool's own verb (``put``), on the path's kind: never as a read, never as
#: a delete the token may not do.
@pytest.mark.parametrize(
    "path", ["memory/destroy", "memory/remove", "memory/eval", "memory/Put"]
)
@pytest.mark.parametrize("token", SCOPED)
def test_create_with_an_unknown_action_is_judged_as_a_put(
    monkeypatch: pytest.MonkeyPatch, token: str, path: str
) -> None:
    kind = path.split("/")[0]
    twin = refusal(monkeypatch, "typed", token, "put", {"kind": kind, "text": "x"})
    new = refusal(monkeypatch, "dispatch", token, "create", {"path": path, "text": "x"})
    assert (new is None) == (twin is None)


@pytest.mark.parametrize("token", ["cap-read", "cap-read-memory", "slice-reader"])
def test_create_memory_destroy_is_not_a_read_for_a_read_token(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    assert not _allowed(
        monkeypatch, token, "create", {"path": "memory/destroy", "id": "me1"}
    )


@pytest.mark.parametrize("token", ["cap-write-memory", "cap-write-gripe+read"])
def test_destroy_is_a_delete_a_write_token_for_the_kind_gets_no_other_kind(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    other = "paper" if token == "cap-write-memory" else "memory"
    assert not _allowed(
        monkeypatch, token, "destroy", {"path": f"{other}/delete", "id": "x"}
    )
    assert not _allowed(
        monkeypatch, token, "destroy", {"path": f"{other}/anything", "id": "x"}
    )


@pytest.mark.parametrize("token", SCOPED)
def test_a_flat_kind_never_changes_the_judged_kind(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """The path names the kind; a stray ``kind`` argument cannot make a gate
    judge a kind it may read while another one runs."""
    for tool, path in (("get", "paper/get"), ("create", "paper/put")):
        plain = refusal(
            monkeypatch, "dispatch", token, tool, {"path": path, "id": "x", "text": "x"}
        )
        stray = refusal(
            monkeypatch,
            "dispatch",
            token,
            tool,
            {"path": path, "id": "x", "text": "x", "kind": "skill"},
        )
        assert (stray is None) == (plain is None), (token, path)


@pytest.mark.parametrize("token", SCOPED)
def test_a_path_smuggled_inside_args_is_judged_as_an_argument(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """``args`` stays ``args``: the call is judged as the legacy ``get`` with
    ``args={'path': ...}`` and the path it names is not read as a call."""
    for args in ({"path": "gripe/get"}, {"path": "memory/get", "last": 3}):
        new = refusal(
            monkeypatch,
            "dispatch",
            token,
            "get",
            {"path": "todo/get", "id": "td900", "view": "comments", "args": args},
        )
        old = refusal(
            monkeypatch,
            "typed",
            token,
            "get",
            {"kind": "todo", "id": "td900", "view": "comments", "args": args},
        )
        assert (new is None) == (old is None), (token, args)
    # the slice grants judge exact argument shapes: a path in args is refused
    for scope in ("slice-reader", "slice-triage"):
        if token == scope:
            assert (
                refusal(
                    monkeypatch,
                    "dispatch",
                    token,
                    "get",
                    {
                        "path": "todo/get",
                        "id": "td900",
                        "view": "comments",
                        "args": {"path": "memory/get"},
                    },
                )
                is not None
            )


@pytest.mark.parametrize("token", SCOPED)
def test_help_is_judged_as_the_read_of_its_kind(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    for tool, path, kind in (
        ("get", "memory/?", "memory"),
        ("get", "memory/get?", "memory"),
        ("create", "memory/put?", "memory"),
        ("destroy", "paper/delete?", "paper"),
        ("search", "memory/search?", "memory"),
    ):
        twin = refusal(monkeypatch, "typed", token, "get", {"kind": kind})
        new = refusal(monkeypatch, "dispatch", token, tool, {"path": path})
        assert (new is None) == (twin is None), (token, path)


# ---------------------------------------------------------------- batches

ALLOWED_FOR = {
    # token -> one item it may run, in the new form
    "slice-reader": ("get", {"path": "skill/get", "id": "precis-overview"}),
    "slice-triage": ("get", {"path": "skill/get", "id": "precis-overview"}),
    "cap-read": ("get", {"path": "memory/get", "id": "me1"}),
    "cap-read-memory": ("get", {"path": "memory/get", "id": "me1"}),
    "cap-write-memory": ("create", {"path": "memory/put", "text": "x"}),
    "cap-write-gripe+read": ("get", {"path": "memory/get", "id": "me1"}),
    "personal": ("get", {"path": "gtd/get", "id": "gt1"}),
    "oauth-full": ("get", {"path": "memory/get", "id": "me1"}),
    "oauth-gtd": ("get", {"path": "gtd/get", "id": "gt1"}),
}
#: an item the token may not run, for the same tool
FORBIDDEN_FOR = {
    "slice-reader": {"path": "memory/get", "id": "me1"},
    "slice-triage": {"path": "memory/get", "id": "me1"},
    "cap-read": {"path": "memory/put", "text": "x"},  # wrong tool: unjudgeable
    "cap-read-memory": {"path": "paper/get", "id": "pa1"},
    "cap-write-memory": {"path": "paper/put", "text": "x"},
    "cap-write-gripe+read": {"path": "memory/put", "text": "x"},
    "personal": {"path": "memory/get", "id": "me1"},
    "oauth-full": {"path": "memory/put", "text": "x"},
    "oauth-gtd": {"path": "memory/get", "id": "me1"},
}


@pytest.mark.parametrize("token", sorted(ALLOWED_FOR))
def test_a_batch_is_refused_when_one_item_is(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    tool, good = ALLOWED_FOR[token]
    bad = FORBIDDEN_FOR[token]
    assert refusal(monkeypatch, "dispatch", token, tool, good) is None
    assert refusal(monkeypatch, "dispatch", token, tool, bad) is not None
    assert (
        refusal(monkeypatch, "dispatch", token, tool, {"calls": [good, good]}) is None
    )
    for items in ([good, bad], [bad, good], [good, good, bad, good]):
        assert (
            refusal(monkeypatch, "dispatch", token, tool, {"calls": items}) is not None
        ), (token, items)
    # a batch sent as JSON text is judged the same way: the all-good list is
    # allowed (so the text is read, not refused as unreadable) and one bad
    # item refuses it
    good_text = json.dumps([good, good])
    assert refusal(monkeypatch, "dispatch", token, tool, {"calls": good_text}) is None
    bad_text = json.dumps([good, bad])
    assert (
        refusal(monkeypatch, "dispatch", token, tool, {"calls": bad_text}) is not None
    )


@pytest.mark.parametrize("token", SCOPED)
def test_a_batch_is_judged_item_by_item_as_its_legacy_twins(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """For every token, a mixed batch of the rows of one tool is refused iff
    some row alone is refused."""
    for tool in ("get", "search", "create", "destroy"):
        items = [arguments for _i, _v, _l, t, arguments in ROWS if t == tool]
        alone = [
            refusal(monkeypatch, "dispatch", token, tool, item) is not None
            for item in items
        ]
        batch = refusal(monkeypatch, "dispatch", token, tool, {"calls": items[:20]})
        assert (batch is not None) == any(alone[:20]), (token, tool)


@pytest.mark.parametrize("token", ["slice-reader", "cap-read-memory", "personal"])
def test_a_forbidden_search_among_allowed_ones_refuses_the_batch(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    for forbidden in (
        {"t": "*", "q": "x"},
        {"q": "x"},
        {"t": "memory,paper", "q": "x"},
    ):
        searches = [{"t": "skill", "q": "a"}, forbidden, {"t": "skill", "q": "b"}]
        assert (
            refusal(monkeypatch, "dispatch", token, "search", {"calls": searches})
            is not None
        )


def test_a_triage_batch_with_a_write_reads_the_store_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``scoped_write`` is true when ANY item is a write, so the blocking
    ``fixes`` read runs on a worker thread, not the event loop."""
    seen: dict[str, list[int]] = {"slice": []}

    def spy(request: Any, ctx: Any) -> None:
        seen["slice"].append(threading.get_ident())

    monkeypatch.setattr(server, "_slice_request_refusal", spy)
    mcp = FastMCP("thread-hop")
    ctx = _ctx(TOKENS["slice-triage"])
    monkeypatch.setattr(mcp, "get_context", lambda: ctx)

    async def handler(_request: Any) -> types.ServerResult:
        return types.ServerResult(types.CallToolResult(content=[]))

    mcp._mcp_server.request_handlers[types.CallToolRequest] = handler
    server._install_personal_scope_gate(mcp)
    guarded = mcp._mcp_server.request_handlers[types.CallToolRequest]
    loop_thread = threading.get_ident()

    async def go(name: str, arguments: Any) -> None:
        await guarded(_request(name, arguments))

    asyncio.run(go("get", {"path": "skill/get", "id": "precis-overview"}))
    assert seen["slice"] == [loop_thread]
    seen["slice"].clear()
    asyncio.run(go("create", {"path": "gripe/put", "text": "x"}))
    asyncio.run(
        go(
            "create",
            {"calls": [{"path": "gripe/tag", "id": "gr801", "add": ["x"]}] * 2},
        )
    )
    assert len(seen["slice"]) == 2 and loop_thread not in seen["slice"]


# ----------------------------------------------------------- on the wire
# A real in-memory MCP session; the production guard is installed on the app,
# the host's four tools are registered through the production offload, core's
# verbs are the recording fake. What reaches ``fake`` is what ran.


def _app(
    host: Host, stamps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> FastMCP:
    app = FastMCP("gates-wire")
    register_dispatch_tools(app, host, offload=server._offload_sync)
    server._install_personal_scope_gate(app)
    ctx = _ctx(stamps)
    monkeypatch.setattr(app, "get_context", lambda: ctx)
    return app


def wire(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    token: str,
    *calls: tuple[str, dict[str, Any]],
) -> list[types.CallToolResult]:
    app = _app(host, TOKENS[token], monkeypatch)

    async def go() -> list[types.CallToolResult]:
        async with create_connected_server_and_client_session(app) as session:
            return [await session.call_tool(tool, args) for tool, args in calls]

    return asyncio.run(go())


def test_oracle_source_access_follows_oracle_scope_over_mcp(
    monkeypatch: pytest.MonkeyPatch, fake: FakeCore
) -> None:
    """Whole traditions need Oracle access even in a batch with an allowed read."""
    from precis.data.oracle import TRADITIONS
    from precis.mcpd.kinds.oracle import Oracle

    host = Host(build_dispatch({**STUB_KINDS, "oracle": Oracle}))
    monkeypatch.setattr(host_module, "get_host", lambda: host)
    monkeypatch.setitem(TOKENS, "oracle-reader", _cap("read:oracle"))
    listing = {"path": "package-file/get"}
    source = {**listing, "id": "oracle/stoic.yaml"}
    memory = {"path": "memory/get", "id": "me1"}
    denied = wire(
        host,
        monkeypatch,
        "cap-read-memory",
        ("get", listing),
        ("get", source),
        ("get", {"calls": [memory, source]}),
    )
    assert all(r.isError for r in denied)
    assert not fake.calls
    names, body = wire(
        host, monkeypatch, "oracle-reader", ("get", listing), ("get", source)
    )
    assert not names.isError and "oracle/stoic.yaml" in text_of(names)
    assert not body.isError
    assert text_of(body) == (TRADITIONS / "stoic.yaml").read_text(encoding="utf-8")


def test_install_token_reaches_core_with_every_tool(
    dispatch_server: Host, monkeypatch: pytest.MonkeyPatch, fake: FakeCore
) -> None:
    results = wire(
        dispatch_server,
        monkeypatch,
        "install",
        ("get", {"path": "memory/get", "id": "me1"}),
        ("search", {"t": "memory", "q": "x"}),
        ("create", {"path": "memory/put", "text": "x"}),
        ("create", {"path": "memory/tag", "id": "me1", "add": ["x"]}),
        ("destroy", {"path": "memory/delete", "id": "me1"}),
    )
    assert not any(r.isError for r in results)
    assert fake.verbs == ["get", "search", "put", "tag", "delete"]


@pytest.mark.parametrize(
    ("token", "tool", "arguments", "verb"),
    [
        ("cap-read-memory", "get", {"path": "memory/get", "id": "me1"}, "get"),
        ("cap-read-memory", "search", {"t": "memory", "q": "x"}, "search"),
        ("cap-read", "search", {"q": "x"}, "search"),
        ("cap-write-memory", "create", {"path": "memory/put", "text": "x"}, "put"),
        (
            "cap-write-gripe+read",
            "create",
            {"path": "gripe/put", "text": "x"},
            "put",
        ),
        ("slice-reader", "get", {"path": "skill/get", "id": "precis-overview"}, "get"),
        ("oauth-full", "get", {"path": "memory/get", "id": "me1"}, "get"),
    ],
)
def test_an_allowed_call_reaches_core_as_its_legacy_verb(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    token: str,
    tool: str,
    arguments: dict[str, Any],
    verb: str,
) -> None:
    (result,) = wire(dispatch_server, monkeypatch, token, (tool, arguments))
    assert not result.isError, text_of(result)
    assert fake.verbs == [verb]


@pytest.mark.parametrize(
    ("token", "tool", "arguments"),
    [
        ("cap-read-memory", "get", {"path": "paper/get", "id": "pa1"}),
        ("cap-read-memory", "search", {"t": "*", "q": "x"}),
        ("cap-read-memory", "search", {"t": "memory,paper", "q": "x"}),
        ("cap-read-memory", "search", {"q": "x"}),
        ("cap-read-memory", "create", {"path": "memory/put", "text": "x"}),
        ("cap-read-memory", "destroy", {"path": "memory/delete", "id": "me1"}),
        ("cap-read-memory", "create", {"path": "memory/destroy", "id": "me1"}),
        ("cap-read-memory", "get", {"path": "memory/put", "text": "x"}),
        ("cap-write-memory", "create", {"path": "gripe/put", "text": "x"}),
        ("cap-write-memory", "destroy", {"path": "paper/delete", "id": "pa1"}),
        ("slice-reader", "get", {"path": "memory/get", "id": "me1"}),
        ("slice-reader", "create", {"path": "gripe/put", "text": "x"}),
        ("slice-triage", "destroy", {"path": "gripe/delete", "id": "gr800"}),
        ("personal", "get", {"path": "memory/get", "id": "me1"}),
        ("oauth-none", "get", {"path": "skill/get", "id": "precis-overview"}),
    ],
)
def test_a_refused_call_never_reaches_core(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    token: str,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    (result,) = wire(dispatch_server, monkeypatch, token, (tool, arguments))
    assert result.isError
    assert "[error:" in text_of(result)
    assert fake.calls == []


@pytest.mark.parametrize("token", ["cap-read-memory", "slice-reader", "cap-read"])
def test_a_batch_with_one_forbidden_item_runs_none_of_it(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    token: str,
) -> None:
    good = {"path": "memory/get", "id": "me1"}
    if token == "slice-reader":
        good = {"path": "skill/get", "id": "precis-overview"}
    forbidden = (
        {"path": "memory/put", "text": "x"}
        if token == "cap-read"
        else {"path": "paper/get", "id": "pa1"}
    )
    tool = "get"
    if token == "cap-read":
        # a write sent through the read tool is not a call at all
        items = [good, forbidden]
    else:
        items = [good, forbidden, good]
    (result,) = wire(dispatch_server, monkeypatch, token, (tool, {"calls": items}))
    assert result.isError
    assert fake.calls == []


def test_a_forbidden_write_batch_runs_nothing_even_for_the_allowed_writes(
    dispatch_server: Host, monkeypatch: pytest.MonkeyPatch, fake: FakeCore
) -> None:
    items = [
        {"path": "memory/put", "text": "a"},
        {"path": "memory/put", "text": "b"},
        {"path": "gripe/put", "text": "not allowed"},
    ]
    (result,) = wire(
        dispatch_server, monkeypatch, "cap-write-memory", ("create", {"calls": items})
    )
    assert result.isError
    assert fake.calls == []
    # the same two allowed writes alone do run
    (ok,) = wire(
        dispatch_server,
        monkeypatch,
        "cap-write-memory",
        ("create", {"calls": items[:2]}),
    )
    assert not ok.isError
    assert fake.verbs == ["put", "put"]


def test_a_path_smuggled_inside_args_is_not_run_as_another_call(
    dispatch_server: Host, monkeypatch: pytest.MonkeyPatch, fake: FakeCore
) -> None:
    """The gate lets ``get memory`` through for a ``read:memory`` token; the
    host then refuses the unknown ``args``. Nothing reaches core, and the
    path inside ``args`` is never read as a call."""
    (result,) = wire(
        dispatch_server,
        monkeypatch,
        "cap-read-memory",
        (
            "get",
            {
                "path": "memory/get",
                "id": "me1",
                "args": {"path": "paper/get", "id": "pa1"},
            },
        ),
    )
    assert result.isError
    assert fake.calls == []


def test_extras_reach_core_inside_args_and_the_gate_saw_them_there(
    dispatch_server: Host, monkeypatch: pytest.MonkeyPatch, fake: FakeCore
) -> None:
    """A flat extra a wrapper forwards reaches core folded into ``args``; the
    slice gate judged the same folding (an unknown ``args`` key is refused for
    a bound todo, ``last`` is not)."""
    # the stub's todo kind does not exist: both forms are decided by the gate
    refused = refusal(
        monkeypatch,
        "dispatch",
        "slice-reader",
        "get",
        {"path": "todo/get", "id": "td900", "bogus": 1},
    )
    allowed = refusal(
        monkeypatch,
        "dispatch",
        "slice-reader",
        "get",
        {"path": "todo/get", "id": "td900", "view": "comments", "last": 3},
    )
    assert refused is not None and allowed is None
    assert fake.calls == []


# ----------------------------------------------------------- the call label


def test_the_offload_wrapper_labels_a_call_with_its_legacy_verb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        calllat, "record", lambda verb, kind, view, **kw: seen.append((verb, kind))
    )

    def create(
        arguments: Any,
        ctx: Any = None,
        kind: str | None = None,
        view: str | None = None,
        verb: str | None = None,
    ) -> str:
        return "ok"

    wrapped = server._offload_sync(create)

    async def go() -> None:
        await wrapped(arguments={}, ctx=None, kind="memory", view=None, verb="edit")
        await wrapped(arguments={}, ctx=None, kind="memory", view=None)

    asyncio.run(go())
    assert seen == [("edit", "memory"), ("create", "memory")]


def test_a_function_that_does_not_declare_verb_is_labelled_by_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed tool never reads a ``verb`` kwarg as its label: a client cannot
    choose what the latency log says."""
    seen: list[str] = []
    monkeypatch.setattr(
        calllat, "record", lambda verb, kind, view, **kw: seen.append(verb)
    )

    def put(**kwargs: Any) -> str:
        return "ok"

    wrapped = server._offload_sync(put)
    asyncio.run(wrapped(kind="memory", verb="get"))
    assert seen == ["put"]


# ------------------------------------------------------- the profile text


def test_the_dispatch_instructions_use_the_call_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert server._core_instructions() == texts.INSTRUCTIONS
    assert server._voice_guidance() == texts.VOICE_GUIDANCE
    monkeypatch.setattr(
        "precis.key_memory.instructions", lambda u: "identity", raising=True
    )
    user = cast(Any, SimpleNamespace(is_developer=False))
    assert texts.RESTRICTED_INSTRUCTIONS in server._authenticated_instructions(
        user, None
    )
    developer = cast(Any, SimpleNamespace(is_developer=True))
    assert texts.INSTRUCTIONS in server._authenticated_instructions(developer, None)
    monkeypatch.setattr(server, "_mcp_profile", lambda: "typed")
    assert server._core_instructions() == server._INSTRUCTIONS
    assert server._voice_guidance() == server._VOICE_GUIDANCE


def _runtime_with_files(root: str, kinds: set[str]) -> Any:
    return SimpleNamespace(
        config=SimpleNamespace(root=root, startup_skills=None),
        hub=SimpleNamespace(kinds=kinds, loadabilities={}),
    )


@pytest.mark.parametrize("files", [False, True])
@pytest.mark.parametrize("readonly", [False, True])
def test_the_sandbox_banner_hints_are_in_the_call_form_under_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    files: bool,
    readonly: bool,
) -> None:
    if files:
        (tmp_path / "a.md").write_text("x", encoding="utf-8")
    if readonly:
        monkeypatch.setattr(server.os, "access", lambda *a, **k: False)
    runtime = _runtime_with_files(str(tmp_path), {"markdown", "plaintext"})
    new = server._build_instructions(runtime)
    monkeypatch.setattr(server, "_mcp_profile", lambda: "typed")
    old = server._build_instructions(runtime)
    assert "kind=" in old
    assert "kind=" not in new and "(kind" not in new
    assert 'get {"path": "markdown/get"}' in new or "markdown/put" in new
    assert texts.INSTRUCTIONS in new and server._INSTRUCTIONS in old


def test_the_queue_timeout_names_the_status_skill_in_the_call_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new = server._queue_timeout_message("put", 3.0)
    assert 'get {"path": "skill/get", "id": "precis-status"}' in new
    assert "kind=" not in new
    monkeypatch.setattr(server, "_mcp_profile", lambda: "typed")
    assert (
        'get {"path": "skill/get", "id": "precis-status"}'
        in server._queue_timeout_message("put", 3.0)
    )


# ------------------------------------------------------------- --read-only


def _gate(tool: str) -> tuple[Callable[..., Any], list[Any]]:
    reached: list[Any] = []

    async def fn(arguments: Any, ctx: Any = None) -> str:
        reached.append(arguments)
        return "ran"

    return server._kind_gated_dispatch(tool, fn), reached


def _gated(tool: str, arguments: Any) -> bool:
    """True when the read-only gate let the request through to the tool."""
    gated, reached = _gate(tool)
    result = asyncio.run(gated(arguments, None))
    assert (result == "ran") == bool(reached)
    if result != "ran":
        assert result.isError
    return bool(reached)


#: kinds the sandbox allow-list serves / refuses, by name
SERVED = ["memory", "skill", "gripe", "calc"]
NOT_SERVED = ["paper", "web", "perplexity-research", "email"]


@pytest.mark.parametrize("kind", SERVED)
def test_read_only_serves_a_read_of_an_allowed_kind(kind: str) -> None:
    assert _gated("get", {"path": f"{kind}/get", "id": "x"})
    assert _gated("search", {"t": kind, "q": "x"})


@pytest.mark.parametrize("kind", NOT_SERVED)
def test_read_only_refuses_a_read_of_any_other_kind(kind: str) -> None:
    assert not _gated("get", {"path": f"{kind}/get", "id": "x"})
    assert not _gated("search", {"t": kind, "q": "x"})


@pytest.mark.parametrize(
    "t", [None, "*", "all", "any", "", " ", "memory,paper", ",", 7]
)
def test_read_only_search_needs_every_named_kind_to_be_allowed(t: Any) -> None:
    arguments: dict[str, Any] = {"q": "x"}
    if t is not None:
        arguments["t"] = t
    assert not _gated("search", arguments)


def test_read_only_search_comma_list_of_allowed_kinds_is_served() -> None:
    assert _gated("search", {"t": "memory,skill", "q": "x"})
    assert _gated("search", {"t": "memory, skill", "q": "x"})


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get", {"path": "memory/put", "text": "x"}),
        ("get", {"path": "memory/delete", "id": "me1"}),
        ("get", {"path": "memory/edit", "id": "me1"}),
        ("get", {"path": "memory/tag", "id": "me1", "add": ["x"]}),
        ("get", {"path": "memory/link", "id": "me1", "target": "me2"}),
        ("get", {"id": "me1"}),
        ("get", {"path": "memory"}),
        ("get", {"path": "memory/get/x"}),
        ("get", {"kind": "memory", "id": "me1"}),
        ("get", {"path": ["memory/get"]}),
        ("search", {"path": "memory/get", "q": "x"}),
        ("get", {"calls": []}),
        ("get", {"calls": "nope"}),
        ("get", {"calls": [1]}),
        ("create", {"path": "memory/put", "text": "x"}),
        ("create", {"path": "memory/get", "id": "me1"}),
        ("destroy", {"path": "memory/delete", "id": "me1"}),
        ("put", {"kind": "memory", "text": "x"}),
        ("unknown", {"path": "memory/get"}),
    ],
)
def test_read_only_refuses_what_is_not_a_read_it_can_judge(
    tool: str, arguments: Any
) -> None:
    assert not _gated(tool, arguments)


def test_read_only_refuses_a_batch_with_one_outside_kind() -> None:
    good = {"path": "memory/get", "id": "me1"}
    assert _gated("get", {"calls": [good, good]})
    for items in (
        [good, {"path": "paper/get", "id": "pa1"}],
        [{"path": "paper/get", "id": "pa1"}, good],
        [good, good, {"path": "memory/put", "text": "x"}],
    ):
        assert not _gated("get", {"calls": items})
    assert not _gated(
        "search",
        {"calls": [{"t": "memory", "q": "a"}, {"q": "b"}, {"t": "memory", "q": "c"}]},
    )
    assert _gated("search", {"calls": [{"t": "memory", "q": "a"}] * 2})


def test_read_only_help_is_judged_as_the_read_of_its_kind() -> None:
    assert _gated("get", {"path": "memory/?"})
    assert _gated("get", {"path": "memory/get?"})
    assert _gated("search", {"path": "memory/search?"})
    assert not _gated("get", {"path": "paper/?"})
    # fail closed: no kind to judge, so no kind the gate may serve
    assert not _gated("get", {"path": "?"})
    assert not _gated("search", {"path": "search?"})


@pytest.mark.parametrize("kind", SERVED + NOT_SERVED + ["memory,skill", "memory,paper"])
def test_read_only_decides_as_the_legacy_gate_does(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def old_fn(**kwargs: Any) -> str:
        return "ran"

    for verb in ("get", "search"):
        old = asyncio.run(server._kind_gated(verb, old_fn)(kind=kind))
        arguments = {"path": f"{kind}/get", "id": "x"} if verb == "get" else {"t": kind}
        if verb == "get" and "," in kind:
            continue  # a comma list is a search-only shape in the new form
        assert _gated(verb, arguments) == (old == "ran"), (verb, kind)


def test_read_only_follows_the_bridge_kind_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, "paper,skill")
    assert _gated("get", {"path": "paper/get", "id": "x"})
    assert _gated("search", {"t": "paper,skill", "q": "x"})
    assert not _gated("get", {"path": "memory/get", "id": "x"})
    assert not _gated("search", {"t": "paper,job", "q": "x"})
    assert not _gated("search", {"q": "x"})


def _read_only_app(host: Host) -> FastMCP:
    app = FastMCP("read-only-wire")
    register_dispatch_tools(app, host, offload=server._offload_sync)
    server._restrict_to_read_verbs(app)
    return app


def test_read_only_dispatch_serve_has_no_create_and_gates_the_rest(
    dispatch_server: Host, fake: FakeCore
) -> None:
    app = _read_only_app(dispatch_server)
    assert {t.name for t in app._tool_manager.list_tools()} == {"get", "search"}

    async def go() -> list[types.CallToolResult]:
        async with create_connected_server_and_client_session(app) as session:
            return [
                await session.call_tool("get", {"path": "memory/get", "id": "me1"}),
                await session.call_tool("search", {"t": "memory", "q": "x"}),
                await session.call_tool("create", {"path": "memory/put", "text": "x"}),
                await session.call_tool(
                    "destroy", {"path": "memory/delete", "id": "x"}
                ),
                await session.call_tool("get", {"path": "memory/put", "text": "x"}),
                await session.call_tool("get", {"path": "paper/get", "id": "pa1"}),
                await session.call_tool("search", {"q": "x"}),
                await session.call_tool("search", {"t": "*", "q": "x"}),
                await session.call_tool(
                    "get",
                    {
                        "calls": [{"path": "memory/get", "id": "a"}]
                        + [{"path": "paper/get", "id": "b"}]
                    },
                ),
            ]

    results = asyncio.run(go())
    assert [bool(r.isError) for r in results] == [
        False,
        False,
        True,
        True,
        True,
        True,
        True,
        True,
        True,
    ]
    assert "Unknown tool" in text_of(results[2])
    assert fake.verbs == ["get", "search"]


def test_read_only_refuses_the_command_profile_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_mcp_profile", lambda: "command")
    with pytest.raises(ValueError, match="typed profile"):
        server._restrict_to_read_verbs(FastMCP("x"))


# ------------------------------------------------------------- the profile


def test_the_dispatch_profile_registers_the_four_tools_in_a_fresh_server(
    dispatch_server: Host,
) -> None:
    app = FastMCP("profile")
    register_dispatch_tools(app, dispatch_server, offload=server._offload_sync)
    assert [t.name for t in app._tool_manager.list_tools()] == [
        "get",
        "search",
        "create",
        "destroy",
    ]


def test_serve_takes_a_profile_option(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.cli.main import _build_parser

    parser = _build_parser(("serve",))
    assert parser.parse_args(["serve"]).profile is None
    for profile in ("typed", "command", "dispatch"):
        assert parser.parse_args(["serve", "--profile", profile]).profile == profile
    with pytest.raises(SystemExit):
        parser.parse_args(["serve", "--profile", "other"])
