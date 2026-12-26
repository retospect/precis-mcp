"""The v1 decision contract, run in both precis-load and precis-mcp.

Use a tiny fixed overlay so catalogue updates cannot rewrite the expectations.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

# isort: split
from precis_load import availability as av
from precis_load.catalog import CATALOG_REVISION, default_overlay_payload
from precis_load.overlay import (
    BILLING_CLASSES,
    OFFERING_GROUPS,
    BenchmarkScore,
    DisplayOverlay,
    OfferingOverlay,
    parse_overlay_json,
)
from precis_load.pick import Pick, Wait, pick_offering
from precis_load.policy import Pool
from precis_load.pools import POOL_KEYS, POOL_PROBE_MODE, pool_key

_NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
_KEY = "sample@fixture/test"
_WEEK = "llm:codex:weekly"
_POOL = Pool(
    provider=_WEEK,
    capacity=1,
    refill_per_sec=1.0,
    tokens=1.0,
    daily_cap=None,
    cls="llm-api",
    unit="percent",
    limit_reported=100.0,
    used_reported=20.0,
    remaining_reported=80.0,
    reported_at=_NOW,
    source="provider",
    confidence=None,
    reset_rule="rolling:604800",
    resets_at=_NOW + timedelta(days=3),
    expires_at=None,
    parked_until=None,
    stale=False,
)


def _overlay() -> DisplayOverlay:
    body = {
        "version": 1,
        "offerings": {
            _KEY: {
                "label": "Sample",
                "provider": "codex",
                "model": "sample",
                "group": "plan",
                "vendor_class": "openai",
                "billing": "subscription",
                "pools": [_WEEK],
                "cleverness_rank": 1,
                "benchmarks": {"coding": {"score": 42, "bench": "fixed"}},
            }
        },
    }
    return parse_overlay_json(json.dumps(body))


def test_v1_vocabulary_and_window_identity() -> None:
    assert av.WORK_CLASSES == ("background", "deliverable", "interactive")
    assert av.OWNED_BILLING == ("subscription", "local", "free")
    assert OFFERING_GROUPS == ("plan", "exec", "code")
    assert {*av.OWNED_BILLING, "metered"} == BILLING_CLASSES
    assert (Pick, Wait, pick_offering) == (av.Pick, av.Wait, av.pick_offering)
    assert POOL_KEYS == {
        ("codex", "5h"): "llm:codex:5h",
        ("codex", "week"): _WEEK,
        ("claude", "5h"): "llm:claude-sub:5h",
        ("claude", "7d"): "llm:claude-sub:7d",
        ("claude", "fable"): "llm:claude-sub:fable",
        ("agy", "gemini-5h"): "llm:agy:gemini5h",
        ("agy", "gemini-weekly"): "llm:agy:geminiweekly",
        ("agy", "3p-5h"): "llm:agy:3p5h",
        ("agy", "3p-weekly"): "llm:agy:3pweekly",
        ("kimi", "5h"): "llm:kimi:5h",
        ("kimi", "month"): "llm:kimi:monthly",
        ("devin", "week"): "llm:devin:sessions",
    }
    assert POOL_PROBE_MODE == {
        "codex": "passive",
        "codex rollout": "passive",
        "agy": "active",
        "claude": "active",
        "kimi": "active",
    }
    assert pool_key("codex", "week", "demo") == "llm:demo:weekly"
    assert pool_key("unknown", "week") is None


def test_v1_decisions() -> None:
    overlay = _overlay()
    (offer,) = overlay.offerings
    assert isinstance(offer, OfferingOverlay)
    assert offer.coding == BenchmarkScore(42.0, "fixed")
    book = {_WEEK: _POOL}
    w = av.evaluate_window(_POOL, _NOW)
    assert (w.freshness, w.admission, w.credits_remaining_pct, w.cadence_s) == (
        "fresh",
        "open",
        80,
        604800,
    )
    assert av.evaluate_pools(offer.pools, book, _NOW).binding == w
    row = av.evaluate_offering(offer, book, _NOW)
    assert row.windows == (w,)
    assert row.binding_pool == _WEEK
    assert av.evaluate_availability(overlay, book, _NOW).rows == (row,)
    assert av.evaluate_offering(offer, {}, _NOW).missing_pools == (_WEEK,)
    assert av.evaluate_window(replace(_POOL, stale=True), _NOW).freshness == "idle"
    assert pick_offering(
        overlay, book, _NOW, classes=("plan",), providers=("codex",)
    ) == Pick(_KEY, "codex", "sample", None, "openai", "plan")
    until = _NOW + timedelta(minutes=4)
    blocked = replace(_POOL, parked_until=until)
    assert pick_offering(
        overlay, [blocked], _NOW, classes=("plan",), providers=("codex",)
    ) == Wait(until)
    assert pick_offering(
        overlay,
        book,
        _NOW,
        classes=("plan",),
        providers=("codex",),
        set_aside={_KEY: f" {until.isoformat()} "},
    ) == Wait(until)
    with pytest.raises(ValueError, match="timezone-aware"):
        av.evaluate_availability(overlay, book, _NOW.replace(tzinfo=None))


def test_catalogue_is_a_fresh_valid_seed() -> None:
    assert CATALOG_REVISION >= 1
    seed = default_overlay_payload()
    baseline = parse_overlay_json(json.dumps(seed))
    seed["offerings"].clear()
    assert baseline.offerings
    assert parse_overlay_json(json.dumps(default_overlay_payload())) == baseline
