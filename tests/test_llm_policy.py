"""Capability and availability filters for the active offering selector."""

from __future__ import annotations

import json
from typing import Any

import pytest


def _seed_heartbeat(store: Any, host: str, *, minutes_ago: float = 0.0) -> None:
    """Mark a serving host alive (or dark) via its host_heartbeat row — the
    freshness signal ``_live_served_hosts`` consults."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts, meta) "
            "VALUES (%s, now() - (%s || ' minutes')::interval, %s::jsonb) "
            "ON CONFLICT (host) DO UPDATE SET ts = EXCLUDED.ts",
            (host, minutes_ago, json.dumps({})),
        )
        conn.commit()


def test_endpoint_capability_overrides_card_ordinal() -> None:
    from precis.utils.llm.policy import _axis_ordinal

    meta = {"capability": {"code": 3}}
    ep = {"capability": {"code": {"score": 5}}}
    assert _axis_ordinal(meta, "code") == 3
    assert _axis_ordinal(meta, "code", ep) == 5  # variant-scoped wins


@pytest.mark.parametrize(("minutes", "live"), [(0, True), (15, False)])
def test_nested_host_liveness_and_offering_scope(
    store: Any, minutes: int, live: bool
) -> None:
    from precis.utils.llm import policy

    entry = {"transport": "local", "served_by": [{"host": "cedar"}]}
    meta = {"served_by": [{"host": "maple"}], "offerings": [entry]}
    assert policy._runnable(meta)
    assert not policy._runnable({})
    _seed_heartbeat(store, "maple")
    _seed_heartbeat(store, "cedar", minutes_ago=minutes)
    hosts = policy._live_served_hosts(store, meta)
    assert "maple" in hosts
    assert ("cedar" in hosts) is live
    assert policy._offering_live(entry, meta, hosts) is live
    assert policy._offering_live({"transport": "local"}, meta, hosts)
    assert not policy._offering_live({"transport": "openai_compat"}, meta, hosts)
