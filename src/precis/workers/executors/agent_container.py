"""General agentic container executor — the default agentic executor (§13).

The vaulted OAuth token (slice 0) makes ``claude -p`` stateless — its only
inputs are an env var, the prompt, and a reachable MCP server — so an agentic
job can run in a throwaway container instead of in-process. This module is that
path's PURE, testable core: it translates a per-todo **envelope** (slice 8) into
the ``docker run`` knobs, so "one execution primitive, three knobs" (§13) is
literal code:

* **tier-2 (write)** → :func:`precis.workers.envelope.db_role` → the container's
  ``PRECIS_MCP_DB_ROLE`` env (the same var the in-proc ``call_claude_agent``
  already advertises; the container's ``precis serve`` ``SET ROLE``s to it, so a
  write is refused by the database, not merely by a missing tool).
* **tier-3 (egress)** → :func:`precis.workers.envelope.network_mode` → the
  ``--network`` args + the api-only allowlist (``api.anthropic.com`` + the
  pgbouncer ``host:port`` from the DSN) that the container's egress policy pins.

Distinct from :mod:`claude_docker` — that is the pure-compute ``sandbox_run``
box (``/work`` files, no DB, output-only). This is the containerized
:mod:`claude_inproc`: an agentic ``claude -p`` with the precis MCP + the DB,
isolated by network namespace + DB role instead of cooperative tool-deny.

**Ships DARK, policy-gated OFF.** :func:`container_agent_enabled` is False
unless ``PRECIS_AGENT_CONTAINER=1``, so every agentic job still runs in-process
— byte-identical to today. The Phase-2 window flips the policy on ("container =
default agentic executor") once the OAuth token is vaulted and the
``precis-agent`` image is resident. Until then this is authored + tested but
never selected.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from precis.utils.claude_agent import MCP_CONNECT_TIMEOUT_MS, MCP_STARTUP_WAIT_MS
from precis.utils.container_limits import container_limit_flags
from precis.workers import envelope as _envelope

log = logging.getLogger(__name__)

#: Anthropic API host — the one external endpoint an api-only agent may reach
#: (besides its DB). Overridable for a local-model endpoint.
_ANTHROPIC_HOST = "api.anthropic.com"


# ── Policy gate (the dark switch) ──────────────────────────────────


def container_agent_enabled() -> bool:
    """Whether agentic jobs run in a container (§13). DARK default: OFF.

    Reads ``PRECIS_AGENT_CONTAINER`` (``1``/``true``/``yes`` → on). Off → the
    caller uses the in-process executor exactly as today. The Phase-2 window
    sets this on the agent hosts once the OAuth token is vaulted.
    """
    return os.environ.get("PRECIS_AGENT_CONTAINER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def default_agent_image() -> str:
    """The digest-pinned ``precis-agent`` image (wheel + claude CLI + skills).
    ``PRECIS_AGENT_IMAGE`` pins a digest in prod; the tag is the dev fallback."""
    return os.environ.get("PRECIS_AGENT_IMAGE") or "precis-agent:latest"


def _container_bin() -> str:
    """The container CLI to invoke: an explicit ``PRECIS_CONTAINER_BIN`` /
    ``PRECIS_PODMAN_BIN`` wins (even if not on PATH — it still goes in the argv),
    else the detected runtime (podman on Linux, docker/OrbStack on the Macs),
    else ``podman`` as the argv default."""
    explicit = os.environ.get("PRECIS_CONTAINER_BIN") or os.environ.get(
        "PRECIS_PODMAN_BIN"
    )
    if explicit:
        return explicit
    from precis.workers.capability_probe import container_runtime

    return container_runtime() or "podman"


# ── Verified-capability probe + run-health latch (§15d/§15h) ───────
#
# ``container_agent_enabled()`` is a bare policy read — it says the operator
# *opted in*, not that this host can actually run the container. A host that
# lacks the runtime, the image, or a resolvable auth token would containerize
# every agentic pass and fail at ``docker run`` — the GPU node DSN retry-storm's
# shape (2026-07-19). So the live selection seam gates the opt-in behind THIS
# verified probe: the runtime+daemon reachable ∧ the ``precis-agent`` image
# resident ∧ an auth token actually resolvable. Any leg missing / any probe
# erroring ⇒ ``False`` ⇒ the caller runs in-process (byte-identical to today),
# never a container it can't launch. Per-process cached (~60s) so the probe's
# subprocesses don't ride every pass; the run-failure breaker
# (:func:`trip_container_unhealthy`) latches a ~10-min ``False`` when a
# containerized run dies at the infra level (the agent host's OOM case, where
# pre-flight passes but the box is SIGKILLed at run).

_CAPABILITY_TTL_S = 60.0
_CAPABILITY_PROBE_TIMEOUT_S = 5.0
_UNHEALTHY_COOLDOWN_S = 600.0

#: (mono_ts, ok) per (bin, image, mode) — the last probe result within TTL.
_CAPABILITY_CACHE: dict[str, tuple[float, bool]] = {}
#: monotonic deadline the container path is latched unhealthy until (0 = healthy).
_UNHEALTHY_UNTIL: float = 0.0


def trip_container_unhealthy(*, _now: float | None = None) -> None:
    """Latch the container path unhealthy for ~10 min (per process).

    The live executor calls this when a containerized run dies at the *infra*
    level (image missing, daemon unreachable, socket perm, OOM 137) — as
    distinct from a claude/model error. While latched,
    :func:`container_capability_ok` returns ``False`` so every pass falls back
    in-process instead of retry-storming a box that just proved it can't run the
    container. Self-clears when the cooldown elapses (the next probe
    re-verifies from scratch)."""
    global _UNHEALTHY_UNTIL
    now = _now if _now is not None else time.monotonic()
    _UNHEALTHY_UNTIL = now + _UNHEALTHY_COOLDOWN_S


def reset_capability_cache() -> None:
    """Clear the probe cache + health latch (tests, or a forced re-probe)."""
    global _UNHEALTHY_UNTIL, _LAST_PROBE_FAILURE
    _CAPABILITY_CACHE.clear()
    _UNHEALTHY_UNTIL = 0.0
    _LAST_PROBE_FAILURE = ""


def _auth_token_present(mode: str | None = None) -> bool:
    """Whether an auth token for ``mode`` is actually resolvable — mirrors the
    run path's resolution (env → ``~/.claude_oauth_token`` → vault for oauth;
    env only for the api key) so the probe agrees with what a real run sees."""
    mode = mode or agent_run_mode()
    from precis.utils import claude_oauth as _oauth

    if mode == "api":
        return bool(os.environ.get(_oauth.API_KEY_VAR, "").strip())
    probe_env = dict(os.environ)
    _oauth.ensure_oauth_token(probe_env)
    return bool(probe_env.get(_oauth.ENV_VAR, "").strip())


#: Why the last uncached probe said ``False`` (``""`` while healthy). Read by
#: the callers that *refuse* rather than fall back (``diagnose_gripe`` /
#: ``fix_gripe``'s gr179498 gate), so their skip event names the leg instead of
#: the same "no containerized agent path" text for every cause — the agent host ran
#: ~90% of diagnose_gripe as silent skips for 8 days before anyone could tell
#: token / daemon / image / timeout apart (gr346813).
_LAST_PROBE_FAILURE: str = ""


def last_probe_failure() -> str:
    """The leg the most recent uncached capability probe failed on, or ``""``."""
    return _LAST_PROBE_FAILURE


def container_unavailable_reason(*, _now: float | None = None) -> str:
    """One line saying WHY ``container_agent_enabled() and
    container_capability_ok()`` is currently ``False`` — for the refuse-path
    callers' skip events. ``""`` when the container path is available."""
    if not container_agent_enabled():
        return "PRECIS_AGENT_CONTAINER is not enabled on this host"
    now = _now if _now is not None else time.monotonic()
    if now < _UNHEALTHY_UNTIL:
        return (
            f"container path latched unhealthy for another "
            f"{int(_UNHEALTHY_UNTIL - now)}s after an infra-level run failure"
        )
    if container_capability_ok(_now=now):
        return ""
    return _LAST_PROBE_FAILURE or "capability probe returned False (cached)"


