"""MCP server. Thin FastMCP wrapper around `PrecisRuntime`.

Two deployments, and the difference is load-bearing.

**stdio** is still the default and the transport for every *spawned*
caller: bare `precis serve`, `precis repl`, the per-job children in
`workers/executors/` (agent containers, the `sandbox_run`
`precis_access:read` sidecar on a unix socket, `--read-only`), and `asa_bot`. One
process per caller, so this module's process-level state — the
`_tool_semaphore` below, the store's connection pool — is a *per-caller*
budget.

**streamable-http** is no longer only the sandbox sidecar's transport:
the session MCP on the dev machine is now ONE long-lived
`precis serve --transport streamable-http` container that every Claude
Code session's `precis` tools share. FastMCP serves many sessions from
one process, so the same process-level state becomes a budget shared by
every attached session — `PRECIS_MCP_TOOL_CONCURRENCY` and
`PRECIS_DB_POOL_{MIN,MAX}_SIZE` (`store/pool.py`) are sized for that
fan-out rather than left at their per-caller defaults.

What that shared process does NOT give you is per-session isolation of
anything keyed off the process: `PRECIS_MCP_DB_ROLE` is read per
*connection* from process env (`store/pool.py`'s `_apply_db_role`), so
sessions attached to one server all hold one DB role — which is why
write-isolated agents get their own container rather than a session on
the shared server. State that must not leak between sessions is keyed
on the FastMCP session object instead (:mod:`precis.serve_ledger`);
`tests/test_mcp_session_concurrency.py` pins both halves of that.

Personal-data authority is request-scoped instead: the bearer gate stamps
stable account/token IDs on the HTTP request, and tools bind them anew for
each call. Reusing an MCP session cannot reuse its previous owner's token.
Install and slice credentials remain anonymous for personal data.
Personal tokens permit the registered private-kind calls and each kind's
exact help read; the request boundary refuses other tools, resources and
prompts.

The same request seam carries search defaults. The bearer gate stamps a
domain only after authentication, and the SDK handler binds it before any
tool offload. A session or middleware task cannot supply a stale domain.

Seven tools — `get`, `search`, `put`, `edit`, `delete`, `tag`, `link`
— are registered as plain sync functions in
:mod:`precis.tools` (the rest of the codebase — runtime, store,
handlers — stays sync). **FastMCP 1.28.1 does NOT run them in a worker
thread**: `FuncMetadata.call_fn_with_arg_validation` calls a sync tool
`fn(**args)` in-line on the single asyncio event-loop thread (unlike
its own `resources/types.py`, which does offload). Since MCP requests
are concurrent asyncio Tasks on that one thread, one long-blocking sync
call (e.g. `perplexity-research` holding a synchronous HTTP POST open
for minutes) head-of-line-blocks every other in-flight call on the same
session, down to a microsecond skill read (gr330541). Rather than fork
or monkeypatch the library, `_offload_sync` wraps every tool function
*at our own registration seam* (`_register_tools_from_registry` /
`_install_command_profile`, below) in a thin `async def` that runs the
real sync body via `anyio.to_thread.run_sync`, bounded by a module-
level semaphore (`_get_tool_semaphore`, sized by
`PRECIS_MCP_TOOL_CONCURRENCY`) so a concurrent burst can't open more
connections than the store's pool allows. Its waiters are served
round-robin by MCP session, so on the shared server one session's burst
cannot queue ahead of another session's call. See `_offload_sync`'s
docstring for how it preserves the wire schema FastMCP derives from
the wrapped function's introspected signature.

MCP annotations describe the full verb; a client receives them before it
chooses a kind or mode. ``get`` and ``search`` carry
``readOnlyHint=true`` — the same two verbs ``READ_ONLY_VERBS`` serves
alone under ``--read-only``; the only writes behind them are lookup
cache refreshes, telemetry, and a ``get`` DOI-ingest mint a viewless
paper lookup performs, which refuses under a read-only scope
(``handlers/paper.py::_queue_doi_ingest``). The four additive write
verbs (``put``/``edit``/``tag``/``link``) carry
``destructiveHint=false``; ``delete`` keeps ``destructiveHint=true``
because its file-removal mode destroys a stored file.

The runtime — including the postgres connection pool — is built before
`mcp.run()` and torn down after it returns. The FastMCP loop and the
`_offload_sync` wrappers are the only async code; everything below
this file (and everything `dispatch()` calls into) is sync, just no
longer inline on the loop thread.

Tests should not import this module to exercise a *handler*; they
construct `PrecisRuntime` directly via fixtures and call
`.dispatch(verb, args)` to bypass the MCP transport. The exception is a
test about the transport or the session layer itself — schema
preservation, the offload wrapper, cross-session behaviour on the
shared server — which has no other way in;
`tests/_mcp_session.py` stands up real client sessions against one
FastMCP over in-memory streams for exactly that.
"""

from __future__ import annotations

import atexit
import collections
import functools
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, get_args

import anyio
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.lowlevel.server import request_ctx
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.shared import session as mcp_shared_session
from mcp.types import INVALID_REQUEST, ErrorData, JSONRPCError, ToolAnnotations
from pydantic import ValidationError
from pydantic_core import ErrorType

from precis import calllat, icons, inflight, mcp_identity
from precis.budget.work_class import WorkClass, work_class_scope
from precis.mcpd import texts as dispatch_texts
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime, build_runtime
from precis.secrets import mounted_secret
from precis.tools import TOOL_REGISTRY
from precis.utils.secret_scan import mask_secrets
from precis.utils.walk_budget import FILE_WALK_BUDGET_S

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from precis.runtime.scope import Domain
    from precis.users import WebUser

# mcp 1.27.0's ``FuncMetadata.convert_result`` validates
# ``CallToolResult.structuredContent`` against the auto-generated output
# schema whenever the tool has one.  Our error path returns a
# ``CallToolResult`` with only ``content`` + ``isError`` set, so the
# validation against the ``str``-shaped schema rejects ``structuredContent
# = None``.  Disabling structured output skips that validation and lets
# the success path render plain ``TextContent`` directly.  Agents see no
# difference — every wrapper has always grokked the ``[error:Class]
# cause / options / next`` text.
_TOOL_KW: dict[str, Any] = {"structured_output": False}

#: MCP tool-wide hints. See docs/conventions/mcp-authoring.md.
_VERB_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "get": ToolAnnotations(readOnlyHint=True),
    "search": ToolAnnotations(readOnlyHint=True),
    "put": ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    "edit": ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    "delete": ToolAnnotations(readOnlyHint=False, destructiveHint=True),
    "tag": ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    "link": ToolAnnotations(readOnlyHint=False, destructiveHint=False),
}


_PYDANTIC_ERROR_TYPES = frozenset(get_args(ErrorType))
# Logging uses co_filename, whose spelling may retain a symlinked install path.
_SDK_SESSION_PATH = mcp_shared_session.BaseSession._receive_loop.__code__.co_filename


def _mask_protocol_secrets(text: str) -> str:
    # Personal bearer values have a known prefix; even a low-entropy token
    # must be masked when the general credential heuristic does not match.
    text = re.sub(
        rf"\b{re.escape(mcp_identity.TOKEN_PREFIX)}[A-Za-z0-9_-]+"
        rf"|\b{re.escape(mcp_identity.CAP_TOKEN_PREFIX)}[A-Za-z0-9_-]+",
        "[redacted]",
        text,
    )
    return mask_secrets(text, warn=False)


def _strip_protocol_input_values(text: str) -> str:
    return re.sub(r", input_value=[^\n]*", "]", text)


def _protocol_validation_text(error: ValidationError) -> str:
    """Render locations and safe diagnostics without reconstructing validators."""
    errors = error.errors(include_input=False, include_context=False, include_url=False)
    lines = [f"{len(errors)} validation errors for {error.title}"]
    for detail in errors:
        kind = detail["type"]
        location = ".".join(str(part) for part in detail["loc"])
        # Validators can interpolate input into their messages. Discriminated
        # unions also embed the supplied tag in union_tag_invalid's message.
        message = (
            detail["msg"]
            if kind in _PYDANTIC_ERROR_TYPES
            and kind not in {"value_error", "assertion_error", "union_tag_invalid"}
            else "[redacted]"
        )
        lines.append(f"{location}\n  {message} [type={kind}]")
    return "\n".join(lines)


def _protocol_exception_trace(exc: BaseException) -> traceback.TracebackException:
    """Keep exception diagnostics, excluding Pydantic's client input fields."""
    trace = traceback.TracebackException.from_exception(exc)

    def redact(
        item: traceback.TracebackException, error: BaseException
    ) -> traceback.TracebackException:
        if isinstance(error, ValidationError):
            # Python 3.12 and 3.13 TracebackException capture the supplied
            # value's str separately from exc_type. A plain text carrier keeps
            # ValidationError's class and stack without rebuilding custom errors.
            safe = Exception(_protocol_validation_text(error))
            clean = traceback.TracebackException(type(error), safe, error.__traceback__)
            clean.__cause__ = item.__cause__
            clean.__context__ = item.__context__
            clean.__suppress_context__ = item.__suppress_context__
            item = clean
        if item.__cause__ is not None and error.__cause__ is not None:
            item.__cause__ = redact(item.__cause__, error.__cause__)
        if item.__context__ is not None and error.__context__ is not None:
            item.__context__ = redact(item.__context__, error.__context__)
        if item.exceptions is not None and isinstance(error, BaseExceptionGroup):
            item.exceptions = [
                redact(child, child_error)
                for child, child_error in zip(
                    item.exceptions, error.exceptions, strict=True
                )
            ]
        return item

    return redact(trace, exc)


class _ProtocolPayloadFilter(logging.Filter):
    """Keep SDK wire bodies and SSE chunks private without hiding errors.

    These protocol loggers can format raw client input and full tool
    results before our dispatcher has an opportunity to redact them.
    Filtering is independent of an ambient owner: transport tasks outlive
    request contexts, and denied anonymous private-kind calls are private too.
    SDK session validation warnings keep only their summary: even Pydantic
    locations contain client dictionary keys and can forge log lines.
    Application logger levels and diagnostics are unaffected.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        safe_message = ""
        try:
            if record.levelno <= logging.DEBUG:
                return False
            safe_message = self._message(record)
            record.msg = safe_message
            record.args = ()
            if record.exc_info and record.exc_info[1] is not None:
                record.exc_text = "".join(
                    _protocol_exception_trace(record.exc_info[1]).format()
                ).rstrip()
            if record.exc_text:
                record.exc_text = _mask_protocol_secrets(
                    _strip_protocol_input_values(record.exc_text)
                )
            if record.stack_info:
                record.stack_info = _mask_protocol_secrets(record.stack_info)
            # Stock Formatter appends exc_text without exc_info; RichHandler and
            # the DB handler must not rebuild the original, unsafe traceback.
            record.exc_info = None
            return True
        except Exception:
            # Never emit a partially sanitized record, nor break the application
            # while reporting its error. Only retain a fully sanitized message;
            # do not stringify the failed exception or retry a failing scrubber.
            error_type = (
                type(record.exc_info[1]).__name__
                if record.exc_info and record.exc_info[1] is not None
                else "Exception"
            )
            prefix = f"{safe_message}: " if safe_message else ""
            record.msg = f"{prefix}{error_type} (details unavailable)"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            return True

    def _message(self, record: logging.LogRecord) -> str:
        # MCP 1.30 also interpolates client-controlled values before logging:
        # SSE's invalid/unknown session query and lowlevel's stream exception.
        # The latter receives SSE ValidationError (or HTTP's Exception(err));
        # remove only Pydantic input fields, leaving other error text intact.
        message = str(record.msg)
        if record.args:

            def safe_arg(value: Any) -> Any:
                return value if type(value) in (int, float, bool) else "[redacted]"

            args = (
                {key: safe_arg(value) for key, value in record.args.items()}
                if isinstance(record.args, dict)
                else tuple(safe_arg(value) for value in record.args)
            )
            try:
                message = message % args
            except Exception:
                pass  # Keep the format string when placeholders do not match.
        for prefix in (
            "Received invalid session ID: ",
            "Could not find session for ID: ",
            "Created new transport with session ID: ",
            "Terminating session: ",
        ):
            if message.startswith(prefix):
                message = prefix + "[redacted]"
                break
        message = re.sub(
            r"^Session .+ (idle timeout|crashed)$", r"Session [redacted] \1", message
        )
        # Lowlevel stream errors and shared/session.py's root warnings already
        # contain rendered Pydantic errors. Notifications append the full body.
        message = message.partition("Message was:")[0]
        if record.pathname == _SDK_SESSION_PATH and re.search(
            r"\b\d+ validation errors? for ", message
        ):
            # The SDK model title and count are static diagnostics. Everything
            # after that first line can include client keys, not just values.
            message = message.splitlines()[0]
        message = _strip_protocol_input_values(message)
        # shared/session.py also preformats a client-supplied response ID.
        if message.startswith("Response ID ") and message.endswith(
            " cannot be normalized to match pending requests"
        ):
            message = (
                "Response ID [redacted] cannot be normalized to match pending requests"
            )
        return _mask_protocol_secrets(message)


_PROTOCOL_PAYLOAD_FILTER = _ProtocolPayloadFilter()


class _ProtocolSessionFilter(logging.Filter):
    """SDK shared/session.py uses root logging; match its exact source only."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.pathname != _SDK_SESSION_PATH:
            return True
        return _PROTOCOL_PAYLOAD_FILTER.filter(record)


_PROTOCOL_SESSION_FILTER = _ProtocolSessionFilter()


def _install_protocol_payload_filters() -> None:
    """Install narrow wire-log filters, without changing any logger level."""
    for name in (
        "mcp.server.sse",
        "mcp.server.streamable_http",
        "mcp.server.streamable_http_manager",
        "mcp.server.lowlevel.server",
        "sse_starlette.sse",
    ):
        logging.getLogger(name).addFilter(_PROTOCOL_PAYLOAD_FILTER)
    logging.getLogger().addFilter(_PROTOCOL_SESSION_FILTER)


_install_protocol_payload_filters()


_MCP_NAME = "precis-mcp"
_MCP_TITLE = "Precis"


def _install_once_per_connection_instructions() -> None:
    """Send ``serverInfo.instructions`` only on a session's first ``initialize``.

    gr632443: the SDK's ``ServerSession._received_request`` answers EVERY
    ``initialize`` on a live session from ``_init_options`` — including a
    mid-session re-initialize on the same connection, which the client
    renders as the ~250-token banner riding the next ordinary tool result.
    The block is bootstrap metadata, not a per-call trailer: once the
    first response is answered we drop it from that session's options, so
    a re-initialize replies ``instructions=None`` (spec ``str | None``).
    A failed response leaves it in place so a retry still gets it.
    ``create_initialization_options()`` rebuilds the options per
    ``Server.run`` — per connection on every transport — so a genuinely
    new connection still gets the banner once.
    """
    from mcp.server.session import ServerSession
    from mcp.types import InitializeRequest, InitializeResult, ServerResult

    if getattr(ServerSession._received_request, "_precis_instructions_once", False):
        return
    original = ServerSession._received_request

    async def _received_request(self: Any, responder: Any) -> None:
        if not isinstance(responder.request.root, InitializeRequest):
            await original(self, responder)
            return
        if not getattr(self, "_precis_initialized", False):
            transport = getattr(responder.message_metadata, "request_context", None)
            user = await _startup_user(getattr(transport, "scope", {}))
            if user is not None:
                self._init_options.instructions = _authenticated_instructions(
                    user, self._init_options.instructions
                )
        if self._init_options.server_name == _MCP_NAME:
            respond = responder.respond

            async def respond_with_title(response: ServerResult | ErrorData) -> None:
                if isinstance(response, ServerResult) and isinstance(
                    response.root, InitializeResult
                ):
                    response.root.serverInfo.title = _MCP_TITLE
                await respond(response)

            # The SDK builds serverInfo inside this handler on every transport.
            # Decorate its reply so the SDK still owns initialization.
            responder.respond = respond_with_title
            try:
                await original(self, responder)
            finally:
                del responder.respond
        else:
            await original(self, responder)
        self._precis_initialized = True
        self._init_options.instructions = None

    # ``setattr`` sidesteps method-assign/attr-defined without a
    # ``type: ignore`` — the ratchet counts those (test_type_ignore_ratchet).
    setattr(_received_request, "_precis_instructions_once", True)
    setattr(ServerSession, "_received_request", _received_request)


_install_once_per_connection_instructions()


# ---------------------------------------------------------------------------
# Off-loading sync tool dispatch to worker threads (gr330541)
# ---------------------------------------------------------------------------

#: ``PRECIS_MCP_TOOL_CONCURRENCY`` — how many tool-dispatch worker threads
#: may run concurrently. A separate, tighter cap than anyio's own
#: to-thread limiter (default ~40): without one, a burst of concurrent
#: calls could open more DB connections than the store's pool allows
#: (``precis.store.pool.resolved_pool_max_size()`` — ``DEFAULT_POOL_MAX_SIZE``
#: = 10 unless ``PRECIS_DB_POOL_MAX_SIZE`` raises it) and start blocking
#: on ``pool.connection()`` instead of just queuing here. Kept well under
#: that ceiling so the pool — not this semaphore — stays the binding
#: constraint only under genuinely pathological fan-out.
#:
#: **Scoped to the PROCESS, not the session.** Under stdio that makes it
#: a per-caller budget; on the shared streamable-http server it is one
#: budget for every attached session — so the shared deployment raises it
#: in step with the pool rather than running the default. Waiting calls
#: are served round-robin by session (:class:`_FairSemaphore`), so one
#: session's burst cannot make another session's call wait behind it.
#: ``tests/test_mcp_session_concurrency.py`` pins the scope and the order.
_TOOL_CONCURRENCY_ENV = "PRECIS_MCP_TOOL_CONCURRENCY"
_DEFAULT_TOOL_CONCURRENCY = 4

#: ``PRECIS_MCP_QUEUE_WAIT_S`` — the longest a call waits for a dispatch
#: slot before it is refused unrun (gr648196). With every slot held by slow
#: calls, a queued call used to wait silently until the client gave up with
#: "server isn't responding", leaving a write in doubt (it later ran or was
#: dropped on cancel). A refusal before the body starts is unambiguous:
#: nothing was written, and the text says how to check health — plus a
#: ``retry_after_s`` back-off (gr677857: a wave of refused agents used to
#: have nothing to wait on but a guess). Each refusal is stamped in
#: ``calllat`` so ``precis-status``'s ``dispatch_slots`` row can show the
#: ceiling binding. ``0`` disables the bound.
#:
#: Post-land forensics on the incident itself (td649481): gr648196's two
#: timed-out calls never reached dispatch — neither left a ``tool_calls``
#: row, the put committed nothing, and co-server sessions kept dispatching
#: at ordinary latency through the whole window — so the stall sat in the
#: request path *before* the semaphore, not in a saturated queue. This
#: bound still covers the failure class; ``_DetachedCall`` below covers
#: the post-dispatch half.
_QUEUE_WAIT_ENV = "PRECIS_MCP_QUEUE_WAIT_S"
_DEFAULT_QUEUE_WAIT_S = 45.0


