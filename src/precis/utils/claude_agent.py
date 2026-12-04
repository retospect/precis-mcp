"""Project-wide wrapper around ``claude -p`` for **agentic** worker calls.

Peer to :mod:`precis.utils.claude_p`. Where ``claude_p`` is the one-shot
JSON-out shape (no tools, no system prompt, parse the last JSON block from
stdout), ``claude_agent`` is the multi-turn shape used by the dream pass and
the structural/deep reviewers (MCP tools enabled, optional system prompt,
side effects on the precis DB are the output — the final stdout text is
logged for audit but isn't the "result").

The wrapper adds: cost cap, wall-clock timeout, optional structured
:func:`log_event` write to ``ref_events`` for per-host attribution,
stub-friendly ``PRECIS_CLAUDE_BIN`` override (so tests don't need a real
claude binary).

Auth: by default inherits the calling user's auth (OAuth via ``~/.claude``,
container-baked API key, whatever). Pass ``bare=True`` to add ``--bare`` so
claude reads ``ANTHROPIC_API_KEY`` only — used by the ``fix_gripe`` job
executor where OAuth state isn't reachable.

Knobs (all overridable per call, project defaults via env):

* ``PRECIS_CLAUDE_BIN``       — claude binary path (default ``claude``).
* ``PRECIS_CLAUDE_AGENT_MODEL`` — default model (falls back to the router's
  ``Tier.FRONTIER`` = ``claude-opus-5-5``).
* ``PRECIS_CLAUDE_AGENT_MAX_USD`` — per-call cost cap (default ``2.00``).
* ``PRECIS_CLAUDE_AGENT_TIMEOUT_S`` — wall-clock timeout (default ``600``).
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from precis.utils._claude_subprocess import (
    MAX_ARGV_ITEM_BYTES,
    ClaudeProcessError,
    extract_cost_usd,
    resolve_binary,
    run_claude,
    run_claude_async,
    run_claude_gated,
    to_str,
)
from precis.utils.claude_oauth import (
    ensure_oauth_token,
    logged_out_banner_present,
    prefer_oauth_over_api_key,
)
from precis.utils.friction_reflect import append_friction_footer

if TYPE_CHECKING:
    from precis.store import Store
    from precis.workers.executors.agent_container import Mount

log = logging.getLogger(__name__)

# Back-compat aliases: tests import these private names from this module.
_to_str = to_str
_extract_cost_usd = extract_cost_usd


# Default model: the router's FRONTIER tier (opus-4.8). This is the
# agentic/reasoning shape — reviewers, dream, follow-up "ask & think" —
# so it consolidates on the strong model rather than sonnet (the reasoning
# tier is where the stronger model earns its keep,
# and 4-7/4-8 are the same price). A caller can still pin a model via the
# ``model=`` arg or ``PRECIS_CLAUDE_AGENT_MODEL``. Resolved lazily inside
# :func:`call_claude_agent` because ``router`` imports this module.
def _default_agent_model() -> str:
    from precis.utils.llm.router import Tier, resolve_model

    return resolve_model(Tier.FRONTIER)


# Default budget per call. Agentic passes spend more than one-shot
# JSON judges (the chase worker's claude_p default is $0.10); $2 is
# enough for a ~20-turn sonnet session + tools, narrow enough that
# a runaway loop is bounded.
_DEFAULT_MAX_USD = 2.00

# Default wall-clock timeout. 10 minutes covers a full dream pass
# (~30-60s) plus headroom for sonnet response variance. Reviewers
# with deeper analysis can bump this per call.
_DEFAULT_TIMEOUT_S = 600

# The inline MCP config a ``builtin_tools`` envelope launches with (td573740):
# an empty server map, so ambient user-scope MCP servers on the worker host
# never load. ``_resolve_agent_args`` writes it into the argv and the
# exec-boundary check ``_assert_fenced_argv`` re-verifies it — anything else
# in that slot means something re-opened the box.
_NO_MCP_CONFIG_JSON = '{"mcpServers":{}}'


class ClaudeAgentError(ClaudeProcessError):
    """Raised when ``claude -p`` fails (exit code, timeout, binary missing).

    Carries the stdout / stderr / returncode (from
    :class:`ClaudeProcessError`) so callers can surface diagnostics in
    their digest memory / log without re-running.
    """


class InertDenyListError(RuntimeError):
    """Raised by :func:`call_claude_agent` (via :func:`_resolve_agent_args`)
    when the active ``PRECIS_MCP_PROFILE`` would make a requested precis
    deny silently inert.

    A deny of a tool the profile does not serve matches nothing, and the
    agent keeps the capability, so a deny list that looks load-bearing but
    is not must be refused rather than run. Each profile serves a different
    set of ``mcp__precis__*`` tools (see :func:`_check_deny_list_profile_safety`):

    * ``typed``: ``get search put edit delete tag link``;
    * ``dispatch``: ``get search create destroy``;
    * ``command``: the single ``precis`` tool, so a deny naming a per-verb
      tool matches nothing and the agent can still call the denied verb
      through ``precis("delete(kind='paper', id=…)")`` with no gate.

    This is the stopgap from the closed agent-deny-lists spec (option 2; the
    durable fix is ``runtime/dispatch.py::_refuse_envelope_denied_verb``).
    Denies of built-in tools (``WebFetch``/``WebSearch``/etc.) are
    unaffected — those are registered identically under every profile.
    """


class EnvelopeMcpError(ValueError):
    """Raised by :func:`_resolve_agent_args` when a caller passes
    ``mcp_config`` for a run boxed in a named envelope whose
    ``builtin_tools`` allowlist means *no MCP server at all* (td573740 —
    the ``scout`` envelope runs ``claude -p`` with an inline empty server
    map ``--mcp-config {"mcpServers":{}} --strict-mcp-config``). Refusing
    fails the job (``_run_plan_tick`` fails on an exception), never
    silently runs the agent with a server the envelope forbids."""


class ContainerRequiredError(RuntimeError):
    """Raised by :func:`call_claude_agent` when ``require_container=True`` but
    the container path is unavailable — disabled, probe-failed, or an infra
    failure that would otherwise fall back in-process.

    A fail-closed chokepoint for a caller (e.g. fix_gripe's full-privilege,
    verbatim-gripe-text agent) that must never run unsandboxed without an
    operator ack: refuse rather than silently falling back, at any point the
    container turns out unavailable (pre-flight or mid-run), not just a
    pre-flight check a caller might race past.
    """


@dataclass(frozen=True, slots=True)
class AgentResult:
    """Outcome of one :func:`call_claude_agent` invocation.

    ``final_text`` is the raw stdout from claude — useful for audit
    logs even when the "real" output is the side effects produced
    via MCP tools. ``cost_usd`` is best-effort (parsed from stderr).
    ``duration_s`` is the wall-clock duration of the subprocess
    call. ``turns_used`` is best-effort from the tool's stderr
    accounting; ``None`` when it can't be parsed. ``tool_calls`` is the
    count of ``tool_use`` blocks in the stream-json stream — positive
    evidence the pass *did something*; ``None`` on the text/stderr path
    (unknown, never confused with a real zero) so the review seam's
    empty-result assertion can't false-fire on a transport that doesn't
    report tool calls.
    """

    final_text: str
    cost_usd: float | None
    duration_s: float
    turns_used: int | None
    tool_calls: int | None = None
    #: The complete raw stdout stream (every stream-json event: turns + tool
    #: call/result), preserved verbatim for a caller (the planner tick) that
    #: stores a debuggable transcript or parses the terminal reason itself.
    #: ``final_text`` is the *lifted* answer; this is the whole stream. Empty
    #: on the text/stub path where there is no stream to keep.
    raw_stdout: str = ""
    #: How the run terminated *abnormally* (``stream_terminal_reason``):
    #: ``'max_turns'`` / a ``'budget'``-class reason / another ``error_*``
    #: subtype — ``None`` on a clean run. Lets a caller (plan_tick) map a
    #: recovered exhaustion onto a resumable outcome without re-parsing the
    #: stream, since the wrapper swallows a recoverable non-zero exit.
    terminal_reason: str | None = None
    #: Token telemetry from the stream-json trailing ``result`` event's
    #: ``usage`` dict. That event's ``usage`` is already a **cumulative
    #: total across every turn** of the run (same "only the final event
    #: carries the totals" shape ``_last_result_event`` documents for
    #: ``total_cost_usd``/``num_turns``) — read from the ONE trailing event,
    #: never summed across every ``assistant`` event (double-counting).
    #: ``None`` together, on the same text/stub path that leaves
    #: ``tool_calls`` ``None`` — never a false zero.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None


def call_claude_agent(
    prompt: str,
    *,
    model: str | None = None,
    system_prompt: str | Path | None = None,
    mcp_config: str | Path | None = None,
    max_turns: int = 20,
    timeout_s: float | None = None,
    max_usd: float | None = None,
    permission_mode: str = "bypassPermissions",
    output_format: str = "text",
    bare: bool = False,
    disallowed_tools: tuple[str, ...] = (),
    envelope: Any | None = None,
    extra_args: tuple[str, ...] = (),
    settings_extra: Mapping[str, Any] | None = None,
    log_event: tuple[Store, int, str] | None = None,
    env_overlay: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    env_base: Mapping[str, str] | None = None,
    require_container: bool = False,
    allow_container: bool = True,
    mounts: tuple[Mount, ...] = (),
    workdir: str | None = None,
    require_mcp: tuple[str, ...] = (),
) -> AgentResult:
    """Run an agentic ``claude -p`` session and return the audit result.

    Args:
        prompt: Directive prompt. Unlike :func:`claude_p.call_claude_p`, no
            JSON-shape hint needed — output is captured raw and the actual
            "result" is whatever tool calls it made.
        model: Override the default model (env ``PRECIS_CLAUDE_AGENT_MODEL``
            or the router's FRONTIER tier).
        system_prompt: Inject via ``--append-system-prompt``: a literal
            string or a :class:`Path` (read at call time).
        mcp_config: Path to an MCP config JSON enabling tools. ``None``
            skips MCP entirely.
        max_turns: Hard cap on agent turns.
        timeout_s: Wall-clock timeout (env ``PRECIS_CLAUDE_AGENT_TIMEOUT_S``
            or 600).
        max_usd: Per-call cost cap (env ``PRECIS_CLAUDE_AGENT_MAX_USD`` or
            2.00).
        permission_mode: ``--permission-mode`` flag. Default
            ``bypassPermissions`` — worker passes have no TTY.
        output_format: ``--output-format``. Default ``text``; ``json`` for
            JSON-shaped audit output.
        bare: Add ``--bare`` to force API-key auth (no OAuth/keychain/
            CLAUDE.md auto-discovery) — used where OAuth isn't reachable.
        disallowed_tools: Tuple passed to ``--disallowed-tools``.
        envelope: Optional per-todo permission box
            (:class:`precis.workers.envelope.Envelope`). Its tier-1 deny list
            merges into ``disallowed_tools``; its DB role exports as
            ``PRECIS_MCP_DB_ROLE`` for the spawned MCP server. ``None`` falls
            back to the executor-scoped active envelope
            (:func:`~precis.workers.envelope.active_envelope`).
        extra_args: Pass-through for niche flags. Use sparingly.
        settings_extra: Extra top-level keys merged into the ``--settings``
            JSON (e.g. ``autoMemoryEnabled``); ``permissions.deny`` is owned
            by ``disallowed_tools`` and wins on conflict.
        log_event: Optional ``(store, ref_id, source)`` triple. On success,
            writes a ``ref_events`` row on ``ref_id`` (event ``agent:done``,
            payload carrying cost/model/duration_s).
        env_overlay: Extra env vars overlaid onto the subprocess env, after
            the OAuth bootstrap. The spawned MCP server inherits them — used
            to thread runtime context a subprocess can't receive as an
            in-process ContextVar (``PRECIS_CURRENT_TODO``/``_MODEL``/
            ``PRECIS_WORKSPACE``/the agentlog id/``PRECIS_KINDS_DISABLED``).
            In-process the whole overlay reaches the subprocess; the
            container path forwards only the run-context allowlist
            (``agent_container.RUN_CONTEXT_ENV_KEYS``) as ``--env`` — never
            secrets, never the envelope-pinned keys.
        cwd: Working directory for the subprocess (threaded to
            :func:`run_claude`) — a CLAUDE.md-free neutral cwd avoids
            discovering an ambient project persona. ``None`` inherits the
            caller's cwd.
        env_base: When given, :func:`_prepare_agent_env` builds the
            subprocess env from a COPY of ``env_base`` instead of
            ``os.environ`` — for a DB-isolated/restricted-env caller
            supplying its own stripped env. The OAuth bootstrap is skipped
            in this mode (the caller supplies its own auth, typically
            ``bare=True`` + a baked ``ANTHROPIC_API_KEY``); ``env_overlay``
            still applies on top. ``None`` builds from ``os.environ``.
        require_container: When ``True``, the container path is REQUIRED —
            if unavailable (disabled, capability probe fails, or a
            containerized run dies at the infra level) raises
            :class:`ContainerRequiredError` instead of silently falling
            back in-process. Default ``False`` (container-preferred,
            in-proc fallback always allowed).
        mounts: Bind mounts
            (:class:`~precis.workers.executors.agent_container.Mount`)
            threaded to the container path only; ignored in-process.
        workdir: Container ``-w`` working directory, threaded the same way
            as ``mounts``; ignored in-process (``cwd`` covers that path).
            ``None`` leaves the image's default workdir.
        require_mcp: MCP server names that must report ``connected`` before the
            prompt is sent (gr463517). Non-empty AND ``mcp_config`` set ⇒ the
            run is *gated*: launched with ``--input-format stream-json`` and no
            positional prompt, then :func:`~precis.utils._claude_subprocess.
            run_claude_gated` polls the Agent SDK's ``mcp_status`` control
            request (SDK ``mcpServerStatus()``) and only delivers the prompt
            once every named server is ``connected``. Otherwise NO model turn
            runs ($0) and a :class:`ClaudeAgentError` with
            ``mcp_not_ready=True`` is raised. Why: the container image's CLI
            (2.1.143) caps the first-turn MCP wait at 2 s, and even newer CLIs
            start the pass with a ``failed`` server, so a pass could answer
            tool-less and look like a success. ``output_format`` must be
            ``stream-json`` (``ValueError`` otherwise). Empty (default) ⇒
            byte-identical to the ungated path.

    Returns:
        :class:`AgentResult` with the raw stdout + telemetry.

    Raises:
        ClaudeAgentError: subprocess exited non-zero, timed out, or the
            binary was missing; with ``require_mcp``, also a required server
            was not ready (``exc.mcp_not_ready``).
        ValueError: ``require_mcp`` with an ``output_format`` other than
            ``stream-json``.
        ContainerRequiredError: ``require_container=True`` and the container
            path is unavailable.
        InertDenyListError: the effective deny list (``disallowed_tools`` +
            the envelope's tier-1 deny) names a ``mcp__precis__*`` tool the
            active ``PRECIS_MCP_PROFILE`` does not serve (and no other name
            in it that the profile does), where the deny would be silently
            inert — see :class:`InertDenyListError`.
    """
    # Gated only when there is an MCP config to gate on (no config ⇒ no
    # server to wait for; the ungated argv is unchanged).
    gated = bool(require_mcp) and mcp_config is not None
    # gr573328: a prompt too big for one argv element rides stdin instead
    # (``claude -p`` reads the prompt off stdin when no positional is
    # given). ``execve`` fails ``E2BIG`` on an element over
    # :data:`MAX_ARGV_ITEM_BYTES` — the quest_tick dossier+frontier prompt
    # crossed it and the agent container's entrypoint died on
    # "exec /usr/bin/tini: argument list too long", a deterministic defect
    # every retry repeated. The gated path already feeds the prompt over
    # stdin (stream-json), so this only changes the ungated shape.
    prompt_stdin = not gated and len(prompt.encode("utf-8")) > MAX_ARGV_ITEM_BYTES
    binary, args, model, timeout_s, max_usd, active_env = _resolve_agent_args(
        prompt,
        model=model,
        system_prompt=system_prompt,
        mcp_config=mcp_config,
        max_turns=max_turns,
        timeout_s=timeout_s,
        max_usd=max_usd,
        permission_mode=permission_mode,
        output_format=output_format,
        bare=bare,
        disallowed_tools=disallowed_tools,
        envelope=envelope,
        extra_args=extra_args,
        settings_extra=settings_extra,
        gated=gated,
        prompt_via_stdin=prompt_stdin,
    )
    proc_env = _prepare_agent_env(
        active_env=active_env, bare=bare, env_overlay=env_overlay, env_base=env_base
    )
    cwd_str = str(cwd) if cwd is not None else None

    # A ``builtin_tools`` envelope is an in-process-only box (td573740
    # round 3): the container seam would rebase the empty inline
    # ``--mcp-config`` onto the baked precis MCP
    # (``agent_container._rebase_mcp_config``) and inject a DSN,
    # silently re-opening it. A caller that requires the container
    # can't be satisfied — refuse closed, never fall back to an
    # unboxed host run.
    no_mcp_box = active_env is not None and active_env.builtin_tools is not None
    if no_mcp_box and require_container:
        raise EnvelopeMcpError(
            "call_claude_agent: require_container=True with a builtin_tools "
            "envelope — a fenced run is in-process only (containerizing "
            "would re-add the precis MCP and a DSN), refusing closed."
        )

    started = time.monotonic()
    # ``stdin_devnull``: Claude Code reads stdin in non-interactive ``-p``
    # mode and waits up to 3s for data before proceeding; a CLI-spawned
    # worker's inherited stdin pipe can cause claude to read garbage/hang.
    # Direct ``-p`` callers want no stdin.
    #
    # Container executor: run the SAME claude -p in a throwaway container
    # instead of in-process, isolated by the envelope's DB role + network
    # tier. A foreground run whose stdout is captured exactly as the
    # in-proc subprocess's, so the parsing below is unchanged. Off ⇒
    # byte-identical. plan_tick (via router.route → ClaudeAgentProvider)
    # and fix_gripe (via env_base/mounts/require_container) both route
    # through this one chokepoint.
    run_argv = args
    run_binary = binary
    from precis.workers.executors import agent_container as _container

    # Opt-in (``PRECIS_AGENT_CONTAINER``) is necessary but NOT sufficient:
    # gate on the verified-capability probe (runtime live ∧ image resident ∧
    # auth token resolvable ∧ not health-latched). An opted-in host that
    # can't actually containerize runs in-process — byte-identical —
    # instead of failing every agentic pass on a box it can't launch.
    # ``require_container`` flips that fallback into a hard refusal for a
    # caller that can't tolerate running unsandboxed.
    containerized = False
    container_enabled = allow_container and _container.container_agent_enabled()
    # Fenced runs never take the container path — skip the capability
    # probe entirely so no ``_rebase_mcp_config``/DSN-injection branch
    # can run for them.
    container_ok = (
        False
        if no_mcp_box
        else (container_enabled and _container.container_capability_ok())
    )
    if container_ok:
        import uuid as _uuid

        from precis import secrets as _secrets

        # ``adopt_process_store`` scrubs ``PRECIS_DATABASE_URL`` from
        # ``os.environ`` at worker boot so host ``claude -p`` spawns don't
        # inherit the DSN — ``proc_env`` no longer carries it. The container
        # is an isolation boundary that *does* need DB access: re-inject the
        # captured DSN so ``--env PRECIS_DATABASE_URL`` carries it in
        # (mirrors the OAuth re-injection above); without this the
        # container's entrypoint aborts "PRECIS_DATABASE_URL not set".
        #
        # When the caller supplied ``env_base`` (a DB-isolated env) there is,
        # by design, no DSN in ``proc_env`` to re-inject FROM — the
        # adopted-DSN fallback must not paper over that isolation, so it's
        # only consulted when the caller did NOT ask for env isolation.
        _dsn = proc_env.get("PRECIS_DATABASE_URL")
        if _dsn is None and env_base is None:
            _dsn = _secrets.get_adopted_dsn()
        if _dsn:
            # The worker DSN is password-free by design (libpq fills it from
            # the host's PGPASSFILE), but no pgpass exists inside the
            # container: complete the password on the host before the DSN
            # crosses the boundary, or an in-container call dies fe_sendauth.
            _dsn = _secrets.complete_dsn_password(_dsn)
            proc_env["PRECIS_DATABASE_URL"] = _dsn
        from precis.workers import envelope as _envelope

        # ``bare`` (API-key auth, no OAuth/keychain) implies the container's
        # secret-by-key channel must request ANTHROPIC_API_KEY, not
        # CLAUDE_CODE_OAUTH_TOKEN — else the container asks for a secret
        # ``env_base``/``proc_env`` never carries and auth fails inside it.
        container_mode = "api" if bare else _container.agent_run_mode()
        run_argv = _container.containerize_claude_argv(
            args,
            active_env if active_env is not None else _envelope.Envelope(),
            name=f"precis-agent-{_uuid.uuid4().hex[:12]}",
            model=model or "",
            dsn=_dsn,
            mode=container_mode,
            mounts=mounts,
            workdir=workdir,
            # A gated run feeds the prompt over stdin — and an oversized
            # prompt rides raw stdin bytes — which ``docker run`` only
            # forwards with ``-i``.
            interactive=gated or prompt_stdin,
            # gr537773: the overlay only reaches the host-side ``docker run``
            # client; its allowlisted run-context keys are re-emitted as
            # ``--env`` so the container's ``precis serve`` sees them.
            run_context=env_overlay,
        )
        run_binary = run_argv[0]
        containerized = True
    else:
        if container_enabled and not no_mcp_box:
            # Opted in but this host can't be *verified* to run the container
            # (no runtime / image / token, or the health latch is tripped
            # after a recent infra failure).
            _warn_container_incapable_once()
        if require_container:
            raise ContainerRequiredError(
                "call_claude_agent: require_container=True but the container "
                "path is unavailable on this host "
                f"(container_agent_enabled={container_enabled}, "
                "capability probe failed or health-latched) — refusing the "
                "in-process fallback rather than running unsandboxed."
            )
        # Run in-process rather than failing every pass.

    # Exec-boundary check (td573740 round 3): however the final argv was
    # assembled, a fenced run's ``--mcp-config`` may only carry the inline
    # empty server map — a rewrite that re-added a server raises rather
    # than exec-ing an unboxed agent.
    if no_mcp_box:
        _assert_fenced_argv(run_argv)

    # ``bootstrap_oauth=(env_base is None)``: an isolated-env caller built
    # its own auth already — re-injecting the worker's real OAuth token
    # into that isolated env would defeat the isolation
    # ``_prepare_agent_env`` deliberately skipped.
    res: Any
    try:
        if gated:
            res = run_claude_gated(
                run_argv,
                prompt=prompt,
                require_mcp=require_mcp,
                gate_deadline_s=MCP_GATE_DEADLINE_S,
                binary=run_binary,
                label="claude -p (agent)",
                timeout_s=timeout_s,
                error_cls=ClaudeAgentError,
                env=proc_env,
                cwd=cwd_str,
                bootstrap_oauth=env_base is None,
            )
        else:
            res = run_claude(
                run_argv,
                binary=run_binary,
                label="claude -p (agent)",
                timeout_s=timeout_s,
                error_cls=ClaudeAgentError,
                env=proc_env,
                stdin_devnull=not prompt_stdin,
                stdin_data=prompt.encode("utf-8") if prompt_stdin else None,
                cwd=cwd_str,
                bootstrap_oauth=env_base is None,
            )
    except ClaudeAgentError as exc:
        if exc.mcp_not_ready:
            # The gate refused to start the pass: the MCP server (in-container
            # or on the host) is not usable. Not a container-infra failure and
            # not a recoverable exhaustion — re-raise as is, so the caller sees
            # ``mcp_not_ready`` rather than a silent in-proc retry.
            raise
        if exc.argv_too_long:
            # The exec never ran — an argv element over the kernel limit is
            # a deterministic defect the IDENTICAL in-proc retry repeats, so
            # don't burn the fallback or the health latch on it (gr573328).
            raise
        if containerized and _container_infra_failure(exc):
            # The *container* failed to run (image missing, daemon unreachable,
            # socket perm, OOM 137) — NOT a claude/model error inside it. Latch
            # the host unhealthy so subsequent passes skip the container for
            # ~10 min. (A container OOM exits 137 ≥128, which the router would
            # otherwise mis-read as a signal 'interrupt' and *skip* — catching
            # it here routes it to the fallback/refusal below, not the skip.)
            _container.trip_container_unhealthy()
            if require_container:
                # This caller can't tolerate running unsandboxed — refuse
                # rather than silently degrade to in-proc.
                log.warning(
                    "claude_agent: containerized run failed at the "
                    "container-infra level (rc=%s) and require_container=True "
                    "— refusing the in-process fallback",
                    getattr(exc, "returncode", None),
                )
                raise ContainerRequiredError(
                    "call_claude_agent: containerized run failed at the "
                    f"container-infra level (rc={getattr(exc, 'returncode', None)}) "
                    "and require_container=True — refusing the in-process "
                    "fallback rather than running unsandboxed."
                ) from exc
            # Retry the SAME call in-process once: one bad box degrades to
            # in-proc instead of dropping the pass.
            log.warning(
                "claude_agent: containerized run failed at the container-infra "
                "level (rc=%s); latching host unhealthy and retrying in-process",
                getattr(exc, "returncode", None),
            )
            res = _run_inproc_fallback(
                binary,
                args,
                timeout_s,
                proc_env,
                cwd_str,
                bootstrap_oauth=env_base is None,
                prompt=prompt if (gated or prompt_stdin) else None,
                require_mcp=require_mcp if gated else (),
            )
        else:
            # A non-container failure (or a claude/model error inside the
            # container): recover a resumable exhaustion or re-raise enriched.
            res = _recover_exhaustion_or_raise(exc)
    duration_s = time.monotonic() - started

    result = _build_agent_result(res, duration_s=duration_s)

    if log_event is not None:
        _write_log_event(
            log_event,
            model=model,
            cost_usd=result.cost_usd,
            duration_s=duration_s,
            turns_used=result.turns_used,
        )

    return result


async def call_claude_agent_async(
    prompt: str,
    *,
    model: str | None = None,
    system_prompt: str | Path | None = None,
    mcp_config: str | Path | None = None,
    max_turns: int = 20,
    timeout_s: float | None = None,
    max_usd: float | None = None,
    permission_mode: str = "bypassPermissions",
    output_format: str = "text",
    bare: bool = False,
    disallowed_tools: tuple[str, ...] = (),
    envelope: Any | None = None,
    extra_args: tuple[str, ...] = (),
    settings_extra: Mapping[str, Any] | None = None,
    log_event: tuple[Store, int, str] | None = None,
    env_overlay: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    allow_container: bool = True,
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    on_process_group: Callable[[int], None] | None = None,
) -> AgentResult:
    """Streaming async twin of :func:`call_claude_agent`.

    See the sync function for shared arguments. The streaming callback
    and optional process-group handoff are for real-time callers such as
    web chat and the Discord bridge. Argv building and env/OAuth/
    envelope setup are shared with the sync path via
    :func:`_resolve_agent_args`/:func:`_prepare_agent_env`; only the
    subprocess execution differs
    (:func:`~precis.utils._claude_subprocess.run_claude_async`).

    ``on_event``, when given, is awaited once per parsed ``stream-json``
    event, in arrival order, as the subprocess runs (e.g. live "calling
    tool X" progress). Omitting it still returns a complete, equivalent
    :class:`AgentResult` via the same :func:`_build_agent_result`
    post-processing the sync path uses.

    Container-executor support is deliberately OUT OF SCOPE here — this
    always runs the in-process subprocess path, unlike the sync function's
    container-or-in-proc branch. ``allow_container`` is still accepted, for
    signature parity with the sync function, so a caller's container policy
    (:attr:`~precis.utils.llm.router.LlmRequest.allow_agent_container`,
    gr836304) threads through both transports: ``False`` is honored by
    construction (there is no container branch to take), and ``True`` does
    not opt into one here. The MCP readiness gate (``require_mcp``,
    gr463517) is likewise sync-only: this twin never passes ``gated`` and
    keeps the plain positional-prompt argv.

    Raises:
        ClaudeAgentError: subprocess exited non-zero, timed out, or the
            binary was missing — same shape as :func:`call_claude_agent`.
    """
    # Same oversized-prompt transport as the sync path (gr573328): the
    # in-proc exec fails E2BIG on an argv element over the kernel limit,
    # so the prompt rides stdin instead.
    prompt_stdin = len(prompt.encode("utf-8")) > MAX_ARGV_ITEM_BYTES
    binary, args, model, timeout_s, max_usd, active_env = _resolve_agent_args(
        prompt,
        model=model,
        system_prompt=system_prompt,
        mcp_config=mcp_config,
        max_turns=max_turns,
        timeout_s=timeout_s,
        max_usd=max_usd,
        permission_mode=permission_mode,
        output_format=output_format,
        bare=bare,
        disallowed_tools=disallowed_tools,
        envelope=envelope,
        extra_args=extra_args,
        settings_extra=settings_extra,
        prompt_via_stdin=prompt_stdin,
    )
    proc_env = _prepare_agent_env(
        active_env=active_env, bare=bare, env_overlay=env_overlay
    )
    if bare:
        from precis.secrets import get_secret
        from precis.utils.claude_oauth import API_KEY_VAR, ENV_VAR

        proc_env.pop(ENV_VAR, None)
        proc_env.pop("ANTHROPIC_AUTH_TOKEN", None)
        try:
            api_key = get_secret(API_KEY_VAR)
        except UnicodeDecodeError:
            api_key = None
        if not api_key:
            raise ClaudeAgentError(f"{API_KEY_VAR} is not resolvable")
        proc_env[API_KEY_VAR] = api_key
    cwd_str = str(cwd) if cwd is not None else None

    # This twin is in-process only, but check the boundary anyway: a
    # fenced run's argv must carry the empty inline server map.
    if active_env is not None and active_env.builtin_tools is not None:
        _assert_fenced_argv(args)

    started = time.monotonic()
    res: Any
    try:
        res = await run_claude_async(
            args,
            binary=binary,
            label="claude -p (agent · async)",
            timeout_s=timeout_s,
            error_cls=ClaudeAgentError,
            env=proc_env,
            stdin_devnull=not prompt_stdin,
            stdin_data=prompt.encode("utf-8") if prompt_stdin else None,
            cwd=cwd_str,
            on_event=on_event,
            on_process_group=on_process_group,
            bare=bare,
        )
    except ClaudeAgentError as exc:
        # Same resumable-exhaustion recovery the sync path applies — no
        # container branch here, so there's no infra-failure leg to check.
        res = _recover_exhaustion_or_raise(exc)
    duration_s = time.monotonic() - started

    result = _build_agent_result(res, duration_s=duration_s)

    if log_event is not None:
        _write_log_event(
            log_event,
            model=model,
            cost_usd=result.cost_usd,
            duration_s=duration_s,
            turns_used=result.turns_used,
        )

    return result


# ── helpers ────────────────────────────────────────────────────────


def _resolve_agent_args(
    prompt: str,
    *,
    model: str | None,
    system_prompt: str | Path | None,
    mcp_config: str | Path | None,
    max_turns: int,
    timeout_s: float | None,
    max_usd: float | None,
    permission_mode: str,
    output_format: str,
    bare: bool,
    disallowed_tools: tuple[str, ...],
    envelope: Any | None,
    extra_args: tuple[str, ...],
    settings_extra: Mapping[str, Any] | None = None,
    gated: bool = False,
    prompt_via_stdin: bool = False,
) -> tuple[str, list[str], str, float, float, Any]:
    """Resolve model/timeout/budget and build the full ``claude -p`` argv.

    Shared by :func:`call_claude_agent` and :func:`call_claude_agent_async`
    so the flag-building logic (mcp-config / system-prompt+friction-footer /
    disallowed-tools-via-settings-JSON / extra-args / the prompt itself)
    lives in exactly one place. Returns ``(binary, args, model, timeout_s,
    max_usd, active_env)`` — ``active_env`` (the resolved envelope, if any)
    is threaded to :func:`_prepare_agent_env` so it isn't re-resolved.

    ``gated`` (the MCP readiness gate, gr463517) swaps the trailing
    ``-- <prompt>`` for ``--input-format stream-json`` — the prompt is then
    delivered over stdin by :func:`run_claude_gated`.

    ``prompt_via_stdin`` likewise omits the trailing ``-- <prompt>`` (for a
    prompt too long for a single argv element — gr573328); the caller then
    delivers the prompt as raw bytes on the subprocess stdin.

    Raises:
        InertDenyListError: the merged deny list (explicit
            ``disallowed_tools`` + the envelope's tier-1 deny) would be
            silently inert under the active ``PRECIS_MCP_PROFILE`` — see
            :func:`_check_deny_list_profile_safety`.
        ValueError: ``gated`` with an ``output_format`` other than
            ``stream-json`` (the gate reads and the result parsers expect the
            event stream).
    """
    if gated and output_format != "stream-json":
        raise ValueError(
            "call_claude_agent: require_mcp needs output_format='stream-json' "
            f"(got {output_format!r}) — the readiness gate speaks the "
            "stream-json control protocol."
        )
    binary = resolve_binary()
    model = (
        model or os.environ.get("PRECIS_CLAUDE_AGENT_MODEL") or _default_agent_model()
    )
    if timeout_s is None:
        env_timeout = os.environ.get("PRECIS_CLAUDE_AGENT_TIMEOUT_S")
        timeout_s = float(env_timeout) if env_timeout else _DEFAULT_TIMEOUT_S
    if max_usd is None:
        env_usd = os.environ.get("PRECIS_CLAUDE_AGENT_MAX_USD")
        max_usd = float(env_usd) if env_usd else _DEFAULT_MAX_USD

    # ``system_prompt`` accepts a literal or a path; resolve to a
    # string here so the subprocess sees only one shape.
    if isinstance(system_prompt, Path):
        system_prompt_text: str | None = system_prompt.read_text(encoding="utf-8")
    else:
        system_prompt_text = system_prompt

    # Per-todo envelope: resolve the explicit arg, else the
    # executor-scoped active envelope. Resolved *before* the friction
    # footer — a ``write:none`` box gets the always-on ro nudge
    # (gr516603) — then reused for the tier-1 deny merge below and the
    # subprocess role export in ``_prepare_agent_env``.
    from precis.workers import envelope as _envelope

    active_env = envelope if envelope is not None else _envelope.active_envelope()

    # End-of-run tool-friction reflection (sampled for write-capable runs;
    # always-on for a ``write:none`` run). Rides ``--append-system-prompt`` on
    # eligible runs — MCP present (so the agent can ``put`` a gripe) with turn
    # headroom. One-shot JSON judges use claude_p, not this path, so they are
    # structurally excluded.
    system_prompt_text = append_friction_footer(
        system_prompt_text,
        has_mcp=mcp_config is not None,
        max_turns=max_turns,
        read_only=active_env is not None and active_env.write == "none",
    )

    args: list[str] = [
        binary,
        "-p",
        "--model",
        model,
        "--max-budget-usd",
        str(max_usd),
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        permission_mode,
        "--output-format",
        output_format,
    ]
    if gated:
        args.extend(["--input-format", "stream-json"])
    if output_format == "stream-json" and "--verbose" not in extra_args:
        # ``claude -p`` (``--print``) rejects ``--output-format stream-json``
        # unless ``--verbose`` is also passed. Guarded so a caller that
        # already passes ``--verbose`` explicitly doesn't get a duplicate.
        args.append("--verbose")
    if bare:
        # ``--bare`` strips OAuth / keychain / CLAUDE.md auto-discovery
        # and forces ANTHROPIC_API_KEY. Used in containers where
        # OAuth isn't reachable. Same flag as workers/job_types/fix_gripe.
        args.append("--bare")
    # A named envelope's ``builtin_tools`` allowlist means NO MCP server at
    # all (td573740): passing a config refuses closed, and an absent one is
    # still not enough — ambient user-scope MCP servers on the worker host
    # would load, so the run carries an inline empty server map.
    no_mcp = active_env is not None and active_env.builtin_tools is not None
    if mcp_config is not None:
        if active_env is not None and active_env.builtin_tools is not None:
            raise EnvelopeMcpError(
                "call_claude_agent: the active envelope declares builtin_tools "
                f"{active_env.builtin_tools} — a no-MCP box — but mcp_config="
                f"{mcp_config!r} was passed; refusing rather than running a "
                "fenced agent with a server the envelope forbids."
            )
        args.extend(["--mcp-config", str(mcp_config)])
        # ``--strict-mcp-config`` rejects unknown MCP options at
        # parse time — same pattern as scripts/exercise-mcp/run.sh.
        # Without it a typo in mcp.json fails silently and the
        # agent runs without the tools it was supposed to have.
        args.append("--strict-mcp-config")
    elif no_mcp:
        args.extend(["--mcp-config", _NO_MCP_CONFIG_JSON])
        args.append("--strict-mcp-config")
    if system_prompt_text:
        args.extend(["--append-system-prompt", system_prompt_text])
    # The envelope's tier-1 deny list is merged into ``disallowed_tools``
    # here; its DB role is exported to the subprocess env in
    # ``_prepare_agent_env``.
    effective_deny = list(disallowed_tools)
    if active_env is not None:
        for tool in _envelope.disallowed_tools(active_env):
            if tool not in effective_deny:
                effective_deny.append(tool)

    _check_deny_list_profile_safety(effective_deny)

    if effective_deny or settings_extra:
        # ``claude -p`` declares ``--disallowed-tools <tools...>`` as a
        # Commander.js *variadic* — it greedily consumes every subsequent
        # positional as another tool name, including the prompt itself
        # (the ``=VALUE`` form binds the first value but doesn't stop the
        # variadic eating the rest). Pass the deny list via ``--settings``
        # JSON instead: Claude Code's supported ``permissions.deny`` route,
        # taking a single JSON string with no variadic to fight.
        import json as _json

        settings_payload: dict[str, Any] = dict(settings_extra or {})
        if effective_deny:
            settings_payload["permissions"] = {"deny": effective_deny}
        args.extend(["--settings", _json.dumps(settings_payload)])
    args.extend(extra_args)
    if active_env is not None and active_env.builtin_tools:
        # Named-envelope built-in allowlist (td573740): ``--tools`` takes
        # one comma-joined value (variadic-safe after extra_args — the
        # ``--`` sentinel below still guards the prompt). MCP tools are
        # unaffected by it; the write boundary stays the deny/env path.
        args.extend(["--tools", ",".join(active_env.builtin_tools)])
    if not (gated or prompt_via_stdin):
        # ``--`` end-of-options sentinel, then the prompt as the sole trailing
        # positional. The prompt is UNTRUSTED (e.g. raw Discord messages), and
        # claude's Commander.js CLI parses any argv token starting with ``-`` as
        # an option — without ``--``, a prompt beginning with a dash exits the
        # binary 1 with "unknown option". MUST stay after ``extra_args`` and
        # immediately precede the prompt. (A gated run sends the prompt as a
        # stream-json message over stdin instead — no argv parsing involved;
        # a ``prompt_via_stdin`` run pipes it as raw stdin bytes.)
        args.append("--")
        args.append(prompt)

    log.debug(
        "claude_agent: invoking model=%s max_turns=%d max_usd=%.4f "
        "timeout=%.0fs mcp=%s",
        model,
        max_turns,
        max_usd,
        timeout_s,
        "yes" if mcp_config else "no",
    )
    return binary, args, model, timeout_s, max_usd, active_env


#: Prefix identifying a precis MCP tool name (``mcp__precis__put``,
#: ``mcp__precis__create``, ...) in a deny list.
_PRECIS_VERB_TOOL_PREFIX = "mcp__precis__"

#: ``PRECIS_MCP_PROFILE`` — kept as a private alias (rather than importing
#: ``precis.server``, which builds a live FastMCP instance at import time and
#: is documented "tests should not import this module") so this module's
#: profile check stays a cheap ``os.environ`` read matching
#: ``server.py::_mcp_profile``'s exact env var name + default.
_MCP_PROFILE_ENV_NAME = "PRECIS_MCP_PROFILE"

#: What ``PRECIS_MCP_PROFILE`` resolves to when unset. MUST equal
#: ``server.py::_mcp_profile``'s default: the commit that flips the server's
#: default to ``dispatch`` changes this too (a test pins the literal).
_DEFAULT_MCP_PROFILE = "typed"

#: The ``mcp__precis__<name>`` tools each profile registers. A profile not
#: listed (a typo, an old value) is read as ``typed``, as the server does.
_PROFILE_TOOLS: dict[str, frozenset[str]] = {
    "typed": frozenset({"get", "search", "put", "edit", "delete", "tag", "link"}),
    "dispatch": frozenset({"get", "search", "create", "destroy"}),
    "command": frozenset({"precis"}),
}

#: Every tool name any profile (or the planned ``share``) can serve: a deny
#: name outside this set is a typo or a dead name, never a dual-name entry.
_KNOWN_PRECIS_TOOLS: frozenset[str] = frozenset().union(*_PROFILE_TOOLS.values()) | {
    "share"
}


def _check_deny_list_profile_safety(effective_deny: list[str]) -> None:
    """Refuse rather than silently run when a precis deny would be inert
    under the active MCP profile.

    Resolves ``PRECIS_MCP_PROFILE`` the same way ``server.py::_mcp_profile``
    does — this is a best-effort read of the *ambient* env the spawned
    ``precis serve`` will inherit; a caller using ``env_base``/``env_overlay``
    to hand the subprocess a different profile than the current process's own
    ``os.environ`` sees isn't covered.

    A deny list is allowed to name **both generations** of write tool
    (``put edit delete tag link`` and ``create destroy share``): the entry
    the profile does not serve is inert but harmless while the other one
    bites, and the verb-level deny (``PRECIS_MCP_DENY_VERBS``) is the
    profile-independent leg. What is refused:

    * a name no profile serves (a typo; ``mcp__precis__delet``);
    * under ``command`` (one ``precis`` tool): any per-verb name;
    * a list whose precis names the active profile serves **none** of — a
      legacy-only list on ``dispatch`` or a ``create``/``destroy``-only list
      on ``typed`` stops nothing (the fail-open case).

    No-op when the list names no precis tool (a built-in-only deny like
    ``WebFetch``/``WebSearch`` is registered identically under every profile
    and is never inert).

    Raises:
        InertDenyListError: see above.
    """
    profile = os.environ.get(_MCP_PROFILE_ENV_NAME, _DEFAULT_MCP_PROFILE)
    if profile not in _PROFILE_TOOLS:
        profile = "typed"
    names = [
        t.removeprefix(_PRECIS_VERB_TOOL_PREFIX)
        for t in effective_deny
        if t.startswith(_PRECIS_VERB_TOOL_PREFIX)
    ]
    if not names:
        return
    served = _PROFILE_TOOLS[profile]
    unknown = [n for n in names if n not in _KNOWN_PRECIS_TOOLS]
    inert = [n for n in names if n not in served]
    if profile == "command":
        if not inert:
            return
        reason = (
            "collapses the precis MCP surface into a single "
            "`precis(command, text=...)` tool, so per-verb deny names match "
            "nothing"
        )
        bad = inert
    elif unknown:
        reason = f"serves no tool named {unknown} (a typo, or a retired name)"
        bad = unknown
    elif not any(n in served for n in names):
        reason = (
            f"serves none of the denied tools {sorted(set(names))} (the "
            "profile's own tools are "
            f"{sorted(served)}); name the profile's own tools alongside the "
            "other generation's"
        )
        bad = inert
    else:
        return
    raise InertDenyListError(
        f"call_claude_agent: PRECIS_MCP_PROFILE={profile} {reason}; the "
        f"deny name(s) {[_PRECIS_VERB_TOOL_PREFIX + n for n in bad]} would be "
        "silently inert if this call proceeded — refusing rather than "
        "running with a deny list that looks load-bearing but isn't. Denies "
        "of built-in tools only (WebFetch/Write/etc.) are unaffected by this "
        "refusal. The durable fix is the verb-level deny in "
        "runtime/dispatch.py (_refuse_envelope_denied_verb, via "
        "envelope.denied_verbs); open gaps: gr503441."
    )


#: Milliseconds a ``claude -p`` first turn waits for still-connecting MCP
#: servers (``CLAUDE_CODE_MCP_STARTUP_WAIT_MS``, CLI >= 2.1.274). Matches the
#: CLI's own 30 s ``MCP_TIMEOUT`` connect deadline.
MCP_STARTUP_WAIT_MS: str = "30000"

#: Per-server MCP connect timeout (``MCP_CONNECT_TIMEOUT_MS``) for the agent
#: container's older CLI, which blocks on it once ``MCP_CONNECTION_NONBLOCKING``
#: is ``false`` instead of honouring the startup wait above (gr463517).
MCP_CONNECT_TIMEOUT_MS: str = "60000"

#: Seconds the MCP readiness gate (``require_mcp``) waits for every required
#: server to report ``connected`` before failing the pass with $0 spent
#: (gr463517). Sized just above the per-server connect timeout so the CLI's
#: own failure verdict normally lands first.
MCP_GATE_DEADLINE_S: float = 60.0


def _prepare_agent_env(
    *,
    active_env: Any | None,
    bare: bool,
    env_overlay: dict[str, str] | None,
    env_base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the ``claude -p`` subprocess env: OAuth bootstrap, the
    envelope's DB-role export, the OAuth-over-API-key preference, and the
    caller's env overlay.

    Shared by :func:`call_claude_agent` and :func:`call_claude_agent_async`
    (the async twin never passes ``env_base``, so it always takes the
    ``os.environ`` branch below).

    ``env_base``, when given, replaces ``os.environ`` as the starting env —
    an isolated-env caller supplies its own already-stripped env (no
    PG*/PRECIS_* creds) rather than inheriting the worker's ambient one. The
    OAuth bootstrap is skipped in that mode — the caller is expected to have
    its own auth already in ``env_base`` (typically ``bare=True`` +
    ``ANTHROPIC_API_KEY``).
    """
    # CLAUDE_CODE_OAUTH_TOKEN bootstrap. Interactive shells source
    # ~/.zshrc / ~/.bash_profile which loads the long-lived token from
    # ~/.claude_oauth_token into the env; launchd-spawned daemons don't run
    # any such hook, so claude -p falls back to expired keychain
    # credentials and silently exits "Not logged in" (a clean-looking
    # cost=$0 turns=None success). Load the file ourselves when missing.
    proc_env = dict(env_base) if env_base is not None else dict(os.environ)
    # Process-level envelope enforcement: advertise the resolved Postgres
    # role so a per-call `precis serve` the container executor spawns
    # binds `agent_ro` for a read-only box. Harmless while the current MCP
    # config ignores it — ships dark ahead of that consumer.
    if active_env is not None:
        from precis.workers import envelope as _envelope

        proc_env["PRECIS_MCP_DB_ROLE"] = _envelope.db_role(active_env)
        # S1: the spawned precis serve binds the role per transaction
        # (SET LOCAL ROLE — safe through the pgbouncer pool).
        proc_env["PRECIS_MCP_DB_ROLE_ENFORCE"] = "1"
        # Verb-level deny, enforced in the server's dispatch under either MCP
        # profile. Always reset so an ambient value can't leak in.
        proc_env.pop(_envelope.DENY_VERBS_ENV, None)
        if verbs := _envelope.denied_verbs(active_env):
            proc_env[_envelope.DENY_VERBS_ENV] = ",".join(verbs)
    # First-turn MCP wait (gr245505). With tool search on (the CLI default),
    # a non-interactive first turn waits only for ``alwaysLoad`` servers;
    # ``precis`` keeps connecting in the background, so a short single-turn
    # pass (the structural reviewer) finished before its tools existed —
    # ``mcp init: precis=pending``, zero tool calls, 10+ times. This makes
    # the first turn wait for every pending server. Older CLIs ignore it.
    proc_env.setdefault("CLAUDE_CODE_MCP_STARTUP_WAIT_MS", MCP_STARTUP_WAIT_MS)
    if env_base is None:
        ensure_oauth_token(proc_env)
    if not bare:
        # Prefer the OAuth token (Max subscription) over ANTHROPIC_API_KEY
        # (per-token API billing): scrub the key when a token is present so the
        # CLI can't pick the billed path. ``bare`` deliberately keeps the key
        # (container auth). Warn when we're forced onto the billed fallback.
        if prefer_oauth_over_api_key(proc_env) == "api_key":
            log.warning(
                "claude_agent: no OAuth token (CLAUDE_CODE_OAUTH_TOKEN) — auth "
                "is falling back to ANTHROPIC_API_KEY, billed per token at API "
                "rates. Install ~/.claude_oauth_token to use the subscription."
            )
    if env_overlay:
        # Tick runtime context (parent todo / model / workspace / agentlog id /
        # kind-gate) for the spawned MCP server. Applied last so it wins over the
        # inherited env, but after the OAuth bootstrap so it can't clobber auth.
        # The subprocess can't read the in-process ContextVar the OSS loop uses,
        # so these env back-doors are how the claude tick propagates its context.
        proc_env.update(env_overlay)
    if active_env is not None:
        # Verb-level deny, enforced in the server's dispatch under either MCP
        # profile. Set last so neither an ambient value nor an overlay can
        # loosen the envelope.
        proc_env.pop(_envelope.DENY_VERBS_ENV, None)
        if verbs := _envelope.denied_verbs(active_env):
            proc_env[_envelope.DENY_VERBS_ENV] = ",".join(verbs)
    return proc_env


def _build_agent_result(res: Any, *, duration_s: float) -> AgentResult:
    """Post-process a completed run's stdout/stderr into an
    :class:`AgentResult`.

    Shared by :func:`call_claude_agent` and :func:`call_claude_agent_async`
    so the "Not logged in" guard, the stream-json result-event / assistant-
    text lift, and the token-telemetry read live in exactly one place.
    ``res`` is anything with ``.stdout`` / ``.stderr`` attributes — a
    ``subprocess.CompletedProcess``, ``run_claude_async``'s
    ``SimpleNamespace``, or the recovered-exhaustion
    ``SimpleNamespace`` from :func:`_recover_exhaustion_or_raise`.

    Raises:
        ClaudeAgentError: when the stdout carries the "Not logged in"
            silent-failure marker (see the guard below).
    """
    # "Not logged in" guard: claude -p exits 0 with "Not logged in · Please
    # run /login" on stdout when the OAuth state is bad, which otherwise
    # looks like a clean cost=$0 turns=None success. Detect and raise
    # explicitly so the operator sees the failure where it happened.
    #
    # Structural, not a substring search over the whole stream: the banner
    # is plain text printed BEFORE the agent loop, so (a) it lives outside
    # the JSON event lines and (b) a run that hit it never made a tool call.
    # A bare `"Not logged in" in stdout` matched the phrase inside tool
    # RESULTS — the doctor agent reads alerts/gripes that quote it — and
    # failed every 3-minute doctor_tick from 2026-09-10 as "not logged in"
    # while the same token served ~120 other runs a day (gr335305).
    stdout_text = res.stdout or ""
    if logged_out_banner_present(stdout_text) and (
        _last_result_event(stdout_text) is None
        or _count_tool_use_events(stdout_text) == 0
    ):
        raise ClaudeAgentError(
            "claude -p (agent) returned but is not logged in. "
            "Check the Claude Code subscription OAuth token "
            "(CLAUDE_CODE_OAUTH_TOKEN). To replace it, run `claude "
            "setup-token` on a machine that is logged in and store the token "
            "with `precis secret set CLAUDE_CODE_OAUTH_TOKEN`.",
            stdout=res.stdout,
            stderr=res.stderr,
            returncode=0,
        )

    # Claude Code 2.1.x emits the final cost + turn count in the
    # trailing ``{"type":"result"}`` JSON event on stdout (stream-json
    # format), not on stderr. Try stdout's last JSON line first; if
    # nothing surfaces there (legacy text-format invocations, stub
    # tests), fall back to the stderr regex extractors.
    last_result = _last_result_event(res.stdout or "")
    cost_usd: float | None
    turns_used: int | None
    tool_calls: int | None
    if last_result is not None:
        # stream-json path: pull cost + turns from the event AND lift
        # the assistant's final text out of the ``result`` field so
        # callers don't have to grovel through the JSON stream.
        raw_cost = last_result.get("total_cost_usd")
        cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else None
        raw_turns = last_result.get("num_turns")
        turns_used = int(raw_turns) if isinstance(raw_turns, (int, float)) else None
        # Positive evidence the pass acted: count tool_use blocks in the
        # stream. The review seam's empty-result assertion (cost==0 ∧
        # turns 0/None ∧ tool_calls==0 ∧ no text) hinges on this being a
        # *definitive* zero — only the stream-json path can supply it.
        tool_calls = _count_tool_use_events(res.stdout or "")
        # Prefer the result event's ``result`` field, allowlisted to
        # actual text. On an exhaustion cutoff — or a turn that ended on
        # a tool call, e.g. a backgrounded Agent dispatch — it is null
        # or non-text; dropping to raw ``res.stdout`` here once posted
        # the entire JSON turn (tool_use inputs, tool_result payloads)
        # as the "answer" (gr552866). Fall back to the last main-turn
        # assistant text, else nothing.
        final_text = _result_field_text(last_result.get("result"))
        if not final_text.strip():
            final_text = _last_assistant_text(res.stdout) or ""
    else:
        # text-format path or stub-tests: regex over stderr for cost
        # (legacy Claude Code), final_text is the raw stdout.
        cost_usd = _extract_cost_usd(res.stderr or "")
        turns_used = _extract_turns_used(res.stderr or "")
        if _has_stream_events(res.stdout or ""):
            # A stream-json stdout with no result event is a truncated
            # turn — its raw events are never the reply (gr552866).
            final_text = _last_assistant_text(res.stdout) or ""
            tool_calls = _count_tool_use_events(res.stdout or "")
        else:
            final_text = res.stdout
            # No stream to count — leave tool_calls unknown (never a false
            # zero) so the empty-result assertion stays inert on this path.
            tool_calls = None

    usage = _stream_usage(res.stdout or "")

    return AgentResult(
        final_text=final_text,
        cost_usd=cost_usd,
        duration_s=duration_s,
        turns_used=turns_used,
        tool_calls=tool_calls,
        raw_stdout=res.stdout or "",
        # How the run ended abnormally, when it did (max_turns / budget / other
        # error_* subtype). ``None`` or ``'completed'`` on a clean run — current
        # CLIs stamp ``terminal_reason='completed'`` on every finished turn, so
        # a consumer testing for "clean" must accept both. Both the clean path and the
        # recovered-exhaustion path carry the full stream on ``res.stdout``, so
        # this is a definitive read for a caller that maps it to a resume signal.
        terminal_reason=stream_terminal_reason(res.stdout or ""),
        input_tokens=usage["input_tokens"],
        output_tokens=usage["output_tokens"],
        cache_read_tokens=usage["cache_read_tokens"],
        cache_creation_tokens=usage["cache_creation_tokens"],
    )


def _write_log_event(
    log_event: tuple[Store, int, str],
    *,
    model: str,
    cost_usd: float | None,
    duration_s: float,
    turns_used: int | None,
) -> None:
    """Best-effort ``ref_events`` audit row on a successful agentic run.

    Shared by :func:`call_claude_agent` and :func:`call_claude_agent_async`.
    A failure here shouldn't lose the agent's work, but we want the
    operator to notice — the store's ``append_event`` itself is robust;
    this try/except catches the case where a stub Store doesn't implement
    it.
    """
    store, ref_id, source = log_event
    try:
        store.append_event(
            ref_id,
            source=source,
            event="agent:done",
            payload={
                "model": model,
                "cost_usd": cost_usd,
                "duration_s": round(duration_s, 2),
                "turns_used": turns_used,
            },
        )
    except Exception:
        log.exception("claude_agent: log_event append failed")


def _recover_exhaustion_or_raise(exc: ClaudeAgentError) -> Any:
    """A genuine ``ClaudeAgentError`` → either a recovered partial (resumable
    ``--max-turns``/``--max-budget-usd`` exhaustion, whose full ``stream-json``
    is on stdout with a partial answer in the trailing ``result`` event) or a
    re-raise enriched with the stream's terminal reason.

    Factored out so the primary (container-or-in-proc) run and the
    post-container-failure in-proc fallback share one recovery path — an
    exhaustion is resumable, not failed, and callers must not lose that work
    behind a bare undiagnosable ``exited 1:``.
    """
    if exc.mcp_not_ready:
        # A readiness-gate refusal ran no turn: nothing to recover, and the
        # enrich branch below would drop the ``mcp_not_ready`` marker.
        raise exc
    reason = _recoverable_exhaustion(exc.stdout or "")
    if reason is None:
        # Genuine failure. The CLI's bare "exited N: " is undiagnosable when
        # stderr is empty (stream-json errors land on stdout), so enrich the
        # message with the terminal reason when one is present before re-raising.
        term = stream_terminal_reason(exc.stdout or "")
        if term is not None:
            raise ClaudeAgentError(
                f"{exc} (terminal_reason={term})",
                stdout=exc.stdout,
                stderr=exc.stderr,
                returncode=exc.returncode,
                argv_too_long=exc.argv_too_long,
                host_at_capacity=exc.host_at_capacity,
            ) from exc
        raise exc
    log.info(
        "claude_agent: exit %s recovered as resumable exhaustion (%s); "
        "returning partial result",
        exc.returncode,
        reason,
    )
    return SimpleNamespace(stdout=exc.stdout or "", stderr=exc.stderr or "")


def _run_inproc_fallback(
    binary: str,
    args: list[str],
    timeout_s: float,
    proc_env: dict[str, str],
    cwd: str | None = None,
    *,
    bootstrap_oauth: bool = True,
    prompt: str | None = None,
    require_mcp: tuple[str, ...] = (),
) -> Any:
    """Retry the SAME agentic call in-process after a container-infra failure.

    Runs the ORIGINAL host argv (``args``/``binary``, not the ``docker run``
    wrapper), so a host whose container can't launch still completes the
    pass. A ``ClaudeAgentError`` from the fallback is a real in-proc failure
    and goes through the shared exhaustion-recovery/enrich path.

    ``bootstrap_oauth`` threads the same isolation decision the primary run
    made — an env-isolated caller's fallback must not have the worker's
    real OAuth token re-injected here either.

    ``prompt``/``require_mcp`` carry a *gated* call's readiness gate onto the
    fallback: its ``args`` have no positional prompt, so it must run through
    :func:`run_claude_gated` too, or the CLI would wait on stdin forever. A
    ``prompt`` without ``require_mcp`` is the oversized-prompt shape
    (gr573328): the argv has no positional, so the prompt rides raw stdin
    bytes exactly as it did in the container.
    """
    try:
        if prompt is not None and require_mcp:
            return run_claude_gated(
                args,
                prompt=prompt,
                require_mcp=require_mcp,
                gate_deadline_s=MCP_GATE_DEADLINE_S,
                binary=binary,
                label="claude -p (agent · in-proc fallback)",
                timeout_s=timeout_s,
                error_cls=ClaudeAgentError,
                env=proc_env,
                cwd=cwd,
                bootstrap_oauth=bootstrap_oauth,
            )
        return run_claude(
            args,
            binary=binary,
            label="claude -p (agent · in-proc fallback)",
            timeout_s=timeout_s,
            error_cls=ClaudeAgentError,
            env=proc_env,
            stdin_devnull=prompt is None,
            stdin_data=prompt.encode("utf-8") if prompt is not None else None,
            cwd=cwd,
            bootstrap_oauth=bootstrap_oauth,
        )
    except ClaudeAgentError as exc:
        return _recover_exhaustion_or_raise(exc)


#: Substrings in a failed ``docker/podman run``'s output that mean the
#: *container* couldn't run (vs. claude failing inside it). Lower-cased
#: substring match over stderr+stdout. OOM is caught by the 137 exit code below,
#: not a marker.
_CONTAINER_INFRA_MARKERS = (
    "cannot connect to the docker daemon",
    "cannot connect to podman",
    "is the docker daemon running",
    "no such image",
    "unable to find image",
    "manifest unknown",
    "image not known",
    "permission denied",
    "dial unix",
    "connection refused",
)


def _container_infra_failure(exc: ClaudeAgentError) -> bool:
    """Whether a containerized run's error is the *container* failing to run
    (image missing, daemon unreachable, socket perm, OOM) rather than a
    claude/model error inside it.

    Exit 137 = OOM/SIGKILLed (``docker run`` forwards the container's exit
    code); other infra failures surface a known runtime message. Deliberately
    narrow — a false positive costs only one in-proc retry, a false negative
    would hide a real failure behind a pointless retry — so this matches
    specific signatures, never any non-zero exit.
    """
    rc = getattr(exc, "returncode", None)
    if rc == 137:  # container OOM / SIGKILL (128 + 9)
        return True
    blob = (
        (getattr(exc, "stderr", "") or "") + "\n" + (getattr(exc, "stdout", "") or "")
    ).lower()
    return any(m in blob for m in _CONTAINER_INFRA_MARKERS)


def _assert_fenced_argv(argv: Sequence[str]) -> None:
    """Verify a fenced (``builtin_tools``) run's final argv before exec.

    Whatever path assembled ``run_argv`` — the in-process args or any
    future rewrite — a fenced run's MCP wiring is exactly one shape:
    ``--mcp-config {_NO_MCP_CONFIG_JSON} --strict-mcp-config``.
    Anything else raises ``EnvelopeMcpError`` rather than exec an agent
    that quietly gained an MCP server the envelope forbids (td573740
    round 4 — the check must not depend on today's callers assembling
    the flag well):

    * the joined form ``--mcp-config=<anything>``;
    * a missing, bare-without-value, or repeated ``--mcp-config``;
    * a value that isn't the inline empty server map (the CLI's flag is
      variadic, so the NEXT token must also be ``--strict-mcp-config``
      or a second value could ride the first);
    * ``--strict-mcp-config`` missing, or present but not guarding the
      flag.
    """
    for token in argv:
        if token.startswith("--mcp-config") and token != "--mcp-config":
            raise EnvelopeMcpError(
                "call_claude_agent: fenced run's argv carries the joined "
                f"form {token!r} — a fenced run spells the flag bare with "
                f"the inline empty server map {_NO_MCP_CONFIG_JSON}; "
                "refusing to exec."
            )
    idx = [i for i, token in enumerate(argv) if token == "--mcp-config"]
    if (
        len(idx) != 1
        or idx[0] + 2 >= len(argv)
        or argv[idx[0] + 1] != _NO_MCP_CONFIG_JSON
        or argv[idx[0] + 2] != "--strict-mcp-config"
    ):
        raise EnvelopeMcpError(
            "call_claude_agent: fenced run's argv must carry exactly "
            f"--mcp-config {_NO_MCP_CONFIG_JSON} --strict-mcp-config — "
            "refusing to exec; anything else would run the agent with an "
            "MCP server the envelope forbids (or a flag that doesn't "
            "guard the empty map)."
        )


#: Warn only once per process when opted-in-but-incapable (avoid per-pass spam).
_warned_container_incapable = False


def _warn_container_incapable_once() -> None:
    """Log (once per process) that ``PRECIS_AGENT_CONTAINER`` is set but this
    host can't be verified to run the container, so passes run in-process."""
    global _warned_container_incapable
    if _warned_container_incapable:
        return
    _warned_container_incapable = True
    log.warning(
        "claude_agent: PRECIS_AGENT_CONTAINER is set but this host can't be "
        "verified to run the agent container (runtime/image/token missing, or "
        "the health latch is tripped) — running agentic passes in-process. "
        "Warns once per process; /factory shows the host as degraded."
    )


# claude emits "turns: N" on stderr in some output formats; best-effort.
_TURNS_RE = re.compile(r"\bturns?\s*[:=]\s*([0-9]+)", re.IGNORECASE)


def _extract_turns_used(stderr: str) -> int | None:
    m = _TURNS_RE.search(stderr)
    if m is None:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def compact_stream_transcript(stdout: str) -> str:
    """Strip the two dead-weight artifacts from a ``stream-json`` stdout
    before it is persisted as a job ``meta.transcript`` (gr504491).

    * Every ``user`` event carries each tool result twice — once as the
      ``tool_result`` block inside ``message.content`` (which stays: it is
      the result of record) and again as the event's top-level
      ``tool_use_result`` field, which is dropped. On real doctor_tick
      transcripts that duplicate is ~70% of the blob.
    * ``control_response`` events (the ``mcp_status`` control-request
      replies the ``require_mcp`` gate polls — server names, config and
      the full tool list, ~3.7 kB and identical per run) are dropped
      whole; the run's MCP status is preserved by the ``system``/``init``
      event and :func:`stream_mcp_server_status`.

    Lines that aren't a parseable JSON object — text-path output, test
    stubs, the ``\\n…(truncated)`` cap marker — pass through verbatim, so
    a non-stream transcript comes back unchanged.
    """
    import json as _json

    out: list[str] = []
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            out.append(line)
            continue
        try:
            ev = _json.loads(stripped)
        except _json.JSONDecodeError:
            out.append(line)
            continue
        if not isinstance(ev, dict):
            out.append(line)
            continue
        if ev.get("type") == "control_response":
            continue
        if "tool_use_result" in ev:
            ev = {k: v for k, v in ev.items() if k != "tool_use_result"}
            out.append(_json.dumps(ev, ensure_ascii=False))
            continue
        out.append(line)
    return "\n".join(out)


def _is_sidechain_event(ev: dict[str, Any]) -> bool:
    """True for a subagent's internal turn events — never reply content.

    A foreground or backgrounded ``Agent`` task streams its own
    assistant/user messages tagged with the dispatching ``tool_use`` id
    (``parent_tool_use_id``) or a sidechain flag; their text and tool
    calls are the task's internal transcript, not the main agent's
    user-facing reply (gr552866).
    """
    return bool(
        ev.get("parent_tool_use_id") or ev.get("isSidechain") or ev.get("is_sidechain")
    )


def _result_field_text(value: Any) -> str:
    """User-facing text carried by a result event's ``result`` field.

    Allowlist (gr552866): a plain string passes through; a content-block
    list yields only its ``text`` blocks' text — ``tool_use`` inputs,
    ``tool_result`` payloads, thinking blocks and task notifications
    never reach a reply surface.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            b.get("text", "")
            for b in value
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _has_stream_events(stdout: str) -> bool:
    """stdout parses as a ``--output-format stream-json`` transcript.

    One line that decodes to a dict with a string ``type`` is enough —
    used to refuse raw-stdout fallbacks (gr552866): a truncated or
    result-less stream is internal transcript, never the reply text.
    """
    import json as _json

    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            ev = _json.loads(stripped)
        except _json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and isinstance(ev.get("type"), str):
            return True
    return False


def stream_final_text(stdout: str) -> str:
    """The assistant's final text from a ``stream-json`` stdout (the
    trailing ``result`` event's ``result`` field).

    Falls back to the **raw stdout** only when the stdout isn't a
    stream-json transcript — i.e. text-format output or a stub test
    that prints canned text — so a caller that switched its invocation
    to ``stream-json`` stays correct on legacy / stub output (the
    conclusion parser still sees plain text). On a stream the raw
    transcript is never the reply (gr552866): a missing or non-text
    ``result`` yields the last main-turn assistant text — or "".
    """
    ev = _last_result_event(stdout or "")
    if ev is not None:
        text = _result_field_text(ev.get("result"))
        if text.strip():
            return text
        return _last_assistant_text(stdout or "") or ""
    if _has_stream_events(stdout or ""):
        return _last_assistant_text(stdout or "") or ""
    return stdout or ""


def stream_terminal_reason(stdout: str) -> str | None:
    """How an agent run ended, when it ended *abnormally*.

    Returns ``'max_turns'`` when the agent hit ``--max-turns`` — a
    *resumable* exhaustion, not a real error: the run was cut off mid-flight,
    and a fresh invocation continues with a new turn budget. (The CLI
    surfaces this as a trailing ``result`` event with
    ``subtype='error_max_turns'`` and/or ``terminal_reason='max_turns'``,
    ``is_error=true``, exit 1.) Returns the raw ``error_*`` subtype for other
    abnormal terminations, ``None`` for a clean run, a non-error terminal
    reason, or stdout with no result event.
    """
    ev = _last_result_event(stdout or "")
    if ev is None:
        return None
    subtype = ev.get("subtype")
    reason = ev.get("terminal_reason")
    if subtype == "error_max_turns" or reason == "max_turns":
        return "max_turns"
    if isinstance(subtype, str) and subtype.startswith("error_"):
        return subtype
    if isinstance(reason, str) and reason not in ("", "end_turn", "stop"):
        return reason
    return None


def _recoverable_exhaustion(stdout: str) -> str | None:
    """Terminal reason for a non-zero exit that is a *resumable
    exhaustion* rather than a crash.

    An agent that hits the ``--max-turns`` ceiling or the
    ``--max-budget-usd`` cap exits 1 with a ``stream-json`` result event
    (``subtype='error_max_turns'`` / a budget subtype) — but it ran, did
    work (MCP side effects), and usually produced a partial answer. That
    is recoverable: return the reason string so the caller can surface
    the partial :class:`AgentResult` instead of discarding everything.

    Also recoverable: a non-zero exit whose result event reports the run
    **completed** its turn (``terminal_reason='completed'``) — the model
    finished and produced an answer; the exit code is a process/teardown
    artifact. Treat it like an exhaustion and surface the final text.

    Returns ``None`` for a genuine error (no result event, or an
    ``error_during_execution``-class subtype) so the caller re-raises.
    """
    reason = stream_terminal_reason(stdout)
    if reason is None:
        return None
    if reason == "max_turns" or "budget" in reason or reason == "completed":
        return reason
    return None


def _last_assistant_text(stdout: str) -> str | None:
    """Last assistant message text in a ``stream-json`` stream.

    Walks events from the end for the most recent ``assistant`` message
    and concatenates its text blocks. Used as the final-text fallback
    when the trailing ``result`` event carries no usable ``result``
    string (e.g. a max-turns cutoff), so callers get the model's actual
    last words instead of the raw JSON stream. Sidechain events — a
    subagent's own turns, tagged ``parent_tool_use_id`` — are skipped:
    their text is internal transcript, never the reply (gr552866).
    Returns ``None`` when no main-turn assistant text is present.
    """
    import json as _json

    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        if _is_sidechain_event(ev):
            # A subagent's internal turn text — never the reply (gr552866).
            continue
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else ev.get("content")
        if isinstance(content, str):
            return content.strip() or None
        if isinstance(content, list):
            joined = "".join(
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if joined:
                return joined
    return None


def count_tool_use_events(stdout: str, *, name_prefix: str | None = None) -> int:
    """Count ``tool_use`` blocks across all assistant events in a stream.

    Every MCP/built-in tool call surfaces as a ``tool_use`` content block
    inside an ``assistant`` message event. The total is the review seam's
    positive evidence the pass *did something*: a run reporting zero tool
    calls, no text, and $0 cost did nothing, and the empty-result assertion
    raises on it rather than logging a silent "$0 success". Only meaningful
    on the stream-json path — the caller leaves ``tool_calls`` ``None`` on
    the text/stderr path so a definitive zero is never confused with unknown.

    ``name_prefix`` narrows the count to tools whose name starts with it
    (e.g. ``"mcp__precis__"``). Scoping to genuine ``tool_use`` blocks (not a
    bare substring search) avoids false-matching the *init* event's
    available-tools list or prose naming the tool.
    """
    import json as _json

    count = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else ev.get("content")
        if isinstance(content, list):
            count += sum(
                1
                for b in content
                if isinstance(b, dict)
                and b.get("type") == "tool_use"
                and (
                    name_prefix is None
                    or str(b.get("name") or "").startswith(name_prefix)
                )
            )
    return count


#: Back-compat alias — the name was private before it gained a second caller.
_count_tool_use_events = count_tool_use_events


def stream_mcp_server_status(stdout: str) -> dict[str, str] | None:
    """``{server name: status}`` from the stream's ``system``/``init`` event,
    or ``None`` when no init event is present (text path, stub output).

    ``claude -p --output-format stream-json`` opens with one
    ``{"type":"system","subtype":"init",...,"mcp_servers":[{"name","status"}]}``
    event; ``status`` is ``connected`` / ``failed`` / ``needs-auth`` /
    ``pending``. This is the only place the transport says whether the
    precis MCP server actually *registered* — the discriminator a
    tool-starved review pass (gr197478 / gr245505) needs: ``precis=failed``
    is a config/credential defect on the host, ``precis=connected`` with
    zero ``mcp__precis__*`` calls is the model declining tools it had.
    """
    ev = _stream_init_event(stdout)
    if ev is None:
        return None
    servers = ev.get("mcp_servers")
    if not isinstance(servers, list):
        return {}
    return {
        str(s.get("name")): str(s.get("status") or "?")
        for s in servers
        if isinstance(s, dict) and s.get("name")
    }


def stream_init_tools(stdout: str) -> list[str] | None:
    """Tool names the stream's ``system``/``init`` event offered the model,
    or ``None`` when there is no init event or it carries no ``tools`` list.

    The server status alone cannot say whether the first turn could call
    precis: ``pending`` at init does not mean the tools were missing when
    the model ran (gr463517). The offered names can — ``mcp__precis__*``
    entries mean the tools were listed, a ``ToolSearch`` entry means they
    may have been deferred behind tool search instead.
    """
    ev = _stream_init_event(stdout)
    if ev is None:
        return None
    tools = ev.get("tools")
    if not isinstance(tools, list):
        return None
    return [str(t) for t in tools if isinstance(t, str)]


def stream_cli_version(stdout: str) -> str | None:
    """The ``claude_code_version`` the stream's init event reports, or ``None``.

    A containerized pass runs the image's pinned CLI, not the host's, and
    the two differ in how long a first turn waits for MCP servers
    (gr463517) — so a starved pass's evidence has to say which one ran.
    """
    ev = _stream_init_event(stdout)
    version = ev.get("claude_code_version") if ev is not None else None
    return str(version) if version else None


def _stream_init_event(stdout: str) -> dict[str, Any] | None:
    """The first ``{"type":"system","subtype":"init"}`` event in a stream."""
    import json as _json

    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if (
            isinstance(ev, dict)
            and ev.get("type") == "system"
            and ev.get("subtype") == "init"
        ):
            return ev
    return None


def count_successful_tool_results(
    stdout: str, *, name_prefix: str | None = None
) -> int:
    """Count tool calls that returned a NON-error result in a stream.

    :func:`count_tool_use_events` counts *invocations*, which reads a run
    whose every call errored as tool use — invocation-counting alone can't
    distinguish a run where every verb died (e.g. a broken DSN) from a real
    success. Success needs the other half of the wire: each ``tool_use``
    block's id must come back in a ``tool_result`` block (inside a ``user``
    event) whose ``is_error`` is not true.

    ``name_prefix`` narrows to tools whose name starts with it, matching the
    invocation counter's contract. Only meaningful on the stream-json path.
    """
    import json as _json

    matching_ids: set[str] = set()
    ok = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else ev.get("content")
        if not isinstance(content, list):
            continue
        if ev.get("type") == "assistant":
            for b in content:
                if (
                    isinstance(b, dict)
                    and b.get("type") == "tool_use"
                    and (
                        name_prefix is None
                        or str(b.get("name") or "").startswith(name_prefix)
                    )
                    and b.get("id")
                ):
                    matching_ids.add(str(b["id"]))
        elif ev.get("type") == "user":
            for b in content:
                if (
                    isinstance(b, dict)
                    and b.get("type") == "tool_result"
                    and str(b.get("tool_use_id") or "") in matching_ids
                    and b.get("is_error") is not True
                ):
                    ok += 1
    return ok


def _last_result_event(stdout: str) -> dict[str, Any] | None:
    """Find the trailing ``{"type":"result"}`` event in stream-json stdout.

    Each event lives on its own line. We walk from the end backwards to
    find the most recent ``result`` event (claude can emit interim
    ``result`` events; the final one carries the totals). Returns ``None``
    when stdout has no JSON or no result event — falls back to the
    stderr regex extractors.
    """
    import json as _json

    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            return ev
    return None


def _stream_usage(stdout: str) -> dict[str, int | None]:
    """Token telemetry from the trailing stream-json ``result`` event.

    Reads ``usage.input_tokens``/``output_tokens``/
    ``cache_read_input_tokens``/``cache_creation_input_tokens`` off the SAME
    trailing event ``_last_result_event`` uses for ``total_cost_usd``/
    ``num_turns`` — that ``usage`` dict is already a cumulative total across
    every turn, not a per-turn delta, so summing any OTHER event's usage on
    top would double-count.

    Returns all four keys ``None`` (never a false ``0``) when there is no
    result event to parse — the text/stub path, same condition that gates
    ``tool_calls`` to ``None``.
    """
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
    )
    empty: dict[str, int | None] = dict.fromkeys(keys)
    ev = _last_result_event(stdout)
    if ev is None:
        return empty
    usage = ev.get("usage")
    if not isinstance(usage, dict):
        return empty

    def _int_or_none(v: Any) -> int | None:
        return int(v) if isinstance(v, (int, float)) else None

    return {
        "input_tokens": _int_or_none(usage.get("input_tokens")),
        "output_tokens": _int_or_none(usage.get("output_tokens")),
        "cache_read_tokens": _int_or_none(usage.get("cache_read_input_tokens")),
        "cache_creation_tokens": _int_or_none(usage.get("cache_creation_input_tokens")),
    }


def stream_models_used(stdout: str) -> list[str]:
    """Exact model ids a ``claude_agent`` run billed against (gr514232).

    The trailing stream-json ``result`` event carries ``modelUsage`` keyed
    by the concrete versioned model id (``claude-sonnet-4-5-20250929``) —
    the resolution of the ``--model`` alias ``LlmResult.model`` keeps
    verbatim. Sorted keys; ``[]`` when no result event/modelUsage exists.
    """
    return sorted(stream_model_usage(stdout))


def stream_model_usage(stdout: str) -> dict[str, Any]:
    """The ``modelUsage`` payload of the trailing result event.

    Keyed by the concrete billed model id, values carry the per-model
    counters (``inputTokens``/``outputTokens``) — the suitability
    fingerprint picks its primary id by output tokens, which the bare
    key list of :func:`stream_models_used` cannot express. Non-string
    keys are dropped; ``{}`` when no result event/modelUsage exists.
    """
    ev = _last_result_event(stdout or "")
    if ev is None:
        return {}
    usage = ev.get("modelUsage")
    if not isinstance(usage, dict):
        return {}
    return {k: v for k, v in usage.items() if isinstance(k, str) and k}


def _cost_from_stdout_result(stdout: str) -> float | None:
    """Pull ``total_cost_usd`` from the trailing stream-json result event."""
    ev = _last_result_event(stdout)
    if ev is None:
        return None
    val = ev.get("total_cost_usd")
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _turns_from_stdout_result(stdout: str) -> int | None:
    """Pull ``num_turns`` from the trailing stream-json result event."""
    ev = _last_result_event(stdout)
    if ev is None:
        return None
    val = ev.get("num_turns")
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


__all__ = [
    "AgentResult",
    "ClaudeAgentError",
    "ContainerRequiredError",
    "InertDenyListError",
    "call_claude_agent",
    "call_claude_agent_async",
    "compact_stream_transcript",
    "stream_final_text",
    "stream_model_usage",
    "stream_models_used",
    "stream_terminal_reason",
]