def _probe_container_capability(image: str) -> bool:
    """The uncached probe: an auth token resolvable ∧ ``<bin> info`` exit 0
    (runtime+daemon reachable) ∧ ``<bin> image inspect <image>`` exit 0 (the
    image resident). Short subprocess timeouts; ANY exception → ``False``
    (fail-safe → in-proc). Every ``False`` names its leg once per probe (the
    60s cache keeps that to ~1 line/min under a sustained outage)."""
    global _LAST_PROBE_FAILURE
    if not _auth_token_present():
        return _probe_failed(f"no auth token resolvable for mode={agent_run_mode()!r}")
    bin_ = _container_bin()
    try:
        for probe in ([bin_, "info"], [bin_, "image", "inspect", image]):
            res = subprocess.run(
                probe,
                capture_output=True,
                timeout=_CAPABILITY_PROBE_TIMEOUT_S,
                check=False,
            )
            if res.returncode != 0:
                tail = (
                    (res.stderr or b"").decode("utf-8", "replace").strip().splitlines()
                )
                return _probe_failed(
                    f"`{' '.join(probe)}` rc={res.returncode}"
                    + (f": {tail[-1][:160]}" if tail else "")
                )
    except subprocess.TimeoutExpired as exc:
        # The daemon is wedged (or just slow): a 5s cap on `docker info` is
        # the flap most likely under load, so say which call hit it.
        return _probe_failed(
            f"`{' '.join(str(a) for a in exc.cmd)}` exceeded {_CAPABILITY_PROBE_TIMEOUT_S:g}s"
        )
    except Exception as exc:  # OSError (bin absent), anything else
        # The host can't be *verified* to containerize, so it doesn't.
        return _probe_failed(f"{type(exc).__name__}: {exc}")
    _LAST_PROBE_FAILURE = ""
    return True