class _FairSemaphore:
    """A counting semaphore that hands freed permits out round-robin by key.

    The key is the MCP session. Plain FIFO lets one session that fires 30
    calls queue all 30 ahead of another session's single read; here a freed
    permit goes to the next *session* with a waiter, and that session's own
    calls keep their FIFO order. With one session it behaves exactly like
    ``anyio.Semaphore``, so stdio callers see no change. It is
    work-conserving: no permit sits idle while anyone waits.

    Every method runs on the event-loop thread (the ``_offload_sync``
    wrapper acquires and releases there, never in the worker thread), so
    no lock is needed.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._free = limit
        self._waiters: dict[object, collections.deque[anyio.Event]] = {}

    @property
    def limit(self) -> int:
        """The permit count this semaphore was built with."""
        return self._limit

    def queued(self) -> int:
        """Calls currently waiting for a permit.

        Written by the event-loop thread, read by ``precis-status`` from a
        worker thread: the count can be a beat stale and the dict scan
        can — rarely — lose the iteration race; the status seam treats a
        failure as "row unavailable", never a crash.
        """
        return sum(len(q) for q in self._waiters.values())

    async def acquire(self, key: object) -> None:
        """Take a permit for ``key``, waiting for its round-robin turn."""
        # A released permit goes straight to a waiter, so free > 0 implies
        # nobody is waiting.
        if self._free > 0:
            self._free -= 1
            return
        event = anyio.Event()
        queue = self._waiters.setdefault(key, collections.deque())
        queue.append(event)
        try:
            await event.wait()
        except BaseException:
            if event.is_set():
                # Cancelled after release() handed this call the permit.
                self.release(key)
            else:
                queue.remove(event)
                if not queue:
                    del self._waiters[key]
            raise

    def release(self, releaser: object) -> None:
        """Hand ``releaser``'s permit to the next session in turn, or free it."""
        if not self._waiters:
            self._free += 1
            return
        # dicts keep insertion order: the first key is the session whose
        # turn it is; re-inserting a key sends it to the back. The session
        # giving the permit back yields its turn when another one waits.
        key = next(iter(self._waiters))
        if key == releaser and len(self._waiters) > 1:
            self._waiters[key] = self._waiters.pop(key)
            key = next(iter(self._waiters))
        queue = self._waiters.pop(key)
        event = queue.popleft()
        if queue:
            self._waiters[key] = queue
        event.set()


_tool_semaphore: _FairSemaphore | None = None


def _tool_concurrency_limit() -> int:
    """Resolve ``PRECIS_MCP_TOOL_CONCURRENCY``, defaulting on bad input."""
    raw = os.environ.get(_TOOL_CONCURRENCY_ENV)
    if not raw:
        return _DEFAULT_TOOL_CONCURRENCY
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_TOOL_CONCURRENCY
    return value if value > 0 else _DEFAULT_TOOL_CONCURRENCY


def _queue_wait_limit_s() -> float | None:
    """Resolve ``PRECIS_MCP_QUEUE_WAIT_S``; ``None`` means unbounded."""
    raw = os.environ.get(_QUEUE_WAIT_ENV)
    if not raw:
        return _DEFAULT_QUEUE_WAIT_S
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_QUEUE_WAIT_S
    return value if value > 0 else None


#: ``PRECIS_MCP_PROFILE``: which tool surface this process serves. ``dispatch``
#: (default) is the four mcp-dispatch tools (``get search create destroy``),
#: ``typed`` the seven verb tools, ``command`` the single ``precis`` tool.
#: Read when a tool is registered or a request is judged; the env var must be
#: set before ``precis serve`` imports this module.
_MCP_PROFILE_ENV = "PRECIS_MCP_PROFILE"

#: The surface served when the variable is unset. The skills, hints and docs
#: are written in this form. ``precis.utils.claude_agent`` carries the same
#: literal (it must not import this module); a test holds the two equal.
_DEFAULT_MCP_PROFILE = "dispatch"


def _mcp_profile() -> str:
    return os.environ.get(_MCP_PROFILE_ENV, _DEFAULT_MCP_PROFILE)


def _dispatch_profile() -> bool:
    return _mcp_profile() == "dispatch"


def _call_text(old: str, verb: str, kind: str | None, /, **params: Any) -> str:
    """A call shown to the model: ``old`` as written under the ``typed`` and
    ``command`` profiles, the ``render_verb`` form under ``dispatch``."""
    if _dispatch_profile():
        return render_verb(verb, kind, **params)
    return old


#: ``hub.loadabilities`` of the runtime this process serves over MCP, bound
#: by :func:`_apply_instructions` when the transport's instructions are built
#: from it; ``None`` before (an in-process caller, a test).
_SERVED_VERDICTS: Any = None


def _live_verdicts() -> Any:
    """The served runtime's verdicts (:data:`_SERVED_VERDICTS`), or ``None``.

    Bound once at serve time rather than read off whatever runtime the
    process happens to hold, so a text decided here follows the runtime the
    transport announced in its instructions."""
    return _SERVED_VERDICTS


def _skill_served(verdicts: Any = None) -> bool:
    """Whether a text may point at ``skill/get``: the one check,
    :func:`precis.startup_skills.skill_kind_reason`, on ``verdicts`` or on
    the live runtime's."""
    from precis.startup_skills import skill_kind_reason

    if verdicts is None:
        verdicts = _live_verdicts()
    return skill_kind_reason(verdicts) is None


def _queue_timeout_message(verb: str, waited_s: float) -> str:
    """The refusal for a call that never got a dispatch slot.

    ``retry_after_s`` is the back-off the caller asked for in gr677857 —
    the median recent call duration clamped to 5..30 s
    (:func:`calllat.retry_after_s`), so a dozen agents refused together
    wait a computed beat instead of stampeding back at once.
    """
    health = (
        _call_text(
            'get {"path": "skill/get", "id": "precis-status"}',
            "get",
            "skill",
            id="precis-status",
        )
        + " shows server health; "
        if _skill_served()
        else ""
    )
    return (
        f"[error:Upstream] the server is busy: this {verb} waited "
        f"{waited_s:.0f}s for a free worker slot and was NOT run — "
        "nothing was written\n"
        f"  next: retry the call after retry_after_s={calllat.retry_after_s()} "
        "seconds; " + health + "if it keeps failing, file a gripe naming it"
    )


def _get_tool_semaphore() -> _FairSemaphore:
    """Return the module-level tool-dispatch semaphore, building it lazily.

    Lazy so a test can set ``PRECIS_MCP_TOOL_CONCURRENCY`` before the
    first tool call and have it take effect. It holds no event-loop
    state between calls (each waiter makes its own ``anyio.Event``), so
    one instance serves any loop.
    """
    global _tool_semaphore
    if _tool_semaphore is None:
        _tool_semaphore = _FairSemaphore(_tool_concurrency_limit())
    return _tool_semaphore


def _calling_session() -> object:
    """The MCP session of the request being served, or ``None`` outside one."""
    ctx = request_ctx.get(None)
    return None if ctx is None else ctx.session


#: Verbs that can never write. Abandoning one is noise; every other tool
#: name (the write verbs, ``precis`` under the command profile, anything
#: registered later) is treated as write-capable — a "may have written"
#: line that turns out false costs nothing next to a silently dropped
#: write (gr648196).
_READ_ONLY_VERBS = frozenset({"get", "search"})


class _DetachedCall:
    """Track one dispatched body that can outlive its cancelled caller.

    ``abandon_on_cancel=True`` returns the awaiting task while the OS
    thread keeps running the real body. The queue bound
    (``PRECIS_MCP_QUEUE_WAIT_S``) covers only the wait *for* a slot; once
    a body has one, nothing else observes its thread — a cancelled write
    used to land or fail with no record of either (gr648196's put left
    neither a commit nor a ledger row, and "did it land?" was
    unanswerable). The awaiting task calls :meth:`abandon` when its await
    is dropped; the worker runs the body through :meth:`track`, which
    reports the terminal outcome when the call was marked abandoned.
    """

    __slots__ = ("_kind", "_verb", "cancelled")

    def __init__(self, verb: str, kind: object) -> None:
        self._verb = verb
        self._kind = kind if isinstance(kind, str) and kind else "-"
        # Written on the event-loop thread, read on the worker thread:
        # an Event, not a bare flag, for a real happens-before edge.
        self.cancelled = threading.Event()

    def track(self, call: Callable[[], Any]) -> Callable[[], Any]:
        """Return the worker-thread body that reports an abandoned exit."""

        def body() -> Any:
            try:
                result = call()
            except BaseException as exc:
                self._finish(f"raised {type(exc).__name__}")
                raise
            if isinstance(result, str) and result.startswith("[error"):
                self._finish("returned an error result")
            else:
                self._finish("ok")
            return result

        return body

    def _finish(self, outcome: str) -> None:
        """Log how a body that outlived its caller ended (once, at exit)."""
        if not self.cancelled.is_set():
            return
        log.warning(
            "detached %s kind=%s finished after its caller cancelled: %s",
            self._verb,
            self._kind,
            outcome,
        )

    def abandon(self, exc: BaseException) -> None:
        """Mark the caller dropped; no-op unless ``exc`` is cancellation."""
        if not isinstance(exc, anyio.get_cancelled_exc_class()):
            return
        self.cancelled.set()
        if self._verb in _READ_ONLY_VERBS:
            log.info(
                "%s kind=%s cancelled after dispatch; its worker-thread "
                "body may still run and its outcome is logged when it exits",
                self._verb,
                self._kind,
            )
        else:
            health = (
                ', and get {"path": "skill/get", "id": "precis-status"} '
                "shows server health"
                if _skill_served()
                else ""
            )
            log.warning(
                "%s kind=%s cancelled after dispatch; its worker-thread "
                "body may still run to completion and a write may commit "
                "— the outcome is logged when it exits, the tool_calls "
                "ledger records a commit%s",
                self._verb,
                self._kind,
                health,
            )


def _offload_sync(
    fn: Callable[..., Any], *, semaphore: anyio.Semaphore | None = None
) -> Callable[..., Any]:
    """Wrap a sync tool callable so FastMCP dispatches it off the event loop.

    FastMCP 1.28.1 invokes a registered sync tool in-line
    (``FuncMetadata.call_fn_with_arg_validation`` does plain ``fn(**args)``
    when ``is_async`` is False) on the single asyncio event-loop thread
    shared by every concurrent MCP request in the session. This wraps
    ``fn`` in an ``async def`` that runs the real call via
    :func:`anyio.to_thread.run_sync`, gated by
    :data:`_TOOL_CONCURRENCY_ENV` so an unbounded burst can't outrun the
    store's connection pool — see the module docstring for why this lives
    at our own registration seam instead of a library patch.

    **Schema preservation is the whole trick.** FastMCP builds the wire
    ``inputSchema`` and the pydantic validation model
    (``Tool.fn_metadata.arg_model``) from ``inspect.signature(fn,
    eval_str=True)`` — a naive ``async def wrapper(**kwargs)`` would
    have no parameters of its own and would erase every declared
    argument. Two things keep the introspected shape byte-identical:

    - ``functools.wraps(fn)`` copies ``__name__``/``__qualname__``/
      ``__doc__``/``__annotations__``/``__dict__``/``__module__`` — the
      pydantic arg-model class name (``f"{fn.__name__}Arguments"``,
      which can leak into the schema's ``title``) and the tool's
      docstring-derived description both need the *original*
      function's identity, not the wrapper's.
    - ``wrapper.__signature__ = inspect.signature(fn, eval_str=True)``
      is set explicitly. ``inspect.signature`` checks for a
      ``__signature__`` attribute before anything else and returns it
      verbatim (no further ``eval_str`` resolution needed — it was
      already resolved against ``fn``'s own module globals when we
      built it here), so FastMCP's own ``inspect.signature(wrapper,
      eval_str=True)`` call in ``func_metadata`` sees exactly ``fn``'s
      parameters, defaults and annotations.

    ``is_async`` detection (``inspect.iscoroutinefunction``) looks at
    the wrapper's actual code object, not ``__signature__`` — since
    ``wrapper`` really is ``async def``, FastMCP correctly ``await``s
    it, which is what puts the ``to_thread`` offload (and the semaphore
    acquire around it) on the request path at all.

    ``tests/test_text_coercion_schema.py`` / ``tests/test_edit_schema.py``
    pin the resulting wire schema for ``put``/``edit`` against the
    *wrapped* registration this function feeds — they stay green only if
    the preservation above is exact.
    """
    sig = inspect.signature(fn, eval_str=True)
    # A function that declares ``verb`` names, per call, the legacy verb its
    # request stands for (the dispatch host's ``create`` is a put, an edit,
    # a tag or a link). One that does not declare it never reads a ``verb``
    # kwarg as a label, so a client cannot choose what the log says.
    labels_verb = "verb" in sig.parameters

    def verb_of(kwargs: dict[str, Any]) -> str:
        named = kwargs.get("verb") if labels_verb else None
        return named if isinstance(named, str) and named else verb

    async def run(kwargs: dict[str, Any]) -> Any:
        # Count this call as in-flight for the whole time it can still
        # produce a result, so a watchdog bounce (checkout swapped under
        # a shared long-lived server) drains dispatch instead of failing
        # every session mid-call — precis.inflight, and see its docstring
        # for why this is a threading counter and not the semaphore.
        ticket = inflight.enter()
        detached = _DetachedCall(verb_of(kwargs), kwargs.get("kind"))
        try:
            # abandon_on_cancel=True: a cancelled/dropped MCP request must
            # not pin its awaiting task (and the whole session's recovery)
            # to the worker thread's completion — gr337045's server death:
            # with the default False, one long CPU-bound tool call was
            # architecturally unstoppable short of killing the process.
            # The OS thread still runs to completion in the background
            # (anyio can't kill it), releasing the semaphore early — the
            # residual thread count stays bounded by anyio's default
            # thread limiter. ``detached`` makes that background run
            # observable: once the caller is gone the worker is the only
            # place the body's outcome exists, so the tracked body
            # reports it (gr648196).
            # A session tool call has a person (or agent) waiting on it:
            # its LLM calls are ``interactive`` for the quota taper
            # (gr347551). to_thread copies the context, so the scope rides
            # into the worker thread.
            with work_class_scope(WorkClass.INTERACTIVE):
                return await anyio.to_thread.run_sync(
                    detached.track(functools.partial(fn, **kwargs)),
                    abandon_on_cancel=True,
                )
        except BaseException as exc:
            # A dropped request: mark it so the still-running body's exit
            # gets reported instead of vanishing. No-op for any other
            # failure — a handler fault is reported to the caller.
            detached.abandon(exc)
            raise
        finally:
            # abandon_on_cancel means a cancelled request returns here
            # while the OS thread keeps running. Releasing the count with
            # the awaiting task (not the thread) is deliberate and matches
            # the semaphore: a dropped request is nobody's result to
            # protect, so it must not hold a bounce open.
            inflight.leave(ticket)

    verb = getattr(fn, "__name__", "?")

    async def timed(kwargs: dict[str, Any], t0: float, waited_ms: float) -> Any:
        # gr479849: duration is what the caller waited (queue + run). Names,
        # outcome and result size only — never argument text.
        outcome, size = "ok", None
        try:
            result = await run(kwargs)
        except BaseException as exc:
            # A dropped caller is not a handler fault: "abandoned" keeps
            # the two apart in the calllat log, which is what makes the
            # next gr648196-style incident diagnosable from it alone.
            outcome = (
                "abandoned"
                if isinstance(exc, anyio.get_cancelled_exc_class())
                else "exception"
            )
            raise
        else:
            if isinstance(result, str):
                size = len(result)
                if result.startswith("[error"):
                    outcome = "error"
            return result
        finally:
            calllat.record(
                verb_of(kwargs),
                kwargs.get("kind"),
                kwargs.get("view") or kwargs.get("mode"),
                outcome=outcome,
                duration_ms=(time.monotonic() - t0) * 1000,
                wait_ms=waited_ms,
                size=size,
            )

    @functools.wraps(fn)
    async def wrapper(**kwargs: Any) -> Any:
        t0 = time.monotonic()
        if semaphore is not None:
            async with semaphore:
                return await timed(kwargs, t0, (time.monotonic() - t0) * 1000)
        fair = _get_tool_semaphore()
        session = _calling_session()
        limit = _queue_wait_limit_s()
        try:
            if limit is None:
                await fair.acquire(session)
            else:
                with anyio.fail_after(limit):
                    await fair.acquire(session)
        except TimeoutError:
            # Never reached the worker thread: the call did not run.
            waited = time.monotonic() - t0
            calllat.record(
                verb_of(kwargs),
                kwargs.get("kind"),
                kwargs.get("view") or kwargs.get("mode"),
                outcome="error",
                duration_ms=waited * 1000,
                wait_ms=waited * 1000,
                size=None,
            )
            calllat.record_refusal()
            return _queue_timeout_message(verb_of(kwargs), waited)
        except BaseException as exc:
            # A caller that gives up *while queued* is the other half of
            # the same incident shape: it never dispatched, so it leaves
            # no tool_calls row — the calllat line is the only record
            # that the wait itself killed it.
            if isinstance(exc, anyio.get_cancelled_exc_class()):
                waited = time.monotonic() - t0
                calllat.record(
                    verb_of(kwargs),
                    kwargs.get("kind"),
                    kwargs.get("view") or kwargs.get("mode"),
                    outcome="abandoned",
                    duration_ms=waited * 1000,
                    wait_ms=waited * 1000,
                    size=None,
                )
            raise
        try:
            return await timed(kwargs, t0, (time.monotonic() - t0) * 1000)
        finally:
            fair.release(session)

    wrapper.__signature__ = sig  # type: ignore[attr-defined]
    return wrapper


_VOICE_GUIDANCE = (
    'Talking by voice? get {"path": "skill/get", "id": "precis-voice-chat-help"}.'
)


_INSTRUCTIONS = (
    "precis: verbs get/search/put/edit/delete/tag/link; kind= discriminator. "
    'Overview: get {"path": "skill/get", "id": "precis-overview"}. '
    'Discover: search {"t": "skill", "queries": ["<goal in your own words>", "<rephrase it>"]}'
    ' | get {"path": "skill/get", "id": "toc"}. '
    'Gripe: create {"path": "gripe/put", "text": "<command + expected + actual>"} — file '
    "the moment a call or a skill misbehaves, no asking first. "
    'Conduct: get {"path": "skill/get", "id": "soul"}. '
    'Build/sha/DB: get {"path": "skill/get", "id": "precis-status"}.\n'
    f"{_VOICE_GUIDANCE}"
)


#: :data:`_INSTRUCTIONS` when the skill kind is not served: no line points at
#: it, and the ``Kinds unavailable:`` line appended after names the reason.
_INSTRUCTIONS_NO_SKILL = (
    "precis: verbs get/search/put/edit/delete/tag/link; kind= discriminator. "
    'Gripe: create {"path": "gripe/put", "text": "<command + expected + actual>"} — file '
    "the moment a call misbehaves, no asking first. "
    "The how-to guides (the skill kind) are not served here."
)


def _voice_guidance(verdicts: Any = None) -> str:
    """The voice line, in the active profile's call form; empty when the
    skill kind is not served (``verdicts``, else the live runtime's)."""
    if not _skill_served(verdicts):
        return ""
    return dispatch_texts.VOICE_GUIDANCE if _dispatch_profile() else _VOICE_GUIDANCE


