"""Retry safety requires complete wire evidence, never missing ledger rows."""

from __future__ import annotations

import json
from typing import Any

import pytest

from precis.workers.halt_retry import assess_halt_retry


def _stream(*events: dict[str, Any]) -> str:
    return "\n".join(
        json.dumps(event)
        for event in (
            {"type": "system", "subtype": "init"},
            *events,
            {"type": "result", "subtype": "success", "is_error": False},
        )
    )


def _call(name: str = "mcp__precis__get", **args: Any) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": "call-1", "name": name, "input": args}
            ]
        },
    }


def _result(*, error: bool = False) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "is_error": error,
                }
            ]
        },
    }


def test_complete_no_tool_tick_is_retry_safe() -> None:
    assert assess_halt_retry(_stream())[0]


@pytest.mark.parametrize("error", [False, True])
def test_completed_read_is_retry_safe_even_when_it_failed(error: bool) -> None:
    assert assess_halt_retry(
        _stream(
            _call(kind="memory", id="me1", extent="fisheye+2hop"),
            _result(error=error),
        )
    )[0]


@pytest.mark.parametrize(
    "name,args",
    [
        ("mcp__precis__put", {"kind": "memory", "text": "new claim"}),
        ("mcp__precis__get", {"kind": "part", "id": "C25804"}),
        ("mcp__precis__get", {"kind": "memory", "id": "me1", "op": "process"}),
        (
            "mcp__precis__get",
            {"kind": "memory", "id": "me1", "args": {"process": True}},
        ),
        ("mcp__precis__get", {"kind": "memory", "id": "me1", "mode": "process"}),
        ("mcp__precis__get", {"kind": "memory", "id": "me1", "view": "unknown"}),
        ("mcp__precis__search", {"kind": "*", "q": "query"}),
        ("Bash", {"command": "touch file"}),
        ("Agent", {"prompt": "write something"}),
        ("mcp__precis__precis", {"command": "put memory", "text": "claim"}),
        ("unknown", {}),
    ],
)
def test_potential_writes_require_human_review_even_after_success(
    name: str, args: dict[str, Any]
) -> None:
    assert not assess_halt_retry(_stream(_call(name, **args), _result()))[0]


def test_missing_read_result_is_not_a_complete_audit() -> None:
    assert not assess_halt_retry(_stream(_call(kind="memory", id="me1")))[0]


def test_orphan_tool_result_catches_missing_invocation() -> None:
    assert not assess_halt_retry(_stream(_result()))[0]


def test_sidechain_write_is_not_ignored() -> None:
    call = _call("mcp__precis__put", kind="memory", text="a subagent claim")
    call["parent_tool_use_id"] = "sidechain"
    assert not assess_halt_retry(_stream(call, _result()))[0]


@pytest.mark.parametrize(
    "audit",
    [
        "",
        "plain text halt conclusion",
        "{}",
        "[]",
        '{"type":"system","subtype":"init"}',
        '{"type":"result","is_error":false}',
        _stream() + "\n…(truncated)",
        _stream().replace('"is_error": false', '"is_error": null'),
    ],
)
def test_unavailable_or_incomplete_audit_fails_closed(audit: str) -> None:
    assert not assess_halt_retry(audit)[0]


def test_duplicate_invocation_fails_closed() -> None:
    call = _call(kind="memory", id="me1")
    assert not assess_halt_retry(_stream(call, call, _result()))[0]


def test_query_variant_is_explicitly_read_only() -> None:
    assert assess_halt_retry(
        _stream(
            _call("mcp__precis__search", kind="taxon", q="term", args={"under": "tn1"}),
            _result(),
        )
    )[0]


# ── the ``dispatch`` call form: judged through ``wire.to_legacy`` ─────────


@pytest.mark.parametrize(
    "name,args",
    [
        ("mcp__precis__get", {"path": "memory/get", "id": "me1"}),
        ("mcp__precis__get", {"path": "skill/get", "id": "precis-overview"}),
        (
            "mcp__precis__get",
            {"path": "markdown/get", "id": "x", "view": "toc", "depth": 2},
        ),
        ("mcp__precis__get", {"path": "memory/get", "id": "me1", "view": "fisheye"}),
        ("mcp__precis__search", {"t": "taxon", "q": "term"}),
        ("mcp__precis__search", {"t": "taxon", "q": "term", "under": "tn1"}),
        ("mcp__precis__search", {"t": "memory", "q": "term", "mode": "lexical"}),
        ("mcp__precis__search", {"t": "memory", "q": "term", "k": 5}),
    ],
)
def test_dispatch_form_proven_reads_are_retry_safe(
    name: str, args: dict[str, Any]
) -> None:
    assert assess_halt_retry(_stream(_call(name, **args), _result()))[0]


