"""``plan_tick`` job_type — one LLM tick of the planner coroutine.

The dispatcher mints a ``plan_tick`` job under every ``meta.llm_tier``-set
todo with no live job and no live open children. The harness is rung 0 of
the effective tier's placement chain (:func:`_tick_transport`):

* a ``claude_agent`` rung runs the tick as a real ``claude -p`` agent (MCP
  tools, OAuth Max) through the router (:func:`_run_claude_tick`) —
  ``bypassPermissions`` + env-back-door context;
* an ``openai_tools`` rung drives the precis verbs in-process over the OSS
  ``tools=`` loop (:func:`_run_oss_tick`), context bound in a ContextVar.
  ``llm.chain.big`` (local qwen3-235b → OSS cloud) steers both model and
  harness onto local hardware.

The effective tier comes from the operations registry
(:mod:`precis.utils.llm.operations`), so an ``llm.op.plan_tick`` override
can change the tier, model, or chain used to pick the harness.

What the planner does during the tick (mint children, yield to user, halt,
or finish) is its own call; the runner doesn't interpret the output — it
captures the final text as a ``job_summary`` chunk under the job ref, and
lets the dispatcher's next sweep notice whatever state the planner set.

Closed vocab: ``meta.params`` carries ``model`` (``opus``/``sonnet``/
``haiku``), an optional ``timeout_s``, and an optional ``decompose`` bool.
``model`` is synthesized from the parent's ``meta.llm_tier`` at dispatch —
callers normally don't write ``params`` directly. ``decompose=True`` is
the one exception: set only by
:func:`precis.workers.executors.claude_inproc._mint_auto_decompose` when a
tick's resume-streak exceeds its cap — same job_type, same transport, but
the user prompt gets a forcing instruction (:data:`_DECOMPOSE_INSTRUCTION`)
telling the planner to split the stuck leaf into subtasks instead of
attempting it.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from precis import jobapi
from precis.runtime.scope import DOMAIN_ENV, DOMAINS
from precis.todocore import read as todocore_read
from precis.todorows import data as todorows_data
from precis.utils.llm.router import (
    PLANNER_MODEL_ALIASES,
    Tier,
    Transport,
    _apply_placement,
    resolve_chain,
    select_transport,
)
from precis.utils.llm.router import (
    PLANNER_TIER_BY_ALIAS as _TIER_BY_ALIAS,
)
from precis.workers.envelope import ENVELOPES

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)


def _capture_context(store: Store, job: int, blocks: Any) -> None:
    """Keep the tick's assembled prompt input on its job, never fatally."""
    if jobapi.on_run():
        _persist_run_context(store, job, blocks)
    else:
        from precis.utils.prompt import persist_assembled_context

        persist_assembled_context(store, job, blocks)


def _persist_run_context(store: Store, run: int, blocks: Any) -> None:
    """Keep the assembled prompt input in the run's data, never fatally."""
    try:
        if not blocks:
            return
        from precis import jobrun
        from precis.utils.prompt.capture import assembled_context_meta

        with store.pool.connection() as conn:
            jobrun.data_put(conn, run, assembled_context_meta(blocks))
            conn.commit()
    except Exception:
        log.exception("plan_tick: failed to capture assembled context for run %s", run)


#: Forcing instruction prepended to the user prompt for an auto-decompose
#: tick (``params.decompose=True`` — gripe 168886 tier 2). The stalled
#: leaf's prior attempts are already visible in the normal prompt's
#: "Children status" block (every earlier ``plan_tick`` job under this
#: parent carries a ``job_result`` chunk, including the "failed (hit
#: {reason} {streak} times, cap {cap}) — split this into smaller
#: subtasks" verdict that triggered this tick), so the instruction only
#: needs to redirect the planner's *action* — split, don't retry.
_DECOMPOSE_INSTRUCTION: str = (
    "## Decompose mode\n\n"
    "This leaf has repeatedly hit its turn/budget ceiling without "
    "converging — see the failed attempts below (each prior plan_tick "
    'job\'s result, under "Children"). Your ONLY job this tick is to '
    "read the brief and those failed attempts, then mint 2-5 concrete "
    "child subtasks, each completable in a single tick. Do NOT attempt "
    "the original task yourself — no writing, no research beyond what's "
    "needed to scope the split. Mint the children, then stop.\n"
)


#: Per-tick ``--max-turns`` ceiling for the planner subprocess. A research +
#: write section tick (read chunks, search the corpus, mint citations, write
#: paragraphs) legitimately needs many tool-call turns; 30 was too tight for
#: citation-dense sections (the agent front-loaded research and hit the wall
#: before writing — bubbling as a resume-streak failure), so the default is
#: 60. A tick that still hits the ceiling is a *resumable exhaustion*, not a
#: hard failure (see ``executors/claude_inproc._resume_reason``). Override via
#: ``PRECIS_PLAN_TICK_MAX_TURNS``.
_DEFAULT_MAX_TURNS: int = 60


#: Per-tick cost ceiling for the claude tick (``--max-budget-usd``). Higher than
#: the ``claude_agent`` default ($2) because a plan_tick is a multi-turn agentic
#: run that legitimately spends more than a one-shot call, so a lower cap would
#: truncate normal ticks. It is a runaway-spend backstop, not a normal-tick
#: limit; a tick cut off by the cap is treated as a *resumable exhaustion* (the
#: same handling as ``--max-turns`` / timeout). Override via
#: ``PRECIS_PLAN_TICK_MAX_USD``.
_DEFAULT_MAX_USD: float = 5.00


#: Park horizon for a pre-flight MCP-gate refusal
#: (``LlmResult.mcp_not_ready`` — the ``_claude_subprocess`` readiness gate
#: failed closed and the pass never started: zero turns, $0, no minted
#: work). Mirrors ``halt_policy.INFRA_RETRY_DELAY`` — the horizon a
#: declared infra halt already retries on: a local ``precis serve`` blip
#: clears in seconds-to-minutes and a parked probe costs nothing, so the
#: short horizon is safe; a persistent outage stays bounded by
#: ``executors/_common.MAX_PAUSE_PARKS`` and the resume-streak cap
#: (gr657599).
_MCP_GATE_RETRY_DELAY: timedelta = timedelta(minutes=15)


DESCRIPTION: str = (
    "one LLM planner tick on a meta.llm_tier-set todo — reads body + "
    "child summaries, mints children / yields / finishes"
)


PARAMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {
            "type": "string",
            "enum": list(PLANNER_MODEL_ALIASES),
            "description": "Which capability tier to run (the router maps it to "
            "a model and selects its transport). Synthesized "
            "from the parent's meta.llm_tier at dispatch time.",
        },
        "timeout_s": {
            "type": "integer",
            "minimum": 30,
            "maximum": 3600,
            "description": "Wall-clock cap on the tick. Default 1800s (30 min).",
        },
        "decompose": {
            "type": "boolean",
            "description": "Auto-decompose recovery tick (gripe 168886 tier 2): "
            "prepends a forcing instruction telling the planner to split the "
            "stalled leaf into 2-5 subtasks instead of attempting it. Set only "
            "by the executor's streak-exhaustion guardrail, never by a caller.",
        },
        "select": {
            "type": "object",
            "description": "Optional structured selection, threaded "
            "from the parent's meta.llm_select at dispatch time — placement "
            "('local'/'cloud'), thinking (bool), effort "
            "('low'/'medium'/'high'), temperature (0..2). Read defensively: a "
            "malformed dict degrades to no override rather than failing the tick.",
        },
        "envelope": {
            "type": "string",
            "enum": sorted(ENVELOPES),
            "description": "Named permission envelope the tick runs boxed "
            "inside (precis.workers.envelope.ENVELOPES — 'scout': --tools "
            "WebSearch and no MCP server at all). Declared means "
            "required: an unknown name fails the job closed, and a "
            "fenced tick is pinned to the claude_agent transport — the "
            "envelope's facets exist only on that wire.",
        },
        "domain": {
            "type": "string",
            "enum": sorted(DOMAINS),
            "description": "Named surface domain the tick's spawned MCP "
            "server binds (precis.runtime.scope.DOMAINS), exported to it "
            "as PRECIS_DOMAIN. Declared means required: an unknown name "
            "fails the job closed. Absent, the server resolves its own "
            "default ('all').",
        },
        "scout": {
            "type": "object",
            "properties": {
                "folder": {"type": "integer", "minimum": 1},
                "quest": {"type": "integer", "minimum": 1},
            },
            "required": ["folder", "quest"],
            "additionalProperties": False,
            "description": "Required with envelope='scout': the todo the "
            "tick files 'scout lead: …' children under and the quest "
            "whose logbook takes one line per pass.",
        },
    },
    "required": ["model"],
    "additionalProperties": False,
}


COMPATIBLE_EXECUTORS: frozenset[str] = frozenset({"claude_inproc"})


#: The ``claude_inproc`` executor supplies ``claude_bin`` for the Claude
#: harness and ``mcp_config`` to advertise precis tools on both harnesses.
REQUIRES: frozenset[str] = frozenset({"claude_bin", "mcp_config"})


@dataclass(frozen=True)
class PlanTickOutcome:
    """Result of one planner tick.

    ``stdout`` is captured for the ``job_summary`` chunk. ``exit_code``
    decides the job's STATUS (0 → succeeded, non-zero → failed).
    """

    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    #: Explicit resumable-exhaustion signal from a non-claude transport (the
    #: in-process OSS tools loop, which emits no stream-json for the executor's
    #: ``_resume_reason`` to parse). ``None`` on the claude path — its resume
    #: reason stays derived from the stream + exit code, unchanged/byte-identical.
    resume_reason: str | None = None
    #: The router's earliest-retry instant on a window-scoped pause
    #: (``resume_reason == "paused"`` — quota taper / dollar cap /
    #: saturated local slot); the executor parks the job until it
    #: (gr482938). ``None`` on every other outcome.
    retry_at: datetime | None = None
    #: Worker-written fixed-format line for a fenced (envelope) tick —
    #: ``scout: N leads accepted`` or ``scout pass rejected: <token>``
    #: (td573740 round 4). The runner stores it as ``job_summary`` in
    #: place of the agent's final text, so the raw reply is stored
    #: nowhere a later prompt builds from. ``None`` on every unfenced
    #: outcome — those keep the final text as before.
    worker_summary: str | None = None


def validate_submit(
    # unused -- kept for the registry's uniform signature; tests pass None
    store: Any,
    *,
    gripe_id: int | None = None,
    params: dict[str, Any],
) -> str | None:
    """Submit-time check. Today: only validates the model value.

    ``gripe_id`` is ignored — plan_tick parents are todos, not gripes.
    Kept in the signature for the registry's uniform interface.
    """
    del gripe_id
    model = params.get("model")
    if model not in PLANNER_MODEL_ALIASES:
        return (
            f"plan_tick: params.model must be one of "
            f"{list(PLANNER_MODEL_ALIASES)}, got {model!r}"
        )
    if "envelope" in params:
        envelope = params["envelope"]
        if not isinstance(envelope, str) or envelope not in ENVELOPES:
            return (
                f"plan_tick: params.envelope must be a registered envelope "
                f"{sorted(ENVELOPES)}, got {envelope!r}"
            )
        # Declared means fully declared: a fenced tick's worker code
        # needs its wiring params up front, and decompose is meaningless
        # inside a box (and refused at mint time regardless).
        if envelope == "scout":
            from precis.workers import scout_tick

            try:
                scout_tick.parse_scout_params(params)
            except scout_tick.ScoutConfigError as exc:
                return f"plan_tick: {exc}"
            if params.get("decompose"):
                return (
                    "plan_tick: params.decompose has no meaning inside a "
                    "named envelope — a fenced tick runs the scout prompt, "
                    "not the planner's"
                )
    if "domain" in params:
        domain = params["domain"]
        if not isinstance(domain, str) or domain not in DOMAINS:
            return (
                f"plan_tick: params.domain must be a registered domain "
                f"{sorted(DOMAINS)}, got {domain!r}"
            )
    if "scout" in params and params.get("envelope") != "scout":
        # A scout config without its envelope is a dropped or mistyped
        # key: the tick would run the scout procedure on the open
        # planner path (prod MCP + Bash). Refuse here and again in run()
        # for a hand-minted job (td573740 round 3).
        return (
            "plan_tick: params.scout requires params.envelope='scout', got "
            f"envelope={params.get('envelope')!r}"
        )
    return None


def _apply_decompose_mode(prompts: Any, params: dict[str, Any]) -> Any:
    """Prepend :data:`_DECOMPOSE_INSTRUCTION` to the user prompt when
    ``params.decompose`` is set — a no-op otherwise.

    Only the variable user layer changes; the cached system prompt is
    returned byte-identical so the Anthropic prompt-cache prefix still hits across a decompose tick."""
    if not params.get("decompose"):
        return prompts
    from precis.workers.planner_prompt import PlannerPrompts

    return PlannerPrompts(
        system=prompts.system,
        user=f"{_DECOMPOSE_INSTRUCTION}\n{prompts.user}",
    )


