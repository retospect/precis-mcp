"""The capability grammar (verb class + kind) judges a call in the dispatch form
exactly as it judges its legacy twin.

``wire.to_legacy`` supplies the verb and the kind; ``core._capability_refusal``
is the one function both the request boundary and the dispatch backstop call.
The whole rule-by-form matrix is ``tests/test_mcpd_scope_matrix.py``; this file
pins the grammar itself, one row per decision, with both forms written out.
"""

from __future__ import annotations

import pytest

from precis.runtime import PrecisRuntime
from precis.tools import core

# The capability grammar (verb class + kind) judges a call in the dispatch form
# exactly as it judges its legacy twin: ``wire.to_legacy`` supplies the verb
# and the kind. Each row is (scopes, new tool, new arguments, legacy verb,
# legacy payload, allowed); both sides are written out by hand.
_CAP_ROWS: list[tuple[tuple[str, ...], str, dict, str, dict, bool]] = [
    (
        ("read",),
        "get",
        {"path": "paper/get", "id": "pa1"},
        "get",
        {"kind": "paper", "id": "pa1"},
        True,
    ),
    (("read",), "search", {"q": "x"}, "search", {"q": "x"}, True),
    (
        ("read",),
        "search",
        {"t": "*", "q": "x"},
        "search",
        {"kind": "*", "q": "x"},
        True,
    ),
    (
        ("read",),
        "create",
        {"path": "memory/put", "text": "x"},
        "put",
        {"kind": "memory", "text": "x"},
        False,
    ),
    (
        ("read",),
        "destroy",
        {"path": "memory/delete", "id": "me1"},
        "delete",
        {"kind": "memory", "id": "me1"},
        False,
    ),
    (
        ("read:memory",),
        "get",
        {"path": "memory/get", "id": "me1"},
        "get",
        {"kind": "memory", "id": "me1"},
        True,
    ),
    (
        ("read:memory",),
        "get",
        {"path": "paper/get", "id": "pa1"},
        "get",
        {"kind": "paper", "id": "pa1"},
        False,
    ),
    (
        ("read:memory",),
        "search",
        {"t": "memory", "q": "x"},
        "search",
        {"kind": "memory", "q": "x"},
        True,
    ),
    (("read:memory",), "search", {"q": "x"}, "search", {"q": "x"}, False),
    (
        ("read:memory",),
        "search",
        {"t": "*", "q": "x"},
        "search",
        {"kind": "*", "q": "x"},
        False,
    ),
    (
        ("read:memory",),
        "search",
        {"t": "memory,paper", "q": "x"},
        "search",
        {"kind": "memory,paper", "q": "x"},
        False,
    ),
    (("read:memory",), "get", {"path": "memory/?"}, "get", {"kind": "memory"}, True),
    (("read:memory",), "get", {"path": "?"}, "get", {}, False),
    (
        ("read:memory",),
        "create",
        {"path": "memory/destroy", "id": "me1"},
        "put",
        {"kind": "memory", "id": "me1"},
        False,
    ),
    (
        ("write:memory",),
        "create",
        {"path": "memory/put", "text": "x"},
        "put",
        {"kind": "memory", "text": "x"},
        True,
    ),
    (
        ("write:memory",),
        "create",
        {"path": "memory/destroy", "id": "me1"},
        "put",
        {"kind": "memory", "id": "me1"},
        True,
    ),
    (
        ("write:memory",),
        "destroy",
        {"path": "memory/delete", "id": "me1"},
        "delete",
        {"kind": "memory", "id": "me1"},
        True,
    ),
    (
        ("write:memory",),
        "destroy",
        {"path": "paper/delete", "id": "pa1"},
        "delete",
        {"kind": "paper", "id": "pa1"},
        False,
    ),
    (
        ("write:memory",),
        "get",
        {"path": "memory/get", "id": "me1"},
        "get",
        {"kind": "memory", "id": "me1"},
        True,
    ),
    (("write:memory",), "search", {"q": "x"}, "search", {"q": "x"}, False),
    (
        ("write:gripe", "read"),
        "create",
        {"path": "gripe/put", "text": "x"},
        "put",
        {"kind": "gripe", "text": "x"},
        True,
    ),
    (
        ("write:gripe", "read"),
        "create",
        {"path": "memory/put", "text": "x"},
        "put",
        {"kind": "memory", "text": "x"},
        False,
    ),
    (
        ("feed",),
        "get",
        {"path": "memory/get", "id": "me1"},
        "get",
        {"kind": "memory", "id": "me1"},
        False,
    ),
    (("feed",), "search", {"q": "x"}, "search", {"q": "x"}, False),
]


@pytest.mark.parametrize(
    ("scopes", "tool", "arguments", "verb", "payload", "allowed"),
    _CAP_ROWS,
    ids=[f"{r[0]}-{r[1]}-{r[2]}" for r in _CAP_ROWS],
)
def test_capability_scopes_judge_a_dispatch_call_as_its_legacy_twin(
    monkeypatch: pytest.MonkeyPatch,
    runtime_stateless: PrecisRuntime,
    scopes: tuple[str, ...],
    tool: str,
    arguments: dict,
    verb: str,
    payload: dict,
    allowed: bool,
) -> None:
    from precis.mcp_identity import CapabilityIdentity
    from precis.mcpd import wire

    monkeypatch.setattr(core, "_runtime", runtime_stateless)
    cap = CapabilityIdentity(1, 1, "t", scopes)
    judged = wire.to_legacy(tool, arguments)
    assert not isinstance(judged, wire.Refusal), judged
    assert (core._capability_refusal(cap, *judged) is None) is allowed
    assert (core._capability_refusal(cap, verb, payload) is None) is allowed


@pytest.mark.parametrize("scopes", [("read",), ("read:memory",), ("write:memory",)])
def test_a_call_the_adapter_cannot_judge_is_never_a_capability_call(
    monkeypatch: pytest.MonkeyPatch,
    runtime_stateless: PrecisRuntime,
    scopes: tuple[str, ...],
) -> None:
    """A ``Refusal`` is the verb ``""`` the gates see, which no scope covers."""
    from precis.mcp_identity import CapabilityIdentity, capability_call_allowed
    from precis.mcpd import wire

    monkeypatch.setattr(core, "_runtime", runtime_stateless)
    assert not capability_call_allowed(scopes, "", None)
    assert not capability_call_allowed(scopes, "", {"memory"})
    cap = CapabilityIdentity(1, 1, "t", scopes)
    for tool, arguments in (
        ("get", {"path": "memory/put", "text": "x"}),
        ("create", {"path": "memory/get", "id": "me1"}),
        ("search", {"t": 7}),
        ("share", {"path": "memory/get"}),
    ):
        judged = wire.to_legacy(tool, arguments)
        assert isinstance(judged, wire.Refusal)
        assert core._capability_refusal(cap, "", {}) is not None
