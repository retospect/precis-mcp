"""Message on core: served from a copied database through the shared doors."""

from __future__ import annotations

from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.content import registry
from precis.content.kinds.message import MessageHandler
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    assert_no_old_tables,
    check_core_kind,
    served_copied,
)


def test_message_declares_and_defines_no_door() -> None:
    assert registry.handler_class("message") is MessageHandler
    assert registry.entries()["message"].code == "ms"
    assert MessageHandler.data_keys == {"target", "reason", "author", "attachments"}
    assert MessageHandler.data_docs.keys() == MessageHandler.data_keys
    assert not MessageHandler.spec.uses_legacy_content
    assert not MessageHandler.spec.supports_edit


@pytest.mark.db
def test_message_is_a_core_kind(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    check_core_kind("message", store, content_db)


@pytest.mark.db
def test_message_writes_and_reads_through_the_runtime(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with served_copied("message", store, content_db) as (runtime, recording):
        body, failed = runtime.dispatch_with_status(
            "put",
            {
                "kind": "message",
                "text": "Deploy finished",
                "target": "discord/g/c/t",
                "reason": "cron:42 fired",
            },
        )
        assert not failed, body
        body, failed = runtime.dispatch_with_status(
            "search", {"kind": "message", "q": "deploy", "mode": "words"}
        )
        assert not failed and "Deploy finished" in body, body
        # The delivery stamp is not an agent's to write.
        body, failed = runtime.dispatch_with_status(
            "put", {"kind": "message", "text": "Again", "status": "sent"}
        )
        assert failed and "status" in body, body
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute("SELECT 1 FROM public.refs LIMIT 1")
        with pytest.raises(AssertionError, match="old store call get_ref"):
            store.get_ref(kind="message", id=1)


@pytest.mark.db
def test_a_copied_message_is_read_as_the_copy_left_it(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with served_copied("message", store, content_db) as (runtime, recording):
        # recording forwards the fixture connection; cast for Content's declared type.
        row = Content(cast(psycopg.Connection[Any], recording), actor=ACTOR).put(
            "message",
            title="Deploy finished",
            text="Deploy finished",
            data={
                "status": "sent",
                "target": "discord/g/c/t",
                "author": "asa",
                "reason": "cron:42 fired",
            },
        )
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "message", "id": row.id}
        )
        assert not failed and "Deploy finished" in body, body
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "message", "id": row.id, "view": "meta"}
        )
        assert not failed and "cron:42 fired" in body, body
        assert_no_old_tables(recording.statements)
