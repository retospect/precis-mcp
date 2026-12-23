"""Visible recovery paths on a live copied host."""

from __future__ import annotations

import pytest
from mcp_dispatch_pg import Content

from precis.kind_gate import Loadability
from precis.runtime import PrecisRuntime


def test_known_ids_and_handles_reach_the_same_body(
    copied_memory: PrecisRuntime, content: Content
) -> None:
    row = content.put("memory", text="Inference probe")
    for address in (
        {"id": row.id},
        {"id": str(row.id)},
        {"id": row.handle},
        {"kind": "me", "id": row.id},
    ):
        body, failed = copied_memory.dispatch_with_status("get", address)
        assert not failed and "Inference probe" in body, body


@pytest.mark.parametrize(
    "address", [{"id": "pa99"}, {"kind": "paper", "id": "slug"}, {"id": 999999999}]
)
def test_unserved_identifiers_offer_a_supported_read(
    copied_memory: PrecisRuntime, address: dict[str, object]
) -> None:
    body, failed = copied_memory.dispatch_with_status("get", address)
    assert failed and body.startswith("[error:Unsupported]"), body
    assert "next:" in body and "available kind" in body


def test_unsupported_view_names_a_view_that_really_works(
    copied_memory: PrecisRuntime, content: Content
) -> None:
    row = content.put("memory", text="View probe")
    body, failed = copied_memory.dispatch_with_status(
        "get", {"id": row.handle, "view": "ful"}
    )
    assert failed and "[error:BadInput]" in body and "full" in body
    assert "precis-memory-help" in body
    assert "View probe" in copied_memory.dispatch(
        "get", {"id": row.handle, "view": "full"}
    )


@pytest.mark.parametrize("verb", ["put", "edit"])
@pytest.mark.parametrize("nested", [False, True])
def test_unknown_write_field_is_named_before_any_change(
    copied_memory: PrecisRuntime,
    content: Content,
    verb: str,
    nested: bool,
) -> None:
    row = content.put("memory", text="Kept")
    call = {
        "kind": "memory",
        "text": "Replacement",
        **({"id": row.handle} if verb == "edit" else {}),
    }
    extras = {"zz_note_typo": "unrecognized"}
    body, failed = copied_memory.dispatch_with_status(
        verb, {**call, **({"__extras__": extras} if nested else extras)}
    )
    assert failed and "BadInput" in body and "zz_note_typo" in body, body
    assert content.get(row.id, mark=None)[0].text == "Kept"
    records = content.find(types="memory")
    assert isinstance(records, list) and [r.id for r in records] == [row.id]


def test_disabled_kind_keeps_the_cause_and_live_guide(
    copied_memory: PrecisRuntime,
) -> None:
    copied_memory.hub.loadabilities["todo"] = Loadability(
        kind="todo", loaded=False, reason="disabled for this deployment"
    )
    body = copied_memory.dispatch("get", {"kind": "todo", "id": "td19"})
    assert "[error:Unsupported]" in body and "disabled for this deployment" in body
    assert "precis-kinds-disabled-help" in body
    guide, failed = copied_memory.dispatch_with_status(
        "get", {"kind": "skill", "id": "precis-kinds-disabled-help"}
    )
    assert not failed and "kind" in guide