#: ``params.select`` knob names, in the fixed order :func:`_select_knobs`
#: returns them (placement, thinking, temperature, effort).
_SELECT_PLACEMENT_VALUES: frozenset[str] = frozenset({"local", "cloud"})
_SELECT_EFFORT_VALUES: frozenset[str] = frozenset({"low", "medium", "high"})


def _select_knobs(
    sel: Any,
) -> tuple[str | None, bool | None, float | None, str | None]:
    """Defensively pull ``(placement, thinking, temperature, effort)`` out of
    ``params['select']`` (``meta.llm_select``, threaded through by dispatch).

    Every field independently degrades to ``None`` on a wrong type / bad
    value rather than raising — corrupt or hand-edited meta must not crash a
    tick; ``None`` on a field just means "let dispatch resolve the tier
    default", the same as a caller that never set the knob at all.
    """
    if not isinstance(sel, dict):
        return None, None, None, None
    placement = sel.get("placement")
    if placement not in _SELECT_PLACEMENT_VALUES:
        placement = None
    thinking = sel.get("thinking")
    if not isinstance(thinking, bool):
        thinking = None
    temperature = sel.get("temperature")
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        temperature = None
    else:
        temperature = float(temperature)
    effort = sel.get("effort")
    if effort not in _SELECT_EFFORT_VALUES:
        effort = None
    return placement, thinking, temperature, effort


def run(
    *,
    # tests call this directly with a bare object() sentinel (the actual
    # store use is hidden behind monkeypatched collaborators), diverging
    # from Store.
    store: Any,
    job_ref_id: int,
    parent_ref_id: int,
    params: dict[str, Any],
    log_event: Any = None,
    **_kw: Any,
) -> PlanTickOutcome:
    """Run one planner tick under ``parent_ref_id`` and return the outcome.

    The runner builds the prompts via
    :func:`precis.workers.planner_prompt.build_planner_prompts`, then
    runs the harness selected from the first eligible rung of the router's
    resolved placement chain.
    """
    from precis.workers.planner_prompt import build_planner_prompts

    model = params.get("model")
    if model is None:
        raise KeyError(
            "plan_tick job minted without params['model'] — set meta.llm_tier "
            "or params.model on the todo"
        )
    sel = params.get("select")
    if not isinstance(sel, dict):
        sel = {}
    timeout_s = int(params.get("timeout_s", 1800))
    started = time.monotonic()
    fenced = "envelope" in params
    scout_cfg: Any = None

    if "scout" in params and params.get("envelope") != "scout":
        # A scout config without its envelope is a dropped or mistyped
        # key: left alone the tick would run the scout procedure on the
        # open planner path (prod MCP + Bash). Refuse closed before any
        # prompt is built — validate_submit covers mint; this guards a
        # hand-minted or edited job (td573740 round 3).
        return PlanTickOutcome(
            exit_code=1,
            stdout="",
            stderr=(
                "plan_tick: params.scout requires params.envelope='scout', "
                f"got envelope={params.get('envelope')!r}"
            ),
            duration_s=time.monotonic() - started,
        )

    if fenced:
        # Trusted worker assembly, not the planner prompt: the schedule
        # root's body is the procedure, the folder's filed leads are the
        # only other input, and none of the planner machinery (patent
        # digest, decompose, workspace) applies. A bad scout config or an
        # unresolvable id refuses the tick before any spawn.
        from precis.workers import scout_tick

        try:
            scout_cfg = scout_tick.parse_scout_params(params)
            prompts = scout_tick.build_scout_prompts(
                store, tick_ref_id=parent_ref_id, cfg=scout_cfg
            )
        except scout_tick.ScoutConfigError as exc:
            return PlanTickOutcome(
                exit_code=1,
                stdout="",
                stderr=f"scout: {exc}",
                duration_s=time.monotonic() - started,
            )
    else:
        # Patent tick: refresh the freedom-to-operate claims digest onto this
        # tick's ``meta.working_set`` before the prompt is built, so the planner
        # injects the prior-art claims the tick must design around. Best-effort.
        _refresh_patent_claims_digest(store, parent_ref_id)

        prompts = build_planner_prompts(store, ref_id=parent_ref_id, model=model)
        prompts = _apply_decompose_mode(prompts, params)

    # The FULL assembled prompt INPUT, the twin of the
    # ``meta.transcript`` output capture in ``claude_inproc`` — lets a
    # debugging surface show "what the LLM actually saw last time" on this
    # job ref. ``getattr`` tolerates a bare stand-in prompts object (tests
    # monkeypatch ``build_planner_prompts`` with one that carries no
    # ``blocks``); never-fatal internally, so a capture bug can't sink the
    # tick.
    _capture_context(store, job_ref_id, getattr(prompts, "blocks", ()))

    # A fenced (no-MCP) tick's world is its prompt alone — the parent's
    # workspace machinery is planner context it never sees.
    workspace = None if fenced else _load_parent_workspace(store, parent_ref_id)

    # Open a run-attribution record (kind='agentlog') carrying the full
    # assembled prompt; the in-process tools loop threads its id via the tick
    # ContextVar (:func:`precis.utils.inproc_context.tick_context`) so every
    # draft chunk this tick writes/moves attributes back to this run (a
    # `touched` link). Best-effort: a failure here must never abort the tick.
    from precis import agentlog

    agentlog_id: int | None = None
    try:
        agentlog_id = agentlog.open_log(
            store,
            source="plan_tick",
            title=f"plan_tick #{parent_ref_id} ({model})",
            model=model,
            prompt=f"{prompts.system}\n\n──── USER ────\n\n{prompts.user}",
            parent_ref_id=parent_ref_id,
            job_ref_id=job_ref_id,
        )
    except Exception:
        log.warning("plan_tick: failed to open agentlog", exc_info=True)

    def _finalize(status: str) -> None:
        if agentlog_id is None:
            return
        try:
            agentlog.finalize_log(store, log_id=agentlog_id, status=status)
        except Exception:
            log.warning("plan_tick: failed to finalize agentlog", exc_info=True)

    transport = _tick_transport(model, placement=_select_knobs(sel)[0])
    if fenced and transport is not Transport.CLAUDE_AGENT:
        # A named envelope's facets (--tools allowlist, the write-kind env
        # fence) exist only on the claude_agent wire — routing a fenced
        # tick anywhere else would run it unboxed. Fail closed; the router
        # carries the matching require_transport pin for the same reason.
        outcome = PlanTickOutcome(
            exit_code=1,
            stdout="",
            stderr=(
                f"params.envelope={params.get('envelope')!r} requires the "
                f"claude_agent transport; resolved {transport.value}"
            ),
            duration_s=time.monotonic() - started,
        )
        _finalize(f"exit:{outcome.exit_code}")
        return outcome
    if transport is Transport.CLAUDE_AGENT:
        outcome = _run_claude_tick(
            store=store,
            prompts=prompts,
            model=model,
            sel=sel,
            parent_ref_id=parent_ref_id,
            agentlog_id=agentlog_id,
            workspace=workspace,
            timeout_s=timeout_s,
            started=started,
            job_ref_id=job_ref_id,
            log_event=log_event,
            fenced=fenced,
            domain=params.get("domain"),
        )
        if fenced and outcome.exit_code == 0 and scout_cfg is not None:
            # The agent's only deliverable is its reply: worker code
            # validates the whole object, files what survives, and —
            # rejected or not — closes the tick done (a schema violation
            # writes nothing but the logbook's fixed rejection token —
            # COORDINATOR td573740). A nonzero outcome passes through
            # untouched.
            from precis.utils.claude_agent import stream_final_text

            try:
                lead_rows, note = scout_tick.parse_scout_reply(
                    stream_final_text(outcome.stdout)
                )
            except scout_tick.ScoutReplyError as exc:
                scout_tick.reject_scout_reply(
                    store,
                    tick_ref_id=parent_ref_id,
                    cfg=scout_cfg,
                    reason=exc.reason,
                )
                outcome = replace(
                    outcome, worker_summary=f"scout pass rejected: {exc.reason}"
                )
            else:
                written = scout_tick.apply_scout_reply(
                    store,
                    tick_ref_id=parent_ref_id,
                    cfg=scout_cfg,
                    lead_rows=lead_rows,
                    note=note,
                )
                outcome = replace(
                    outcome, worker_summary=f"scout: {written} leads accepted"
                )
    else:
        outcome = _run_oss_tick(
            store=store,
            prompts=prompts,
            model=model,
            sel=sel,
            parent_ref_id=parent_ref_id,
            agentlog_id=agentlog_id,
            workspace=workspace,
            timeout_s=timeout_s,
            started=started,
            job_ref_id=job_ref_id,
            log_event=log_event,
        )
    _finalize("ok" if outcome.exit_code == 0 else f"exit:{outcome.exit_code}")
    return outcome


