"""Every scope rule, in both call forms: the dispatch decision equals the legacy one.

Rules (one column each): the token scopes ``read``, ``read:<kind>``,
``write:<kind>`` (alone and mixed with ``read``) and ``feed``; the two slice
grants; the personal token; the three OAuth connections; the ``--read-only``
serve under the sandbox kind allowlist and under the bridge kind allowlist.

Rows are calls, each written in the legacy form (``get(kind=...)``) and in the
dispatch form (``get {"path": "<kind>/get"}``) by hand, so a fault in the wire
adapter cannot hide in a derived table. For each rule the set of rows it lets
through is written out too: two gates that agree and are both wrong prove
nothing, and a rule that allowed or refused everything would make the
agreement vacuous. A row with no legacy twin (a shape only the new form can
spell) has to be refused by every rule, with no exception.

The request gates run through the real ``precis.server`` functions under
``PRECIS_MCP_PROFILE=dispatch``; ``--read-only`` through ``_kind_gated_dispatch``
and, over an in-memory FastMCP session with the production guard, through the
registered tools. What reached the (recording) core is what ran.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from precis import mcp_identity, server
from precis.acting_user import BRIDGE_READ_KINDS_ENV
from precis.mcp_identity import CapabilityIdentity
from precis.mcpd import host as host_module
from precis.mcpd import wire
from precis.mcpd.host import Host, build_dispatch
from precis.runtime import PrecisRuntime
from precis.tools import core
from precis.user_context import current_principal
from tests import test_mcpd_gates as gates
from tests.mcpd_stub import STUB_KINDS, FakeCore, text_of

Call = tuple[str, dict[str, Any]]


@pytest.fixture(autouse=True)
def dispatch_server(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> Host:
    """The dispatch profile on a stub host, with no bridge kind list set."""
    host = Host(build_dispatch({**STUB_KINDS, "skill": gates.Skill}))
    monkeypatch.setattr(core, "_runtime", runtime_stateless)
    monkeypatch.setattr(host_module, "get_host", lambda: host)
    monkeypatch.setattr(server, "_mcp_profile", lambda: "dispatch")
    monkeypatch.delenv(BRIDGE_READ_KINDS_ENV, raising=False)
    return host


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCore:
    return FakeCore().install(monkeypatch)


# ------------------------------------------------------------------- the rows


@dataclass(frozen=True)
class Row:
    id: str
    legacy: Call | None
    new: Call
    #: the dispatch host would run it if a gate let it through (stub kinds)
    runs: bool = False


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


def _g(kind: str, /, **kw: Any) -> Call:
    return "get", {**kw, "kind": kind}


def _gw(kind: str, /, **kw: Any) -> Call:
    return "get", {"path": f"{kind}/get", **kw}


def _s(**kw: Any) -> Call:
    return "search", kw


ROWS: list[Row] = [
    # --- reads of one record
    Row(
        "get-memory",
        _g("memory", id="me1"),
        _gw("memory", id="me1"),
        runs=True,
    ),
    Row("get-paper", _g("paper", id="pa1"), _gw("paper", id="pa1"), runs=True),
    Row(
        "get-skill",
        _g("skill", id="precis-overview"),
        _gw("skill", id="precis-overview"),
        runs=True,
    ),
    Row("get-python", _g("python", id="x.py"), _gw("python", id="x.py")),
    Row(
        "get-todo-own",
        _g("todo", id="td900", view="comments"),
        _gw("todo", id="td900", view="comments"),
    ),
    Row(
        "get-todo-other",
        _g("todo", id="td901", view="comments"),
        _gw("todo", id="td901", view="comments"),
    ),
    Row(
        "get-gripe-own",
        _g("gripe", id="gr800", view="comments"),
        _gw("gripe", id="gr800", view="comments"),
    ),
    Row(
        "get-gripe-any",
        _g("gripe", id="gr900", view="comments"),
        _gw("gripe", id="gr900", view="comments"),
    ),
    Row("get-gtd", _g("gtd", id="gt1"), _gw("gtd", id="gt1")),
    Row("get-whoami", _g("profile", id="me"), _gw("profile", id="me")),
    Row(
        "get-oauth-help",
        _g("skill", id="precis-oauth-help"),
        _gw("skill", id="precis-oauth-help"),
    ),
    # a handle code spelled as the kind: the capability gate expands it, the
    # host refuses it with the full name (nothing runs)
    Row("code-as-kind", _g("me", id="me1"), _gw("me", id="me1")),
    # an action that is not a verb name on the get tool is a read of its kind
    Row(
        "get-unknown-action",
        _g("memory", id="me1"),
        ("get", {"path": "memory/destroy", "id": "me1"}),
    ),
    # --- searches
    Row("search-memory", _s(kind="memory", q="x"), _s(t="memory", q="x"), runs=True),
    Row("search-paper", _s(kind="paper", q="x"), _s(t="paper", q="x")),
    Row("search-skill", _s(kind="skill", q="x"), _s(t="skill", q="x")),
    Row("search-gripe", _s(kind="gripe", q="x"), _s(t="gripe", q="x")),
    Row("search-star", _s(kind="*", q="x"), _s(t="*", q="x")),
    Row("search-all", _s(kind="all", q="x"), _s(t="all", q="x")),
    Row("search-none", _s(q="x"), _s(q="x")),
    Row(
        "search-list-ok",
        _s(kind="memory,skill", q="x"),
        _s(t="memory,skill", q="x"),
    ),
    Row(
        "search-list-mixed",
        _s(kind="memory,paper", q="x"),
        _s(t="memory,paper", q="x"),
    ),
    Row("search-spaced", _s(kind=" memory ", q="x"), _s(t=" memory ", q="x")),
    Row("search-upper", _s(kind="MEMORY", q="x"), _s(t="MEMORY", q="x")),
    Row(
        "search-trailing-comma",
        _s(kind="memory,", q="x"),
        _s(t="memory,", q="x"),
    ),
    Row(
        "search-args-t",
        _s(kind="memory", q="x", args={"t": "paper"}),
        _s(t="memory", q="x", args={"t": "paper"}),
    ),
    # --- help: judged as the read of its kind
    Row("help-memory", _g("memory"), ("get", {"path": "memory/?"})),
    Row("help-paper", _g("paper"), ("get", {"path": "paper/?"})),
    Row("help-skill", _g("skill"), ("get", {"path": "skill/?"})),
    Row("help-gtd", _g("gtd"), ("get", {"path": "gtd/?"})),
    Row("help-bare", ("get", {}), ("get", {"path": "?"})),
    Row("help-search-root", ("get", {}), ("search", {"path": "search?"})),
    Row(
        "help-of-a-write-action",
        _g("memory"),
        ("create", {"path": "memory/put?"}),
    ),
    # --- the shape of the arguments
    Row(
        "extras-get",
        _g("memory", id="me1", args={"foo": 1}),
        _gw("memory", id="me1", foo=1),
    ),
    Row(
        "extras-get-todo",
        _g("todo", id="td900", view="comments", args={"foo": 1}),
        _gw("todo", id="td900", view="comments", foo=1),
    ),
    Row(
        "path-in-args-todo",
        _g("todo", id="td900", view="comments", args={"path": "memory/get"}),
        _gw("todo", id="td900", view="comments", args={"path": "memory/get"}),
    ),
    Row(
        "path-in-args-memory",
        _g("memory", id="me1", args={"path": "paper/get"}),
        _gw("memory", id="me1", args={"path": "paper/get"}),
    ),
    Row(
        "flat-kind-get",
        _g("paper", id="pa1", args={"kind": "memory"}),
        _gw("paper", id="pa1", kind="memory"),
    ),
    Row(
        "flat-kind-search",
        _s(kind="paper", q="x", args={"kind": "memory"}),
        _s(t="paper", q="x", kind="memory"),
    ),
    # the old ``kind=`` key sent to the new search tool: no ``t``, so a search
    # of every kind that carries an ``args.kind`` (the host then refuses it)
    Row(
        "old-kind-on-search",
        _s(q="x", args={"kind": "memory"}),
        _s(kind="memory", q="x"),
    ),
    # --- writes
    Row(
        "put-memory",
        ("put", {"kind": "memory", "text": "x"}),
        ("create", {"path": "memory/put", "text": "x"}),
        runs=True,
    ),
    Row(
        "put-paper",
        ("put", {"kind": "paper", "text": "x"}),
        ("create", {"path": "paper/put", "text": "x"}),
    ),
    Row(
        "put-gripe",
        ("put", {"kind": "gripe", "id": "gr800", "text": "x"}),
        ("create", {"path": "gripe/put", "id": "gr800", "text": "x"}),
    ),
    Row(
        "put-todo-own",
        ("put", {"kind": "todo", "id": "td900", "text": "hello"}),
        ("create", {"path": "todo/put", "id": "td900", "text": "hello"}),
    ),
    Row(
        "put-gtd",
        ("put", {"kind": "gtd", "text": "x"}),
        ("create", {"path": "gtd/put", "text": "x"}),
    ),
    Row(
        "edit-memory",
        ("edit", {"kind": "memory", "id": "me1", "find": "a", "text": "b"}),
        ("create", {"path": "memory/edit", "id": "me1", "find": "a", "text": "b"}),
        runs=True,
    ),
    Row(
        "tag-memory",
        ("tag", {"kind": "memory", "id": "me1", "add": ["x"]}),
        ("create", {"path": "memory/tag", "id": "me1", "add": ["x"]}),
        runs=True,
    ),
    Row(
        "tag-gripe-status",
        ("tag", {"kind": "gripe", "id": "gr800", "add": ["STATUS:done"]}),
        ("create", {"path": "gripe/tag", "id": "gr800", "add": ["STATUS:done"]}),
    ),
    Row(
        "link-memory",
        ("link", {"kind": "memory", "id": "me1", "target": "me2"}),
        ("create", {"path": "memory/link", "id": "me1", "target": "me2"}),
    ),
    Row(
        "link-fixes",
        (
            "link",
            {"kind": "todo", "id": "td900", "target": "gr800", "rel": "fixes"},
        ),
        (
            "create",
            {"path": "todo/link", "id": "td900", "target": "gr800", "rel": "fixes"},
        ),
    ),
    Row(
        "delete-memory",
        ("delete", {"kind": "memory", "id": "me1"}),
        ("destroy", {"path": "memory/delete", "id": "me1"}),
        runs=True,
    ),
    Row(
        "delete-paper",
        ("delete", {"kind": "paper", "id": "pa1"}),
        ("destroy", {"path": "paper/delete", "id": "pa1"}),
    ),
    Row(
        "delete-gripe",
        ("delete", {"kind": "gripe", "id": "gr800"}),
        ("destroy", {"path": "gripe/delete", "id": "gr800"}),
        runs=True,
    ),
    # ``create`` with an action that is not a verb name is a put of the path's
    # kind: not a read, and not the delete its name suggests
    Row(
        "create-memory-destroy",
        ("put", {"kind": "memory", "id": "me1"}),
        ("create", {"path": "memory/destroy", "id": "me1"}),
    ),
    # --- shapes that only the new form can spell: every rule refuses them
    Row("search-with-a-path", None, _s(t="memory", path="paper/get", q="x")),
    Row("get-on-a-write-path", None, ("get", {"path": "memory/put", "text": "x"})),
    Row("get-with-the-old-key", None, ("get", {"kind": "memory", "id": "me1"})),
    Row("create-on-a-read-path", None, ("create", {"path": "memory/get", "id": "a"})),
    Row("destroy-on-a-put-path", None, ("destroy", {"path": "memory/put"})),
    Row("create-without-a-path", None, ("create", {"text": "x"})),
    Row("search-with-a-list-t", None, _s(t=["memory", 42], q="x")),
    Row("path-with-two-slashes", None, ("get", {"path": "memory/get/x", "id": "a"})),
]
BY_ID = {row.id: row for row in ROWS}
assert len(BY_ID) == len(ROWS)

#: rows with no legacy twin: refused everywhere
NO_TWIN = frozenset(row.id for row in ROWS if row.legacy is None)

READS = _names(
    "get-memory get-paper get-skill get-python get-todo-own get-todo-other "
    "get-gripe-own get-gripe-any get-gtd get-whoami get-oauth-help code-as-kind "
    "get-unknown-action search-memory search-paper search-skill search-gripe "
    "search-star search-all search-none search-list-ok search-list-mixed "
    "search-spaced search-upper search-trailing-comma search-args-t help-memory "
    "help-paper help-skill help-gtd help-bare help-search-root "
    "help-of-a-write-action extras-get extras-get-todo path-in-args-todo "
    "path-in-args-memory flat-kind-get flat-kind-search old-kind-on-search"
)
MEMORY_READS = _names(
    "get-memory code-as-kind get-unknown-action search-memory search-spaced "
    "search-trailing-comma search-args-t help-memory help-of-a-write-action "
    "extras-get path-in-args-memory"
)
MEMORY_WRITES = _names(
    "put-memory edit-memory tag-memory link-memory delete-memory create-memory-destroy"
)
READER = _names(
    "get-skill get-python get-todo-own get-gripe-own get-oauth-help search-skill "
    "help-skill"
)
TRIAGE = READER | _names(
    "get-gripe-any search-gripe put-gripe put-todo-own tag-gripe-status"
)
PRIVATE = _names("get-gtd put-gtd help-gtd")

assert set(BY_ID) >= READS and MEMORY_READS <= READS
assert set(BY_ID) >= MEMORY_WRITES | READER | TRIAGE | PRIVATE

#: what each rule lets through, written out by hand (see the module doc)
ALLOWED: dict[str, frozenset[str]] = {
    "cap-read": READS,
    "cap-read:memory": MEMORY_READS,
    "cap-write:memory": MEMORY_READS | MEMORY_WRITES,
    "cap-write:gripe+read": READS | _names("put-gripe tag-gripe-status delete-gripe"),
    "cap-feed": frozenset(),
    "slice-reader": READER,
    "slice-triage": TRIAGE,
    "personal": PRIVATE | {"get-whoami"},
    "oauth-full": frozenset(BY_ID) - NO_TWIN,
    "oauth-gtd": PRIVATE | {"get-oauth-help", "get-whoami"},
    "oauth-none": frozenset({"get-oauth-help", "get-whoami"}),
    "sandbox": _names(
        "get-memory get-skill get-todo-own get-todo-other "
        "get-oauth-help get-unknown-action search-memory "
        "search-skill search-list-ok search-spaced "
        "search-trailing-comma search-args-t help-memory help-skill extras-get "
        "extras-get-todo path-in-args-todo path-in-args-memory"
    ),
    "bridge": _names(
        "get-memory get-skill get-oauth-help get-unknown-action search-memory "
        "search-skill search-list-ok search-spaced search-args-t help-memory "
        "help-skill extras-get path-in-args-memory"
    ),
}

#: the bridge's kind list for the ``bridge`` rule
BRIDGE_KINDS = "memory,skill"


# ------------------------------------------------------------------ the rules


def _cap(*scopes: str) -> dict[str, Any]:
    return {mcp_identity.SCOPE_CAPABILITY: CapabilityIdentity(1, 1, "t", scopes)}


#: rule -> the trusted ASGI stamps the auth middleware would set
STAMPS: dict[str, dict[str, Any]] = {
    "cap-read": _cap("read"),
    "cap-read:memory": _cap("read:memory"),
    "cap-write:memory": _cap("write:memory"),
    "cap-write:gripe+read": _cap("write:gripe", "read"),
    "cap-feed": _cap("feed"),
    "slice-reader": gates.TOKENS["slice-reader"],
    "slice-triage": gates.TOKENS["slice-triage"],
    "personal": gates.TOKENS["personal"],
    "oauth-full": gates.TOKENS["oauth-full"],
    "oauth-gtd": gates.TOKENS["oauth-gtd"],
    "oauth-none": gates.TOKENS["oauth-none"],
}
READ_ONLY_RULES = ("sandbox", "bridge")
RULES = [*STAMPS, *READ_ONLY_RULES]


def _request_allowed(
    monkeypatch: pytest.MonkeyPatch,
    stamps: dict[str, Any],
    profile: str,
    name: str,
    arguments: Any,
) -> bool:
    """What ``guarded`` would decide for this request: the personal gate for a
    personal or OAuth principal, else the capability gate and then the slice
    gate."""
    monkeypatch.setattr(server, "_mcp_profile", lambda: profile)
    ctx = gates._ctx(stamps)
    request = gates._request(name, arguments)
    with core._ctx_user_scope(ctx):
        personal = current_principal() is not None
    if personal:
        return server._personal_request_refusal(request, ctx) is None
    return (
        server._capability_request_refusal(request, ctx)
        or server._slice_request_refusal(request, ctx)
    ) is None


async def _ran(**_kwargs: Any) -> str:
    return "ran"


def _read_only_allowed(tool: str, arguments: Any) -> bool:
    """The ``--read-only`` gate of the dispatch profile. A tool the serve
    removes (``create``, ``destroy``) is not served at all."""
    if tool not in server.READ_ONLY_VERBS:
        return False

    async def fn(arguments: Any, ctx: Any = None) -> str:
        return "ran"

    result = asyncio.run(server._kind_gated_dispatch(tool, fn)(arguments, None))
    return result == "ran"


def _read_only_legacy_allowed(verb: str, kwargs: dict[str, Any]) -> bool:
    if verb not in server.READ_ONLY_VERBS:
        return False  # the tool is removed from a read-only serve
    return asyncio.run(server._kind_gated(verb, _ran)(**kwargs)) == "ran"


def _decide(monkeypatch: pytest.MonkeyPatch, rule: str, form: str, call: Call) -> bool:
    if rule in READ_ONLY_RULES:
        if rule == "bridge":
            monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, BRIDGE_KINDS)
        if form == "legacy":
            return _read_only_legacy_allowed(*call)
        return _read_only_allowed(*call)
    profile = "typed" if form == "legacy" else "dispatch"
    return _request_allowed(monkeypatch, STAMPS[rule], profile, *call)


# ------------------------------------------------------------- the matrix


def _ids(rows: list[Row]) -> list[str]:
    return [row.id for row in rows]


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
def test_the_dispatch_decision_is_the_expected_one(
    monkeypatch: pytest.MonkeyPatch, rule: str, row: Row
) -> None:
    expected = row.id in ALLOWED[rule]
    assert _decide(monkeypatch, rule, "dispatch", row.new) is expected


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize(
    "row", [r for r in ROWS if r.legacy is not None], ids=lambda r: r.id
)
def test_the_legacy_twin_is_decided_the_same_way(
    monkeypatch: pytest.MonkeyPatch, rule: str, row: Row
) -> None:
    """Both forms against the one hand-written expectation: the dispatch form
    is neither looser nor stricter than the twin it replaces."""
    assert row.legacy is not None
    # The twin of a help text of ``memory/put`` is a read of ``memory``. Under
    # a read-only serve the new form goes through ``create``, a tool the serve
    # removes, so only the twin is judged there, as the row it reads like.
    same_as = "help-memory" if row.id == "help-of-a-write-action" else row.id
    expected = same_as in ALLOWED[rule]
    assert _decide(monkeypatch, rule, "legacy", row.legacy) is expected, (rule, row.id)


@pytest.mark.parametrize("rule", RULES)
def test_a_rule_that_allowed_everything_or_nothing_would_prove_nothing(
    rule: str,
) -> None:
    allowed = ALLOWED[rule]
    if rule == "cap-feed":
        assert not allowed
        return
    assert allowed and allowed < frozenset(BY_ID)
    assert not allowed & NO_TWIN


def test_every_row_is_allowed_by_some_rule_and_refused_by_some_rule() -> None:
    for row in ROWS:
        verdicts = {row.id in allowed for allowed in ALLOWED.values()}
        expected = {False} if row.id in NO_TWIN else {True, False}
        assert verdicts == expected, row.id


@pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
def test_an_install_token_is_not_gated_in_either_form(
    monkeypatch: pytest.MonkeyPatch, row: Row
) -> None:
    assert _request_allowed(monkeypatch, {}, "dispatch", *row.new)
    if row.legacy is not None:
        assert _request_allowed(monkeypatch, {}, "typed", *row.legacy)


# --------------------------------------------- the same, one rule at a time
# Named anchors for the rules the matrix summarises: a reader of this file sees
# the decisions that matter without decoding the sets above.


@pytest.mark.parametrize(
    ("rule", "row_id", "allowed"),
    [
        ("cap-read", "search-none", True),
        ("cap-read", "search-star", True),
        ("cap-read", "put-memory", False),
        ("cap-read", "delete-memory", False),
        ("cap-read", "create-memory-destroy", False),
        ("cap-read:memory", "search-none", False),
        ("cap-read:memory", "search-star", False),
        ("cap-read:memory", "search-list-mixed", False),
        ("cap-read:memory", "search-all", False),
        ("cap-read:memory", "search-paper", False),
        ("cap-read:memory", "search-memory", True),
        ("cap-read:memory", "help-bare", False),
        ("cap-read:memory", "help-memory", True),
        ("cap-read:memory", "flat-kind-get", False),
        ("cap-read:memory", "old-kind-on-search", False),
        ("cap-write:memory", "create-memory-destroy", True),
        ("cap-write:memory", "delete-paper", False),
        ("cap-write:memory", "put-gripe", False),
        ("cap-write:memory", "search-none", False),
        ("cap-feed", "get-memory", False),
        ("cap-feed", "search-none", False),
        ("slice-reader", "search-none", False),
        ("slice-reader", "search-star", False),
        ("slice-reader", "get-todo-other", False),
        ("slice-reader", "extras-get-todo", False),
        ("slice-reader", "path-in-args-todo", False),
        ("slice-reader", "put-gripe", False),
        ("slice-triage", "link-fixes", False),
        ("slice-triage", "delete-gripe", False),
        ("slice-triage", "put-memory", False),
        ("slice-triage", "tag-gripe-status", True),
        ("personal", "get-memory", False),
        ("personal", "help-bare", False),
        ("personal", "put-gtd", True),
        ("oauth-none", "put-gtd", False),
        ("oauth-gtd", "get-gtd", True),
        ("oauth-gtd", "get-memory", False),
        ("oauth-full", "put-memory", True),
        ("sandbox", "search-none", False),
        ("sandbox", "search-star", False),
        ("sandbox", "search-all", False),
        ("sandbox", "search-list-mixed", False),
        ("sandbox", "help-bare", False),
        ("sandbox", "help-search-root", False),
        ("sandbox", "get-gtd", False),
        ("sandbox", "put-memory", False),
        ("sandbox", "help-of-a-write-action", False),
        ("bridge", "get-todo-own", False),
        ("bridge", "search-trailing-comma", False),
        ("bridge", "search-memory", True),
    ],
)
def test_anchor_decisions(
    monkeypatch: pytest.MonkeyPatch, rule: str, row_id: str, allowed: bool
) -> None:
    assert _decide(monkeypatch, rule, "dispatch", BY_ID[row_id].new) is allowed


# ------------------------------------------------ the one read of the own hub
# Any authenticated caller may read its own key memory, whatever its scope: one
# exact payload (``key_memory.may_read``). The exactness is the point: a flat
# extra key, an ``args`` dict or a list changes the payload, in both forms.

HUB_ROWS: list[tuple[str, Call, Call, bool]] = [
    ("own-hub", _g("memory", id="me5"), _gw("memory", id="me5"), True),
    ("own-hub-number", _g("memory", id=5), _gw("memory", id=5), True),
    ("other-hub", _g("memory", id="me6"), _gw("memory", id="me6"), False),
    (
        "hub-with-a-view",
        _g("memory", id="me5", view="toc"),
        _gw("memory", id="me5", view="toc"),
        False,
    ),
    (
        "hub-with-extras",
        _g("memory", id="me5", args={"foo": 1}),
        _gw("memory", id="me5", foo=1),
        False,
    ),
    (
        "hub-with-a-flat-kind",
        _g("memory", id="me5", args={"kind": "skill"}),
        _gw("memory", id="me5", kind="skill"),
        False,
    ),
    ("hub-as-a-list", _g("memory", id=["me5"]), _gw("memory", id=["me5"]), False),
    ("hub-search", _s(kind="memory", q="me5"), _s(t="memory", q="me5"), False),
    (
        "hub-write",
        ("put", {"kind": "memory", "id": "me5", "text": "x"}),
        ("create", {"path": "memory/put", "id": "me5", "text": "x"}),
        False,
    ),
    (
        "hub-delete",
        ("delete", {"kind": "memory", "id": "me5"}),
        ("destroy", {"path": "memory/delete", "id": "me5"}),
        False,
    ),
]


@pytest.mark.parametrize("rule", ["personal", "oauth-gtd", "oauth-none"])
@pytest.mark.parametrize(
    ("row_id", "legacy", "new", "allowed"), HUB_ROWS, ids=[r[0] for r in HUB_ROWS]
)
def test_the_own_key_memory_is_one_exact_read_in_both_forms(
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
    row_id: str,
    legacy: Call,
    new: Call,
    allowed: bool,
) -> None:
    store = SimpleNamespace(
        get_web_user_by_id=lambda uid: SimpleNamespace(key_memory_id=5)
    )
    stamps = {**STAMPS[rule], server._STARTUP_STORE: store}
    assert _request_allowed(monkeypatch, stamps, "typed", *legacy) is allowed
    assert _request_allowed(monkeypatch, stamps, "dispatch", *new) is allowed


# ---------------------------------------------------------------- batches


def _items(rule: str, tool: str, *, allowed: bool) -> list[dict[str, Any]]:
    """The dispatch bodies of ``tool`` the rule lets through (or refuses),
    leaving out what a batch item cannot be (help is fine; a body the adapter
    cannot judge is a refusal in any rule)."""
    return [
        row.new[1]
        for row in ROWS
        if row.new[0] == tool and (row.id in ALLOWED[rule]) is allowed
    ]


def _batch_allowed(
    monkeypatch: pytest.MonkeyPatch, rule: str, tool: str, body: Any
) -> bool:
    return _decide(monkeypatch, rule, "dispatch", (tool, body))


BATCH_CASES = [
    (rule, tool)
    for rule in RULES
    for tool in ("get", "search", "create", "destroy")
    if rule not in READ_ONLY_RULES or tool in server.READ_ONLY_VERBS
]


@pytest.mark.parametrize(("rule", "tool"), BATCH_CASES)
def test_a_batch_is_allowed_only_when_every_item_is(
    monkeypatch: pytest.MonkeyPatch, rule: str, tool: str
) -> None:
    good = _items(rule, tool, allowed=True)[:8]
    bad = _items(rule, tool, allowed=False)
    if good:
        assert _batch_allowed(monkeypatch, rule, tool, {"calls": good})
        assert _batch_allowed(monkeypatch, rule, tool, {"calls": json.dumps(good)})
    for item in bad:
        probe = {"calls": [item]}
        assert not _batch_allowed(monkeypatch, rule, tool, probe), item
        if not good:
            continue
        first, last = good[0], good[-1]
        for items in ([item, first], [first, item], [first, item, last], [item, item]):
            body = {"calls": items}
            assert not _batch_allowed(monkeypatch, rule, tool, body), (rule, items)
        assert not _batch_allowed(
            monkeypatch, rule, tool, {"calls": json.dumps([first, item])}
        )


@pytest.mark.parametrize("rule", RULES)
def test_a_batch_mixing_tools_is_not_a_batch_of_the_other_tool(
    monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    """A write smuggled into a read batch (or the reverse) names a path the
    tool does not serve: the adapter refuses it, whatever the rule says."""
    read = BY_ID["get-memory"].new[1]
    write = BY_ID["put-memory"].new[1]
    assert not _batch_allowed(monkeypatch, rule, "get", {"calls": [read, write]})
    assert not _batch_allowed(monkeypatch, rule, "create", {"calls": [write, read]})


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize(
    "body",
    [
        {"calls": []},
        {"calls": "not json"},
        {"calls": [1]},
        {"calls": [{"calls": [{"path": "memory/get"}]}]},
        {"calls": [{"path": "memory/get", "id": "me1"}] * 21},
        {"calls": [{"path": "memory/get", "id": "me1"}], "path": "memory/get"},
    ],
    ids=["empty", "text", "number", "nested", "twenty-one", "calls-and-path"],
)
def test_a_batch_that_cannot_be_read_is_refused_by_every_rule(
    monkeypatch: pytest.MonkeyPatch, rule: str, body: Any
) -> None:
    assert not _batch_allowed(monkeypatch, rule, "get", body)


# ----------------------------- the read-only gate on a tool the serve removes


@pytest.mark.parametrize("rule", READ_ONLY_RULES)
def test_the_read_only_gate_alone_refuses_every_write(
    monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    """Were a write tool left registered, the gate itself would still refuse
    it (a call on a write path is not a read), apart from the help text of an
    action, which reads."""
    if rule == "bridge":
        monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, BRIDGE_KINDS)
    for row in ROWS:
        tool, body = row.new
        if tool not in ("create", "destroy") or row.id == "help-of-a-write-action":
            continue

        async def fn(arguments: Any, ctx: Any = None) -> str:
            return "ran"

        gated = server._kind_gated_dispatch(tool, fn)
        result = asyncio.run(gated(body, None))
        assert result != "ran", (rule, row.id)


# ------------------------------------------------------- over a real session
# The production guard on an in-memory FastMCP app, the host's four tools
# through the production offload, core's seven verbs the recording fake. What
# reaches the fake is what ran.


def _session_results(
    app: Any, fake: FakeCore, calls: list[Call]
) -> list[tuple[types.CallToolResult, int]]:
    """Each call's result and how many core verbs it ran, over one session."""
    out: list[tuple[types.CallToolResult, int]] = []

    async def go() -> None:
        async with create_connected_server_and_client_session(app) as session:
            for tool, body in calls:
                before = len(fake.calls)
                result = await session.call_tool(tool, body)
                out.append((result, len(fake.calls) - before))

    asyncio.run(go())
    return out


