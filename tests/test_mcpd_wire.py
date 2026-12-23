"""The wire adapter, the fold and the call renderer (precis.mcpd).

- ``fold_call``: golden cases, plus a differential test of its routing
  against ``slim`` over every registered handler.
- ``to_legacy`` / ``to_wire``: a round-trip table, decision parity of every
  gate between the old pair and the legacy view of its new form, a
  fail-closed table, precis-static action names, a stray flat ``kind``.
- ``request_calls``: batches (list and JSON text) through a real Registry.
- ``render`` / ``parse`` / ``extract``.
"""

from __future__ import annotations

import functools
import inspect
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp_dispatch import Registry, Tool
from mcp_dispatch.errors import DispatchError

from precis import slice_reader_scope
from precis.mcp_identity import CapabilityIdentity
from precis.oauth.store import OAuthIdentity
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.tools import core as tools_core
from precis.tools import mcp_slim
from precis.tools.mcp_slim import Folded, fold_call, make_slim_verb
from precis.user_context import user_scope

from precis.mcpd.calls import extract, parse, render  # isort: skip
from precis.mcpd.gates import request_calls  # isort: skip
from precis.mcpd.wire import (  # isort: skip
    LEGACY_VERBS,
    TOOL_DEFAULT_VERB,
    TOOL_VERBS,
    Refusal,
    path_parts,
    to_legacy,
    to_wire,
)

# ── handler declarations (stubbed: the handler's explicit parameters) ──────

#: ``(verb, kind) -> explicit top-level parameters`` for the stubbed
#: ``_handler_top_level``; a pair not listed is "cannot tell" (``None``), so
#: every full-signature name lifts, as ``slim`` does for an unknown handler.
DECLARED: dict[tuple[str, str], frozenset[str]] = {
    ("get", "skill"): frozenset({"full", "tag", "kinds", "view"}),
    ("get", "draft"): frozenset({"project"}),
    ("put", "pcb"): frozenset({"mode", "name"}),
    ("put", "memory"): frozenset({"scope"}),
    ("edit", "memory"): frozenset({"dry_run", "reason"}),
    ("delete", "todo"): frozenset({"force", "superseded_by"}),
    ("search", "paper"): frozenset({"since", "until", "author"}),
}


_REAL_HANDLER_TOP_LEVEL = mcp_slim._handler_top_level


def _declared(verb: str, kind: Any) -> frozenset[str] | None:
    return DECLARED.get((verb, kind)) if isinstance(kind, str) else None