@pytest.mark.parametrize(
    "name,args",
    [
        # the write tools never count, whatever the path says
        ("mcp__precis__create", {"path": "memory/put", "text": "claim"}),
        ("mcp__precis__create", {"path": "memory/get", "id": "me1"}),
        ("mcp__precis__destroy", {"path": "memory/delete", "id": "me1"}),
        ("mcp__precis__share", {"path": "memory/get", "id": "me1"}),
        # a write path sent through a read tool
        ("mcp__precis__get", {"path": "memory/put", "text": "claim"}),
        ("mcp__precis__get", {"path": "memory/edit", "id": "me1", "text": "x"}),
        ("mcp__precis__get", {"path": "memory/delete", "id": "me1"}),
        # a kind-specific action is a compute door, not an ordinary read
        ("mcp__precis__get", {"path": "memory/process", "id": "me1"}),
        ("mcp__precis__get", {"path": "part/lookup", "id": "C25804"}),
        # kind outside the allowlist
        ("mcp__precis__get", {"path": "part/get", "id": "C25804"}),
        ("mcp__precis__get", {"path": "paper/get", "id": "pa1"}),
        # malformed or smuggled paths
        ("mcp__precis__get", {"path": "memory", "id": "me1"}),
        ("mcp__precis__get", {"path": "memory/get/extra", "id": "me1"}),
        ("mcp__precis__get", {"path": "../memory/get", "id": "me1"}),
        ("mcp__precis__get", {"path": "memory/get?", "id": "me1"}),
        ("mcp__precis__get", {"path": 7, "id": "me1"}),
        ("mcp__precis__get", {"path": "", "id": "me1"}),
        ("mcp__precis__get", {"path": "memory/get", "kind": "part", "id": "x"}),
        ("mcp__precis__get", {"path": "memory/get", "t": "memory", "id": "me1"}),
        ("mcp__precis__get", {"path": "memory/get", "args": {"path": "x/put"}}),
        # extras outside the read allowlist, flat or nested
        ("mcp__precis__get", {"path": "memory/get", "id": "me1", "op": "process"}),
        (
            "mcp__precis__get",
            {"path": "memory/get", "id": "me1", "args": {"process": True}},
        ),
        ("mcp__precis__get", {"path": "memory/get", "id": "me1", "mode": "x"}),
        ("mcp__precis__get", {"path": "memory/get", "id": "me1", "view": "bogus"}),
        ("mcp__precis__get", {"path": "memory/get", "id": "me1", "calls": []}),
        # search: no kind, wildcard, comma list, a path
        ("mcp__precis__search", {"q": "term"}),
        ("mcp__precis__search", {"t": "*", "q": "term"}),
        ("mcp__precis__search", {"t": "memory,paper", "q": "term"}),
        ("mcp__precis__search", {"t": "", "q": "term"}),
        ("mcp__precis__search", {"t": 3, "q": "term"}),
        ("mcp__precis__search", {"path": "memory/get", "q": "term"}),
        ("mcp__precis__search", {"path": "search?", "q": "term"}),
        ("mcp__precis__search", {"t": "memory", "q": "x", "path": "memory/get"}),
        ("mcp__precis__search", {"t": "memory", "q": "x", "op": "write"}),
        ("mcp__precis__search", {"t": "taxon", "q": "x", "args": {"x": 1}}),
        ("mcp__precis__search", {"t": "taxon", "q": "x", "args": "no"}),
    ],
)
def test_dispatch_form_that_is_not_a_proven_read_fails_closed(
    name: str, args: dict[str, Any]
) -> None:
    assert not assess_halt_retry(_stream(_call(name, **args), _result()))[0]


def test_dispatch_form_is_judged_by_shape_without_a_runtime() -> None:
    """The new form is judged from the path or ``t`` and the flat keys alone:
    no wire fold, so no process runtime is built inside a worker."""
    from precis.workers import halt_retry

    assert not hasattr(halt_retry, "to_legacy")
    read = halt_retry._query_is_read
    assert read("mcp__precis__get", {"path": "memory/get", "id": "me1"})
    assert read("mcp__precis__search", {"t": "memory", "q": "x", "k": 5})


@pytest.mark.parametrize(
    "name,args",
    [
        # a verb other than get on the get tool is not a read
        ("mcp__precis__get", {"path": "memory/put", "id": "me1"}),
        # a kind outside the allowlist, or no kind at all
        ("mcp__precis__search", {"t": "*", "q": "x"}),
        ("mcp__precis__search", {"t": "memory,paper", "q": "x"}),
        ("mcp__precis__search", {"q": "x", "path": "memory/search"}),
        # a malformed path
        ("mcp__precis__get", {"path": "memory", "id": "me1"}),
        ("mcp__precis__get", {"path": 3, "id": "me1"}),
        # an argument no read takes
        ("mcp__precis__get", {"path": "memory/get", "id": "me1", "text": "x"}),
    ],
)
def test_dispatch_form_shape_check_fails_closed(
    name: str, args: dict[str, Any]
) -> None:
    from precis.workers import halt_retry

    assert halt_retry._query_is_read(name, args) is False
