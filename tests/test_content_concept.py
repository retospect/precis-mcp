"""Concept on core: served from a copied database through the shared doors."""

from __future__ import annotations

from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.content import registry
from precis.content.kinds.concept import ConceptHandler
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    assert_no_old_tables,
    check_core_kind,
    served_copied,
)


def test_concept_declares_and_defines_no_door() -> None:
    assert registry.handler_class("concept") is ConceptHandler
    assert registry.entries()["concept"].code == "cn"
    assert ConceptHandler.data_keys == frozenset()
    assert not ConceptHandler.spec.uses_legacy_content
    assert not ConceptHandler.spec.supports_edit


@pytest.mark.db
def test_concept_is_a_core_kind(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    check_core_kind("concept", store, content_db)


@pytest.mark.db
def test_concept_writes_and_reads_through_the_runtime(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with served_copied("concept", store, content_db) as (runtime, recording):
        body, failed = runtime.dispatch_with_status(
            "put",
            {
                "kind": "concept",
                "title": "Entropy",
                "text": "Entropy is a measure of disorder",
            },
        )
        assert not failed, body
        body, failed = runtime.dispatch_with_status(
            "search", {"kind": "concept", "q": "disorder", "mode": "words"}
        )
        assert not failed and "Entropy" in body, body
        body, failed = runtime.dispatch_with_status(
            "put", {"kind": "concept", "text": "Enthalpy", "dry_run": True}
        )
        assert failed and "dry_run" in body, body
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute("SELECT 1 FROM public.refs LIMIT 1")
        with pytest.raises(AssertionError, match="old store call get_ref"):
            store.get_ref(kind="concept", id=1)


@pytest.mark.db
def test_a_copied_concept_is_read_as_the_copy_left_it(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with served_copied("concept", store, content_db) as (runtime, recording):
        # RecordingConnection forwards every call to the real psycopg connection
        conn = cast("psycopg.Connection[Any]", recording)
        row = Content(conn, actor=ACTOR).put(
            "concept",
            title="Entropy",
            text="Entropy — a measure of disorder",
            data={"name": "Entropy", "definition": "a measure of disorder"},
        )
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "concept", "id": row.id}
        )
        assert not failed and "Entropy — a measure of disorder" in body, body
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "concept", "id": row.id, "view": "meta"}
        )
        assert not failed and "definition" in body, body
        body, failed = runtime.dispatch_with_status(
            "tag", {"kind": "concept", "id": row.id, "add": ["topic:physics"]}
        )
        assert not failed, body
        body, failed = runtime.dispatch_with_status(
            "delete", {"kind": "concept", "id": row.id}
        )
        assert not failed, body
        body, failed = runtime.dispatch_with_status(
            "delete", {"kind": "concept", "id": row.id, "restore": True}
        )
        assert not failed, body
        assert_no_old_tables(recording.statements)