def _core_instructions(verdicts: Any = None) -> str:
    """The static instructions of the active profile, without the skill
    pointers when the skill kind is not served (``verdicts``, else the
    live runtime's)."""
    if verdicts is None:
        verdicts = _live_verdicts()
    if _dispatch_profile():
        return dispatch_texts.instructions(verdicts)
    return _INSTRUCTIONS if _skill_served(verdicts) else _INSTRUCTIONS_NO_SKILL


# A middleware stamp carries the account store to the SDK initialize hook,
# which runs before FastMCP creates a tool RequestContext.
_STARTUP_STORE = "precis.startup_account_store"


async def _startup_user(scope: dict[str, Any]) -> WebUser | None:
    from precis.mcp_identity import SCOPE_OAUTH_IDENTITY, SCOPE_USER_ID

    store = scope.get(_STARTUP_STORE)
    oauth = scope.get(SCOPE_OAUTH_IDENTITY)
    user_id = oauth.user_id if oauth is not None else scope.get(SCOPE_USER_ID)
    if store is None or user_id is None:
        return None
    try:
        user: WebUser | None = await anyio.to_thread.run_sync(
            store.get_web_user_by_id, user_id
        )
    except Exception as exc:
        log.warning("MCP startup account lookup failed (%s)", type(exc).__name__)
        return None
    return user if user is not None and user.enabled else None


def _authenticated_instructions(user: WebUser, generic: str | None) -> str:
    from precis.key_memory import instructions

    identity = instructions(user)
    if user.is_developer:
        return f"{identity}\n\n{generic or _core_instructions()}"
    verdicts = _live_verdicts()
    if _dispatch_profile():
        return f"{identity}\n\n{dispatch_texts.restricted_instructions(verdicts)}"
    if not _skill_served(verdicts):
        from precis.startup_skills import skill_kind_reason

        return (
            f"{identity}\n\n"
            "precis: verbs get/search/put/edit/delete/tag/link, subject to the "
            "connection's permissions. The how-to guides are not served here "
            f"(skill: {skill_kind_reason(verdicts)}). If a call misbehaves, file "
            "a gripe quietly with "
            'create {"path": "gripe/put", "text": "<command + expected + actual>"} '
            "when permitted. Tell the user what failed and mention gripes or "
            "maintainer work only if they ask."
        )
    return (
        f"{identity}\n\n"
        "precis: verbs get/search/put/edit/delete/tag/link, subject to the "
        'connection\'s permissions. Overview: get {"path": "skill/get", "id": "precis-overview"}. '
        'Find skills with search {"t": "skill", "q": "<the task>"}. '
        "If a call or skill misbehaves, file a gripe quietly with "
        'create {"path": "gripe/put", "text": "<command + expected + actual>"} when permitted. '
        "Tell the user what failed and mention gripes or maintainer work only "
        f"if they ask.\n{_VOICE_GUIDANCE}"
    )


# Sanity check the instructions actually advertise every verb. The MCP
# critic flagged ``put, put`` as a silent typo that hid a verb from
# every caller relying on serverInfo.instructions; an assertion here
# catches future regressions at import time.
assert all(
    v in _INSTRUCTIONS
    for v in ("get", "search", "put", "edit", "delete", "tag", "link")
), "_INSTRUCTIONS must list every agent-facing verb"


# File-rooted kinds and their extensions. Used by the instructions
# composer to count files in ``PRECIS_ROOT`` so an MCP client sees
# *"Editable sandbox (3 markdown, 1 plaintext, 1 tex)"* on connect
# instead of a kind-agnostic verb blurb. (MCP critic MAJOR-C — cold-
# start discoverability: tool descriptions don't reveal that
# ``PRECIS_ROOT`` exists or that ``get(kind='markdown')`` lists it.)
_FILE_KIND_EXTS: dict[str, frozenset[str]] = {
    "markdown": frozenset({".md"}),
    "plaintext": frozenset({".txt", ".log"}),
    "tex": frozenset({".tex"}),
}


#: Wall-clock budget for the boot-time ``PRECIS_ROOT`` file count. The
#: count runs on the main thread *before* the MCP handshake, so it eats
#: directly into the client's connect timeout (Claude Code: 30 s). The
#: dev-stdio launcher mounts all of ``~/work`` (hundreds of thousands of
#: files over a Docker bind mount), which took ~20 s per boot and pushed
#: the ``initialize`` reply past the timeout — the server "never came
#: up". Past the budget the walk stops and the preamble reports lower
#: bounds (``≥N``) instead of exact counts.
#:
#: Shared with the listing walk in ``precis.handlers.plaintext`` (see
#: :mod:`precis.utils.walk_budget`) — one budget constant, so the boot
#: preamble's counts and ``get(kind='markdown')``'s listing agree on
#: how much of the tree "large" means.
_FILE_COUNT_BUDGET_S: float = FILE_WALK_BUDGET_S


def _file_kind_counts(
    root: str, kinds: list[str], *, budget_s: float | None = None
) -> tuple[dict[str, int], bool]:
    """One ``os.walk`` over ``root`` counting files per file-rooted kind.

    ``kinds`` is the subset of :data:`_FILE_KIND_EXTS` actually registered
    in the current build — a kind absent from the runtime hub (e.g.
    ``tex`` on a build that never registered it) is left out of the
    tally. Every listed kind appears in the return value, possibly with
    ``0`` so callers can distinguish *"registered but empty"* from
    *"not registered"*.

    Returns ``(counts, truncated)``. The walk is bounded by ``budget_s``
    (default :data:`_FILE_COUNT_BUDGET_S`) of wall clock, checked once
    per directory; when the budget trips, ``truncated`` is ``True`` and
    every count is a lower bound. No pruning — the file-rooted handlers
    walk the whole tree too, so a pruned count would disagree with what
    ``get {"path": "markdown/get"}`` actually lists.
    """
    counts: dict[str, int] = {k: 0 for k in kinds}
    if not counts:
        return counts, False
    ext_to_kind: dict[str, str] = {
        ext: kind for kind in kinds for ext in _FILE_KIND_EXTS.get(kind, ())
    }
    root_path = Path(root)
    if not root_path.is_dir():
        return counts, False
    budget = _FILE_COUNT_BUDGET_S if budget_s is None else budget_s
    deadline = time.monotonic() + budget
    for seen_dirs, (_dirpath, _dirnames, files) in enumerate(os.walk(root_path)):
        # ``>=`` not ``>``: Windows' monotonic clock ticks at ~15 ms, so a
        # zero budget would otherwise never trip on the first directory.
        if time.monotonic() >= deadline:
            log.warning(
                "PRECIS_ROOT file count hit the %.1fs boot budget after %d "
                "director(ies) under %s; preamble reports lower bounds",
                budget,
                seen_dirs,
                root,
            )
            return counts, True
        for name in files:
            kind = ext_to_kind.get(Path(name).suffix.lower())
            if kind is not None:
                counts[kind] += 1
    return counts, False


def _startup_skills_banner(runtime: PrecisRuntime) -> str:
    """Render the ``PRECIS_STARTUP_SKILLS`` notice (or empty string).

    Wraps :mod:`precis.startup_skills` so the server module owns the
    config-to-banner translation and `_build_instructions` stays
    declarative. Returns ``""`` when the env var is unset / empty
    and no errors occurred — the design's "zero unconditional bytes
    paid by operators who don't opt in" guarantee.
    """
    from precis import startup_skills

    config = runtime.config
    raw = getattr(config, "startup_skills", None)
    slugs = startup_skills.parse(raw)
    if not slugs:
        return ""
    verdicts = getattr(runtime.hub, "loadabilities", None) or {}
    if not _skill_served(verdicts):
        # No pinned skill can be read; the ``Kinds unavailable:`` line
        # names why.
        return startup_skills.format_banner(
            startup_skills.Resolution(kind_unavailable=tuple(slugs))
        )
    unavailable = frozenset(
        v.kind for v in verdicts.values() if not getattr(v, "loaded", True)
    )
    return startup_skills.format_banner(
        startup_skills.resolve(slugs, unavailable_kinds=unavailable)
    )


def _kinds_loaded_line(runtime: PrecisRuntime) -> str:
    """Render the ``Kinds loaded: ...`` summary appended to every banner.

    Sourced from ``runtime.hub.kinds`` (a set of every kind with at
    least one registered ability) sorted for stable rendering across
    boots. Empty registries render as ``Kinds loaded: (none)``; a
    stateless build with no handlers wired still produces a
    well-formed line rather than a dangling ``Kinds loaded: ``.
    """
    found = set(getattr(runtime.hub, "kinds", ()) or ())
    if _dispatch_profile():
        # calc and time are precis-static plugins on the dispatch host, not
        # hub handlers: without them here an agent never learns they exist
        # (the T6 trial: 0 of 6 calc runs on the dispatch arm used the tool).
        from precis.utils.handle_registry import STATIC_SERVED

        found |= STATIC_SERVED
    kinds = sorted(found)
    if not kinds:
        return "Kinds: (none)"
    return "Kinds: " + ", ".join(kinds) + "."


def _kinds_unavailable_line(runtime: PrecisRuntime) -> str:
    """Render the ``Kinds unavailable: ...`` summary, or ``""``.

    Sourced from ``runtime.hub.loadabilities``. Omit missing-store
    verdicts to keep the banner compact on stateless boots. Dispatch
    still uses those verdicts for calls to the affected kinds.
    """
    from precis.kind_gate import format_unavailable

    verdicts = getattr(runtime.hub, "loadabilities", None) or {}
    return format_unavailable(
        {
            kind: verdict
            for kind, verdict in verdicts.items()
            # The skill verdict stays whatever its reason: the instructions
            # drop their skill pointers on it, and this line names why.
            if verdict.reason != "store required" or kind == "skill"
        }
    )


# The banner calls of the typed and command profiles: one call with a ``kind=``
# alternation, in the old call form those profiles accept. Served only when
# ``_dispatch_profile()`` is false (see ``_file_kinds_call``); the dispatch
# profile renders ``render_verb`` calls instead. They stay old-form while the
# typed profile exists, so the old-call ratchet exempts exactly these
# definitions (``LEGACY_INPUT_FILES`` in ``tests/test_old_call_form_ratchet.py``).
_TYPED_FILE_CREATE_CALL = (
    "put(kind='markdown'|'plaintext'|'tex', id, text, mode='create')"
)
_TYPED_FILE_LIST_CALL = "get(kind='markdown'|'plaintext'|'tex')"


def _typed_file_listing_call(kinds_str: str) -> str:
    """The typed/command banner's index call over the registered file kinds."""
    return f"get(kind={kinds_str})"


def _file_kinds_call(old: str, verb: str, kinds: list[str], /, **params: Any) -> str:
    """The banner's call for the file kinds: ``old`` under ``typed`` (one call
    with a ``kind=`` alternation), one call per kind under ``dispatch``."""
    if not _dispatch_profile():
        return old
    return " | ".join(render_verb(verb, kind, **params) for kind in kinds)


def _build_instructions(runtime: PrecisRuntime) -> str:
    """Static verb blurb plus a workspace preamble plus a live-kinds summary.

    Composition (top to bottom):

    1. Optional sandbox preamble — when ``PRECIS_ROOT`` is set AND a
       file-rooted handler is registered. Names file counts and the
       ``get {"path": "<kind>/get"}`` index calls a cold-start agent would
       otherwise not know to try.
    2. Static core (:data:`_INSTRUCTIONS`) — the discovery CTA plus
       the seven-verb list. Pinned by the import-time assertion at
       :data:`_INSTRUCTIONS` and by
       ``test_instructions_advertises_every_verb``.
    3. ``Kinds loaded:`` line — sorted live registry. Always appended;
       the empty case renders as ``Kinds loaded: (none)`` rather than
       a dangling colon.
    4. Optional ``Kinds unavailable:`` line — emitted only when boot
       attempted at least one kind and gated it out (prohibited,
       missing env var, init failure). Zero bytes on a clean boot.
    5. Optional ``PRECIS_STARTUP_SKILLS`` banner — pinned-skill ids,
       plus a warning line for unknown slugs. Zero bytes when the
       env var is unset and no errors occurred. Pinning is not
       body-size-capped: the banner prints names only (gr681315).

    Branches for the preamble specifically:

    - No ``root`` configured (``PRECIS_ROOT`` unset): no preamble.
    - ``root`` set but no file-rooted handler registered (e.g. store-
      only build that somehow has the env var): no preamble — the
      preamble would lie.
    - ``root`` set, at least one file kind registered, tree empty:
      preamble invites the agent to create a file.
    - ``root`` set and files present: preamble lists counts and the
      per-kind index call.

    The workspace-tag hint carries a concrete ``search {"q": "...",
    "tags": ["workspace"]}`` example rather than prose — empty-``q``
    listing isn't supported today, so the banner teaches the shape
    that actually runs.
    """
    # A per-worktree server (dev-loop-scratch D1) names itself FIRST, above
    # the sandbox preamble: ``worktree server <tree> @ <sha>``. Zero bytes
    # everywhere else.
    head = _worktree_banner()
    core = _core_instructions(getattr(runtime.hub, "loadabilities", None) or {})
    kinds_line = _kinds_loaded_line(runtime)
    unavailable_line = _kinds_unavailable_line(runtime)
    startup = _startup_skills_banner(runtime)
    tail = f"\n\n{kinds_line}"
    if unavailable_line:
        tail += f"\n{unavailable_line}"
    if startup:
        tail += f"\n{startup}"
    root = getattr(runtime.config, "root", None)
    if not root:
        return head + core + tail
    registered_kinds = runtime.hub.kinds
    file_kinds = [k for k in _FILE_KIND_EXTS if k in registered_kinds]
    if not file_kinds:
        return head + core + tail
    counts, truncated = _file_kind_counts(root, file_kinds)
    total = sum(counts.values())
    # A root that doesn't exist yet is *not* read-only — it'll be
    # created on first write via ``mkdir(parents=True)`` — so only
    # flag the read-only case when the directory is actually there and
    # actually unwritable (gr311325: this session's dev-stdio MCP
    # mounts the workspace ``:ro``, which used to surface as a raw
    # OSError deep in ``put`` instead of an honest banner + typed
    # error).
    writable = not os.path.isdir(root) or os.access(root, os.W_OK)
    if total == 0 and not truncated:
        if writable:
            preamble = (
                "Sandbox PRECIS_ROOT empty: "
                + _file_kinds_call(
                    _TYPED_FILE_CREATE_CALL,
                    "put",
                    file_kinds,
                    id="<name>",
                    text="<text>",
                    mode="create",
                )
                + ". tags=['workspace'] scopes.\n"
            )
        else:
            preamble = (
                "Sandbox PRECIS_ROOT empty and mounted read-only: "
                + _file_kinds_call(_TYPED_FILE_LIST_CALL, "get", file_kinds)
                + " — file writes are disabled in this deployment.\n"
            )
    else:
        # A truncated walk yields lower bounds — say so rather than
        # presenting a partial tally as the whole sandbox.
        bound = "\u2265" if truncated else ""
        summary = (
            ", ".join(f"{bound}{counts[k]} {k}" for k in file_kinds if counts[k])
            or "large tree, count skipped"
        )
        kinds_str = "|".join(f"'{k}'" for k in file_kinds)
        ro_note = "" if writable else " (read-only mount — writes disabled)"
        listing = _file_kinds_call(
            _typed_file_listing_call(kinds_str), "get", file_kinds
        )
        preamble = (
            f"Sandbox PRECIS_ROOT ({summary}){ro_note}: {listing}. "
            "tags=['workspace'] scopes.\n"
        )
    return head + preamble + core + tail


def _worktree_banner() -> str:
    """``worktree server <tree> @ <sha>`` line, or ``""`` off a worktree server.

    The sha is the watched ``/src`` checkout's HEAD — the same reader
    ``precis-status`` uses — so a session can tell which commit its
    worktree server booted from.
    """
    from precis import worktree_server

    if worktree_server.worktree_name() is None:
        return ""
    from precis.install_watchdog import checkout_fingerprint, watched_checkout_root

    root = watched_checkout_root()
    sha = checkout_fingerprint(root) if root is not None else None
    return worktree_server.banner(sha)


_runtime: PrecisRuntime | None = None


def _rt() -> PrecisRuntime:
    if _runtime is None:
        raise RuntimeError(
            "precis runtime not initialised - call _init_runtime() first"
        )
    return _runtime


def _init_runtime() -> PrecisRuntime:
    """Build the runtime once and register cleanup at process exit.

    Also wires the prompts and resources modalities — skill files
    surface as ``prompts/list`` entries and kind handlers as
    ``resources/list`` + ``resources/templates/list``.  Both
    surfaces delegate to the runtime so there is no parallel
    rendering pipeline.  See :mod:`precis.mcp_modalities`.

    Finally, rewrites ``serverInfo.instructions`` so the MCP client
    sees a sandbox preamble on connect when ``PRECIS_ROOT`` is set.
    The default, module-load-time instructions are still the static
    verb blurb (``_INSTRUCTIONS``) so tests that import ``server``
    without initialising the runtime continue to see the pinned
    string.
    """
    global _runtime
    if _runtime is not None:
        return _runtime
    _runtime = build_runtime()
    # Startup schema gate: refuse (or self-heal under PRECIS_AUTO_MIGRATE /
    # `precis serve --migrate`) when the packaged migrations are ahead of
    # this DB. Runs AFTER build_runtime so the store-connect retry loop
    # still absorbs a post-reboot DB outage; on refusal SystemExit
    # propagates and the atexit shutdown closes the pool.
    from precis.store.migrate import check_schema_at_startup

    check_schema_at_startup(_runtime.config.database_url)
    # Share this store-bearing runtime with the tool-dispatch path. Without
    # this, the verb funcs lazily build a SECOND runtime — but build_runtime
    # above already scrubbed PRECIS_DATABASE_URL from the env (secrets
    # vault), so that second build comes up storeless and every DB kind
    # reports that it requires a store. See precis.tools.core.set_runtime.
    from precis.tools import core as _tools_core

    _tools_core.set_runtime(_runtime)
    global _SERVED_VERDICTS
    _SERVED_VERDICTS = getattr(getattr(_runtime, "hub", None), "loadabilities", None)
    _wire_modalities(_runtime)
    _apply_instructions(mcp, _runtime)
    atexit.register(_shutdown_runtime)
    return _runtime


def _apply_instructions(fastmcp: FastMCP, runtime: PrecisRuntime) -> None:
    """Overwrite ``serverInfo.instructions`` on the underlying MCP server.

    FastMCP 1.x exposes ``instructions`` as a read-only property that
    delegates to ``self._mcp_server.instructions`` (a plain attribute
    on the lowlevel ``MCPServer``). No setter; best-effort mutation of
    the underlying attribute is the only knob until upstream grows one.
    On failure we log and keep the static core — the server still
    boots, agents just miss the dynamic preamble.
    """
    try:
        fastmcp._mcp_server.instructions = _build_instructions(runtime)
    except Exception:
        log.exception("failed to apply dynamic instructions")