def _run_oss_tick(
    *,
    store: Store,
    prompts: Any,
    model: str,
    sel: dict[str, Any],
    parent_ref_id: int,
    agentlog_id: int | None,
    workspace: Any,
    timeout_s: int,
    started: float,
    job_ref_id: int,
    log_event: Any,
) -> PlanTickOutcome:
    """Run one planner tick over the in-process OSS ``tools=`` loop (the
    ``OPENAI_TOOLS`` transport), instead of spawning ``claude -p``.

    Goes *through* ``router.route`` — so the OSS tick gains the same breaker
    gate + route-log the claude tick does — rather than calling the loop
    directly. ``dispatch`` runs the provider synchronously in this thread, so
    the loop still executes inside the ``tick_context`` block below.

    The spawned-claude tick hands its runtime context to the subprocess via env
    back-doors (``PRECIS_CURRENT_TODO`` &c.); the OSS loop drives
    ``runtime.dispatch`` *in this process*, so those env vars would resolve
    against the worker's environment — and clobber under thread concurrency.
    We bind the context in a thread-isolated ContextVar
    (:func:`precis.utils.inproc_context.tick_context`) instead, for the
    synchronous span of the loop; the verb readers consult it first. So
    children default under the right parent, file-kinds route by the workspace,
    draft writes attribute to this run's agentlog, and the draft-bound
    prose-file kind is prohibited for the tick (``disabled_kinds`` — the
    in-process twin of the claude path's ``PRECIS_KINDS_DISABLED``) — with no
    env mutation and no cross-tick bleed.

    Maps the result onto :class:`PlanTickOutcome` (:func:`_oss_exit_from_result`):
    a breaker/slot pause → resumable ``paused``; ``stop`` → clean exit 0;
    ``max_turns`` → a *resumable exhaustion* (exit 1 + ``resume_reason`` so the
    executor bumps the streak and re-mints, matching the claude ``--max-turns``
    path); a transport ``error`` → a real failure.
    """
    from precis.utils.inproc_context import TickContext, tick_context
    from precis.utils.llm.router import LlmRequest, route

    tier = _resolve_oss_tier(model)
    # Tools are advertised iff mcp_config is non-None (router contract); the OSS
    # loop drives the verbs in-process so it never reads the file, but the tick
    # needs precis tools to act. PRECIS_MCP_CONFIG is a claude_inproc executor
    # capability present in the worker environment.
    mcp_config = os.environ.get("PRECIS_MCP_CONFIG", "")
    if not mcp_config:
        log.warning(
            "plan_tick: PRECIS_MCP_CONFIG unset; the OSS tick advertises no "
            "precis tools — the planner can't mint children / write / finish"
        )
    gate = _draft_prose_kind_gate(store, parent_ref_id)
    ctx = TickContext(
        parent_todo=parent_ref_id,
        workspace=workspace.path if workspace is not None else None,
        model=model,
        agentlog_id=agentlog_id,
        source="plan_tick",
        disabled_kinds=(gate,) if gate is not None else (),
    )
    if log_event:
        log_event(
            "plan_tick.spawn",
            {
                "job_ref_id": job_ref_id,
                "parent_ref_id": parent_ref_id,
                "model": model,
                "transport": "openai_tools",
                "system_chars": len(prompts.system),
                "user_chars": len(prompts.user),
            },
        )
    placement, thinking, temperature, effort = _select_knobs(sel)
    try:
        with tick_context(ctx):
            result = route(
                LlmRequest(
                    tier=tier,
                    prompt=prompts.user,
                    tools_needed=True,
                    system_prompt=prompts.system,
                    mcp_config=os.path.abspath(mcp_config) if mcp_config else None,
                    max_turns=_max_turns(),
                    timeout_s=timeout_s,
                    source="plan_tick",
                    ref_id=parent_ref_id,
                    placement=placement,
                    thinking=thinking,
                    temperature=temperature,
                    effort=effort,
                )
            )
    except (RuntimeError, OSError) as exc:
        duration = time.monotonic() - started
        log.warning(
            "plan_tick: OSS tick for parent #%d could not run: %s",
            parent_ref_id,
            exc,
        )
        return PlanTickOutcome(
            exit_code=1,
            stdout="",
            stderr=f"plan_tick OSS tick error: {exc}",
            duration_s=duration,
        )
    duration = time.monotonic() - started
    from precis import agentlog as _agentlog

    _agentlog.stamp_result_meta(store, log_id=agentlog_id, res=result)
    exit_code, resume_reason = _oss_exit_from_result(result)
    return PlanTickOutcome(
        exit_code=exit_code,
        stdout=result.text,
        stderr=result.error or "",
        duration_s=duration,
        resume_reason=resume_reason,
        retry_at=getattr(result, "retry_at", None) if result.paused else None,
    )