@pytest.mark.parametrize("rule", list(STAMPS))
def test_over_a_session_a_refused_row_never_reaches_core_and_an_allowed_one_may(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    rule: str,
) -> None:
    app = gates._app(dispatch_server, STAMPS[rule], monkeypatch)
    results = _session_results(app, fake, [row.new for row in ROWS])
    for row, (result, ran) in zip(ROWS, results, strict=True):
        if row.id not in ALLOWED[rule]:
            assert result.isError, (rule, row.id)
            assert ran == 0, (rule, row.id, text_of(result))
        elif row.runs:
            assert not result.isError, (rule, row.id, text_of(result))
            assert ran == 1, (rule, row.id)
        else:
            # allowed by the gate; the host answers (help, a refusal naming the
            # exact call, an unknown package): at most the one call
            assert ran <= 1, (rule, row.id)


@pytest.mark.parametrize("rule", READ_ONLY_RULES)
def test_over_a_read_only_session_only_allowed_reads_reach_core(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    rule: str,
) -> None:
    if rule == "bridge":
        monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, BRIDGE_KINDS)
    app = gates._read_only_app(dispatch_server)
    results = _session_results(app, fake, [row.new for row in ROWS])
    for row, (result, ran) in zip(ROWS, results, strict=True):
        allowed = row.id in ALLOWED[rule]
        if not allowed:
            assert result.isError, (rule, row.id)
            assert ran == 0, (rule, row.id, text_of(result))
        elif row.runs:
            assert not result.isError, (rule, row.id, text_of(result))
            assert ran == 1
        else:
            assert ran <= 1
    assert {v for v in fake.verbs} <= {"get", "search"}