@pytest.fixture(autouse=True)
def stub_handlers(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> None:
    """No database and no booted hub: handler declarations come from DECLARED."""
    monkeypatch.setattr(tools_core, "_runtime", runtime_stateless)
    monkeypatch.setattr(mcp_slim, "_handler_top_level", _declared)


# ── the round-trip table ───────────────────────────────────────────────────
# (old verb, old payload, new tool, new arguments). The new form is written
# out by hand, not derived, so ``to_wire`` is checked against it.

EXPLICIT: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = [
    (
        "get",
        {"kind": "memory", "id": "me1"},
        "get",
        {"path": "memory/get", "id": "me1"},
    ),
    (
        "get",
        {"kind": "memory", "id": ["me1", "me2"]},
        "get",
        {"path": "memory/get", "id": ["me1", "me2"]},
    ),
    (
        "get",
        {"kind": "todo", "id": "td900", "view": "comments", "args": {"last": 1}},
        "get",
        {"path": "todo/get", "id": "td900", "view": "comments", "last": 1},
    ),
    (
        "get",
        {"kind": "todo", "id": "td900", "args": {"comment": 2}},
        "get",
        {"path": "todo/get", "id": "td900", "comment": 2},
    ),
    (
        "get",
        {"kind": "skill", "id": "precis-overview", "args": {"have": "abc123"}},
        "get",
        {"path": "skill/get", "id": "precis-overview", "have": "abc123"},
    ),
    (
        "get",
        {"kind": "skill", "id": "precis-overview", "full": True},
        "get",
        {"path": "skill/get", "id": "precis-overview", "full": True},
    ),
    (
        "get",
        {"kind": "paper", "id": "pa42", "args": {"max_bytes": 4000}},
        "get",
        {"path": "paper/get", "id": "pa42", "max_bytes": 4000},
    ),
    (
        "get",
        {"kind": "md", "id": "docs/a.md", "extent": "fisheye+1hop"},
        "get",
        {"path": "md/get", "id": "docs/a.md", "extent": "fisheye+1hop"},
    ),
    (
        "get",
        {"kind": "perplexity-research", "id": "pr3"},
        "get",
        {"path": "perplexity-research/get", "id": "pr3"},
    ),
    ("get", {"kind": "gripe"}, "get", {"path": "gripe/get"}),
    (
        "get",
        {"kind": "draft", "project": "td7"},
        "get",
        {"path": "draft/get", "project": "td7"},
    ),
    (
        "get",
        {"kind": "gripe", "q": "unicode ünï", "view": "full"},
        "get",
        {"path": "gripe/get", "q": "unicode ünï", "view": "full"},
    ),
    (
        "search",
        {"q": "ligand"},
        "search",
        {"q": "ligand"},
    ),
    (
        "search",
        {"kind": "paper", "q": "ligand", "page_size": 5},
        "search",
        {"t": "paper", "q": "ligand", "page_size": 5},
    ),
    (
        "search",
        {"kind": "*", "q": "ligand"},
        "search",
        {"t": "*", "q": "ligand"},
    ),
    (
        "search",
        {"kind": "memory,finding", "q": "x", "tags": ["a", "b"]},
        "search",
        {"t": "memory,finding", "q": "x", "tags": ["a", "b"]},
    ),
    (
        "search",
        {"kind": "paper", "q": "x", "since": "2026-01-01", "author": "Doe"},
        "search",
        {"t": "paper", "q": "x", "since": "2026-01-01", "author": "Doe"},
    ),
    (
        "search",
        {"kind": "paper", "queries": ["a", "b"], "answers": ["c"]},
        "search",
        {"t": "paper", "queries": ["a", "b"], "answers": ["c"]},
    ),
    (
        "search",
        {"kind": "gripe", "q": "x", "args": {"have": "r1", "last": 2}},
        "search",
        {"t": "gripe", "q": "x", "have": "r1", "last": 2},
    ),
    (
        "search",
        {"kind": "memory", "view": "index", "args": {"page": 2}},
        "search",
        {"t": "memory", "view": "index", "page": 2},
    ),
    (
        "put",
        {"kind": "memory", "text": "a note"},
        "create",
        {"path": "memory/put", "text": "a note"},
    ),
    (
        "put",
        {
            "kind": "memory",
            "text": "n",
            "title": "t",
            "tags": ["a"],
            "link": "td1",
            "rel": "about",
        },
        "create",
        {
            "path": "memory/put",
            "text": "n",
            "title": "t",
            "tags": ["a"],
            "link": "td1",
            "rel": "about",
        },
    ),
    (
        "put",
        {"kind": "gripe", "id": "gr800", "text": "a comment"},
        "create",
        {"path": "gripe/put", "id": "gr800", "text": "a comment"},
    ),
    (
        "put",
        {"kind": "pcb", "mode": "import", "args": {"source": "x", "dry_run": True}},
        "create",
        {"path": "pcb/put", "mode": "import", "source": "x", "dry_run": True},
    ),
    (
        "put",
        {"kind": "memory", "text": "x", "args": {"comment": "c"}},
        "create",
        {"path": "memory/put", "text": "x", "comment": "c"},
    ),
    (
        "edit",
        {"kind": "memory", "id": "me1", "find": "a", "text": "b"},
        "create",
        {"path": "memory/edit", "id": "me1", "find": "a", "text": "b"},
    ),
    (
        "edit",
        {
            "kind": "memory",
            "id": "me1",
            "mode": "replace",
            "text": "b",
            "dry_run": True,
        },
        "create",
        {
            "path": "memory/edit",
            "id": "me1",
            "mode": "replace",
            "text": "b",
            "dry_run": True,
        },
    ),
    (
        "edit",
        {"kind": "gripe", "id": "gr800", "text": "x", "args": {"comment": 2}},
        "create",
        {"path": "gripe/edit", "id": "gr800", "text": "x", "comment": 2},
    ),
    (
        "delete",
        {"kind": "memory", "id": "me1"},
        "destroy",
        {"path": "memory/delete", "id": "me1"},
    ),
    (
        "delete",
        {
            "kind": "memory",
            "id": "me1",
            "mode": "cascade",
            "reason": "r",
            "dry_run": True,
        },
        "destroy",
        {
            "path": "memory/delete",
            "id": "me1",
            "mode": "cascade",
            "reason": "r",
            "dry_run": True,
        },
    ),
    (
        "delete",
        {"kind": "gripe", "id": "gr800", "args": {"comment": 3, "restore": True}},
        "destroy",
        {"path": "gripe/delete", "id": "gr800", "comment": 3, "restore": True},
    ),
    (
        "delete",
        {"kind": "todo", "id": "td900", "force": True},
        "destroy",
        {"path": "todo/delete", "id": "td900", "force": True},
    ),
    (
        "tag",
        {"kind": "gripe", "id": "gr800", "add": ["STATUS:wip"]},
        "create",
        {"path": "gripe/tag", "id": "gr800", "add": ["STATUS:wip"]},
    ),
    (
        "tag",
        {"kind": "gripe", "id": "gr800", "add": ["claimed-by:x"], "remove": ["a"]},
        "create",
        {
            "path": "gripe/tag",
            "id": "gr800",
            "add": ["claimed-by:x"],
            "remove": ["a"],
        },
    ),
    (
        "link",
        {"kind": "todo", "id": "td900", "target": "gr800", "rel": "fixes"},
        "create",
        {"path": "todo/link", "id": "td900", "target": "gr800", "rel": "fixes"},
    ),
    (
        "link",
        {"kind": "memory", "id": "me1", "target": "memory:me2", "mode": "remove"},
        "create",
        {"path": "memory/link", "id": "me1", "target": "memory:me2", "mode": "remove"},
    ),
]

#: Rows with no hand-written new form: the property is the round trip itself
#: (and parity of every gate), over the shapes the gate tables use.
_REFS = frozenset({"td900", "gr800"})
DERIVED: list[tuple[str, dict[str, Any]]] = [
    ("get", {"kind": "python", "id": "main::run_slice.submit"}),
    ("get", {"kind": "python", "q": "x"}),
    ("get", {"kind": "skill", "id": "precis-overview"}),
    ("get", {"kind": "skill", "id": "precis-learning-help"}),
    ("get", {"kind": "skill", "id": "precis-gtd-help"}),
    ("get", {"kind": "skill", "id": "precis-oauth-help"}),
    ("get", {"kind": "skill", "id": "precis-key-memory-help"}),
    ("get", {"kind": "profile", "id": "me"}),
    ("get", {"kind": "todo", "id": 900}),
    ("get", {"kind": "todo", "id": "todo:900"}),
    ("get", {"kind": "todo", "id": ["td900", 900]}),
    ("get", {"kind": "todo", "id": "td901"}),
    ("get", {"kind": "todo", "id": "td900", "q": "x"}),
    ("get", {"kind": "todo", "id": "td900", "view": "toc"}),
    ("get", {"kind": "gripe", "id": "gripe:800"}),
    ("get", {"kind": "gripe", "id": 800}),
    ("get", {"kind": "gripe", "id": "gr800", "args": {"bogus": 1}}),
    ("get", {"kind": "memory", "id": "me1", "view": "full"}),
    ("get", {"kind": "memory", "id": "learning:secret"}),
    ("get", {"kind": "learning"}),
    ("get", {"kind": "learning", "id": "/activity", "args": {"days": 14}}),
    ("get", {"kind": "gtd", "id": "gt1"}),
    ("search", {"kind": "python", "q": "x"}),
    ("search", {"kind": "python,md", "q": "x"}),
    ("search", {"kind": "gripe", "q": "x"}),
    ("search", {"kind": "todo", "q": "x"}),
    ("search", {"kind": "todo", "view": "reto-queue", "args": {"page": 2}}),
    ("search", {"kind": "memory", "q": "x", "mode": "lexical", "page_size": 3}),
    ("search", {"kind": "learning", "q": "x"}),
    ("search", {"kind": "skill", "q": "x"}),
    ("search", {"q": "x", "page_size": 20}),
    ("search", {"kind": "paper", "q": "x", "sort": "recency"}),
    ("put", {"kind": "todo", "id": "td900", "text": "x"}),
    ("put", {"kind": "todo", "id": "td901", "text": "x"}),
    ("put", {"kind": "gripe", "id": "gr800", "text": "review: done"}),
    ("put", {"kind": "gripe", "text": "a new one"}),
    ("put", {"kind": "gtd", "text": "capture"}),
    ("put", {"kind": "paper", "mode": "doi", "text": "10.1/x"}),
    ("put", {"kind": "memory", "text": "x", "untags": ["a"], "unlink": "td1"}),
    ("put", {"kind": "memory", "text": "x", "meta": {"a": 1}}),
    (
        "edit",
        {"kind": "draft", "id": "dr1", "mode": "insert", "find": "a", "text": "b"},
    ),
    ("edit", {"kind": "gripe", "id": "gr800", "text": "x"}),
    ("edit", {"kind": "paper", "id": "pa1", "title": "t"}),
    ("delete", {"kind": "gtd", "id": "gt1"}),
    ("delete", {"kind": "gripe", "id": "gr800"}),
    ("delete", {"kind": "paper", "id": "pa1", "reason": "dup"}),
    ("tag", {"kind": "gripe", "id": "gr801", "add": ["STATUS:wip"]}),
    ("tag", {"kind": "todo", "id": "td900", "add": ["STATUS:done"]}),
    ("tag", {"kind": "memory", "id": "me1", "add": ["x"]}),
    ("tag", {"kind": "paper", "id": "pa1", "remove": ["x"], "prio": 3}),
    ("link", {"kind": "todo", "id": "td900", "target": "gr:800", "rel": "fixes"}),
    ("link", {"kind": "gripe", "id": "gr800", "target": "td900", "rel": "blocks"}),
    ("link", {"kind": "todo", "id": "td900", "target": "gr800", "rel": "other"}),
]

ROWS: list[tuple[str, dict[str, Any]]] = [(v, p) for v, p, _t, _a in EXPLICIT] + DERIVED


def _row_id(row: tuple[str, dict[str, Any]]) -> str:
    verb, payload = row
    return f"{verb}-{json.dumps(payload, sort_keys=True)}"[:80]


def test_table_has_enough_rows() -> None:
    assert len(ROWS) >= 60
    assert {v for v, _ in ROWS} == set(LEGACY_VERBS)


@pytest.mark.parametrize(
    ("verb", "payload", "tool", "arguments"),
    EXPLICIT,
    ids=[_row_id((v, p)) for v, p, _t, _a in EXPLICIT],
)
def test_explicit_rows_both_ways(
    verb: str, payload: dict[str, Any], tool: str, arguments: dict[str, Any]
) -> None:
    wired = to_wire(verb, payload)
    assert wired == (tool, arguments)
    assert not isinstance(wired, Refusal), wired
    assert list(wired[1]) == list(arguments)
    assert to_legacy(tool, arguments) == (verb, payload)


@pytest.mark.parametrize("row", ROWS, ids=_row_id)
def test_round_trip_is_the_identity(row: tuple[str, dict[str, Any]]) -> None:
    verb, payload = row
    wired = to_wire(verb, payload)
    assert not isinstance(wired, Refusal), wired
    assert to_legacy(*wired) == (verb, payload)


def test_round_trip_drops_none_values() -> None:
    payload = {"kind": "memory", "id": "me1", "view": None, "args": {"a": None}}
    wired = to_wire("get", payload)
    assert wired == ("get", {"path": "memory/get", "id": "me1"})
    assert to_legacy(*wired) == ("get", {"kind": "memory", "id": "me1"})
    assert to_legacy("get", {"path": "memory/get", "id": "me1", "view": None}) == (
        "get",
        {"kind": "memory", "id": "me1"},
    )


def test_to_legacy_adds_no_defaults_and_no_path() -> None:
    legacy = to_legacy("get", {"path": "memory/get"})
    assert not isinstance(legacy, Refusal), legacy
    verb, payload = legacy
    assert (verb, payload) == ("get", {"kind": "memory"})
    assert "path" not in payload
    assert to_legacy("search", {}) == ("search", {})


# ── help paths and batches (new form only) ─────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("get", {"path": "?"}, ("get", {})),
        ("get", {"path": " ? "}, ("get", {})),
        ("get", {"path": "memory/?"}, ("get", {"kind": "memory"})),
        ("get", {"path": "memory?"}, ("get", {"kind": "memory"})),
        ("get", {"path": "memory/put?"}, ("get", {"kind": "memory"})),
        ("get", {"path": "memory/search?"}, ("get", {"kind": "memory"})),
        ("get", {"path": "search?"}, ("get", {})),
        ("create", {"path": "gripe/put?"}, ("get", {"kind": "gripe"})),
        ("destroy", {"path": "gripe/?"}, ("get", {"kind": "gripe"})),
        ("search", {"path": "search?"}, ("get", {})),
        ("search", {"path": "memory/search?"}, ("get", {"kind": "memory"})),
        ("search", {"path": "?"}, ("get", {})),
        ("get", {"path": "calc/eval?"}, ("get", {"kind": "calc"})),
        # help judges the read it is: no argument rides along
        (
            "get",
            {"path": "memory/?", "id": "me1", "q": "x"},
            ("get", {"kind": "memory"}),
        ),
    ],
)
def test_help_paths_are_judged_as_reads(
    tool: str, arguments: dict[str, Any], expected: tuple[str, dict[str, Any]]
) -> None:
    assert to_legacy(tool, arguments) == expected