def _oss_exit_from_result(result: Any) -> tuple[int, str | None]:
    """Map the OSS-loop router ``LlmResult`` → ``(exit_code, resume_reason)``.

    A breaker / local-slot pause → a resumable ``'paused'`` (retry when the
    window clears / a slot frees, bounded by the executor's per-parent streak
    cap). A transport / build / admission error → a hard failure. Otherwise
    defer to the loop's ``stop_reason`` (:func:`_oss_exit`).
    """
    if result.paused and not result.timed_out:
        return 1, "paused"
    if result.timed_out:
        # A wall-clock timeout is ``paused`` too, but nothing rolls off —
        # re-running the identical call re-burns the same ceiling, so it
        # counts against the streak (quest_tick's pause_kind ruling)
        # instead of parking (gr482938).
        return 1, "timeout"
    if result.error:
        return 1, None
    return _oss_exit(result.stop_reason or "")


def _oss_exit(stop_reason: str) -> tuple[int, str | None]:
    """Map the OSS loop's ``stop_reason`` → ``(exit_code, resume_reason)`` for
    the ``claude_inproc`` executor.

    ``stop`` (model answered) → clean exit 0, no resume. ``max_turns`` (turn
    ceiling) → a resumable exhaustion: exit 1 + ``resume_reason='max_turns'`` so
    the executor bumps the per-parent streak and re-mints a fresh tick (bounded
    by the cap) rather than parking the parent — the same treatment as the
    claude ``--max-turns`` cutoff. ``error`` / anything else → a real failure:
    exit 1, no resume, so it bubbles.
    """
    if stop_reason == "stop":
        return 0, None
    if stop_reason == "max_turns":
        return 1, "max_turns"
    return 1, None


def _run_claude_tick(
    *,
    store: Store,
    prompts: Any,
    model: str,
    sel: dict[str, Any],
    parent_ref_id: int,
    agentlog_id: int | None,
    workspace: Any,
    timeout_s: int,
    started: float,
    job_ref_id: int,
    log_event: Any,
    fenced: bool = False,
    domain: str | None = None,
) -> PlanTickOutcome:
    """Run one planner tick as a ``claude -p`` agent through the router.

    A ``CLAUDE_AGENT`` rung uses Claude Code with MCP tools and OAuth Max.
    Routing through ``router.route`` applies the breaker gate and records
    the route.

    The spawned subprocess can't read the in-process ContextVar the OSS loop
    binds, so the tick's runtime context (parent todo / model / workspace /
    agentlog id / draft kind-gate) is threaded via ``env_overlay`` the subprocess
    (and its MCP server) inherits, and the run happens from a CLAUDE.md-free
    neutral cwd so no ambient project persona is prepended outside
    the assembler.

    ``call_claude_agent`` defaults to ``--permission-mode bypassPermissions`` —
    the fix for the prod incident where the bespoke spawn used ``acceptEdits``
    (auto-approve *edits* only) and every MCP *tool* call was denied, halting the
    tick. The outcome mapping (:func:`_claude_exit`) preserves the resumable-
    exhaustion semantics: ``max_turns`` / ``budget`` / timeout / a breaker pause
    become a resumable signal rather than a hard failure.
    """
    from precis.utils.llm.router import LlmRequest, route

    tier = _TIER_BY_ALIAS.get(model, Tier.FRONTIER)
    mcp_config = ""
    env_overlay: dict[str, str] | None = None
    system_prompt = prompts.system
    if fenced:
        # A fenced tick runs with NO MCP server at all — the envelope's
        # no-MCP argv is pinned downstream in
        # ``claude_agent._resolve_agent_args`` — so there is no spawned
        # ``precis serve`` to read the env back-doors, no PRECIS_MCP_CONFIG
        # to warn about, and the fixed scout persona replaces the
        # planner's.
        from precis.workers import scout_tick

        system_prompt = scout_tick.SCOUT_SYSTEM
    else:
        mcp_config = os.environ.get("PRECIS_MCP_CONFIG", "")
        if not mcp_config:
            log.warning(
                "plan_tick: PRECIS_MCP_CONFIG unset; the claude tick can't call back "
                "via MCP — children/yield/done won't land"
            )
        env_overlay = _tick_env_overlay(
            store=store,
            parent_ref_id=parent_ref_id,
            model=model,
            agentlog_id=agentlog_id,
            workspace=workspace,
            domain=domain,
        )
    # Turn-taking persona threads — run from a neutral cwd so `claude -p` discovers no project
    # CLAUDE.md, and surface any ambient one (user file or up the cwd tree) that
    # would still be prepended outside the assembler and bust the cache prefix.
    cwd = _neutral_cwd()
    ambient = _ambient_claude_md_paths(cwd)
    if ambient:
        log.warning(
            "plan_tick: ambient CLAUDE.md would contaminate the persona floor "
            "outside the assembler — remove it on agent hosts: %s",
            ambient,
        )
    if log_event:
        log_event(
            "plan_tick.spawn",
            {
                "job_ref_id": job_ref_id,
                "parent_ref_id": parent_ref_id,
                "model": model,
                "transport": "claude_agent",
                "system_chars": len(prompts.system),
                "user_chars": len(prompts.user),
                "cwd": cwd,
                "ambient_claude_md": ambient,
            },
        )
    placement, thinking, temperature, effort = _select_knobs(sel)
    result = route(
        LlmRequest(
            tier=tier,
            prompt=prompts.user,
            tools_needed=True,
            system_prompt=system_prompt,
            # Absolute so the neutral cwd can't strand a relative path.
            mcp_config=os.path.abspath(mcp_config) if mcp_config else None,
            max_turns=_max_turns(),
            max_usd=_max_budget_usd(),
            timeout_s=timeout_s,
            # Full message stream (every turn + tool call/result) so the executor
            # can store a debuggable transcript and parse the terminal reason.
            # ``--verbose`` is required alongside ``stream-json`` in ``-p`` mode.
            output_format="stream-json",
            extra_args=("--verbose",),
            env_overlay=env_overlay,
            cwd=cwd,
            source="plan_tick",
            ref_id=parent_ref_id,
            placement=placement,
            thinking=thinking,
            temperature=temperature,
            effort=effort,
            # A fenced tick (params.envelope declared) may only ever run on
            # this transport — fail over to nothing.
            require_transport=Transport.CLAUDE_AGENT if fenced else None,
        )
    )
    duration = time.monotonic() - started
    from precis import agentlog as _agentlog

    _agentlog.stamp_result_meta(store, log_id=agentlog_id, res=result)
    exit_code, resume_reason = _claude_exit(result, fenced=fenced)
    if result.paused:
        retry_at = getattr(result, "retry_at", None)
    elif getattr(result, "mcp_not_ready", False):
        # The gate names no retry instant — park on the short infra
        # horizon, not PAUSE_BACKOFF's 2h (gr657599).
        retry_at = datetime.now(UTC) + _MCP_GATE_RETRY_DELAY
    else:
        retry_at = None
    return PlanTickOutcome(
        exit_code=exit_code,
        # The full stream-json stdout (``raw_text``) for the executor's transcript
        # + resume parse; a genuine error carries only the partial ``text``.
        stdout=result.raw_text or result.text or "",
        stderr=result.error or "",
        duration_s=duration,
        resume_reason=resume_reason,
        retry_at=retry_at,
    )


