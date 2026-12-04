"""``precis.utils.callform.render`` writes the call text ``mcp_dispatch.calltext``
writes.

The geom wheel imports ``callform`` and cannot depend on mcp-dispatch, so
precis keeps its own writer; this holds it to the library's, which also reads
what it writes (:mod:`precis.mcpd.calls`).
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp_dispatch import calltext

from precis.utils.callform import render

#: ``(tool, path, params)`` as precis's ``render`` takes them. The library takes
#: one ``arguments`` dict; ``path`` first when given, none when ``None``.
CASES: list[tuple[str, str | None, dict[str, Any]]] = [
    ("get", "memory/get", {"id": "me1"}),
    ("get", "memory/get", {}),
    ("get", None, {}),
    ("search", None, {"q": "ligand", "t": "paper", "page_size": 5}),
    ("create", "a/put", {"z": 1, "a": 2, "m": 3}),
    (
        "create",
        "memory/put",
        {"tags": ["a", "b"], "meta": {"k": [1, 2, {"z": None}], "ok": True}, "n": 1.5},
    ),
    ("create", "memory/put", {"text": "Grüße – 日本語 ✓ 𝔘", "k": {"é": ["ü"]}}),
    ("create", "memory/put", {"text": 'quote " back\\slash\nnewline\ttab'}),
    ("create", "calc/eval", {"expr": "{1} + {2}", "x": 1.25, "y": False}),
    ("destroy", "gripe/delete", {"id": "gr1", "reason": 'get {"path": "a/get"}'}),
    ("get", "a/get", {"id": None, "view": None}),
    ("get", "a/get", {"n": 2**70, "f": 1e22, "g": -0.0}),
    ("get", None, {"calls": [{"path": "a/get", "id": 1}, {"path": "b/get"}]}),
    ("get", None, {"calls": []}),
    ("get", "a/get", {"path_note": "p", "tool_name": "t"}),
]


def _library(tool: str, path: str | None, params: dict[str, Any]) -> str:
    arguments = params if path is None else {"path": path, **params}
    return calltext.render(tool, arguments)


@pytest.mark.parametrize("tool,path,params", CASES)
def test_precis_render_writes_what_the_library_writes(
    tool: str, path: str | None, params: dict[str, Any]
) -> None:
    assert render(tool, path, **params) == _library(tool, path, params)


@pytest.mark.parametrize("tool,path,params", CASES)
def test_the_library_reads_what_precis_render_writes(
    tool: str, path: str | None, params: dict[str, Any]
) -> None:
    text = render(tool, path, **params)
    arguments = params if path is None else {"path": path, **params}
    assert calltext.parse(text, tools=None) == (tool, arguments)
    assert list(calltext.parse(text, tools=None)[1]) == list(arguments)


def test_a_value_that_is_not_json_raises_the_same_error_in_both() -> None:
    with pytest.raises(TypeError):
        render("get", "a/get", x={1})
    with pytest.raises(TypeError):
        calltext.render("get", {"path": "a/get", "x": {1}})
