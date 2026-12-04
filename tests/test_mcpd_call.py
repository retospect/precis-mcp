"""Contract between a wrapper, the full core verb and the dispatch host."""

from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import Context
from mcp.types import CallToolResult, ImageContent, TextContent

from precis.mcpd.call import PrecisCall, ToolResult
from precis.runtime import PrecisRuntime
from precis.tools import TOOL_REGISTRY, core, mcp_slim


@pytest.fixture(autouse=True)
def stateless(
    monkeypatch: pytest.MonkeyPatch, runtime_stateless: PrecisRuntime
) -> None:
    monkeypatch.setattr(core, "_runtime", runtime_stateless)


def test_flat_and_explicit_args_reach_full_verb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock(return_value="fitted answer\nnext line\n")
    monkeypatch.setitem(TOOL_REGISTRY["get"], "func", run)
    monkeypatch.setattr(mcp_slim, "_handler_top_level", lambda *_: {"project"})
    ctx: Context = Context()
    call = PrecisCall(ctx, "get")
    assert call.result is None
    # project is a full get parameter. A wrapper may explicitly target
    # args.project even when the ordinary fold would promote that name.
    explicit = {"project": "nested", "nullable": None}
    text = call.verb(
        "get",
        "handle",
        id=17,
        project="top",
        kind="paper",
        comment="voice",
        q=None,
        args=explicit,
    )
    run.assert_called_once_with(
        ctx=ctx,
        kind="handle",
        id=17,
        project="top",
        args={
            "kind": "paper",
            "project": "nested",
            "nullable": None,
            "comment": "voice",
        },
    )
    assert explicit == {"project": "nested", "nullable": None}
    assert text == "fitted answer\nnext line\n"
    assert call.result == ToolResult(text, False, [])


def test_result_keeps_images_and_joins_text(monkeypatch: pytest.MonkeyPatch) -> None:
    images = [
        ImageContent(type="image", mimeType="image/png", data="YQ=="),
        ImageContent(type="image", mimeType="image/jpeg", data="Yg=="),
    ]
    answer = CallToolResult(
        content=[
            TextContent(type="text", text="fitted body"),
            images[0],
            TextContent(type="text", text="hint footer"),
            images[1],
        ]
    )
    monkeypatch.setitem(TOOL_REGISTRY["get"], "func", Mock(return_value=answer))
    call = PrecisCall(None, "get")
    assert call.verb("get", "handle", id=17) == "fitted body\nhint footer"
    assert call.result == ToolResult("fitted body\nhint footer", False, images)


def test_real_handle_without_context() -> None:
    call = PrecisCall(None, "get")
    text = call.verb("get", "handle", id=674030)
    assert "674030 = gentle beacon" in text
    assert text == core.get(kind="handle", id=674030)
    assert call.result == ToolResult(text, False, [])


def test_real_core_refusal_is_preserved() -> None:
    call = PrecisCall(None, "get")
    expected = core.get(kind="handle", args={"id": 3})
    assert isinstance(expected, CallToolResult) and expected.isError
    text = call.verb("get", "handle", args={"id": 3})
    assert text == expected.content[0].text
    assert call.result == ToolResult(text, True, [])


def test_bad_keyword_fails_signature_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock()
    monkeypatch.setitem(TOOL_REGISTRY["tag"], "func", run)
    call = PrecisCall(None, "create")
    text = call.verb("tag", "memory", stray=True)
    assert "[error:BadInput] tag(...):" in text
    assert "unexpected keyword argument 'stray'" in text
    assert call.result == ToolResult(text, True, [])
    run.assert_not_called()


def test_typeerror_inside_core_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(side_effect=TypeError("inside core"))
    monkeypatch.setitem(TOOL_REGISTRY["get"], "func", run)
    with pytest.raises(TypeError, match="inside core"):
        PrecisCall(None, "get").verb("get", "handle")
    run.assert_called_once_with(kind="handle", ctx=None)


@pytest.mark.parametrize(
    ("tool", "verb"),
    [
        ("destroy", "put"),
        ("unknown", "get"),
        ("get", "unknown"),
    ],
)
def test_tool_verb_mismatch_is_refused(
    monkeypatch: pytest.MonkeyPatch, tool: str, verb: str
) -> None:
    monkeypatch.delitem(TOOL_REGISTRY, verb, raising=False)
    call = PrecisCall(None, tool)
    text = call.verb(verb, "handle")
    assert text.startswith("[error:BadInput]")
    assert verb in text and tool in text
    assert call.result == ToolResult(text, True, [])


@pytest.mark.parametrize("params", [{"page": 2}, {"args": {"limit": 4}}])
def test_search_fold_refusal_stops_before_core(
    monkeypatch: pytest.MonkeyPatch, params: dict
) -> None:
    run = Mock()
    monkeypatch.setitem(TOOL_REGISTRY["search"], "func", run)
    call = PrecisCall(None, "search")
    text = call.verb("search", None, **params)
    assert text.startswith("[error:BadInput]")
    assert call.result == ToolResult(text, True, [])
    run.assert_not_called()


def test_search_fold_checks_both_argument_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock(return_value="rows")
    monkeypatch.setitem(TOOL_REGISTRY["search"], "func", run)
    call = PrecisCall(None, "search")
    assert call.verb("search", None, page=2, args={"sort": "recency"}) == "rows"
    run.assert_called_once_with(ctx=None, args={"page": 2, "sort": "recency"})
