"""Worker heartbeat thresholds and the local service health check."""

from __future__ import annotations

from dataclasses import dataclass

from precis.store import Store

DEAD_WORKER_SILENCE_MIN = 10
WORKER_CONTINUOUS_PROCESSES = ("precis-worker",)
HOST_DARK_SILENCE_MIN = 10


@dataclass(frozen=True, slots=True)
class Symptom:
    """One nursery hit.

    ``ref_id`` + ``category`` is the dedup key for the graph detectors
    (each finding is a specific todo/job ref). The worker-health detectors
    are not ref-scoped — they set ``ref_id=None`` and supply an explicit
    ``fingerprint_key`` (e.g. ``"worker-restart:<agent-host>:precis-worker-agent"``)
    so dedup / auto-resolve still work per (host, process).

    ``total`` is the category's true pre-``LIMIT`` count (a window-function
    read, same value on every ``Symptom`` of that pass) for the handful of
    ``LIMIT 50``-capped detectors that compute it; ``None`` for every other
    detector.
    """

    category: str
    ref_id: int | None
    title: str
    detail: str  # one-line human summary for the alert
    fingerprint_key: str | None = None
    total: int | None = None


def _detect_worker_services_down(store: Store) -> list[Symptom]:
    """Report a sustained local service outage even when its queue is idle."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT substr(key, length('worker_service_down:') + 1)
              FROM app_state
             WHERE starts_with(key, 'worker_service_down:')
               AND updated_at < now() - interval '10 minutes'
             ORDER BY updated_at
             LIMIT 50
            """
        ).fetchall()
    out: list[Symptom] = []
    for (host_service,) in rows:
        host, _, service = str(host_service).partition(":")
        out.append(
            Symptom(
                category="worker-service-down",
                ref_id=None,
                fingerprint_key=f"worker-service-down:{host}:{service}",
                title=(
                    f"Worker service {host}:{service} has been down "
                    "for at least 10 minutes"
                ),
                detail="Check the owning worker's admission and liveness probe logs.",
            )
        )
    return out
