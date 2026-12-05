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
    values = {"self": object(), "call": call, "id": "ma_alpha", "view": None}
    assert forward(call, "get", "machine", values) == "answer"
    assert call.seen == [("get", "machine", {"id": "ma_alpha"})]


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
    DryCall().verb("get", "machine", args={"rel": "related-to"})
    with pytest.raises(AssertionError, match="takes no argument"):
        DryCall().verb("get", "machine", args={"nonsense": 1})


def test_forward_keeps_falsy_values_that_are_set() -> None:
    call = _Recorder()
    forward(call, "search", "machine", {"call": call, "q": "", "page_size": 0})
    assert call.seen[0][2] == {"q": "", "page_size": 0}


def test_machine_actions_reach_the_host_with_the_handlers_keys() -> None:
    dry = DryCall()
    check.integrity(
        {"machine": KINDS["machine"]},
        tools=PRECIS_TOOLS,
        call=lambda: dry,
        builtin_skills=False,
        doc_limit=MAX_DOC,
    )
    assert {(c.verb, c.kind) for c in dry.calls} >= {
        ("get", "machine"),
        ("search", "machine"),
        ("put", "machine"),
        ("tag", "machine"),
        ("link", "machine"),
    }


def test_dry_call_refuses_a_key_the_handler_would_refuse() -> None:
    with pytest.raises(AssertionError, match="takes no argument"):
        DryCall().verb("get", "machine", id="ma_alpha", nonsense=1)


def test_dry_call_routes_flat_keys_like_the_host() -> None:
    cls = inventory.handler_kinds()["machine"]
    # every key of machine's put is a parameter the handler declares and the
    # core put carries: all go top-level
    top, args = route(cls, "put", {"id": "gamma", "platform": "Linux", "role": "w"})
    assert set(top) == {"id", "platform", "role"} and not args
    top_get, _ = route(cls, "get", {"id": "ma_alpha", "extent": "fisheye"})
    assert top_get == {"id": "ma_alpha", "extent": "fisheye"}


@pytest.mark.needs_kind("pcb")  # no other handler reads `meta` from args
def test_dry_call_refuses_a_flat_key_that_collides_with_a_core_parameter() -> None:
    # pcb put reads `meta` from args, but a flat `meta` is the core put's own
    # parameter and would go top-level
    with pytest.raises(AssertionError, match=r"args\.<key>"):
        DryCall().verb("put", "pcb", id="board", meta={"note": "a"})
    dry = DryCall()
    dry.verb("put", "pcb", id="board", args={"meta": {"note": "a"}})
    assert dry.calls[0].args == {"meta": {"note": "a"}}