#: Tool-name prefix every precis verb shares once the MCP server registers.
_PRECIS_TOOL_PREFIX = "mcp__precis__"


def _precis_tools_used(result: Any) -> bool:
    """Did this tick actually invoke a precis verb?

    **Transport-neutral**, because the two agentic wires report tool use
    differently and only one of them speaks stream-json:

    * ``claude_agent`` — parse ``raw_text`` properly
      (``count_successful_tool_results``) rather than grepping the blob: only
      a ``tool_use`` block inside an ``assistant`` event whose id comes back
      in a non-error ``tool_result`` counts, narrowed to the
      ``mcp__precis__`` prefix so the tick's ``Bash``/``Read`` calls don't
      pass for precis work. Counting *invocations* isn't enough: when the
      MCP server registers but every verb errors (the 2026-08-15 broken
      container-DSN outage), invocation-counting marked 18 no-op ticks
      succeeded and the loop re-minted them forever. A substring search
      would be worse still — it also matches the init event's
      available-tools list and the agent's own prose.
    * ``openai_tools`` — the in-process loop drives the precis verbs
      directly, so there is no stream-json and no ``mcp__`` prefix to find
      (``raw_text`` is ``None`` for every non-agent transport). Its
      ``tool_calls`` is the loop's own definitive count, and the only tools
      it registers *are* the precis verbs, so the count is the answer.

    Reading only the first signal fails every ``openai_tools`` tick however
    well it ran — and a falsely-failed tick climbs the resume streak until it
    bubbles a ``child-failed:`` that parks the user's todo for good.
    """
    raw_text = getattr(result, "raw_text", None)
    if raw_text:
        from precis.utils.claude_agent import count_successful_tool_results

        return (
            count_successful_tool_results(raw_text, name_prefix=_PRECIS_TOOL_PREFIX) > 0
        )
    calls = getattr(result, "tool_calls", None)
    return calls is not None and calls > 0


def _claude_exit(result: Any, *, fenced: bool = False) -> tuple[int, str | None]:
    """Map a router ``LlmResult`` from the claude tick → ``(exit_code, resume_reason)``.

    A breaker / quota-window pause → a resumable ``'paused'`` (retry when the
    window clears, bounded by the executor's per-parent streak cap). A
    pre-flight MCP-gate refusal (``mcp_not_ready`` — the pass never started)
    → ``'mcp-not-ready'``, another wait-for-window: the executor parks the
    SAME job at the gate horizon instead of bubbling a hard failure that
    would park the parent for hours (gr657599). A transport
    timeout → resumable ``'timeout'``. A recovered exhaustion (``max_turns`` / a
    ``budget``-class reason, surfaced on ``terminal_reason`` because
    ``call_claude_agent`` swallows the recoverable non-zero exit) → the matching
    resumable signal. A clean run (or a ``completed`` terminal reason on a
    process-teardown exit) → clean exit 0. Any other error → a hard failure.

    **Zero precis tool calls is a failure, however cleanly the transport
    exited.** When the precis MCP server doesn't register, the agent burns a
    full opus run reasoning from the prompt alone, writes its findings into a
    response blob nobody reads, and exits ``completed`` — so the tick looked
    successful, changed nothing, and was re-minted on the next sweep to do it
    all again. A tick that called no precis verb cannot have recorded state or
    filed work by construction, so treating it as success is never right.
    Resumable (the MCP usually comes back), bounded by the same streak cap, and
    bubbles a real ``child-failed:`` when it doesn't.

    ``fenced`` skips the zero-calls check: a fenced (no-MCP) tick CANNOT call
    a precis verb by construction — its output is the final text the caller
    parses — so the check would fail every fenced tick.
    """
    if result.paused and not result.timed_out:
        return 1, "paused"
    if getattr(result, "mcp_not_ready", False):
        # The subprocess readiness gate refused before a single model turn
        # ran — an env window, not task failure. Check it before the
        # generic error arm so the gate's own error text doesn't read as a
        # hard failure (gr657599).
        return 1, "mcp-not-ready"
    if result.error is not None:
        if result.timed_out or "timed out" in result.error.lower():
            return 1, "timeout"
        return 1, None
    tr = result.terminal_reason
    if tr == "max_turns":
        return 1, "max_turns"
    if tr is not None and "budget" in tr:
        return 1, "budget"
    if tr is None or tr == "completed":
        if not fenced and not _precis_tools_used(result):
            return 1, "no-precis-tools"
        return 0, None
    return 1, None


def _tick_env_overlay(
    *,
    # tests call this directly with a bare object() sentinel
    store: Any,
    parent_ref_id: int,
    model: str,
    agentlog_id: int | None,
    workspace: Any,
    domain: str | None = None,
) -> dict[str, str]:
    """The env back-doors the spawned MCP server reads to bind this tick's
    runtime context — the claude path's equivalent of the OSS loop's ContextVar:

    * ``PRECIS_CURRENT_TODO`` — the parent todo, so ``put(kind='todo', ...)``
      auto-parents children under it (``utils/workspace.current_todo_from_env``).
    * ``PRECIS_CURRENT_MODEL`` — the tier the tick runs on, for the LLM's own
      degrade / escalate decisions.
    * ``PRECIS_WORKSPACE`` — the parent's workspace path, so file-kinds route by
      the layout convention.
    * the agentlog id (``agentlog.ENV_VAR``) — so draft chunks this tick writes /
      moves attribute back to the run (a ``touched`` link).
    * ``PRECIS_KINDS_DISABLED`` — the draft-bound prose-file kind-gate.
    * ``PRECIS_PYTHON_ROOTS`` — ``main:<PRECIS_FIX_REPO_DIR>`` when the worker
      has a repo checkout and the operator set no roots, so the python kind
      loads and a ``memory-review`` todo can be checked against the code
      (gr477865). Read-only index; no shell is granted.
    * ``PRECIS_DOMAIN`` — the declared surface domain (``params.domain``,
      gr572725), which ``runtime.scope.current_domain`` resolves in the
      spawned server. Absent when the job declares none — no key, so the
      server's own default (``'all'``) applies.
    """
    from precis import agentlog

    overlay: dict[str, str] = {
        "PRECIS_CURRENT_TODO": str(parent_ref_id),
        "PRECIS_CURRENT_MODEL": model,
    }
    if workspace is not None:
        overlay["PRECIS_WORKSPACE"] = workspace.path
    if agentlog_id is not None:
        overlay[agentlog.ENV_VAR] = str(agentlog_id)
    if domain is not None:
        overlay[DOMAIN_ENV] = domain
    _python_roots_from_fix_repo(overlay)
    _disable_prose_file_kind(store, parent_ref_id, overlay)
    return overlay


