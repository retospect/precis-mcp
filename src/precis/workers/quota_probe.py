"""Per-host ``quota_probe`` worker pass for the lean unified worker.

Selected per host via ``PRECIS_WORKER_SERVICES`` (with ``service_config`` as
the live off switch) and scoped by the ``app_state`` row :data:`GRANTS_KEY`.

Convention note: the worker DB role (``precis_system``) holds write privilege
on ``app_state``, so ``quota_probe:grants`` being operator-written is an
operational convention rather than a database privilege boundary.

Grant JSON shape in ``app_state['quota_probe:grants']``::

    {
      "<host>": {
        "vendors": ["kimi", "codex"],
        "run_as": {"codex": "<account>"}
      }
    }

* **Kimi** reads ``KIMI_CODE_API_KEY`` from the secrets vault via
  :func:`precis.secrets.require_vault_secret` with CLI PTY fallback
  disabled (worker accounts have no interactive CLI login).
* **Codex** reads ``$CODEX_HOME/sessions/**/rollout-*.jsonl`` either directly
  or via the fixed read-only hop command ``sudo -n -H -u <account> --
  <python> -m precis.load.collect --vendor codex`` (no ``-D``, scrubbed env,
  bounded timeout and output cap).
* **Strictly-newer-wins:** every recorded reading passes its own
  ``measured_at`` (for Codex, the rollout event timestamp — never substituted
  with ``now``) as ``reported_at`` into :func:`record_pool_report`, so
  multiple hosts reporting the same pools never let an older reading overwrite
  a fresher one.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from precis_load.collect import HOP_VENDORS, VENDORS, collect_probe_readings
from precis_load.pools import pool_key

from precis.store import Store
from precis.utils.hostname import host_name
from precis.utils.llm.accounts import record_pool_report
from precis.workers import admission
from precis.workers.runner import BatchResult

log = logging.getLogger(__name__)

SERVICE_NAME = "quota_probe"
#: ``app_state`` key holding per-host probe assignments (operator convention).
GRANTS_KEY = "quota_probe:grants"
#: Default interval between probe cycles in continuous worker mode.
REFRESH_INTERVAL_S = 600.0
#: Maximum wall time for the fixed cross-account Codex hop command.
HOP_TIMEOUT_S = 25.0
#: Maximum stdout bytes accepted from the hop command.
MAX_HOP_STDOUT_BYTES = 262_144

_ACCOUNT_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_HOP_ENV_KEEP = ("PATH", "LANG", "LC_ALL", "TZ")
_LAST_RUN: dict[str, float] = {}


@dataclass(frozen=True, slots=True)
class HostGrant:
    """Validated per-host probe grant parsed from ``app_state``."""

    vendors: tuple[str, ...]
    run_as: Mapping[str, str]


def _valid_account(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned == "root" or not _ACCOUNT_RE.fullmatch(cleaned):
        return None
    return cleaned


def parse_host_grant(raw: str | None, host: str) -> HostGrant | None:
    """Parse and validate the grant entry for *host* from ``app_state`` JSON."""
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        log.warning("quota_probe: malformed JSON in %s", GRANTS_KEY)
        return None
    if not isinstance(doc, dict):
        return None
    entry = doc.get(host)
    if not isinstance(entry, dict):
        return None
    raw_vendors = entry.get("vendors")
    if not isinstance(raw_vendors, list) or not raw_vendors:
        return None
    vendors: list[str] = []
    for item in raw_vendors:
        if not isinstance(item, str) or item not in VENDORS:
            log.warning("quota_probe: unsupported vendor %r for host %s", item, host)
            return None
        if item not in vendors:
            vendors.append(item)
    raw_run_as = entry.get("run_as", {})
    if not isinstance(raw_run_as, dict):
        return None
    run_as: dict[str, str] = {}
    for vendor, account in raw_run_as.items():
        if vendor not in HOP_VENDORS or vendor not in vendors:
            return None
        acct = _valid_account(account)
        if acct is None:
            log.warning(
                "quota_probe: invalid run_as account for %s on %s", vendor, host
            )
            return None
        run_as[vendor] = acct
    return HostGrant(vendors=tuple(vendors), run_as=run_as)


def hop_command(
    account: str,
    *,
    vendor: str = "codex",
    python_executable: str | None = None,
    sudo_bin: str | None = None,
) -> list[str]:
    """Build the fixed read-only command to read host-local quotas as *account*.

    Uses ``sudo -n -H -u <account> --`` with no ``-D`` flag so host sudoers
    rules that omit working-directory permission keep working.
    """
    acct = _valid_account(account)
    if acct is None:
        raise ValueError(f"invalid run_as account: {account!r}")
    if vendor not in HOP_VENDORS:
        raise ValueError(f"invalid hop vendor: {vendor!r}")
    sudo = sudo_bin or shutil.which("sudo") or "/usr/bin/sudo"
    py = python_executable or sys.executable
    return [
        sudo,
        "-n",
        "-H",
        "-u",
        acct,
        "--",
        py,
        "-m",
        "precis.load.collect",
        "--vendor",
        vendor,
    ]


def _scrubbed_hop_env() -> dict[str, str]:
    env = {k: v for k in _HOP_ENV_KEEP if (v := os.environ.get(k))}
    env.setdefault("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    return env


def _run_vendor_hop(store: Store, account: str, *, vendor: str) -> list[dict[str, Any]]:
    """Run the fixed quota collector for *vendor* as *account* and decode JSON."""
    cmd = hop_command(account, vendor=vendor)
    host = admission.local_host()
    # One Python process scanning up to 32 MiB of the latest rollout or agy JSON.
    footprint = admission.Footprint(cpu_milli=1000, mem_mb=256, wall_s=HOP_TIMEOUT_S)
    try:
        with admission.hold(store, host, footprint, f"{host}:{os.getpid()}"):
            proc = subprocess.run(
                cmd,
                cwd="/",
                env=_scrubbed_hop_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=HOP_TIMEOUT_S,
                check=False,
            )
    except admission.Refused:
        log.info("quota_probe: insufficient capacity for %s reader", vendor)
        return []
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("quota_probe: %s hop failed (%s)", vendor, type(exc).__name__)
        return []
    if proc.returncode != 0:
        log.warning("quota_probe: %s hop exited %d", vendor, proc.returncode)
        return []
    if len(proc.stdout) > MAX_HOP_STDOUT_BYTES:
        log.warning("quota_probe: %s hop output exceeded byte cap", vendor)
        return []
    try:
        parsed = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        log.warning("quota_probe: %s hop returned invalid JSON", vendor)
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _parse_iso(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def _current_user() -> str | None:
    try:
        import pwd

        return pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError):
        return os.environ.get("USER")


def _probe_vendors(
    store: Store,
    grant: HostGrant,
    *,
    now: datetime,
    kimi_fetcher_factory: Callable[[], Any] | None = None,
    codex_hop_runner: Callable[[str], list[dict[str, Any]]] | None = None,
    agy_hop_runner: Callable[[str], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    readings: list[dict[str, Any]] = []
    if "kimi" in grant.vendors:
        if kimi_fetcher_factory is not None:
            fetcher = kimi_fetcher_factory()
        else:
            from precis.secrets import VaultSecretUnavailable, require_vault_secret
            from precis.utils.llm.kimi import API_KEY_REF, fetch_usage

            try:
                key = require_vault_secret(API_KEY_REF, store=store)
            except VaultSecretUnavailable:
                log.warning("quota_probe: Kimi vault credential unavailable")
                fetcher = None
            else:
                fetcher = partial(fetch_usage, key)
        readings.extend(
            collect_probe_readings(
                ("kimi",),
                now=now,
                kimi_fetcher=fetcher,
                disable_kimi_cli=True,
            )
        )
    for vendor, custom_runner in (
        ("codex", codex_hop_runner),
        ("agy", agy_hop_runner),
    ):
        if vendor not in grant.vendors:
            continue
        target = grant.run_as.get(vendor)
        if target and target != _current_user():
            runner = custom_runner or partial(_run_vendor_hop, store, vendor=vendor)
            readings.extend(r for r in runner(target) if r.get("vendor") == vendor)
        else:
            readings.extend(collect_probe_readings((vendor,), now=now))
    return readings


def _persist_readings(
    store: Store,
    readings: list[dict[str, Any]],
    allowed_vendors: tuple[str, ...],
    *,
    now: datetime,
) -> tuple[int, int]:
    """Write strictly-newer numbered readings with real ``measured_at`` timestamps."""
    recorded = 0
    skipped = 0
    for item in readings:
        vendor = item.get("vendor")
        window = item.get("window")
        pct = item.get("percent_left")
        if (
            not isinstance(vendor, str)
            or vendor not in allowed_vendors
            or not isinstance(window, str)
            or isinstance(pct, bool)
            or not isinstance(pct, int | float)
            or not (math.isfinite(pct) and 0.0 <= float(pct) <= 100.0)
        ):
            skipped += 1
            continue
        key = pool_key(vendor, window)
        measured_at = _parse_iso(item.get("measured_at"))
        if key is None or measured_at is None:
            # Never substitute `now` when `measured_at` is absent: strictly-newer-wins
            # across hosts relies on `reported_at` being the true measurement time.
            skipped += 1
            continue
        resets_at = _parse_iso(item.get("resets_at"))
        wrote = record_pool_report(
            store,
            key,
            remaining=float(pct),
            limit=100.0,
            source="provider",
            reported_at=measured_at,
            resets_at=resets_at,
            now=now,
        )
        if wrote:
            recorded += 1
        else:
            skipped += 1
    return recorded, skipped


def run_quota_probe_pass(
    store: Store,
    *,
    once: bool = False,
    now: datetime | None = None,
    host: str | None = None,
    interval_s: float = REFRESH_INTERVAL_S,
    kimi_fetcher_factory: Callable[[], Any] | None = None,
    codex_hop_runner: Callable[[str], list[dict[str, Any]]] | None = None,
    agy_hop_runner: Callable[[str], list[dict[str, Any]]] | None = None,
) -> BatchResult:
    """Run one host-scoped quota probe cycle and persist strictly-newer readings."""
    this_host = host or host_name()
    now_mono = time.monotonic()
    last = _LAST_RUN.get(this_host)
    if not once and last is not None and (now_mono - last) < interval_s:
        return BatchResult(handler=SERVICE_NAME, claimed=0, ok=0, failed=0)

    grant = parse_host_grant(store.get_setting(GRANTS_KEY), this_host)
    _LAST_RUN[this_host] = now_mono
    if grant is None:
        return BatchResult(handler=SERVICE_NAME, claimed=0, ok=0, failed=0)

    ts = now or datetime.now(UTC)
    readings = _probe_vendors(
        store,
        grant,
        now=ts,
        kimi_fetcher_factory=kimi_fetcher_factory,
        codex_hop_runner=codex_hop_runner,
        agy_hop_runner=agy_hop_runner,
    )

    # Re-check the grant row before persisting so a withdrawal stops the write.
    grant_after = parse_host_grant(store.get_setting(GRANTS_KEY), this_host)
    _LAST_RUN[this_host] = time.monotonic()
    if grant_after is None or grant_after != grant:
        log.info(
            "quota_probe: grant changed or withdrawn before write on %s", this_host
        )
        return BatchResult(handler=SERVICE_NAME, claimed=1, ok=0, failed=0)

    recorded, skipped = _persist_readings(store, readings, grant.vendors, now=ts)
    log.info(
        "quota_probe: host=%s vendors=%s recorded=%d skipped=%d",
        this_host,
        ",".join(grant.vendors),
        recorded,
        skipped,
    )
    return BatchResult(
        handler=SERVICE_NAME,
        claimed=1,
        ok=1,
        failed=0,
        extra={"recorded": recorded, "skipped": skipped},
    )


__all__ = [
    "GRANTS_KEY",
    "HOP_TIMEOUT_S",
    "MAX_HOP_STDOUT_BYTES",
    "REFRESH_INTERVAL_S",
    "SERVICE_NAME",
    "HostGrant",
    "hop_command",
    "parse_host_grant",
    "run_quota_probe_pass",
]