def _probe_failed(reason: str) -> bool:
    global _LAST_PROBE_FAILURE
    _LAST_PROBE_FAILURE = reason
    log.warning("agent_container: capability probe failed — %s", reason)
    return False


def container_capability_ok(
    image: str | None = None, *, _now: float | None = None
) -> bool:
    """Whether THIS host can actually run an agentic container right now (§15d).

    The verified capability the live selection seam gates the
    ``PRECIS_AGENT_CONTAINER`` opt-in behind: unlike
    :func:`container_agent_enabled` (a bare policy read), this confirms the
    runtime is live, the image is resident, and an auth token resolves — so an
    opted-in host that *can't* containerize falls back in-process instead of
    failing every pass. Per-process cached (~60s); the health latch
    (:func:`trip_container_unhealthy`) forces ``False`` through a post-failure
    cooldown. Fail-safe: any uncertainty ⇒ ``False`` ⇒ in-proc."""
    now = _now if _now is not None else time.monotonic()
    if now < _UNHEALTHY_UNTIL:
        return False
    image = image or default_agent_image()
    key = f"{_container_bin()}\x00{image}\x00{agent_run_mode()}"
    cached = _CAPABILITY_CACHE.get(key)
    if cached is not None and now - cached[0] < _CAPABILITY_TTL_S:
        return cached[1]
    ok = _probe_container_capability(image)
    _CAPABILITY_CACHE[key] = (now, ok)
    return ok


# ── Tier-3: egress → --network + allowlist (pure) ──────────────────


@dataclass(frozen=True, slots=True)
class NetworkPlan:
    """The tier-3 network shape for one envelope. ``docker_args`` go straight
    onto ``docker/podman run``; ``allowlist`` is the set of ``host`` /
    ``host:port`` an ``api-only`` box may reach — the data an egress firewall /
    ``pasta`` policy (provisioned by ansible, §15h) pins. Empty allowlist means
    the mode needs no allowlist (``none`` = deny-all, ``open`` = allow-all)."""

    mode: str
    docker_args: tuple[str, ...] = ()
    allowlist: tuple[str, ...] = ()


def _pgbouncer_endpoint(dsn: str | None) -> str | None:
    """``host:port`` of the DB from a DSN, for the api-only allowlist."""
    if not dsn:
        return None
    try:
        from psycopg.conninfo import conninfo_to_dict

        d = conninfo_to_dict(dsn)
    except Exception:  # pragma: no cover — never break the builder on a DSN quirk
        return None
    host = d.get("host")
    if not host:
        return None
    port = d.get("port") or "5432"
    return f"{host}:{port}"