@pytest.fixture
def registry() -> Registry:
    return Registry(
        [
            Tool("get", "Read.", writes=False),
            Tool("create", "Write."),
            Tool("destroy", "Remove.", destructive=True),
        ],
        skill_search="words",
    )


def test_request_calls_one_call(registry: Registry) -> None:
    assert request_calls(registry, "get", {"path": "memory/get", "id": "me1"}) == [
        ("get", {"kind": "memory", "id": "me1"})
    ]
    assert request_calls(registry, "search", {"t": "paper", "q": "x"}) == [
        ("search", {"kind": "paper", "q": "x"})
    ]


CALLS = [
    {"path": "memory/get", "id": "me1"},
    {"path": "gripe/get", "id": "gr800", "last": 2},
]
CALLS_LEGACY = [
    ("get", {"kind": "memory", "id": "me1"}),
    ("get", {"kind": "gripe", "id": "gr800", "args": {"last": 2}}),
]


@pytest.mark.parametrize(
    "arguments",
    [
        {"calls": CALLS},
        {"calls": json.dumps(CALLS)},
        {"calls": [json.dumps(c) for c in CALLS]},
        {"calls": [CALLS[0], json.dumps(CALLS[1])]},
    ],
    ids=["list", "json-text", "item-text", "mixed"],
)
def test_request_calls_batches(registry: Registry, arguments: dict[str, Any]) -> None:
    assert request_calls(registry, "get", arguments) == CALLS_LEGACY


def test_request_calls_one_bad_item_is_a_refusal_not_the_batch(
    registry: Registry,
) -> None:
    calls = [{"path": "memory/get", "id": "me1"}, {"path": "memory/put", "text": "x"}]
    got = request_calls(registry, "get", {"calls": calls})
    assert got is not None
    assert got[0] == ("get", {"kind": "memory", "id": "me1"})
    assert isinstance(got[1], Refusal)


@pytest.mark.parametrize(
    "arguments",
    [
        {"calls": "not json at all ]["},
        {"calls": []},
        {"calls": [1]},
        {"calls": ["[1]"]},
        {"calls": 3},
        {"calls": CALLS, "path": "memory/get"},
        {"calls": [{"path": "memory/get"}] * 21},
    ],
    ids=["text", "empty", "non-object", "item-list", "scalar", "beside", "too-many"],
)
def test_request_calls_unreadable_batch_is_none(
    registry: Registry, arguments: dict[str, Any]
) -> None:
    """The host re-parses with ``registry.batch`` and answers its error."""
    with pytest.raises(DispatchError):
        registry.batch(arguments, "get")
    assert request_calls(registry, "get", arguments) is None


# ── fail closed ────────────────────────────────────────────────────────────

