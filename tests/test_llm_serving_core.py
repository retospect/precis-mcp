"""The heartbeat's local-LLM advertise on a copied database (gr8888550).

After the copy the old ``refs`` table is frozen, so the llm cards are read and
written in core and the ``llm:`` slots are derived from the core cards. Each
old Store door fails the test, and the old content tables are renamed away
for the test's transaction, so raw SQL on them fails too.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

import precis.content as content_api
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    forbid_old_doors,
    old_tables_renamed,
    register_type,
    registry_rows,
)
from precis.testing.jobrun import seed_actor
from precis.workers import llm_serving

pytestmark = pytest.mark.db

ENDPOINT = "http://127.0.0.1:11444/v1"


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    seed_actor(content_db, llm_serving.SYSTEM_ACTOR)
    if "llm" not in registry_rows(content_db):
        register_type(content_db, type="llm", code="lm")
    monkeypatch.setattr(content_api, "is_copied", lambda store: True)
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    forbid_old_doors(store, monkeypatch)
    for door in ("list_refs", "update_ref", "find_ref_by_meta"):
        monkeypatch.setattr(
            store, door, pytest.fail
        )  # the advertise path's own old doors
    old_tables_renamed(content_db)
    return Content(content_db, actor=ACTOR)


def _discover(monkeypatch: pytest.MonkeyPatch, models: dict[str, int]) -> None:
    monkeypatch.setattr(llm_serving, "discover_local_models", lambda base: models)


def _card(content: Content, model_id: str) -> Record:
    rows = content.find(types="llm", limit=1000)
    assert isinstance(rows, list)
    [card] = [
        r for r in rows if isinstance(r.data, dict) and r.data["model_id"] == model_id
    ]
    return card


def _served(content: Content, model_id: str) -> list[dict[str, Any]]:
    data = _card(content, model_id).data
    assert isinstance(data, dict)
    served = data.get("served_by")
    assert isinstance(served, list)
    return [dict(e) for e in served if isinstance(e, dict)]


def _slots(store: Store, host: str) -> dict[str, int]:
    return {s.resource: s.capacity for s in store.resource_slots_for_host(host)}


def test_a_new_model_gets_a_core_card_and_a_slot(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    _discover(monkeypatch, {"core-new-test": 2})
    assert llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT) == (
        1,
        0,
    )
    card = _card(content, "core-new-test")
    assert card.created_by == llm_serving.SYSTEM_ACTOR
    entry = {
        "host": "spruce",
        "endpoint": ENDPOINT,
        "model": "core-new-test",
        "max_parallel": 2,
        "source": "auto",
    }
    assert _served(content, "core-new-test") == [entry]
    assert isinstance(card.data, dict)
    assert card.data["offerings"] == [{"transport": "local", "served_by": [entry]}]
    assert _slots(store, "spruce")["llm:core-new-test"] == 2

    # A second beat with the same discovery writes nothing and adds no card.
    edited = card.edited_at
    llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT)
    assert _card(content, "core-new-test").edited_at == edited


def test_served_by_updates_keep_the_other_hosts_entries(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    static: dict[str, Any] = {"host": "spruce", "model": "x", "source": "static"}
    other: dict[str, Any] = {
        "host": "maple",
        "endpoint": "http://m/v1",
        "max_parallel": 1,
    }
    data: dict[str, Any] = {
        "model_id": "core-shared-test",
        "served_by": [other, static],
    }
    content.put("llm", title="a copied card", data=data)
    _discover(monkeypatch, {"core-shared-test": 4})
    llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT)
    served = _served(content, "core-shared-test")
    assert other in served and static in served
    assert {"host": "spruce", "max_parallel": 4}.items() <= served[-1].items()

    _discover(monkeypatch, {"core-shared-test": 1})
    llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT)
    assert _served(content, "core-shared-test")[-1]["max_parallel"] == 1
    assert _slots(store, "spruce")["llm:core-shared-test"] == 1
    assert _slots(store, "maple")["llm:core-shared-test"] == 1


def test_a_gone_model_is_pruned_and_its_slot_retracted(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    _discover(monkeypatch, {"core-gone-test": 1})
    llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT)
    assert "llm:core-gone-test" in _slots(store, "spruce")

    _discover(monkeypatch, {})
    assert llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT) == (
        0,
        1,
    )
    assert _served(content, "core-gone-test") == []
    assert "llm:core-gone-test" not in _slots(store, "spruce")


def test_slots_are_derived_from_every_core_card(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card this host does not serve still seeds its declared slots."""
    content.put(
        "llm",
        title="a copied static card",
        data={
            "model_id": "core-static-test",
            "served_by": [{"host": "birch", "max_parallel": 32, "source": "static"}],
        },
    )
    _discover(monkeypatch, {"core-local-test": 1})
    llm_serving.advertise_local_llm(store, "spruce", base_url=ENDPOINT)
    assert _slots(store, "birch")["llm:core-static-test"] == 32
    assert _slots(store, "spruce")["llm:core-local-test"] == 1