def resolve_network(env: _envelope.Envelope, *, dsn: str | None = None) -> NetworkPlan:
    """Map an envelope's ``egress`` axis to a :class:`NetworkPlan` (tier-3).

    ``none`` → ``--network none`` (the only true egress denial, for a
    pure-compute box); ``api-only`` → bridge networking gated to a 2-entry
    allowlist (Anthropic + the pgbouncer ``host:port``); ``open`` → default
    networking, no restriction.
    """
    mode = _envelope.network_mode(env)  # "none" | "api-only" | None
    if mode == "none":
        return NetworkPlan(mode="none", docker_args=("--network", "none"))
    if mode == "api-only":
        net = os.environ.get("PRECIS_AGENT_NETWORK") or "bridge"
        allow = [os.environ.get("PRECIS_AGENT_LLM_HOST") or _ANTHROPIC_HOST]
        pg = _pgbouncer_endpoint(dsn)
        if pg:
            allow.append(pg)
        return NetworkPlan(
            mode="api-only",
            docker_args=("--network", net),
            allowlist=tuple(allow),
        )
    # open — today's default reachability.
    return NetworkPlan(mode="open")


# ── Tier-2 + secrets: the container env (pure) ─────────────────────


@dataclass(frozen=True, slots=True)
class ContainerEnv:
    """The env a container run injects. ``secret_keys`` are passed by KEY only
    (``--env NAME`` — the value is inherited from the executor process, never in
    argv / ref_events); ``values`` are non-secret ``NAME=value`` pairs."""

    secret_keys: tuple[str, ...] = ()
    values: dict[str, str] = field(default_factory=dict)


def agent_run_mode() -> str:
    """``"oauth"`` (``claude -p`` on the Max token — the default, ~90% cheaper)
    or ``"api"`` (metered ``ANTHROPIC_API_KEY``, the rate-limit/pinned-model
    escape hatch). Chosen by ``PRECIS_AGENT_MODE``; defaults to oauth."""
    return "api" if os.environ.get("PRECIS_AGENT_MODE") == "api" else "oauth"


#: Env var name pinned by ``runtime.dispatch._DENY_EXEMPT_ENV``.
DENY_EXEMPT_ENV = "PRECIS_MCP_DENY_EXEMPT"

#: The non-secret run-context env keys a caller's ``env_overlay`` may carry
#: INTO the container (gr537773). The overlay reaches only the host-side
#: ``docker run`` client; the container's stdio ``precis serve`` inherits the
#: container env alone, so without this allowlist the run's attribution
#: (``tool_calls.agentlog_id``/``source``), todo auto-parenting, acting-user,
#: the ``PRECIS_KINDS_DISABLED`` kind gate and the ``PRECIS_DOMAIN`` surface
#: binding (gr572725) all silently stop at the
#: boundary. An explicit allowlist, never the whole overlay: the overlay can
#: carry ``CLAUDE_CODE_OAUTH_TOKEN`` (asa_bot) and deny-verb / role values this
#: module pins from the envelope. ``PRECIS_WORKSPACE`` / ``PRECIS_PYTHON_ROOTS``
#: are host paths with no meaning in the container — deliberately absent.
#:
#: ``PRECIS_MCP_DENY_VERBS`` / ``PRECIS_MCP_DENY_EXEMPT`` are on the list so a
#: pass with no envelope (review, dream: the deny rides ``env_overlay``) keeps
#: its server-side verb deny inside the container. :func:`container_env` lets
#: an envelope's own deny win and then drops the exemption (see there).
RUN_CONTEXT_ENV_KEYS: tuple[str, ...] = (
    "PRECIS_CURRENT_AGENTLOG",
    "PRECIS_CURRENT_MODEL",
    "PRECIS_CURRENT_TODO",
    "PRECIS_KINDS_DISABLED",
    "PRECIS_CONV_READ_SCOPE",
    "PRECIS_ACTING_USER",
    "PRECIS_CURRENT_SOURCE",
    "PRECIS_DOMAIN",
    _envelope.DENY_VERBS_ENV,
    DENY_EXEMPT_ENV,
)


def run_context_env(overlay: Mapping[str, str] | None) -> dict[str, str]:
    """The :data:`RUN_CONTEXT_ENV_KEYS` entries of ``overlay`` with a
    non-empty value — what may cross into the container. Everything else in
    the overlay (secrets, host paths, pinned keys) is dropped."""
    if not overlay:
        return {}
    return {
        k: str(overlay[k])
        for k in RUN_CONTEXT_ENV_KEYS
        if str(overlay.get(k, "")) != ""
    }