def _python_roots_from_fix_repo(overlay: dict[str, str]) -> None:
    """Point the tick's python kind at the worker's repo checkout.

    The worker that runs plan_tick already holds a checkout for fix_gripe
    (``PRECIS_FIX_REPO_DIR``) but never exported it as ``PRECIS_PYTHON_ROOTS``,
    so the python kind was deferred in the tick's MCP server and repo-dev
    ``memory-review`` todos could not be verified (gr477865). An operator-set
    ``PRECIS_PYTHON_ROOTS`` wins; an unset/missing dir is a no-op.

    The checkout is a factory builder repo — its HEAD moves between slice
    branches — so the ``main`` alias is also pinned to ``origin/main``:
    reads fetch, then answer the materialized main tree, not whatever
    branch happens to be checked out (gr762343).
    """
    from precis.config import load_config

    if (load_config().python_roots or "").strip():
        return
    repo = os.environ.get("PRECIS_FIX_REPO_DIR", "").strip()
    if repo and os.path.isdir(repo):
        overlay["PRECIS_PYTHON_ROOTS"] = f"main:{repo}"
        overlay["PRECIS_PYTHON_PIN_ROOTS"] = "main"


def _draft_prose_kind_gate(store: Store, parent_ref_id: int) -> tuple[str, str] | None:
    """The ``(kind, hint)`` prose-file kind to prohibit for this tick, or ``None``.

    When a draft is bound to the tick, the colliding file kind — the one whose
    files duplicate the draft body: ``tex`` for a tex-format draft, ``markdown``
    for a md-format one — is prohibited so the agent can't write the section to a
    freestanding ``kind='tex'``/``'markdown'`` file the draft never renders (the
    canonical store is the draft's chunks; the file is export-only). The ``hint``
    tells the agent what to do instead and surfaces verbatim in the ``Unsupported``
    error the gated verb raises.

    Shared by both transports: the claude path folds it into the
    ``PRECIS_KINDS_DISABLED`` env overlay (:func:`_disable_prose_file_kind`);
    the OSS path folds it into the tick ContextVar's ``disabled_kinds``. Best-
    effort: any lookup failure returns ``None`` — the ``## Draft`` prompt block
    still steers the agent, the gate is just the belt to its suspenders.
    """
    from precis.workers.planner_prompt import bound_draft

    try:
        resolved = bound_draft(store, parent_ref_id)
    except Exception:
        log.warning("plan_tick: bound_draft lookup failed", exc_info=True)
        return None
    if resolved is None:
        return None
    ident, _title, fmt = resolved
    kind = "markdown" if fmt.lower() in ("md", "markdown") else "tex"
    hint = (
        f"this project's deliverable is draft '{ident}' — write prose with "
        f'create {{"path": "draft/put"}} or create {{"path": "draft/edit", "id": "dc<id>"}} as the \'## Draft\' block '
        f"in your prompt describes; the {kind} file kind is export-only output "
        f"here"
    )
    return kind, hint


def _disable_prose_file_kind(
    # tests call this directly with a bare object() sentinel
    store: Any,
    parent_ref_id: int,
    overlay: dict[str, str],
) -> None:
    """Fold the draft prose-file kind-gate into the claude subprocess's
    ``PRECIS_KINDS_DISABLED`` env overlay (the claude-path side of
    :func:`_draft_prose_kind_gate`).

    Merges with any operator-set ``PRECIS_KINDS_DISABLED`` in the worker env
    (the gate reads a comma list); the hint carries no comma. No-op when no
    draft is bound.
    """
    from precis.config import load_config

    gate = _draft_prose_kind_gate(store, parent_ref_id)
    if gate is None:
        return
    kind, hint = gate
    # Tier-1 config var → read through load_config(), not os.environ
    # (docs/conventions/env-vars.md); PRECIS_KINDS_DISABLED backs
    # PrecisConfig.kinds_disabled. The overlay we build here is still an env
    # entry the *subprocess* MCP server parses at construction.
    existing = (load_config().kinds_disabled or "").strip()
    entry = f"{kind}:{hint}"
    overlay["PRECIS_KINDS_DISABLED"] = f"{existing},{entry}" if existing else entry


#: Process-wide neutral cwd for the claude tick. Lazily created,
#: reused across ticks (an empty dir needs no per-tick churn).
_NEUTRAL_CWD: str | None = None


def _neutral_cwd() -> str:
    """A stable, empty working directory the claude tick runs in so ``claude
    -p``'s *project* ``CLAUDE.md`` auto-discovery finds nothing.

    The turn-taker must own the entire system prompt: a tick's rendered system
    prompt has to equal the assembler's bytes. Running from the daemon's cwd lets
    ``claude`` discover a project ``CLAUDE.md`` up the tree and prepend it
    *outside* the assembler — a competing uncontrolled persona that also silently
    busts the cache prefix. A fresh temp dir (ancestors ``/tmp`` → ``/``, none
    carrying a ``CLAUDE.md``) removes that discovery surface without ``--bare``
    (which would force API-key auth and break OAuth). The *user* file
    ``~/.claude/CLAUDE.md`` is discovered regardless of cwd —
    :func:`_ambient_claude_md_paths` guards that."""
    global _NEUTRAL_CWD
    if _NEUTRAL_CWD is not None and os.path.isdir(_NEUTRAL_CWD):
        return _NEUTRAL_CWD
    _NEUTRAL_CWD = tempfile.mkdtemp(prefix="precis-plan-tick-cwd-")
    return _NEUTRAL_CWD


