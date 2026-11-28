"""Host-local slice launch circuit breaker, shared with lane health.

Three setup failures in ten minutes exclude only that host for thirty
minutes. Credential probes cannot clear a filesystem fault. The bounded
hold allows a repaired host to try again without charging any todo.
State is locked in app_state so worker restarts and concurrent jobs share
the same window; the claim gate covers rescue slices and explicit pins.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from precis.alert_ids import RULES_BY_ID
from precis.alerts import raise_alert

FAILURES = 3
WINDOW = timedelta(minutes=10)
HOLD = timedelta(minutes=30)
PREFIX = "lane_health.slice_host."


def blocked(conn: Any, host: str, *, now: datetime | None = None) -> bool:
    """Whether new slices must stay off this host; running jobs keep polling."""
    row = conn.execute(
        "SELECT value FROM app_state WHERE key = %s", (PREFIX + host,)
    ).fetchone()
    if row is None:
        return False
    state = json.loads(row[0])
    until = state.get("until")
    return bool(until and datetime.fromisoformat(until) > (now or datetime.now(UTC)))


def record(store: Any, host: str, why: str, *, now: datetime | None = None) -> None:
    """Record a pre-process host fault and alert once when its breaker opens."""
    now = now or datetime.now(UTC)
    key = PREFIX + host
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES (%s, '{}') "
            "ON CONFLICT (key) DO NOTHING",
            (key,),
        )
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = %s FOR UPDATE", (key,)
        ).fetchone()
        state = json.loads(row[0])
        times = [
            t
            for t in state.get("failures", [])
            if datetime.fromisoformat(t) > now - WINDOW
        ]
        times.append(now.isoformat())
        until = state.get("until")
        opened = len(times) >= FAILURES and (
            not until or datetime.fromisoformat(until) <= now
        )
        if opened:
            until = (now + HOLD).isoformat()
        conn.execute(
            "UPDATE app_state SET value = %s, updated_at = %s WHERE key = %s",
            (
                json.dumps({"failures": times[-FAILURES:], "until": until, "why": why}),
                now,
                key,
            ),
        )
        conn.commit()
    if opened:
        raise_alert(
            store,
            source=RULES_BY_ID["lane_health/slice-host-fault:{host}"].rule,
            fingerprint=f"slice-host-fault:{host}",
            title=f"[lane_health] {host}: slice launch host fault",
            detail=f"{FAILURES} setup failures within {WINDOW}: {why}. "
            f"New slices, including rescue, excluded until {until}.",
            severity="warn",
        )
