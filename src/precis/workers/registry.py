"""The factory service registry — one declarative row per thing that runs.

This is the single source of truth the *factory console* + capability
scheduler are built on (gr690514,
slice 1). Before it, "what runs where, gated how" was spread across four
parallel lists that drifted:

1. the imperative ``if _pass_enabled("x"):`` blocks in ``cli/worker.py``,
2. the two profile ``frozenset``s in the same module,
3. the scattered ``env_flag("PRECIS_*_ENABLED")`` extra gates, and
4. a hand-maintained ``AgentSpec`` tuple in ``precis_web/routes/env.py``,
   explicitly "kept loosely aligned" with the real call sites.

A :class:`ServiceSpec` row per pass / job-type / compute service /
daemon / serving endpoint replaces all four. ``cli/worker.py`` derives
its profile membership and extra-enable gates from this table; the
``/env`` (soon ``/factory``) inspector derives its agent list from the
rows that carry an :class:`AgentIntrospect`. A totality test
(``tests/test_worker_registry.py``) AST-parses ``cli/worker.py`` and
fails CI if a wired pass has no spec — so the lists can no longer drift.

Slice 1 is a **pure refactor**: the derived profile sets and gates are
byte-identical to the literals they replace (guarded by the snapshot
test). Later slices layer capability ``requires``, live ``prio`` from
``service_config``, and the console renderer on top of the same table.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Container, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from precis.utils.llm.router import Tier

log = logging.getLogger(__name__)


class ServiceKind(StrEnum):
    """What sort of runnable a :class:`ServiceSpec` describes."""

    PASS = "pass"  # a worker pass (RefPass closure or WorkerHandler)
    JOB = "job"  # a job_type drained by an executor pass
    COMPUTE = "compute"  # a heavy derived-lane service (GPU / container)
    DAEMON = "daemon"  # a standing server process (not a work unit)
    SERVING = "serving"  # an LLM/model serving endpoint


#: The worker ``--profile`` names a pass can run under in the *default*
#: rotation (no ``--only``). ``system`` = every node; ``agent`` =
#: the agent host's OAuth-bearing worker. A pass in neither is cron-/env-driven.
Profile = str


@dataclass(frozen=True, slots=True)
class AgentIntrospect:
    """Deep ``claude -p`` config snapshot for the ``/env`` agent inspector.

    Only the handful of passes that dispatch through ``call_claude_agent``
    (dream, the two reviewers, the in-proc executor) carry one. Moved here
    verbatim from the old ``routes/env.py`` ``AgentSpec`` so the registry
    is the sole source; the inspector projects these fields into its page.
    """

    launchd_label: str
    #: Fallback display string when ``model_env`` isn't set in the agent's
    #: effective env — either a free-form description (e.g.
    #: ``job_claude_inproc``'s ``"(per parent meta.llm_tier)"``) or, for a
    #: row that always resolves through one fixed router tier, left ``""``
    #: in favor of ``tier_default`` below.
    model_default: str
    model_env: str
    #: The router :class:`~precis.utils.llm.router.Tier` this agent's model
    #: resolves through when unset in its effective env — the ``/env``
    #: inspector calls :func:`~precis.utils.llm.router.resolve_model` on it
    #: at render time (rather than baking a model id in here) so the page
    #: reflects a live ``app_settings`` override too, not just the compiled
    #: default. ``None`` ⇒ use ``model_default`` verbatim (a row with no
    #: single fixed tier, e.g. ``job_claude_inproc``).
    tier_default: Tier | None = None
    system_prompt_env: str = ""
    directive_prompt_env: str = ""
    mcp_config_env: str = "PRECIS_MCP_CONFIG"
    disallowed_tools: tuple[str, ...] = ()
    max_turns: int = 20
    timeout_s: int = 600
    env_keys: tuple[str, ...] = ()
    gating: tuple[tuple[str, str], ...] = ()  # (env_var, why)
    wrapper: str = ""


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    """One declarative row per thing the factory runs.

    ``name`` is the stable key used everywhere else (the ``--only`` /
    ``_register`` / ``service_config.service`` token for passes, the
    ``meta.job_type`` for jobs). ``default_profiles`` feeds ``_register``'s
    (``cli/worker.py``) structural registration decision; ``enable_env`` is
    now (§L control cutover) consulted only by the deploy-time seed task —
    the live default a missing ``service_config`` row falls back to is
    ``name in profile_passes`` alone, no env read.  ``requires`` /
    ``uses_model`` / ``uses_external`` / ``cost_sources`` feed the capability
    scheduler + console (later slices). ``introspect`` is set only for the
    ``claude -p`` agents.
    """

    name: str
    label: str
    category: str
    kind: ServiceKind
    one_line: str = ""
    doc_skill: str = ""
    # ── gating (passes) ──────────────────────────────────────────────
    #: worker profiles that run this pass in the default rotation.
    default_profiles: frozenset[Profile] = field(default_factory=frozenset)
    #: True when wired as a ``RefPass`` closure / handler in cli/worker.py
    #: (so the totality test knows to demand a wiring site). Daemons,
    #: serving endpoints, compute services, and job-types are False.
    ref_pass: bool = False
    #: presence marks this a formerly dark-switched pass (always registers,
    #: no ``default_profiles`` needed — see ``_register``/``_should_register``
    #: in cli/worker.py). §L control cutover: the named ``PRECIS_*_ENABLED``
    #: var itself is retired as the LIVE gate — a ``service_config`` row is
    #: the only thing that turns the pass on now — but it's still the name
    #: the deploy-time seed task (``deploy/roles/precis_worker*``) mirrors
    #: into a row from today's plist flag state, and quest_loop_reconcile's
    #: registration-vs-gate-default alignment test still pins it.
    enable_env: str | None = None
    #: registers on every worker like an ``enable_env`` pass, with no env var
    #: naming it: the ``service_config`` priority is its one switch (0 or no
    #: row = off). For a dark pass whose flag no deploy seed ever mirrored.
    registers_dark: bool = False
    #: env vars that must ALL be set non-empty on this host for the pass to
    #: default ON when profile membership alone says yes (gr193672: under
    #: ``--profile all`` the union carries the ``_AGT``-only passes onto
    #: every host, and one with no gate defaulted ON on hosts that cannot
    #: run it — claude_inproc plan ticks hard-failed wherever the claude
    #: CLI / MCP config is absent). Consulted by ``_profile_default_on``
    #: (cli/worker.py) as the no-row baseline only — an explicit
    #: ``service_config`` row still overrides in either direction.
    capability_env: tuple[str, ...] = ()
    #: ``"cli"`` / ``"agent"`` marks a pass whose work can ONLY go through a
    #: claude lane (gr518089) — probed ONCE at worker start (``cli/worker.py``),
    #: logged once, then composed into the per-cycle ``_pass_gate`` as a HARD
    #: veto even over an explicit ``service_config`` row: a transport that can
    #: never work on this host is a host defect, not run control (distinct
    #: from ``capability_env``, which shapes only the no-row DEFAULT — a row
    #: still overrides that one). ``"cli"`` = the pass shells the ``claude``
    #: binary itself (claude_p/subprocess — can't containerize); ``"agent"``
    #: = a ``call_claude_agent`` user, served by the binary OR the verified
    #: container lane. ``--only`` stays the operator escape hatch (ungated,
    #: same as ``service_config``).
    needs_claude: str | None = None
    # ── capability + cost (feeds later slices) ──────────────────────
    requires: frozenset[str] = field(default_factory=frozenset)
    #: Host capabilities a job of this type needs on the host that runs it
    #: (td543917) — the same ``resource_slots`` vocabulary as ``requires``,
    #: but CHECK-ONLY: the claim gate (``executors._common.claim_executor_
    #: jobs``) skips the row on a host whose heartbeat does not advertise
    #: every token, so it waits ``STATUS:queued`` for a capable host, and
    #: nothing is reserved or counted. ``requires`` reserves a capacity-1
    #: slot until the job ends and claims anyway where the token is
    #: unadvertised — wrong for a multi-hour slice session that must never
    #: start on a host without the checkout. The sweeper's
    #: ``_alert_unschedulable_jobs`` pages when no live host advertises them all.
    placement: frozenset[str] = field(default_factory=frozenset)
    uses_model: bool = False
    uses_external: tuple[str, ...] = ()
    prompt_env: str | None = None
    cost_sources: tuple[str, ...] = ()
    #: the ``BatchResult.handler`` string this pass logs under in
    #: ``worker_logs`` when it differs from ``name`` (fetch → fetch_oa,
    #: chase → finding_chase, …). The ``/factory`` console reads
    #: last-success/last-failure by this. ``None`` → same as ``name``.
    log_name: str | None = None
    # ── the /env agent inspector (claude -p passes only) ────────────
    introspect: AgentIntrospect | None = None
    #: A plugin may supply a bounded local capacity check for its own
    #: same-named resource. Return zero to withdraw it on the next heartbeat.
    probe: Callable[[], int] | None = None

    @property
    def log_handler(self) -> str:
        """The name this service's activity lands under in worker_logs."""
        return self.log_name or self.name


