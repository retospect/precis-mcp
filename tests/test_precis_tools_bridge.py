"""Tests for :mod:`precis.utils.llm.precis_tools` — the verb-registry bridge.

The schema mapping + executor injection are pure (no DB); the one
registry-backed test just reads ``TOOL_REGISTRY`` (import-only, no runtime).
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.runtime import PrecisRuntime
from precis.utils.llm.precis_tools import (
    _json_schema_for,
    _spec_from_registry,
    precis_tool_specs,
    runtime_executor,
)

# ── annotation → JSON schema ───────────────────────────────────────────


def test_json_schema_scalar_string() -> None:
    assert _json_schema_for({"annotation": "str | None"}) == {"type": "string"}


def test_json_schema_id_union_collapses_to_string() -> None:
    # str | int | None → string (precis coerces "42"); models pass strings.
    assert _json_schema_for({"annotation": "str | int | None"}) == {"type": "string"}


def test_json_schema_list() -> None:
    got = _json_schema_for({"annotation": "list[str] | None", "is_list": True})
    assert got == {"type": "array", "items": {"type": "string"}}


def test_json_schema_dict() -> None:
    got = _json_schema_for({"annotation": "dict[str, Any] | None"})
    assert got == {"type": "object", "additionalProperties": True}


def test_json_schema_int_and_bool() -> None:
    assert _json_schema_for({"annotation": "int"}) == {"type": "integer"}
    assert _json_schema_for({"annotation": "bool"}) == {"type": "boolean"}


def test_json_schema_carries_description() -> None:
    got = _json_schema_for({"annotation": "str"}, description="the kind")
    assert got == {"type": "string", "description": "the kind"}


# ── registry → ToolSpec ────────────────────────────────────────────────


def test_spec_from_registry_builds_object_schema() -> None:
    info: dict[str, Any] = {
        "doc": "  read a ref  ",
        "parameters": {
            "kind": {"annotation": "str | None", "required": False},
            "id": {"annotation": "str | int | None", "required": True},
            "tags": {"annotation": "list[str]", "required": False, "is_list": True},
        },
        "cli_help": {"kind": "the kind axis"},
    }
    spec = _spec_from_registry("get", info)
    assert spec.name == "get"
    assert spec.description == "read a ref"  # doc stripped
    props = spec.parameters["properties"]
    assert props["kind"] == {"type": "string", "description": "the kind axis"}
    assert props["id"] == {"type": "string"}
    assert props["tags"] == {"type": "array", "items": {"type": "string"}}
    assert spec.parameters["required"] == ["id"]  # only the required arg


# ── executor injection ─────────────────────────────────────────────────


def test_runtime_executor_uses_injected_dispatch() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def disp(name: str, args: dict[str, Any]) -> str:
        seen.append((name, args))
        return f"dispatched:{name}"

    execute = runtime_executor(dispatch=disp)
    out = execute("search", {"q": "x"})
    assert out == "dispatched:search"
    assert seen == [("search", {"q": "x"})]


# ── the live registry (import-only, no runtime/DB) ─────────────────────


def test_precis_tool_specs_covers_verbs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "typed")
    specs = precis_tool_specs()
    names = {s.name for s in specs}
    assert {"get", "search", "put", "edit", "delete", "tag", "link"} <= names
    assert "more" not in names
    for s in specs:  # every advertised tool has an object-typed schema
        assert s.parameters["type"] == "object"
        assert isinstance(s.description, str)


def test_dispatch_specs_use_the_host_schemas(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_dispatch import Tool
    from mcp_dispatch.mcp_tools import schema

    monkeypatch.setenv("PRECIS_MCP_PROFILE", "dispatch")
    specs = precis_tool_specs()
    assert [s.name for s in specs] == ["get", "search", "create", "destroy"]
    for spec in specs:
        assert spec.parameters == schema(Tool(spec.name, spec.description))
    assert [s.name for s in precis_tool_specs(exclude=frozenset({"destroy"}))] == [
        "get",
        "search",
        "create",
    ]


@pytest.mark.parametrize(
    "tool,arguments,verb,payload",
    [
        (
            "get",
            {"path": "memory/get", "id": "me1"},
            "get",
            {"kind": "memory", "id": "me1"},
        ),
        (
            "search",
            {"t": "paper,patent", "q": "ligand"},
            "search",
            {"kind": "paper,patent", "q": "ligand"},
        ),
        ("search", {"q": "all"}, "search", {"q": "all"}),
        (
            "create",
            {"path": "memory/put", "text": "a", "foo": 1},
            "put",
            {"kind": "memory", "text": "a", "args": {"foo": 1}},
        ),
        (
            "create",
            {"path": "memory/edit", "id": "me1"},
            "edit",
            {"kind": "memory", "id": "me1"},
        ),
        (
            "create",
            {"path": "memory/tag", "add": ["x"]},
            "tag",
            {"kind": "memory", "add": ["x"]},
        ),
        (
            "create",
            {"path": "memory/link", "target": "me1"},
            "link",
            {"kind": "memory", "target": "me1"},
        ),
        (
            "destroy",
            {"path": "memory/delete", "id": "me1"},
            "delete",
            {"kind": "memory", "id": "me1"},
        ),
        (
            "get",
            {"path": "quest/get", "q": "one", "args_q": "two"},
            "get",
            {"kind": "quest", "q": "one", "args": {"q": "two"}},
        ),
    ],
)
def test_dispatch_executor_translates_to_legacy(
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    verb: str,
    payload: dict[str, Any],
) -> None:
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "dispatch")
    monkeypatch.setattr("precis.tools.mcp_slim._handler_top_level", lambda *_: None)
    seen = []

    def dispatch(name: str, args: dict[str, Any]) -> str:
        seen.append((name, args))
        return "receipt"

    execute = runtime_executor(dispatch)
    assert execute(tool, arguments) == "receipt"
    assert seen == [(verb, payload)]


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("put", {"kind": "memory"}),
        ("create", {"path": "memory/delete"}),
        ("destroy", {"path": "memory/typo"}),
        ("get", {"id": "me1"}),
        ("create", {"path": "memory/edit?"}),
        ("create", {"calls": [{"path": "memory/put"}]}),
        ("search", {"kind": "memory"}),
    ],
)
def test_dispatch_refusal_never_enters_runtime(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "dispatch")
    execute = runtime_executor(lambda *_: pytest.fail("unexpected dispatch"))
    assert execute(tool, arguments).startswith("[error:BadInput]")


def test_router_dispatch_profile_executes_only_advertised_tools(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> None:
    from precis.tools import core
    from precis.utils.llm import openai_tools, router

    def loop(client: Any, **kwargs: Any) -> openai_tools.AgentLoopResult:
        assert [spec.name for spec in kwargs["tools"]] == ["get"]
        execute = kwargs["execute"]
        assert execute("create", {"path": "memory/put"}).startswith("[tool-error]")
        result = execute("get", {"path": "handle/get", "id": 674030})
        return openai_tools.AgentLoopResult(
            final_text=result,
            turns_used=1,
            tool_calls_made=2,
            total_tokens=None,
            stop_reason="stop",
        )

    monkeypatch.setenv("PRECIS_MCP_PROFILE", "dispatch")
    monkeypatch.setattr(core, "_runtime", runtime_stateless)
    monkeypatch.setattr(openai_tools, "run_tool_loop", loop)
    result = router.run_oss_tool_loop(
        prompt="read",
        model="test",
        local_url="http://localhost",
        tool_allowlist=frozenset({"get"}),
    )
    assert "674030 = gentle beacon" in result.final_text