@pytest.mark.parametrize(
    ("rule", "calls"),
    [
        (
            "cap-read:memory",
            [
                ("get", {"calls": [{"path": "memory/get", "id": "me1"}] * 2}),
                (
                    "get",
                    {
                        "calls": [
                            {"path": "memory/get", "id": "me1"},
                            {"path": "paper/get", "id": "pa1"},
                        ]
                    },
                ),
            ],
        ),
        (
            "cap-write:memory",
            [
                (
                    "create",
                    {
                        "calls": [
                            {"path": "memory/put", "text": "a"},
                            {"path": "gripe/put", "text": "b"},
                        ]
                    },
                ),
            ],
        ),
    ],
)
def test_over_a_session_a_batch_with_one_forbidden_item_runs_nothing_of_it(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    rule: str,
    calls: list[Call],
) -> None:
    app = gates._app(dispatch_server, STAMPS[rule], monkeypatch)
    results = _session_results(app, fake, calls)
    forbidden = results[-1]
    assert forbidden[0].isError and forbidden[1] == 0
    if len(calls) > 1:
        assert not results[0][0].isError and results[0][1] == 2


# ---- what a gate lets by and the host then refuses: nothing runs, same as ever


@pytest.mark.parametrize(
    ("tool", "body"),
    [
        ("get", {"path": "me/get", "id": "me1"}),  # a handle code as the kind
        ("get", {"path": "pa/get", "id": "pa1"}),
        ("search", {"kind": "memory", "q": "x"}),  # the old key on the new tool
        ("search", {"kind": 7, "q": "x"}),
        ("search", {"t": "memory", "q": "x", "kind": "paper"}),
        ("search", {"t": "memory", "q": "x", "args": {"t": "paper"}}),
        ("get", {"path": "memory/destroy", "id": "me1"}),
        ("create", {"path": "memory/destroy", "id": "me1"}),
    ],
)
def test_what_the_gates_judge_as_a_read_and_the_host_refuses_runs_nothing(
    dispatch_server: Host,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCore,
    tool: str,
    body: dict[str, Any],
) -> None:
    app = gates._app(dispatch_server, {}, monkeypatch)
    ((result, ran),) = _session_results(app, fake, [(tool, body)])
    assert result.isError, text_of(result)
    assert ran == 0, text_of(result)


