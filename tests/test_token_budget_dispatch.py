"""Cold-start token budget of the ``dispatch`` profile (T1 plan, 1.6).

``tests/test_token_budget.py`` pins the ``typed`` profile (seven tools,
about 12 KB of ``tools/list`` plus the instructions). This file pins what an
assistant reads first under ``PRECIS_MCP_PROFILE=dispatch``: four tools and the
instructions. Measured when this file was written (bytes):

- ``tools/list`` as sent: 3,927 (wire shape name + description + schema: 3,503);
  descriptions 412 / 404 / 362 / 286
- instructions, clean runtime: 787 (the static core is ``texts.INSTRUCTIONS``)
- first read (``tools/list`` + instructions): 4,714

The caps below are the plan's (``tools/list`` under 6 KB, every description
under 1 KB, instructions under 2 KB clean and 4 KB with every feature) and one
tighter pin on the first read as a whole. The schema of the four tools is fixed
by the library and does not grow with the number of kinds; what grows with the
kinds is the ``Kinds:`` line of the instructions, checked with a full set.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.test_token_budget import _server_with_profile

TOOLS_LIST_CAP = 6 * 1024
DESCRIPTION_CAP = 1024
INSTRUCTIONS_CAP = 2 * 1024
INSTRUCTIONS_FEATURES_CAP = 4 * 1024
#: tools/list as sent + clean instructions; measured 4,714
FIRST_READ_CAP = 5632
#: the typed profile's first read, for scale: 12,250 B of tools/list alone
TYPED_TOOLS_LIST = 12_250

#: the 73 kinds the registry carries, as names (a ``Kinds:`` line of that size)
MANY_KINDS = {f"kind{n:02d}-name" for n in range(73)}


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``precis.server`` reloaded with the dispatch profile; the typed profile
    again afterwards, whatever the order of the tests."""
    with _server_with_profile(monkeypatch, "dispatch") as server:
        yield server


def _wire_shape(server: Any) -> list[dict[str, object]]:
    return [
        {
            "name": tool.name,
            "description": tool.description or "",
            "inputSchema": tool.parameters or {},
        }
        for tool in server.mcp._tool_manager.list_tools()
    ]


def _tools_list_as_sent(server: Any) -> int:
    """Bytes of the ``tools/list`` result over a real in-memory session."""
    from mcp.shared.memory import create_connected_server_and_client_session

    async def go() -> int:
        async with create_connected_server_and_client_session(server.mcp) as session:
            result = await session.list_tools()
            return sum(
                len(tool.model_dump_json(exclude_none=True).encode())
                for tool in result.tools
            )

    return asyncio.run(go())


def _instructions(server: Any, kinds: set[str], **config: Any) -> str:
    from precis.config import PrecisConfig
    from precis.dispatch import Hub
    from precis.runtime import PrecisRuntime

    hub = SimpleNamespace(kinds=kinds, loadabilities=config.pop("loadabilities", {}))
    return cast(
        str,
        server._build_instructions(
            PrecisRuntime(config=PrecisConfig(**config), hub=cast(Hub, hub))
        ),
    )


def test_the_profile_serves_four_tools(dispatch: Any) -> None:
    names = [tool.name for tool in dispatch.mcp._tool_manager.list_tools()]
    assert names == ["get", "search", "create", "destroy"]


def test_tools_list_is_under_its_cap(dispatch: Any) -> None:
    wire = len(json.dumps(_wire_shape(dispatch), separators=(",", ":")).encode())
    assert wire < TOOLS_LIST_CAP, (
        f"dispatch tools/list wire shape is {wire} bytes (cap {TOOLS_LIST_CAP}); "
        "the schema is the library's and fixed: a description grew"
    )
    sent = _tools_list_as_sent(dispatch)
    assert sent < TOOLS_LIST_CAP, f"tools/list as sent is {sent} bytes"


@pytest.mark.parametrize("tool", ["get", "search", "create", "destroy"])
def test_every_description_is_under_1kb(dispatch: Any, tool: str) -> None:
    registered = dispatch.mcp._tool_manager.get_tool(tool)
    assert registered is not None
    size = len((registered.description or "").encode())
    assert size < DESCRIPTION_CAP, (
        f"{tool}.description is {size} bytes (cap {DESCRIPTION_CAP}): "
        "push detail into a skill, keep the call form in the description"
    )


def test_instructions_clean_are_under_their_cap(dispatch: Any) -> None:
    size = len(_instructions(dispatch, set()).encode())
    assert size < INSTRUCTIONS_CAP, f"clean instructions are {size} bytes"


def test_instructions_with_a_full_kinds_line_stay_under_the_cap(
    dispatch: Any,
) -> None:
    """What grows with the kinds is the ``Kinds:`` line; with every kind the
    registry carries the instructions still fit the clean cap."""
    size = len(_instructions(dispatch, MANY_KINDS).encode())
    assert size < INSTRUCTIONS_CAP, f"instructions with 73 kinds are {size} bytes"


def test_instructions_with_every_feature_are_under_the_relaxed_cap(
    dispatch: Any, tmp_path: Any
) -> None:
    from precis.kind_gate import Loadability

    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    text = _instructions(
        dispatch,
        {"memory", "todo", "paper", "markdown"},
        startup_skills="precis-overview,precis-search-help,precis-patent-help",
        kinds_disabled="patent",
        root=str(tmp_path),
        loadabilities={
            "patent": Loadability("patent", False, "prohibited"),
            "web": Loadability("web", False, "missing FIRECRAWL_API_KEY"),
        },
    )
    assert len(text.encode()) < INSTRUCTIONS_FEATURES_CAP
    assert "Sandbox PRECIS_ROOT" in text and "Kinds unavailable" in text


def test_instructions_teach_the_call_form_and_no_old_form(dispatch: Any) -> None:
    text = _instructions(dispatch, set())
    assert '"path"' in text and "get, search, create, destroy" in text
    assert "kind=" not in text and "get(" not in text
    assert "Kinds:" in text


def test_first_read_is_under_its_pin_and_far_under_the_typed_profile(
    dispatch: Any,
) -> None:
    first_read = _tools_list_as_sent(dispatch) + len(
        _instructions(dispatch, set()).encode()
    )
    assert first_read < FIRST_READ_CAP, (
        f"dispatch first read is {first_read} bytes (pin {FIRST_READ_CAP}, "
        "measured 4,714): a text grew; try it with a fresh assistant before "
        "raising the pin"
    )
    assert first_read < TYPED_TOOLS_LIST // 2