#: The source a container's ``precis serve`` declares (gr8888386).
AGENT_CONTAINER_SOURCE = "agent-container"


def container_env(
    env: _envelope.Envelope,
    *,
    model: str,
    mode: str | None = None,
    dsn: str | None = None,
    run_context: Mapping[str, str] | None = None,
) -> ContainerEnv:
    """Build the container's env for an envelope (tiers 2 + secrets).

    Injects the auth secret **by key** (OAuth token or API key per ``mode``),
    the tier-2 ``PRECIS_MCP_DB_ROLE`` from :func:`envelope.db_role`
    (``agent_ro`` for a read-only box → the container's ``precis serve``
    ``SET ROLE``s to it), and the non-secret model.

    ``PRECIS_DATABASE_URL`` is requested by key **only when the caller
    actually has a DSN to forward** (``dsn is not None``) — a fix_gripe-shaped
    caller never touches the DB at all (no ``--mcp-config``, no DSN anywhere
    in its env), so requesting the by-key secret unconditionally asked the
    container-run layer for a DSN that was never going to be there (a latent
    secret-key request with nothing behind it). ``dsn`` mirrors the same
    param already threaded through :func:`resolve_network` /
    :func:`containerize_claude_argv` / :func:`build_agent_run`.

    ``run_context`` is the caller's ``env_overlay`` (or any mapping): only its
    :data:`RUN_CONTEXT_ENV_KEYS` entries are forwarded, and every value this
    function pins itself (role, deny verbs, mode, model, MCP waits) wins on a
    key clash — an overlay can never loosen the envelope.
    """
    mode = mode or agent_run_mode()
    auth_key = "ANTHROPIC_API_KEY" if mode == "api" else "CLAUDE_CODE_OAUTH_TOKEN"
    secret_keys = (auth_key, "PRECIS_DATABASE_URL") if dsn is not None else (auth_key,)
    deny_verbs = _envelope.denied_verbs(env)
    context = run_context_env(run_context)
    if deny_verbs:
        # The envelope's own deny is pinned below. An overlay exemption must
        # not punch a hole in it, so it is dropped (dream has no envelope).
        context.pop(DENY_EXEMPT_ENV, None)
    return ContainerEnv(
        secret_keys=secret_keys,
        values={
            **context,
            "PRECIS_MCP_DB_ROLE": _envelope.db_role(env),
            # S1 (multi-user-overhaul): the role now binds per transaction
            # (``SET LOCAL ROLE``, pgbouncer-safe). For a ``write:none``
            # envelope this resolves ``agent_ro`` — the review container's
            # write refusal is enforced by Postgres itself, not the tool list.
            "PRECIS_MCP_DB_ROLE_ENFORCE": "1",
            # gr8888386: the container's ``precis serve`` declares a non-owner
            # source; owner authority is a positive match, never a default.
            "PRECIS_SOURCE": AGENT_CONTAINER_SOURCE,
            **({_envelope.DENY_VERBS_ENV: ",".join(deny_verbs)} if deny_verbs else {}),
            "PRECIS_AGENT_MODE": mode,
            "PRECIS_AGENT_MODEL": model,
            # gr245505: first turn waits for the precis MCP server, same as
            # the in-proc path (``claude_agent._prepare_agent_env``).
            "CLAUDE_CODE_MCP_STARTUP_WAIT_MS": MCP_STARTUP_WAIT_MS,
            # gr463517: the image's pinned CLI (Dockerfile CLAUDE_CODE_VERSION,
            # 2.1.143) predates that var and caps the first-turn wait at a
            # hard-coded 2 s, so a ``precis serve`` slower than that left the
            # pass tool-less. These two make that CLI block until the server
            # connects, up to 60 s; newer CLIs honour the line above instead.
            "MCP_CONNECTION_NONBLOCKING": "false",
            "MCP_CONNECT_TIMEOUT_MS": MCP_CONNECT_TIMEOUT_MS,
        },
    )


# ── Mounts + workdir (pure — asserted by tests) ─────────────────────
#
# gr178973 / gr179498 blocker 1: neither ``build_agent_run_argv`` nor
# ``containerize_claude_argv`` could bind-mount a host directory into the
# container, so a caller whose work lives on the filesystem (fix_gripe's git
# clone; any future job that hands the agent a workspace) had no way to reach
# it from inside the throwaway container. ``Mount`` + the ``mounts``/
# ``workdir`` params below are the minimal, pure, unit-testable primitive —
# no runtime required to assert the argv shape.