# ------------------------------------------- the real packages, not the stubs


def _real_actions() -> list[Any]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("PRECIS_CORE_KINDS", "memory,todo,alert,seal")
        registry = build_dispatch().registry
    return [*registry.actions(), *registry.searchers()]


class _Recorder:
    """What a wrapper action hands the host: the verb and the kind."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.supplied: frozenset[str] | None = None

    def verb(self, verb: str, kind: str, /, **_flat: Any) -> str:
        self.calls.append((verb, kind))
        return "ok"


def test_every_real_action_runs_the_verb_and_kind_its_path_names() -> None:
    """The gates judge the path; the wrapper then forwards to core. A package
    that forwarded to another kind, or a ``get`` action to a write verb, would
    run what no request gate looked at (the core backstops would still see it,
    but the ``--read-only`` serve has only the kind gate)."""
    from precis.mcpd.kinds import NATIVE_KINDS, plugin_kinds

    every = _real_actions()
    native = {(a.package, a.name) for a in every if a.package in NATIVE_KINDS}
    assert native == {("load", "get"), ("load", "search")}, "a native kind reads only"
    # A wrapper another distribution installs is not one of the host's own:
    # it need not forward to core, and its package's tests say what it runs.
    apart = NATIVE_KINDS | plugin_kinds().keys()
    actions = [a for a in every if a.package not in apart]
    writable = {"get", "search", "put", "edit", "delete", "tag", "link"}
    expected = {
        "memory": writable,
        "todo": writable,
        "seal": {"get", "search", "put"},
        "alert": writable - {"put", "edit"},
        "job": writable - {"edit"},
        "handle": {"get", "put"},
        "profile": {"get"},
        "skill": {"get", "search"},
        "schema": {"get"},
    }
    assert {(a.package, a.name) for a in actions} == {
        (kind, verb) for kind, verbs in expected.items() for verb in verbs
    }
    wrong: list[str] = []
    for found in actions:
        assert found.fn.__module__.startswith("precis.mcpd.kinds")
        recorder = _Recorder()
        required = {
            name: "x"
            for name, param in inspect.signature(found.fn).parameters.items()
            if param.kind is param.KEYWORD_ONLY and param.default is param.empty
        }
        recorder.supplied = frozenset(required)
        found.fn(call=recorder, **required)
        path = f"{found.package}/{found.name}"
        if recorder.calls != [(found.name, found.package)]:
            wrong.append(f"{path} -> {recorder.calls}")
    assert not wrong, wrong


def test_every_real_action_is_judged_as_the_verb_class_of_its_tool() -> None:
    for found in _real_actions():
        tool = found.tool
        arguments = {"t": found.package} if tool == "search" else {"path": found.path}
        judged = wire.to_legacy(tool, arguments)
        assert not isinstance(judged, wire.Refusal), (found.path, judged)
        verb, payload = judged
        assert verb in wire.TOOL_VERBS[tool], (found.path, verb)
        assert payload["kind"] == found.package, found.path


def test_a_package_that_is_also_a_handle_code_keeps_its_own_name() -> None:
    """The capability gate expands a handle code to its kind (``pa`` is
    ``paper``) unless the code is itself a registered kind. A package named
    like a code would then be judged as another kind than the one that runs;
    exercise this with a mounted md kind even when it ships separately."""
    from precis.utils import handle_registry

    clash = []
    for name in build_dispatch().registry.names():
        try:
            kind, _chunk = handle_registry.kind_for_code(name)
        except KeyError:
            continue
        if kind != name:
            clash.append(name)
    assert clash == []
    runtime = cast(PrecisRuntime, SimpleNamespace(hub=SimpleNamespace(kinds={"md"})))
    assert PrecisRuntime._expand_kind_code(runtime, "md") == "md"
