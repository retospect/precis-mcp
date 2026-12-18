"""``quota_probe`` job_type — one host reads its own Codex and agy windows.

me8892397 layer 3: the trusted application route for host-local quota
probing. Codex rollouts and the ``agy`` login live on the host that ran
them, so a fleet-wide pass (``pool_refresh``) cannot see them; one job per
capable host can. Claude stays application-side (``quota_check`` and the
router's pool harvest); this job never touches it.

Authority. The owner-written ``app_state`` row :data:`GRANTS_KEY` holds
``{"<host>": {"principal": "<who>", "accounts": {"codex": "<account>",
"agy": "<account>"}}}``. A job names the host it expects, the principal and
the vendor -> account map it spends; the job runs only on that host and only
while the grant names the same principal and accounts. The grant is checked
before the probes run and again, with cancellation, before anything is
written, so a withdrawn grant or a cancel stops the write.

Probing runs the DB-free core (:func:`precis.load.collect.collect_probe_readings`).
Each numbered, dated reading with a pool in :data:`precis.load.pools.POOL_KEYS`
goes to ``record_pool_report`` under the granted account's key; the result
records ``{host, recorded, skipped, readings}``. Readings carry fixed reason
codes only: no stdout, path or credential ever reaches meta, chunks or logs.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from precis.errors import BadInput
from precis.load.collect import VENDORS, collect_probe_readings
from precis.load.pools import pool_key
from precis.load.readings import QuotaProbe
from precis.utils.hostname import host_name
from precis.utils.llm.accounts import record_pool_report
from precis.workers.job_types import JobTypeSpec

log = logging.getLogger(__name__)

NAME = "quota_probe"
#: ``app_state`` key of the owner-written per-host probe grants.
GRANTS_KEY = "quota_probe:grants"
_ACCOUNT = {"type": "string", "pattern": "^[a-z0-9-]+$", "maxLength": 64}

PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "vendors": {
            "type": "array",
            "items": {"enum": list(VENDORS)},
            "minItems": 1,
            "uniqueItems": True,
        },
        "account_map": {
            "type": "object",
            "properties": {vendor: _ACCOUNT for vendor in VENDORS},
            "additionalProperties": False,
        },
        "expected_host": {"type": "string", "minLength": 1, "maxLength": 253},
        "grant_principal": {"type": "string", "minLength": 1, "maxLength": 200},
    },
    "required": ["vendors", "account_map", "expected_host", "grant_principal"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class Request:
    """The validated params, captured once at claim."""

    vendors: tuple[str, ...]
    accounts: Mapping[str, str]
    host: str
    principal: str


_ACCOUNT_RE = re.compile(r"[a-z0-9-]{1,64}")


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def capture(params: object) -> Request | None:
    """``params`` as a :class:`Request`, or ``None`` unless they hold exactly
    the four keys of :data:`PARAMS_SCHEMA` and the account map names exactly
    the probed vendors. Stricter than the submit-time check, which does not
    look inside arrays or nested objects."""
    if not isinstance(params, dict) or set(params) != set(PARAMS_SCHEMA["required"]):
        return None
    vendors, accounts = params["vendors"], params["account_map"]
    host, principal = params["expected_host"], params["grant_principal"]
    if (
        not isinstance(vendors, list)
        or not vendors
        or len(set(map(str, vendors))) != len(vendors)
        or not all(isinstance(v, str) and v in VENDORS for v in vendors)
        or not isinstance(accounts, dict)
        or set(accounts) != set(vendors)
        or not all(
            isinstance(a, str) and _ACCOUNT_RE.fullmatch(a) for a in accounts.values()
        )
        or not _text(host, 253)
        or not _text(principal, 200)
    ):
        return None
    return Request(tuple(vendors), dict(accounts), host, principal)


def _refuse_params(params: dict[str, Any]) -> None:
    if capture(params) is None:
        raise BadInput(
            f"{NAME} params refused",
            next=(
                'params={"vendors": ["codex"], "account_map": {"codex": "codex"}, '
                '"expected_host": "<host>", "grant_principal": "<principal>"}'
            ),
        )


def refuse(store: Any, req: Request, here: str) -> str | None:
    """Why ``req`` may not run on ``here`` now (a fixed code), else ``None``."""
    if here != req.host:
        return "wrong-host"
    raw = store.get_setting(GRANTS_KEY)
    try:
        grants = json.loads(raw) if raw else None
    except ValueError:
        grants = None
    entry = grants.get(req.host) if isinstance(grants, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("accounts"), dict):
        return "no-grant"
    if entry.get("principal") != req.principal:
        return "wrong-principal"
    accounts = entry["accounts"]
    if any(accounts.get(v) != req.accounts[v] for v in req.vendors):
        return "wrong-account"
    return None


def _when(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.utcoffset() is not None else None


def persist(
    store: Any, req: Request, readings: list[dict[str, Any]]
) -> tuple[list[str], list[dict[str, str]]]:
    """Write each recordable reading; ``(recorded keys, skipped entries)``."""
    recorded: list[str] = []
    skipped: list[dict[str, str]] = []
    for r in readings:
        vendor, window = r["vendor"], r["window"]
        key = pool_key(vendor, window, req.accounts.get(vendor))
        pct, measured = r["percent_left"], _when(r["measured_at"])
        if key is None:
            why = "no-pool"
        elif pct is None:
            why = "no-reading"
        elif measured is None:
            why = "undated"
        elif record_pool_report(
            store,
            key,
            used=100.0 - pct,
            remaining=pct,
            limit=100,
            source="provider",
            reported_at=measured,
            resets_at=_when(r["resets_at"]),
        ):
            recorded.append(key)
            continue
        else:
            why = "not-recorded"
        skipped.append({"vendor": vendor, "window": window, "reason": why})
    return recorded, skipped


def _dispatch(
    ctx: Any,
    spec: JobTypeSpec,
    *,
    probes: Mapping[str, QuotaProbe] | None = None,
    here: Callable[[], str] = host_name,
    now: datetime | None = None,
) -> None:
    """Plugin dispatcher invoked by ``job_inproc``; the keyword seams are for tests."""
    req = capture((ctx.meta or {}).get("params"))
    if req is None:
        ctx.record_failure(f"{NAME}: refused (bad-params)")
        return
    if refusal := refuse(ctx.store, req, here()):
        ctx.record_failure(f"{NAME}: refused ({refusal})")
        return
    if ctx.is_cancel_requested():
        ctx.set_status("cancelled")
        return
    resolved_probes = probes
    if resolved_probes is None and "kimi" in req.vendors:
        from precis.load.agy import AgyProbe
        from precis.load.codex import CodexProbe
        from precis.load.kimi import KimiProbe
        from precis.utils.llm.kimi import make_usage_fetcher

        resolved_probes = {
            "agy": AgyProbe(),
            "codex": CodexProbe(),
            "kimi": KimiProbe(api_fetcher=make_usage_fetcher()),
        }
    readings = collect_probe_readings(
        req.vendors, now=now or datetime.now(UTC), probes=resolved_probes
    )
    if ctx.is_cancel_requested():
        ctx.set_status("cancelled")
        return
    if refusal := refuse(ctx.store, req, here()):
        ctx.record_failure(f"{NAME}: grant lost ({refusal})")
        return
    recorded, skipped = persist(ctx.store, req, readings)
    result = {
        "host": req.host,
        "recorded": recorded,
        "skipped": skipped,
        "readings": readings,
    }
    ctx.set_meta(**{NAME: result})
    summary = f"{NAME} on {req.host}: {len(recorded)} recorded, {len(skipped)} skipped"
    ctx.append_chunk("job_summary", summary)


SPEC = JobTypeSpec(
    name=NAME,
    params_schema=PARAMS_SCHEMA,
    compatible_executors=frozenset({"job_inproc"}),
    requires=frozenset(),  # placement is the expected_host check plus the grant
    description=(
        "Probe this host's Codex rollouts and agy usage and record the "
        "windows into the pool ledger under its granted accounts."
    ),
    dispatch=_dispatch,
    refuse_params=_refuse_params,
)


def load() -> JobTypeSpec:
    return SPEC


__all__ = [
    "GRANTS_KEY",
    "NAME",
    "PARAMS_SCHEMA",
    "SPEC",
    "Request",
    "capture",
    "load",
    "persist",
    "refuse",
]
