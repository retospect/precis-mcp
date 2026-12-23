"""An archived handle envelope must never be filed as a new record's text."""

from __future__ import annotations

import pytest
from mcp_dispatch_pg import Content

from precis.runtime import PrecisRuntime
from precis.tools import core


@pytest.mark.parametrize("verb", ["put", "edit"])
def test_reference_envelopes_do_not_write(
    copied_memory: PrecisRuntime,
    content: Content,
    verb: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "_runtime", copied_memory)
    source = content.put("memory", text="Original")
    replacement = {"$ref": source.handle}
    assert "Original" in core.get(kind="memory", id=source.handle)
    if verb == "put":
        result = core.put(kind="memory", text=replacement)
    else:
        result = core.edit(kind="memory", id=source.handle, text=replacement)
    assert not isinstance(result, str) and result.isError, result
    assert "[error:BadInput]" in result.content[0].text
    assert "$ref" in result.content[0].text
    assert content.get(source.id, mark=None)[0].text == "Original"
    assert len(content.find(types="memory")) == 1


@pytest.mark.parametrize("verb", ["put", "edit"])
def test_literal_text_size_limit_counts_utf8_bytes(verb: str) -> None:
    large = "é" * (1024 * 1024)
    assert core._check_text_payload_size(verb, large) is None
    refusal = core._check_text_payload_size(verb, large + "!")
    assert isinstance(refusal, core.CallToolResult) and refusal.isError
    assert isinstance(refusal.content[0], core.TextContent)
    assert "2097152" in refusal.content[0].text


def test_bridge_text_container_still_round_trips_as_json() -> None:
    assert core._coerce_text_body({"note": "literal"}) == '{"note": "literal"}'
    assert core._coerce_text_body(["note"]) == '["note"]'
