"""``GET /llm/pools`` renders the shared availability evaluator (me8892398)."""

from __future__ import annotations

import importlib.util
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from precis.load import view
from precis.load.overlay import DisplayOverlay, OfferingOverlay, empty_overlay
from precis.utils.llm.accounts import Pool
from precis_web.routes import llm as llm_routes

WEEK = 604_800


def _pool(key: str, now: datetime, **changes: Any) -> Pool:
    return replace(
        Pool(
            provider=key,
            capacity=100,
            refill_per_sec=0,
            tokens=0,
            daily_cap=None,
            cls=None,
            unit="percent",
            limit_reported=100,
            used_reported=20,
            remaining_reported=None,
            reported_at=now - timedelta(minutes=5),
            source="provider",
            confidence=None,
            reset_rule=f"rolling:{WEEK}",
            resets_at=now + timedelta(seconds=WEEK * 0.3),
            expires_at=None,
            parked_until=None,
            stale=False,
        ),
        **changes,
    )


def _offering(key: str, rank: int, billing: str, pools: tuple[str, ...]) -> Any:
    model = key.split("@", 1)[0]
    return OfferingOverlay(
        key=key,
        label=f"Label {model}",
        provider="p",
        model=model,
        effort=None,
        cleverness_rank=rank,
        billing=billing,
        pools=pools,
        price_label="per token" if billing == "metered" else None,
    )


OVERLAY = DisplayOverlay(
    1,
    (
        _offering("beta@a/x", 2, "subscription", ("llm:x:7d",)),
        _offering("alpha@a/y", 1, "subscription", ("llm:y:5h",)),
        _offering("meter@a/z", 3, "metered", ()),
        _offering("home@local/local", 4, "local", ()),
    ),
    "test",
)


def _pools(now: datetime) -> list[Pool]:
    return [
        _pool("llm:x:7d", now),
        _pool(
            "llm:y:5h",
            now,
            used_reported=90,
            reset_rule="rolling:18000",
            resets_at=now + timedelta(seconds=18_000 * 0.9),
        ),
    ]


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"overlay": OVERLAY, "pools": _pools}
    monkeypatch.setattr(llm_routes, "read_overlay", lambda store: state["overlay"])
    monkeypatch.setattr(
        llm_routes, "list_pools", lambda store: state["pools"](datetime.now(UTC))
    )
    return state


def _labels(html: str) -> list[str]:
    return re.findall(r'data-offering="([^"]+)"', html)


def test_the_old_view_model_is_gone() -> None:
    assert importlib.util.find_spec("precis_web.routes._llm_pools") is None


def test_owned_rows_in_cleverness_order(client: TestClient, ledger: Any) -> None:
    html = client.get("/llm/pools").text
    assert _labels(html) == ["alpha@a/y", "beta@a/x", "home@local/local"]
    assert "+0.91" in html and "use quickly" in html
    assert "-0.70" in html and "use sparingly" in html
    assert "[llm:x:7d]" in html and "fresh, 5m ago" in html
    assert "<strong>local</strong>" in html
    assert 'href="/llm/pools?billing=all"' in html


@pytest.mark.parametrize(
    ("billing", "keys"),
    [
        ("all", ["alpha@a/y", "beta@a/x", "meter@a/z", "home@local/local"]),
        ("metered", ["meter@a/z"]),
        ("local", ["home@local/local"]),
        ("bogus", ["alpha@a/y", "beta@a/x", "home@local/local"]),
    ],
)
def test_billing_filter(
    client: TestClient, ledger: Any, billing: str, keys: list[str]
) -> None:
    html = client.get(f"/llm/pools?billing={billing}").text
    assert _labels(html) == keys


def test_a_broken_overlay_shows_the_banner_and_raw_pools(
    client: TestClient, ledger: Any
) -> None:
    ledger["overlay"] = empty_overlay(
        "config", "overlay missing (config:model-availability)"
    )
    html = client.get("/llm/pools").text
    assert 'role="alert"' in html and "overlay missing" in html
    assert "llm:x:7d" in html and "llm:y:5h" in html and "+0.91" in html
    assert _labels(html) == []
    ledger["pools"] = lambda now: []
    assert "No pools recorded." in client.get("/llm/pools").text


def test_web_and_cli_json_read_the_same_report(
    client: TestClient, ledger: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(view, "_overlay", lambda store: OVERLAY)
    monkeypatch.setattr(
        view,
        "_pools",
        lambda store: view.PoolBook({p.provider: p for p in _pools(now)}),
    )
    data = json.loads(view.to_json(view.collect(None, now=now, include_all=True)))
    rows = data["availability"]["rows"]
    html = client.get("/llm/pools?billing=all").text
    assert _labels(html) == [r["key"] for r in rows]
    for row in rows:
        if row["binding_urgency"] is not None:
            assert f"{row['binding_urgency']:+.2f}" in html
        assert row["admission"] in html
