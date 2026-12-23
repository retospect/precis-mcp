"""Every MCP wrapper passes ``mcp-dispatch check``, with its examples run (no database).

The library's check reads what an assistant will read: each action's first
line, ``Args:`` (one entry per parameter, an ``e.g.`` value in each), ``Returns:``
and one ``Example:`` that the registry accepts. ``integrity(..., call=DryCall)``
also runs every example once against ``DryCall``, which refuses a key the
handler would refuse. Select one kind with ``-k <kind>``.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp_dispatch import Dispatch, check

from precis.mcpd.kinds._forward import forward
from tests._mcpd_drycall import PRECIS_TOOLS, DryCall, inventory, route, wrapper_kinds

KINDS, _COMPLETE = wrapper_kinds()

#: precis keeps every argument of a kind flat, so a page is long (the library's
#: own cap is 2,000 characters); the largest estimated page is about 11,000.
MAX_DOC = 12_000


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_wrapper_passes_the_check(kind: str) -> None:
    found = check.integrity(
        {kind: KINDS[kind]},
        tools=PRECIS_TOOLS,
        call=DryCall,
        builtin_skills=False,  # the kind `skill` has its own wrapper
        doc_limit=MAX_DOC,
    )
    assert found == [], "\n".join(found)


def test_the_whole_host_passes_the_check() -> None:
    dispatch = Dispatch(
        PRECIS_TOOLS, skill_search="words", builtin_skills=False, doc_limit=MAX_DOC
    )
    for kind, cls in KINDS.items():
        dispatch.add(kind, cls)
    found = check.problems(dispatch)
    assert found == [], "\n".join(found)


# ── forward and DryCall ───────────────────────────────────────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str, dict[str, Any]]] = []

    def verb(self, verb: str, kind: str, /, **flat: Any) -> str:
        self.seen.append((verb, kind, flat))
        return "answer"


def test_forward_leaves_out_unset_arguments_and_the_frame() -> None:
    call = _Recorder()
    values = {"self": object(), "call": call, "id": "jo101", "view": None}
    assert forward(call, "get", "job", values) == "answer"
    assert call.seen == [("get", "job", {"id": "jo101"})]


def test_forward_hands_a_renamed_argument_over_under_the_handlers_key() -> None:
    call = _Recorder()
    forward(
        call, "get", "cad", {"call": call, "file_path": "a.step"}, {"file_path": "path"}
    )
    assert call.seen == [("get", "cad", {"path": "a.step"})]


def test_forward_puts_an_args_target_into_an_explicit_args_dict() -> None:
    call = _Recorder()
    forward(
        call,
        "put",
        "paper",
        {"call": call, "paper_title": "A title", "year": 2021, "id": None},
        {"paper_title": "args.title"},
    )
    assert call.seen == [("put", "paper", {"args": {"title": "A title"}, "year": 2021})]


def test_forward_sends_no_args_dict_when_no_target_needs_one() -> None:
    call = _Recorder()
    forward(
        call,
        "put",
        "paper",
        {"call": call, "year": 2021},
        {"paper_title": "args.title"},
    )
    assert "args" not in call.seen[0][2]


def test_dry_call_checks_the_keys_of_an_explicit_args_dict() -> None:
    DryCall().verb("get", "job", args={"view": "result"})
    with pytest.raises(AssertionError, match="takes no argument"):
        DryCall().verb("get", "job", args={"nonsense": 1})


def test_forward_keeps_falsy_values_that_are_set() -> None:
    call = _Recorder()
    forward(call, "search", "job", {"call": call, "q": "", "page_size": 0})
    assert call.seen[0][2] == {"q": "", "page_size": 0}


def test_job_actions_reach_the_host_with_the_handlers_keys() -> None:
    dry = DryCall()
    check.integrity(
        {"job": KINDS["job"]},
        tools=PRECIS_TOOLS,
        call=lambda: dry,
        builtin_skills=False,
        doc_limit=MAX_DOC,
    )
    assert {(c.verb, c.kind) for c in dry.calls} >= {
        ("get", "job"),
        ("search", "job"),
        ("put", "job"),
        ("tag", "job"),
        ("link", "job"),
    }


def test_dry_call_refuses_a_key_the_handler_would_refuse() -> None:
    with pytest.raises(AssertionError, match="takes no argument"):
        DryCall().verb("get", "job", id="jo101", nonsense=1)


def test_dry_call_routes_flat_keys_like_the_host() -> None:
    cls = inventory.handler_kinds()["job"]
    # The same public fields survive a flat call and the dry-run check.
    top, args = route(
        cls, "put", {"text": "work", "parent_id": 321, "job_type": "report"}
    )
    assert set(top) | set(args) == {"text", "parent_id", "job_type"}
    assert "text" in top and not top.keys() & args.keys()
    top_get, rest = route(cls, "get", {"id": "jo101", "view": "result"})
    assert top_get == {"id": "jo101", "view": "result"} and not rest
