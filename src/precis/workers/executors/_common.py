"""Shared scheduling, resource checks and native job.run updates for installed workers."""

from __future__ import annotations

import functools
import json
import logging
import math
import os
import time
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from psycopg import Connection

from precis import jobapi
from precis.store.types import Tag
from precis.todocore import read as todocore_read
from precis.todocore import write as todocore_write
from precis.utils.llm.failure import backoff_hours as _failure_backoff_hours
from precis.utils.secret_scan import mask_secrets, mask_secrets_deep
from precis.workers import claim_budget
from precis.workers import footprint_admission as _footprint_admission
from precis.workers.executors import included_job_types, suspended_job_types
from precis.workers.nursery import HOST_DARK_SILENCE_MIN
from precis.workers.registry import SERVICES_BY_NAME
from precis.workers.service_config import reserve_active

if TYPE_CHECKING:
    from precis.jobrun import Claim
    from precis.store.store import Store
    from precis.workers.claim_order import Policy
log = logging.getLogger(__name__)
QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCEL_REQUESTED = "cancel_requested"
CANCELLED = "cancelled"
TIMED_OUT = "timed-out"
WAITING_CHILDREN = "waiting_children"
WAITING_TIME = "waiting_time"
WAITING_ASK_USER = "waiting_ask_user"
WAITING_MANUAL_KICK = "waiting_manual_kick"
PARKED = "parked"
WAITING = (
    WAITING_CHILDREN,
    WAITING_TIME,
    WAITING_ASK_USER,
    WAITING_MANUAL_KICK,
    PARKED,
)
YIELDED = "yielded"
CLAIMABLE = (QUEUED, YIELDED)
TERMINAL = (SUCCEEDED, FAILED, CANCELLED, TIMED_OUT)
ORPHAN_REAP_GRACE_S = 120
JOB_EVENT_KIND = "job_event"
JOB_SUMMARY_KIND = "job_summary"
_DEFAULT_JOB_PRIO = 5
DEFAULT_CLAIM_AGE_STEP_S = 600.0
CLAIM_AGE_STEP_ENV = "PRECIS_CLAIM_AGE_STEP_S"
DEFAULT_CLAIM_CLASS_AGE_S = 1800.0
CLAIM_CLASS_AGE_ENV = "PRECIS_CLAIM_CLASS_AGE_S"
_BG_SHARE_EVERY = 10
_bg_share_ticks: dict[str, int] = {}
CLAIM_CLASS_RANK_ENV = "PRECIS_CLAIM_CLASS_RANK"
RELEASE_LEG_JOB_TYPES: tuple[str, ...] = (
    "ci_verdict_poll",
    "release_cut",
    "release_deploy",
    "release_confirm",
    "release_poll",
    "factory_rescue_tick",
    "ci_watch",
    "plan_dispatch",
)
FACTORY_PIPELINE_JOB_TYPES: tuple[str, ...] = (
    "run_slice",
    "land_slice",
    "repo_release",
    "pin_bump",
    "release_cut",
    "release_deploy",
    "release_confirm",
    "ci_red_digest",
    "ci_rerun",
    "dep_check",
    "pr_action",
    "lane_health",
)
_MAX_RUNNING_DEFAULTS: dict[str, int] = {}
_MAX_RUNNING_KEY_PREFIX = "claim.max_running."
_EXECUTOR_CAP_DEFAULTS: dict[str, int] = {"ssh_node": 8}
_EXECUTOR_CAP_KEY_PREFIX = "claim.executor_cap."
_EXECUTOR_RESERVE_DEFAULTS: dict[str, dict[str, int]] = {}
_RESERVE_KEY_PREFIX = "claim.reserve."


def _running_by_type(
    conn: Connection, executor: str, host: str, *, unavailable: Sequence[int] = ()
) -> dict[str, int]:
    """Count executor and type slots on this host until the attempt leaves."""
    from precis_worker.windows import OCCUPIED

    out: dict[str, int] = {}
    for group in jobapi.count(
        conn,
        jobapi.Where(
            executor=executor,
            holder_host=host,
            states=(OCCUPIED),
            skip_inactive=unavailable,
        ),
        by=("job_type",),
    ):
        jt_s = str(group.key[0])
        out[jt_s] = group.n
    return out


def lane_has_waiters(
    conn: Connection,
    *,
    executor: str,
    node: str | None,
    exclude_ref_id: int,
) -> bool:
    """Check for queued work ranked ahead of the yielding run, without claiming it."""
    from precis import jobrun
    from precis.workers.claim_order import Ranking, lane

    if exclude_ref_id is None:
        return False
    me = jobrun.get(conn, exclude_ref_id)
    if me is None or not claim_budget.valid_inputs(me):
        return False
    now = datetime.now(UTC)
    suspended = suspended_job_types()
    waiters = [
        run
        for run in jobrun.runs(
            conn,
            jobrun.Where(
                executor=executor,
                states=CLAIMABLE,
                for_host=node,
                time="due_at",
                until=now,
            ),
            order="queue",
        )
        if run.id != me.id
        and run.job_type not in suspended
        and (node is not None or run.target_host is None)
        and claim_budget.valid_inputs(run)
    ]
    me_yielded = replace(me, state=YIELDED, queued_at=now, due_at=now)
    candidates = waiters + [me_yielded]
    host = reserve_host()
    class_rank = claim_class_rank_enabled()
    usage = (
        jobrun.lane_seconds(
            conn, executor, host, timedelta(seconds=claim_share_window_s())
        )
        if class_rank
        else {}
    )
    policy = _run_claim_policy(
        conn,
        candidates=candidates,
        host=host,
        class_rank=class_rank,
        eligible_lanes=frozenset(lane(run) for run in candidates),
    )
    ranking = Ranking(candidates, now=now, policy=policy, usage=usage, ticks=0)
    yielded_key = ranking.key(me_yielded)
    return any(ranking.key(waiter) < yielded_key for waiter in waiters)


def yield_claim(
    store: Store,
    ref_id: int,
    *,
    meta_updates: dict[str, Any] | None = None,
    grant: Claim | None = None,
) -> str | None:
    """Return the current grant and release its reservation in one transaction."""
    return _yield_run_claim(store, ref_id, grant=grant, meta_updates=meta_updates)


def _yield_run_claim(
    store: Store,
    ref_id: int,
    *,
    grant: Claim | None,
    meta_updates: dict[str, Any] | None,
) -> str | None:
    from precis.workers import run_state

    with store.tx() as conn:
        run = jobapi.hold(conn, ref_id)
        if run is None:
            return None
        if run.state != RUNNING:
            return run.state
        if not run_state.give_back(store, ref_id, grant=grant, conn=conn):
            return current_status(conn, ref_id)
        if meta_updates:
            set_meta(conn, ref_id, **meta_updates)
        return None