FAIL_CLOSED: list[tuple[Any, Any]] = [
    ("get", {}),
    ("get", {"id": "me1"}),
    ("get", {"path": None, "id": "me1"}),
    ("get", {"path": ""}),
    ("get", {"path": "   "}),
    ("get", {"path": 7}),
    ("get", {"path": ["memory/get"]}),
    ("get", {"path": "memory"}),
    ("get", {"path": "memory/"}),
    ("get", {"path": "/get"}),
    ("get", {"path": "memory/get/x"}),
    ("get", {"path": "memory//get"}),
    ("get", {"path": "mem ory/get"}),
    ("get", {"path": "memory/get", "calls": []}),
    ("get", {"path": "memory/get?x"}),
    ("get", {"path": "a/b/c?"}),
    ("get", {"path": "me*/get"}),
    ("get", {"path": "memory,paper/get"}),
    ("get", {"path": "memory/put", "id": "me1"}),
    ("get", {"path": "memory/delete", "id": "me1"}),
    ("get", {"path": "memory/search", "q": "x"}),
    ("create", {"path": "memory/get", "id": "me1"}),
    ("create", {"path": "memory/delete", "id": "me1"}),
    ("create", {"path": "memory/search", "q": "x"}),
    ("create", {"path": "memory"}),
    ("destroy", {"path": "memory/get", "id": "me1"}),
    ("destroy", {"path": "memory/put", "text": "x"}),
    ("destroy", {"path": "memory/tag", "id": "me1"}),
    ("destroy", {}),
    ("search", {"path": "memory/search", "q": "x"}),
    ("search", {"path": "memory/get", "q": "x"}),
    ("search", {"path": 3, "q": "x"}),
    ("search", {"t": 5, "q": "x"}),
    ("search", {"t": ["paper"], "q": "x"}),
    ("search", {"t": {"a": 1}, "q": "x"}),
    ("search", {"t": "", "q": "x"}),
    ("search", {"t": "   ", "q": "x"}),
    ("search", {"t": True, "q": "x"}),
    ("search", {"q": "x", "calls": []}),
    ("get", {"path": "memory/get", "args": "x"}),
    ("get", {"path": "memory/get", "args": [1]}),
    ("put", {"path": "memory/put"}),
    ("share", {"path": "memory/get"}),
    ("", {"path": "memory/get"}),
    ("GET", {"path": "memory/get"}),
    ("precis", {"command": 'get {"path": "memory/get"}'}),
    (None, {"path": "memory/get"}),
    ("get", None),
    ("get", "memory/get"),
    ("get", ["memory/get"]),
]


@pytest.mark.parametrize("tool,arguments", FAIL_CLOSED, ids=lambda x: str(x)[:50])
def test_fail_closed(tool: Any, arguments: Any) -> None:
    got = to_legacy(tool, arguments)
    assert isinstance(got, Refusal), got
    assert got.reason


def test_a_batch_item_that_is_not_an_object_refuses(registry: Registry) -> None:
    # The registry already rejects a list with such an item (None above);
    # to_legacy refuses the item itself should one reach it.
    not_objects: list[Any] = [3, "x"]
    for item in not_objects:
        assert isinstance(to_legacy("get", item), Refusal)


@pytest.mark.parametrize(
    ("verb", "kwargs"),
    [
        ("precis", {"kind": "memory"}),
        ("", {"kind": "memory"}),
        (None, {"kind": "memory"}),
        ("get", {"id": "me1"}),
        ("put", {"text": "x"}),
        ("get", {"kind": "memory,paper", "id": "me1"}),
        ("get", {"kind": "*"}),
        ("get", {"kind": ""}),
        ("get", {"kind": 5}),
        ("get", {"kind": "a/b"}),
        ("get", {"kind": "memory", "args": {"path": "x"}}),
        ("get", {"kind": "memory", "args": {"calls": []}}),
        ("get", {"kind": "memory", "args": {"kind": "gripe"}}),
        ("get", {"kind": "memory", "args": "x"}),
        ("get", {"kind": "memory", "path": "x"}),
        ("put", {"kind": "memory", "id": "me1", "args": {"id": "me2"}}),
        ("search", {"kind": 5}),
        ("search", {"kind": "  "}),
        ("search", {"q": "x", "args": {"t": "paper"}}),
        ("get", "kind=memory"),
    ],
)
def test_to_wire_refuses_what_it_would_have_to_guess(verb: Any, kwargs: Any) -> None:
    assert isinstance(to_wire(verb, kwargs), Refusal)


# ── every gate refuses what a Refusal stands for (verb "") ─────────────────

SLICE_SCOPES = ("reader", "triage")
CAPABILITY_SCOPES = [
    ("read",),
    ("read:memory",),
    ("write:memory",),
    ("write:gripe", "read"),
]


