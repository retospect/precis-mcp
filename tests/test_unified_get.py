"""Cross-kind routing, private authority and keyset windows."""

from types import SimpleNamespace
from typing import Any

import pytest
from mcp_dispatch import GET, DispatchError, Plugin, action

from precis.content import gate
from precis.errors import NotFound
from precis.mcpd.call import PrecisCall
from precis.mcpd.host import build_dispatch
from precis.mcpd.routes import batch
from tests._issue_fixture import issue_registry as issue_registry
from tests.mcpd_stub import STUB_KINDS, Plain
from tests.test_content_comment_delete import core

__all__ = ["core"]


class Documents(Plugin):
    """Document types exposed by a mounted corpus."""

    get_codes = ("pa", "ds")
    get_schemes = ("doi",)
    search_types = ("paper", "datasheet")

    @action(GET)
    def get(self, call: Any, *, id: str) -> str:
        """Return the document id."""
        return id


def test_documents_share_reads_search_and_fetch() -> None:
    registry = build_dispatch({**STUB_KINDS, "doc": Documents}).registry

    def calls(tool: str, **args: Any) -> list[Any]:
        routed = batch(registry, tool, args)
        assert routed
        return routed.calls

    assert calls("get", id=["doi:x", "me3", "ds2"]) == [
        {"path": "doc/get", "id": "doi:x"},
        {"path": "memory/get", "id": "me3"},
        {"path": "doc/get", "id": "ds2"},
    ]
    assert calls("search", t=["*", "conv", "paper"], q="x") == [
        {"t": "*,conv", "q": "x"},
        {"t": "doc", "types": "doc", "q": "x"},
    ]
    assert calls("search", t="paper,datasheet,memory", q="x") == [
        {"t": "memory", "q": "x"},
        {"t": "doc", "types": "paper,datasheet", "q": "x"},
    ]
    registry = build_dispatch({"conv": Plain}).registry
    assert calls("search", t=["*", "conv"], q="x") == [
        {"t": "*", "q": "x"},
        {"t": "conv", "q": "x"},
    ]
    assert calls("get", id="gr1") == [{"path": "gripe/get", "id": "gr1"}]
    with pytest.raises(DispatchError, match="bare get"):
        calls("get", path="gripe/get", id="gr1")
    assert calls("get", path="fetch?") == [{"path": "doc/fetch?"}]
    assert calls("create", path="fetch", type="paper") == [
        {"path": "doc/fetch", "type": "paper"}
    ]


def test_scoped_plugins_cannot_borrow_an_unfiltered_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = PrecisCall(None, "create")
    monkeypatch.setattr(
        gate, "principal", lambda: gate.Principal(credential=lambda k, i: False)
    )
    monkeypatch.setenv("PRECIS_ALLOW_FETCH", "1")
    monkeypatch.setenv("PRECIS_ALLOW_SPEND", "1")
    assert not caller.may_fetch and not caller.may_spend
    with pytest.raises(DispatchError, match="unrestricted"):
        with caller.connection():
            pytest.fail("unscoped connection")


@pytest.mark.db
def test_retired_same_root_cursor_and_visibility(core: SimpleNamespace) -> None:
    api, door = core.content, core.handlers["todo"]
    parent = api.put("todo", text="thread")
    rows = [
        api.put("todo_comment", text=f"entry{i}", under=parent.id) for i in range(7)
    ]
    page = door.get(id=parent.handle, limit=2, mark=None).body
    assert page.index("entry6") < page.index("entry5") and "entry4" not in page
    assert "entry6" not in door.get(id=parent.handle, view="full", mark=None).body
    api.retire([rows[5].id, rows[4].id])
    api.put("todo_comment", text="arrived later", under=parent.id)
    older = door.get(id=parent.handle, before=rows[5].handle, limit=2, mark=None).body
    assert older.index("entry3") < older.index("entry2")
    assert all(text not in older for text in ["entry4", "entry1", "arrived later"])
    sibling = api.put("todo", text="unrelated")
    alien = api.put("todo_comment", text="elsewhere", under=sibling.id)
    for cursor in (alien.handle, parent.handle, "td999999999"):
        with pytest.raises(NotFound):
            door.get(id=parent.handle, before=cursor, mark=None)


@pytest.mark.db
def test_observation_follows_the_note_and_keeps_its_original_fingerprint(
    core: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.tools import core as runtime

    monkeypatch.setenv("PRECIS_SOURCE", "cli")
    monkeypatch.setattr(runtime, "_runtime", core.runtime)
    reader = PrecisCall(None, "get").code_anchors
    writer = PrecisCall(None, "create").code_anchors
    observed = SimpleNamespace(
        handle="python:repo::module.run",
        repo="repo",
        path="module.py/run",
        fingerprint="a" * 64,
        signature="def run()",
        quote="def run(): pass",
        line_start=1,
        line_end=1,
    )
    note = core.content.put("memory", text="check the runner")
    assert reader.anchor(observed.handle) is None
    with pytest.raises(DispatchError, match="writable"):
        reader.link(observed, note.handle)
    for _ in range(2):
        result = writer.link(observed, note.handle)
        assert observed.handle + "@aaaaaaaa" in result
    anchor = reader.anchor(observed.handle)
    assert anchor.notes == (note.handle,)
    assert anchor.fingerprint == observed.fingerprint and anchor.path == observed.path
    observed.fingerprint = "b" * 64
    with pytest.raises(DispatchError, match="changed"):
        writer.link(observed, note.handle)
    assert reader.anchor(observed.handle) == anchor
    core.content.retire(note.id)
    assert reader.anchor(observed.handle) is None