def job_type_running_caps(conn: Connection) -> dict[str, int]:
    """Read the operator's per-type limits from app_state."""
    caps = dict(_MAX_RUNNING_DEFAULTS)
    for key, value in conn.execute(
        "SELECT key, value FROM app_state WHERE key LIKE %s",
        (f"{_MAX_RUNNING_KEY_PREFIX}%",),
    ).fetchall():
        try:
            caps[str(key)[len(_MAX_RUNNING_KEY_PREFIX) :]] = int(str(value))
        except ValueError:
            log.warning("claim: %s=%r is not an int; ignored", key, value)
    return caps


def executor_lane_limits(
    conn: Connection, executor: str, host: str | None = None
) -> tuple[int | None, dict[str, int]]:
    """Read a lane cap and reservations. Host overrides take precedence."""
    cap: int | None = _EXECUTOR_CAP_DEFAULTS.get(executor)
    reserve = dict(_EXECUTOR_RESERVE_DEFAULTS.get(executor, {}))
    keys = [
        f"{_EXECUTOR_CAP_KEY_PREFIX}{executor}",
        f"{_RESERVE_KEY_PREFIX}{executor}",
    ]
    host_keys = [f"{key}.{host}" for key in keys] if host else []
    rows: dict[str, str] = dict(
        conn.execute(
            "SELECT key, value FROM app_state WHERE key = ANY(%s)",
            (keys + host_keys,),
        ).fetchall()
    )
    cap_key = host_keys[0] if host_keys and host_keys[0] in rows else keys[0]
    raw_cap = rows.get(cap_key)
    if raw_cap is not None:
        try:
            cap = max(0, int(str(raw_cap)))
        except ValueError:
            log.warning("claim: %s=%r is not an int; ignored", cap_key, raw_cap)
    reserve_key = host_keys[1] if host_keys and host_keys[1] in rows else keys[1]
    raw_reserve = rows.get(reserve_key)
    if raw_reserve is not None:
        try:
            parsed = json.loads(str(raw_reserve))
            reserve = {str(k): max(0, int(v)) for k, v in dict(parsed).items()}
        except (ValueError, TypeError, AttributeError):
            log.warning(
                "claim: %s=%r is not a {job_type: slots} map; ignored",
                reserve_key,
                raw_reserve,
            )
    return cap, reserve


_SHARE_WEIGHT_KEY_PREFIX = "claim.share."
CLAIM_SHARE_WINDOW_ENV = "PRECIS_CLAIM_SHARE_WINDOW_S"
DEFAULT_CLAIM_SHARE_WINDOW_S = 3600.0
_BATCH_CLAIM_CHARGE_S = 60.0


def claim_share_window_s() -> float:
    """Sliding window (seconds) the lane deficit is measured over."""
    raw = os.environ.get(CLAIM_SHARE_WINDOW_ENV)
    if not raw:
        return DEFAULT_CLAIM_SHARE_WINDOW_S
    try:
        v = float(raw)
    except ValueError:
        v = 0.0
    if v <= 0:
        log.warning(
            "claim: %s=%r is not a positive number; using %gs",
            CLAIM_SHARE_WINDOW_ENV,
            raw,
            DEFAULT_CLAIM_SHARE_WINDOW_S,
        )
        return DEFAULT_CLAIM_SHARE_WINDOW_S
    return v


def lane_share_weights(conn: Connection) -> dict[str, float]:
    """``lane -> share weight`` from ``app_state`` ``claim.share.<lane>``;
    a lane without a row weighs 1.0 (equal shares)."""
    out: dict[str, float] = {}
    for key, value in conn.execute(
        "SELECT key, value FROM app_state WHERE key LIKE %s",
        (f"{_SHARE_WEIGHT_KEY_PREFIX}%",),
    ).fetchall():
        try:
            w = float(str(value))
        except ValueError:
            log.warning("claim: %s=%r is not a number; ignored", key, value)
            continue
        if w > 0:
            out[str(key)[len(_SHARE_WEIGHT_KEY_PREFIX) :]] = w
    return out