@dataclass(frozen=True, slots=True)
class Mount:
    """One ``-v`` bind mount for a container run.

    ``host_path`` must be an absolute path that exists at call time (this is
    about to back a real ``docker/podman run``, not a build-time assertion);
    ``container_path`` must be absolute (it need not exist inside the image
    — the runtime creates it). ``mode`` is ``"rw"`` (default) or ``"ro"``.
    """

    host_path: str
    container_path: str
    mode: str = "rw"


def _validate_mount(m: Mount) -> None:
    if not os.path.isabs(m.host_path):
        raise ValueError(
            f"agent_container: mount host_path must be absolute, got {m.host_path!r}"
        )
    if not os.path.exists(m.host_path):
        raise ValueError(
            f"agent_container: mount host_path does not exist: {m.host_path!r}"
        )
    # posixpath, not os.path: container_path names a path INSIDE the (always
    # Linux) container, so it must be judged by POSIX rules whatever the host
    # is. On a Windows host `os.path.isabs("/work")` is False under py3.13
    # (ntpath stopped calling a lone leading slash absolute), which would
    # reject every legitimate mount.
    if not posixpath.isabs(m.container_path):
        raise ValueError(
            "agent_container: mount container_path must be absolute, got "
            f"{m.container_path!r}"
        )
    if m.mode not in ("rw", "ro"):
        raise ValueError(
            f"agent_container: mount mode must be 'rw' or 'ro', got {m.mode!r}"
        )


def _mount_flag(m: Mount) -> str:
    """``host:container[:ro]`` — the ``-v`` flag value. Validates first."""
    _validate_mount(m)
    spec = f"{m.host_path}:{m.container_path}"
    if m.mode == "ro":
        spec += ":ro"
    return spec


def _validate_workdir(workdir: str) -> None:
    # `-w <path>` is likewise resolved inside the container — POSIX rules.
    if not posixpath.isabs(workdir):
        raise ValueError(f"agent_container: workdir must be absolute, got {workdir!r}")


# ── The run argv (pure — asserted by tests) ────────────────────────


def default_agent_mcp_config() -> str:
    """Path (inside the container) to the baked MCP config that wires the
    ``precis`` server over stdio for the agent — ``claude -p`` spawns
    ``precis serve`` per call (no daemon). Overridable via
    ``PRECIS_AGENT_MCP_CONFIG``."""
    return os.environ.get("PRECIS_AGENT_MCP_CONFIG") or "/etc/precis/agent-mcp.json"


def build_claude_command(
    *,
    model: str,
    prompt: str,
    mode: str,
    disallowed_tools: Sequence[str] = (),
    mcp_config: str | None = None,
    max_turns: int = 20,
    permission_mode: str = "bypassPermissions",
    output_format: str = "stream-json",
) -> list[str]:
    """The ``claude -p …`` argv the container execs (its entrypoint is
    ``exec "$@"``, so the run argv's trailing command becomes the container's
    command). Mirrors the in-proc :func:`precis.utils.claude_agent.call_claude_agent`
    argv so a containerized run is the SAME invocation — minus the binary path
    (``claude`` is on the image PATH).

    ``api`` mode adds ``--bare`` (forces ``ANTHROPIC_API_KEY``, no OAuth
    discovery); ``oauth`` uses the token passed by key. The tier-1 deny list
    rides ``--settings`` JSON, never the variadic ``--disallowed-tools`` (which
    greedily eats the prompt — the 2026-06-17 dream incident). ``stream-json``
    output so the executor can reconstruct the transcript.
    """
    argv = [
        "claude",
        "-p",
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        permission_mode,
        "--output-format",
        output_format,
    ]
    if mode == "api":
        argv.append("--bare")
    argv += ["--mcp-config", mcp_config or default_agent_mcp_config()]
    argv.append("--strict-mcp-config")
    if disallowed_tools:
        argv += [
            "--settings",
            json.dumps({"permissions": {"deny": list(disallowed_tools)}}),
        ]
    # ``--`` end-of-options sentinel before the (untrusted) prompt, matching
    # claude_agent._resolve_agent_args — so a dash-leading prompt can't be
    # parsed as a CLI flag if this builder is ever wired to a live executor.
    argv.append("--")
    argv.append(prompt)
    return argv