def _oauth(*scopes: str) -> OAuthIdentity:
    return OAuthIdentity(
        user_id=7,
        grant_id=3,
        access_token_id=9,
        client_id="test-client",
        scopes=scopes,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


#: name -> context manager factory for the principals the personal gate sees
PRINCIPALS: dict[str, Callable[[], Any]] = {
    "personal": lambda: user_scope(7, 11),
    "oauth-full": lambda: user_scope(7, oauth=_oauth("mcp:full")),
    "oauth-gtd": lambda: user_scope(7, oauth=_oauth("gtd")),
    "oauth-learning": lambda: user_scope(7, oauth=_oauth("learning")),
    "oauth-none": lambda: user_scope(7, oauth=_oauth()),
}


def _slice(scope: str, verb: str, payload: dict[str, Any], fixes: Any = ()) -> Any:
    exc = slice_reader_scope.refusal(scope, verb, payload, _REFS, fixes)
    return None if exc is None else (type(exc).__name__, str(exc))


def _capability(scopes: tuple[str, ...], verb: str, payload: dict[str, Any]) -> Any:
    cap = CapabilityIdentity(1, 1, "t", scopes)
    exc = tools_core._capability_refusal(cap, verb, payload)
    return None if exc is None else (type(exc).__name__, str(exc))


def _personal(name: str, verb: str, payload: dict[str, Any]) -> bool:
    with PRINCIPALS[name]():
        return bool(tools_core._personal_call_allowed(verb, payload))


def _decisions(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for scope in SLICE_SCOPES:
        out[f"slice:{scope}"] = _slice(scope, verb, payload)
        out[f"slice:{scope}:fixes"] = _slice(scope, verb, payload, {"gr801"})
    for scopes in CAPABILITY_SCOPES:
        out[f"cap:{','.join(scopes)}"] = _capability(scopes, verb, payload)
    for name in PRINCIPALS:
        out[f"personal:{name}"] = _personal(name, verb, payload)
    return out


@pytest.mark.parametrize("row", ROWS, ids=_row_id)
def test_decision_parity_old_pair_and_legacy_view_of_its_new_form(
    row: tuple[str, dict[str, Any]],
) -> None:
    verb, payload = row
    wired = to_wire(verb, payload)
    assert not isinstance(wired, Refusal)
    seen = to_legacy(*wired)
    assert not isinstance(seen, Refusal)
    assert _decisions(*seen) == _decisions(verb, payload)


def test_the_parity_table_exercises_both_outcomes_in_every_gate() -> None:
    """Guard against a table that is all-refused or all-allowed per gate."""
    seen: dict[str, set[bool]] = {}
    for verb, payload in ROWS:
        for gate, decision in _decisions(verb, payload).items():
            allowed = (
                decision is True if isinstance(decision, bool) else decision is None
            )
            seen.setdefault(gate, set()).add(allowed)
    both = {gate for gate, values in seen.items() if values == {True, False}}
    assert {"slice:reader", "slice:triage", "cap:read", "cap:read:memory"} <= both
    assert {"cap:write:memory", "cap:write:gripe,read"} <= both
    assert {"personal:personal", "personal:oauth-gtd"} <= both


def test_every_gate_refuses_what_a_refusal_stands_for() -> None:
    # the gates see a Refusal as the verb "" with no payload
    for payload in ({}, {"kind": "memory"}):
        for scope in SLICE_SCOPES:
            assert _slice(scope, "", payload) is not None
        for scopes in CAPABILITY_SCOPES:
            assert _capability(scopes, "", payload) is not None
        for name in PRINCIPALS:
            assert _personal(name, "", payload) is False


@pytest.mark.parametrize(
    ("tool", "arguments", "verb", "payload"),
    [
        # a path whose verb does not fit the tool is not read as its verb
        ("get", {"path": "memory/put", "text": "x"}, "", {}),
        ("destroy", {"path": "gripe/get", "id": "gr800"}, "", {}),
    ],
)
def test_wrong_tool_for_the_verb_is_refused_by_every_gate(
    tool: str, arguments: dict[str, Any], verb: str, payload: dict[str, Any]
) -> None:
    assert isinstance(to_legacy(tool, arguments), Refusal)
    assert all(
        v is not None and v is not True
        for k, v in _decisions(verb, payload).items()
        if not k.startswith("personal")
    )


# ── precis-static names, stray kind ────────────────────────────────────────


def test_static_action_names_are_judged_as_the_tools_verb() -> None:
    assert to_legacy("create", {"path": "calc/eval", "expr": "1+1"}) == (
        "put",
        {"kind": "calc", "args": {"expr": "1+1"}},
    )
    assert to_legacy("get", {"path": "calc/eval", "expr": "1+1"}) == (
        "get",
        {"kind": "calc", "args": {"expr": "1+1"}},
    )
    assert to_legacy("destroy", {"path": "time/window"}) == (
        "delete",
        {"kind": "time"},
    )
    assert to_legacy("create", {"path": "random/slug", "n": 3}) == (
        "put",
        {"kind": "random", "args": {"n": 3}},
    )
    assert to_legacy("get", {"path": "chem/mol", "smiles": "CC"}) == (
        "get",
        {"kind": "chem", "args": {"smiles": "CC"}},
    )


def test_tool_routing_preserves_the_scope_gates_default_verbs() -> None:
    assert dict(TOOL_VERBS) == {
        "get": ("get",),
        "search": ("search",),
        "create": ("put", "edit", "tag", "link"),
        "destroy": ("delete",),
    }
    assert dict(TOOL_DEFAULT_VERB) == {
        "get": "get",
        "search": "search",
        "create": "put",
        "destroy": "delete",
    }


@pytest.mark.parametrize(
    ("tool", "path"),
    [
        ("get", "memory/get"),
        ("create", "memory/put"),
        ("create", "memory/edit"),
        ("create", "memory/tag"),
        ("create", "memory/link"),
        ("destroy", "memory/delete"),
        ("get", "calc/eval"),
        ("create", "calc/eval"),
        ("destroy", "calc/eval"),
    ],
)
def test_a_stray_flat_kind_never_changes_the_judged_kind(tool: str, path: str) -> None:
    clean = to_legacy(tool, {"path": path, "id": "me1"})
    stray = to_legacy(tool, {"path": path, "id": "me1", "kind": "gripe"})
    assert not isinstance(clean, Refusal)
    assert not isinstance(stray, Refusal)
    assert clean[0] == stray[0]
    assert stray[1]["kind"] == clean[1]["kind"]
    assert stray[1]["args"] == {"kind": "gripe"}


def test_a_stray_flat_kind_on_search_goes_to_args() -> None:
    assert to_legacy("search", {"t": "paper", "q": "x", "kind": "gripe"}) == (
        "search",
        {"kind": "paper", "q": "x", "args": {"kind": "gripe"}},
    )
    assert to_legacy("search", {"q": "x", "kind": "gripe"}) == (
        "search",
        {"q": "x", "args": {"kind": "gripe"}},
    )


def test_a_stray_kind_cannot_widen_what_a_gate_allows() -> None:
    """``memory/get`` with kind=gripe is judged as memory, never as gripe."""
    got = to_legacy("get", {"path": "memory/get", "id": "me1", "kind": "gripe"})
    assert not isinstance(got, Refusal)
    for scope in SLICE_SCOPES:
        assert _slice(scope, *got) is not None  # memory is no slice kind
    assert _capability(("read:gripe",), *got) is not None


def test_never_raises_on_odd_values() -> None:
    odd: list[Any] = [None, 0, 1.5, True, "", "x", [], {}, [1, 2], {"a": {"b": 1}}]
    for tool in (*TOOL_VERBS, "nope"):
        for key in ("path", "t", "id", "args", "q", "kind", "calls"):
            for value in odd:
                to_legacy(tool, {key: value})
                to_legacy(tool, {"path": "memory/get", key: value})
                to_legacy(tool, {"path": "memory/put", key: value})
    for verb in (*LEGACY_VERBS, "nope"):
        for key in ("kind", "args", "id", "path", "t"):
            for value in odd:
                to_wire(verb, {key: value})
                to_wire(verb, {"kind": "memory", key: value})


def test_path_parts_is_strict() -> None:
    assert path_parts("memory/get") == ("memory", "get")
    assert path_parts("perplexity-research/get") == ("perplexity-research", "get")
    assert path_parts("calc/eval") == ("calc", "eval")
    for bad in (
        "memory",
        "memory/",
        "/get",
        "a/b/c",
        " memory/get",
        "memory/get ",
        "memory/ get",
        "memory/get?",
        "mem*/get",
        "",
        None,
        3,
        ["a", "b"],
    ):
        assert path_parts(bad) is None, bad


# ── fold_call goldens ──────────────────────────────────────────────────────


def test_fold_put_edit_search_extras_go_to_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: frozenset())
    assert fold_call("put", "memory", {"text": "x", "comment": "c"}).call == {
        "kind": "memory",
        "text": "x",
        "args": {"comment": "c"},
    }
    assert fold_call(
        "edit", "memory", {"id": "me1", "find": "a", "note": "n"}
    ).call == {
        "kind": "memory",
        "id": "me1",
        "find": "a",
        "args": {"note": "n"},
    }
    assert fold_call("search", "paper", {"q": "x", "have": "r"}).call == {
        "kind": "paper",
        "q": "x",
        "args": {"have": "r"},
    }
    # core names stay top-level whatever the handler declares
    assert fold_call(
        "search", "paper", {"q": "x", "page_size": 3, "view": "v"}
    ).call == {
        "kind": "paper",
        "q": "x",
        "page_size": 3,
        "view": "v",
    }


def test_fold_promoted_keys_stay_top_level_when_the_handler_declares_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_slim,
        "_handler_top_level",
        lambda verb, kind: frozenset({"dry_run", "force"}),
    )
    got = fold_call(
        "put", "pcb", {"text": "x", "dry_run": True, "force": True, "source": "s"}
    )
    assert got.call == {
        "kind": "pcb",
        "text": "x",
        "dry_run": True,
        "force": True,
        "args": {"source": "s"},
    }
    # ... and an args key naming a full-signature parameter is promoted too
    got = fold_call(
        "put", "pcb", {"text": "x", "args": {"dry_run": True, "source": "s"}}
    )
    assert got.call == {
        "kind": "pcb",
        "text": "x",
        "dry_run": True,
        "args": {"source": "s"},
    }