def _wire_modalities(runtime: PrecisRuntime) -> None:
    """Register prompts + resources for the running MCP.

    Best-effort: if either registration fails we log and continue —
    a wiring bug must not prevent the MCP from booting and serving
    the four verb tools.  The MCP critic flagged the modality gap
    as MINOR; the tools surface remains the priority.
    """
    from precis.mcp_modalities import register_resources, register_skill_prompts

    try:
        register_skill_prompts(mcp, runtime)
    except Exception:
        log.exception("failed to register skill prompts")
    try:
        register_resources(mcp, runtime)
    except Exception:
        log.exception("failed to register resources")


def _shutdown_runtime() -> None:
    global _runtime
    if _runtime is not None:
        hub = getattr(_runtime, "hub", None)
        handler_for = getattr(hub, "handler_for", None)
        md_handler = handler_for("md") if handler_for is not None else None
        vector_cache = getattr(md_handler, "vector_cache", None)
        if vector_cache is not None:
            try:
                vector_cache.flush()
            except Exception:
                log.exception("error flushing md index vector cache")
        if _runtime.store is not None:
            try:
                _runtime.store.close()
            except Exception:
                log.exception("error closing store")
    _runtime = None


log = logging.getLogger(__name__)
# Server name is ``precis-mcp`` so log lines and serverInfo unambiguously
# point at this package (the bare ``precis`` collides with other tooling).
#: ``serverInfo.icons`` (gr633600): the precis mark, else connector UIs
#: fall back to the infrastructure host's icon (Tailscale). Mutable at
#: module scope so :func:`serve` can prepend the fetchable https URL once
#: the deployment's public resource origin is known — the SDK's ``Server``
#: holds this same list reference and reads it per ``initialize``. The
#: data-URI entry carries the mark where no public origin exists (stdio).
_MCP_ICONS = icons.mcp_icons()
#: Streamable-HTTP session idle timeout in seconds: 24 h, because the
#: SDK's 30 min default dropped the shared session server's sessions
#: mid-conversation and the retry surfaced as a bare 'Error POSTing to
#: endpoint' (gr538272).
_SESSION_IDLE_TIMEOUT_S = 24 * 60 * 60

#: ``PRECIS_MCP_STATELESS_HTTP`` (gr660588): opt-in per-request
#: streamable-http mode — the SDK stops tracking sessions entirely, so a
#: restart costs only in-flight calls and there is no stale-session
#: 404/400 path at all. What makes it viable is the durable owner state:
#: ``read_receipts`` rows (migration 0325) and the owner+hour ledger
#: group in ``tool_ledger`` no longer need a session object that spans
#: requests. Default off — stateless also hides a deploy's tool-list
#: change from a client that never re-``initialize``s (the
#: session-mcp-http-server spec's reason for keeping stateful).
_STATELESS_HTTP_ENV = "PRECIS_MCP_STATELESS_HTTP"
_STATELESS_HTTP_ON = ("1", "true", "yes", "on")


def _stateless_http_enabled() -> bool:
    """``PRECIS_MCP_STATELESS_HTTP`` — read at serve time, streamable only."""
    return os.environ.get(_STATELESS_HTTP_ENV, "").strip().lower() in (
        _STATELESS_HTTP_ON
    )


mcp: FastMCP = FastMCP(
    _MCP_NAME,
    instructions=_core_instructions(),
    session_idle_timeout=_SESSION_IDLE_TIMEOUT_S,
    website_url=icons.WEBSITE_URL,
    icons=_MCP_ICONS,
)


# ---------------------------------------------------------------------------
# Tools — the four verbs
# ---------------------------------------------------------------------------


# Tool functions live in the shared registry (``precis.tools``); the
# error-shaping wrappers (``_dispatch`` / ``_validation_error``) are
# defined there too — this module only registers them with FastMCP.


# ---------------------------------------------------------------------------
# Tool registration from shared registry
# ---------------------------------------------------------------------------


def _command_call(verb: str, **kwargs: Any) -> str:
    """A call in the command profile's input form, ``verb(key=literal, ...)``.

    ``precis(command=...)`` parses only this form
    (:mod:`precis.tools.command_parser`), so its description teaches it. The
    text is built, not written as literals: the call-form codemod rewrites
    literal calls to the dispatch form, which this profile refuses.
    """
    return f"{verb}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})"


#: ``PRECIS_MCP_PROFILE`` values. ``typed`` is the seven-verb surface
#: this file registered before the mcp-dispatch cutover, selectable for one
#: more release.
#: ``command`` collapses it into the single ``precis(command, text=
#: None)`` tool parsed by :mod:`precis.tools.command_parser` — see
#: the :mod:`precis.tools.command_parser` docstring. Read once at import time
#: (module-level tool registration already runs at import time), so
#: the env var must be set before ``precis serve`` imports this
#: module. ``dispatch`` (default) registers the four :mod:`precis.mcpd` tools
#: instead (see :func:`_register_tools_from_registry`).
_COMMAND_EXAMPLE = _command_call("get", kind="skill", id="toc")

#: The syntax example of a refusal while the skill kind is not served.
_COMMAND_EXAMPLE_NO_SKILL = _command_call("get", kind="memory", id="me1")


def _command_syntax_hint() -> str:
    """``call must look like …``: the skill example only while the kind is
    served (:func:`_skill_served`)."""
    example = _COMMAND_EXAMPLE if _skill_served() else _COMMAND_EXAMPLE_NO_SKILL
    return f"call must look like {example}"


#: Per-verb kwarg alias hints (gr338670). ``TOOL_REGISTRY[verb]["func"]``
#: is a plain Python function with a fixed signature, so an unaccepted
#: kwarg (e.g. ``link(to=...)``) fails at the ``**kwargs`` call below
#: with Python's own "unexpected keyword argument" ``TypeError`` — which
#: names only the *wrong* spelling, sending the caller to the skill to
#: guess the right one. When the wrong name is a common synonym for a
#: real kwarg, name it directly instead. ``link``'s ``to``→``target`` is
#: the case that surfaced the gripe; ``search``'s ``k``/``limit``→
#: ``page_size`` piggybacks on the same map since it's the identical
#: shape (gr338443 tracks a different fix for that pair — accepting and
#: normalizing them — so don't duplicate that ask here, just the hint).
_KWARG_ALIAS_HINTS: dict[str, dict[str, str]] = {
    "link": {"to": "target"},
    "search": {"k": "page_size", "limit": "page_size"},
}

_UNEXPECTED_KWARG_RE = re.compile(r"unexpected keyword argument '(\w+)'")


def _kwarg_alias_hint(verb: str, exc: TypeError) -> str | None:
    """A "did you mean ...=?" hint when ``exc``'s bad kwarg is a known
    alias for one ``verb`` actually accepts (gr338670), else ``None``."""
    m = _UNEXPECTED_KWARG_RE.search(str(exc))
    if m is None:
        return None
    alias = _KWARG_ALIAS_HINTS.get(verb, {}).get(m.group(1))
    if alias is None:
        return None
    return f"did you mean {alias}=? {verb}() has no {m.group(1)!r} kwarg"


def _verb_typeerror_result(
    verb: str, exc: TypeError, *, hint: str | Callable[[], str] | None = None
) -> Any:
    """Render a verb-call ``TypeError`` as the ``[error:BadInput]`` envelope.

    Shared by the command profile's ``precis`` and the typed profile's
    strict-extras wrapper (:func:`_strict_wire_verb`, gr693011): both
    *bind* the call against the verb's signature and pass only a bind
    failure here — a ``TypeError`` raised inside the verb itself
    propagates as the fault it is. The message shape (``verb(...):
    <typeerror>`` plus a ``next:`` pointer, with a "did you mean" alias
    hint when the bad kwarg is a known synonym) is identical in both
    profiles. ``hint`` overrides the default ``precis-<verb>-help``
    pointer for surfaces with no per-verb skill (the command profile's
    ``precis`` tool).
    """
    from precis.errors import BadInput
    from precis.tools import core as _tools_core

    if callable(hint):
        # Decided per refusal: whether the skill kind is served.
        hint = hint()
    if hint is None:
        hint = (
            f"see {render_verb('get', 'skill', id=f'precis-{verb}-help')} for valid args"
            if _skill_served()
            else "check the call's arguments against the tool's schema"
        )
    alias_hint = _kwarg_alias_hint(verb, exc)
    if alias_hint is not None:
        hint = f"{alias_hint}; {hint}"
    body = _tools_core._get_runtime().render_error(
        BadInput(f"{verb}(...): {exc}", next=hint)
    )
    return _tools_core._validation_error(body)


def _strict_wire_verb(
    verb: str,
    func: Callable[..., Any],
    *,
    hint: str | Callable[[], str] | None = None,
) -> Callable[..., Any]:
    """Wrap a non-slim verb so an undeclared wire kwarg refuses, not drops.

    FastMCP's argument model drops undeclared keys (``extra='ignore'``),
    so a kwarg the verb never declared used to vanish before our code
    ran — gr693011: a ``link`` call with ``dry_run=True`` silently wrote
    the edge for real. :func:`~precis.tools.mcp_slim.allow_extra_arguments`
    keeps extras through validation, so they reach ``func``'s fixed
    signature as a ``TypeError``, rendered here as the same
    ``[error:BadInput]`` envelope the command profile produces for the
    same call. Slim verbs fold extras into ``args=`` (the legacy
    top-level-kwarg compat path) and skip this wrapper.
    """

    @functools.wraps(func)
    def strict(**kwargs: Any) -> Any:
        # Bind before invoking, same as ``precis``: a signature mismatch
        # (undeclared wire kwarg) is BadInput, but a TypeError raised
        # inside the verb is a real fault and must propagate.
        try:
            inspect.signature(func).bind(**kwargs)
        except TypeError as exc:
            return _verb_typeerror_result(verb, exc, hint=hint)
        return func(**kwargs)

    cast(Any, strict).__signature__ = inspect.signature(func, eval_str=True)
    return strict


# Kept terse (~150-200 tokens): the whole point of the command profile
# is a frozen, tiny standing schema. Teaches the call syntax, the
# text= escape hatch for large bodies, and the two discovery
# entrypoints — everything else lives in skills.
_COMMAND_TOOL_DESCRIPTION = (
    "Execute one precis verb call. `command` is a single call with "
    f"keyword args only, e.g. {_COMMAND_EXAMPLE} — values must be "
    "literals (str/int/float/bool/None/list/dict/tuple), no "
    "expressions, no positional args. Verbs: get/search/put/edit/"
    "delete/tag/link; kind= is the discriminator. Put a large "
    "body in the separate `text=` param instead of quoting it inside "
    "`command` (avoids escaping): "
    f"command=\"{_command_call('put', kind='memory', title='...')}\", text='...'. "
    "Discover: "
    + _command_call(
        "search",
        kind="skill",
        args={"queries": ["<goal in your own words>", "<rephrase it>"]},
    )
    + f" | {_COMMAND_EXAMPLE}. Build/sha/DB: "
    + _command_call("get", kind="skill", id="precis-status")
    + "."
)


def precis(
    command: str,
    text: str | dict[str, Any] | list[Any] | None = None,
    ctx: Context | None = None,
) -> Any:
    """Execute one precis verb call parsed from ``command``.

    Parses via :func:`precis.tools.command_parser.parse_command` and
    routes into ``TOOL_REGISTRY[verb]['func'](**kwargs)`` — the exact
    function the typed profile registers as its own tool, so
    validation, reserved-arg checks, error rendering and ``Next:``
    hints are byte-identical between profiles. A parse failure (bad
    syntax, unregistered verb, non-literal value, ambiguous ``text=``)
    or an unknown/duplicate keyword surfaces as the same
    ``[error:BadInput] ...`` envelope the typed tools use — never a
    raw crash.

    ``text``'s type is widened past ``str`` for the same reason
    ``tools.core.put``/``edit`` widen it (gr330034/gr261385): some MCP
    client bridges auto-parse a JSON-shaped ``text=`` string into a
    dict/list before this tool's own schema sees it. No re-serializing
    happens here — ``kwargs["text"]`` rides through
    :func:`~precis.tools.command_parser.parse_command` unchanged into
    ``put``/``edit``, which each normalize it back to a JSON string via
    ``tools.core._coerce_text_body`` before touching a handler.

    ``ctx`` is FastMCP's injected per-request Context (excluded from
    the wire schema, same mechanism as the typed profile's own
    ``get``/``search`` — see ``tools.core``) — forwarded into every verb
    that declares it so session binding (and the fold policy it now
    steers, gr513762) works under the ``command`` profile too, not just
    typed.
    """
    from precis.errors import BadInput
    from precis.tools import TOOL_REGISTRY
    from precis.tools import core as _tools_core
    from precis.tools.command_parser import CommandParseError, parse_command

    def _bad_input(cause: str, *, hint: str) -> Any:
        body = _tools_core._get_runtime().render_error(BadInput(cause, next=hint))
        return _tools_core._validation_error(body)

    try:
        verb, kwargs = parse_command(command, text=text)
    except CommandParseError as e:
        return _bad_input(str(e), hint=_command_syntax_hint())

    # ``ctx`` goes to every verb that declares it — not just get/search:
    # the serve-ledger session binding and the write-time-fold detection
    # (``_dispatch`` folds only for a session-bound call, gr513762) both
    # key off it.
    func = TOOL_REGISTRY[verb]["func"]
    if "ctx" in TOOL_REGISTRY[verb]["signature"].parameters:
        kwargs["ctx"] = ctx

    # Bind before invoking: only a signature mismatch (an undeclared
    # kwarg, gr693011) is a caller-input BadInput. A TypeError raised
    # inside the verb itself is a real fault and must propagate, not be
    # misreported as [error:BadInput].
    try:
        TOOL_REGISTRY[verb]["signature"].bind(**kwargs)
    except TypeError as e:
        return _verb_typeerror_result(verb, e)
    return func(**kwargs)


def _install_command_profile() -> None:
    """Register the single ``precis(command, text=None)`` tool.

    Mirrors the ``**_TOOL_KW`` FastMCP registration the typed loop
    uses (``structured_output=False``) so the error envelope shaping
    (see the module docstring above ``_TOOL_KW``) applies identically.
    Registers :func:`_offload_sync`'s wrapper, not ``precis`` itself —
    ``precis`` stays a plain sync function so
    ``tests/test_mcp_put_edit_kwarg_doors.py`` and friends can keep
    calling it directly, synchronously, without going through FastMCP.
    ``precis`` gets the same strict-extras treatment the typed verbs get
    in :func:`_register_tools_from_registry` (gr693011) — an undeclared
    top-level kwarg (``dry_run=True`` beside ``command=``) must refuse,
    not vanish while ``command=`` still executes its write.
    """
    from precis.tools.mcp_slim import allow_extra_arguments

    mcp.tool(description=_COMMAND_TOOL_DESCRIPTION, **_TOOL_KW)(
        _offload_sync(_strict_wire_verb("precis", precis, hint=_command_syntax_hint))
    )
    registered = mcp._tool_manager.get_tool("precis")
    if registered is not None:
        allow_extra_arguments(registered)


def _verb_description(fn: Callable[..., Any]) -> str:
    """Return ``fn``'s docstring with the common leading indent stripped.

    Python 3.13 dedents docstrings at compile time (gh-81283); 3.12 does
    not. Handing ``__doc__`` to FastMCP unchanged therefore makes the
    ``tools/list`` payload ~400 B larger on 3.12 than on 3.13 for the
    same source — four spaces on every continuation line of all eight
    verb docstrings, paid by every connecting agent on its first
    message. The agent image builds on ``python:3.12-slim-bookworm``,
    so prod was on the expensive side of that split while the only
    gating CI legs (six Linux shards) are 3.13 and never saw it.

    ``inspect.cleandoc`` removes the *common* indent and keeps relative
    indentation, so nested/indented blocks inside a description survive.
    Normalising here also makes ``tests/test_token_budget.py``'s byte
    ratchet measure the same thing on both interpreters.
    """
    return inspect.cleandoc(fn.__doc__ or "")


def _register_tools_from_registry() -> None:
    """Register the active ``PRECIS_MCP_PROFILE`` tool surface with FastMCP."""
    _install_personal_scope_gate(mcp)
    if _mcp_profile() == "command":
        _install_command_profile()
        return
    if _dispatch_profile():
        from precis.mcpd.host import get_host
        from precis.mcpd.tools import register_dispatch_tools

        register_dispatch_tools(mcp, get_host(), offload=_offload_sync)
        return

    from precis.tools.mcp_slim import allow_extra_arguments, slim_verbs

    slim = slim_verbs(TOOL_REGISTRY)
    for tool_name, tool_info in TOOL_REGISTRY.items():
        # put/edit/search advertise a slim core schema (kind-specific
        # kwargs ride ``args=``); the CLI and the command profile keep
        # calling the full TOOL_REGISTRY function. Every other verb gets
        # the strict-extras wrapper: an undeclared wire kwarg refuses
        # with BadInput instead of vanishing inside FastMCP's arg model
        # (gr693011: ``link(..., dry_run=True)`` wrote the edge for real).
        func = slim.get(tool_name) or _strict_wire_verb(tool_name, tool_info["func"])
        # Register the tool function with FastMCP — wrapped by
        # ``_offload_sync`` (gr330541) so it dispatches off the event-loop
        # thread; ``TOOL_REGISTRY[...]["func"]`` itself is left untouched,
        # so the CLI adapter and the command profile's ``precis()`` (which
        # both call it directly, synchronously) are unaffected.
        mcp.tool(
            description=_verb_description(func),
            annotations=_VERB_ANNOTATIONS.get(tool_name),
            meta={"anthropic/alwaysLoad": True},
            **_TOOL_KW,
        )(_offload_sync(func))
        registered = mcp._tool_manager.get_tool(tool_name)
        if registered is not None:
            # Keep undeclared keys through arg validation on every verb:
            # slim verbs fold them into ``args=`` with a deprecation
            # note; strict verbs refuse them.
            allow_extra_arguments(registered)

        # Apply special schema constraints for edit tool
        if tool_name == "edit":
            _install_edit_schema_constraints(mcp)
        if registered is not None:
            _compress_tool_schema(registered.parameters)