def build_agent_run_argv(
    *,
    container_bin: str,
    name: str,
    image: str,
    cenv: ContainerEnv,
    net: NetworkPlan,
    detached: bool = True,
    command: Sequence[str] = (),
    mounts: tuple[Mount, ...] = (),
    workdir: str | None = None,
    interactive: bool = False,
) -> list[str]:
    """Assemble the ``docker/podman run`` argv for one agentic job.

    Invariants (asserted by tests): ``--name <name>``; every ``secret_keys``
    entry passed ``--env NAME`` (KEY only — no secret in argv); every
    ``values`` entry ``--env NAME=value``; the tier-3 ``net.docker_args``
    present (so ``egress:none`` → ``--network none``); the resolved ``image``
    then the container ``command`` (the ``claude -p …`` tail, empty ⇒ the
    image's default ``CMD``). No ``--device`` (never a GPU — agentic work is
    CPU + network).

    ``mounts`` (gr178973/gr179498 blocker 1) emits one ``-v host:ctr[:ro]``
    per :class:`Mount`, validated (absolute host path that exists, absolute
    container path, mode in ``rw``/``ro``) before it ever reaches argv —
    a bad mount raises ``ValueError`` here rather than failing opaquely at
    ``docker run``. ``workdir`` emits ``-w <path>`` (must be absolute).
    Both default to nothing, so an unmounted, workdir-less call (every
    caller before fix_gripe) is byte-identical.

    ``interactive`` emits ``-i`` (keep stdin open): a gated ``claude -p``
    (``call_claude_agent(require_mcp=…)``, gr463517) reads its control
    requests and the prompt from stdin, which ``docker run`` drops without it.
    Off by default, so every ungated argv is byte-identical.
    """
    argv = [container_bin, "run"]
    if detached:
        argv += ["-d"]
    if interactive:
        argv += ["-i"]
    argv += ["--rm", "--name", name]
    argv += container_limit_flags()
    for m in mounts:
        argv += ["-v", _mount_flag(m)]
    if workdir is not None:
        _validate_workdir(workdir)
        argv += ["-w", workdir]
    for key in cenv.secret_keys:
        argv += ["--env", key]
    for k, v in cenv.values.items():
        argv += ["--env", f"{k}={v}"]
    argv += list(net.docker_args)
    argv.append(image)
    argv += list(command)
    return argv


def build_agent_run(
    env: _envelope.Envelope,
    *,
    name: str,
    model: str,
    prompt: str | None = None,
    dsn: str | None = None,
    image: str | None = None,
    detached: bool = True,
    mode: str | None = None,
    max_turns: int = 20,
    permission_mode: str = "bypassPermissions",
    output_format: str = "stream-json",
    run_context: Mapping[str, str] | None = None,
) -> list[str]:
    """Convenience: envelope → full run argv, resolving image + env + network +
    (when ``prompt`` is given) the ``claude -p`` command. The one call a live
    executor makes; the pieces are exposed separately so the tier wiring is
    unit-testable. ``prompt=None`` ⇒ no command appended (the image's default
    ``CMD``), the shape 13-code shipped."""
    mode = mode or agent_run_mode()
    command: list[str] = []
    if prompt is not None:
        command = build_claude_command(
            model=model,
            prompt=prompt,
            mode=mode,
            disallowed_tools=tuple(_envelope.disallowed_tools(env)),
            max_turns=max_turns,
            permission_mode=permission_mode,
            output_format=output_format,
        )
    return build_agent_run_argv(
        container_bin=_container_bin(),
        name=name,
        image=image or default_agent_image(),
        cenv=container_env(
            env, model=model, mode=mode, dsn=dsn, run_context=run_context
        ),
        net=resolve_network(env, dsn=dsn),
        detached=detached,
        command=command,
    )


def _rebase_mcp_config(args: list[str]) -> list[str]:
    """Rewrite a host-built claude argv's ``--mcp-config <path>`` value onto
    the container-internal path (:func:`default_agent_mcp_config`) — a host
    absolute path has no meaning inside the container's filesystem. Every
    other flag (including a bare ``--mcp-config`` with no following value,
    left untouched) passes through unchanged."""
    out: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--mcp-config" and i + 1 < len(args):
            out.append("--mcp-config")
            out.append(default_agent_mcp_config())
            i += 2
            continue
        out.append(args[i])
        i += 1
    return out