# ---------------------------------------------------------------------------
# The catalog. Discriminated by ``kind``; the pass rows are the ones
# ``cli/worker.py`` derives its gating from, so those must stay true.
# ---------------------------------------------------------------------------

_SYS = frozenset({"system"})
_AGT = frozenset({"agent"})

SERVICES: tuple[ServiceSpec, ...] = (
    ServiceSpec(
        name="derive",
        label="Content derivation",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_model=True,
        cost_sources=("llm_summarize",),
        one_line="Process queued Content vectors, keywords and summaries.",
        doc_skill="precis-memory-help",
    ),
    ServiceSpec(
        # §A: the collection+upsert core moved to workers/heartbeat.py so it
        # can run as a per-host pass too, not just the manual/timer-fired
        # `precis heartbeat` CLI. Deliberately NOT on scheduler_leases —
        # heartbeat is the liveness signal that lease/claim machinery is
        # judged by. In-process self-throttled (PRECIS_HEARTBEAT_INTERVAL_
        # SECONDS, default 60s); a double-fire against the still-live
        # launchd/systemd timer (retired only in §L) is a harmless upsert.
        name="heartbeat",
        label="Heartbeat (load + temp)",
        category="health",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Per-host liveness UPSERT (host_heartbeat); self-throttled, "
        "timers pending §L.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="sweeper",
        label="Sweeper (stuck jobs)",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Fail claim-orphaned running jobs so cascades unblock.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="job_coordinator",
        label="Job coordinator",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Drain long-running coordinator jobs one slice per pass.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="wake_runner",
        label="Wake runner",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Re-queue paused coordinator jobs whose wake fired.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="job_ssh_node",
        label="SSH-node executor",
        category="compute",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Drain jobs that shell out to a remote node.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="job_inproc",
        label="In-process job executor (bounded, generic)",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Run one bounded in-process job at a time.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="maintenance",
        label="Backlog maintenance",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Top up due derives, memory review and gripe triage every fifteen minutes.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="quota_probe",
        label="Quota probe (Kimi + Codex)",
        category="health",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Per-host vault Kimi + bounded Codex rollout quota recorder "
        "(external_rate_limits).",
        doc_skill="precis-load-help",
    ),
    ServiceSpec(
        name="quota_check",
        label="Quota check (Claude OAuth)",
        category="health",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Singleton Claude OAuth utilisation refresh (claude_quota_snapshot "
        "+ external_rate_limits).",
        doc_skill="precis-load-help",
    ),
    ServiceSpec(
        name="embedder",
        label="Embedder (serve-embeddings)",
        category="daemon",
        kind=ServiceKind.DAEMON,
        one_line="Per-host bge-m3 model server the worker calls (/readyz).",
        doc_skill="precis-overview",
    ),
)


#: Fast lookup by ``name``.
class _ServicesByName(dict[str, "ServiceSpec"]):
    """``SERVICES_BY_NAME``: the built-in rows, plus the installed plugins' job
    types' rows, which are added the first time the dict is read. They are not
    added at import: a plugin's job-type module imports this module (through
    the executors), so discovering the plugins while this module is being
    imported meets half-initialised modules and loses job types."""

    def _fill(self) -> None:
        _ensure_plugin_services()

    def __getitem__(self, key: str) -> ServiceSpec:
        self._fill()
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self._fill()
        return super().get(key, default)

    def __contains__(self, key: object) -> bool:
        self._fill()
        return super().__contains__(key)

    def __iter__(self) -> Iterator[str]:
        self._fill()
        return super().__iter__()

    def __len__(self) -> int:
        self._fill()
        return super().__len__()

    def keys(self) -> Any:
        self._fill()
        return super().keys()

    def values(self) -> Any:
        self._fill()
        return super().values()

    def items(self) -> Any:
        self._fill()
        return super().items()


SERVICES_BY_NAME: dict[str, ServiceSpec] = _ServicesByName(
    {s.name: s for s in SERVICES}
)


def service_names_for_profile(profile: Profile) -> frozenset[str]:
    """Pass names that run in ``profile``'s default rotation.

    ``cli/worker.py`` derives its ``system_passes`` / ``agent_passes``
    from this instead of the old hand-written ``frozenset`` literals.

    ``"all"`` (§L-a collapsed-worker enablement, one-worker-per-host) is
    not a real ``default_profiles`` member on any :class:`ServiceSpec` —
    it's the union of the ``system`` and ``agent`` rotations, for the
    single collapsed worker that eventually replaces both split units on
    a host. Handled here, not at call sites, so ``--profile all`` reads
    like any other profile everywhere else in ``cli/worker.py``.
    """
    if profile == "all":
        return service_names_for_profile("system") | service_names_for_profile("agent")
    return frozenset(s.name for s in SERVICES if profile in s.default_profiles)


def enable_env_for(name: str) -> str | None:
    """The extra ``PRECIS_*_ENABLED`` flag for pass ``name``, if any."""
    spec = SERVICES_BY_NAME.get(name)
    return spec.enable_env if spec is not None else None


def agent_specs() -> tuple[ServiceSpec, ...]:
    """The passes that carry an :class:`AgentIntrospect` (the /env list)."""
    return tuple(s for s in SERVICES if s.introspect is not None)


def plugin_service_rows(
    specs: Mapping[str, Any], taken: Container[str]
) -> tuple[ServiceSpec, ...]:
    """The :class:`ServiceSpec` rows plugin job types declare (their
    ``JobTypeSpec.service``). A row is kept only when it is a JOB row named
    like its job type and no built-in row already holds the name."""
    rows: list[ServiceSpec] = []
    for name, spec in specs.items():
        row = getattr(spec, "service", None)
        if row is None:
            continue
        if not isinstance(row, ServiceSpec) or row.name != name:
            log.warning(
                "job type %r: its service row is not a ServiceSpec of that name", name
            )
            continue
        if row.kind is not ServiceKind.JOB:
            log.warning("job type %r: its service row must be kind JOB", name)
            continue
        if isinstance(taken, dict):  # read without the lazy fill
            held = dict.get(taken, name)
            present = dict.__contains__(taken, name)
        else:
            held, present = None, name in taken
        if held is row:
            continue  # this very row is already in: a second merge is a no-op
        if present:
            log.warning(
                "job type %r: a built-in service row already has the name", name
            )
            continue
        rows.append(row)
    return tuple(rows)


def merge_plugin_service_rows(specs: Mapping[str, Any]) -> None:
    """Add the plugin job types' service rows to ``SERVICES_BY_NAME`` (in
    place, so modules that imported the dict see them) and to the tuple
    :func:`all_services` returns. Idempotent: the row already present for a
    name is kept without a warning; only a clash with a *different* row (a
    built-in's, say) is logged and skipped."""
    global _PLUGIN_ROWS
    extra = plugin_service_rows(specs, SERVICES_BY_NAME)
    if extra:
        _PLUGIN_ROWS = (*_PLUGIN_ROWS, *extra)
        dict.update(SERVICES_BY_NAME, {s.name: s for s in extra})


#: The plugin rows merged so far (``SERVICES`` itself stays the built-in table).
_PLUGIN_ROWS: tuple[ServiceSpec, ...] = ()
_PLUGIN_ROWS_FINAL = False
_ENSURING = False


def _ensure_plugin_services() -> None:
    """Merge the installed plugins' job-type rows once their discovery has
    produced a final answer. A re-entrant ask (a plugin module is loading) or
    a discovery that is not final yet returns without marking itself done, so
    the next read tries again."""
    global _PLUGIN_ROWS_FINAL, _ENSURING
    if _PLUGIN_ROWS_FINAL or _ENSURING:
        return
    _ENSURING = True
    try:
        from precis.workers import job_types

        merge_plugin_service_rows(job_types._get_plugin_specs())
        _PLUGIN_ROWS_FINAL = job_types._plugin_discovery_final()
    finally:
        _ENSURING = False


def all_services() -> tuple[ServiceSpec, ...]:
    """Every service row: the built-ins (:data:`SERVICES`) then the installed
    plugins' job-type rows."""
    _ensure_plugin_services()
    return (*SERVICES, *_PLUGIN_ROWS)


__all__ = [
    "SERVICES",
    "SERVICES_BY_NAME",
    "AgentIntrospect",
    "Profile",
    "ServiceKind",
    "ServiceSpec",
    "agent_specs",
    "all_services",
    "enable_env_for",
    "merge_plugin_service_rows",
    "plugin_service_rows",
    "service_names_for_profile",
]
