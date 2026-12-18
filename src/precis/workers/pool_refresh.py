"""Model-free periodic usage signals for the shared LLM pool ledger.

Dark until service_config lights pool_refresh. Devin's existing pause supplies
its retry horizon. Codex and Antigravity windows are host-local, so they are
probed by the per-host ``quota_probe`` job
(:mod:`precis.workers.job_types.quota_probe`), never by this fleet-wide pass.
Kimi, OpenRouter credits and Devin ACUs have no refresh leg here.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from precis.store import Store
from precis.utils.hostname import host_name
from precis.utils.llm.accounts import record_pool_failure
from precis.workers.runner import BatchResult
from precis.workers.service_config import ServiceConfigResolver

log = logging.getLogger(__name__)
SERVICE_NAME = "pool_refresh"


def _timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def run_pool_refresh_pass(store: Store) -> BatchResult:
    """Copy Devin's pause through the one pool writer."""
    if not ServiceConfigResolver(store, host_name()).enabled(
        SERVICE_NAME, default_on=False
    ):
        return BatchResult(handler=SERVICE_NAME, claimed=0, ok=0, failed=0)
    claimed = ok = failed = 0
    try:
        until = _timestamp(store.get_setting("devin_exec:paused_until"))
        # devin_api never clears the setting, so a lapsed pause stays stored:
        # copying it would pin a past retry_at on the pool and report a write
        # every cycle. Only a pause still in force is a signal.
        if until is not None and until > datetime.now(UTC):
            claimed += 1
            ok += record_pool_failure(
                store,
                "llm:devin:sessions",
                reason_class="paused",
                retry_at=until,
            )
    except Exception:
        failed += 1
        log.warning("pool_refresh: Devin pause copy failed", exc_info=True)
    return BatchResult(handler=SERVICE_NAME, claimed=claimed, ok=ok, failed=failed)