def containerize_claude_argv(
    host_argv: Sequence[str],
    env: _envelope.Envelope,
    *,
    name: str,
    model: str,
    dsn: str | None = None,
    image: str | None = None,
    mode: str | None = None,
    mounts: tuple[Mount, ...] = (),
    workdir: str | None = None,
    interactive: bool = False,
    run_context: Mapping[str, str] | None = None,
) -> list[str]:
    """Wrap an already-built host ``claude -p …`` argv into a synchronous
    ``docker/podman run`` that execs the SAME command inside the container.

    The general seam a live executor uses to containerize an in-proc agentic
    call WITHOUT re-deriving the command: it takes the caller's exact
    ``host_argv`` (``host_argv[0]`` is the host ``claude`` binary — dropped, the
    image has ``claude`` on PATH; every flag after it is preserved verbatim,
    so ``--max-budget-usd`` / ``--append-system-prompt`` / ``--settings`` etc.
    all carry through) and prepends the tier-2 env + tier-3 network from the
    envelope. ``detached=False`` — a foreground run whose stdout the caller
    captures exactly as it captured the in-proc subprocess's (stream-json is
    byte-identical), so the result parsing is unchanged.

    The container inherits the runner's env for the by-key secrets
    (``CLAUDE_CODE_OAUTH_TOKEN`` / ``ANTHROPIC_API_KEY``, ``PRECIS_DATABASE_URL``),
    so the caller must pass its ``proc_env`` to the subprocess as today.

    One flag is NOT passed through verbatim: ``--mcp-config <path>``. The
    in-proc caller resolves that path on the HOST (e.g.
    ``PRECIS_MCP_CONFIG=/Users/deploy/.claude/mcp.json``), which doesn't exist
    inside the container — the image bakes its own equivalent config at
    :func:`default_agent_mcp_config` (``docker/Dockerfile`` COPYs
    ``docker/agent-mcp.json`` to that path). Forwarding the host path verbatim
    fails every containerized run with "MCP config file not found" (the
    2026-07-24 incident — a daemon restart flipped :func:`container_capability_ok`
    to True for the first time since a redeploy, and host-argv's
    ``--mcp-config`` had never round-tripped through this seam live before).

    ``mounts``/``workdir`` (gr178973/gr179498 blocker 1) pass straight through
    to :func:`build_agent_run_argv` — a caller whose work is a filesystem
    workspace (fix_gripe's git clone) binds it in and ``cd``s the container
    there; both default to nothing, byte-identical for every caller that
    doesn't need a workspace (the review-pass callers).

    ``interactive`` threads ``-i`` to :func:`build_agent_run_argv` for a gated
    run whose prompt arrives over stdin (see there); the host argv it wraps has
    no positional prompt in that case.

    ``run_context`` (gr537773) is the caller's ``env_overlay``; only its
    :data:`RUN_CONTEXT_ENV_KEYS` cross into the container (see
    :func:`container_env`). Default ``None`` ⇒ byte-identical.
    """
    command = ["claude", *_rebase_mcp_config(list(host_argv)[1:])]
    return build_agent_run_argv(
        container_bin=_container_bin(),
        name=name,
        image=image or default_agent_image(),
        cenv=container_env(
            env, model=model, mode=mode, dsn=dsn, run_context=run_context
        ),
        net=resolve_network(env, dsn=dsn),
        detached=False,
        command=command,
        mounts=mounts,
        workdir=workdir,
        interactive=interactive,
    )


__all__ = [
    "DENY_EXEMPT_ENV",
    "RUN_CONTEXT_ENV_KEYS",
    "ContainerEnv",
    "Mount",
    "NetworkPlan",
    "agent_run_mode",
    "build_agent_run",
    "build_agent_run_argv",
    "build_claude_command",
    "container_agent_enabled",
    "container_capability_ok",
    "container_env",
    "containerize_claude_argv",
    "default_agent_image",
    "default_agent_mcp_config",
    "reset_capability_cache",
    "resolve_network",
    "run_context_env",
    "trip_container_unhealthy",
]