def test_fold_undeclared_full_names_stay_in_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 18 pairs: a core-signature name the handler does not declare."""
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: frozenset())
    for key in ("dry_run", "force", "name", "qty", "role", "source", "value"):
        assert fold_call("put", "pcb", {key: 1}).call == {
            "kind": "pcb",
            "args": {key: 1},
        }
    # ... but `meta` is one of put's own core names: flat, it is top-level
    # (nested in args= today it stays in args; see the core-collision test)
    assert fold_call("put", "pcb", {"meta": 1}).call == {"kind": "pcb", "meta": 1}
    assert fold_call("put", "pcb", {"args": {"meta": 1}}).call == {
        "kind": "pcb",
        "args": {"meta": 1},
    }
    assert fold_call("get", "quest", {"kinds": "x"}).call == {
        "kind": "quest",
        "args": {"kinds": "x"},
    }


def test_fold_tolerant_or_unknown_handler_lifts_every_full_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: None)
    assert fold_call("put", "pcb", {"dry_run": True, "source": "s"}).call == {
        "kind": "pcb",
        "dry_run": True,
        "source": "s",
    }
    # ... and a key that names no parameter of the full function never lifts
    assert fold_call("put", "pcb", {"zzz": 1}).call == {
        "kind": "pcb",
        "args": {"zzz": 1},
    }


def test_fold_extent_stays_top_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: frozenset())
    assert fold_call("get", "md", {"id": "a.md", "extent": "fisheye"}).call == {
        "kind": "md",
        "id": "a.md",
        "extent": "fisheye",
    }


def test_fold_get_and_delete_extras_go_to_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: frozenset())
    assert fold_call(
        "get", "gripe", {"id": "gr1", "view": "comments", "last": 2, "q": "x"}
    ).call == {
        "kind": "gripe",
        "id": "gr1",
        "view": "comments",
        "q": "x",
        "args": {"last": 2},
    }
    assert fold_call(
        "delete", "gripe", {"id": "gr1", "comment": 3, "restore": True, "reason": "r"}
    ).call == {
        "kind": "gripe",
        "id": "gr1",
        "reason": "r",
        "args": {"comment": 3, "restore": True},
    }
    # base_sha / force are delete's full parameters, lifted only if declared
    assert fold_call("delete", "python", {"id": "x", "base_sha": "s"}).call == {
        "kind": "python",
        "id": "x",
        "args": {"base_sha": "s"},
    }
    monkeypatch.setattr(
        mcp_slim, "_handler_top_level", lambda verb, kind: frozenset({"base_sha"})
    )
    assert fold_call("delete", "python", {"id": "x", "base_sha": "s"}).call == {
        "kind": "python",
        "id": "x",
        "base_sha": "s",
    }


def test_fold_tag_and_link_keep_strays_top_level() -> None:
    assert fold_call("tag", "gripe", {"id": "gr1", "add": ["a"], "stray": 1}).call == {
        "kind": "gripe",
        "id": "gr1",
        "add": ["a"],
        "stray": 1,
    }
    assert fold_call("link", "todo", {"id": "t", "target": "g", "stray": 1}).call == {
        "kind": "todo",
        "id": "t",
        "target": "g",
        "stray": 1,
    }
    # the stray reaches the signature bind, which fails
    call = fold_call("tag", "gripe", {"id": "gr1", "stray": 1}).call
    with pytest.raises(TypeError):
        inspect.signature(tools_core.tag).bind(**call)


def test_fold_flat_kind_goes_to_args_and_never_replaces_the_discriminator() -> None:
    for verb in ("get", "put", "edit", "delete", "search"):
        got = fold_call(verb, "memory", {"kind": "gripe"}).call
        assert got["kind"] == "memory"
        assert got["args"] == {"kind": "gripe"}
    assert fold_call("search", None, {"kind": "gripe", "q": "x"}).call == {
        "q": "x",
        "args": {"kind": "gripe"},
    }
    # an args= key called kind is not promoted either
    assert fold_call("get", "memory", {"args": {"kind": "gripe"}}).call == {
        "kind": "memory",
        "args": {"kind": "gripe"},
    }


def test_fold_drops_none_and_keeps_empty_args_out() -> None:
    got = fold_call("put", "memory", {"text": "x", "title": None, "args": {"a": None}})
    assert got.call == {"kind": "memory", "text": "x"}
    assert fold_call("search", None, {"q": None}).call == {}
    assert fold_call("get", None, {}).call == {}


def test_fold_legal_flat_has_no_deprecated_and_legacy_reading_reports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: frozenset())
    flat = {"text": "x", "comment": "c", "other": 1}
    legal = fold_call("put", "memory", flat)
    assert legal.deprecated == []
    legacy = fold_call("put", "memory", flat, legal_flat=False)
    assert legacy.deprecated == ["comment", "other"]
    assert legacy.call == legal.call
    assert isinstance(legal, Folded)


def test_fold_search_refusals_in_todays_order() -> None:
    refused = fold_call("search", "paper", {"q": "x", "args": {"limit": 3}})
    assert refused.refusal is not None
    assert "page_size" in str(refused.refusal)
    assert refused.call == {}
    ignored = fold_call(
        "search", "paper", {"q": "x", "args": {"limit": 3}}, refuse=False
    )
    assert ignored.refusal is None
    assert ignored.call["args"] == {"limit": 3}
    # a top-level k / limit / offset is the verb's own alias
    assert fold_call("search", "paper", {"q": "x", "limit": 3}).call == {
        "kind": "paper",
        "q": "x",
        "limit": 3,
    }
    # page on a ranked search refuses; on a memory index listing it rides args
    assert fold_call("search", "paper", {"q": "x", "page": 2}).refusal is not None
    assert fold_call("search", "paper", {"q": "x", "page": 2}, refuse=False).call[
        "args"
    ] == {"page": 2}
    listing = fold_call("search", "memory", {"view": "index", "page": 2})
    assert listing.refusal is None
    assert listing.call == {"kind": "memory", "view": "index", "args": {"page": 2}}
    assert fold_call("search", "paper", {"kinds": "x"}).refusal is not None


def test_fold_refusal_does_not_need_the_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gates fold with ``refuse=False``: nothing is rendered."""

    def boom() -> Any:
        raise AssertionError("the runtime must not be touched")

    monkeypatch.setattr(tools_core, "_get_runtime", boom)
    got = fold_call("search", "paper", {"q": "x", "args": {"limit": 3}}, refuse=False)
    assert got.refusal is None
    assert isinstance(to_legacy("search", {"t": "paper", "q": "x", "limit": 3}), tuple)
    assert isinstance(to_legacy("search", {"t": "paper", "q": "x", "page": 2}), tuple)


def test_slim_still_emits_its_deprecation_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda verb, kind: frozenset())
    seen: dict[str, Any] = {}

    def full(**kw: Any) -> str:
        seen.update(kw)
        return "ok"

    functools.update_wrapper(full, tools_core.put)
    slim = make_slim_verb("put", full)
    out = slim(kind="memory", text="x", comment="c")
    assert out == "ok\n" + mcp_slim.deprecation_note(["comment"])
    assert seen == {"kind": "memory", "text": "x", "args": {"comment": "c"}}
    seen.clear()
    assert slim(kind="memory", text="x", args={"comment": "c"}) == "ok"
    assert seen == {"kind": "memory", "text": "x", "args": {"comment": "c"}}


# ── fold_call differential: slim vs fold_call over every handler ───────────