def _age_interval(name: str, default: float, *, allow_off: bool) -> float:
    """Read an interval that both queue clocks can represent.

    Use the resolution and range of a Python duration. This also keeps
    division by a tiny step and the SQL two-class multiplier in range.
    Only in-class priority ageing has a separate path with no division.
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        if math.isfinite(seconds):
            if allow_off and seconds <= 0:
                return 0.0
            if (
                timedelta.resolution.total_seconds()
                <= seconds
                <= timedelta.max.total_seconds()
            ):
                return seconds
    log.warning("claim: invalid interval for %s; using %gs", name, default)
    return default


def claim_age_step_s() -> float:
    """The claim-ageing step in seconds (``0`` disables priority ageing)."""
    return _age_interval(CLAIM_AGE_STEP_ENV, DEFAULT_CLAIM_AGE_STEP_S, allow_off=True)


def claim_class_age_s() -> float:
    """The positive class-promotion interval in seconds (D3)."""
    return _age_interval(
        CLAIM_CLASS_AGE_ENV, DEFAULT_CLAIM_CLASS_AGE_S, allow_off=False
    )


def claim_class_rank_enabled() -> bool:
    """``PRECIS_CLAIM_CLASS_RANK != '0'`` — the slice-2 order; ``0`` is
    the kill switch restoring the pre-slice-2 aged-prio order."""
    return os.environ.get(CLAIM_CLASS_RANK_ENV) != "0"


LLM_AFFINITY_GRACE_MIN = 10
_DARK_CLAIM_DEFER_MAX_MIN = 240
RECLAIM_WHY_READOPT = "readopt"


def max_job_attempts() -> int:
    """Max run-attempts before a re-claimed job is treated as poison.

    Default 3, ``PRECIS_MAX_JOB_ATTEMPTS``-overridable, floor 1.
    Both lease-expiry and boot-epoch reclaims bump ``meta.attempts``:
    worker restarts can be caused by the job itself, not only redeploys.
    """
    raw = os.environ.get("PRECIS_MAX_JOB_ATTEMPTS")
    if raw is None:
        return 3
    try:
        return max(1, int(raw))
    except ValueError:
        return 3


MAX_ATTEMPTS = max_job_attempts()


def reserve_host() -> str:
    """This host's identity for resource reservation (slice 6c).

    Delegates to :func:`precis.liveness.reserve_host` — the reservation
    host is the *heartbeat* identity, not the ``PRECIS_NODE`` claim-gate
    identity, so a decrement lands on the same row the probe advertised.
    """
    from precis.liveness import reserve_host as _impl

    return _impl()


def effective_requires(meta: dict[str, Any]) -> dict[str, int]:
    """The resource requirements of a job (slice 6d).

    An explicit ``meta.requires`` (``{resource: units}``) wins; otherwise
    the requirement is *derived* from the job's ``job_type`` via the
    registry — a ``struct_relax``/``fold`` job matches a ``ServiceSpec``
    whose ``requires={"gpu"}``, so it needs ``{"gpu": 1}`` without any mint
    change. A job_type with no matching spec (or an empty ``requires``)
    needs nothing — the common path. The vocabulary is the counted
    ``resource_slots`` tokens (``gpu``/``podman``/``tts``), not the
    executor-capability tokens the dispatcher validates.
    """
    explicit = meta.get("requires")
    if explicit:
        return {str(k): int(v) for k, v in dict(explicit).items()}
    job_type = meta.get("job_type")
    spec = SERVICES_BY_NAME.get(str(job_type)) if job_type else None
    if spec is not None and spec.requires:
        return {tok: 1 for tok in spec.requires}
    return {}


def job_type_requires(
    meta: dict[str, Any], *, conditional_only: bool = False
) -> frozenset[str]:
    """The job_type's own declared ``JobTypeSpec.requires`` (the submit-time
    executor-capability vocabulary — ``workers/job_types/__init__.py`` —
    checked at ``put()`` against the claiming executor's ``EXECUTOR_
    PROVIDES``), deliberately DISTINCT from :func:`effective_requires`'s
    ``ServiceSpec.requires`` (the ``resource_slots`` RESERVATION vocabulary,
    registry.py).

    A counted reservation is only refunded at a job's TERMINAL transition
    (:func:`release_job_reservation`) — safe for a bounded job (``struct_
    relax`` runs once, to completion, per claim) but WRONG for a Yield-heavy
    ``coordinator`` job_type (``quest_tick``): each slice re-claims a *fresh*
    ``STATUS:queued`` row after a park (``coordinator`` never sets
    ``reclaim_stale_running``), so reserving on every claim with no
    intervening refund would exhaust a capacity-1 slot after the job's very
    first ``Yield`` — permanently stranding it (gr335087 postmortem). This
    reads the SAME capability vocabulary (``claude_bin`` et al.) but only
    ever feeds a CHECK (:func:`_coordinator_capability_ok`), never a
    reservation.

    Node executors already check fixed tokens against their own capabilities.
    With ``conditional_only``, return just the host requirements, even when a
    token was also declared as a fixed executor capability.

    Lazy import: some ``job_type`` modules (``diagnose_gripe``) import THIS
    module, so importing ``precis.workers.job_types`` at module level here
    would cycle.
    """
    job_type = meta.get("job_type")
    if not job_type:
        return frozenset()
    from precis.workers.job_types import get_job_type

    spec = get_job_type(str(job_type))
    if spec is None:
        return frozenset()
    requires = frozenset() if conditional_only else spec.requires
    params = meta.get("params")
    if spec.conditional_requires is not None and isinstance(params, dict):
        requires = requires | spec.conditional_requires(params)
    return requires


def _coordinator_capability_ok(
    meta: dict[str, Any], advertised: dict[str, set[str]], default_host: str
) -> bool:
    """Check-only (never reserves) per-host capability gate for a
    ``coordinator`` job_type's declared :func:`job_type_requires`.

    ``True`` when the job_type declares nothing, or every token it declares
    is advertised on the host that would actually run it (its ``target_node``
    pin, else this claiming host — mirroring the ``res_host`` derivation
    :func:`claim_executor_jobs`'s reservation path uses) — ``False`` drops
    the row from THIS claim (the lock frees at commit; it stays queued for a
    capable host/worker to pick up next cycle). Opt-in via
    ``claim_executor_jobs(check_job_type_requires=True)`` — passed by
    ``coordinator`` (gr335087: a claude-less host's coordinator worker was
    claiming ``quest_tick`` and failing every tick at the LLM stage) and
    ``job_inproc`` (gr537770: a worker without ``PRECIS_UPLOAD_STAGING``
    was claiming ``paper_pull`` upload legs and failing them at the
    staged-file read). If literally no host in the fleet ever advertises a
    declared token, the sweeper's ``_alert_unschedulable_jobs`` pages instead
    of the job silently starving forever.
    """
    requires = job_type_requires(meta)
    if not requires:
        return True
    if meta.get("executor") == "job_inproc":
        from precis.workers.executors.job_inproc import conditional_process_ok

        if not conditional_process_ok(requires):
            return False
    params = meta.get("params") or {}
    host = str(params.get("target_node") or default_host)
    return requires <= advertised.get(host, set())


def placement_requires(meta: dict[str, Any]) -> frozenset[str]:
    """The service's required host capabilities apply to every eligible machine."""
    job_type = meta.get("job_type")
    spec = SERVICES_BY_NAME.get(str(job_type)) if job_type else None
    needed = frozenset(spec.placement) if spec else frozenset()
    adapter = meta.get("flow_adapter")
    if (
        meta.get("workflow_version") == 2
        and job_type in ("llm_ro", "llm_code")
        and adapter in ("claude", "codex")
    ):
        return needed | {f"{adapter}_bin"}
    return needed


def _placement_ok(
    meta: dict[str, Any],
    advertised: dict[str, set[str]],
    default_host: str,
) -> bool:
    """The execution host must advertise the complete set requested by the service."""
    tokens = placement_requires(meta)
    if not tokens:
        return True
    params = meta.get("params") or {}
    host = str(params.get("target_node") or default_host)
    return tokens <= advertised.get(host, set())


def advertised_by_host(conn: Connection) -> dict[str, set[str]]:
    """Public read of :func:`_advertised_by_host` — what each live host
    advertises in ``resource_slots`` (the plan tick's queued-job note)."""
    return _advertised_by_host(conn)


def placement_gap(
    meta: dict[str, Any],
    advertised: dict[str, set[str]],
) -> frozenset[str]:
    """Return the service requirements if no eligible host has them together."""
    tokens = placement_requires(meta)
    if not tokens:
        return frozenset()
    pin = (meta.get("params") or {}).get("target_node")
    hosts = [advertised.get(str(pin), set())] if pin else list(advertised.values())
    if any(tokens <= have for have in hosts):
        return frozenset()
    return tokens


PARENT_GATED_EXECUTORS: tuple[str, ...] = ("ssh_node",)


def parent_pause_gaps(conn: Connection) -> dict[int, frozenset[str]]:
    """Return the blocking content tags for claimable runs on paused parents."""
    from precis.store._todo_sql import SERVES_PARENT_WAIT_KEY
    from precis.workers import claim_pause

    runs = [
        run
        for executor in PARENT_GATED_EXECUTORS
        for run in jobapi.runs(conn, jobapi.Where(executor=executor, states=CLAIMABLE))
    ]
    tags, terminal = claim_pause._run_tags(conn, runs)
    return {
        run.id: frozenset(held)
        for run in runs
        if run.parent is not None
        and run.parent not in terminal
        and (
            held := {
                tag
                for tag in tags.get(run.parent, set())
                if not (
                    tag.startswith("waiting-for:")
                    and tag == (run.data or {}).get(SERVES_PARENT_WAIT_KEY)
                )
            }
        )
    }


def _advertised_by_host(conn: Connection) -> dict[str, set[str]]:
    """``host -> {resources it currently advertises}`` from ``resource_slots``.

    The self-gating map (slice 6d): a required resource that no host — or
    not *this* host — advertises is not reserved (it falls back to the
    ``target_node`` pin), so activating ``requires`` can't strand a job in
    the window before the heartbeat self-probe has populated the table.

    gr333274 (follow-up to gr333205's sweeper fix, ``_alert_unschedulable_
    jobs``): joined to ``host_heartbeat`` and filtered to
    :data:`~precis.workers.nursery.HOST_DARK_SILENCE_MIN` freshness — the
    SAME staleness cutoff, same shape. A ``resource_slots`` row is only
    retracted by the retract-on-absent discipline inside a *live* heartbeat
    pass; a host that's retired outright (decommissioned, or just stopped
    heartbeating) leaves its last advertisement frozen forever. Without
    this filter, a job pinned via ``target_node`` to that fossil host would
    read the dead capability as live and pass the reservation gate, even
    though nothing will ever run it there.

    Filtering is UNIFORM (every host, not just ``target_node`` pins): the
    real heartbeat probe (``heartbeat.py``'s ``_collect_and_upsert``) always
    writes ``host_heartbeat`` before it calls ``_report_resource_slots`` to
    sync ``resource_slots`` — in the SAME pass — so any host with a
    ``resource_slots`` row necessarily has a heartbeat row at least that
    fresh. The claiming host's own advertisement (the ``default_host``
    fallback when there's no pin) is never legitimately "advertised but
    heartbeat-less" in production; there is no first-boot gap to special-
    case here (unlike the *derivation* self-gate above, which handles the
    window before the probe has populated ``resource_slots`` at all — a
    missing row, not a stale one).
    """
    rows = conn.execute(
        "SELECT rs.host, rs.resource FROM resource_slots rs "
        "JOIN host_heartbeat hh ON hh.host = rs.host "
        "WHERE hh.ts > statement_timestamp() - %(silence)s::interval AND (rs.capacity > 0 OR rs.kind <> 'hard')",
        {"silence": f"{HOST_DARK_SILENCE_MIN} minutes"},
    ).fetchall()
    out: dict[str, set[str]] = {}
    for host, resource in rows:
        out.setdefault(str(host), set()).add(str(resource))
    return out


def dark_advertised_by_host(conn: Connection) -> dict[str, set[str]]:
    """``host -> {resources it last advertised}`` for hosts whose
    ``host_heartbeat`` is stale — the dark complement of
    :func:`_advertised_by_host` (gr681494).

    A dark host's ``resource_slots`` rows are fossil, not retracted — only
    a *live* heartbeat pass retracts them — so they still describe what the
    host would offer were it alive. ``plan_dispatch._step_unplaced`` reads
    the map to collapse its "job unplaceable — provision a host?" asks: a
    job whose placement tokens fit only a dark host waits on the ONE
    ``host-dark`` alert instead of fanning out a per-job ask.

    The heartbeat predicate mirrors ``nursery._detect_host_dark`` exactly
    (stale ``ts``, not ``meta.retired``, not ``meta.ephemeral``, not a
    12-hex container id, not an empty-probe dev checkout): an ask is only
    safe to suppress for a host that alert will actually page. That
    includes its coverage cap — the detector pages the 50 stalest hosts
    (``ORDER BY ts, host LIMIT 50``), so this map holds the same 50
    (td681892): suppressing the ask of a host past the cap would hide a
    gap no alert names. The ``host`` tie-break keeps the two windows
    identical on equal timestamps — without it Postgres could return
    different boundary rows for each query, suppressing an ask for a
    host the alert never named.
    """
    rows = conn.execute(
        "SELECT rs.host, rs.resource FROM resource_slots rs "
        "JOIN ("
        "SELECT hh.host FROM host_heartbeat hh "
        "WHERE hh.ts < now() - %(silence)s::interval "
        "AND (hh.meta->>'ephemeral') IS DISTINCT FROM 'true' "
        "AND (hh.meta->>'retired') IS NULL "
        "AND hh.host !~ '^[0-9a-f]{12}$' "
        "AND NOT ("
        "hh.meta ? 'worker_units' "
        "AND (hh.meta->'worker_units' = '{}'::jsonb "
        "OR hh.meta->'worker_units'->'units' = '{}'::jsonb) "
        "AND COALESCE(hh.meta->'activity', '{}'::jsonb) = '{}'::jsonb"
        ") "
        "ORDER BY hh.ts ASC, hh.host LIMIT 50"
        ") hh ON hh.host = rs.host WHERE rs.capacity > 0 OR rs.kind <> 'hard'",
        {"silence": f"{HOST_DARK_SILENCE_MIN} minutes"},
    ).fetchall()
    out: dict[str, set[str]] = {}
    for host, resource in rows:
        out.setdefault(str(host), set()).add(str(resource))
    return out


def _host_recently_dark(conn: Connection, host: str) -> bool:
    """True when ``host`` has a ``host_heartbeat`` row that is stale but not
    ancient — i.e. it beat recently enough that its slot map should come
    back with the next healthy pass.

    Both other shapes deliberately read False: no row at all (the host has
    never heartbeated — its first probe hasn't populated the table, the
    exact window the unadvertised-requires fallback exists for) and a row
    stale past :data:`_DARK_CLAIM_DEFER_MAX_MIN` (a fossil/permanently-down
    advertisement — the fallback must still fire or a pinned queue strands
    forever)."""
    row = conn.execute(
        "SELECT ts FROM host_heartbeat WHERE host = %s", (host,)
    ).fetchone()
    if row is None or row[0] is None:
        return False
    age_min = (datetime.now(UTC) - row[0]).total_seconds() / 60.0
    return HOST_DARK_SILENCE_MIN < age_min <= _DARK_CLAIM_DEFER_MAX_MIN


def _mem_pressured_hosts(conn: Connection) -> set[str]:
    """Hosts under measured memory pressure (6d-deferred, soft veto).

    A host whose soft ``mem`` gauge (:meth:`Store.sync_soft_signal`) has hit
    ``free = 0`` is out of headroom; the claim skips reserving *heavy*
    (requires-bearing) jobs there so a jetsam-prone box (macOS) isn't handed
    another GPU/container/TTS job while it's thrashing. Dark until the
    heartbeat writes a ``mem`` row — no rows ⇒ empty set ⇒ no veto.
    """
    rows = conn.execute(
        "SELECT host FROM resource_slots WHERE resource = 'mem' "
        "AND kind = 'soft' AND free <= 0"
    ).fetchall()
    return {str(r[0]) for r in rows}


def renew_lease_if_mine(
    conn: Connection, ref_id: int, meta: dict[str, Any], lease_seconds: int
) -> bool:
    """Renew ``ref_id``'s ``lease_until`` IFF this claim's lease identity
    still matches the DB row right now — the "still mine" half of a
    long-running in-proc drain loop's mid-run lease keepalive (e.g.
    ``job_inproc``'s ``embed_batch``, whose ``params.limit`` batch can run
    past ``PRECIS_JOB_INPROC_LEASE_S`` on a slow embedder).

    Compares ``meta``'s ``lease_boot_id``/``lease_process``/``lease_host``
    — the SAME triple :func:`claim_executor_jobs`'s ``_stamp_lease_identity``
    stamped at claim time — against the row's CURRENT values, using
    null-safe ``IS NOT DISTINCT FROM`` on all three (a worker with no
    minted boot_id stamps all-``None`` identity — see
    :func:`_this_worker_lease_identity` — and plain SQL ``=`` never
    matches ``NULL = NULL``, which would make every renewal on such a
    worker spuriously "fail").

    Returns ``True`` (lease extended by ``lease_seconds``) when the
    identity still matches; ``False`` when the row's identity has since
    changed (or the row is gone) — i.e. another worker generation has
    already reclaimed it (epoch or expiry arm) while this one kept
    running. The caller MUST stop its work immediately without writing a
    terminal status on a lost lease: the new claimant now owns the job and
    will drive it to completion (or failure) itself; a stale write here
    would race it.
    """
    from precis.workers import claim_holds
    from precis.workers.run_state import proof

    return claim_holds.renew(
        conn,
        ref_id,
        proof(claim_holds.captured(meta)),
        timedelta(seconds=lease_seconds),
    )


def release_job_reservation(conn: Connection, ref_id: int) -> None:
    """Refund + clear a job's ``meta.reserved`` slots (idempotent).

    A no-op for a job that reserved nothing (no ``meta.reserved``). Clears
    the key after refunding so a second terminal transition — e.g. the
    sweeper racing an executor — can't double-refund (the capped release
    also guards the counter). Called at every terminal transition.
    The read does not ask whether the job is retired: a job retired while
    it held a reservation still gives its slots back.
    """
    # job.run's own transitions (state_runs) refund the reservation.
    return


def _service_pinned_hosts(conn: Connection) -> dict[str, frozenset[str]]:
    """service → the set of hosts a host-scoped ``prio > 0``
    ``service_config`` row enables it on (``'*'`` wildcard excluded —
    a wildcard row lights the service everywhere, it doesn't pin it).

    The *placement* read of ``service_config`` (gr506045): a job_type
    declaring ``JobTypeSpec.service_pin`` may only be claimed on a host
    in this set, so its jobs wait queued while the pinned host is down
    instead of drifting to any live lane or failing. The host identity
    is the heartbeat key (``reserve_host()``), matching what the
    ``precis service`` CLI writes — NOT ``PRECIS_NODE``, which names a
    capability lane, not a machine.
    """
    rows = conn.execute(
        "SELECT service, host FROM service_config WHERE prio > 0 AND host <> '*'"
    ).fetchall()
    out: dict[str, set[str]] = {}
    for service, host in rows:
        out.setdefault(str(service), set()).add(str(host))
    return {k: frozenset(v) for k, v in out.items()}


def _service_pin_hosts_for(
    meta: dict[str, Any], pinned: dict[str, frozenset[str]]
) -> frozenset[str] | None:
    """The enabled-host set this job row's ``service_pin`` resolves to.

    ``None`` when the job_type declares no ``service_pin``, is unknown,
    or the named service has no host-scoped enabled row right now — an
    unpinned job stays host-agnostic (a dark service gate-skips at
    dispatch anyway)."""
    job_type = meta.get("job_type")
    if not job_type:
        return None
    # Lazy: workers.job_types must not be a module-level import here —
    # job_type modules themselves import from executors land (cycle).
    from precis.workers.job_types import get_job_type

    spec = get_job_type(str(job_type))
    if spec is None or not spec.service_pin:
        return None
    hosts = pinned.get(spec.service_pin)
    return hosts if hosts else None


def installed_job_types() -> list[str] | None:
    """Return provider names. Tests that supply their own job specs may return None."""
    from precis.workers.job_types import known_job_types

    return known_job_types()


_UNINSTALLED_NOTED_AT: float | None = None
_UNINSTALLED_NOTE_EVERY_S = 6 * 3600.0


def _note_uninstalled_job_types(conn: Connection, installed: list[str]) -> None:
    """One status line per process (and per six hours) naming the job types
    that have queued rows but no installed spec here, with their row counts.
    The rows themselves are left alone by the claim SQL; this is the only
    trace, so an operator can see why a queue is not draining. Never raises:
    a failure of this report must not stop a claim."""
    global _UNINSTALLED_NOTED_AT
    now = time.monotonic()
    if (
        _UNINSTALLED_NOTED_AT is not None
        and now - _UNINSTALLED_NOTED_AT < _UNINSTALLED_NOTE_EVERY_S
    ):
        return
    _UNINSTALLED_NOTED_AT = now
    try:
        rows = [
            (group.key[0], group.n)
            for group in jobapi.count(
                conn, jobapi.Where(states=CLAIMABLE), by=("job_type",)
            )
            if group.key[0] is not None and group.key[0] not in installed
        ]
    except Exception:
        log.debug("claim: uninstalled-job-type report failed", exc_info=True)
        return
    if rows:
        log.info(
            "claim: job types with no installed spec on this process, rows "
            "left queued untouched: %s",
            ", ".join(f"{r[0]} x{r[1]}" for r in rows),
        )


def _run_claim_policy(
    conn: Connection,
    *,
    candidates: Sequence[jobapi.Run],
    host: str,
    class_rank: bool,
    eligible_lanes: frozenset[str],
) -> Policy:
    """Resolve the shared ordering policy for claims and slice-boundary yields."""
    from precis.workers.claim_order import Policy

    weights = lane_share_weights(conn) if class_rank else {}
    advertised = _advertised_by_host(conn)
    host_count: dict[str, int] = {}
    for resources in advertised.values():
        for resource in resources:
            host_count[resource] = host_count.get(resource, 0) + 1
    warm_hosts = {
        run.target_host or host
        for run in candidates
        if _footprint_admission.effective_model(jobapi.run_meta(run))
    }
    warm_model = _footprint_admission.last_models(conn, warm_hosts)
    return Policy(
        class_rank=class_rank,
        age_step_s=claim_age_step_s(),
        class_age_s=claim_class_age_s(),
        factory_types=frozenset(FACTORY_PIPELINE_JOB_TYPES),
        release_types=frozenset(RELEASE_LEG_JOB_TYPES),
        lane_weights=weights,
        eligible_lanes=eligible_lanes,
        host_count=host_count,
        warm_model=warm_model,
        default_host=host,
        background_every=_BG_SHARE_EVERY,
        charge_s=_BATCH_CLAIM_CHARGE_S,
        requires=lambda run: effective_requires(jobapi.run_meta(run)),
        model=lambda run: _footprint_admission.effective_model(jobapi.run_meta(run)),
    )


def claim_executor_jobs(
    conn: Connection,
    *,
    executor: str,
    limit: int,
    exclude_paused: bool = False,
    node: str | None = None,
    parent_not_paused: bool = False,
    reserve_host_id: str | None = None,
    reclaim_stale_running: bool = False,
    respect_reserve: bool = False,
    check_job_type_requires: bool = False,
    reclaim_counts_toward_limit: bool = False,
    exclude_job_types: frozenset[str] = frozenset(),
    include_job_types: tuple[str, ...] | None = None,
) -> list[tuple[int, str, dict[str, Any]]]:
    """Supply application settings to the transactional run claim pass."""
    from precis import jobrun
    from precis.handlers.skill import code_stamp
    from precis.utils.job_bubble import bubble_job_failure
    from precis.workers import claim_holds, claim_offers, claim_pause, pass_runs
    from precis.workers.claim_order import lane
    from precis.workers.claim_runs import Limits
    from precis.workers.run_state import _holder
    from precis.workers.services import enabled_jobs

    if not jobapi.on_run():
        raise RuntimeError("job claims require PRECIS_JOB_RUN=1")
    worker_types = included_job_types()
    if worker_types is not None:
        include_job_types = (
            worker_types
            if include_job_types is None
            else tuple(sorted(set(include_job_types) & set(worker_types)))
        )
    if limit <= 0:
        raise ValueError("limit must be positive")
    host = reserve_host_id or reserve_host()
    if respect_reserve and reserve_active(conn, host):
        return []
    if executor == "job_inproc":
        from precis.workers.executors.job_inproc import _lease_seconds

        lease = timedelta(seconds=_lease_seconds())
    elif executor == "coordinator":
        from precis.workers.executors.coordinator import _LEASE_MINUTES

        lease = timedelta(minutes=_LEASE_MINUTES)
    elif executor == "ssh_node":
        # The executor sizes each run's lease to its wall bound after the claim.
        from precis.workers.executors.ssh_node import _LEASE_FLOOR_S

        lease = timedelta(seconds=_LEASE_FLOOR_S)
    else:
        raise NotImplementedError(f"job.run claim lease for executor {executor!r}")

    installed = installed_job_types()
    if installed is None:
        types = {
            str(group.key[0])
            for group in jobrun.count(
                conn, jobrun.Where(executor=executor), by=("job_type",)
            )
        }
    else:
        types = set(installed)
        _note_uninstalled_job_types(conn, installed)
    types -= suspended_job_types() | exclude_job_types
    if include_job_types is not None:
        types &= set(include_job_types)
    types = enabled_jobs(conn, host, executor, types)
    if not types:
        return []
    caps = job_type_running_caps(conn)
    executor_cap, reserve = executor_lane_limits(conn, executor, host=host)
    limits = Limits(per_type=caps, executor=executor_cap, reserve=reserve)
    now = datetime.now(UTC)
    waiting = jobrun.runs(
        conn,
        jobrun.Where(
            executor=executor,
            states=CLAIMABLE,
            job_type=sorted(types),
            for_host=node,
            time="due_at",
            until=now,
        ),
        order="queue",
    )
    waiting = [r for r in waiting if node is not None or r.target_host is None]
    dead = (
        jobrun.runs(
            conn,
            jobrun.Where(
                executor=executor,
                states=(RUNNING,),
                job_type=sorted(types),
                for_host=node,
                lease="dead",
            ),
        )
        if reclaim_stale_running
        else []
    )
    candidates = waiting + dead
    unreadable = tuple(sorted(claim_holds.unreadable(conn, candidates)))
    class_rank = claim_class_rank_enabled()
    usage = (
        jobrun.lane_seconds(
            conn, executor, host, timedelta(seconds=claim_share_window_s())
        )
        if class_rank
        else {}
    )
    pause: Literal["none", "record", "record_and_parent"] = (
        "record_and_parent"
        if parent_not_paused
        else "record"
        if exclude_paused
        else "none"
    )

    @functools.lru_cache(maxsize=claim_offers.FORECAST_WINDOW)
    def predicted_rss(
        job_type: str, size_name: str | None, size_value: str | None, minimum: int
    ) -> float | None:
        size = (
            f"{size_name}={size_value}"
            if size_name is not None and size_value is not None
            else ""
        )
        return jobrun.rss_p95(conn, job_type, size, minimum)

    def readoptable(run: jobrun.Run) -> str | None:
        key = claim_holds.detached_handle(run)
        if key:
            return f"observing recorded {key}"
        if executor != "ssh_node":
            return None
        from precis.workers.executors.ssh_node import _readoptable, _run_meta

        meta = _run_meta(run)
        if not _readoptable(meta, node):
            return None
        handle = meta["compute_handle"]
        parked = handle.get("not_before")
        return (
            f"parked detached job (retry after {parked})"
            if parked
            else f"detached compute pid={handle.get('pid')} alive"
        )

    with (
        claim_pause.run_snapshot(conn, candidates) if pause != "none" else nullcontext()
    ):
        held: set[int] = set()
        if pause != "none":
            held |= claim_pause.paused_records(conn, waiting)
        if pause == "record_and_parent":
            held |= claim_pause.paused_parents(conn, waiting)
        # Exclude a paused prefix before the restart LIMIT. Pauses never
        # forgive a reservation or change the capacity census. The locked
        # recheck still catches any later pause on a selected row.
        paused_dead: set[int] = set()
        if dead and pause != "none":
            paused_dead = claim_pause.paused_records(conn, dead)
            if pause == "record_and_parent":
                paused_dead |= claim_pause.paused_parents(conn, dead)
        forecast = claim_offers.Forecast(
            predicted_rss,
            track_refunds=reclaim_stale_running
            and any(run.reserved is not None for run in candidates),
        )
        unavailable = tuple(
            dict.fromkeys(
                (
                    *claim_offers.unavailable_programs(
                        conn, executor, host, candidates, forecast
                    ),
                    *unreadable,
                )
            )
        )
        if unavailable:
            refused = set(unavailable)
            waiting = [r for r in waiting if r.id not in refused]
            candidates = [r for r in candidates if r.id not in refused]
        # A dead, idle structured job needs a new cap slot. Leave any debit,
        # hold or live launch in the census until the database proves it idle.
        restarts = tuple(run.id for run in dead if limits.restart(run))
        running = _running_by_type(
            conn, executor, host, unavailable=(*unavailable, *restarts)
        )
        total = sum(running.values())
        # Keep a closed type out of the small restart window. An old debit
        # must still enter that window for the locked refund.
        capped = (
            run.id
            for run in dead
            if limits.restart(run) and limits.full(run.job_type, running, total)
        )
        unavailable = (*unavailable, *capped)

        policy = _run_claim_policy(
            conn,
            candidates=candidates,
            host=host,
            class_rank=class_rank,
            eligible_lanes=frozenset(
                lane(run)
                for run in waiting
                if run.id not in held and not limits.full(run.job_type, running, total)
            ),
        )
        passed = pass_runs.claim_for_pass(
            conn,
            executor=executor,
            host=host,
            target=node,
            holder=_holder(),
            lease=lease,
            code=code_stamp(),
            limit=limit,
            now=now,
            types=types,
            limits=limits,
            policy=policy,
            usage=usage,
            ticks=_bg_share_ticks.get(executor, 0),
            pause=pause,
            unavailable=unavailable,
            reconsider=functools.partial(forecast.reconsider, conn),
            restarts=restarts,
            unreadable=unreadable,
            paused_dead=tuple(sorted(paused_dead)),
            check_requires=check_job_type_requires,
            reclaim=reclaim_stale_running,
            reclaim_counts=reclaim_counts_toward_limit,
            predicted_rss=predicted_rss,
            actor=jobapi.WORKER_ACTOR,
            readoptable=readoptable,
        )
    _bg_share_ticks[executor] = passed.ticks
    for run in passed.poisoned:
        # The run bubble borrows conn and never uses a Store.
        bubble_job_failure(cast("Store", None), run.id, conn=conn)
        jobrun.event(
            conn, run.id, "job.event", jobapi.WORKER_ACTOR, {"text": run.error}
        )
    return [
        (
            run.id,
            (run.data or {}).get("title") or run.job_type,
            claim_holds.metadata(run),
        )
        for run in passed.runs
    ]


def is_cancel_requested(conn: Connection, ref_id: int) -> bool:
    """Stop cooperatively when cancellation is requested or the run is gone."""
    run = jobapi.get(conn, ref_id)
    return run is None or run.state == CANCEL_REQUESTED


def current_status(conn: Connection, ref_id: int) -> str | None:
    """Return the current run state, if present."""
    run = jobapi.get(conn, ref_id)
    return run.state if run is not None else None


def append_chunk(
    store: Store,
    ref_id: int,
    chunk_kind: str,
    text: str,
    *,
    conn: Connection | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    """Record diagnostic text as a run event on the caller's connection."""
    if chunk_kind in (
        "job_event",
        "job_summary",
        "job_result",
        "job_failure_detail",
    ):
        from precis import jobrun

        if conn is None:
            with store.tx() as owned:
                return append_chunk(
                    store, ref_id, chunk_kind, text, conn=owned, meta=meta
                )
        jobrun.event(
            conn,
            ref_id,
            chunk_kind.replace("_", ".", 1),
            jobapi.WORKER_ACTOR,
            {"text": mask_secrets(text)},
        )
        return
    raise RuntimeError(
        f"append_chunk: {chunk_kind!r} has no job.run event or result mapping"
    )


def _finite_json(value: Any) -> Any:
    """Map non-finite floats to ``None``, recursively.

    Python's json accepts ``Infinity``/``NaN`` (``json.load`` produces them,
    ``json.dumps`` re-emits them), but Postgres ``jsonb`` is strict RFC 8259
    and REJECTS those tokens — so a compute-derived payload carrying one
    (e.g. an empty-set ``min()`` seeded with ``inf``) fails the whole write
    with ``InvalidTextRepresentation``. That once discarded 48 finished GPU
    seed results and misclassified them as ``infra:child-killed``
    (gr614723). ``None`` is
    the honest jsonb spelling of "no finite value here".
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_json(v) for v in value]
    return value


def set_meta(conn: Connection, ref_id: int, **fields: Any) -> None:
    """Merge ``fields`` into ``job.run.data`` (non-finite floats → ``null``).

    Job transcripts, results and errors are captured output that cannot be
    rephrased, so credential-shaped spans are masked on the way in."""
    from precis import jobrun

    for key in fields:
        if key in jobapi.RUN_COLUMN_KEYS:
            raise ValueError(f"{key} is owned by jobrun.{jobapi.RUN_COLUMN_KEYS[key]}")
    jobrun.data_put(conn, ref_id, mask_secrets_deep(_finite_json(fields)))
    return


def meta_now(conn: Connection, ref_id: int) -> dict[str, Any] | None:
    """The job's meta as committed NOW (the claim-time ``ctx.meta`` is a
    snapshot): :func:`precis.jobapi.get` through the selected layout,
    rebuilt by :func:`precis.jobapi.run_meta`. ``None``: no such job."""
    run = jobapi.get(conn, ref_id)
    return None if run is None else jobapi.run_meta(run)


def cas_meta(conn: Connection, ref_id: int, key: str, expected: Any, new: Any) -> bool:
    """Compare and set one run data key without overwriting its siblings."""
    if not key or new is None:
        raise ValueError("cas_meta needs a key and a non-null new value")
    from precis import jobrun

    if key in jobapi.RUN_COLUMN_KEYS:
        raise ValueError(f"{key} is owned by jobrun.{jobapi.RUN_COLUMN_KEYS[key]}")
    with conn.transaction():
        return jobrun.data_cas(conn, ref_id, key, expected, new)


def classify_transient_backoff_hours(reason: str) -> float | None:
    """Backoff (hours) when ``reason`` reads as a transient failure, else
    ``None``. The table is the router's (:mod:`precis.utils.llm.failure`,
    one owner): a Claude quota notice backs off to its parsed reset
    instant, an account API usage-limit notice to its absolute date, a
    rate limit fifteen minutes, a spend cap two hours, a transport fault
    thirty minutes. Matched against :func:`record_failure`'s ``reason`` —
    the one funnel every executor's failure passes through — so
    classification needs no per-executor wiring. A false negative keeps
    today's 12h·2ᴺ unpark cool-down; a false positive only means one
    earlier retry, still bounded by ``sweeper.UNPARK_CAP``."""
    return _failure_backoff_hours(reason, now=datetime.now(UTC))


PAUSE_BACKOFF = timedelta(hours=2)
MAX_PAUSE_PARKS = 6


def park_job_until(
    store: Store,
    conn: Connection,
    ref_id: int,
    wake_at: datetime | None,
    note: str,
    *,
    grant: Claim | None = None,
    submit_attempt: str | None = None,
    temporary_submit_pin: bool = False,
) -> bool:
    """Park a running job until ``wake_at`` — the non-coordinator lane's
    Yield (gr482938): ``STATUS:waiting_time`` + ``meta.wake_when``
    ``{'kind': 'at_time', 'payload': {'ts': …}}``, which the
    wake_runner's ``at_time`` selector re-queues once the instant passes
    (the selector is executor-agnostic — the re-queued row goes back to
    whichever executor claimed it). ``wake_at=None`` parks for
    :data:`PAUSE_BACKOFF`.

    Use for a *window-scoped* pause — a quota taper / dollar cap breaker
    trip, a quota-exhaustion notice, a saturated local slot — where the
    SAME job must re-run after the window clears, instead of
    :func:`record_failure` (which terminal-fails it and trips the
    all-failing watchdog on a deliberate pause). The reservation is
    released so a parked job holds no slots while it sleeps; the wake
    re-queue clears the stale lease (``wake_runner._requeue``), so the
    next claim is a clean fresh-work claim with no attempt bump.

    ``True`` when the job parked; ``False`` when the run is gone or it
    has already parked :data:`MAX_PAUSE_PARKS` times (``meta.pause_parks``).
    At the cap the caller records the pause as a normal failure instead
    of letting a never-lifting window hide the job forever. Caller commits.

    ``note`` also lands on ``wake_when.payload.why`` (first 200 chars) so
    the wake_runner's re-queued/cancelled audit line names the pause the
    job was waiting on (gr592789).
    """
    return _park_run_until(
        store,
        conn,
        ref_id,
        wake_at,
        note,
        grant=grant,
        submit_attempt=submit_attempt,
        temporary_submit_pin=temporary_submit_pin,
    )


def _park_run_until(
    store: Store,
    conn: Connection,
    ref_id: int,
    wake_at: datetime | None,
    note: str,
    *,
    grant: Claim | None,
    submit_attempt: str | None,
    temporary_submit_pin: bool,
) -> bool:
    from precis import jobrun
    from precis.workers import run_state

    run = jobapi.hold(conn, ref_id)
    if run is None:
        return False
    meta = run.data or {}
    if submit_attempt is not None and meta.get("submit_attempt") != submit_attempt:
        return False
    parks = int(meta.get("pause_parks") or 0)
    if parks >= MAX_PAUSE_PARKS:
        return False
    at = wake_at if wake_at is not None else datetime.now(UTC) + PAUSE_BACKOFF
    if not run_state.park(
        store,
        ref_id,
        run_state.Parking(
            WAITING_TIME,
            {
                "kind": "at_time",
                "payload": {"ts": int(at.timestamp()), "why": note[:200]},
            },
        ),
        grant=grant,
        conn=conn,
    ):
        return False
    append_chunk(store, ref_id, JOB_EVENT_KIND, note, conn=conn)
    set_meta(conn, ref_id, pause_parks=parks + 1)
    if submit_attempt is not None:
        set_meta(
            conn, ref_id, submit_started_at=None, submit_attempt=None, submit_host=None
        )
        if temporary_submit_pin:
            jobrun.pin(conn, ref_id, None, was=os.environ.get("PRECIS_NODE"))
    return True


def _stamp_retry_after(
    conn: Connection, ref_id: int, reason: str, failure_class: str | None
) -> None:
    """Give the parent sweeper a precise retry time for a transient failure."""
    backoff_hours = classify_transient_backoff_hours(reason)
    if backoff_hours is None:
        return
    transient_fields: dict[str, Any] = {
        "retry_after": (datetime.now(UTC) + timedelta(hours=backoff_hours)).isoformat()
    }
    if failure_class is None:
        transient_fields["failure_class"] = "transient"
    set_meta(conn, ref_id, **transient_fields)


def _reopen_gripe(store: Store, conn: Connection, gripe_id: int) -> None:
    """Restore the gripe in the failing job’s transaction."""
    if todocore_read.on_core("gripe"):
        todocore_write.put_status(
            todocore_read.reader(conn), gripe_id, "open", connection=conn
        )
    else:
        store.add_tag(
            gripe_id,
            Tag.closed("STATUS", "open"),
            set_by="agent",
            replace_prefix=True,
            conn=conn,
        )


def _append_failure_events(
    store: Store, conn: Connection, ref_id: int, reason: str, event_detail: str
) -> None:
    """Write the diagnostic text and the ordinary job event in one transaction."""
    # Decoded session output can carry a literal NUL, which PostgreSQL
    # rejects in text; that would roll back the whole failure record.
    # Lone surrogates (JSON-escaped output) cannot be UTF-8 encoded either.
    # A visible placeholder, not deletion: deleting would rejoin text the
    # caller's credential scrub saw split apart.
    event_detail = (
        event_detail.replace("\x00", "[NUL]").encode("utf-8", "replace").decode("utf-8")
    )
    if event_detail.strip():
        # Forensics only: keep it out of the embedding and summary workers.
        append_chunk(
            store,
            ref_id,
            "job_failure_detail",
            event_detail,
            conn=conn,
            meta={"no_index": "true"},
        )
    append_chunk(store, ref_id, JOB_EVENT_KIND, reason, conn=conn)


def record_failure(
    store: Store,
    ref_id: int,
    reason: str,
    *,
    gripe_rollback: int | None,
    failure_class: str | None = None,
    open_tag: str | None = None,
    event_detail: str = "",
    grant: Claim | None = None,
    conn: Connection | None = None,
) -> None:
    """Settle a failed grant together with its diagnostics, refund and parent notice.

    A callback whose grant has expired cannot publish failure evidence."""
    from precis.workers import run_state

    if conn is None:
        with store.tx() as owned:
            record_failure(
                store,
                ref_id,
                reason,
                gripe_rollback=gripe_rollback,
                failure_class=failure_class,
                open_tag=open_tag,
                event_detail=event_detail,
                grant=grant,
                conn=owned,
            )
        return

    if gripe_rollback is not None and (not todocore_read.on_core("gripe")):
        from precis.port.runner import Runner

        # A legacy choice cannot override a completed copy. Check using this
        # transaction before publishing any tag, disposition or failure detail.
        if Runner().copied(conn):
            raise RuntimeError(
                "Cannot write legacy failure evidence on a copied database"
            )

    # The settlement, evidence and parent notifications share this transaction.
    # A late callback must leave no event, failure marker or parent effect.
    # Lock on the caller's connection first. On an idle borrowed connection
    # this starts the caller's transaction before finish opens its savepoint.
    if not run_state.current(conn, ref_id, grant) or not run_state.finish(
        store, ref_id, FAILED, error=reason, grant=grant, conn=conn
    ):
        return
    if open_tag is not None:
        # A run carries no tags: the mark is a data key the bubble reads.
        set_meta(conn, ref_id, open_tag=open_tag)
    _append_failure_events(store, conn, ref_id, reason, event_detail)
    # gr635381: the error is stamped for EVERY failure, not only
    # classified ones — a bare ``STATUS:failed`` with no breadcrumb
    # forced the reader into the full job_event chunk for the cause.
    if failure_class is not None:
        set_meta(conn, ref_id, failure_class=failure_class)
    _stamp_retry_after(conn, ref_id, reason, failure_class)
    if gripe_rollback is not None:
        _reopen_gripe(store, conn, gripe_rollback)
    # Slice-5 failure bubble.
    from precis.utils.job_bubble import bubble_job_failure

    bubble_job_failure(store, ref_id, conn=conn)