def _ambient_claude_md_paths(cwd: str) -> list[str]:
    """Every ``CLAUDE.md`` ``claude -p`` could auto-discover for a run in ``cwd``
    and prepend outside the assembler: the user file
    ``~/.claude/CLAUDE.md`` plus any project ``CLAUDE.md`` from ``cwd`` up to the
    filesystem root. An empty list means a clean persona environment — the
    rendered system prompt is exactly the assembler's bytes."""
    found: list[str] = []
    try:
        home_md = Path.home() / ".claude" / "CLAUDE.md"
        if home_md.is_file():
            found.append(str(home_md))
        base = Path(cwd).resolve()
        for d in (base, *base.parents):
            md = d / "CLAUDE.md"
            if md.is_file():
                found.append(str(md))
    except OSError:  # a stat failure must not abort the tick
        log.warning("plan_tick: CLAUDE.md ambient-scan failed", exc_info=True)
    return found


def _refresh_patent_claims_digest(
    store: Any,  # tests call this directly with a narrow local stub / object()
    parent_ref_id: int,
) -> None:
    """For a **patent** tick with a bound draft, stamp the freedom-to-operate
    claims digest onto the tick's ``meta.working_set`` so the planner injects
    the prior-art claims (`me690333`). Discovers
    the draft's linked prior-art patents and writes one eye per claim chunk.
    Best-effort — a digest failure must never sink a tick."""
    try:
        ws = _load_parent_workspace(store, parent_ref_id)
        if ws is None or ws.doc_type != "patent":
            return
        from precis.workers.planner_prompt import bound_draft

        resolved = bound_draft(store, parent_ref_id)
        if not resolved:
            return
        draft = store.get_ref(kind="draft", id=resolved[0])
        if draft is None:
            return
        from precis.workers.patent_digest import refresh_claims_digest

        refresh_claims_digest(store, parent_ref_id, draft.id)
    except Exception:  # pragma: no cover — enhancement, never fatal
        log.warning("plan_tick: patent claims-digest refresh failed", exc_info=True)


def _load_parent_workspace(store: Store, parent_ref_id: int):
    """Read meta.workspace from the parent todo, parse it.

    Returns a :class:`Workspace` or None when the todo carries no
    workspace block. Validation is lenient: malformed dicts log a
    warning and return None rather than raising. Cascade resilience.
    """
    from precis.utils.workspace import Workspace

    with store.pool.connection() as conn:
        row = todocore_read.fields(
            conn,
            "todo",
            parent_ref_id,
            lambda r: (todocore_read.meta(r),),
            lambda: todorows_data.metadata(conn, ref_id=parent_ref_id),
        )
    if row is None:
        return None
    return Workspace.from_meta(row[0])


def _tick_transport(model: str, placement: str | None = None) -> Transport:
    """Which harness runs this tick: the Claude Code agent, or the OSS tools loop.

    The harness follows rung 0 of the resolved placement chain, the
    same ladder ``route()`` walks for ``source='plan_tick'``: the op row's own
    ``chain`` when ``llm.op.plan_tick`` carries one
    (:func:`~precis.utils.llm.operations.resolve_op_chain`), else the effective
    tier's chain (:func:`resolve_chain`, on the operations-registry tier — the
    same tier ``dispatch()`` applies). Resolving only the tier chain left this
    branch blind to the op row's local rung, so a ``placement='local'`` tick —
    or any tick while the op chain leads on local — could be handed to
    :func:`_run_claude_tick`, the "claude subprocess with an OSS model id"
    mismatch (al514787). The request's ``placement`` pin then filters the
    ladder exactly as ``route()`` does
    (:func:`~precis.utils.llm.router._apply_placement`), so the first eligible rung's
    transport determines the harness.

    A ``placement`` filter that empties the ladder is the refusal ``route()``
    reports downstream ("has no local rung") before dispatching anything — the
    harness pick is moot on a refused tick, so rung 0 of the *unfiltered*
    ladder answers.

    Deriving the branch from the same chain ``dispatch()`` walks is what keeps
    the two in agreement. Choosing the harness from ``select_transport`` while
    ``dispatch()`` resolved the chain could land ``_run_claude_tick`` on a tier
    whose rung 0 is ``openai_tools`` — a claude subprocess handed an OSS model
    id, the ``dream`` ``api_error`` class.

    With no ``llm.op.plan_tick`` ``chain`` and no ``llm.chain.<tier>``
    override configured, :func:`resolve_chain` derives its primary rung
    from the resolved model through :func:`select_transport`.
    """
    from precis.utils.llm import operations

    tier = _TIER_BY_ALIAS.get(model, Tier.FRONTIER)
    op = operations.resolve_op("plan_tick")
    if op is not None:
        tier = op[0]
    ladder = operations.resolve_op_chain(
        "plan_tick", tools_needed=True
    ) or resolve_chain(tier, tools_needed=True, model=op[1] if op else None)
    placed = _apply_placement(ladder, placement) or ladder
    if not placed:  # pragma: no cover — resolve_chain never returns empty
        return select_transport(tier, tools_needed=True, model=op[1] if op else None)
    return placed[0].transport


def _resolve_oss_tier(model: str) -> Tier:
    """Pick the capability tier the in-process tools loop runs on.

    A planner alias picks a tier whose resolved model can carry OSS tools.
    Claude models fall back to the BIG chain for the in-process harness.
    """
    tag_tier = _TIER_BY_ALIAS.get(model, Tier.FRONTIER)
    transport = select_transport(tag_tier, tools_needed=True)
    return tag_tier if transport is Transport.OPENAI_TOOLS else Tier.BIG


def _max_turns() -> int:
    """The planner subprocess's ``--max-turns`` ceiling.

    Reads ``PRECIS_PLAN_TICK_MAX_TURNS`` (an int) or falls back to
    :data:`_DEFAULT_MAX_TURNS`. A malformed value logs and falls back rather
    than crashing the tick.
    """
    raw = os.environ.get("PRECIS_PLAN_TICK_MAX_TURNS")
    if not raw:
        return _DEFAULT_MAX_TURNS
    try:
        return int(raw)
    except ValueError:
        log.warning(
            "plan_tick: PRECIS_PLAN_TICK_MAX_TURNS=%r is not an int; using %d",
            raw,
            _DEFAULT_MAX_TURNS,
        )
        return _DEFAULT_MAX_TURNS


def _max_budget_usd() -> float:
    """The claude tick's ``--max-budget-usd`` cap.

    Reads ``PRECIS_PLAN_TICK_MAX_USD`` (a float) or falls back to
    :data:`_DEFAULT_MAX_USD`. A malformed value logs and falls back rather than
    crashing the tick.
    """
    raw = os.environ.get("PRECIS_PLAN_TICK_MAX_USD")
    if not raw:
        return _DEFAULT_MAX_USD
    try:
        return float(raw)
    except ValueError:
        log.warning(
            "plan_tick: PRECIS_PLAN_TICK_MAX_USD=%r is not a float; using $%.2f",
            raw,
            _DEFAULT_MAX_USD,
        )
        return _DEFAULT_MAX_USD