def _spy(verb: str) -> Callable[..., Any]:
    @functools.wraps(getattr(tools_core, verb))
    def spy(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    return spy


def _full_names(verb: str) -> list[str]:
    params = inspect.signature(getattr(tools_core, verb), eval_str=True).parameters
    return [n for n in params if n not in ("kind", "args", "ctx")]


@pytest.fixture
def booted(monkeypatch: pytest.MonkeyPatch, store: Store) -> PrecisRuntime:
    """Compare every supported handler with the real folding rules."""
    from precis.config import PrecisConfig
    from precis.dispatch import boot

    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert,seal")
    runtime_with_store = PrecisRuntime(config=PrecisConfig(), hub=boot(store=store))
    assert set(runtime_with_store.hub.handlers) == {
        "handle",
        "job",
        "profile",
        "schema",
        "skill",
        "memory",
        "todo",
        "seal",
        "alert",
    }
    monkeypatch.setattr(mcp_slim, "_handler_top_level", _REAL_HANDLER_TOP_LEVEL)
    monkeypatch.setattr(tools_core, "_runtime", runtime_with_store)
    return runtime_with_store


@pytest.mark.db
def test_fold_routing_equals_slim_for_every_handler_and_core_name(
    booted: PrecisRuntime,
) -> None:
    """For every registered kind, verb and full-signature name,
    ``slim(args={key: v})`` and ``fold_call(flat={key: v})`` give one call
    (or one refusal)."""
    checked = set()
    for kind, handler in sorted(booted.hub.handlers.items()):
        for verb in ("put", "edit", "search"):
            if getattr(handler, verb, None) is None:
                continue
            slim = make_slim_verb(verb, _spy(verb))
            core = set(mcp_slim.CORE_PARAMS[verb])
            for key in _full_names(verb):
                if key in core or key in mcp_slim._VERB_CONSUMED_PARAMS.get(verb, ()):
                    # a core name (or search's k/limit/offset) is top-level whichever
                    # way it is written;
                    # nested in args= it stays there (the collision test)
                    want = slim(kind=kind, **{key: "v"})
                else:
                    want = slim(kind=kind, args={key: "v"})
                got = fold_call(verb, kind, {key: "v"}, full=_spy(verb))
                if got.refusal is not None:
                    assert got.refusal == want, (kind, verb, key)
                else:
                    assert got.call == want, (kind, verb, key)
                    assert got.deprecated == []
                # the legacy reading (key as a top-level extra) folds the same
                legacy = fold_call(verb, kind, {key: "v"}, legal_flat=False)
                assert legacy.call == got.call or legacy.refusal is not None
                checked.add((kind, verb, key))
    for verb in ("put", "edit", "search"):
        assert _full_names(verb)
        for key in _full_names(verb):
            assert ("memory", verb, key) in checked
            assert ("todo", verb, key) in checked
    assert ("job", "search", "q") in checked


def _accepted(verb: str, kind: str) -> frozenset[str] | None:
    return _REAL_HANDLER_TOP_LEVEL(verb, kind)


@pytest.mark.db
def test_fold_routing_for_get_and_delete_follows_the_rule(
    booted: PrecisRuntime,
) -> None:
    core_names = {
        "get": {"id", "view", "q", "extent"},
        "delete": {"id", "mode", "reason", "dry_run"},
    }
    checked = set()
    for kind, handler in sorted(booted.hub.handlers.items()):
        for verb in ("get", "delete"):
            if getattr(handler, verb, None) is None:
                continue
            accepted = _accepted(verb, kind)
            for key in _full_names(verb):
                got = fold_call(verb, kind, {key: "v"}).call
                top = key in core_names[verb] or accepted is None or key in accepted
                want: dict[str, Any] = {"kind": kind}
                want.update({key: "v"} if top else {"args": {key: "v"}})
                assert got == want, (kind, verb, key)
                checked.add((kind, verb, key))
    for verb in ("get", "delete"):
        for key in core_names[verb]:
            assert ("memory", verb, key) in checked
            assert ("todo", verb, key) in checked
    assert ("job", "get", "id") in checked


#: Pinned pairs of T2 section 1.5 (an args key that is also a core-signature
#: name while the handler does not declare it): they must stay in ``args``.
T2_PAIRS: dict[tuple[str, str], set[str]] = {
    ("pcb", "put"): {
        "dry_run",
        "force",
        "name",
        "qty",
        "role",
        "source",
        "value",
    },
    (
        "structure",
        "put",
    ): {"max_steps", "model", "ops", "parent_id", "requested_by", "seeds", "source"},
    ("quest", "get"): {"kinds"},
}


@pytest.mark.db
def test_core_signature_names_in_a_handlers_args_spec_stay_in_args(
    booted: PrecisRuntime,
) -> None:
    """Computed from each handler's ``ARGS`` spec; the T2 pairs are a subset."""
    found: dict[tuple[str, str], set[str]] = {}
    for kind, handler in sorted(booted.hub.handlers.items()):
        spec = getattr(type(handler), "ARGS", None) or {}
        for verb, args_spec in spec.items():
            if verb not in ("get", "put", "edit", "delete", "search"):
                continue
            accepted = _accepted(verb, kind)
            if accepted is None:
                continue
            core = {"get": {"id", "view", "q", "extent"}}.get(verb, set())
            core = core | set(mcp_slim.CORE_PARAMS.get(verb, ()))
            for key in args_spec.keys:
                if key in _full_names(verb) and key not in accepted and key not in core:
                    found.setdefault((kind, verb), set()).add(key)
                    got = fold_call(verb, kind, {"args": {key: "v"}}).call
                    assert got.get("args") == {key: "v"}, (kind, verb, key)
                    assert key not in got, (kind, verb, key)
    for pair, names in T2_PAIRS.items():
        if pair[0] in booted.hub.handlers:
            assert names <= found.get(pair, set()), (pair, found.get(pair))


@pytest.mark.db
def test_handler_args_keys_that_are_core_names_route_by_how_they_are_written(
    booted: PrecisRuntime,
) -> None:
    """A handler's ``args=`` key that is also one of the verb's core names
    (``meta`` on pcb put, ``mode`` on structure put, ...) stays in ``args``
    when nested there (today's behaviour) but goes top-level when flat (the
    call form). Both are asserted so a change shows; the pairs are the
    wrappers' problem (T2/T3 report them)."""
    collisions: dict[tuple[str, str], set[str]] = {}
    for kind, handler in sorted(booted.hub.handlers.items()):
        spec = getattr(type(handler), "ARGS", None) or {}
        for verb, args_spec in spec.items():
            if verb not in mcp_slim.CORE_PARAMS:
                continue
            for key in args_spec.keys & set(mcp_slim.CORE_PARAMS[verb]):
                if key in ("kind", "args"):
                    continue
                collisions.setdefault((kind, verb), set()).add(key)
                nested = fold_call(verb, kind, {"args": {key: "v"}}).call
                flat = fold_call(verb, kind, {key: "v"}).call
                assert nested.get("args") == {key: "v"} and key not in nested
                assert flat[key] == "v" and "args" not in flat
    assert ("pcb", "put") in collisions or "pcb" not in booted.hub.handlers


# ── render / parse / extract ───────────────────────────────────────────────


def test_render_matches_the_documented_form() -> None:
    assert (
        render("get", "memory/get", id="me1")
        == 'get {"path": "memory/get", "id": "me1"}'
    )
    assert (
        render("create", "shelf/add", title="Dune")
        == 'create {"path": "shelf/add", "title": "Dune"}'
    )


def test_render_key_order_path_first_then_params_in_order() -> None:
    assert render("create", "a/put", z=1, a=2, m=3) == (
        'create {"path": "a/put", "z": 1, "a": 2, "m": 3}'
    )
    assert render("get", "a/get", id="x", path_note="p").startswith(
        'get {"path": "a/get", "id": "x"'
    )


def test_render_without_a_path_omits_the_key() -> None:
    assert (
        render("search", q="ligand", t="paper")
        == 'search {"q": "ligand", "t": "paper"}'
    )
    assert render("search", None, q="x") == 'search {"q": "x"}'
    assert render("get") == "get {}"


def test_render_keeps_unicode_and_default_separators() -> None:
    text = render("create", "memory/put", text="Grüße – 日本語 ✓")
    assert text == 'create {"path": "memory/put", "text": "Grüße – 日本語 ✓"}'
    assert "\\u" not in text
    assert ", " in render("get", "a/get", x=1, y=2)
    assert ": " in render("get", "a/get", x=1)


def test_render_nested_values() -> None:
    text = render(
        "create",
        "memory/put",
        tags=["a", "b"],
        meta={"k": [1, 2, {"z": None}], "ok": True},
        n=1.5,
    )
    assert text == (
        'create {"path": "memory/put", "tags": ["a", "b"], '
        '"meta": {"k": [1, 2, {"z": null}], "ok": true}, "n": 1.5}'
    )
    assert render("get", calls=[{"path": "a/get"}, {"path": "b/get"}]) == (
        'get {"calls": [{"path": "a/get"}, {"path": "b/get"}]}'
    )


RENDER_CASES: list[tuple[str, str | None, dict[str, Any]]] = [
    ("get", "memory/get", {"id": "me1"}),
    ("get", "memory/get", {}),
    ("get", None, {}),
    ("search", None, {"q": "x", "t": "paper", "page_size": 5}),
    ("create", "memory/put", {"text": 'quote " back\\slash\nnewline', "tags": ["a"]}),
    (
        "create",
        "memory/put",
        {"text": "Grüße 日本語 ✓ 𝔘", "meta": {"a": [1, {"b": None}]}},
    ),
    ("create", "calc/eval", {"expr": "{1} + {2}", "x": 1.25, "y": True}),
    ("destroy", "gripe/delete", {"id": "gr1", "reason": 'get {"path": "a/get"}'}),
    ("get", None, {"calls": [{"path": "a/get", "id": 1}, {"path": "b/get"}]}),
    ("get", "a/get", {"z": 1, "a": 2, "m": 3}),
]


@pytest.mark.parametrize("tool,path,params", RENDER_CASES)
def test_parse_inverts_render(
    tool: str, path: str | None, params: dict[str, Any]
) -> None:
    got = parse(render(tool, path, **params))
    assert got == (tool, path, params)
    assert list(got[2]) == list(params)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "get",
        "get {",
        "get {}x",
        "get []",
        "get 5",
        'get{"path": "a/get"}',
        'Get {"path": "a/get"}',
        'get  {"path": "a/get"} trailing words',
        'get {"path": 3}',
        'get {"path": ["a/get"]}',
        "get {'path': 'a/get'}",
        "memory/get {}",
    ],
)
def test_parse_refuses_what_is_not_one_call(text: str) -> None:
    with pytest.raises(ValueError):
        parse(text)


