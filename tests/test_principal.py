"""Request principals, server-owned write attribution and Content history."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis import agentlog, principal, settings
from precis.config import PrecisConfig
from precis.content.kinds.todo import TodoHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, boot_copied, register_kind_types
from precis.utils.inproc_context import TickContext, tick_context


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    settings._warned.clear()
    with tick_context(TickContext()):
        yield
    settings._warned.clear()


# ── the ContextVar ──────────────────────────────────────────────────


def test_current_falls_back_to_worker_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(agentlog.SOURCE_ENV_VAR, raising=False)
    assert principal.current() == "worker:cli"
    monkeypatch.setenv(agentlog.SOURCE_ENV_VAR, "run_slice")
    assert principal.current() == "worker:run_slice"


def test_bind_sets_nests_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(agentlog.SOURCE_ENV_VAR, raising=False)
    with principal.bind("install"):
        assert principal.current() == "install"
        with principal.bind("slice:td1j2:builder"):
            assert principal.current() == "slice:td1j2:builder"
        assert principal.current() == "install"
        # bind(None) clears: the fallback shows through
        with principal.bind(None):
            assert principal.current() == "worker:cli"
        assert principal.current() == "install"
    assert principal.current() == "worker:cli"


def test_worker_comment_meta_is_explicit_not_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound slice/install stamp must not leak onto a worker record —
    ``worker_comment_meta`` names the worker source outright."""
    monkeypatch.delenv(agentlog.SOURCE_ENV_VAR, raising=False)
    with principal.bind("slice:td1j2:builder"):
        assert principal.worker_comment_meta() == {"principal": "worker:cli"}
    monkeypatch.setenv(agentlog.SOURCE_ENV_VAR, "gripe_dispatch")
    with principal.bind("install"):
        assert principal.worker_comment_meta() == {"principal": "worker:gripe_dispatch"}


def test_current_owner_key_is_the_durable_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr660588: the owner a durable receipt keys on is the bound server-set
    credential — slice grants strip the role so a grant's reads and writes
    share one key — and the ``worker:<source>`` fallback is never a durable
    owner (it names a process, not a principal)."""
    monkeypatch.delenv(agentlog.SOURCE_ENV_VAR, raising=False)
    assert principal.current_owner_key() is None
    with principal.bind(None):
        assert principal.current_owner_key() is None
    for bound, key in (
        ("install", "install"),
        ("personal:42", "personal:42"),
        ("oauth:7", "oauth:7"),
        ("slice:td42:unknown", "slice:td42"),
        ("slice:td42:builder", "slice:td42"),
    ):
        with principal.bind(bound):
            assert principal.current_owner_key() == key


def test_for_slice_parse_round_trip() -> None:
    text = principal.for_slice("td42j7", "generator")
    assert text == "slice:td42j7:generator"
    assert principal._parse_slice(text) == ("td42j7", 42, "generator")
    assert principal._parse_slice("slice:td42:builder") == ("td42", 42, "builder")
    for bad in ("install", "user:rs", "worker:cli", None, "slice:x:y", "slice:td1:"):
        assert principal._parse_slice(bad) is None


# ── mcp.slice_scope mode ─────────────────────────────────────────────


def test_slice_scope_mode_default_set_and_bogus(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    try:
        assert principal.slice_scope_mode(store) == "observe"
        settings.set_setting("mcp.slice_scope", "enforce", store=store)
        assert principal.slice_scope_mode(store) == "enforce"
        settings.set_setting("mcp.slice_scope", "off", store=store)
        assert principal.slice_scope_mode(store) == "off"
        # an unknown value acts as observe and warns once — a security
        # control never silently opens on a typo'd mode
        settings.set_setting("mcp.slice_scope", "bogus", store=store)
        with caplog.at_level(logging.WARNING):
            assert principal.slice_scope_mode(store) == "observe"
            assert principal.slice_scope_mode(store) == "observe"
        warns = [r for r in caplog.records if "mcp.slice_scope" in r.message]
        assert len(warns) == 1
    finally:
        settings.clear_setting("mcp.slice_scope", store=store)


@pytest.fixture
def served_tree(
    store: Store, content_db: psycopg.Connection[Any], content: Content
) -> Iterator[PrecisRuntime]:
    register_kind_types(content_db, TodoHandler)
    with (
        boot_copied(store, content_db, enabled="memory,todo") as hub,
        revision_context(actor=ACTOR),
    ):
        yield PrecisRuntime(config=PrecisConfig(), hub=hub)


def test_legacy_slice_grant_cannot_append_to_a_copied_todo(
    served_tree: PrecisRuntime, content: Content
) -> None:
    parent = content.put("todo", title="Root", text="Root")
    grant = principal.for_slice(f"{parent.handle}j9", "builder")
    with principal.bind(grant):
        body, error = served_tree.dispatch_with_status(
            "put", {"kind": "todo", "id": parent.handle, "text": "old grant"}
        )
    assert error and "[error:Denied] slice write grants" in body, body
    assert content.find(types="todo_comment", under=parent.id) == []


def test_native_writes_keep_request_author_and_bound_principal_separate(
    served_tree: PrecisRuntime,
    content: Content,
) -> None:
    parent = content.put("todo", title="Root", text="Root")
    bound = "install"

    def write(verb: str, kind: str, **kwargs: Any) -> str:
        body, error = served_tree.dispatch_with_status(verb, {"kind": kind, **kwargs})
        assert not error, body
        assert principal.current() == bound
        return body

    with principal.bind(bound):
        write("put", "todo", id=parent.handle, text="progress note")
        comments = content.find(types="todo_comment", under=parent.id)
        assert isinstance(comments, list) and len(comments) == 1
        assert comments[0].text == "progress note" and comments[0].created_by == ACTOR
        write("tag", "todo", id=parent.handle, add=["slice-mark"])
        assert "slice-mark" in content.get(parent.id, mark=None)[0].tags
        receipt = write("put", "memory", text="made under the grant")
        handle = receipt.split()[1]
        created = content.get(handle, mark=None)[0]
        assert created.created_by == ACTOR
        write("edit", "memory", id=handle, text="replacement")
        assert content.get(handle, mark=None)[0].edited_by == ACTOR
        edge = {"id": handle, "target": parent.handle, "rel": "cites"}
        write("link", "memory", **edge)
        assert content.links(created.id, types="cites")[0].dst == parent.id
        write("link", "memory", remove=True, **edge)
        assert content.links(created.id, types="cites") == []
        write("delete", "memory", id=handle)
        assert content.get(handle, mark=None, follow=False)[0].retired_at is not None
        changes = content.history([created.id, parent.id, comments[0].id])
        assert changes and {change.actor for change in changes} == {ACTOR}
    assert principal.current() != bound


@pytest.mark.parametrize("claimed", ["filed_by", "principal", "writer"])
def test_caller_cannot_supply_filing_metadata(
    served_tree: PrecisRuntime, content: Content, claimed: str
) -> None:
    body, error = served_tree.dispatch_with_status(
        "put",
        {
            "kind": "todo",
            "text": "untrusted origin",
            claimed: {"principal": "install", "actor": "somebody"},
        },
    )
    assert error and claimed in body, body
    assert content.find(types="todo") == []


def test_unbound_write_uses_the_request_actor(
    served_tree: PrecisRuntime, content: Content
) -> None:
    assert principal.current().startswith("worker:")
    body, error = served_tree.dispatch_with_status(
        "put", {"kind": "todo", "text": "no bound principal"}
    )
    assert not error, body
    record = content.get(body.split()[1], mark=None)[0]
    assert record.created_by == ACTOR