def _request_calls(
    request: Any, *, command: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    """The legacy ``(verb, payload)`` of each call a ``tools/call`` would run.

    Every request gate judges these pairs, so a gate judges what executes:

    - ``typed``: the one pair ``(tool name, arguments)``; ``command=True`` also
      parses a ``precis`` command (an unparseable one is ``("", {})``).
    - ``dispatch``: :func:`precis.mcpd.gates.request_calls`, one pair per item
      of a batch, from the registry the host itself runs. A call the wire
      adapter cannot judge (unknown tool, bad path, a path whose verb does not
      fit the tool) and a batch that cannot be read are ``("", {})``, the verb
      every gate refuses: when in doubt the request is refused, never
      judged as something it is not.
    """
    name = request.params.name
    arguments = request.params.arguments or {}
    if _dispatch_profile():
        from precis.mcpd import gates
        from precis.mcpd.host import get_host
        from precis.mcpd.wire import Refusal

        judged = gates.request_calls(get_host().registry, name, arguments)
        if not judged:
            return [("", {})]
        return [("", {}) if isinstance(c, Refusal) else c for c in judged]
    if command and name == "precis":
        from precis.tools.command_parser import CommandParseError, parse_command

        try:
            if set(arguments) <= {"command", "text"} and isinstance(
                arguments.get("command"), str
            ):
                return [parse_command(arguments["command"], text=arguments.get("text"))]
        except CommandParseError:
            return [("", {})]
    return [(name, arguments)]


def _personal_request_refusal(request: Any, ctx: Context) -> str | None:
    """Check raw MCP input before the SDK drops unknown keys or adds defaults."""
    from mcp import types

    from precis.errors import PrecisError
    from precis.tools import core
    from precis.user_context import current_principal, user_actor_scope

    with core._ctx_user_scope(ctx):
        principal = current_principal()
        if principal is None:
            return None
        calls: list[tuple[str, dict[str, Any]]] = [("", {})]
        if isinstance(request, types.CallToolRequest):
            # An unparseable command cannot establish learning scope; under
            # the dispatch profile every call of a batch is judged as its
            # legacy twin, and one the adapter cannot judge is refused.
            calls = _request_calls(request, command=True)
        elif (
            isinstance(request, types.GetPromptRequest)
            and principal.oauth is not None
            and "mcp:full" in principal.oauth.scopes
        ):
            # Registered prompts dispatch skill reads. Grant the equivalent
            # read for full OAuth while keeping the modality fence for
            # private-only connections.
            calls = [("get", {"kind": "skill", "id": request.params.name})]
        store = core._asgi_scope(ctx).get(_STARTUP_STORE)
        for verb, payload in calls:
            if core._personal_call_allowed(verb, payload, store):
                # Tool dispatch checks scope again after argument normalization.
                continue
            runtime = core._get_runtime()
            try:
                with user_actor_scope(getattr(runtime, "store", None)):
                    core._require_personal_scope(verb, payload)
            except PrecisError as exc:
                return runtime.render_error(exc)
    return None


def _slice_request_refusal(request: Any, ctx: Context) -> str | None:
    """The scoped-grant boundary, checked on the raw request before the
    SDK normalizes it (gr574082, td574161) — the twin of
    :func:`_personal_request_refusal` for the slice-grant stamps.

    Reads only the middleware's ASGI stamps: a request carrying no
    ``precis.slice_scope`` key passes (unscoped grant, install or
    shared bearer — today's behaviour). A scoped grant's call goes
    through ``slice_reader_scope.refusal``: a ``CallToolRequest`` is
    judged as ``(tool name, arguments)`` and every other content
    request (resources, prompts, …) as an empty verb — refused, since
    no scope serves them. A triage write additionally reads the own
    todo's live ``fixes`` links off the store (:func:`fixes_targets`),
    so ``guarded`` runs those calls on the worker thread; the dispatch
    backstop (``tools.core._require_slice_grant_scope``) re-runs the
    same check after argument normalization.
    """
    from mcp import types

    from precis import slice_reader_scope, slice_tokens
    from precis.tools import core

    asgi = core._asgi_scope(ctx)
    grant_scope = asgi.get(slice_tokens.SCOPE_GRANT_SCOPE)
    if grant_scope is None:
        return None
    refs = asgi.get(slice_tokens.SCOPE_GRANT_REFS) or ()
    calls: list[tuple[str, dict[str, Any]]] = [("", {})]
    if isinstance(request, types.CallToolRequest):
        calls = _request_calls(request)
    fixes = None
    if grant_scope == "triage" and any(
        verb in slice_reader_scope._WRITE_VERBS for verb, _ in calls
    ):
        if getattr(getattr(core._get_runtime(), "hub", None), "copied_database", False):
            from precis.errors import Denied

            return core._get_runtime().render_error(
                Denied(
                    "slice write grants: not on the new layout yet",
                    next="use a credential with current content write permissions",
                )
            )
        fixes = slice_reader_scope.fixes_targets(
            getattr(core._get_runtime(), "store", None), refs
        )
    for verb, payload in calls:
        denied = slice_reader_scope.refusal(
            grant_scope, verb, payload, refs, fixes, copied_jobs=core.copied_jobs()
        )
        if denied is not None:
            return core._get_runtime().render_error(denied)
    return None


def _capability_request_refusal(request: Any, ctx: Context) -> str | None:
    """The capability-token boundary, checked on the raw request before the
    SDK normalizes it (gr595554) — the twin of
    :func:`_personal_request_refusal` / :func:`_slice_request_refusal`
    for the ``precis_cap_`` stamps.

    Pure compute over the trusted ASGI stamp — the scopes ride the
    validated :class:`~precis.mcp_identity.CapabilityIdentity`, so no
    store read and no thread hop. A ``tools/call`` is judged as
    ``(tool name, arguments)`` (a ``precis`` command is parsed first,
    like the personal path); ``resources/read`` is ``get`` on the
    ``precis://<kind>/`` kind; prompts are skills; list/enumerate
    requests are whole-surface reads only ``read`` covers. Everything
    else refuses — a consumer credential reaches only what its
    allow-list names.
    """
    from mcp import types

    from precis.mcp_identity import SCOPE_CAPABILITY
    from precis.tools import core

    cap = core._asgi_scope(ctx).get(SCOPE_CAPABILITY)
    if cap is None:
        return None
    calls: list[tuple[str, dict[str, Any]]] = [("", {})]
    if isinstance(request, types.CallToolRequest):
        calls = _request_calls(request, command=True)
    elif isinstance(request, types.ReadResourceRequest):
        uri = str(request.params.uri)
        kind = uri.removeprefix("precis://").split("/", 1)[0]
        calls = [("get", {"kind": kind})]
    elif isinstance(request, types.GetPromptRequest):
        calls = [("get", {"kind": "skill"})]
    elif isinstance(
        request,
        (
            types.ListPromptsRequest,
            types.ListResourcesRequest,
            types.ListResourceTemplatesRequest,
        ),
    ):
        calls = [("search", {})]
    for verb, payload in calls:
        denied = core._capability_refusal(cap, verb, payload)
        if denied is not None:
            return core._get_runtime().render_error(denied)
    return None


def _install_personal_scope_gate(fastmcp: FastMCP) -> None:
    """Gate every registered content request, including indirect modalities.

    Ping and tool-schema discovery carry no content. Every other SDK request
    handler is guarded, so prompts/resources cannot bypass the tool boundary.
    """
    from mcp import types
    from mcp.shared.exceptions import McpError

    from precis import slice_reader_scope, slice_tokens
    from precis.key_memory import instructions
    from precis.tools import core
    from precis.user_context import current_principal

    def guarded(handler: Any) -> Any:
        async def call(request: Any) -> Any:
            ctx = fastmcp.get_context()
            # Transport stamps are pure context reads. Only personal callers
            # can need an account lookup in the refusal path.
            with core._ctx_user_scope(ctx):
                personal = current_principal() is not None
            scoped_write = (
                isinstance(request, types.CallToolRequest)
                and core._asgi_scope(ctx).get(slice_tokens.SCOPE_GRANT_SCOPE)
                is not None
                and any(
                    verb in slice_reader_scope._WRITE_VERBS
                    for verb, _ in _request_calls(request)
                )
            )
            if personal or scoped_write:
                # The personal path can look up the account's key memory; a
                # scoped write blocks on the own todo's live fixes
                # links. Both go through the worker thread.
                refusal = await anyio.to_thread.run_sync(
                    _personal_request_refusal if personal else _slice_request_refusal,
                    request,
                    ctx,
                )
            else:
                # Pure compute over the trusted ASGI stamps — no store
                # read, so no thread hop. The capability check (gr595554)
                # runs first: its stamp is exclusive with the slice
                # grant's — one bearer resolves to exactly one class.
                refusal = _capability_request_refusal(
                    request, ctx
                ) or _slice_request_refusal(request, ctx)
            if refusal is not None:
                if isinstance(request, types.CallToolRequest):
                    from precis.tools.core import _validation_error

                    result = types.ServerResult(_validation_error(refusal))
                else:
                    raise McpError(
                        types.ErrorData(code=types.INVALID_PARAMS, message=refusal)
                    )
            else:
                # Prompts and resources can bypass tools/core, so bind the
                # resolved-kind gate around the SDK handler as well. The
                # request's credential is bound here and nowhere else: every
                # content request type runs through this wrapper.
                from precis.runtime.dispatch import _KIND_GATE
                from precis.runtime.scope import request_domain

                # The runs a slice grant names are read off the event loop.
                runs = await core.request_runs(ctx)
                gate_token = _KIND_GATE.set(core._capability_kind_gate(ctx))
                try:
                    with (
                        request_domain(core._asgi_scope(ctx).get(_SCOPE_DOMAIN)),
                        core.request_credential(ctx, runs=runs),
                    ):
                        result = await handler(request)
                finally:
                    _KIND_GATE.reset(gate_token)
            if (
                personal
                and isinstance(request, types.CallToolRequest)
                and isinstance(result.root, types.CallToolResult)
                and not getattr(ctx.session, "_precis_key_memory_sent", False)
            ):
                user = await _startup_user(core._asgi_scope(ctx))
                if user is not None and not getattr(
                    ctx.session, "_precis_key_memory_sent", False
                ):
                    result.root.content.append(
                        types.TextContent(type="text", text=instructions(user))
                    )
                    setattr(ctx.session, "_precis_key_memory_sent", True)
            # Some connectors hide initialize instructions. Stateless HTTP
            # creates a fresh SDK session for each request.
            if (
                isinstance(request, types.CallToolRequest)
                and isinstance(result.root, types.CallToolResult)
                and not getattr(ctx.session, "_precis_voice_guidance_sent", False)
            ):
                voice = _voice_guidance()
                if voice:
                    result.root.content.append(
                        types.TextContent(type="text", text=voice)
                    )
                setattr(ctx.session, "_precis_voice_guidance_sent", True)
            return result

        return call

    for request_type, handler in fastmcp._mcp_server.request_handlers.items():
        if request_type not in {types.PingRequest, types.ListToolsRequest}:
            fastmcp._mcp_server.request_handlers[request_type] = guarded(handler)


#: Schema keywords whose value is a name→schema map, not a schema node:
#: recursing into the map itself would rewrite a *property* named like a
#: schema keyword (gr499041: put's ``title`` param vanished when the map's
#: own ``title`` entry was popped).
_SCHEMA_MAP_KEYS = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "$defs"}
)


def _compress_tool_schema(node: Any) -> None:
    """Slim a FastMCP ``inputSchema`` dict in place (gr499041).

    Pydantic's generated schema pays for metadata the agent never reads:
    an auto ``title`` per property, ``"default": null`` on every optional
    parameter (the ``required`` array already encodes optionality), and
    ``anyOf: [<T>, {"type": "null"}]`` on every nullable one — ~45 B a
    param where ``type: [<T>, "null"]`` costs ~25. The advertised schema
    is documentation for the client (validation runs against the arg
    model), so the rewrite keeps the wire shape JSON-Schema-equivalent
    and touches nothing else: a ``$ref`` branch or a non-``{"type":...}``
    real side is left alone.
    """
    if isinstance(node, dict):
        node.pop("title", None)
        if node.get("default") is None:
            node.pop("default", None)
        any_of = node.get("anyOf")
        if isinstance(any_of, list) and len(any_of) == 2:
            real = next(
                (b for b in any_of if b != {"type": "null"}),
                None,
            )
            null = next((b for b in any_of if b == {"type": "null"}), None)
            if (
                null is not None
                and isinstance(real, dict)
                and isinstance(real.get("type"), str)
                and "$ref" not in real
            ):
                merged = {k: v for k, v in node.items() if k != "anyOf"}
                merged.update(real)
                merged["type"] = [real["type"], "null"]
                node.clear()
                node.update(merged)
        for key, value in node.items():
            if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
                for subschema in value.values():
                    _compress_tool_schema(subschema)
            else:
                _compress_tool_schema(value)
    elif isinstance(node, list):
        for item in node:
            _compress_tool_schema(item)


def _install_edit_schema_constraints(mcp_app: FastMCP) -> None:
    """Rewrite ``edit``'s inputSchema to encode per-mode required args.

    Pydantic generates a flat schema where ``text``, ``find`` and
    ``where`` are all optional (because the Python-level defaults
    are ``None``). That's a lie for the *text-mutation* modes —
    ``find-replace`` (default), ``insert``, ``append``, ``replace`` —
    every one of those needs ``text=``; ``find-replace`` and ``insert``
    additionally require ``find=``, and ``insert`` also requires
    ``where=``. Small models read the schema's ``required`` array at
    face value; burying the coupling in prose cost a retry loop on
    qwen3:8b (MCP critic MAJOR-C, 2026-05-03 — small models called
    ``edit`` with ``mode='find-replace'``, ``find=``, ``before=``, ``after=``
    repeatedly with no ``text=`` and did not recover from the runtime
    error).

    But ``text`` is **not** universal: a growing family of structural /
    metadata ops — ``move=``, ``table=``, ``cell=``, ``review=``,
    ``authors=``, ``sub=``, ``scaffold=``, ``word_target=``,
    ``authoring=``, ``voice=``/``lang=``, ``origin=``/``permission=`` —
    never touch ``text=`` at all. Marking ``text`` top-level ``required``
    (the original fix above) blocked every one of those calls for a
    strict-schema client unless the caller padded a dummy ``text=None``
    (gr192827 item 1). We can't express "required unless one of these
    other fields is set" with a *flat* JSON-Schema ``required`` array,
    and we can't fall back to ``allOf``/``if``/``then`` either:
    Anthropic's ``/v1/messages`` API rejects ``oneOf``/``allOf``/``anyOf``
    at the root of ``tools[].custom.input_schema`` with a 400, which
    blocks every tool call. So ``text`` is **not** added to top-level
    ``required`` — the coupling for ``text`` (like ``find``/``where``) is
    encoded in its ``description`` instead, and the runtime ``BadInput``
    path (each handler's own "requires text=/move=/..." error) is the
    safety net for a caller that ignores the description.

    The mutation runs once at module import. FastMCP's ``list_tools``
    copies ``tool.parameters`` into the wire ``inputSchema`` on every
    call, so the constraint surfaces to every client.
    """
    tool = mcp_app._tool_manager.get_tool("edit")
    if tool is None:  # pragma: no cover — edit always registers above
        return
    params = tool.parameters
    # Sentinel keeps the mutation idempotent: multiple imports or a
    # second call from a test harness must not re-append the coupling
    # notes or duplicate the required-array historically added here.
    if params.get("x-precis-edit-constraints-installed"):
        return

    # ``text`` is intentionally left OUT of top-level ``required`` — see
    # the docstring: it's required on the text-mutation modes but NOT on
    # move=/table=/cell=/review=/authors=/sub=/… structural ops, and a
    # flat ``required`` array can't express that condition.

    # Mode-conditional coupling, encoded as description suffixes on the
    # affected properties. Small models scan property descriptions
    # alongside the ``required`` array; the runtime ``BadInput`` path
    # is the safety net when they ignore both.
    properties = params.get("properties") or {}

    _TEXT_COUPLING = (
        " REQUIRED WHEN: mode='find-replace' (default), 'insert', 'append',"
        " or 'replace' on file kinds. Todo replace also accepts body= without text=."
        " NOT accepted by memory mode='audit'. NOT required"
        " for structural/non-text ops: move=, table=, cell=, review=,"
        " authors=, sub=, scaffold=, word_target=, authoring=,"
        " voice=/lang=, origin=/permission=."
    )
    _MODE_COUPLING = " REQUIRED WHEN: mode='find-replace' (default) or mode='insert'."
    _WHERE_COUPLING = " REQUIRED WHEN: mode='insert'. Value: 'before' or 'after'."
    _MODE_NOTE = (
        " Per-mode required args: 'find-replace' (default) → find=, text=;"
        " 'insert' → find=, text=, where=; file 'append'/'replace' → text=."
        " Todo replace: text= and/or body=."
        " memory 'audit' re-runs the AUDIT detectors and takes no text=."
        " Structural ops (move=, table=, cell=, review=, authors=, sub=, …)"
        " carry their own required arg instead of text=."
    )

    def _append_desc(prop: str, suffix: str) -> None:
        schema = properties.get(prop)
        if not isinstance(schema, dict):
            return
        existing = schema.get("description") or ""
        if suffix.strip() in existing:
            return
        schema["description"] = (existing + suffix).strip()

    _append_desc("text", _TEXT_COUPLING)
    _append_desc("find", _MODE_COUPLING)
    _append_desc("where", _WHERE_COUPLING)
    _append_desc("mode", _MODE_NOTE)

    params["x-precis-edit-constraints-installed"] = True


# Register all tools from the shared registry
_register_tools_from_registry()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _warm_embedder_background(runtime: PrecisRuntime) -> None:
    """Best-effort: load bge-m3 weights in a background thread.

    Broad usability pass 2026-05-30 (#11): the first semantic search
    after server boot blocked for 30–50 s while ``BgeM3Embedder``
    lazily loaded its weights, blowing past Claude Code's per-call
    MCP timeout. ``BgeM3Embedder`` is deliberately lazy at
    construction (the handshake-budget rationale still applies) — so
    we trigger the load *after* ``mcp.run()`` is about to take over,
    on a dedicated thread, so the warmup races the first agent
    request instead of blocking it.

    Failures are logged and swallowed: a degraded warmup never
    blocks startup, and lazy loading still happens on the eventual
    first ``embed()`` call.
    """
    embedder = getattr(runtime, "embedder", None)
    if embedder is None:
        return
    ensure = getattr(embedder, "_ensure_loaded", None)
    if ensure is None:
        return  # mock embedder, third-party embedder, etc.

    def _warm() -> None:
        try:
            log.info("warming embedder %s in background", embedder.model)
            ensure()
            log.info("embedder %s warm", embedder.model)
        except Exception:
            log.exception("background embedder warmup failed")

    import threading

    thread = threading.Thread(target=_warm, name="precis-embedder-warmup", daemon=True)
    thread.start()


#: Blocks per `embed()` call in the boot warm pass. Sized to fit the
#: request-path embedder's 15s deadline, so a batch that times out is a
#: batch and not the whole cache.
#:
#: 16, not 64, as of 2026-10-01 — measured on the shared server, where
#: the pass had never completed a single batch. 64 was sized against
#: `blocks[:64]` (27 KB, 3.6s idle), but `embed_missing` sends the first
#: 64 *missing* blocks, and those are 89 KB (max single block 22756
#: chars) because the small early blocks are already cached. ~12s idle,
#: over the 15s budget under any concurrent load — and a timeout is not
#: free: the client abandons at 15s x 2 while the service keeps
#: computing, so every timed-out attempt leaves a slot occupied by work
#: nobody is waiting for, and the retry then gets an instant 429. That
#: ordering (one 31s timeout, then only 429s) is in the logs for every
#: pass. A batch that fits the budget is therefore not just more likely
#: to succeed, it stops the pass manufacturing its own congestion.
_MD_WARMUP_BATCH_SIZE = 16

#: Total characters per batch — the cap that actually predicts whether a
#: request fits the 15s budget, since blocks run 3..22756 chars here. A
#: block-count cap alone kept failing on whichever batch collected the
#: long ones. ~25 KB measured at ~3s idle against this embedder, leaving
#: margin for the contention a twelve-container boot produces.
_MD_WARMUP_BATCH_CHARS = 25_000

