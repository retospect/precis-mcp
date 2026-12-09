"""The random pick on a copied database reads no old table."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.config import PrecisConfig
from precis.content import gate as content_gate
from precis.content.kinds.gripe import GripeHandler
from precis.errors import Denied
from precis.runtime import PrecisRuntime
from precis.runtime.dispatch import _KIND_GATE
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import (
    ACTOR,
    RecordingConnection,
    assert_no_old_tables,
    boot_copied,
    forbid_old_doors,
    old_tables_renamed,
    register_kind_types,
)
from precis.utils.inproc_context import TickContext, tick_context


@pytest.mark.db
def test_random_picks_a_record_of_a_served_kind(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = RecordingConnection(content_db)
    with boot_copied(store, recording, enabled="memory") as hub:
        forbid_old_doors(store, monkeypatch)
        old_tables_renamed(content_db)
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            body, failed = runtime.dispatch_with_status("get", {"kind": "random"})
            assert failed and "nothing to pick from" in body, body
            row = Content(content_db, actor=ACTOR).put(
                "memory", title="Saffron", text="Saffron knowledge"
            )
            recording.statements.clear()
            body, failed = runtime.dispatch_with_status("get", {"kind": "random"})
        assert not failed and row.handle in body and "Saffron" in body, body
        assert_no_old_tables(recording.statements)


class _OneConnectionPool:
    """A pool that lends one connection and refuses a second, nested checkout."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.held = 0
        self.checkouts = 0
        self.nested = 0

    @contextmanager
    def connection(self) -> Iterator[Any]:
        if self.held:
            self.nested += 1
            raise AssertionError("nested pool checkout while a connection is held")
        self.held += 1
        self.checkouts += 1
        try:
            yield self._connection
        finally:
            self.held -= 1


def _deny_all_but(*allowed: str) -> Callable[[str, dict[str, Any]], None]:
    """A credential gate that reads only ``allowed`` kinds, as a scoped token does."""

    def gate(verb: str, args: dict[str, Any]) -> None:
        if args.get("kind") not in allowed:
            raise Denied("kind outside the credential's scope", next="use a wider one")

    return gate


@contextmanager
def _scoped(*allowed: str) -> Iterator[None]:
    """A request under a credential that reads only ``allowed`` kinds.

    The transport sets both halves for a scoped request: the runtime's kind
    gate, and the verdict the Content doors judge records by
    (``tools.core.request_credential``).
    """
    token = _KIND_GATE.set(_deny_all_but(*allowed))
    try:
        with content_gate.credential(lambda kind, _id: kind in allowed):
            yield
    finally:
        _KIND_GATE.reset(token)


def _picks(runtime: PrecisRuntime, times: int) -> list[tuple[str, bool]]:
    return [
        runtime.dispatch_with_status("get", {"kind": "random"}) for _ in range(times)
    ]


@pytest.mark.db
def test_random_holds_one_connection_at_a_time(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = RecordingConnection(content_db)
    with boot_copied(store, recording, enabled="memory") as hub:
        forbid_old_doors(store, monkeypatch)
        old_tables_renamed(content_db)
        pool = _OneConnectionPool(recording)
        monkeypatch.setattr(hub.live_store, "pool", pool)
        for handler in hub.handlers.values():
            if hasattr(handler, "_pool"):
                monkeypatch.setattr(handler, "_pool", pool)
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            Content(content_db, actor=ACTOR).put(
                "memory", title="Saffron", text="Saffron knowledge"
            )
            pool.checkouts = 0
            body, failed = runtime.dispatch_with_status("get", {"kind": "random"})
        assert not failed and "Saffron" in body, body
        assert pool.nested == 0 and pool.held == 0
        # The draw and the kind's own read each borrowed once, one after the other.
        assert pool.checkouts >= 2


@pytest.mark.db
def test_random_never_picks_a_kind_the_credential_cannot_read(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = RecordingConnection(content_db)
    with boot_copied(store, recording, enabled="memory,gripe") as hub:
        forbid_old_doors(store, monkeypatch)
        old_tables_renamed(content_db)
        register_kind_types(content_db, GripeHandler)
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            content = Content(content_db, actor=ACTOR)
            content.put("memory", title="Saffron", text="Saffron knowledge")
            for n in range(5):
                content.put("gripe", title=f"Secret{n}", text="Secret gripe text")
            with _scoped("random", "memory"):
                answers = _picks(runtime, 25)
            assert all(not failed and "Saffron" in body for body, failed in answers)
            assert not any("Secret" in body for body, _ in answers)
            with _scoped("random"):
                body, failed = runtime.dispatch_with_status("get", {"kind": "random"})
            assert failed and "nothing to pick from" in body, body
            assert "Secret" not in body and "Saffron" not in body, body


@pytest.mark.db
def test_random_skips_a_kind_the_tick_disables(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = RecordingConnection(content_db)
    with boot_copied(store, recording, enabled="memory,gripe") as hub:
        forbid_old_doors(store, monkeypatch)
        old_tables_renamed(content_db)
        register_kind_types(content_db, GripeHandler)
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            content = Content(content_db, actor=ACTOR)
            content.put("memory", title="Saffron", text="Saffron knowledge")
            content.put("gripe", title="Secret", text="Secret gripe text")
            with tick_context(TickContext(disabled_kinds=(("gripe", "use memory"),))):
                answers = _picks(runtime, 25)
        assert all(not failed and "Saffron" in body for body, failed in answers)
        assert not any("Secret" in body for body, _ in answers)


@pytest.mark.db
def test_random_does_not_draw_a_core_kind_that_is_not_served(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = RecordingConnection(content_db)
    with boot_copied(store, recording, enabled="memory,gripe") as hub:
        forbid_old_doors(store, monkeypatch)
        old_tables_renamed(content_db)
        # A kind the switch names but this build does not serve: no handler.
        monkeypatch.delitem(hub.handlers, "gripe")
        assert hub.handler_for("gripe") is None
        register_kind_types(content_db, GripeHandler)
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            content = Content(content_db, actor=ACTOR)
            content.put("memory", title="Saffron", text="Saffron knowledge")
            for n in range(30):
                content.put("gripe", title=f"Unserved{n}", text="Unserved gripe")
            answers = _picks(runtime, 25)
        assert all(not failed and "Saffron" in body for body, failed in answers)


@pytest.mark.db
def test_random_refuses_extent_and_ring_on_a_copied_database(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = RecordingConnection(content_db)
    with boot_copied(store, recording, enabled="memory") as hub:
        forbid_old_doors(store, monkeypatch)
        old_tables_renamed(content_db)
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            Content(content_db, actor=ACTOR).put(
                "memory", title="Saffron", text="Saffron knowledge"
            )
            for extra in ({"extent": "fisheye"}, {"ring": {"space": "scratch"}}):
                body, failed = runtime.dispatch_with_status(
                    "get", {"kind": "random", **extra}
                )
                assert failed and "extent and ring do not apply" in body, (extra, body)
