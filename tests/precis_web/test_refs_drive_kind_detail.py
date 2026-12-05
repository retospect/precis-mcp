"""Drive click-through for the design/supply kinds whose browse surface is
Drive but whose detail link falls back to ``/refs/<kind>/<id>``.

Before this, a Drive row for ``pcb`` / ``component`` / ``material`` linked a
route that 400'd ("no browse tab for kind=…") — the kinds were missing from
``_REFS_BROWSABLE_KINDS``. ``pcb`` now 303s to its workbench (like
``structure``); ``component`` / ``material`` have no dedicated reader, so
they render the handler's own card through the generic detail template.
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.handlers.component import ComponentHandler
from precis.handlers.material import MaterialHandler
from precis_web.app import create_app
from precis_web.config import WebConfig


@pytest.fixture
def kind_client(runtime_with_store, tmp_path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


def test_refs_component_detail_renders_handler_card(kind_client, runtime_with_store):
    store = runtime_with_store.hub.store
    ComponentHandler(hub=runtime_with_store.hub).put(
        id="m6-a2-bolt",
        title="M6x20 A2 socket cap",
        category="fastener",
    )
    ref = store.get_ref(kind="component", id="m6-a2-bolt")
    r = kind_client.get(f"/refs/component/{ref.id}")
    assert r.status_code == 200
    assert "M6x20 A2 socket cap" in r.text
    assert "fastener" in r.text


def test_refs_material_detail_renders_handler_card(kind_client, runtime_with_store):
    store = runtime_with_store.hub.store
    MaterialHandler(hub=runtime_with_store.hub).put(
        id="6061-t6",
        title="Aluminum 6061-T6",
        meta={"material_class": "metal"},
    )
    ref = store.get_ref(kind="material", id="6061-t6")
    r = kind_client.get(f"/refs/material/{ref.id}")
    assert r.status_code == 200
    assert "Aluminum 6061-T6" in r.text


def test_component_supplier_block_is_lazy_and_never_cached(
    kind_client, runtime_with_store, monkeypatch
):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from precis.supply.live import identity_link

    store = runtime_with_store.hub.store
    ComponentHandler(hub=runtime_with_store.hub).put(
        id="dogfood-web-live", category="electronic"
    )
    ref = store.get_ref(kind="component", id="dogfood-web-live")
    record = {
        "supplier_part_number": "SKU1",
        "mpn": "MPN1",
        "manufacturer": "Maker",
        "product_url": "https://www.digikey.com/part/SKU1",
        "datasheet_url": None,
        "match_confidence": "exact_mpn",
        "description": "LIVE-MARKER <script>alert(1)</script>",
    }
    store.component_supplier_link(
        ref.id, identity_link("digikey", record, datetime.now(UTC))
    )
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        return record

    monkeypatch.setattr(
        "precis.supply.live.supplier_adapter",
        lambda name: SimpleNamespace(configured=lambda: None, record=fetch),
    )
    initial = kind_client.get(f"/refs/component/{ref.id}")
    assert initial.status_code == 200 and calls == []
    assert (
        "Load live supplier data" in initial.text and "LIVE-MARKER" not in initial.text
    )
    live = kind_client.get(f"/refs/component/{ref.id}/supplier-live")
    assert live.status_code == 200 and len(calls) == 1
    assert live.headers["cache-control"] == "no-store"
    assert "LIVE-MARKER" in live.text and "not stored" in live.text
    assert "<script>alert(1)</script>" not in live.text
    assert kind_client.get("/refs/component/999999999/supplier-live").status_code == 404


def test_ref_header_shows_relative_age_with_utc_title(kind_client, runtime_with_store):
    """gr496193: created/updated carry a server-side relative age, and the
    absolute UTC time sits in ``title=``."""
    store = runtime_with_store.hub.store
    ComponentHandler(hub=runtime_with_store.hub).put(
        id="age-bolt", title="Age bolt", category="fastener"
    )
    ref = store.get_ref(kind="component", id="age-bolt")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - interval '3 days 2 hours',"
            " updated_at = now() - interval '5 minutes' WHERE ref_id = %s",
            (ref.id,),
        )
    r = kind_client.get(f"/refs/component/{ref.id}")
    assert r.status_code == 200
    assert re.search(
        r'created <span title="\d{4}-\d\d-\d\d \d\d:\d\d UTC">'
        r"\d{4}-\d\d-\d\d \d\d:\d\d UTC \(3 days ago\)</span>",
        r.text,
    )
    assert re.search(r"updated <span[^>]*>[^<]*\(5 minutes ago\)</span>", r.text)