#: Per-batch retry budget. The retry lives at the BATCH level, not the
#: pass level: at bulk sizes a pass is hundreds of round-trips, so an
#: error on the first batch that unwinds the pass just re-enters and
#: fails on the first batch again. Measured on the shared session server
#: 2026-09-30 (gr457326): four consecutive boots, every attempt died on
#: its first batch, zero batches landed in 1h36m.
_MD_WARMUP_BATCH_ATTEMPTS = 6

#: First per-batch retry delay; doubles per attempt, capped at
#: `_MD_WARMUP_BACKOFF_CAP_S` (2/4/8/16/32/60s ≈ 2 min per batch).
#: Deliberately short at the start: the measured failure was
#: `429 after queueing` returned in 0.6s — admission control clearing in
#: under a second — where the previous 30s floor burned a whole attempt
#: on a condition that had already passed. An `EmbedderUnavailable`
#: carrying its own `retry_after_s` overrides this entirely.
_MD_WARMUP_BACKOFF_S = 2.0
_MD_WARMUP_BACKOFF_CAP_S = 60.0

#: Minimum gap between a finished warm pass and the next re-armed one.
#: The re-arm fires from the md search path, so without a floor a cold
#: cache plus a busy caller would start a pass per search. Long enough
#: that a dead embedder costs one pass a minute, short enough that a
#: transient outage is picked up on the next search a user makes.
_MD_WARMUP_REARM_COOLDOWN_S = 60.0

#: Ceiling for the doubling re-arm cooldown. ~8 consecutive failures
#: reach it. Long enough that a dead embedder is left alone, short
#: enough that a recovered one is picked up within a coffee break
#: without anyone restarting the server.
_MD_WARMUP_REARM_COOLDOWN_CAP_S = 900.0


def _warm_python_semantic_background(runtime: PrecisRuntime) -> None:
    """Start the `python` kind's symbol-embedding pass (own daemon thread).

    Returns immediately: the handler spawns the thread, indexes the repos
    and embeds on it, so boot and MCP connect never wait. No-op when the
    kind is not registered or no embedder is wired; search degrades to
    lexical until the pass finishes.
    """
    hub = getattr(runtime, "hub", None)
    handler_for = getattr(hub, "handler_for", None)
    handler = handler_for("python") if handler_for is not None else None
    warm = getattr(handler, "warm_semantic", None)
    if warm is not None:
        warm()


def _warm_skill_status_background(runtime: PrecisRuntime) -> None:
    """Start the skill handler's ``precis-status`` warm (own daemon thread).

    Same shape as :func:`_warm_python_semantic_background`: the handler
    spawns the thread, fills its per-section TTL cache once, and boot /
    MCP connect never wait (gr541005 — a cold ``precis-status`` get
    measured 82 s server-side). No-op when the kind isn't registered.
    """
    hub = getattr(runtime, "hub", None)
    handler_for = getattr(hub, "handler_for", None)
    handler = handler_for("skill") if handler_for is not None else None
    warm = getattr(handler, "warm_status", None)
    if warm is not None:
        warm()


def _warm_md_index_background(runtime: PrecisRuntime) -> None:
    """Best-effort: fill the `md` kind's vector cache in a background thread.

    Mirrors :func:`_warm_embedder_background`'s pattern — see the
    `precis.md_index` package docstring for the design this warm pass
    completes: the handler already serves lexical search immediately
    from a cold or partially-warm vector cache (`MdHandler.search`'s
    coverage-percent fallback), so this thread's only job is to close
    the gap without blocking boot or any tool call. No-op when the
    `md` kind isn't registered or has no embedder
    wired (`vector_cache is None` — e.g. a `MockEmbedder`-less build).

    Walks every configured root, embeds every block whose `sha256`
    isn't already cached (no-op entirely on an already-warm root), in
    batches of `_MD_WARMUP_BATCH_SIZE`, then flushes so a
    killed-mid-warmup process still persists whatever it finished.

    Retries with backoff, **per batch** (gr457326). This pass runs
    exactly once per process, so the "until the next successful pass"
    this docstring used to promise was false — there is no next pass,
    and one timed-out batch left the cache cold for the process
    lifetime.
    Survivable when the process was one session's own container; the
    shared session server makes it every session on the machine,
    silently lexical, with the only trace a traceback in a log nobody
    reads. Measured twice: 2026-09-29T23:14Z after a `--recreate`, and
    2026-09-30T11:49Z on a watchdog bounce that landed mid-gate. The
    second pairing is structural rather than unlucky — a qland burst is
    exactly when gate load and HEAD-move bounces coincide.

    Batching is what makes the retry meaningful. Retrying alone would
    re-send a request that cannot fit its deadline: this embedder is the
    request-path one (`build_runtime`'s default `interactive=True`,
    15s × 2 — tuned for a single query embed, gripe 244419), and the
    whole miss set used to go out as one call. Batches fit that budget,
    and each cached batch narrows the miss list so a retry resumes
    instead of restarting. The alternative — building a second,
    batch-budget embedder here — was not taken: it duplicates the
    factory's wiring for one caller, and with batches the budget is no
    longer the binding constraint.

    The retry sits at the batch, not the pass. Dogfooding the first cut
    of this fix on the shared server (2026-09-30, four consecutive
    boots) found a pass-level retry is close to useless at bulk sizes:
    20137 blocks at 64 per batch is ~315 round-trips, so an error on
    batch 0 unwound the pass and every later attempt re-entered and died
    on batch 0 — zero batches landed in 1h36m. Two of those failures
    were `429 after queueing` returned in 0.6s, after which the old
    30s-floor ladder slept 60s and burned an attempt on a condition that
    had already cleared. Now only `EmbedderUnavailable` is retried, in
    place, honouring the `retry_after_s` the service's admission queue
    puts in its 429 body; a `ValueError` (dim mismatch, short vector
    list) still fails the pass immediately, because retrying a
    deterministic error would loop forever.

    What this still does not fix: twelve containers boot-warming the
    same tree against one embedder with no shared cache. That went up a
    layer to the closed embedder-capacity-ownership spec — do not
    re-plan it here.

    Failures still never block startup. The difference is that the
    outcome is recorded for `precis-status`
    (`md_index.vectors.record_warmup_state`), so a cold cache is
    answerable instead of silent.
    """
    hub = getattr(runtime, "hub", None)
    handler_for = getattr(hub, "handler_for", None)
    handler = handler_for("md") if handler_for is not None else None
    if handler is None:
        return
    embedder = getattr(handler, "embedder", None)
    if embedder is None or not hasattr(handler, "vector_cache"):
        return

    from precis.embedder import EmbedderUnavailable
    from precis.md_index.vectors import BatchErrorAction, record_warmup_state

    def _warm() -> bool:
        """Run one pass; True if it completed, False if it gave up.

        The return value drives the re-arm backoff — a caller that
        cannot tell a completed pass from an abandoned one would
        re-arm at the same rate against a dead embedder as a live one.
        """
        # Resolved here, on the warm thread, not at boot: resolving asks a
        # remote embedder for its model, and a dead embedder raised out of
        # boot and crash-looped the shared server (gr460206). A failed
        # probe is a cold pass; the next cold-cache search re-arms it.
        vector_cache = handler.vector_cache
        if vector_cache is None:
            record_warmup_state(
                "COLD: embedder unreachable — md search is lexical-only"
            )
            return False
        attempts: dict[int, int] = {}
        skipped: list[int] = []

        def _on_batch_done(done: int, count: int, added: int) -> None:
            """Publish live progress for `precis-status`.

            Without this the first `record_warmup_state` call is a batch
            error or the terminal state, so a cleanly-warming process
            renders NO `md_vector_warmup` row at all and the surface
            cannot tell "warming normally" from "never started"
            (gr459088 comment 7, caught 63s into a healthy pass).
            """
            suffix = f", {len(skipped)} skipped" if skipped else ""
            record_warmup_state(f"warming: batch {done}/{count} ({added} new{suffix})")

        def _on_batch_error(exc: Exception, index: int, count: int) -> BatchErrorAction:
            """Retry, skip or abort one batch; policy lives here.

            Only `EmbedderUnavailable` is retryable — its contract is
            "transiently unreachable" (429 / 5xx / connection), as
            opposed to a dim mismatch or a bad text, which stay
            `ValueError` / `RuntimeError` and must abort the pass.

            A retryable error that outlasts the per-batch budget SKIPS
            rather than aborts (gr459088): the batches after it are
            probably fine, and abandoning ~1200 of them to protect one
            is how a pass netted 32 vectors of 76k.
            """
            if not isinstance(exc, EmbedderUnavailable):
                return "abort"
            n = attempts[index] = attempts.get(index, 0) + 1
            if n >= _MD_WARMUP_BATCH_ATTEMPTS:
                skipped.append(index)
                log.warning(
                    "md index warmup skipping batch %d/%d after %d attempt(s): %s",
                    index + 1,
                    count,
                    n,
                    exc,
                )
                return "skip"
            # The service's own admission queue puts a `retry_after_s`
            # hint in its 429 body; prefer it over guessing.
            hint = getattr(exc, "retry_after_s", None)
            delay = (
                float(hint)
                if hint
                else min(
                    _MD_WARMUP_BACKOFF_S * (2 ** (n - 1)), _MD_WARMUP_BACKOFF_CAP_S
                )
            )
            log.warning(
                "md index warmup batch %d/%d failed (%s); retry %d/%d in %.1fs",
                index + 1,
                count,
                exc,
                n,
                _MD_WARMUP_BATCH_ATTEMPTS,
                delay,
            )
            record_warmup_state(
                f"warming: batch {index + 1}/{count}, "
                f"retry {n}/{_MD_WARMUP_BATCH_ATTEMPTS} ({type(exc).__name__})"
            )
            time.sleep(delay)
            return "retry"

        total_new = 0
        try:
            log.info("warming md index vector cache for %d root(s)", len(handler.roots))
            # Claim the row before the first embed: planning the batches
            # reads every block off disk, which is seconds on a large
            # tree, and a blank row during it is indistinguishable from
            # a pass that never started.
            record_warmup_state("warming: starting")
            for alias, root in handler.roots.items():
                idx = handler.cache.get(root)
                blocks = [b for _, b in idx.all_blocks()]
                total_new += vector_cache.embed_missing(
                    blocks,
                    embedder,
                    batch_size=_MD_WARMUP_BATCH_SIZE,
                    batch_chars=_MD_WARMUP_BATCH_CHARS,
                    on_batch_error=_on_batch_error,
                    on_batch_done=_on_batch_done,
                )
                log.debug("md index root %r warmed (%d blocks)", alias, len(blocks))
            vector_cache.flush()
            if skipped:
                log.warning(
                    "md index vector cache warmed with gaps: %d new embedding(s), "
                    "%d batch(es) skipped (first: %d)",
                    total_new,
                    len(skipped),
                    skipped[0] + 1,
                )
                record_warmup_state(
                    f"warm with gaps ({total_new} new, {len(skipped)} "
                    f"batch(es) skipped)"
                )
                # A pass that skipped is not a clean success: the
                # re-arm's backoff should keep stepping so the skipped
                # batches get another chance without hammering.
                return False
            log.info("md index vector cache warm: %d new embedding(s)", total_new)
            record_warmup_state(f"warm ({total_new} new embedding(s))")
            return True
        except Exception as exc:
            # Persist whatever the batches before the failure cached, so a
            # later re-arm resumes rather than restarting (embed_missing
            # re-computes the miss list from the cache).
            vector_cache.flush()
            log.exception(
                "background md index warmup failed; md search is lexical-only "
                "for the blocks it did not reach"
            )
            record_warmup_state(
                f"COLD: {type(exc).__name__} — md search is lexical-only "
                f"({total_new} cached before the failure)"
            )
            return False

    import threading

    # Re-arm (gr457326 Do-next 2b). The boot pass is a single shot
    # against whatever the embedder happens to be doing at boot, and on
    # the shared session server the checkout watchdog restarts this
    # process every few minutes during a qland burst — so the pass
    # repeatedly spends its budget in the worst window and then stays
    # dead for the rest of a process life that may be shorter than the
    # next quiet period. Measured 2026-10-01T00:19Z: the pass gave up
    # while the embedder was busy, and `inflight` was 0 three minutes
    # later with no way to go back.
    #
    # The trigger is a cold-cache md search rather than a timer: it costs
    # nothing when nobody searches, it fires exactly when someone is
    # about to get degraded results, and a timer asleep for an hour is
    # indistinguishable from a wedged thread (which is the shape of the
    # bug this is fixing, so repeating it would be a poor trade).
    # The cooldown backs off on consecutive failures, which the flat 60s
    # version did not — found by dogfooding this fix on 2026-10-01: a
    # pass against a down embedder costs ~2 min of retries, and with the
    # re-arm on a 60s floor every searching session on the machine can
    # start one a minute. Against a service that *sheds* rather than
    # queues (gr458940) that is the warm pass amplifying the 429 storm it
    # is a victim of. Doubling per consecutive failure, reset on success,
    # keeps a healthy embedder responsive and a dead one quiet.
    running = threading.Lock()
    last_finished = [0.0]
    consecutive_failures = [0]

    def _cooldown_s() -> float:
        return min(
            _MD_WARMUP_REARM_COOLDOWN_S * (2 ** consecutive_failures[0]),
            _MD_WARMUP_REARM_COOLDOWN_CAP_S,
        )

    def _run_guarded() -> None:
        try:
            consecutive_failures[0] = 0 if _warm() else consecutive_failures[0] + 1
        finally:
            last_finished[0] = time.monotonic()
            running.release()

    def _start() -> bool:
        """Start a warm pass unless one is running or cooling down.

        Returns whether a thread was started — the md handler ignores
        it, tests assert on it. Non-blocking by construction: a caller
        on the request path must never wait for an embed.
        """
        if not running.acquire(blocking=False):
            return False
        if last_finished[0] and (time.monotonic() - last_finished[0] < _cooldown_s()):
            running.release()
            return False
        threading.Thread(
            target=_run_guarded, name="precis-md-index-warmup", daemon=True
        ).start()
        return True

    handler.rearm_warmup = _start
    _start()


def _log_version_banner() -> None:
    """Emit a one-line ``version @ sha (branch) [provenance]`` boot banner.

    Reuses the same collector that backs ``get {"path": "skill/get",
    "id": "precis-status"}`` so the log line and the on-demand surface can
    never disagree. Best-effort — a broken collector must not stop boot.
    """
    try:
        from precis.handlers.skill import _collect_build_info

        fields = dict(_collect_build_info())
        log.info(
            "precis-mcp %s @ %s (%s) [%s] %s",
            fields.get("version", "?"),
            fields.get("git_sha_short", "unknown"),
            fields.get("git_branch", "unknown"),
            fields.get("served_from", "unknown"),
            fields.get("source_path", ""),
        )
    except Exception:  # pragma: no cover — banner must never break boot
        log.debug("version banner failed", exc_info=True)


#: Network transports FastMCP supports besides the stdio default. Named
#: here (not inline) so ``_run_network_transport`` and the CLI's
#: ``--transport`` choices share one list.
_NETWORK_TRANSPORTS = ("sse", "streamable-http")


def _check_bearer_token(header_value: str | None, expected: str) -> bool:
    """Pure token check: ``Authorization: Bearer <expected>`` compared in
    constant time (``secrets.compare_digest`` — a plain ``==`` short-
    circuits on the first mismatched byte, letting a timing attack narrow
    the token one character at a time).

    Split out from the ASGI middleware below so it's unit-testable without
    a Starlette request object (spec: "unit-test the token middleware
    ... else the check function").
    """
    if not header_value:
        return False
    try:
        return secrets.compare_digest(header_value, f"Bearer {expected}")
    except TypeError:
        # Non-ASCII credentials are never one of the minted token shapes.
        return False


