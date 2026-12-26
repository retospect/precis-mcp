"""Quota-check pass — refresh the Claude.ai OAuth utilisation snapshot.

Selected per host via ``PRECIS_WORKER_SERVICES`` (with ``service_config`` as
the live off switch). Reads ``CLAUDE_CODE_OAUTH_TOKEN`` from the secrets vault
via :mod:`precis.utils.claude_oauth` and persists both ``claude_quota_snapshot``
and the ``llm:claude-sub:5h`` / ``llm:claude-sub:7d`` / ``llm:claude-sub:fable``
pool rows using ``reported_at = snapshot.ts``.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from psycopg.errors import InsufficientPrivilege, ReadOnlySqlTransaction

from precis.alert_ids import RULES_BY_ID
from precis.alerts import resolve_stale_alerts
from precis.store import Store
from precis.utils.claude_quota import (
    DEFAULT_SCOPE,
    REFRESH_INTERVAL_S,
    RefreshOutcome,
    raise_auth_alert,
    refresh_snapshot,
)
from precis.utils.db_log_handler import _resolve_host_name
from precis.workers.runner import BatchResult

log = logging.getLogger(__name__)

_AUTH_ALERT_SOURCE = RULES_BY_ID["quota_check:auth/{host}:claude-oauth"].rule
_retry_after = 0.0


def run_quota_check_pass(
    store: Store, *, limit: int = 1, once: bool = False
) -> BatchResult:
    """Refresh the unified-scope Claude snapshot if stale (or ``once=True``)."""
    global _retry_after
    del limit

    from precis.budget import quota as _quota

    if not once and time.monotonic() < _retry_after:
        return BatchResult(handler="quota_check", claimed=0, ok=0, failed=0)
    existing = store.read_claude_quota(scope=DEFAULT_SCOPE)
    if not once and existing is not None and not _quota.probe_due(store):
        existing_ts = existing.ts
        if existing_ts.tzinfo is None:
            existing_ts = existing_ts.replace(tzinfo=UTC)
        age = datetime.now(UTC) - existing_ts
        if age < timedelta(seconds=REFRESH_INTERVAL_S):
            return BatchResult(handler="quota_check", claimed=0, ok=0, failed=0)

    # Each attempt can consume a Claude turn. A failed refresh leaves an old
    # snapshot (or none), so snapshot age alone would retry every worker tick.
    _retry_after = time.monotonic() + REFRESH_INTERVAL_S
    snapshot, outcome = refresh_snapshot(store, vault_only=True)
    if snapshot is not None:
        _retry_after = 0.0

    host = _resolve_host_name()
    try:
        if outcome is RefreshOutcome.AUTH_FAILED:
            raise_auth_alert(store, host=host)
        elif outcome in (RefreshOutcome.OK, RefreshOutcome.NO_LIMITS):
            resolve_stale_alerts(
                store, source=_AUTH_ALERT_SOURCE, live_fingerprints=set()
            )
    except (InsufficientPrivilege, ReadOnlySqlTransaction) as exc:
        log.warning(
            "quota_check: %s alert write refused on %s (outcome=%s): %s",
            _AUTH_ALERT_SOURCE,
            host,
            outcome,
            exc,
        )

    if snapshot is None:
        log.info("quota_check: refresh returned no snapshot (outcome=%s)", outcome)
        return BatchResult(
            handler="quota_check", claimed=1, ok=0, failed=1, report_only=True
        )
    try:
        from precis.utils.llm.accounts import record_pool_report

        for window, key in (
            ("five_hour", "llm:claude-sub:5h"),
            ("seven_day", "llm:claude-sub:7d"),
            ("seven_day_fable", "llm:claude-sub:fable"),
        ):
            bucket = snapshot.windows.get(window, {})
            used = bucket.get("used_percentage")
            if used is None:
                continue
            reset = bucket.get("resets_at")
            record_pool_report(
                store,
                key,
                used=used,
                remaining=max(0.0, 100 - used),
                limit=100,
                source="provider",
                reported_at=snapshot.ts,
                resets_at=datetime.fromisoformat(reset) if reset else None,
            )
    except Exception:
        log.warning("quota_check: pool report failed", exc_info=True)
        return BatchResult(handler="quota_check", claimed=1, ok=0, failed=1)
    log.info(
        "quota_check: snapshot updated (windows=%s)",
        sorted(snapshot.windows.keys()),
    )
    return BatchResult(handler="quota_check", claimed=1, ok=1, failed=0)


__all__ = ["run_quota_check_pass"]