def test_extract_finds_calls_in_a_longer_text() -> None:
    a = render("get", "memory/get", id="me1")
    b = render("search", q="x {y}", t="paper")
    text = f"see {a}, or `{b}`.\nnext: {render('create', 'gripe/put', text='}{')}"
    found = extract(text)
    assert [(t, p) for _s, t, p, _a in found] == [
        ("get", "memory/get"),
        ("search", None),
        ("create", "gripe/put"),
    ]
    for (start, end), tool, path, params in found:
        assert parse(text[start:end]) == (tool, path, params)
    assert text[found[0][0][0] : found[0][0][1]] == a
    assert text[found[1][0][0] : found[1][0][1]] == b
    assert found[1][3] == {"q": "x {y}", "t": "paper"}


def test_extract_skips_what_is_not_a_call() -> None:
    texts = [
        "forget {x}",
        "the budget {} was raised",
        "memory/get {}",  # a path before the brace is not a tool call
        "get {not json}",
        'get {"path": 5}',
        "get{}",
        "widget {}",
        "get  {}",
        "no calls here",
        "",
    ]
    for text in texts:
        assert extract(text) == [], text


def test_extract_does_not_look_inside_a_call_it_found() -> None:
    inner = render("get", "a/get")
    outer = render("create", "memory/put", text=inner)
    found = extract(f"x {outer} y")
    assert len(found) == 1
    assert found[0][3] == {"text": inner}


def test_extract_tool_filter() -> None:
    text = 'put {"kind": "memory"} then get {"path": "a/get"}'
    assert [t for _s, t, _p, _a in extract(text)] == ["get"]
    assert [t for _s, t, _p, _a in extract(text, tools=None)] == ["put", "get"]
    assert [t for _s, t, _p, _a in extract(text, tools=("put",))] == ["put"]


def test_extract_unparseable_candidate_does_not_hide_the_next_call() -> None:
    good = render("get", "a/get", id="x")
    found = extract(f"get {{broken {good}")
    assert [(t, p) for _s, t, p, _a in found] == [("get", "a/get")]


def test_parse_reads_any_lower_case_tool_name() -> None:
    assert parse('put {"path": "a/put"}') == ("put", "a/put", {})
    assert parse('  my-tool_2 {"x": 1}\n') == ("my-tool_2", None, {"x": 1})


def test_parse_folds_a_null_path_and_refuses_a_path_that_is_not_a_string() -> None:
    assert parse('get {"path": null, "id": 1}') == ("get", None, {"id": 1})
    with pytest.raises(ValueError, match='"path" is a string'):
        parse('get {"path": 3}')


def test_parse_error_names_the_place_and_what_to_send() -> None:
    with pytest.raises(ValueError, match=r"`Forget \{\}` is not a call: start with"):
        parse("Forget {}")
    with pytest.raises(ValueError, match=r"the call `get \{.*` is not JSON: "):
        parse('get {"a": 1,}')
    with pytest.raises(ValueError, match="goes on after the closing brace"):
        parse('get {"a": 1} and more')


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_constant_that_is_not_json_is_refused_by_parse_and_skipped_by_extract(
    constant: str,
) -> None:
    broken = f'get {{"path": "a/get", "x": {constant}}}'
    with pytest.raises(ValueError, match="is not a JSON value"):
        parse(broken)
    found = extract(f"{broken} then {render('get', 'b/get')}")
    assert [(p, a) for _s, _t, p, a in found] == [("b/get", {})]


def test_extract_looks_inside_a_call_it_skipped_for_its_path() -> None:
    skipped = 'create {"path": 5, "note": "get {}", "n": 1}'
    text = f"x {skipped} y {render('get', 'z/get')}"
    found = extract(text)
    assert [(t, p, a) for _s, t, p, a in found] == [
        ("get", None, {}),
        ("get", "z/get", {}),
    ]
    start, end = found[0][0]
    assert text[start:end] == "get {}"