def _sdk_session_ownership_supported() -> bool:
    """Personal tokens require the tested MCP 1.30+ owner-validation hooks.

    The broad legacy dependency range also supports stdio and install/slice
    deployments. Keep those working, but never enable personal data on an
    SDK that treats every bearer as the same owner. Check the supported
    version family and actual hooks that capture/check session owners.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        from mcp.server.auth.provider import AccessToken
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        installed = re.match(r"1\.(\d+)\.", version("mcp"))
        check = StreamableHTTPSessionManager._handle_stateful_request
        capture = StreamableHTTPSessionManager._admit_session
        return bool(
            installed
            and int(installed[1]) >= 30
            and "subject" in AccessToken.model_fields
            and {"authorization_context", "_session_owners"}
            <= set(check.__code__.co_names)
            and "_session_owners" in capture.__code__.co_names
        )
    except (ImportError, AttributeError, PackageNotFoundError):
        return False


_TOKEN_DOMAINS_ENV = "PRECIS_MCP_TOKEN_DOMAINS"
_SCOPE_DOMAIN = "precis.domain"


def _token_domains(raw: str) -> dict[str, Domain]:
    """Resolve operator-supplied SHA-256 bearer digests at startup."""
    from precis.runtime.scope import DOMAINS

    if not raw.strip():
        return {}
    error = (
        f"{_TOKEN_DOMAINS_ENV} must be a JSON object mapping lowercase SHA-256 "
        f"bearer digests to registered domains ({', '.join(sorted(DOMAINS))})"
    )
    try:
        bindings = json.loads(raw)
    except ValueError:
        raise ValueError(error) from None
    if not isinstance(bindings, dict):
        raise ValueError(error)
    domains = {}
    for digest, name in bindings.items():
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(error)
        if not isinstance(name, str) or name not in DOMAINS:
            raise ValueError(error)
        domains[digest] = DOMAINS[name]
    return domains


def _install_token_auth(
    app: Any,
    *,
    token: str | None,
    slice_dir: Any = None,
    store: Any = None,
    personal_path: str | None = "/mcp",
    oauth_config: Any = None,
    classes: frozenset[str] | None = None,
) -> None:
    """Wrap a FastMCP-built Starlette ``app`` (``sse_app()`` /
    ``streamable_http_app()``) with a bearer-token gate.

    Every content request carries an install, slice, personal, OAuth or
    capability bearer.
    Configured OAuth discovery is public. OAuth requests bind their user and
    app grant separately from API-token IDs; session ownership includes the
    grant, and dispatch rechecks live credentials and consented capabilities.
    Personal and OAuth tokens stamp stable owner/credential IDs; these stamps
    are cleared before checking each request. No authority lives in a
    middleware ContextVar. The SDK's authenticated-user owner map binds
    server-issued streamable session IDs to an immutable identity and
    rejects cross-owner GET/POST/DELETE before the response router runs.
    Unknown sessions require reinitialization. Personal credentials are
    accepted only on ``personal_path``; legacy SSE remains anonymous for
    personal data. Personal tools are scoped to the registered private
    kinds and their exact help reads at dispatch; other content requests refuse at the
    MCP request boundary. Never applied to stdio.

    ``precis_cap_`` capability tokens (gr595554) stamp a
    :class:`~precis.mcp_identity.CapabilityIdentity` — a consumer, never a
    personal principal — gated per call at dispatch by the token's own
    kinds/verbs allow-list. They share the streamable-HTTP-only rule: the
    URL-embedded carriage lives on ``/podcast/*`` (the ``feed`` scope),
    not on the MCP endpoint, whose auth rules forbid query credentials.

    ``classes`` (``PRECIS_MCP_CREDENTIAL_CLASSES``, parsed by
    :func:`precis.mcp_identity.credential_classes`) names the bearer classes
    this gate accepts — ``install``, ``slice``, ``personal``, ``capability``,
    ``oauth``; ``None`` means all five. A credential of a class that is not
    accepted gets the ordinary 401 with the OAuth challenge, identical to a
    wrong token, and its class's store lookup is never made. Without
    ``oauth`` the gate serves no OAuth discovery and no challenge. ``install``
    accepted with an empty ``token`` raises ``ValueError``; the install
    check never runs against an empty token.

    ``slice_dir`` (``PRECIS_MCP_SLICE_TOKEN_DIR``, the mounted
    ``/run/precis-slice-tokens`` on the shared session server) enables the
    second credential shape (gr543694): a ``td<id>.<hex>`` bearer
    validated against a grant file ``run_slice`` minted at submit and
    deletes at poll. A validated grant is stamped into the ASGI scope so
    the dispatch path attributes the call to its slice
    (:mod:`precis.slice_tokens`). Since td575705 G1 the stamps also bind
    the call's write principal (:mod:`precis.principal`): ``install`` on
    the install bearer, ``slice:<grant>:<role>`` on a grant,
    ``personal:<token_id>`` on a personal token — and a slice
    principal's writes are scope-gated in dispatch.
    """
    from starlette.authentication import AuthCredentials
    from starlette.datastructures import Headers
    from starlette.responses import JSONResponse, PlainTextResponse, Response

    from precis import mcp_identity, principal, security_txt, slice_tokens
    from precis.oauth import store as oauth_store
    from precis.oauth_transport import challenge, metadata, metadata_path

    domains = (
        _token_domains(os.environ.get(_TOKEN_DOMAINS_ENV, ""))
        if personal_path is not None
        else {}
    )
    accepted = (
        frozenset(mcp_identity.CREDENTIAL_CLASSES) if classes is None else classes
    )
    if "install" in accepted and not token:
        raise ValueError(
            f"{mcp_identity.CREDENTIAL_CLASSES_ENV} accepts 'install' but no "
            "install token is configured"
        )
    if "oauth" not in accepted:
        # A gate that refuses OAuth tokens must not publish discovery or a
        # challenge that sends clients to sign in for one.
        oauth_config = None
    install_ok = "install" in accepted
    slice_ok = "slice" in accepted
    oauth_ok = "oauth" in accepted and oauth_config is not None
    personal_ok = "personal" in accepted
    capability_ok = "capability" in accepted
    #: Bearer prefixes of the accepted store-backed classes: only these can
    #: trip the SDK-ownership 503 below.
    store_prefixes = tuple(
        prefix
        for ok, prefix in (
            (personal_ok, mcp_identity.TOKEN_PREFIX),
            ("oauth" in accepted, oauth_store.ACCESS_PREFIX),
            (capability_ok, mcp_identity.CAP_TOKEN_PREFIX),
        )
        if ok
    )

    class _TokenAuthMiddleware:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app
            self.ownership_supported = _sdk_session_ownership_supported()

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return
            for key in (
                _STARTUP_STORE,
                _SCOPE_DOMAIN,
                mcp_identity.SCOPE_USER_ID,
                mcp_identity.SCOPE_TOKEN_ID,
                mcp_identity.SCOPE_OAUTH_IDENTITY,
                mcp_identity.SCOPE_CAPABILITY,
                slice_tokens.SCOPE_SLICE_ID,
                slice_tokens.SCOPE_AGENTLOG_ID,
                slice_tokens.SCOPE_GRANT_SCOPE,
                slice_tokens.SCOPE_GRANT_REFS,
                principal.SCOPE_INSTALL,
                "user",
                "auth",
            ):
                scope.pop(key, None)
            if scope.get("method") in {"GET", "HEAD"} and scope.get("path") == (
                security_txt.PATH
            ):
                await PlainTextResponse(security_txt.render())(scope, receive, send)
                return
            if scope.get("method") in {"GET", "HEAD"}:
                # Brand assets are public like security.txt: the connector's
                # icon fetch happens before any credential exists (gr633600).
                icon = icons.for_path(scope.get("path", ""))
                if icon is not None:
                    body, media_type = icon
                    await Response(
                        body,
                        media_type=media_type,
                        headers=icons.CACHE_HEADERS,
                    )(scope, receive, send)
                    return
            if (
                oauth_config is not None
                and personal_path is not None
                and scope.get("method") in {"GET", "HEAD"}
                and scope.get("path")
                in {
                    "/.well-known/oauth-protected-resource",
                    metadata_path(oauth_config),
                }
            ):
                await JSONResponse(metadata(oauth_config))(scope, receive, send)
                return
            header = Headers(scope=scope).get("authorization")
            if install_ok and token and _check_bearer_token(header, token):
                scope[principal.SCOPE_INSTALL] = True
                await self._authorized(scope, receive, send, "precis-install")
                return
            grant = slice_tokens.grant(slice_dir, header) if slice_ok else None
            if grant is not None:
                scope[slice_tokens.SCOPE_SLICE_ID] = grant.slice_id
                if grant.agentlog_id is not None:
                    scope[slice_tokens.SCOPE_AGENTLOG_ID] = grant.agentlog_id
                if grant.scope is not None:
                    scope[slice_tokens.SCOPE_GRANT_SCOPE] = grant.scope
                    scope[slice_tokens.SCOPE_GRANT_REFS] = grant.refs
                await self._authorized(
                    scope, receive, send, "precis-slice", subject=grant.slice_id
                )
                return
            if store is not None and header and header.startswith("Bearer "):
                raw = header.removeprefix("Bearer ")
                if raw.startswith(store_prefixes) and not self.ownership_supported:
                    response = JSONResponse(
                        {
                            "error": "personal tokens require SDK session-owner validation",
                            "next": "upgrade MCP to a compatible 1.30+ release; run uv sync for this checkout",
                        },
                        status_code=503,
                        headers={"Cache-Control": "no-store"},
                    )
                    await response(scope, receive, send)
                    return
                if oauth_ok and raw.startswith(oauth_store.ACCESS_PREFIX):
                    try:
                        oauth_identity = await anyio.to_thread.run_sync(
                            oauth_store.resolve_access_token, store, raw, oauth_config
                        )
                    except Exception:
                        await JSONResponse(
                            {"error": "authentication unavailable"},
                            status_code=503,
                            headers={"Cache-Control": "no-store"},
                        )(scope, receive, send)
                        return
                    if oauth_identity is not None:
                        if personal_path is None or scope.get("path") != personal_path:
                            await JSONResponse(
                                {
                                    "error": "OAuth tokens require the streamable HTTP endpoint"
                                },
                                status_code=403,
                                headers={"Cache-Control": "no-store"},
                            )(scope, receive, send)
                            return
                        scope[_STARTUP_STORE] = store
                        scope[mcp_identity.SCOPE_OAUTH_IDENTITY] = oauth_identity
                        await self._authorized(
                            scope,
                            receive,
                            send,
                            f"precis-oauth:{oauth_identity.client_id}",
                            subject=f"{oauth_identity.user_id}:{oauth_identity.grant_id}",
                        )
                        return
                identity = capability = None
                try:
                    if personal_ok:
                        identity = await anyio.to_thread.run_sync(
                            mcp_identity.resolve_user_token, store, raw
                        )
                    if identity is None and capability_ok:
                        capability = await anyio.to_thread.run_sync(
                            mcp_identity.resolve_capability_token, store, raw
                        )
                except Exception:
                    # Do not attach exception messages or credentials to logs.
                    response = JSONResponse(
                        {"error": "authentication unavailable"}, status_code=503
                    )
                    await response(scope, receive, send)
                    return
                if identity is not None:
                    if personal_path is None or scope.get("path") != personal_path:
                        response = JSONResponse(
                            {
                                "error": "personal tokens require streamable HTTP",
                                "next": "connect to the streamable HTTP MCP endpoint",
                            },
                            status_code=403,
                            headers={"Cache-Control": "no-store"},
                        )
                        await response(scope, receive, send)
                        return
                    scope[_STARTUP_STORE] = store
                    scope[mcp_identity.SCOPE_USER_ID] = identity.user_id
                    scope[mcp_identity.SCOPE_TOKEN_ID] = identity.token_id
                    await self._authorized(
                        scope,
                        receive,
                        send,
                        "precis-user",
                        subject=str(identity.user_id),
                    )
                    return
                if capability is not None:
                    if personal_path is None or scope.get("path") != personal_path:
                        response = JSONResponse(
                            {
                                "error": "capability tokens require streamable HTTP",
                                "next": "connect to the streamable HTTP MCP endpoint",
                            },
                            status_code=403,
                            headers={"Cache-Control": "no-store"},
                        )
                        await response(scope, receive, send)
                        return
                    scope[mcp_identity.SCOPE_CAPABILITY] = capability
                    await self._authorized(
                        scope,
                        receive,
                        send,
                        "precis-cap",
                        subject=str(capability.token_id),
                    )
                    return
            headers = {"Cache-Control": "no-store"}
            if oauth_config is not None and personal_path is not None:
                headers["WWW-Authenticate"] = challenge(oauth_config)
            response = JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers=headers
            )
            await response(scope, receive, send)

        async def _authorized(
            self,
            scope: Scope,
            receive: Receive,
            send: Send,
            client_id: str,
            *,
            subject: str | None = None,
        ) -> None:
            if domains and scope.get("path") == personal_path:
                # This path is reached only after a credential has validated.
                header = Headers(scope=scope)["authorization"]
                raw = header.removeprefix("Bearer ")
                domain = domains.get(hashlib.sha256(raw.encode("latin-1")).hexdigest())
                if domain is not None:
                    scope[_SCOPE_DOMAIN] = domain
            # The SDK compares client_id + issuer + subject with the
            # owner recorded when it minted the session. No raw bearer
            # is copied into SDK contexts or reusable session objects.
            if self.ownership_supported:
                from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
                from mcp.server.auth.provider import AccessToken

                scope["user"] = AuthenticatedUser(
                    AccessToken(
                        token="", client_id=client_id, subject=subject, scopes=[]
                    )
                )
                scope["auth"] = AuthCredentials([])

            async def send_with_hint(message: Any) -> None:
                if (
                    message["type"] == "http.response.start"
                    and message["status"] == 404
                    and Headers(scope=scope).get(MCP_SESSION_ID_HEADER) is not None
                ):
                    message = dict(message)
                    message["headers"] = [
                        *message.get("headers", []),
                        (b"mcp-session-error", b"reinitialize"),
                        (b"cache-control", b"no-store"),
                    ]
                await send(message)

            await self.app(scope, receive, send_with_hint)

    app.add_middleware(_TokenAuthMiddleware)


#: Status codes the streamable-HTTP session layer answers for the session
#: failures worth correlating (gr538272): ``404 Session not found`` for an
#: id the session manager forgot, ``400`` for a request that needed one.
_SESSION_LOG_STATUSES = frozenset({400, 404})

#: Bytes of the response body a session-failure log line may carry. The
#: SDK's session errors are short JSON-RPC bodies; the cap keeps a
#: pathological body from blowing up the line.
_SESSION_LOG_BODY_CAP = 2048

#: Chars of one client-supplied JSON-RPC method name a failure line
#: keeps, and how many names it lists: the names are client controlled,
#: so they are bounded as well as escaped before they reach the log
#: (review td661882).
_SESSION_LOG_METHOD_CAP = 80
_SESSION_LOG_METHODS_MAX = 8

#: Scope key the /mcp edge middlewares share the buffered request body
#: under, as ``(body, complete)`` — ``complete`` is False when reading
#: stopped before the terminal ``http.request`` message. The session-log
#: middleware buffers every POST that passed the bearer gate so a
#: failure line can name the JSON-RPC method; the recovery middleware
#: reads the share instead of draining the replayed channel a second
#: time.
_SCOPE_MCP_BODY = "precis.mcp_body"

#: ASGI methods that act on an established streamable-HTTP session — a
#: missing ``Mcp-Session-Id`` is always a failure for them (gr660591).
#: Other methods get the SDK's own answer (e.g. 405 with ``Allow``).
_SESSION_SCOPED_METHODS = frozenset({"POST", "GET", "DELETE"})


def _session_id_hash(scope: Scope) -> str:
    """sha256 hex[:8] of the request's ``Mcp-Session-Id``, ``-`` if absent.

    The raw session id never reaches the log — the hash is enough to
    correlate a 404 with the session's create/teardown lines (gr538272).
    Absent is the resend-without-id case that answers 400.
    """
    from starlette.datastructures import Headers

    session_id = Headers(scope=scope).get(MCP_SESSION_ID_HEADER)
    if not session_id:
        return "-"
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8]


def _rpc_methods(body: bytes) -> frozenset[str]:
    """JSON-RPC ``method`` names in an /mcp POST body — batch or single.

    Empty for anything that is not a JSON request message we can read (a
    bare response, an unparseable or truncated body): none of those can
    carry an ``initialize``. A body nested past the interpreter's limit
    fails ``json.loads`` with ``RecursionError``, not ``ValueError`` —
    it counts as unreadable here too (the SDK could not parse it
    either); letting it escape would turn the refusal path — and the
    failure-line emit — into a 500 (review td661882).
    """
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return frozenset()
    messages = payload if isinstance(payload, list) else [payload]
    return frozenset(
        message["method"]
        for message in messages
        if isinstance(message, dict) and isinstance(message.get("method"), str)
    )


def _escape_log_text(text: str, *, cap: int) -> str:
    """Bounded single-line rendering of client-controlled log text.

    Non-printable characters become their ``repr`` escapes
    (``\\n`` → ``\\\\n``, ``\\x01`` → ``\\\\x01``), so a value carrying a
    newline or terminal bytes cannot forge a second log line (review
    td661882)."""
    clipped = text[:cap]
    if len(text) > cap:
        clipped += "…"
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in clipped)


def _session_log_excerpt(raw: bytes) -> str:
    """Response body for a failure line, sanitized like the wire logs.

    The SDK's 400 on a request it cannot validate echoes Pydantic's
    ``str``, whose per-error lines carry the client's ``input_value``
    verbatim — private tool arguments — and this logger sits outside
    ``_PROTOCOL_PAYLOAD_FILTER``'s logger set (review td661882). A
    JSON-RPC error body is reduced to ``code`` + ``message`` under the
    filter's own rules: a validation dump keeps only its static first
    line (count + model title — the location lines hold client keys),
    ``input_value`` spans are cut and credential shapes masked.
    Anything else logs as bounded, escaped text.
    """
    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            message = error["message"]
            if re.search(r"\b\d+ validation errors? for ", message):
                message = message.splitlines()[0]
            code = error.get("code")
            text = f"{code}: {message}" if isinstance(code, int) else message
    text = text.partition("Message was:")[0]
    text = _mask_protocol_secrets(_strip_protocol_input_values(text))
    return _escape_log_text(text, cap=_SESSION_LOG_BODY_CAP)


async def _buffer_request_body(
    receive: Receive, *, cap: int = DEFAULT_MAX_REQUEST_BODY_SIZE
) -> tuple[bytes, bool, Receive]:
    """Read the request body ahead of the app; return ``(body, complete,
    replay)``.

    ``replay`` hands the buffered messages back downstream, so the edge
    may read the body and the app still receives it whole. ``complete``
    is False when reading stopped early — the body ran past ``cap``
    (which the SDK refuses at the same size anyway) or the channel
    reported something else mid-body; the replay then returns the
    buffered prefix and falls through to the live channel.
    """
    chunks: list[Message] = []
    total = 0
    complete = False
    while True:
        message = await receive()
        chunks.append(message)
        if message["type"] != "http.request":
            break
        total += len(message.get("body", b""))
        if not message.get("more_body", False):
            complete = True
            break
        if total >= cap:
            break
    pending = iter(chunks)

    async def replay() -> Message:
        try:
            return next(pending)
        except StopIteration:
            return await receive()

    body = b"".join(
        message.get("body", b"")
        for message in chunks
        if message["type"] == "http.request"
    )
    return body, complete, replay


def _install_session_recover(app: Any, *, mcp_path: str) -> None:
    """Answer a session-id-less non-initialize request like a stale session.

    The SDK answers the same request ``400 Bad Request: Missing session
    ID`` — it admits a fresh transport, then refuses it — and claude.ai's
    connector does not re-initialize on a 400, so a connector that drops
    the header leaves the chat looking dead (gr660591). A stale id
    already answers ``404`` with ``mcp-session-error: reinitialize`` and
    clients recover from that, so a request that names no live session at
    all gets the identical answer: from the client's side its session is
    gone either way. An ``initialize`` POST — the one request that must
    arrive without an id — still passes through untouched; anything else
    (a bare ``notifications/initialized``, ``tools/call``, a GET/DELETE,
    a body that isn't readable JSON-RPC) is answered here and never
    reaches the SDK, which also means the SDK stops spending a fresh
    session transport on each refusal.

    Install BEFORE both :func:`_install_session_log` and
    :func:`_install_token_auth` — innermost of the three, so its
    synthesized 404 passes back out through the failure logger and an
    unauthenticated caller still earns its 401 first, exactly as today.
    """
    from starlette.datastructures import Headers
    from starlette.responses import Response

    # Same shape the SDK's session manager produces for a stale id.
    session_gone_body = JSONRPCError(
        jsonrpc="2.0",
        id="server-error",
        error=ErrorData(code=INVALID_REQUEST, message="Session not found"),
    ).model_dump_json(by_alias=True, exclude_none=True)

    class _SessionRecoverMiddleware:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if (
                scope["type"] != "http"
                or scope.get("path") != mcp_path
                or scope.get("method") not in _SESSION_SCOPED_METHODS
                or Headers(scope=scope).get(MCP_SESSION_ID_HEADER) is not None
            ):
                await self.app(scope, receive, send)
                return
            opens = False
            if scope["method"] == "POST":
                buffered = scope.get(_SCOPE_MCP_BODY)
                if buffered is None:
                    body, complete, receive = await _buffer_request_body(receive)
                else:
                    body, complete = buffered
                opens = complete and "initialize" in _rpc_methods(body)
            if opens:
                await self.app(scope, receive, send)
                return
            await Response(
                session_gone_body,
                status_code=404,
                media_type="application/json",
                headers={
                    "mcp-session-error": "reinitialize",
                    "cache-control": "no-store",
                },
            )(scope, receive, send)

    app.add_middleware(_SessionRecoverMiddleware)


def _install_session_log(app: Any, *, mcp_path: str) -> None:
    """Add a pure-ASGI observer logging /mcp session failures.

    The SDK's session manager answers ``404 Session not found`` for an id
    it dropped (idle timeout, restart) and ``400`` for a resend that
    arrived without one — and neither of its own log lines carries the
    id, so a client 'Error POSTing to endpoint' can't be matched to a
    session (gr538272). claude.ai's connector dropped the id outright on
    non-initialize calls (gr660591), so the line now also carries the
    request's JSON-RPC method and an excerpt of the error body — the
    method is what a missing-id report needs upstream. Both are client
    controlled and this logger sits outside the protocol payload
    filters, so the excerpt goes through :func:`_session_log_excerpt`
    (JSON-RPC error bodies keep ``code`` + a sanitized ``message`` —
    an SDK validation dump reduces to its static first line instead of
    echoing the client's ``input_value``) and the method names through
    :func:`_escape_log_text`, which bounds them and escapes control
    characters so a hostile name cannot forge a second line (review
    td661882). The middleware still only observes: it buffers the POST
    body and replays it untouched (shared with
    :func:`_install_session_recover` under ``_SCOPE_MCP_BODY``), wraps
    ``send`` to read the status and collect
    the response body, and never changes either (the MCP spec requires
    the 404). The idle-timeout teardown itself logs inside the SDK's
    session task — not reachable from here; what reaches our code is the
    404 on the client's next request.

    Install AFTER :func:`_install_session_recover` — its synthesized
    missing-id 404 is itself a session failure worth logging — and
    BEFORE :func:`_install_token_auth`, so the middleware lands inside
    the bearer gate: a buffer outside it would drain the POST body
    before authentication, and an upload that never finishes would
    delay an unauthenticated caller's 401 indefinitely (review
    td661882).
    """

    class _SessionLogMiddleware:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http" or scope.get("path") != mcp_path:
                await self.app(scope, receive, send)
                return
            body = b""
            if scope.get("method") == "POST":
                body, complete, receive = await _buffer_request_body(receive)
                scope[_SCOPE_MCP_BODY] = (body, complete)
            state: dict[str, Any] = {"status": None, "body": bytearray(), "done": False}

            def emit() -> None:
                if state["status"] is None or state["done"]:
                    return
                state["done"] = True
                try:
                    names = sorted(_rpc_methods(body))
                    methods = (
                        "+".join(
                            _escape_log_text(name, cap=_SESSION_LOG_METHOD_CAP)
                            for name in names[:_SESSION_LOG_METHODS_MAX]
                        )
                        or "-"
                    )
                    if len(names) > _SESSION_LOG_METHODS_MAX:
                        methods += f" (+{len(names) - _SESSION_LOG_METHODS_MAX} more)"
                    excerpt = _session_log_excerpt(bytes(state["body"]))
                except Exception:
                    # Same rule as _ProtocolPayloadFilter: emit a fully
                    # safe line or none of the client-derived parts —
                    # never half-sanitized text, and never break the
                    # send path over a diagnostics failure.
                    methods, excerpt = "-", "(details unavailable)"
                log.warning(
                    "mcp %s %s -> %d session=%s rpc=%s body=%s",
                    scope["method"],
                    mcp_path,
                    state["status"],
                    _session_id_hash(scope),
                    methods,
                    excerpt,
                )

            async def send_logged(message: Message) -> None:
                if (
                    message["type"] == "http.response.start"
                    and message["status"] in _SESSION_LOG_STATUSES
                ):
                    state["status"] = message["status"]
                elif (
                    message["type"] == "http.response.body"
                    and state["status"] is not None
                    and not state["done"]
                ):
                    buffered = state["body"]
                    room = _SESSION_LOG_BODY_CAP - len(buffered)
                    if room > 0:
                        buffered += message.get("body", b"")[:room]
                    if not message.get("more_body", False) or room <= 0:
                        emit()
                await send(message)

            try:
                await self.app(scope, receive, send_logged)
            finally:
                emit()

    app.add_middleware(_SessionLogMiddleware)


#: The verbs a ``--read-only`` serve keeps (the sandbox_run read MCP).
#: Every other registered tool is removed before the transport starts.
READ_ONLY_VERBS = frozenset({"get", "search"})


#: What a ``--read-only`` dispatch serve answers for a request its gate cannot
#: judge as a read of one allowed kind.
_READ_ONLY_UNJUDGED = (
    "[error:BadInput] this request is not served by the sandbox read-only MCP: "
    'it must be a read, one call or a {"calls": [...]} batch, each with a '
    '"path" of "<kind>/get" (the search tool takes "t" instead)'
)


def _kind_gated(verb: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a read tool so ``kind=`` outside the sandbox allow-list
    (:data:`precis.workers.executors._sandbox_read_mcp.READ_KIND_ALLOWLIST`)
    is refused before dispatch — no live fetch, no paid call (gr496511)."""
    from mcp.types import CallToolResult, TextContent

    from precis.workers.executors._sandbox_read_mcp import kind_refusal

    @functools.wraps(fn)
    async def gated(**kwargs: Any) -> Any:
        body = kind_refusal(verb, kwargs.get("kind"))
        if body is not None:
            return CallToolResult(
                content=[TextContent(type="text", text=body)], isError=True
            )
        return await fn(**kwargs)

    return gated


def _kind_gated_dispatch(tool: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """The ``dispatch`` profile's :func:`_kind_gated`: the tool takes one JSON
    object, so each call of the request (a batch has several) is judged as its
    legacy twin ``kind_refusal(verb, kind)``, kind from the path or ``t``.
    One refused call refuses the request. A call the wire adapter cannot judge,
    a call that is not a read, and a batch that cannot be read, are refused too
    (``kind_refusal`` itself lets an unknown verb through, so they are caught
    before it)."""
    from mcp.types import CallToolResult, TextContent

    from precis.mcpd import gates
    from precis.mcpd.host import get_host
    from precis.mcpd.wire import Refusal
    from precis.workers.executors._sandbox_read_mcp import kind_refusal

    def refusal(arguments: Any) -> str | None:
        judged = gates.request_calls(get_host().registry, tool, arguments or {})
        if not judged:
            return _READ_ONLY_UNJUDGED
        for call in judged:
            if isinstance(call, Refusal):
                return _READ_ONLY_UNJUDGED
            verb, payload = call
            if verb not in READ_ONLY_VERBS:
                return _READ_ONLY_UNJUDGED
            body = kind_refusal(verb, payload.get("kind"))
            if body is not None:
                return body
        return None

    @functools.wraps(fn)
    async def gated(arguments: Any, ctx: Any = None) -> Any:
        body = refusal(arguments)
        if body is not None:
            return CallToolResult(
                content=[TextContent(type="text", text=body)], isError=True
            )
        return await fn(arguments, ctx)

    return gated


def _restrict_to_read_verbs(fastmcp: FastMCP) -> None:
    """Remove every tool not in :data:`READ_ONLY_VERBS` from ``fastmcp``.

    The enforcement lives here, in the serving process, so nothing a
    client sends can reach ``put``/``edit``/``delete``/``tag``/``link``:
    FastMCP answers a call to a removed tool with "Unknown tool". The
    ``command`` profile is refused outright because its single
    ``precis(command)`` tool dispatches to every verb. The remaining set
    is re-read and checked, so a tool registered by some other path
    fails the startup instead of being served.

    Records the read-only serve through ``runtime.scope``'s module flag
    AFTER the command-profile check — a refused startup must not leave
    the process scoped ``read`` (the earlier env-var stamp did exactly
    that, and also leaked read scope across a pytest process's later
    tests; gr512233 round-2 review). ``current_scope()`` reads the flag
    so recipe surfaces (skill bodies, later ``Next:``/``next=``) hide
    write material on this connection.
    """
    if _mcp_profile() == "command":
        raise ValueError(
            "precis serve: --read-only needs the dispatch or typed profile (the "
            "command profile's single tool dispatches write verbs); unset "
            f"{_MCP_PROFILE_ENV}"
        )
    from precis.runtime.scope import note_serve_read_only

    note_serve_read_only()
    for tool in fastmcp._tool_manager.list_tools():
        if tool.name not in READ_ONLY_VERBS:
            fastmcp.remove_tool(tool.name)
        elif _dispatch_profile():
            tool.fn = _kind_gated_dispatch(tool.name, tool.fn)
        else:
            tool.fn = _kind_gated(tool.name, tool.fn)
    left = {t.name for t in fastmcp._tool_manager.list_tools()}
    if not left <= READ_ONLY_VERBS:
        raise ValueError(  # pragma: no cover - defensive
            f"precis serve: --read-only left non-read tools {sorted(left - READ_ONLY_VERBS)}"
        )


def _run_network_transport(
    *,
    transport: str,
    host: str,
    port: int,
    token: str | None,
    fd: int | None = None,
    uds: str | None = None,
) -> None:
    """Serve ``mcp`` over ``sse``/``streamable-http`` with the token gate.

    Mirrors ``FastMCP.run_sse_async`` / ``run_streamable_http_async``
    (same ``uvicorn.Config``/``uvicorn.Server`` shape those use
    internally) but builds the Starlette app ourselves so
    :func:`_install_token_auth` can wrap it BEFORE ``uvicorn`` starts
    serving — ``FastMCP.run()`` gives no hook to inject middleware, so
    this is the "simplest header check the framework allows" without
    forking the library. :func:`_install_session_log` wraps the same way
    to correlate /mcp 400/404s with a session-id hash (gr538272).

    ``fd`` serves on an already-listening socket inherited from
    :mod:`precis.mcp_supervisor` instead of binding ``host:port``, so the
    port stays bound across server restarts (gr459481). ``uds`` serves on
    a unix socket at that path instead (uvicorn sets it ``0o666``); the
    sandbox_run read MCP uses it so a ``--network none`` container can
    reach its callback through a bind mount. On streamable-http,
    :func:`_install_session_recover` sits innermost and turns a
    session-id-less non-initialize request into the same ``404`` +
    ``mcp-session-error: reinitialize`` a stale id gets (gr660591);
    :func:`_install_session_log` wraps it to correlate /mcp 400/404s
    with a session-id hash, the request's JSON-RPC method and a
    sanitized error-body excerpt. Both install BEFORE the bearer gate so
    their request-body reads happen after authentication — an unfinished
    upload can never delay a 401 (review td661882).

    ``PRECIS_MCP_CREDENTIAL_CLASSES`` (the bearer classes this gate
    accepts; unset means all) is read here and handed to
    :func:`_install_token_auth`. ``token`` may be ``None`` when ``install``
    is not accepted. Startup refuses (``ValueError``) when no accepted class
    can authenticate under the current configuration — an endpoint that
    would answer 401 to everyone is a misconfiguration, not a deployment.

    ``PRECIS_MCP_STATELESS_HTTP`` flips streamable-http to the SDK's
    per-request mode (gr660588): no session tracking, so the bearer
    gate's per-request authentication is the only identity check (the
    SDK's ``_session_owners`` map is never consulted) and
    :func:`_install_session_recover` is skipped — a missing session id
    is the mode's shape, not a failure.
    """
    import socket

    import anyio
    import uvicorn

    classes = mcp_identity.credential_classes(
        os.environ.get(mcp_identity.CREDENTIAL_CLASSES_ENV)
    )
    mcp.settings.host = host
    mcp.settings.port = port
    from urllib.parse import urlsplit

    from precis.oauth.config import OAuthConfig
    from precis.oauth_transport import configure_transport

    oauth_config = OAuthConfig.from_env()
    if oauth_config is not None:
        configure_transport(mcp, oauth_config)
        # Now the public resource origin is known, lead serverInfo.icons
        # with a fetchable https URL (the token gate below serves it
        # unauthenticated); the data-URI entry stays as fallback.
        resource = urlsplit(oauth_config.resource)
        _MCP_ICONS[:] = icons.mcp_icons(f"{resource.scheme}://{resource.netloc}")
    stateless = transport == "streamable-http" and _stateless_http_enabled()
    if stateless:
        # gr660588: opt-in per-request transport. Receipts are durable
        # (read_receipts, keyed on the owner) and the ledger groups by
        # owner+hour, so nothing here needs a session object to span
        # requests. The recover middleware's missing-id 404 is wrong in
        # this mode — no request carries a session id by design — so it
        # is skipped; the failure logger stays for any residual 4xx.
        mcp.settings.stateless_http = True
    from precis import slice_tokens

    store = getattr(_runtime, "store", None)
    streamable = transport == "streamable-http"
    slice_dir = (
        Path(p) if (p := os.environ.get(slice_tokens.ENV_DIR, "").strip()) else None
    )
    usable = {
        "install": bool(token),
        "slice": slice_dir is not None,
        "oauth": oauth_config is not None and store is not None and streamable,
        "personal": store is not None and streamable,
        "capability": store is not None and streamable,
    }
    if not any(usable[name] for name in classes):
        raise ValueError(
            f"{mcp_identity.CREDENTIAL_CLASSES_ENV}="
            f"{','.join(sorted(classes))} accepts no credential this "
            "server can authenticate (install needs a token, slice a slice "
            "dir, oauth an OAuth configuration, personal/capability a "
            "store, and oauth/personal/capability streamable-http)"
        )
    app = mcp.streamable_http_app() if streamable else mcp.sse_app()
    if transport == "streamable-http" and not stateless:
        _install_session_recover(app, mcp_path=mcp.settings.streamable_http_path)
    _install_session_log(app, mcp_path=mcp.settings.streamable_http_path)
    _install_token_auth(
        app,
        token=token,
        oauth_config=oauth_config,
        classes=classes,
        store=store,
        personal_path=mcp.settings.streamable_http_path if streamable else None,
        slice_dir=slice_dir,
    )

    async def _serve() -> None:
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            uds=uds,
            log_level=mcp.settings.log_level.lower(),
        )
        server = uvicorn.Server(config)
        if fd is None:
            await server.serve()
        else:
            await server.serve(sockets=[socket.socket(fileno=fd)])

    anyio.run(_serve)


def main(
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
    fd: int | None = None,
    migrate: bool = False,
    uds: str | None = None,
    read_only: bool = False,
) -> None:
    """Run the MCP server.

    Build the runtime (including postgres pool) before the transport
    loop takes over, register atexit shutdown, kick off the background
    embedder warmup, then hand control to FastMCP.

    A network transport launched directly by launchd (the mcp-public
    gateway daemon) never gets this far in the serving shape: it re-execs
    into :mod:`precis.mcp_supervisor`, which binds the port and respawns
    this entry as its ``--fd`` child, so a deploy's restart is a drained
    generation turnover instead of a dead listener (gr660009). The gate
    is :func:`precis.mcp_supervisor.wants_self_supervision`; terminals,
    tests, stdio and ``--uds`` serves are unaffected.

    ``transport="stdio"`` (the default — every existing caller) is
    **byte-identical** to before this function grew keyword args: same
    ``mcp.run(transport="stdio")`` call, no token/host/port ever
    consulted. ``sse``/``streamable-http`` require ``token`` (arg or
    ``PRECIS_MCP_TOKEN`` env) when the install credential class is
    accepted (the default; ``PRECIS_MCP_CREDENTIAL_CLASSES`` narrows it) —
    raises ``ValueError`` before touching the network otherwise, since an
    unauthenticated network MCP would be a live corpus-read hole. A
    deployment that does not accept ``install`` never consults the token.
    ``migrate`` maps the ``--migrate`` flag onto
    ``PRECIS_AUTO_MIGRATE=1`` so the startup schema gate in
    ``_init_runtime`` self-heals instead of refusing. ``uds`` binds a
    network transport to a unix socket instead of ``host:port``;
    ``read_only`` serves only :data:`READ_ONLY_VERBS`
    (:func:`_restrict_to_read_verbs`), applied before the runtime starts.
    """
    from precis import mcp_supervisor
    from precis.acting_user import BRIDGE_READ_KINDS_ENV, install_from_env

    bridge_turn = BRIDGE_READ_KINDS_ENV in os.environ
    if bridge_turn and (transport != "stdio" or not read_only):
        raise ValueError("Bridge MCP requires read-only stdio.")

    if mcp_supervisor.wants_self_supervision(
        transport=transport,
        fd=fd,
        uds=uds,
        platform=sys.platform,
        ppid=os.getppid(),
        environ=os.environ,
    ):
        mcp_supervisor.relaunch_as_supervisor(
            transport=transport,
            host=host,
            port=port,
            token=token,
            migrate=migrate,
            read_only=read_only,
        )
    from precis.config import load_config
    from precis.utils.log_scrub import install_log_scrub
    from precis.utils.utc_logging import force_utc_timestamps

    if read_only:
        _restrict_to_read_verbs(mcp)
    if migrate:
        os.environ["PRECIS_AUTO_MIGRATE"] = "1"
    config = load_config()
    force_utc_timestamps()
    install_log_scrub()
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    _log_version_banner()
    # Exit cleanly if a deploy swaps our venv underneath us — the client
    # restarts a fresh server; staying up wedges the connection for the
    # full idle timeout (gr338977).
    from precis.install_watchdog import (
        start_checkout_watchdog,
        start_install_watchdog,
    )

    start_install_watchdog()
    # Sibling arm for the shared long-lived session server, which imports
    # from a source checkout `scripts/ship` resets underneath it — the one
    # case the install arm deliberately ignores. Opt-in by
    # PRECIS_CHECKOUT_WATCHDOG, so this is a no-op everywhere else.
    start_checkout_watchdog()
    runtime = _init_runtime()
    # A stdio server run for one asa speaker writes as that account; a
    # network transport always stays ``agent`` (precis.acting_user).
    actor = install_from_env(runtime.store, transport=transport)
    if bridge_turn and actor is None:
        raise ValueError("Bridge MCP requires an enabled precis account.")
    from precis.workers.heartbeat import start_nas_attest_thread

    start_nas_attest_thread(runtime.store, default_process="precis-serve")
    # Say in the store what this server serves, so release_confirm can
    # attest it without a token (gr685985). Only a shared/release-installed
    # network server stamps; a failure here never stops serving.
    try:
        from precis.handlers.skill import _STARTED_AT
        from precis.mcp_served_stamp import start_served_stamp_thread

        if runtime.store is not None:
            start_served_stamp_thread(
                runtime.store, transport=transport, started_at=_STARTED_AT
            )
    except Exception:
        log.warning("mcp served stamp: not started", exc_info=True)
    _warm_embedder_background(runtime)
    _warm_md_index_background(runtime)
    _warm_python_semantic_background(runtime)
    _warm_skill_status_background(runtime)

    if transport == "stdio":
        mcp.run(transport="stdio")
        return
    if transport not in _NETWORK_TRANSPORTS:
        raise ValueError(
            f"precis serve: unknown --transport {transport!r} "
            f"(stdio|{'|'.join(_NETWORK_TRANSPORTS)})"
        )
    classes = mcp_identity.credential_classes(
        os.environ.get(mcp_identity.CREDENTIAL_CLASSES_ENV)
    )
    resolved_token = None
    if "install" in classes:
        resolved_token = (
            token
            or os.environ.get("PRECIS_MCP_TOKEN")
            or mounted_secret("PRECIS_MCP_TOKEN")
        )
        if not resolved_token:
            raise ValueError(
                f"precis serve: --transport {transport} requires --token or "
                "PRECIS_MCP_TOKEN — a network transport with no token check "
                "would expose the corpus to anything that can reach the port"
            )
    if fd is not None:
        # Supervised (the fd is a supervisor's socket): SIGHUP drains with
        # the quiet-window deferral and exits 0 so the supervisor respawns
        # (gr460711); SIGUSR1 is the prompt cutover drain the supervisor's
        # bounce forwards, so a deploy's turnover is not deferred by the
        # quiet window (gr660009).
        from precis.install_watchdog import install_cutover_signal, install_drain_signal

        install_drain_signal()
        install_cutover_signal()
    _run_network_transport(
        transport=transport,
        host=host,
        port=port,
        token=resolved_token,
        fd=fd,
        uds=uds,
    )


if __name__ == "__main__":
    main()
