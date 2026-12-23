"""verbcall (render_verb, kind_of_handle) and the renames table.

Holds old-form call text on purpose (the legacy shape is verbcall's input).
"""

from __future__ import annotations

import json
import keyword
from typing import Any

import pytest

from precis.mcpd import renames
from precis.mcpd.translate import Untranslatable
from precis.mcpd.verbcall import (
    TOOL,
    infer_kind_from_id,
    kind_of_handle,
    plan_call,
    render_verb,
)
from precis.utils import handle_registry


def test_tool_table_covers_the_seven_verbs() -> None:
    assert set(TOOL) == {"get", "search", "put", "edit", "tag", "link", "delete"}
    assert {TOOL[v] for v in TOOL} == {"get", "search", "create", "destroy"}


@pytest.mark.parametrize(
    "value, kind",
    [
        ("pa12", "paper"),
        ("pc345", "paper"),
        ("pa12~3", "paper"),
        ("me<N>", "memory"),
        ("fi…", "finding"),
        ("dc9", "draft"),
        ("md3", "markdown"),
        ("mi3", "md"),
        ("pw1", None),  # The Pathway plugin supplies this code on LEGACY.
        (["pa1", "pc2"], "paper"),
        (("me1", "me2"), "memory"),
        (["pa1", "me2"], None),
        ([], None),
        ("zz1", None),
        ("deck", None),
        ("648264", None),
        (12, None),
        (None, None),
    ],
)
def test_kind_of_handle(value: object, kind: str | None) -> None:
    assert kind_of_handle(value) == kind


def test_kind_of_handle_agrees_with_the_registry() -> None:
    for kind, code in handle_registry.KIND_CODES.items():
        assert kind_of_handle(f"{code}1") == kind
    for kind, code in handle_registry.CHUNK_CODES.items():
        assert kind_of_handle(f"{code}1") is not None


def test_infer_kind_from_id_forms() -> None:
    assert infer_kind_from_id("pa1") == ("paper", "pa1")
    assert infer_kind_from_id("memory:5") == ("memory", "5")
    assert infer_kind_from_id("¶intro") == ("draft", "¶intro")
    assert infer_kind_from_id("§wu22c~3") == ("paper", "wu22c~3")
    assert infer_kind_from_id(["memory:1", "memory:2"]) == ("memory", ["1", "2"])
    for bad in ("deck", "wu22c~312", 5, ["me1", "pa1"], "nokind:5"):
        with pytest.raises(Untranslatable):
            infer_kind_from_id(bad)


def test_render_verb_writes_params_in_the_given_order() -> None:
    text = render_verb("get", "memory", view="toc", id="me1", q="x")
    assert list(json.loads(text.removeprefix("get "))) == ["path", "view", "id", "q"]


def test_render_verb_never_raises() -> None:
    odd: list[tuple[str, object, dict[str, Any]]] = [
        ("nope", "memory", {"id": "me1"}),
        ("get", None, {}),
        ("get", "", {"id": {1, 2}}),
        ("get", ["a", "b"], {"id": "x"}),
        ("search", ["a", "b"], {"q": "x"}),
        ("put", "x", {"args": "not a dict", "tool": 1, "path": 2}),
        ("get", "calc", {"id": object()}),
        ("get", "time", {"q": 5}),
        ("search", "paper", {"k": 1, "limit": 2, "page_size": 3, "offset": "x"}),
    ]
    for verb, kind, params in odd:
        out = render_verb(verb, kind, **params)
        assert isinstance(out, str) and out


def test_render_verb_serialises_odd_values_as_strings() -> None:
    out = render_verb("get", "memory", id="me1", q={"a"})
    assert json.loads(out.removeprefix("get "))["q"] == "{'a'}"


def test_render_verb_passes_a_dict_args_in_old_shape() -> None:
    kwargs = {"id": "td1", "args": {"under": "tn1"}, "text": "t"}
    assert (
        render_verb("put", "todo", **kwargs)
        == 'create {"path": "todo/put", "id": "td1", "under": "tn1", "text": "t"}'
    )


def test_render_verb_a_kind_key_in_params_is_a_handler_key() -> None:
    out = render_verb("get", "handle", q="x", kind="memory")
    assert json.loads(out.removeprefix("get ")) == {
        "path": "handle/get",
        "q": "x",
        "candidate_kind": "memory",
    }


def test_plan_call_strict_refuses_what_lenient_writes() -> None:
    with pytest.raises(Untranslatable):
        plan_call("get", None, [("q", "x", False)], strict=True)
    assert plan_call("get", None, [("q", "x", False)]).path == "<kind>/get"


# --- renames --------------------------------------------------------------------------


def test_for_kind_shape_and_copies() -> None:
    assert renames.for_kind("cad") == {"get": {"file_path": "path"}}
    assert renames.for_kind("nothing") == {}
    got = renames.for_kind("se")
    got["get"]["x"] = "y"
    assert "x" not in renames.for_kind("se")["get"]


def test_renames_table_matches_plans_t2_section_6() -> None:
    expected = {
        ("cad", "get"): {"file_path": "path"},
        ("datasheet", "put"): {"file_path": "path"},
        ("se", "get"): {
            "file_path": "path",
            "from_": "from",
            "with_": "with",
            "node_kind": "kind",
        },
        ("structure", "get"): {"from_": "from", "with_": "with", "args_q": "args.q"},
        ("pcb", "put"): {"from_": "from", "args_meta": "args.meta"},
        ("pathway", "get"): {"class_": "class"},
        ("quest", "get"): {"class_": "class", "args_q": "args.q"},
        ("handle", "get"): {"candidate_kind": "kind"},
        # agentlog's /traces filter is a handler parameter named kind (S2.14)
        ("agentlog", "get"): {"searched_kind": "kind"},
        ("time", "get"): {"zone": "from"},
        # ARGS keys named like a core parameter (plans/T1 finding 2)
        ("datasheet", "edit"): {"args_reason": "args.reason"},
        ("paper", "put"): {"args_title": "args.title"},
        ("paper", "edit"): {"args_reason": "args.reason"},
        ("pathway", "search"): {"args_status": "args.status"},
        ("todo", "search"): {"args_scope": "args.scope"},
    }
    got = {
        (kind, verb): dict(pairs)
        for kind, verbs in renames.RENAMES.items()
        for verb, pairs in verbs.items()
    }
    assert got == expected


def test_renamed_names_are_legal_parameter_names() -> None:
    for verbs in renames.RENAMES.values():
        for pairs in verbs.values():
            assert len(set(pairs)) == len(pairs)
            for public in pairs:
                assert public.isidentifier() and not keyword.iskeyword(public)
                assert public not in renames.RESERVED_KEYS
                assert public not in {"kind", "call", "self"}


def test_to_wrapper() -> None:
    assert renames.to_wrapper("cad", "get", "path") == "file_path"
    assert renames.to_wrapper("cad", "put", "path") == "path"
    assert renames.to_wrapper(None, "get", "path") == "path"
    assert renames.to_wrapper("memory", "get", "id") == "id"
    # an ``args.<key>`` target renames only a key that was nested in ``args``
    assert renames.to_wrapper("paper", "put", "title") == "title"
    assert renames.to_wrapper("paper", "put", "title", nested=True) == "args_title"
    assert renames.to_wrapper("cad", "get", "path", nested=True) == "file_path"
