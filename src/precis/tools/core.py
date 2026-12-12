"""Core tool implementations shared between MCP server and CLI.

These are the actual tool functions that implement the seven-verb API.
Both the MCP server and CLI interface consume these functions through
the shared registry in tools/__init__.py.

Personal identity binds anew from the trusted HTTP request's ASGI scope
for each dispatch, including an explicit anonymous scope for stdio and
unbound callers. Session state, wire metadata and revision attribution
cannot authorize personal records. Private calls never log payloads.
Personal tokens reach only private-kind calls and each kind's exact help
read. OAuth app grants either preserve that narrow boundary or explicitly
consent to full MCP tool access, while keeping their account and app
attribution.
Their live account and legacy revision actor are still revalidated before
the scope check; install, slice and in-process callers retain their scope.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import inspect
import json
import logging
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from precis import principal, serve_ledger
from precis.content import core_kind_for, core_kinds
from precis.content import gate as content_gate
from precis.handlers._interpret import PREFIX as _INTERPRETED_PREFIX
from precis.mcpd.verbcall import render_verb
from precis.private_kinds import private_kind_of
from precis.runtime.handle_deref import TEXT_PAYLOAD_MAX_BYTES
from precis.store.types import _CATEGORIZER_AXES, _KIND_ALLOWED_AXES
from precis.user_context import current_principal, user_actor_scope

# The typed Content tool already knows exactly which keys were supplied.
# Carry them through the full verbs' legacy default-filled payloads while
# retaining their identity, permission, ledger and result handling.
_TYPED_CONTENT_CALL: ContextVar[tuple[str, str, dict[str, Any]] | None] = ContextVar(
    "typed_content_call", default=None
)

if TYPE_CHECKING:
    from precis.errors import Denied
    from precis.runtime import PrecisRuntime
    from precis.store import Store

# Conditional imports for MCP types (not available in all environments)
try:
    from mcp.server.fastmcp import Context
    from mcp.types import CallToolResult, ImageContent, TextContent

    _MCP_AVAILABLE = True
except ImportError:
    _MCP_AVAILABLE = False

    # Create dummy classes for type checking when MCP is not available.
    # mypy can't see the mutually-exclusive paths through the try/except
    # so it flags these as redefinitions of the imported names; the
    # ``no-redef`` ignores are the standard escape hatch for the
    # conditional-import pattern.
    class CallToolResult:  # type: ignore[no-redef]
        def __init__(self, content, isError=False):
            self.content = content
            self.isError = isError

    class TextContent:  # type: ignore[no-redef]
        def __init__(self, type, text):
            self.type = type
            self.text = text

    class ImageContent:  # type: ignore[no-redef]
        def __init__(self, type, data, mimeType):
            self.type = type
            self.data = data
            self.mimeType = mimeType

    class Context:  # type: ignore[no-redef]
        """Fallback when ``mcp`` isn't importable — ``ctx`` is always
        ``None`` in that case, so this shape is never touched."""

        session: Any = None


# FastMCP refuses ``str | CallToolResult`` return annotations on tool
# functions (it bans ``CallToolResult`` inside unions; see upstream
# ``func_metadata.py``). We still return ``CallToolResult`` at runtime
# on errors — FastMCP's ``FuncMetadata.convert_result`` passes
# ``CallToolResult`` instances through verbatim so the MCP protocol-
# level ``isError`` flag is preserved. Each verb's wire annotation
# therefore stays ``-> str``; this alias documents the actual runtime
# contract and lets mypy accept the dual-shape returns.
_ToolReturn = Any  # documents runtime: str on success, CallToolResult on error.

# Runtime access - these will be imported when needed
_runtime: PrecisRuntime | None = None
# Serializes first-build (see _get_runtime's thread-safety note).
_runtime_build_lock = threading.Lock()


def set_runtime(runtime: PrecisRuntime) -> None:
    """Inject a pre-built runtime so the verb funcs reuse it.

    ``precis serve`` builds a store-bearing runtime at boot; that build
    calls ``secrets.adopt_process_store`` which **scrubs
    ``PRECIS_DATABASE_URL`` from ``os.environ``** (so spawned subprocesses
    don't inherit the DSN). If the tool-dispatch path then lazily built
    its *own* runtime via ``_get_runtime`` → ``build_runtime()``, that
    second build would read the now-scrubbed env, get no ``database_url``,
    and come up **storeless** — every DB kind reports
    ``Unsupported … (store required)`` even though the server's own
    runtime is fully connected. The MCP server
    calls this at boot so both paths share the one store-bearing runtime.
    """
    global _runtime
    _runtime = runtime


def _monotonic() -> float:
    """Late-binding monotonic; lazy import so test stubs don't break boot."""
    import time as _t

    return _t.monotonic()


_TOOL_CALL_LOGGER = logging.getLogger("precis.tools.mcp_calls")
log = logging.getLogger(__name__)


def _result_text_bytes(result: Any) -> int:
    """UTF-8 byte length of the text a tool call returns to the client.

    A plain ``str`` counts as itself; a ``CallToolResult`` sums its text
    parts (image blocks carry no text and add nothing). A count, never
    content — safe for the audit line and the ``tool_calls`` ledger.
    """
    if isinstance(result, str):
        return len(result.encode("utf-8", errors="replace"))
    return sum(
        len(part.text.encode("utf-8", errors="replace"))
        for part in getattr(result, "content", None) or []
        if isinstance(getattr(part, "text", None), str)
    )


def _log_tool_call(
    *,
    verb: str,
    payload: dict[str, Any],
    duration_ms: float,
    error: bool,
    response_bytes: int | None = None,
) -> None:
    """Emit one structured log line per MCP tool call.

    Correlation keys come from the per-tick env vars the planner
    runner sets (``PRECIS_CURRENT_TODO``, ``PRECIS_WORKSPACE``,
    ``PRECIS_CURRENT_MODEL``). Without that env we still log, with
    None markers — useful for distinguishing operator-driven calls
    from cascade calls during diagnosis.

    Payload fields are sampled (kind, id, the ``q=`` query, the
    citation/finding write fields, length of ``text=`` for puts)
    rather than dumped wholesale — we want a grep-friendly audit, not
    the full LLM payload that lives in ``job_summary``. The point of
    the line is "what did the agent actually ask for?", so the search
    query and the addressing/citation fields are sampled verbatim
    (truncated), not just their presence.

    A **failed** call logs at WARNING with a fuller payload: when a
    call errors we want every field the agent passed so the exact
    misuse is reconstructable (a wrong ``kind=``, a ``cited_in=`` the
    resolver rejects, a ``q=`` that returned nothing). Emitting errors
    at WARNING also means they survive a server deployed at
    ``log_level=WARNING`` — the diagnostic surface stays alive even
    when the INFO firehose is off.

    Every line also carries ``response_bytes`` (UTF-8 bytes of the text
    returned to the client, error text included; ``-`` when unmeasured)
    and ``response_tokens_est`` (``response_bytes // 4``, a rough token
    count). Counts only, never content; the same byte count lands in
    ``tool_calls.result_bytes`` and the same estimate in
    ``tool_calls.result_tokens_est`` (0297) — the ledger records both for
    every dispatch, the log line only for MCP-surface calls
    (``precis.tool_ledger``).
    """
    import os

    parent_todo = os.environ.get("PRECIS_CURRENT_TODO", "-")
    workspace = os.environ.get("PRECIS_WORKSPACE", "-")
    model = os.environ.get("PRECIS_CURRENT_MODEL", "-")

    # Verbatim-but-truncated scalar fields. ``q`` (the search query)
    # and the citation/finding/link addressing fields are exactly the
    # "what is the agent trying to do" signal that the old sample
    # dropped — agents fumble these the most (missing kind=, a
    # ``cited_in=`` the link parser rejects, a non-corpus ``doi=``).
    _SCALAR_KEYS = (
        "kind",
        "id",
        "name",
        "mode",
        "rel",
        "view",
        "q",
        "scope",
        "target",
        "link",
        "cited_in",
        "source_handle",
        "doi",
        "arxiv",
    )
    # Longer free-text fields kept only on the error path; the success
    # firehose keeps them as char-counts to stay grep-friendly.
    _ERROR_TEXT_KEYS = ("source_quote", "title", "body", "text")

    def _trunc(v: Any, limit: int) -> Any:
        if isinstance(v, str) and len(v) > limit:
            return v[:limit] + "…"
        return v

    private = private_kind_of(payload)
    if private is not None:
        # Private notes, identifiers, forged fields and their error text
        # must not enter the generic shared audit stream on either path.
        payload = {"kind": private}

    sample: dict[str, Any] = {}
    for key in _SCALAR_KEYS:
        if key in payload and payload[key] is not None:
            sample[key] = _trunc(payload[key], 200 if key == "q" else 120)
    if "text" in payload and isinstance(payload.get("text"), str):
        sample["text_chars"] = len(payload["text"])
    if "tags" in payload and isinstance(payload.get("tags"), list):
        sample["tags"] = payload["tags"][:8]
    if "args" in payload and isinstance(payload["args"], dict):
        sample["args_keys"] = sorted(payload["args"].keys())[:8]

    if error:
        # On failure, widen the capture: include the free-text write
        # fields (bounded) so the failing call is fully reconstructable,
        # plus any payload key we didn't already sample, so a novel
        # misuse can't hide in an unlogged kwarg.
        for key in _ERROR_TEXT_KEYS:
            if key in payload and payload[key] is not None:
                sample[key] = _trunc(payload[key], 200)
        for key, v in payload.items():
            if key not in sample and key not in ("text", "tags", "args"):
                sample[key] = _trunc(v, 120)

    tokens_est = response_bytes // 4 if response_bytes is not None else "-"
    log_at = _TOOL_CALL_LOGGER.warning if error else _TOOL_CALL_LOGGER.info
    log_at(
        "mcp_call verb=%s parent_todo=%s workspace=%s model=%s "
        "duration_ms=%.1f error=%s response_bytes=%s "
        "response_tokens_est=%s payload=%s",
        verb,
        parent_todo,
        workspace,
        model,
        duration_ms,
        error,
        response_bytes if response_bytes is not None else "-",
        tokens_est,
        sample,
    )


def _accepted_sorts(kind: str | None, browse: bool) -> tuple[str, ...]:
    """Surface ``sort=`` vocabulary for ``kind``: the generic set unioned with
    the handler's ``EXTRA_SORTS`` (cfp ``deadline``) so a handler-owned sort
    is not rejected before dispatch (gr481617)."""
    sorts: tuple[str, ...] = ("recency", "prio") if browse else ("relevance", "recency")
    if kind and "," not in kind:
        rt = _get_runtime()
        # A runtime without a hub (the pre-dispatch unit tests stub one in
        # with only render_error) contributes no handler sorts.
        hub = getattr(rt, "hub", None)
        if hub is None:
            return sorts
        expanded = rt._expand_kind_code(kind.strip())
        if not browse and expanded in {"todo", "gripe"}:
            sorts = (*sorts, "prio")
        handler = hub.handler_for(expanded)
        sorts = (*sorts, *getattr(handler, "EXTRA_SORTS", ()))
    return sorts


def _get_runtime():
    """Get the current runtime instance.

    Thread-safe (double-checked lock): historically only the single MCP/CLI
    event-loop thread reached this, but asa_bot's chain lane now warms the
    runtime from ``asyncio.to_thread`` workers, so two first-turn
    conversations can race here concurrently — an unguarded check-then-set
    would build two runtimes and leak the loser's connection pool (its
    atexit close only ever sees the winner).

    Registers an ``atexit`` hook on first build to close the runtime's
    store before interpreter shutdown. Without this, the psycopg
    ConnectionPool's ``__del__`` runs during finalization and tries to
    join its background scheduler thread — Python 3.13+ raises
    ``PythonFinalizationError: cannot join thread at interpreter
    shutdown`` because the GIL is locked into teardown by then. The
    exception is "ignored" but spams every CLI invocation. Closing
    eagerly via atexit shuts the pool's threads cleanly first.
    """
    global _runtime
    if _runtime is None:
        with _runtime_build_lock:
            if _runtime is not None:
                return _runtime
            _build_runtime_locked()
    return _runtime


def _build_runtime_locked() -> None:
    """Build + install the process runtime. Caller holds ``_runtime_build_lock``."""
    global _runtime
    import atexit

    from precis.runtime import build_runtime

    _runtime = build_runtime()

    def _close_runtime() -> None:
        try:
            store = getattr(_runtime, "store", None)
            if store is not None:
                store.close()
        except Exception:
            # atexit is best-effort; swallow so nothing else
            # blocks on a close that failed.
            pass

    atexit.register(_close_runtime)


def _dispatch(
    verb: str,
    payload: dict[str, Any],
    ctx: Context | None = None,
    *,
    wrapper_defaults: frozenset[str] = frozenset(),
) -> _ToolReturn:
    """Bind this request's personal identity and connector metadata."""
    scope = _asgi_scope(ctx)
    connector: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
    if scope.get("type") == "http":
        from starlette.datastructures import Headers

        from precis.mcp_identity import SCOPE_OAUTH_IDENTITY
        from precis.oauth.store import OAuthIdentity
        from precis.word_handle_session import http_scope

        oauth = scope.get(SCOPE_OAUTH_IDENTITY)
        connector = http_scope(
            oauth.client_id if isinstance(oauth, OAuthIdentity) else "",
            Headers(scope=scope).get("user-agent", "")[:200],
        )
    with _ctx_user_scope(ctx), connector:
        if wrapper_defaults:
            return _dispatch_as_user(
                verb, payload, ctx, wrapper_defaults=wrapper_defaults
            )
        return _dispatch_as_user(verb, payload, ctx)


def _asgi_scope(ctx: Context | None) -> dict[str, Any]:
    """The transport request's ASGI scope dict — where the auth
    middleware stamps identities (personal user/token ids, slice grant
    id, agentlog id, grant scope/refs). Trusted: server-set only, never
    caller input. ``{}`` outside a request, on stdio, or on a context
    whose request carries no scope. OAuth carries a distinct validated identity
    object, not a PAT token ID."""
    try:
        request = ctx.request_context.request if ctx is not None else None
        scope = request.scope if request is not None else {}
    except (AttributeError, ValueError):
        scope = {}
    return scope if isinstance(scope, dict) else {}


def _ctx_user_scope(ctx: Context | None) -> contextlib.AbstractContextManager[None]:
    """Read only trusted transport stamps; an MCP session carries no owner."""
    from precis.mcp_identity import SCOPE_OAUTH_IDENTITY, SCOPE_TOKEN_ID, SCOPE_USER_ID
    from precis.oauth.store import OAuthIdentity
    from precis.user_context import user_scope

    scope = _asgi_scope(ctx)
    oauth = scope.get(SCOPE_OAUTH_IDENTITY)
    if isinstance(oauth, OAuthIdentity):
        return user_scope(oauth.user_id, oauth=oauth)
    user_id, token_id = scope.get(SCOPE_USER_ID), scope.get(SCOPE_TOKEN_ID)
    if type(user_id) is int and user_id > 0 and type(token_id) is int and token_id > 0:
        return user_scope(user_id, token_id)
    return user_scope(None)


def _dispatch_as_user(
    verb: str,
    payload: dict[str, Any],
    ctx: Context | None = None,
    *,
    wrapper_defaults: frozenset[str] = frozenset(),
) -> _ToolReturn:
    """Dispatch one verb call and shape the result.

    On success, returns the rendered string.
    On error, returns a ``CallToolResult`` with ``isError=True`` for
    MCP compatibility. CLI callers should run the result through
    :func:`precis.tools.cli_adapter._is_call_tool_result` to detect
    errors before treating the value as text.

    ``ctx`` is the FastMCP-injected request context the verb functions
    already accept. The write-time fold keys off it: a bound session
    means the result is heading into an MCP client (an agent context —
    fold on, gr499039); an absent or unbound ``ctx`` means an
    in-process caller (``precis tools``/``eval``/``repl``, tests) whose
    output goes to a terminal or pipe — fold off (gr513762).
    """
    runtime = _get_runtime()
    started = _monotonic()
    is_error = False
    response_bytes: int | None = None
    try:
        legacy_store = (
            None
            if getattr(getattr(runtime, "hub", None), "copied_database", False)
            else getattr(runtime, "store", None)
        )
        run_ctx = _ctx_run_context(ctx, store=legacy_store)
        ctxmgr: contextlib.AbstractContextManager[None]
        if run_ctx is not None:
            import dataclasses

            from precis.utils.inproc_context import (
                TickContext,
                current,
                tick_context,
            )

            # Merge onto the ambient tick, not a blank replace — the wire
            # declares only agentlog_id/source; disabled_kinds,
            # parent_todo, workspace and model an outer tick bound keep
            # their values (router._overlay_tick_context's semantics).
            base = current() or TickContext()
            ctxmgr = tick_context(
                dataclasses.replace(
                    base,
                    agentlog_id=(
                        run_ctx.agentlog_id
                        if run_ctx.agentlog_id is not None
                        else base.agentlog_id
                    ),
                    source=(
                        run_ctx.source if run_ctx.source is not None else base.source
                    ),
                )
            )
        else:
            ctxmgr = contextlib.nullcontext()
        store = getattr(runtime, "store", None)
        with (
            ctxmgr,
            user_actor_scope(store),
            principal.bind(_ctx_principal(ctx, legacy_store, verb)),
            principal.bind_grant_refs(_ctx_grant_refs(ctx)),
        ):
            # Revalidation above must win over scope refusal for revoked tokens.
            # Verb wrappers supply None defaults; the wire boundary separately
            # checks the exact supplied keys before SDK argument coercion.
            filtered = {
                key: value for key, value in payload.items() if value is not None
            }
            _require_personal_scope(verb, filtered, store)
            _require_capability_scope(verb, filtered, ctx)
            _require_slice_grant_scope(verb, filtered, ctx)
            content_address_resolved = bool(
                core_kinds() and payload.get("kind") is None
            )
            if content_address_resolved:
                payload = runtime._resolve_content_address(verb, payload)
            # The runtime routes by this same classification: a private kind
            # named anywhere in the call owns it, whatever kind= says.
            on_core = content_gate.route(payload)[1] is not None
            if on_core:
                payload = {
                    key: value
                    for key, value in payload.items()
                    if key not in wrapper_defaults
                }
                filtered = {
                    key: value for key, value in payload.items() if value is not None
                }
                typed = _TYPED_CONTENT_CALL.get()
                if typed is not None and typed[:2] == (verb, payload.get("kind")):
                    # Preserve explicit nulls too; defaults were never supplied
                    # by this caller. The handler owns every argument check.
                    filtered = {"kind": typed[1], **typed[2]}
            # Bind the per-call image sink so a handler's Response.images
            # (the figure render check's PNG, gr592765) reach the wire
            # as ImageContent blocks — ``dispatch_with_status`` itself
            # stays text-only for CLI/in-process callers.
            from precis.runtime.dispatch import _KIND_GATE, _RESPONSE_IMAGES

            images: list[Any] = []
            _img_token = _RESPONSE_IMAGES.set(images)
            _gate_token = _KIND_GATE.set(_capability_kind_gate(ctx))
            try:
                body, is_error = runtime.dispatch_with_status(
                    verb,
                    filtered if on_core else payload,
                    fold=_ctx_session(ctx) is not None
                    and private_kind_of(payload) is None,
                    **(
                        {"content_address_resolved": True}
                        if content_address_resolved
                        else {}
                    ),
                )
            finally:
                _KIND_GATE.reset(_gate_token)
                _RESPONSE_IMAGES.reset(_img_token)
        if is_error:
            result: _ToolReturn = CallToolResult(
                content=[TextContent(type="text", text=body)],
                isError=True,
            )
        elif images:
            content: list[Any] = [TextContent(type="text", text=body)]
            content.extend(
                ImageContent(
                    type="image",
                    data=base64.b64encode(img.data).decode("ascii"),
                    mimeType=img.mime,
                )
                for img in images
            )
            result = CallToolResult(content=content)
        else:
            result = body
        response_bytes = _result_text_bytes(result)
        return result
    except Exception as e:
        is_error = True
        # Handle unexpected exceptions
        error_body = runtime.render_error(e)
        response_bytes = len(error_body.encode("utf-8", errors="replace"))
        return CallToolResult(
            content=[TextContent(type="text", text=error_body)],
            isError=True,
        )
    finally:
        # Structured per-tool-call audit log. The single line per MCP
        # call is the diagnostic surface that's been missing — without
        # it, "what did the LLM do?" requires reading the raw stdout
        # captured in job_summary. With it, ``precis logs --process
        # precis-serve --since 5m`` shows every put/get/search/tag/etc
        # the cascade made, correlated by parent_todo so you can pull
        # the trace for one leaf's tick.
        try:
            _log_tool_call(
                verb=verb,
                payload={} if current_principal() is not None else payload or {},
                duration_ms=(_monotonic() - started) * 1000.0,
                error=is_error,
                response_bytes=response_bytes,
            )
        except Exception:
            # Logging is best-effort — never fail a tool call because
            # the audit emitter threw.
            pass


def _personal_call_allowed(
    verb: str, payload: dict[str, Any], store: Store | None = None
) -> bool:
    """Apply PAT's private-kind boundary or an OAuth app's capabilities.

    Any authenticated caller additionally gets one read regardless of
    scope: ``get {"path": "memory/get", "id": "<own key memory>"}``, the hub the
    startup text names.
    """
    from precis import private_kinds
    from precis.key_memory import HELP_SKILL, may_read
    from precis.whoami import CALL as WHOAMI

    verbs = {"get", "search", "put", "edit", "delete", "tag", "link"}
    key_memory_help = {"kind": "skill", "id": HELP_SKILL}
    owner = current_principal()
    oauth = owner.oauth if owner is not None else None
    if oauth is not None and "mcp:full" in oauth.scopes:
        return verb in verbs
    if (
        owner is not None
        and store is not None
        and verb == "get"
        and (payload.get("kind") == "memory" and payload.keys() == {"kind", "id"})
    ):
        # Grant-only: a memory read that is not the caller's own hub falls
        # through to the checks below unchanged, so a private-kind id
        # (``memory`` + ``learning:…``) still reaches the private-kind
        # refusal instead of a generic Denied (gr764258).
        if may_read(store.get_web_user_by_id(owner.user_id), verb, payload):
            return True
    if oauth is not None:
        private = private_kind_of(payload)
        if private is not None:
            entry = private_kinds.PRIVATE_KINDS[private]
            return entry.oauth_scope in oauth.scopes and verb in verbs
        return verb == "get" and payload in (
            *(
                {"kind": "skill", "id": entry.help_skill}
                for entry in private_kinds.PRIVATE_KINDS.values()
                if entry.oauth_scope in oauth.scopes and entry.help_published
            ),
            {"kind": "skill", "id": "precis-oauth-help"},
            key_memory_help,
            WHOAMI,
        )
    if verb in verbs and private_kind_of(payload) is not None:
        # dispatch_with_status uses this same classifier before any other
        # routing. Malformed/mixed private calls refuse in dispatch_private;
        # they cannot fall through to a non-private handler or batch.
        return True
    # These public, read-only documents let a personal client discover
    # its permitted surface and its own identity without opening skill
    # search, toc or other views.
    return verb == "get" and payload in (
        *(
            {"kind": "skill", "id": entry.help_skill}
            for entry in private_kinds.PRIVATE_KINDS.values()
            if entry.help_published
        ),
        key_memory_help,
        WHOAMI,
    )


def _require_personal_scope(
    verb: str, payload: dict[str, Any], store: Store | None = None
) -> None:
    """Refuse personal MCP calls outside the allowlist without echoing input."""
    if current_principal() is not None and not _personal_call_allowed(
        verb, payload, store
    ):
        from precis import private_kinds
        from precis.errors import Denied

        owner = current_principal()
        if owner is not None and owner.oauth is not None:
            raise Denied(
                "this operation is outside the OAuth connection's permissions",
                next="review the connection at /account/connections and reconnect with the required permissions",
            )
        entries = tuple(private_kinds.PRIVATE_KINDS.values())
        kinds = ", ".join(entry.kind for entry in entries)
        published = tuple(entry for entry in entries if entry.help_published)
        helps = ", ".join(f"{entry.kind} help" for entry in published)
        permits = (
            f"{kinds} calls, {helps} and whoami"
            if helps
            else f"{kinds} calls and whoami"
        )
        calls = "; ".join(entry.permit_hint or entry.next_hint for entry in entries)
        reads = "; ".join(
            f"{render_verb('get', 'skill', id=str(entry.help_skill))}"
            for entry in published
        )
        hints = "; ".join(part for part in (calls, reads) if part)
        raise Denied(
            f"personal MCP tokens permit {permits} only",
            next=f'{hints}; get {{"path": "profile/get", "id": "me"}}',
        )


def _capability_refusal(cap: Any, verb: str, payload: dict[str, Any]) -> Denied | None:
    """Judge ``(verb, payload)`` against a capability stamp's allow-list —
    ``None`` inside it, the :class:`Denied` to raise or render otherwise.

    Shared by the dispatch backstop (:func:`_require_capability_scope`,
    post-normalization) and the request boundary
    (``server._capability_request_refusal``, pre-normalization), so a
    slim-verb ``args=`` shape and its flattened form judge identically.
    A stamp that isn't a
    :class:`~precis.mcp_identity.CapabilityIdentity` fails closed — no
    mint could have written it.
    """
    from precis.errors import Denied
    from precis.mcp_identity import CapabilityIdentity, capability_call_allowed

    if not isinstance(cap, CapabilityIdentity):
        return Denied(
            "invalid capability token stamp",
            next="authenticate with a capability token minted at /account",
        )
    raw_kind = payload.get("kind") if isinstance(payload, dict) else None
    kinds = (
        {k.strip() for k in str(raw_kind).split(",") if k.strip()}
        if raw_kind is not None
        else None
    )
    if kinds is not None and not kinds:
        kinds = None
    if kinds:
        # Judge the canonical kind the handler will see: a ``dr`` handle
        # code is ``draft`` by dispatch time, so the allow-list names
        # resolved kinds only. Expansion failure keeps the raw name —
        # unknown kinds fail closed either way.
        try:
            expand = _get_runtime()._expand_kind_code
            kinds = {expand(k) for k in kinds}
        except Exception:
            pass
    if capability_call_allowed(cap.scopes, verb, kinds):
        return None
    return Denied(
        f"capability token {cap.label!r} does not permit this call",
        next="its allow-list is "
        + ",".join(cap.scopes)
        + " — mint a broader token at /account or stay inside it",
    )


def _require_capability_scope(
    verb: str, payload: dict[str, Any], ctx: Context | None
) -> None:
    """Refuse calls outside a capability token's own kinds/verbs allow-list.

    The stamp is a validated consumer identity (gr595554), never a
    personal principal — a token minted for ``read`` reaches the whole
    ``get``/``search`` surface, ``read:<kind>``/``write:<kind>`` narrow
    or widen per kind, and ``feed`` grants no MCP verb at all. Every
    kind the call names must be covered; a call naming no kind is the
    whole surface and only ``read`` covers it.
    """
    from precis.mcp_identity import SCOPE_CAPABILITY

    cap = _asgi_scope(ctx).get(SCOPE_CAPABILITY)
    if cap is None:
        return
    denied = _capability_refusal(cap, verb, payload)
    if denied is not None:
        raise denied


def _credential_reads(
    ctx: Context | None, *, runs: GrantedRuns | None = None
) -> content_gate.Credential | None:
    """This request's verdict on a record a Content door reached.

    A door renders records the call did not name: a neighbour, a link
    target. The gate asks whether this credential's own get of that record
    would pass the three scope judges, so a fisheye, a links view or a link
    receipt shows a credential nothing its direct read would refuse. The
    personal and capability verdicts depend on the kind only and are kept for
    the request; a slice grant is bound to the refs it names. ``None`` for a
    caller with no scoped credential.

    The job door asks twice about a run: ``job`` with the run's record and
    ``slice_reader_scope.RUN_CREDENTIAL_KIND`` with its number. A grant
    admits the run only when it names that number and the record is the one
    the named run's own row holds (``runs``: read off the rows before the
    request runs, see ``_granted_runs``; read here when not given).
    """
    from precis import slice_reader_scope, slice_tokens
    from precis.mcp_identity import SCOPE_CAPABILITY

    scope = _asgi_scope(ctx)
    cap = scope.get(SCOPE_CAPABILITY)
    grant = scope.get(slice_tokens.SCOPE_GRANT_SCOPE)
    refs = scope.get(slice_tokens.SCOPE_GRANT_REFS) or ()
    run_kind = slice_reader_scope.RUN_CREDENTIAL_KIND

    def owner_scope() -> contextlib.AbstractContextManager[None]:
        # The principal the transport stamped, unless a caller already bound
        # one: an entry that serves resources or prompts binds none itself.
        if current_principal() is not None:
            return contextlib.nullcontext()
        return _ctx_user_scope(ctx)

    with owner_scope():
        personal = current_principal() is not None
    if not personal and cap is None and grant is None:
        return None
    kinds: dict[str, bool] = {}
    # A grant names a job as users do, by run number (jo N); the gate asks
    # about the job's core record. The runs are read once, before any door
    # opens a transaction (gr8888667).
    granted = (
        GrantedRuns()
        if grant is None
        else runs
        if runs is not None
        else _granted_runs(_granted_run_numbers(refs))
        if copied_jobs()
        else GrantedRuns()
    )

    def reads(kind: str, id: int) -> bool:
        # A run number is judged under the job kind's own verdicts.
        name = "job" if kind == run_kind else kind
        if name not in kinds:
            call = {"kind": name, "id": id}
            with owner_scope():
                admitted = not personal or _personal_call_allowed("get", call)
            kinds[name] = admitted and (
                cap is None or _capability_refusal(cap, "get", call) is None
            )
        if not kinds[name]:
            return False
        if kind == run_kind:
            return grant is None or id in granted.numbers
        if grant is not None and kind == "job":
            # Never the boundary's handle check: ``id`` is a record id, and
            # a ``jo`` handle names a run.
            return id in granted.records
        return kinds[kind] and (
            grant is None
            or slice_reader_scope.refusal(
                grant, "get", {"kind": kind, "id": id}, refs, None
            )
            is None
        )

    return CredentialReads(reads, by_run=grant is not None)


@dataclasses.dataclass(frozen=True)
class CredentialReads:
    """A request's credential verdict, saying whether it is run-scoped.

    Callable as ``content_gate.Credential``. ``by_run`` is True for a slice
    grant, which names jobs by run: the job card shows such a caller no
    outputs, since an output does not record the run that produced it
    (``handlers.job._judged_by_run``). Personal and capability credentials
    judge by kind, not by run.
    """

    judge: Callable[[str, int], bool]
    by_run: bool

    def __call__(self, kind: str, id: int) -> bool:
        return self.judge(kind, id)


@dataclasses.dataclass(frozen=True)
class GrantedRuns:
    """The runs a slice grant names, as their own rows say they are.

    ``numbers``: the named runs that exist and have a record; ``records``:
    those runs' records. A recordless or missing run is in neither.
    """

    numbers: frozenset[int] = frozenset()
    records: frozenset[int] = frozenset()


def _granted_run_numbers(refs: Iterable[str]) -> tuple[int, ...]:
    """The run numbers a grant's refs name by ``jo N``; nothing else."""
    from precis.utils import handle_registry

    return tuple(
        sorted(
            {
                parsed[2]
                for parsed in (handle_registry.parse(str(ref)) for ref in refs)
                if parsed is not None and parsed[0] == "job" and not parsed[1]
            }
        )
    )


def _granted_runs(numbers: Sequence[int]) -> GrantedRuns:
    """Read the named runs off their own rows, in one statement.

    Never from the caller: a named run that has no record (a recordless
    run), or that is not found, gives nothing, so the grant reaches no
    record through it. Any failure to read gives nothing either: the grant
    then reaches no job. Blocking: the request guard runs it on a worker
    thread (``request_runs``).
    """
    from precis import jobapi

    if not numbers:
        return GrantedRuns()
    try:
        store = getattr(_get_runtime(), "store", None)
        if store is None:
            return GrantedRuns()
        with store.pool.connection() as conn:
            found = jobapi.runs(
                conn, jobapi.Where(ids=list(numbers)), limit=len(numbers)
            )
    except Exception:
        log.warning("slice grant: the runs it names could not be read", exc_info=True)
        return GrantedRuns()
    named = [run for run in found if run.id in numbers and run.record is not None]
    return GrantedRuns(
        numbers=frozenset(run.id for run in named),
        records=frozenset(run.record for run in named if run.record is not None),
    )


async def request_runs(ctx: Context | None) -> GrantedRuns | None:
    """The request's granted runs, read on a worker thread; None when unscoped.

    The request guard awaits this before it binds the credential, so the
    run lookup (a pooled connection and one query) never blocks the event
    loop. A request whose grant names no run reads nothing.
    """
    import anyio

    from precis import slice_tokens

    scope = _asgi_scope(ctx)
    if scope.get(slice_tokens.SCOPE_GRANT_SCOPE) is None:
        return None
    numbers = _granted_run_numbers(scope.get(slice_tokens.SCOPE_GRANT_REFS) or ())
    if not numbers or not copied_jobs():
        # No run named, or no door here that serves a grant a job.
        return GrantedRuns()
    return await anyio.to_thread.run_sync(_granted_runs, numbers)


def copied_jobs() -> bool:
    """Whether the job kind is served by the copied layout's door here."""
    return bool(getattr(getattr(_get_runtime(), "hub", None), "copied_database", False))


@contextlib.contextmanager
def request_credential(
    ctx: Context | None, *, runs: GrantedRuns | None = None
) -> Iterator[None]:
    """Bind this request's credential for every Content door it reaches.

    The one binding: the server's request guard enters it around every
    content request handler (tools, batches, resources, resource templates,
    prompts, listings), so no entry binds its own and none can forget to. A
    request that carries a scoped credential and reaches a door without it is
    refused by the gate (``precis.content.gate.credential``). ``runs`` is the
    grant's runs as ``request_runs`` read them off the event loop.
    """
    with content_gate.credential(_credential_reads(ctx, runs=runs)):
        yield


def _capability_kind_gate(
    ctx: Context | None,
) -> Callable[[str, dict[str, Any]], None] | None:
    """The runtime's post-resolution recheck for a capability stamp.

    Handle routing can rewrite ``kind=`` after the request-boundary and
    :func:`_require_capability_scope` checks (a converted ``pa<id>``
    handle resolves to its new kind), so the runtime calls this with the
    resolved ``args`` before invoking a handler.
    """
    from precis.mcp_identity import SCOPE_CAPABILITY

    cap = _asgi_scope(ctx).get(SCOPE_CAPABILITY)
    if cap is None:
        return None

    def gate(verb: str, args: dict[str, Any]) -> None:
        denied = _capability_refusal(cap, verb, args)
        if denied is not None:
            raise denied

    return gate


def _require_slice_grant_scope(
    verb: str, payload: dict[str, Any], ctx: Context | None
) -> None:
    """The dispatch backstop for a scoped slice grant (gr574082,
    td574161): re-run the request boundary's ``slice_reader_scope``
    check on the normalized payload. ``server._slice_request_refusal``
    sees the raw arguments; this sees what the handler sees — a shape
    the boundary's raw view and the slim-verb normalization judged
    differently refuses here, inside the dispatch, same Denied."""
    from precis import slice_reader_scope, slice_tokens
    from precis.errors import Denied

    scope = _asgi_scope(ctx)
    grant_scope = scope.get(slice_tokens.SCOPE_GRANT_SCOPE)
    if grant_scope is None:
        return
    refs = scope.get(slice_tokens.SCOPE_GRANT_REFS) or ()
    fixes = None
    if grant_scope == "triage" and verb in slice_reader_scope._WRITE_VERBS:
        if getattr(getattr(_get_runtime(), "hub", None), "copied_database", False):
            raise Denied(
                "slice write grants: not on the new layout yet",
                next="use a credential with current content write permissions",
            )
        fixes = slice_reader_scope.fixes_targets(
            getattr(_get_runtime(), "store", None), refs
        )
    denied = slice_reader_scope.refusal(
        grant_scope, verb, payload, refs, fixes, copied_jobs=copied_jobs()
    )
    if denied is not None:
        raise denied


def _validation_error(body: str) -> _ToolReturn:
    """Wrap a pre-dispatch validation error string in a ``CallToolResult``.

    The MCP protocol distinguishes successful tool results from errors
    via the ``isError`` flag on ``CallToolResult``. Pre-dispatch
    validation paths (e.g. ``_check_reserved_args``, the ``search``
    ``page_size`` cap) build the rendered text via
    ``runtime.render_error`` but must surface it through the same
    error-flag-bearing envelope the runtime uses for handler-side
    failures — otherwise MCP wrappers see a successful response with
    error-shaped text and never trigger their retry / recovery logic.
    (MCP critic MAJOR — errors-as-strings without ``isError``.)
    """
    return CallToolResult(
        content=[TextContent(type="text", text=body)],
        isError=True,
    )


def _check_reserved_args(
    args: dict[str, Any], *, reserved: tuple[str, ...]
) -> _ToolReturn:
    """Return a ``CallToolResult`` error if ``args`` shadows positional kwargs.

    Returns ``None`` when the args dict is clean. Returning the
    error envelope (rather than a bare string) preserves the MCP
    ``isError`` flag through the tool boundary so wrappers can
    detect and recover from the protocol error.
    """
    overlap = sorted(k for k in args if k in reserved)
    if not overlap:
        return None

    from precis.errors import BadInput

    body = _get_runtime().render_error(
        BadInput(
            f"args={overlap!r} shadows the explicit kwargs {list(reserved)!r}",
            next="pass these as top-level keyword arguments, not inside args=",
        )
    )
    return _validation_error(body)


# Hard cap on page_size for search tool
_SEARCH_PAGE_SIZE_MAX: int = 100

# There is no tool-level page_size default: an unset page_size forwards
# ``None``, which dispatch strips so each handler's own default applies.
# ``PaperHandler.search`` uses that gap to pick a mode-aware default;
# every other handler keeps its declared default.

# Resolved text references and literal text share one 2 MiB cap. The
# boundary check lives at the tool surface so the runtime + handlers see
# only validated input.
_TEXT_PAYLOAD_MAX_BYTES: int = TEXT_PAYLOAD_MAX_BYTES


def _check_text_payload_size(verb: str, text: str | None) -> str | None:
    """Reject oversize ``text=`` at the verb boundary.

    Returns an MCP-shaped validation-error envelope when ``text``
    exceeds :data:`_TEXT_PAYLOAD_MAX_BYTES`; otherwise ``None``.
    """
    if text is None:
        return None
    size = len(text.encode("utf-8", errors="ignore"))
    if size <= _TEXT_PAYLOAD_MAX_BYTES:
        return None
    from precis.errors import BadInput

    runtime = _get_runtime()
    cap_mib = _TEXT_PAYLOAD_MAX_BYTES // (1024 * 1024)
    return _validation_error(
        runtime.render_error(
            BadInput(
                f"{verb}: text payload is {size} bytes, exceeds the "
                f"{_TEXT_PAYLOAD_MAX_BYTES}-byte ({cap_mib} MiB) cap",
                next=(
                    "split the write into smaller blocks or compress the "
                    "input; the cap protects the embedder from OOM on the "
                    "downstream worker pass"
                ),
            )
        )
    )


def _coerce_text_body(
    text: str | dict[str, Any] | list[Any] | None,
) -> str | dict[str, Any] | list[Any] | None:
    """Preserve a handle envelope; JSON-serialize other coerced containers.

    Ordinary dict/list text retains the existing bridge workaround. A dict
    containing ``$ref`` reaches dispatch intact for validation, receipt
    enforcement, and expansion into the handler's plain string argument.
    """
    if isinstance(text, dict) and "$ref" in text:
        return text
    if isinstance(text, (dict, list)):
        return json.dumps(text)
    return text


def _coerce_str_arg(
    value: str | dict[str, Any] | list[Any] | None,
) -> str | None:
    """Re-serialize a dict/list a client bridge put in a documented-``str`` slot.

    Same coercion ``text=`` rides (gr330034/gr261385): some MCP client
    bridges auto-parse a JSON-shaped string argument before the tool's
    pydantic schema sees it, so the declared ``str`` field fails with
    ``Input should be a valid string … input_type=list`` (gr650516:
    a ``provenance`` read with ``view='verify'`` and a JSON-list ``q`` was
    uncallable from such a client). ``q`` is a string on every kind, so a
    container here is always the bridge's auto-parse — re-serializing
    restores the literal the caller authored. No ``$ref`` passthrough:
    that handle envelope is ``text=``-only.
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


def _ctx_session(ctx: Context | None) -> object | None:
    """The live MCP session behind ``ctx``, or ``None``.

    ``Context.session`` raises ``ValueError`` (not ``AttributeError``)
    when the ``Context`` object exists but isn't bound to a live
    request — e.g. ``FastMCP.call_tool()``/``get_context()`` invoked
    directly outside a real client connection (several tests do this).
    Treat that the same as "no session bound": the serve ledger
    degrades to always-full-serve either way, per its own "loss
    degrades to full serves" rule (:mod:`precis.serve_ledger`).
    """
    if ctx is None:
        return None
    try:
        return ctx.session
    except (AttributeError, ValueError):
        return None


def _ctx_raw_args(ctx: Context | None) -> dict[str, Any] | None:
    """The call's raw wire arguments — ``CallToolRequest.params.arguments``
    as the client sent them — or ``None`` outside a live request.

    The ledger's ``input_keys`` needs these to tell an explicit
    ``key=None`` from an omitted key: tool wrappers forward every
    declared kwarg defaulted to ``None``, so both look identical by
    dispatch time (gr504415). Same degrades-to-None contract as
    :func:`_ctx_session`.
    """
    if ctx is None:
        return None
    try:
        request = getattr(ctx.request_context, "request", None)
        if request is None:
            return None
        args = getattr(request.params, "arguments", None)
    except (AttributeError, ValueError):
        return None
    return dict(args) if isinstance(args, dict) else None


#: Wire-declared run sources the serve honors on ``params._meta.precis``
#: — the channel exists for long-lived daemon clients whose serve env
#: froze at spawn; today only asa_bot's ``PrecisClient`` uses it. The
#: meta is client-supplied, so a value outside the vocabulary is a
#: forgery: dropped with a warning (gr540852).
_WIRE_SOURCES: frozenset[str] = frozenset({"asa_bot"})

#: Per-process verdict cache for wire-declared agentlog ids —
#: ``{ref_id: names an open kind='agentlog' ref}``. One indexed SELECT
#: per new id; a cached verdict costs nothing on the long-lived client's
#: every-call meta path. Read failures are not cached — a transient
#: hiccup drops only that call's attribution.
_WIRE_AGENTLOG_OK: dict[int, bool] = {}


def _wire_agentlog_ok(store: Any, log_id: int) -> bool:
    """``log_id`` names an existing, still-open ``kind='agentlog'`` ref.

    The wire id is client-supplied: without this check any stdio client
    could stamp another run's calls (``tool_calls.agentlog_id``,
    ``touched`` links) or a nonexistent ref (gr540852). Open means
    ``retired_at IS NULL AND NOT meta ? 'ended_at'`` — the same shape
    the reaper sweeps. ``False`` when the read can't run at all.
    """
    verdict = _WIRE_AGENTLOG_OK.get(log_id)
    if verdict is not None:
        return verdict
    if store is None:
        return False
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM refs "
                "WHERE ref_id = %s AND kind = 'agentlog' "
                "AND retired_at IS NULL AND NOT meta ? 'ended_at'",
                (log_id,),
            ).fetchone()
    except Exception:
        log.warning("run-context _meta: agentlog check failed", exc_info=True)
        return False
    ok = row is not None
    _WIRE_AGENTLOG_OK[log_id] = ok
    return ok


def _ctx_run_context(ctx: Context | None, store: Any = None) -> Any:
    """Run context declared on the wire: ``CallToolRequest.params._meta``.

    A spawned ``precis serve`` takes its run attribution from
    ``PRECIS_CURRENT_AGENTLOG`` / ``PRECIS_CURRENT_SOURCE`` in its env —
    but those freeze at spawn, so a *long-lived* client (asa_bot's
    ``PrecisClient`` — one serve subprocess across many turns) can never
    carry a per-run id that way (gr540852). Such a client declares the
    run per call instead: ``params._meta = {"precis": {"agentlog_id": N,
    "source": "…"}}``.

    The declaration is honored on stdio only and is client-supplied, so
    it is validated before it binds: ``agentlog_id`` must name an
    existing, still-open agentlog ref (:func:`_wire_agentlog_ok`) and
    ``source`` must be a wire producer (:data:`_WIRE_SOURCES`) — else the
    forged half is dropped with a warning. It then binds as a
    :class:`TickContext` for the dispatch — the same ContextVar the
    in-process tick path uses, so the existing readers
    (``agentlog.current_from_env``/``current_source_from_env`` →
    ``tool_calls.agentlog_id``/``source``, ``touch_from_env`` →
    ``touched`` links) pick it up with no further plumbing. Keys the
    meta omits fall through to the ambient context/env, matching the
    overlay's merge semantics. ``None`` outside a live request, on a
    non-stdio transport with no middleware-stamped slice grant, or when
    the meta carries neither key.
    """
    if ctx is None:
        return None
    try:
        rc = ctx.request_context
        # ``RequestContext.request`` is the *transport* request context —
        # the Starlette request on HTTP, ``None`` on stdio — so it is the
        # transport gate, not a source of the MCP request. The parsed
        # ``params._meta`` lands on ``RequestContext.meta`` on every
        # transport; we honor it on stdio only — an HTTP client must not
        # be able to forge run attribution (gr540852). On HTTP the trusted
        # channel is the auth middleware's own scope stamp: a validated
        # per-slice bearer carries the slice id + agentlog id
        # (gr543694, :mod:`precis.slice_tokens`).
        request = getattr(rc, "request", None)
        if request is not None:
            return _http_slice_run_context(request)
        meta = getattr(rc, "meta", None)
    except (AttributeError, ValueError):
        return None
    if meta is None:
        return None
    raw: dict[str, Any] = (
        meta.model_dump() if hasattr(meta, "model_dump") else dict(meta)
    )
    run = raw.get("precis")
    if not isinstance(run, dict):
        return None
    log_id: int | None = None
    raw_id = run.get("agentlog_id")
    if raw_id is not None:
        try:
            v = int(str(raw_id).strip())
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            log_id = v
    if log_id is not None and not _wire_agentlog_ok(store, log_id):
        log.warning(
            "run-context _meta: agentlog_id %s names no open agentlog ref; dropped",
            log_id,
        )
        log_id = None
    raw_source = run.get("source")
    source = (
        raw_source.strip()
        if isinstance(raw_source, str) and raw_source.strip()
        else None
    )
    if source is not None and source not in _WIRE_SOURCES:
        log.warning(
            "run-context _meta: source %r is not a wire producer; dropped",
            raw_source,
        )
        source = None
    if log_id is None and source is None:
        return None
    from precis.utils.inproc_context import TickContext

    return TickContext(agentlog_id=log_id, source=source)


def _http_slice_run_context(request: Any) -> Any:
    """The run context the token-auth middleware stamped on an HTTP
    request: ``precis.slice_id`` (+ the mint's ``precis.agentlog_id``)
    from the ASGI scope, or ``None`` for an ordinary shared-token call.

    Unlike ``params._meta`` this stamp is server-issued — it only lands
    after ``slice_tokens.grant`` validated the ``td<id>.<hex>`` bearer
    against the minted file, so it is safe to bind here (gr543694).
    """
    from precis import slice_tokens
    from precis.utils.inproc_context import TickContext

    try:
        scope = getattr(request, "scope", None) or {}
        slice_id = scope.get(slice_tokens.SCOPE_SLICE_ID)
        agentlog_id = scope.get(slice_tokens.SCOPE_AGENTLOG_ID)
    except (AttributeError, ValueError):
        return None
    if not slice_id:
        return None
    return TickContext(
        source="run_slice",
        agentlog_id=agentlog_id if isinstance(agentlog_id, int) else None,
        slice_id=str(slice_id),
    )


def _ctx_grant_refs(ctx: Context | None) -> Any:
    """The scoped grant's minted ``refs`` tuple from the trusted ASGI
    stamps — ``None`` on an unscoped or stamp-less request. Bound into
    :func:`precis.principal.bind_grant_refs` so the triage verdict
    re-judges the boundary allowlist against the same refs the
    middleware validated."""
    from precis import slice_tokens

    return _asgi_scope(ctx).get(slice_tokens.SCOPE_GRANT_REFS)


def _ctx_principal(ctx: Context | None, store: Any, verb: str) -> str | None:
    """The write-attribution principal this request's bearer resolved to —
    read only from server-set ASGI scope stamps, never caller input.

    Mirrors the middleware's check order: the install bearer stamps
    ``install``; a validated slice grant stamps ``slice:<grant>:<role>``
    with the role resolved from the grant's own todo (skipped on read
    verbs — nothing stamps off a read, and the scope gate passes them
    without one); a personal token stamps ``personal:<token_id>``. No
    request (stdio / in-process dispatch) returns ``None`` — the bound
    ``None`` makes :func:`precis.principal.current` fall through to the
    ``worker:<source>`` in-process stamp.
    """
    from precis import slice_tokens
    from precis.mcp_identity import (
        SCOPE_CAPABILITY,
        SCOPE_OAUTH_IDENTITY,
        SCOPE_TOKEN_ID,
        CapabilityIdentity,
    )
    from precis.oauth.store import OAuthIdentity

    scope = _asgi_scope(ctx)
    if scope.get(principal.SCOPE_INSTALL):
        return "install"
    oauth = scope.get(SCOPE_OAUTH_IDENTITY)
    if isinstance(oauth, OAuthIdentity):
        return f"oauth:{oauth.grant_id}"
    slice_id = scope.get(slice_tokens.SCOPE_SLICE_ID)
    if slice_id:
        # A scoped grant's role IS the scope the mint wrote (reader /
        # triage, gr574082) — the boundary allowlist, not the todo's
        # ``meta.generate.role``, decides what this session may write.
        grant_scope = scope.get(slice_tokens.SCOPE_GRANT_SCOPE)
        if grant_scope in slice_tokens.SCOPES:
            return principal.for_slice(str(slice_id), str(grant_scope))
        role = (
            "unknown"
            if verb in ("get", "search")
            else principal.slice_role(store, str(slice_id))
        )
        return principal.for_slice(str(slice_id), role)
    token_id = scope.get(SCOPE_TOKEN_ID)
    if type(token_id) is int and token_id > 0:
        return f"personal:{token_id}"
    cap = scope.get(SCOPE_CAPABILITY)
    if isinstance(cap, CapabilityIdentity):
        return f"cap:{cap.token_id}"
    return None


def get(
    # See ``search`` for the Optional-required pattern (round-2 picky N-1).
    kind: str | None = None,
    # A list is the batch form (gripe/alert/todo/memory): one summary block
    # per id, or with view= that single-id view mapped per id. Declared on
    # the wire so FastMCP's pydantic layer admits it.
    id: str | int | list[str | int] | None = None,
    view: str | None = None,
    # str is the documented contract every kind's get() parses against;
    # dict/list is ALSO accepted because some MCP client bridges
    # auto-parse a JSON-shaped string value before this schema ever sees
    # it — ``_coerce_str_arg`` re-serializes it back (gr650516, same root
    # as ``text=``'s gr330034/gr261385).
    q: str | dict[str, Any] | list[Any] | None = None,
    args: dict[str, Any] | None = None,
    # every kind (see precis-fisheye-help): the eye ladder's rung —
    # kwd|summary|verbatim|fisheye|fisheye+1hop|fisheye+2hop, any of them
    # +recall-suffixed. Routed by the dispatcher to ``Handler.eye`` for the
    # kind, so a kind with no graph node answers Unsupported with the reason
    # rather than a bare chunk. The ladder labels in ``view=`` mean the same.
    extent: str | None = None,
    # draft (see precis-draft-help): reverse lookup — the draft(s) bound
    # to a project todo via the ``draft-of`` link. Mutually exclusive
    # with id=. Declared at the verb level so strict-schema MCP clients
    # don't strip it.
    project: str | int | None = None,
    # component (see precis-component-help): get(kind='component', id=…,
    # view='bom', spec=<spec_id>) is the assembly-tree consistency query —
    # annotates each BOM leaf with its current value of spec= plus a
    # uniformity summary. Declared at the verb level (mirrors search()'s
    # spec=/category= promotion) so strict-schema MCP clients don't strip
    # it; other kinds' get() ignore it (swallowed by their **kwargs).
    spec: str | None = None,
    # skill: get(kind='skill',
    # id='<slug>', full=true) forces a full re-serve past the have=<rev>
    # stub — the deprecated spelling of extent='verbatim' (gr568808;
    # ``have`` rides args=, see precis-addressing-help); tag=/kinds= narrow the *catalogue*
    # listing (get(kind='skill', id='toc') or a bare get(kind='skill'))
    # to one tags:/kinds: frontmatter axis value — distinct from a
    # per-ref smart-toc (see precis-toc-help), which these don't touch.
    # Declared at the verb level so strict-schema MCP clients don't
    # strip them. On a kind whose get() doesn't declare `full` the flag
    # folds to `view='full'` — the complete-read spelling callers
    # generalise from here (gr593337).
    full: bool | None = None,
    tag: str | None = None,
    kinds: str | None = None,
    # FastMCP injects the live per-request ``Context`` here when a
    # tool function declares a parameter annotated with it — excluded
    # from the wire schema (see ``mcp.server.fastmcp.tools.base.Tool.
    # from_function``'s ``skip_names``), so this adds nothing to what a
    # client sees or must pass. Used only to key the skill serve ledger
    # off the real MCP session (``ctx.session``) for the duration of
    # this call — see :mod:`precis.serve_ledger`.
    ctx: Context | None = None,
) -> str:
    """Read a ref or compute a value.

    `id=` is the canonical handle (`pa5`, `mc42`), a slug, or a numeric
    id — a bare number is a paper's cite_key, not its id; papers also
    accept a DOI. `view=` picks a display variant (kind-specific:
    'abstract', 'bibtex'). `q=` is a free-text query for compute-style
    kinds — and expands a `fisheye+2hop` group (`extent=` below).
    `args=` holds typed extras; an unknown key fails the call with
    `[error:BadInput]` listing the keys.
    `extent=` is a fisheye rung: 'fisheye' (node +
    surroundings), 'fisheye+1hop' (linked neighbours), 'fisheye+2hop'
    (second hop as counts; expand with `q='<kind>:<label>'`); any rung
    + '+recall' (similar unlinked refs).
    `project=`: draft's owning todo. `spec=`: component bom. `full=`,
    `tag=`, `kinds=`: skill (`full`, deprecated for `extent=`, folds to
    `view='full'` on other kinds). NotFound
    "unknown kind" with "routes through
    the <role> node": see the full reference.

    Full reference: get {"path": "skill/get", "id": "precis-get-help"}.
    """
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        payload: dict[str, Any] = {
            "kind": kind,
            "id": id,
            "view": view,
            "q": _coerce_str_arg(q),
        }
        if args is not None:
            trace_filters = (
                kind == "agentlog"
                and isinstance(id, str)
                and (id == "/traces" or id.startswith("/traces?"))
            )
            # view='logbook' (gr592279) reads args['q'] as its in-window
            # text filter. Top-level q= on get() stays
            # find-in-ref's door, so the two never collide inside the
            # handler — but a call passing both is ambiguous and refuses.
            logbook_q = kind == "quest" and view == "logbook"
            reserved = (
                ("id", "view", "q")
                if trace_filters or kind == "handle"
                else ("kind", "id", "view")
                if logbook_q
                else ("kind", "id", "view", "q")
            )
            err = _check_reserved_args(args, reserved=reserved)
            if err is not None:
                return err
            if logbook_q and q is not None and "q" in args:
                from precis.errors import BadInput

                return _validation_error(
                    _get_runtime().render_error(
                        BadInput(
                            "q= and args={'q': …} both set on view='logbook'",
                            next=(
                                "pass one — q= is find-in-ref, args={'q': …} "
                                "is the logbook filter"
                            ),
                        )
                    )
                )
            payload["__extras__"] = dict(args)
        if extent is not None:
            payload["extent"] = extent
        if project is not None:
            payload["project"] = project
        # component range/consistency filter — forwarded only when set so a
        # plain get() never trips the spec= interception path in the
        # component handler (mirrors search()'s spec=/category= promotion).
        if spec is not None:
            payload["spec"] = spec
        if full is not None:
            payload["full"] = full
        if tag is not None:
            payload["tag"] = tag
        if kinds is not None:
            payload["kinds"] = kinds

        # ``_dispatch`` returns ``str`` on success and ``CallToolResult``
        # with ``isError=True`` on failure. We propagate both verbatim;
        # FastMCP's ``FuncMetadata.convert_result`` passes
        # ``CallToolResult`` through unchanged so the protocol
        # ``isError`` flag is preserved. CLI consumers unwrap via
        # :func:`precis.tools.cli_adapter.run_tool_from_cli`.
        return _dispatch("get", payload, ctx=ctx)
    finally:
        serve_ledger.unbind(token)


def search(
    # Dispatch and handlers decide whether the search shape needs ``q``,
    # so ranked paper calls can supply ``queries`` and listings can use
    # their own filters. Missing required input gets a runtime BadInput.
    # dict/list is also accepted: some MCP client bridges auto-parse a
    # JSON-shaped string value before this schema sees it —
    # ``_coerce_str_arg`` re-serializes it back (gr650516, same root as
    # ``text=``'s gr330034/gr261385).
    q: str | dict[str, Any] | list[Any] | None = None,
    kind: str | None = None,
    scope: str | None = None,
    page_size: int | None = None,
    # ``k=`` / ``limit=`` are the two spellings agents reach for out of
    # habit (top-k retrieval, SQL LIMIT) — declared here rather than left
    # to gr334695's strict unknown-kwarg rejection, and normalised to
    # ``page_size`` (the canonical name) just below. Real parameters, not
    # ``**kw`` tolerance, so the slim layer can promote them.
    k: int | None = None,
    limit: int | None = None,
    # ``offset=`` is the third legacy spelling — an item count into a
    # paging model that no longer exists (gr530420): ``offset=0`` is an
    # accepted no-op on the ``interpreted:`` line, anything past it
    # refuses like ``page=2`` does. Declared for the same reason as
    # k=/limit=: the slim schema doesn't advertise it, so mcp_slim
    # promotes it here.
    offset: int | None = None,
    tags: list[str] | None = None,
    reach: str | None = None,
    exclude: list[str] | None = None,
    angle: float | None = None,
    n: int | None = None,
    like: str | None = None,
    view: str | None = None,
    mode: str | None = None,
    # finding-specific filter: short-circuits a STATUS:<value> tag
    # filter. Defaults to 'established' on the finding handler; pass
    # 'tracing' / 'multi_candidate' / 'dead_chain' to inspect a
    # specific lifecycle cohort, or '*' to see all. On kind='machine'
    # it filters the heartbeat-derived state instead — 'live' /
    # 'stale' / 'no heartbeat' (see precis-machine-help). Declared at
    # the verb level so the schema advertises it to strict-schema clients.
    status: str | None = None,
    # finding-specific epistemic filter, orthogonal to status= (which is
    # the chase lifecycle). 'signed' = a human attesting key stands behind
    # the claim; 'verified' = at least one verified supporting edge and no
    # live contradicts; 'disputed' = the contradicted cohort; 'any' = no
    # filter. Declared at the verb level so strict-schema clients keep it.
    trust: str | None = None,
    # Broad / high-recall retrieval (paper kind). ``queries=`` are extra
    # question reformulations and ``answers=`` are hypothetical-answer
    # passages (HyDE); each becomes a ranked leg reciprocal-rank-fused
    # with ``q`` so a chunk that surfaces across phrasings wins —
    # robustness to the exact wording. ``per_paper=`` caps hits per paper
    # to spread coverage across more sources. Declared at the verb level
    # so the schema advertises them to strict-schema clients.
    queries: list[str] | None = None,
    answers: list[str] | None = None,
    per_paper: int | None = None,
    # Row granularity (paper kind): ``'paper'`` (default) returns one row
    # per paper — best hit's handle, a ``+N`` count of its other hits,
    # that chunk's keywords; ``'chunk'`` is the per-hit drill shape,
    # implicit when ``scope=`` is set. Declared at the verb level so the
    # schema advertises it to strict-schema clients.
    unique_per: str | None = None,
    # Deep search (paper kind): ``good=True`` queues an async
    # coordinator campaign (fuse → LLM triage children → merged
    # verdict) and returns a job handle instead of hits — poll
    # ``get(kind='job', id=…)``.
    good: bool | None = None,
    # Field-scoped paper lookup (paper kind). ``title=`` / ``author=``
    # return paper *records* — handle + one-line citation + a cite path —
    # instead of body-chunk hits. The targeted finder for "I know the
    # title / an author": matches refs.title (trigram+FTS) / refs.authors
    # (jsonb) directly, held copies first, so an exact title or a bare
    # surname lands the paper itself rather than other papers' text.
    title: str | None = None,
    author: str | None = None,
    # scope results to a folder's placement subtree.
    # Accepts the folder id, 'folder:N', the fo<N> handle, or the
    # folder's (unique) name. Forces the cross-kind fan-out even with
    # a single kind= so hits can be membership-filtered.
    folder: str | int | None = None,
    # Unified item view (Slice 2): cross-kind chunk search — one best
    # chunk per ref, over a set of kinds at once. ``sort='recency'``
    # orders by ``refs.created_at`` (newest first) instead of relevance;
    # ``since=`` / ``until=`` (ISO date/timestamp) bound that date axis.
    # Any of the three routes to the cross-kind primitive — combine with
    # ``kind='paper,patent'`` (or omit kind for every source kind).
    sort: str | None = None,
    # Memory read inventory (view='reads'): lifetime counter/size thresholds
    # and a SPACE value; 'untagged' selects memories without an active SPACE.
    space: str | None = None,
    min_chars: int | None = None,
    min_reads: int | None = None,
    since: str | None = None,
    until: str | None = None,
    # material range filter (see precis-material-help): search(kind='material',
    # property='thermal_conductivity', max=0.05) — bounds are inclusive, in the
    # property's canonical unit; maturity= narrows to commercial|lab|speculative.
    # Declared at the verb level so strict-schema MCP clients don't strip them.
    property: str | None = None,
    min: float | None = None,
    max: float | None = None,
    maturity: str | None = None,
    # measure range search (see precis-measure-help): search(kind='measure',
    # property='measurand/bond-length', min=1.4, unit='Å', q='quant=Q4') —
    # ``unit`` is the unit of ``min``/``max`` and of the output; values are
    # stored in SI and converted at the edge. Other kinds refuse it.
    unit: str | None = None,
    # component range filter (see precis-component-help): search(kind='component',
    # spec='max_working_pressure', min=20, category='hose') — same range-filter
    # shape as material's property=, plus category= to narrow which component
    # category the spec is being read against.
    spec: str | None = None,
    category: str | None = None,
    # rxn precedent filter (see precis-rxn-help): search(kind='rxn',
    # property='yield', min=70, reaction_class='RXNO:0000024') — the same
    # range-filter shape as material's property=, narrowed to one
    # transformation class. This is the precedent read: "what yields do amide
    # couplings actually give", answerable for a molecule nobody has made,
    # unlike an exact-reaction lookup.
    reaction_class: str | None = None,
    # discovery filter (see precis-search-help / precis-draft-help
    # "backfill"): uncited=<draft handle/slug/id> drops every source that
    # draft already cites — directly, or as a cited claim hub's
    # evidence-supporter (never a contradictor, which keeps surfacing) —
    # so the results are the corpus minus what's already grounded. The
    # query-driven complement to get(kind='draft', view='backfill')'s
    # text-driven recall. Declared at the verb level so strict-schema MCP
    # clients don't strip it.
    uncited: str | None = None,
    # link-only filter (job kind — see precis-job-help): search(kind='job',
    # link='gripe:42') lists every job linked to the given target,
    # most-recently-updated first, no q=/tags= required. Declared at the
    # verb level so strict-schema clients don't strip it before it ever
    # reaches the handler.
    link: str | None = None,
    # skill: narrows an empty-q=
    # (index) or a real search to one tags:/kinds: frontmatter axis
    # value. Distinct from the existing ``tags=`` list filter above (a
    # different, cross-kind per-ref tag axis). Declared at the verb
    # level so strict-schema clients don't strip them; other kinds'
    # search() ignore them.
    tag: str | None = None,
    kinds: str | None = None,
    # se library search (docs/backlog/blocktree-library-build-plan.md
    # §Slice 4 / port-pose-and-composition-search.md Decision 2):
    # search(kind='se', wants={'stimulus': 'light', 'bistable': True, ...})
    # ranks every non-instance block in the library against a per-attribute
    # wishlist — never a strict filter. One dict kwarg rather than a flat
    # kwarg per attribute because the vocabulary IS star-schema data
    # (material_properties.prop_id / component_specs.spec_id), not code; a
    # fixed parameter list would bake the row vocabulary into the verb
    # signature. Declared at the verb level so strict-schema MCP clients
    # don't strip it.
    wants: dict[str, Any] | None = None,
    # search(kind='se', compose={'delta': [lo, hi], 'span': [lo, hi]}) —
    # the composition proposer (port-pose-and-composition-search.md):
    # enumerates n switches + m spacers over the library against a
    # requirement box, scored like wants=. Same one-dict rationale. Also
    # takes the string form '<design>#<block>' (Decision 3), which reads
    # the box off a block's declared transition requires= instead.
    compose: dict[str, Any] | str | None = None,
    # taxon facets (see precis-taxon-help): search(kind='taxon',
    # under='taxon:42' | 'measurand/temperature', axis='method', depth=2)
    # returns the descendants of ``under`` (never ``under`` itself), edges
    # restricted to meta.axis == axis, at most ``depth`` hops. With q= the
    # ranked hits are intersected with that set. On every OTHER kind,
    # under= restricts to refs with an instance-of link into the node's
    # subtree (a list intersects); axis=/depth= shape that walk. Declared at
    # the verb level so strict-schema clients don't strip them.
    under: str | int | list[str] | None = None,
    axis: str | None = None,
    depth: int | None = None,
    # machine filters (see precis-machine-help): search(kind='machine',
    # platform='linux', role='worker') narrows the host list by the ref's
    # stable-fact meta (case-insensitive substring). status= — the
    # heartbeat-derived 'live'|'stale'|'no heartbeat' — rides the existing
    # status= param declared above. Declared at the verb level so
    # strict-schema clients don't strip them.
    platform: str | None = None,
    role: str | None = None,
    # Labelled independent memory searches (see precis-search-help):
    # ``batch=[{'key': 'jane', 'q': 'Jane'}, ...]`` runs 1–8 ordinary
    # searches in one call, each labelled — a JSON envelope preserves
    # every item's own ranking and error. Declared at the verb level so
    # the schema advertises it (gr568808 — it used to hide inside
    # ``args=``); nested ``args={'batch': …}`` hoists to here, and a
    # kind that doesn't implement it refuses ``not on <kind> yet``.
    batch: list[dict[str, Any]] | None = None,
    # Typed extras, mirroring ``get``'s ``args=``: rides ``__extras__`` so a
    # handler declaring ``args`` (todo's view='doable' reads ``args['under']``)
    # gets the dict, others get the keys flattened and whitelist-checked.
    # Previously undeclared → ``args={'under': N}`` was silently dropped
    # (gr461375).
    args: dict[str, Any] | None = None,
    # See ``get`` — FastMCP injects the live per-request ``Context``
    # here (excluded from the wire schema); used only to key the skill
    # serve ledger off the real MCP session for this call.
    ctx: Context | None = None,
) -> str:
    """Hybrid lexical + semantic search across kinds.

    `page_size` ≤ 100 selects the top-N hits (`k=`/`limit=` read as it).
    Omit `kind` (or `'*'`) for cross-kind fan-out; `exclude=` skips
    slugs; `reach=` ('local'|'remote'|'both'; patent/edgar); `folder=`
    scopes. `scope=` searches inside one ref (handle or slug) — the
    find-in-ref read; only kinds that implement it accept scope=, and
    their refusal names the ones that do. `status=` filters by
    `STATUS:` tag on kinds that carry that axis.

    `mode=` 'hybrid' (default) / 'lexical' (exact) / 'semantic' /
    'verbatim' (all query words as chunk keywords). `angle=`+`like=`
    spray `n` diverse hits; `view='dreamable'`/`'stubs'` browse.

    paper: one row per paper by default (`unique_per='chunk'` drills into
    per-hit rows — `scope=` implies it, and `per_paper=` caps hits per
    paper there). Ranked paper search accepts `queries=` with no `q=`
    and uses the first usable phrasing as `q`. Optional `answers=`
    (HyDE) add legs and require `q=` or `queries=`. `good=True`
    queues a deep search with `q=`; `title=`/`author=` search by byline.
    skill: `queries=` (≤5 phrasings, one intent) fuses section rows by
    rank with per-query attribution — never a page; memory `batch=`
    stays its labelled envelope.
    finding: `trust='verified'|'signed'|'disputed'|'any'`; `status=`.
    `uncited=<draft>` drops already-cited sources. se: `wants=` ranked
    library search (never a filter); `compose=` proposer over it.
    measure: `property=`+`min=`/`max=` in `unit=` (e.g. 'Å'), `q=` conditions.
    memory: `batch=[{key, q, ...}]` runs 1–8 labelled independent
    searches in one call — a JSON envelope, never fused.

    Full docs: get {"path": "skill/get", "id": "precis-search-help"}.
    """
    if core_kind_for(kind) is not None or getattr(
        getattr(_runtime, "hub", None), "copied_database", False
    ):
        # All public search parameters default to None. Forward only supplied
        # values, keeping their names; Content owns modes, paging and filters.
        content_payload = {
            name: value
            for name, value in locals().items()
            if name not in {"ctx", "args"} and value is not None
        }
        if args is not None:
            err = _check_reserved_args(args, reserved=("kind", "q", "view"))
            if err is not None:
                return err
            content_payload["__extras__"] = dict(args)
        token = serve_ledger.bind(_ctx_session(ctx), _ctx_raw_args(ctx))
        try:
            return _dispatch("search", content_payload, ctx=ctx)
        finally:
            serve_ledger.unbind(token)

    # A bridge-coerced dict/list q restores to the JSON string the
    # caller authored before anything downstream reads it (gr650516).
    q = _coerce_str_arg(q)
    # Validate page_size at the boundary. Errors round-trip via
    # ``_validation_error`` so the MCP ``isError`` flag survives.
    from precis.errors import BadInput

    # Refusal ``next=`` calls echo the caller's kind so a non-paper
    # caller isn't sent to a kind it never searched; 'paper' is the
    # fallback only when no kind was given (gr536312).
    _next_kind = kind or "paper"

    # Alias acknowledgments are prose prefixed to an ordinary result.
    # The labelled batch envelope must remain complete JSON instead.
    if batch is not None or (args is not None and "batch" in args):
        batch_aliases = [
            name
            for name, value in (("k", k), ("limit", limit), ("offset", offset))
            if value is not None
        ]
        if batch_aliases:
            runtime = _get_runtime()
            return _validation_error(
                runtime.render_error(
                    BadInput(
                        f"memory search batches do not support {', '.join(batch_aliases)}=",
                        next="use page_size= (maximum 10 per batch item) and omit "
                        "k=/limit=/offset= from the batch call",
                    )
                )
            )

    # k=/limit= are aliases for page_size= (gr338443, gr530420). Collect
    # whichever of {page_size, k, limit} were actually given a value (all
    # three default to None, so an explicit page_size=10 still counts as
    # given). Agreeing values (including a caller passing the same
    # number twice under different names) are fine; disagreeing ones
    # are BadInput naming page_size as the one true spelling.
    _psize_given: list[tuple[str, int]] = []
    if page_size is not None:
        _psize_given.append(("page_size", page_size))
    if k is not None:
        _psize_given.append(("k", k))
    if limit is not None:
        _psize_given.append(("limit", limit))
    if len({v for _, v in _psize_given}) > 1:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    "search {} got conflicting page_size/k/limit values: "
                    + ", ".join(f"{name}={value}" for name, value in _psize_given),
                    next="pass one — page_size= is the canonical name",
                )
            )
        )
    # A deprecated spelling names its reading on the interpreted: first
    # line (gr514469) — one release, then k=/limit= go away.
    _psize_reading = (
        f"'{_psize_given[0][0]}' read as 'page_size' — the deprecated "
        "alias; 'page_size' is canonical"
        if _psize_given and _psize_given[0][0] != "page_size"
        else None
    )
    page_size = _psize_given[0][1] if _psize_given else None

    if page_size is not None and (not isinstance(page_size, int) or page_size <= 0):
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"page_size must be a positive integer, got {page_size!r}",
                    next=f"{render_verb('search', _next_kind, q='...', page_size=10)}",
                )
            )
        )
    if page_size is not None and page_size > _SEARCH_PAGE_SIZE_MAX:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"page_size={page_size} exceeds maximum {_SEARCH_PAGE_SIZE_MAX}",
                    next=(
                        f"retry with page_size={_SEARCH_PAGE_SIZE_MAX}; "
                        'use "under": "<taxon>", "depth": 1, "axis": "<axis>" '
                        "to narrow descendants, or refine q="
                        if kind == "taxon"
                        else f"narrow with scope= or refine q=; "
                        f"max page_size is {_SEARCH_PAGE_SIZE_MAX}"
                    ),
                )
            )
        )

    # offset= counted *items* in the paging model main removed
    # (gr530420): there is no page for it to land on. offset=0 is an
    # accepted no-op announced on the interpreted: line; anything past
    # it refuses the way page= does — next= names page_size= and how to
    # narrow the query.
    _offset_reading = None
    if offset is not None:
        runtime = _get_runtime()
        if not isinstance(offset, int) or offset < 0:
            return _validation_error(
                runtime.render_error(
                    BadInput(
                        f"offset must be a non-negative integer, got {offset!r}",
                        next=f"{render_verb('search', _next_kind, q='…', page_size=10)}",
                    )
                )
            )
        if offset:
            return _validation_error(
                runtime.render_error(
                    BadInput(
                        f"offset={offset} asks for results past the "
                        "bounded top-N set — search no longer paginates",
                        next=(
                            f"{render_verb('search', _next_kind, q='<more specific terms>', page_size=10)}"
                        ),
                    )
                )
            )
        _offset_reading = (
            "'offset=0' is a no-op — search returns a bounded "
            "top-N set, not continuation pages"
        )

    # Validate the ranking mode at the boundary so an unknown value
    # surfaces as the canonical BadInput envelope, not a silent
    # default-to-hybrid that hides a typo. ``regex`` is a draft-only mode
    # (grep over draft chunks, handled by DraftHandler._regex_find) — accept
    # it here only when the kind is draft, else it stays an unknown mode.
    # gr178511: the draft handler implemented regex find but this validator
    # rejected it for every kind before dispatch could reach the handler.
    _allowed_modes = {"hybrid", "lexical", "semantic", "verbatim", "literal"}
    if (kind or "").strip().lower() == "draft":
        _allowed_modes.add("regex")
    # ``pattern`` is python-only (structural predicates over the AST index).
    if (kind or "").strip().lower() == "python":
        _allowed_modes.add("pattern")
    if mode is not None and mode.strip().lower() not in _allowed_modes:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"unknown search mode {mode!r}",
                    next="mode='hybrid' (default) | 'lexical' | 'semantic' | 'verbatim' | 'literal'",
                )
            )
        )

    # Browse and ranked source searches accept different sort contracts.
    from precis.utils.browse_sort import numeric_browse

    browse = numeric_browse(
        kind,
        {
            "q": q,
            "view": view,
            "since": since,
            "until": until,
            "link": link,
            "folder": folder,
        },
    )
    memory_reads = (kind or "").strip().lower() in {"memory", "me"} and view == "reads"
    # ``recent`` is the spelling callers reach for (gr572709): alias it
    # at the boundary so the forwarded payload carries the canonical
    # ``recency`` token downstream handlers match on.
    if sort is not None and sort.strip().lower() == "recent":
        sort = "recency"
    sorts = (
        {"reads", "size", "score"} if memory_reads else _accepted_sorts(kind, browse)
    )
    if sort is not None and sort.strip().lower() not in sorts:
        runtime = _get_runtime()
        # Name the kind's actual accepted set — the generic paper-only
        # recipe was wrong advice for kinds with handler-owned sorts
        # (cfp's 'deadline'/'opens_on'; gr484229-era mining).
        next_call = (
            'search {"t": "memory", "view": "reads", "sort": "reads"} '
            "— sort accepts reads, size or score"
            if memory_reads
            else f"sort= accepts {sorted(sorts)} for this call — e.g. "
            f"{render_verb('search', kind, sort='prio')}"
            if browse
            else f"sort= accepts {sorted(sorts)} for kind={kind!r} — e.g. "
            'search {"t": "paper,patent", "q": "your query", "sort": "recency"} '
            "or sort='relevance' with q="
        )
        return _validation_error(
            runtime.render_error(
                BadInput(f"unknown search sort {sort!r}", next=next_call)
            )
        )

    # Broad-retrieval leg cap: bound the fan-out so a runaway call can't
    # fire dozens of embeds + SQL legs. queries + answers each cap at 8.
    if queries is not None and len(queries) > 8:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"queries= has {len(queries)} entries, max 8",
                    next="pass up to 8 distinct rephrasings; merge the rest",
                )
            )
        )
    if answers is not None and len(answers) > 8:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"answers= has {len(answers)} entries, max 8",
                    next="pass up to 8 hypothetical-answer passages (HyDE)",
                )
            )
        )
    # NB ``isinstance(True, int)`` is True in Python — reject bools
    # explicitly so ``per_paper=True`` doesn't silently become cap 1.
    if per_paper is not None and (
        isinstance(per_paper, bool) or not isinstance(per_paper, int) or per_paper < 1
    ):
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"per_paper must be a positive integer, got {per_paper!r}",
                    next="per_paper=2 keeps at most 2 hits per paper",
                )
            )
        )
    if unique_per is not None and str(unique_per).strip().lower() not in {
        "paper",
        "chunk",
    }:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"unique_per must be 'paper' or 'chunk', got {unique_per!r}",
                    next="unique_per='chunk' lists one row per chunk hit",
                )
            )
        )

    # Deep-search gate: ``good=True`` is a paper-only surface (it mints
    # a coordinator campaign, not a ranked page). Reject other kinds at
    # the boundary so the error is immediate rather than a silent
    # pass-through into a handler that ignores the flag.
    if good and kind != "paper":
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    f"good=True is a paper-only deep search (kind={kind!r})",
                    next='search {"t": "paper", "q": "…", "good": true}',
                )
            )
        )

    payload: dict[str, Any] = {
        "kind": kind,
        "q": q,
        "scope": scope,
        "page_size": page_size,
        "page": 1,
    }

    # Only forward optional kwargs when set
    if tags is not None:
        payload["tags"] = tags
    if reach is not None:
        payload["reach"] = reach
    if exclude is not None:
        payload["exclude"] = exclude
    # Angle-spray knobs — forwarded only when set so a plain search
    # never trips the angle interception path in the runtime.
    if angle is not None:
        payload["angle"] = angle
    if n is not None:
        payload["n"] = n
    if like is not None:
        payload["like"] = like
    # ``view='dreamable'`` routes to the salience focus-region search
    # (seed + ANN ring); other views pass through to the handler.
    if view is not None:
        payload["view"] = view
    if status is not None:
        payload["status"] = status
    if trust is not None:
        payload["trust"] = trust
    if mode is not None:
        payload["mode"] = mode
    # Broad-retrieval knobs — forwarded only when set so a plain search
    # is byte-identical to its prior payload (single lex+sem path).
    if queries is not None:
        payload["queries"] = queries
    if answers is not None:
        payload["answers"] = answers
    if per_paper is not None:
        payload["per_paper"] = per_paper
    if unique_per is not None:
        payload["unique_per"] = unique_per
    if good is not None:
        payload["good"] = bool(good)
    if title is not None:
        payload["title"] = title
    if author is not None:
        payload["author"] = author
    if folder is not None:
        payload["folder"] = folder
    # Cross-kind source-search knobs (Slice 2) — forwarded only when set
    # so a plain search never trips the source-search interception path.
    if sort is not None:
        payload["sort"] = sort
    if space is not None:
        payload["space"] = space
    if min_chars is not None:
        payload["min_chars"] = min_chars
    if min_reads is not None:
        payload["min_reads"] = min_reads
    if since is not None:
        payload["since"] = since
    if until is not None:
        payload["until"] = until
    # material range filter — forwarded only when set so a plain search
    # never trips the property= interception path in the material handler.
    if property is not None:
        payload["property"] = property
    if min is not None:
        payload["min"] = min
    if max is not None:
        payload["max"] = max
    if maturity is not None:
        payload["maturity"] = maturity
    # measure unit — forwarded only when set, same discipline.
    if unit is not None:
        payload["unit"] = unit
    # component range filter — forwarded only when set so a plain search
    # never trips the spec= interception path in the component handler.
    if spec is not None:
        payload["spec"] = spec
    if category is not None:
        payload["category"] = category
    # rxn precedent filter — forwarded only when set, same discipline.
    if reaction_class is not None:
        payload["reaction_class"] = reaction_class
    # Discovery filter — forwarded only when set so a plain search never
    # trips the uncited= resolution path in the runtime dispatcher.
    if uncited is not None:
        payload["uncited"] = uncited
    # link-only filter — forwarded only when set so a plain search never
    # trips the link= resolution path in the runtime dispatcher.
    if link is not None:
        payload["link"] = link
    # skill tags:/kinds: axis filter — forwarded only when set, same
    # discipline as every optional kwarg above. Single-kind skill search
    # rejects the plural ``tags=`` (the cross-kind per-ref filter, which
    # SkillHandler would silently swallow) so an agent reaching for the
    # topic axis gets redirected instead of unfiltered hits.
    if kind == "skill" and tags is not None:
        runtime = _get_runtime()
        return _validation_error(
            runtime.render_error(
                BadInput(
                    "the skill kind has no tags= filter — the topic axis "
                    "is the singular tag=",
                    next='search {"t": "skill", "q": "…", "tag": "drafting"}',
                )
            )
        )
    if tag is not None:
        payload["tag"] = tag
    if kinds is not None:
        payload["kinds"] = kinds
    # se library search — forwarded only when set, same discipline as every
    # optional kwarg above.
    if wants is not None:
        payload["wants"] = wants
    if compose is not None:
        payload["compose"] = compose
    # taxon facets — forwarded only when set, same discipline.
    if under is not None:
        payload["under"] = under
    if axis is not None:
        payload["axis"] = axis
    if depth is not None:
        payload["depth"] = depth
    # machine stable-fact filters — forwarded only when set, same
    # discipline. status= already forwards above (heartbeat-derived
    # live/stale/'no heartbeat' for this kind, not a STATUS: tag).
    if platform is not None:
        payload["platform"] = platform
    if role is not None:
        payload["role"] = role
    # memory batch — forwarded only when set, same discipline.
    if batch is not None:
        payload["batch"] = batch
    if args:
        err = _check_reserved_args(args, reserved=("kind", "q", "view"))
        if err is not None:
            return err
        payload["__extras__"] = dict(args)

    # See ``get`` for the ``str | CallToolResult`` return contract, and
    # for why the serve-ledger session binds only around the dispatch
    # that can actually reach a handler (every early return above this
    # point is a pre-dispatch validation error).
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        result = _dispatch("search", payload, ctx=ctx)
        _readings = [r for r in (_psize_reading, _offset_reading) if r is not None]
        if _readings and isinstance(result, str):
            result = f"{_INTERPRETED_PREFIX}{'; '.join(_readings)}\n{result}"
        return result
    finally:
        serve_ledger.unbind(token)


def put(
    # See ``search`` for the Optional-required pattern (round-2 picky N-1).
    kind: str | None = None,
    mode: str | None = None,
    stages: list[str] | None = None,
    action: str | None = None,
    wait_s: float | None = None,
    id: str | int | list[str | int] | None = None,
    # str is the documented contract every handler parses against; dict/
    # list is ALSO accepted because some MCP client bridges auto-parse a
    # JSON-shaped string value before this schema ever sees it — see
    # ``_coerce_text_body`` (gr330034/gr261385). A LIST of ids is the todo
    # batch-answer shape: put(kind='todo', id=[...], text='answer: …')
    # appends the one answer to every ask (gr735227).
    text: str | dict[str, Any] | list[Any] | None = None,
    tags: list[str] | None = None,
    untags: list[str] | None = None,
    link: str | None = None,
    unlink: str | None = None,
    rel: str | None = None,
    # Typed extras for kinds whose write payload is nested and polymorphic
    # rather than a flat field list — today ``pcb``, whose whole surface
    # (netlist authoring plus every ``op=``) is addressed through this dict.
    # Mirrors ``get``'s ``args=`` and rides the same ``__extras__`` channel;
    # ``dispatch`` forwards it unflattened to any handler that declares an
    # explicit ``args: dict`` parameter (``PcbHandler.put`` does).
    #
    # This is DECLARED, not tunnelled, so it appears in the advertised MCP
    # schema — which is what the note below actually requires. gr267461: its
    # absence made every ``put(kind='pcb', args={...})`` in
    # ``precis-pcb-help`` raise ``unexpected keyword argument 'args'``, so
    # the entire pcb write path was unreachable from MCP, ``precis tools``
    # and ``precis eval`` alike, while handler-level tests kept passing by
    # calling ``PcbHandler.put`` directly.
    args: dict[str, Any] | None = None,
    # Kind-specific kwargs. Declared here (rather than tunnelled through
    # ``args=``) so the JSON Schema advertised over MCP matches what the
    # help skills document — strict-schema clients (Claude Desktop, etc.)
    # otherwise reject these calls before the server-side per-kind error
    # paths can teach the agent what's missing.
    # finding (see precis-finding-help):
    title: str | None = None,
    body: str | None = None,
    scope: dict[str, Any] | None = None,
    cited_in: str | None = None,
    # finding mode='directed_mint': qualify one proposed claim against
    # a live evidence chunk (source_handle=) and preview unless apply=True.
    proposed: str | None = None,
    demand: str | None = None,
    apply: bool | None = None,
    # finding Taproot hub-mint (see precis-taproot-mint-help): supporters= (a list
    # of {paper, role?, source_handle?}) with NO cited_in mints/converges a
    # claim HUB instead of a chase finding — title=/body= carry the claim
    # sentence. Supplying both supporters= and cited_in= errors (two modes).
    supporters: list[dict[str, Any]] | None = None,
    # dedup=False skips the semantic near-duplicate cascade the hub-mint door
    # runs before minting (block → dedup_judge → place); the response says
    # so. A string steers a near-duplicate refusal: 'attach:fi<N>' attaches
    # the supporters to hub fi<N>; 'force' mints anyway. Default (None) = the
    # handler's True.
    dedup: bool | str | None = None,
    # finding acquisition-mode (see precis-finding-help): wants= (a list of
    # {'doi':…} / {'arxiv':…} / {'title':…,'url':…} descriptors, >=1) +
    # provenance= (a ref/chunk handle for where the claim came from) INSTEAD
    # of cited_in= — mints STATUS:acquiring plus one DREAM:acquire paper stub
    # per descriptor for a claim whose supporting paper isn't in the corpus
    # yet. Declared at the verb level so strict-schema MCP clients don't
    # strip them — without this, the door was unreachable over MCP even
    # though FindingHandler.put fully implemented it (gr262482/gr250273).
    wants: list[dict[str, Any]] | None = None,
    provenance: str | None = None,
    # finding hypothesis-proposal (see precis-nanopub-help): hypothesis=True
    # proposes a nanopub HYPOTHESIS — a conjecture, which by type carries no
    # evidence, so it takes motivated_by= (>=2 artifacts across >=2 source
    # papers, pc<id> to ground at a passage) plus motivation= (the inferential
    # leap) and testable_by= (the discriminating experiment) instead of
    # supporters=/cited_in=. llm_models= names the authoring model id(s) —
    # required: an agent-prepared artifact attributes its machine author.
    # from_memory= records the note that reasoned its
    # way here. Prepares and parks it for review; approve/sign stay human-only.
    hypothesis: bool = False,
    motivation: str | None = None,
    testable_by: str | None = None,
    motivated_by: list[str] | None = None,
    llm_models: list[str] | None = None,
    from_memory: str | None = None,
    # citation (see precis-citation-help):
    source_handle: str | None = None,
    source_quote: str | None = None,
    char_offset: int | None = None,
    verifier_confidence: float | None = None,
    verifier_caveats: str | None = None,
    verified_at: str | None = None,
    # route / protein compute-mint (see precis-lab-help): the engine
    # selector plus its knobs. ``target=`` (the product SMILES / the
    # sequence) already rides the cron block below. Declared at the verb
    # level (the gr262482 pattern) because the whole precis-chem /
    # precis-bio mint surface was otherwise unreachable over MCP —
    # ``RouteHandler.put`` and ``ProteinHandler.put`` accepted these all
    # along, but a strict-schema client strips what the schema omits and
    # every handler's ``**_kw`` swallows the rest silently.
    # ``constraints=['ewod-oil']`` declares the execution platform a route
    # is planned for; ``sequence``/``seeds`` are the protein side.
    engine: str | None = None,
    max_steps: int | None = None,
    max_routes: int | None = None,
    strategy: str | None = None,
    # route: re-ask the STEER rerank for an already-ranked strategy
    # (gr491367 — the rerank is a put; view='steer' only reads the cache).
    refresh: bool | None = None,
    requested_by: int | str | None = None,
    constraints: list[str] | str | None = None,
    sequence: str | None = None,
    seeds: int | None = None,
    # job (see precis-job-help):
    job_type: str | None = None,
    executor: str | None = None,
    params: dict[str, Any] | None = None,
    # blind-retry dedupe key (gr658432; precis-put-help): jobs first,
    # now any numeric-ref kind whose put declares it — a same-key retry
    # after a stalled put returns the first write's ref instead of
    # double-filing.
    idem_key: str | None = None,
    # job resource-slot reservation (see precis-job-help): explicit
    # {resource: units} tokens (e.g. {'gpu': 1}) stamped onto
    # meta.requires, held from claim to terminal — the mechanism that
    # serializes GPU-bound jobs one-at-a-time per host. Declared at the
    # verb level (the gr262482 pattern) so strict-schema MCP clients don't
    # strip it — JobHandler.put has accepted requires= since 47671907, but
    # it never reached the schema nor the dispatch payload, so an
    # MCP-dispatched GPU job couldn't reserve its slot and collided with
    # campaign-dispatched siblings on the same host.
    requires: dict[str, int] | None = None,
    # job parent (see precis-job-help): the ref this job hangs off
    # — a parent todo for the canonical intent→compute path, or the subject
    # artifact (a draft/structure ref) for a derived-compute job. Declared at
    # the verb level so strict-schema MCP clients don't strip it — without it
    # the ad-hoc put(kind='job', parent_id=…) submit path is uncallable over
    # MCP (JobHandler.put requires it, but it never reached the schema).
    parent_id: int | str | None = None,
    # todo / gripe / quest / job priority (see precis-todo-tree-help): the
    # canonical ``refs.prio`` column (1..10, lower = hotter) that the
    # doable-view / dispatch ORDER BY and the job claim order sort on.
    # Declared at the verb level (the gr262482 pattern) so strict-schema
    # MCP clients don't strip it — the handlers accepted ``prio=`` all
    # along, but it never reached the schema nor the dispatch payload, so
    # priority was uncallable over MCP (operators fell back to raw
    # ``UPDATE refs SET prio=…``).
    prio: int | None = None,
    # todo create (see precis-todo-tree-help, gr660003): a parented
    # put defaults to stamping meta.llm_tier='opus' so a generated child
    # actually runs (dispatch only mints a plan_tick under an llm_tier-set
    # todo). manual=True suppresses that stamp for a hand-written
    # backlog/review item the operator never meant to auto-run — without it
    # the leaf is armed for billed opus compute the moment it lands. An
    # explicit meta.llm_tier / executor= still wins over the flag. Declared
    # at the verb level (the gr262482 pattern) so strict-schema MCP clients
    # don't strip it.
    manual: bool | None = None,
    # job retry (see precis-job-help): re-run a failed job —
    # put(kind='job', id=<failed>, mode='retry'[, model='sonnet']). model=
    # swaps the parent todo's meta.llm_tier so the re-minted tick runs on
    # a different tier (opus|sonnet|haiku).
    model: str | None = None,
    # placement='cloud'|'local' — the one-knob shorthand for the retry's
    # structured selection (meta.llm_select.placement); needed when the
    # parent's surviving placement pin is what failed the job (gr516589).
    placement: str | None = None,
    # job scheduling class (see precis-job-help): put(kind='job', …,
    # origin='background') queues batch work behind interactive/agent
    # jobs — ``meta.origin``, which the claim order ranks before prio.
    # 'human' stays authenticated-web-only; a job parent fixes the
    # child's class. Declared at the verb level (the gr262482 pattern)
    # so strict-schema MCP clients don't strip it.
    origin: str | None = None,
    # job setting (put(kind='job', mode='setting', key=…, value=…[, unset=True],
    # see precis-job-help): key= names the setting, unset=True clears it.
    # Declared at the verb level (the gr262482 pattern) so strict-schema
    # MCP clients don't strip them.
    key: str | None = None,
    unset: bool | None = None,
    # job wake (put(kind='job', id=N, mode='wake'[, force=True]), see
    # precis-job-help): force=True wakes a quota/pause park too. Declared
    # at the verb level (the gr262482 pattern) for the same reason.
    force: bool | None = None,
    # todo plan mint (put(kind='todo', mode='plan'), see precis-todo-help):
    # template= names the plan template, gripe_id=/section= are its
    # arguments, lane= the optional build-lane pin of the gripe-fix forms,
    # repo=/slices=/glue=/bump=
    # the repo-batch's, pr= the pr-intake's, summary=/vendor=/head= the hand-land's
    # (scripts/ship --factory-review; its title= arg is the finding
    # title= declared above — a todo's title is text='s first line).
    # Declared at the verb level (the gr262482 pattern) so strict-schema MCP
    # clients don't strip them; read only under mode='plan'.
    template: str | None = None,
    gripe_id: int | str | None = None,
    section: str | None = None,
    lane: str | None = None,
    repo: str | None = None,
    slices: str | list[Any] | None = None,
    glue: str | list[Any] | None = None,
    bump: str | None = None,
    pr: int | str | None = None,
    summary: str | None = None,
    vendor: str | None = None,
    head: str | None = None,
    # presentation (see precis-pres-help):
    pos: int | None = None,
    meta: dict[str, Any] | None = None,
    ref_meta: dict[str, Any] | None = None,
    subtype: str | None = None,
    chunk_kind: str | None = None,
    # draft (see precis-draft-help): create a draft (with project=) or add
    # a chunk (chunk_kind=, text=) placed by at={first|last|into|before|after}.
    at: dict[str, Any] | None = None,
    project: str | int | None = None,
    # gripe STATUS:parked wake condition (gr543711, precis-gripe-help):
    # until={type, value, note} or a shorthand ('gr<N>'/'td<N>' → ref_done,
    # 9–40-hex sha → sha_in_prod, ISO date → date, else free text), stored
    # as meta.until; pairs only with tags=['STATUS:parked']. Declared at
    # the verb level (the gr262482 pattern) so strict-schema MCP clients
    # don't strip it — args={'until': …} remains the documented channel.
    until: dict[str, Any] | str | None = None,
    # memory task-scratch pair (see precis-memory-help, gr605669):
    # put(kind='memory', text='…', scratch_for='td<N>') stamps SPACE:scratch
    # plus scratch-for:<owner>. Declared at the verb level (the gr262482
    # pattern) so strict-schema MCP clients don't strip it.
    scratch_for: str | None = None,
    # draft term batch (chunk_kind='term'): put(kind='draft', id=<slug>,
    # chunk_kind='term', terms=[{'text': '<definition>', 'meta': {'short':
    # '<ABBR>'}}, ...]) files many registry term leaves in one transaction
    # (≤50; a rejected entry rolls the whole call back and names its
    # position). Declared at the verb level (the gr262482 pattern) so
    # strict-schema MCP clients don't strip it.
    terms: list[dict[str, Any]] | None = None,
    # draft chunk batch: put(kind='draft', id=<slug>, chunks=[{'text': …,
    # 'chunk_kind': …, 'meta': {…}, 'at': {…}}, ...]) writes many chunks of
    # any kind in one transaction (≤50; a rejected entry rolls the call
    # back and names chunks[i]). Verb-level chunk_kind=/meta=/at= are
    # per-batch defaults. Declared at the verb level (gr262482 pattern).
    # Keep entries raw so the draft handler can report indexed shape errors.
    chunks: list[Any] | None = None,
    # draft data/table chunk (chunk_kind='table'): canonical data
    # in table={header,rows}; the markdown text is derived. caption= is the
    # legend; regen= records how the data was produced (provenance, inert).
    # table= also accepts a JSON string (same backslash-safe channel as
    # caption=) — the nested-dict form is subject to client-side backslash
    # doubling on some MCP clients (gr178512).
    table: str | dict[str, Any] | None = None,
    caption: str | None = None,
    regen: dict[str, Any] | None = None,
    # draft table, split-arg form of table={…} (spreadsheet-tables 2):
    # columns=[{'name': 'qty', 'type'?, 'unit'?}, {'name': 'cost',
    # 'formula': 'qty*price'}] carries the column schema (formula= is a
    # per-row expression over column names); rows= is the grid; footer=
    # {'cost': 'sum'|'mean'|'median'|'std'|'min'|'max'|'count'} declares
    # footer aggregates. A given arg overrides the same-named table= key.
    columns: list[dict[str, Any]] | None = None,
    rows: list[list[Any]] | None = None,
    footer: dict[str, Any] | None = None,
    # draft figure (chunk_kind='figure'): image=<base64> for an uploaded image,
    # or render=<python> + plots=[dc<id>] for a graph computed from
    # data chunks — caption= is the legend either way.
    render: str | None = None,
    plots: list[str] | None = None,
    # conversation (see precis-conv-help):
    author: str | None = None,
    msg_id: str | None = None,
    # cron (see precis-recurring-help):
    target: str | None = None,
    when: str | None = None,
    in_: str | None = None,
    recurring: str | None = None,
    catch_up: bool | None = None,
    # paper stub-mint (see precis-stubs-help / precis-paper-help): a
    # paper put requests a paper into the "papers we need" backlog —
    # put(kind='paper', doi='10…' | arxiv='2401.00001' | title='…').
    # Paper bodies stay import-only; put only ever mints a stub.
    doi: str | list[str] | None = None,
    arxiv: str | None = None,
    identifier: str | None = None,
    year: int | None = None,
    authors: list[str | dict[str, Any]] | str | None = None,
    reason: str | None = None,
    # paper stub-mint extras (see precis-paper-help): verify=False skips
    # the S2/registry not-found rejection for a known-real paper no index
    # carries yet; citation= resolves a 'Journal Vol, Page (Year)' string
    # via Crossref; context_ref_id= links the minted stub to where it came
    # up — a ref id or its universal handle ('pa123', 'me123'; a chunk
    # handle lands on its owning ref). Declared at the verb level (the
    # gr262482 pattern) — they sat in
    # _ARGS_ONLY as reachable-through-args handler kwargs while the
    # acquire error's own "pass verify=False" hint named them
    # (gr483930/gr484234).
    verify: bool | None = None,
    citation: str | None = None,
    context_ref_id: int | str | None = None,
    # paper whole-record cite (see precis-cite-paper-help, gr514384):
    # put(kind='paper', id=<slug-or-paN>, record_type='software'|'dataset')
    # declares a *chunkless* record a whole-cite target — its [pa<id>]
    # cite is legitimate (no passage exists to drill to) and exports emit
    # @software/@dataset. Refused on a paper carrying body chunks.
    record_type: str | None = None,
    # paper restore door (see precis-paper-ref-help, gr517423):
    # put(kind='paper', id=<pa>, args={'restore': <dump slice>}) takes
    # dry_run=True to preview the slice's writes under a savepoint —
    # same contract as edit's dry_run=. Declared at the verb level (the
    # gr262482 pattern): the handler declares it, so without this param
    # the kwarg died at the strictness gate on the way in.
    dry_run: bool | None = None,
    # message delivery stamp (asa_bot, precis-message-help):
    # put(kind='message', id=N, status='sent'|'failed'|'expired'[, error='…']).
    status: str | None = None,
    error: str | None = None,
    # quest logbook (see precis-quest-help): append a dated WORM entry —
    # put(kind='quest', id=N, text='…', args={'entry': 'hypothesis'[, 'by': 'agent', 'cost': …]}).
    # entry= is the type (note/observation/hypothesis/result/decision/dead-end/
    # milestone/reflection/cost — a milestone is a deed); cost= feeds the tote.
    entry: str | None = None,
    by: str | None = None,
    cost: float | None = None,
    # material (see precis-material-help): put(kind='material', id=<slug>,
    # title=…, meta={aliases, material_class}) upserts the entity;
    # put(kind='material', id=<slug>, property=<prop_id>, value=…, unit=…,
    # conditions={…}, maturity='lab', source='paper:<slug>', chunk='<slug>~5')
    # appends a sourced value — v1 is canonical-unit-only (unit= must equal
    # the property's canonical unit, or be omitted for a dimensionless one).
    property: str | None = None,
    value: Any = None,
    unit: str | None = None,
    conditions: dict[str, Any] | None = None,
    maturity: str | None = None,
    # material / component / rxn: method= how the value was obtained — one of
    # 'measured'|'datasheet'|'dft'|'estimated' (material),
    # 'measured'|'datasheet'|'estimated'|'standard' (component), or
    # 'measured'|'patent-extracted'|'literature-reported'|'predicted'|
    # 'estimated'|'computed' (rxn — wider because it ingests bulk-extracted
    # data, and a curated yield must stay distinguishable from a mined one).
    method: str | None = None,
    # rxn: the reaction SMILES ('reactants>>products' or
    # 'reactants>agents>products'). Canonicalised on write; both identity keys
    # are derived from it. Required when creating a SMILES reaction entity;
    # tabulated equation sets instead use meta={'energetics': {'q': ..., 'T': ...}}.
    rxn_smiles: str | None = None,
    # rxn: an RXNO id (CC BY 4.0 reaction ontology) naming the transformation
    # class. This is the axis precedent transfers on — an exact-reaction key
    # never hits for a molecule nobody has made.
    reaction_class: str | None = None,
    # rxn: licence of the SOURCE a value came from. Load-bearing for anything
    # published — an NC- or non-redistributable-licensed number must not leak
    # into a nanopub. NULL means unrecorded, i.e. treat as unpublishable.
    source_licence: str | None = None,
    source: str | None = None,
    chunk: str | None = None,
    # material / component (see precis-material-help / precis-component-help):
    # as_of= dates a value (e.g. cost_per_mass / unit_cost) — 'YYYY-MM-DD'.
    # Forwarded to both kinds' value insert.
    as_of: str | None = None,
    # material / component: value_type= overrides mint-time value-type
    # inference (quantity|ratio|categorical|boolean|text) — the only way to
    # mint a categorical property/spec (pass allowed_values= alongside).
    value_type: str | None = None,
    allowed_values: list[Any] | None = None,
    # material / component: value_low=/value_high= record an uncertainty
    # band on a numeric value; omit value= to default it to the band's mean.
    value_low: float | None = None,
    value_high: float | None = None,
    # component (see precis-component-help): put(kind='component', id=<slug>,
    # title=…, category=…, uom=…, meta={mpn, manufacturer, ...}) upserts the
    # entity (category= required on create, mints a proposed category if
    # unknown); put(kind='component', id=<slug>, spec=<spec_id>, value=…,
    # unit=…, ...) appends a sourced value (reuses property='s siblings
    # above, keyed 'spec' for the category-scoped registry); put(kind=
    # 'component', id=<slug>, made_of='material:<slug>') links the material
    # it's made of; put(kind='component', id=<parent slug>,
    # contains='component:<child slug>', qty=<int>=0, ref_designator=…)
    # writes an assembly-tree edge — qty=0 removes it, qty omitted on an
    # existing edge preserves its current quantity (the component assembly tree).
    spec: str | None = None,
    category: str | None = None,
    uom: str | None = None,
    made_of: str | None = None,
    contains: str | None = None,
    qty: int | None = None,
    ref_designator: str | None = None,
    # se (see precis-se-help): put(kind='se', id=<slug>, ops=[...]) replaces
    # the design with the op list, same as text={"ops": [...]}. Declared at
    # the verb level (the gr262482 pattern) so strict-schema MCP clients
    # don't strip it (gr458472).
    ops: list[dict[str, Any]] | None = None,
    # component series mint (see precis-component-help): put(kind=
    # 'component', series='iso-4762', size='M6x30') materializes one size
    # of a standards series — entity plus its dimension values — instead of
    # hand-entering each SKU. id= is optional there (a deterministic slug
    # is derived, so two agents minting the same part converge on one ref).
    # Declared at the verb level, not tunnelled: an undeclared kwarg is
    # silently dropped by the dispatcher, which would make the whole mint
    # path unreachable over MCP while handler tests kept passing.
    series: str | None = None,
    size: str | None = None,
    # checklist (see precis-checklist-help): put(kind='checklist',
    # id=<name>, items=[{'name':…, 'prevents':…, 'severity':
    # 'blocking'|'advisory', 'decidability':'tool'|'judgment', 'phase':…,
    # 'applies':…, 'body':…}]) creates a local checklist and its item set.
    # Declared at the verb level so strict-schema MCP clients don't strip
    # it — the whole checklist put path was otherwise unreachable over MCP.
    items: list[dict[str, Any]] | None = None,
    # machine (see precis-machine-help): put(kind='machine', id='<host>',
    # platform=…, role=…, gpu=…) upserts one ref's stable facts;
    # put(kind='machine', mode='sync', hosts=['<host>',…]) adds hosts the
    # heartbeat table doesn't know to the census refresh. Declared at the
    # verb level so strict-schema clients don't strip them.
    platform: str | None = None,
    role: str | None = None,
    gpu: str | None = None,
    hosts: list[str] | None = None,
    # profile (see precis-profile-help): put(kind='profile', name=…,
    # palette={role: '#RRGGBB'}, fonts=…, logos=[…], sponsor_line=…,
    # default=…, owner=<login>). owner= is checked by ProfileHandler: a
    # caller with a user identity may only name their own login.
    name: str | None = None,
    palette: dict[str, Any] | None = None,
    fonts: dict[str, Any] | None = None,
    logos: list[Any] | None = None,
    sponsor_line: str | None = None,
    owner: str | None = None,
    default: bool | None = None,
    # FastMCP-injected Context, same as get()/search() — binds the MCP
    # session for the dispatch so tool_calls ledger rows carry
    # session_id/client on the write path too (gr504485). Excluded from
    # the wire schema (``skip_names``), so clients never see it.
    ctx: Context | None = None,
) -> str:
    """Write or annotate. Creates new refs; for region rewrites use `edit`.

    Omit `id=` to mint a numeric ref. `mode=` and required fields vary by
    kind. Use `tags=` or `link=` to annotate on create.
    For gripe or todo, `id=` with `text=` appends a comment and can update
    tags in the same call; todo also takes `id=[...]` there — one answer
    comment lands on every ask in the list (gr735227). Gripe comments can
    also update links.
    `text={'$ref': '<handle>'}` reuses the body after a recent exact `get`.

    Finding `mode='directed_mint'` previews a claim against an evidence chunk.

    Full reference: get {"path": "skill/get", "id": "precis-put-help"}.
    """
    text = _coerce_text_body(text)
    err = _check_text_payload_size("put", text if isinstance(text, str) else None)
    if err is not None:
        return err
    if args:
        # Same guard get() applies: an args= key that shadows an explicit
        # kwarg is silently ignored by the dispatcher, so reject it loudly
        # rather than let the caller believe it took effect.
        reserved_err = _check_reserved_args(
            args, reserved=("kind", "id", "mode", "text", "tags", "link", "rel")
        )
        if reserved_err is not None:
            return reserved_err
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        return _dispatch(
            "put",
            {
                "kind": kind,
                "id": id,
                "text": text,
                "mode": mode,
                "stages": stages,
                "action": action,
                "wait_s": wait_s,
                # Rides the same channel as get()'s args=; dispatch pops it and
                # forwards it unflattened to handlers declaring `args: dict`.
                # None is falsy there, so the no-args case is a clean no-op.
                "__extras__": dict(args) if args else None,
                "tags": tags,
                "untags": untags,
                "link": link,
                "unlink": unlink,
                "rel": rel,
                # Kind-specific kwargs — the dispatcher strips None values
                # before calling the handler, and handlers carry **_kw
                # catch-alls so unrecognised keys are no-ops for kinds that
                # don't use them.
                "title": title,
                "body": body,
                "scope": scope,
                "cited_in": cited_in,
                "proposed": proposed,
                "demand": demand,
                "apply": apply,
                "supporters": supporters,
                "dedup": dedup,
                "wants": wants,
                "provenance": provenance,
                # False is the "not this mode" value and would be stripped by
                # _invoke_handler's None-filter anyway; pass it through only when
                # set so the handler's default stands.
                "hypothesis": hypothesis or None,
                "motivation": motivation,
                "testable_by": testable_by,
                "motivated_by": motivated_by,
                "llm_models": llm_models,
                "from_memory": from_memory,
                "source_handle": source_handle,
                "source_quote": source_quote,
                "char_offset": char_offset,
                "verifier_confidence": verifier_confidence,
                "verifier_caveats": verifier_caveats,
                "verified_at": verified_at,
                "engine": engine,
                "max_steps": max_steps,
                "max_routes": max_routes,
                "strategy": strategy,
                "refresh": refresh,
                "requested_by": requested_by,
                "constraints": constraints,
                "sequence": sequence,
                "seeds": seeds,
                "job_type": job_type,
                "executor": executor,
                "params": params,
                "idem_key": idem_key,
                "requires": requires,
                "parent_id": parent_id,
                "prio": prio,
                "manual": manual,
                "model": model,
                "placement": placement,
                "origin": origin,
                "key": key,
                "unset": unset,
                "force": force,
                "template": template,
                "gripe_id": gripe_id,
                "section": section,
                "lane": lane,
                "repo": repo,
                "slices": slices,
                "glue": glue,
                "bump": bump,
                "pr": pr,
                "summary": summary,
                "vendor": vendor,
                "head": head,
                "pos": pos,
                "meta": meta,
                "ref_meta": ref_meta,
                "subtype": subtype,
                "chunk_kind": chunk_kind,
                "at": at,
                "project": project,
                "until": until,
                "scratch_for": scratch_for,
                "terms": terms,
                "chunks": chunks,
                "table": table,
                "caption": caption,
                "regen": regen,
                "columns": columns,
                "rows": rows,
                "footer": footer,
                "render": render,
                "plots": plots,
                "author": author,
                "msg_id": msg_id,
                "target": target,
                "when": when,
                "in_": in_,
                "recurring": recurring,
                "catch_up": catch_up,
                "doi": doi,
                "arxiv": arxiv,
                "identifier": identifier,
                "year": year,
                "authors": authors,
                "reason": reason,
                "verify": verify,
                "citation": citation,
                "context_ref_id": context_ref_id,
                "record_type": record_type,
                "dry_run": dry_run,
                "status": status,
                "error": error,
                "entry": entry,
                "by": by,
                "cost": cost,
                "property": property,
                "value": value,
                "unit": unit,
                "conditions": conditions,
                "maturity": maturity,
                "method": method,
                "rxn_smiles": rxn_smiles,
                "reaction_class": reaction_class,
                "source_licence": source_licence,
                "source": source,
                "chunk": chunk,
                "as_of": as_of,
                "value_type": value_type,
                "allowed_values": allowed_values,
                "value_low": value_low,
                "value_high": value_high,
                "spec": spec,
                "category": category,
                "uom": uom,
                "made_of": made_of,
                "contains": contains,
                "qty": qty,
                "ref_designator": ref_designator,
                "series": series,
                "size": size,
                "items": items,
                "name": name,
                "palette": palette,
                "fonts": fonts,
                "logos": logos,
                "sponsor_line": sponsor_line,
                "owner": owner,
                "default": default,
                "ops": ops,
                # machine — the stable-fact upsert kwargs + sync's extra hosts.
                "platform": platform,
                "role": role,
                "gpu": gpu,
                "hosts": hosts,
            },
            ctx=ctx,
        )
    finally:
        serve_ledger.unbind(token)


def edit(
    # ``kind`` and ``id`` are functionally required; see ``search`` for
    # the Optional-required pattern (round-2 picky N-1).
    kind: str | None = None,
    # id=[...] batches the one edit across refs: kinds whose edit takes a
    # list natively keep their own transaction (the batch_ids numeric-ref
    # kinds — memory/todo/gripe/finding — and paper's args={'clear_stamp':
    # ...} cohort re-arm, gr514347); store-backed scalar-id kinds get the
    # dispatcher's per-id repeat in one transaction (gr514482 — quest/
    # taxon/fleet/profile/folder/measure/pres/checklist/structure/draft/
    # plan/make/datasheet/se/figure/mermaid); kinds that can't honour the
    # rollback (file-backed plaintext/markdown/tex/python) refuse the
    # list with a per-id next=.
    id: str | int | list[str | int] | None = None,
    mode: str | None = None,
    # str is the documented contract every handler parses against; dict/
    # list is ALSO accepted because some MCP client bridges auto-parse a
    # JSON-shaped string value before this schema ever sees it — see
    # ``_coerce_text_body`` (gr330034/gr261385).
    text: str | dict[str, Any] | list[Any] | None = None,
    # memory (see precis-memory-help): edit(mode='replace') rewrites the body
    # prose; pass title= to also update the short header (omit to keep it).
    # mode='find-replace' / 'insert' (find=, text=, ...) patch a span of it.
    title: str | None = None,
    # todo (see precis-todo-tree-help): edit(mode='replace', body='…') sets/rewrites
    # the optional details body; combine with text= to rewrite the title too
    # (text= alone keeps the body; body='' clears it — gr515178).
    body: str | None = None,
    # paper (see precis-paper-help): edit(kind='paper', doi=…) / edit(kind=
    # 'paper', arxiv=…) upgrades a title-only stub's identifier (replaces the
    # ref's alias via Store.set_ref_identifier) — the repair path for a stub
    # minted without one, instead of an agent minting a duplicate DOI stub.
    # doi='' / arxiv='' (empty string, not the omitted-field None default)
    # instead CLEARS this ref's own identifier (gr353804) — a wrong DOI
    # otherwise had no door to remove.
    # Declared at the verb level so strict-schema MCP clients don't strip
    # them — PaperHandler.edit already accepted both (gr262482/gr250273).
    doi: str | None = None,
    arxiv: str | None = None,
    # paper/cfp bibliographic repair: year= replaces refs.year; journal= /
    # entry_type= / abstract= merge into meta (PaperHandler.edit). A
    # mis-filed record (an SI stuck on another paper's year and journal)
    # otherwise had no agent door.
    year: int | None = None,
    journal: str | None = None,
    entry_type: str | None = None,
    abstract: str | None = None,
    # paper/cfp bibliographic locators (gr515469): the same meta-merge
    # fields — volume= / issue= / pages= / url= write meta.volume /
    # meta.number / meta.pages / meta.url, the keys the bib exporters
    # read. Declared at the verb level so strict-schema MCP clients
    # don't strip them.
    volume: str | None = None,
    issue: str | None = None,
    pages: str | None = None,
    url: str | None = None,
    # paper/cfp chapter fields (gr725252): booktitle= / editors= /
    # publisher= write meta.container_title / meta.editors /
    # meta.publisher — the book a chapter sits in, the keys the .bib
    # and Word exporters read. Declared at the verb level so strict-
    # schema MCP clients don't strip them.
    booktitle: str | None = None,
    editors: list[str | dict[str, Any]] | str | None = None,
    publisher: str | None = None,
    # paper/cfp: supplement_of=<parent slug | paN> declares this record a
    # supplement (SI) of that parent; made alone, no other edit fields.
    supplement_of: str | None = None,
    # memory (see precis-memory-help): hook= is the one-line index text
    # (refs.meta.hook), the flat spelling of meta={'hook': …}. Declared at
    # the verb level so strict-schema MCP clients don't strip it.
    hook: str | None = None,
    find: str | None = None,
    before: str | None = None,
    after: str | None = None,
    where: str | None = None,
    match: str | None = None,
    nth: int | None = None,
    allow_rename: bool | None = None,
    dry_run: bool | None = None,
    # finding-specific: pick the cite_key / ref_id that resolves an
    # established / multi_candidate finding. Declared at the verb level
    # so strict-schema MCP clients don't strip it (see precis-finding-help).
    pick_candidate: str | int | None = None,
    # finding-specific (hypothesis only, gr263258): sharpen a live
    # hypothesis's falsification terms — testable_by= the discriminating
    # experiment, motivation= the inferential leap. Declared at the verb
    # level (the pick_candidate/wants pattern) so strict-schema MCP
    # clients don't strip them; put()'s motivation=/testable_by= (mint)
    # already exist above — these are the same names, edit's sharpen door.
    testable_by: str | None = None,
    motivation: str | None = None,
    # finding-specific (claim hub, gr493058): refine='now' runs the
    # hub_refine pass over this one hub synchronously (dry_run= previews).
    refine: str | None = None,
    # draft (see precis-draft-help): reorder/reparent a chunk by intent,
    # move={before|after|into:'¶handle'} / {first|last:true}. No text.
    move: dict[str, Any] | None = None,
    # draft optimistic edit: the content_sha the caller saw when it read
    # the chunk (shown as ``sha:…`` in get(id='¶handle')). The edit fails
    # if the chunk changed since, so concurrent editors don't clobber.
    base_sha: str | None = None,
    # draft abbreviations: mark token(s) as NOT an abbreviation (chem
    # formula, model name, …) to silence the undefined-abbrev write hint;
    # is_abbrev= is the inverse — un-silences them.
    not_abbrev: list[str] | None = None,
    is_abbrev: list[str] | None = None,
    # Draft regex substitute (see precis-draft-reference-help "Regex find and substitute"):
    # sub={'find':…,'replace':…,'flags':…} (or a 's/find/replace/'
    # string) rewrites every match across the id= scope (a draft slug or a
    # dc<id> section/chunk). Previews by default; apply=True commits.
    # Declared at the verb level (like move= above) so strict-schema MCP
    # clients don't strip it — it was previously absent from this schema
    # entirely (gr192827 item 5), so no client could ever send it.
    sub: dict[str, Any] | str | None = None,
    # draft byline (see precis-draft-help "Document metadata — rename &
    # byline"): authors=[{'name':…,'affiliation':…,'ror':…}, 'Bare Name', …]
    # sets the document-level byline (id= is the draft slug, not a chunk
    # handle). Replaces the whole list; also accepted on kind='paper'/'pres'
    # to repair bibliographic metadata.
    authors: list[dict[str, Any]] | str | None = None,
    # draft auto-author toggle (see precis-draft-help "Edit, review &
    # retire a chunk"): authoring='on'|'off' lets the cites/structure
    # review lenses edit the draft inline instead of only filing a
    # change-request todo. id= is the draft slug (or any handle in it).
    authoring: bool | str | None = None,
    # draft heading word budget (see precis-proposal-help): word_target=
    # {'min':…,'max':…} sets a section's word-count target; {} clears it.
    word_target: dict[str, Any] | None = None,
    # draft figure provenance (see precis-draft-help "Figures & images"):
    # origin='original'|'own_graph'|'third_party' + permission={…} (the
    # publisher paper-trail, required when origin='third_party') edit a
    # figure chunk's clearance metadata — caption/image bytes stay put.
    origin: str | None = None,
    permission: dict[str, Any] | None = None,
    # draft narration routing (see precis-audio-help): voice=/lang= set
    # which Kokoro voice + language phonemizer speaks this chunk on export.
    voice: str | None = None,
    lang: str | None = None,
    # draft document language (see precis-draft-help "Document metadata"):
    # language='en-GB' sets the draft-level tag the Word export writes into
    # w:lang / dc:language; '' clears it (gr725247).
    language: str | None = None,
    # draft data/table chunk (chunk_kind='table'): replace the
    # canonical data (table={header,rows}) / legend (caption=) / provenance
    # (regen=); the markdown text re-derives. Field-level edits (the shipped
    # draft-table-editing proposal, git history) instead of resending the
    # whole grid: find=/text= (or sub=) find-replace across cells, or
    # cell='<row-id>.<col-id>' + text= sets one field (stable ids minted
    # on the table's columns/rows, shown by get — not A1) — keeps
    # backslash-safe LaTeX cell content on the string text= channel.
    # Plain text= (no find=/cell=) is still rejected — a table's markdown
    # is derived, never hand-edited.
    # table= also accepts a JSON string (same backslash-safe channel as
    # caption=) — the nested-dict form is subject to client-side backslash
    # doubling on some MCP clients (gr178512).
    table: str | dict[str, Any] | None = None,
    caption: str | None = None,
    regen: dict[str, Any] | None = None,
    # cell is str|dict (gr592840): the '<row-id>.<col-id>' string takes
    # its new value from text=; the dict spelling carries it —
    # cell={'row': '<row-id>', 'col': '<col-id|name>', 'value': <scalar>}
    # — so the whole cell write is one argument. A legacy positional-int
    # dict still reaches the handler and is refused there with the
    # id-form next=.
    cell: str | dict[str, Any] | None = None,
    # draft table footer aggregates (spreadsheet-tables 2):
    # footer={'cost': 'sum'|'mean'|'median'|'std'|'min'|'max'|'count'}
    # sets/replaces the aggregate spec ({} clears); recomputed on every
    # write into meta.table.footer_values. Table chunks only.
    footer: dict[str, Any] | None = None,
    # draft review ledger (paper-writing pipeline rung 3, see
    # precis-draft-help): review='human'|'cites'|'flow'|… records that
    # checker's approval of this chunk at its current content_sha;
    # verdict= is free text (default 'approved').
    review: str | None = None,
    verdict: str | None = None,
    # dedup=False skips the near-duplicate and nearest-sibling checks a
    # taxon edit re-runs on a changed definition/aliases, as on put.
    dedup: bool | None = None,
    # draft scaffold (paper-writing pipeline rung 4, see precis-draft-help):
    # scaffold='paper'|'patent'|'report'|'review'|'manufacturing'|'book'|
    # 'summary' lays down that genre's standard section skeleton on this
    # draft. Draft-level — id is the slug (or any handle in the draft).
    scaffold: str | None = None,
    # diagram kinds (mermaid/figure, see precis-mermaid-help):
    # vocab= rewrites the shared vocabulary doc, notes= the implementation
    # notes doc; viewbox='x y w h' sets the canvas bounds (figure only —
    # mermaid auto-layouts). Each is mutually exclusive with text= on one
    # edit call. Declared at the verb level (like pick_candidate above) so
    # strict-schema MCP clients don't strip them.
    vocab: str | None = None,
    notes: str | None = None,
    viewbox: Any = None,
    # ``apply`` commits an otherwise-preview op: the draft regex substitute
    # (sub=) previews by default and writes only when apply=True.
    apply: bool | None = None,
    # structure/nm typed graph ops (see precis-structure-help): edit(kind=
    # 'structure'|'nm', ops=[{...}, ...]) applies the kind's op vocabulary.
    # memory (see precis-memory-help): ops=[{'find':…,'text':…}, ...]
    # applies several anchored body ops in order in one transaction —
    # one bad op refuses the whole call.
    # Declared at the verb level (the gr262482 pattern) so strict-schema MCP
    # clients don't strip it — previously reachable only via the lenient
    # ``__extras__`` channel (ratchet entries ("structure","edit","ops")/
    # ("structure","edit","args"), retired by this wiring).
    ops: list[dict[str, Any]] | None = None,
    # Mirrors ``put``'s ``args=`` — kind-specific op payloads on edit,
    # including pres's {"reextract": True} stored-PDF refresh.
    args: dict[str, Any] | None = None,
    # metadata patch (see precis-pres-help / precis-draft-help): meta=
    # merges keys into the ref's meta dict, on the kinds whose edit()
    # handler declares it — today pres (BibTeX attribution: venue/date/
    # authors/...) and draft (a registry ``term`` leaf's attribute bag).
    # Routed through the same args=-validation gate ``_invoke_handler``
    # already uses for put()/get()'s args= (not the ``args=`` param
    # above, which is edit's own separate op-payload tunnel) — a kind
    # whose handler doesn't declare meta= (e.g. todo, whose meta is set
    # via tag()'s allowlisted promotion instead) gets a loud BadInput
    # naming 'meta' rather than a silent **_kw swallow (gr301897).
    meta: dict[str, Any] | None = None,
    # checklist (see precis-checklist-help): edit(kind='checklist',
    # id=<name>, op=…, ...) covers add_item/retire_item/verdict/add_note/
    # remove_note/assign/unassign. target= is the checklist:target ref this
    # op concerns (verdict/note/assign/unassign); item= names the checklist
    # item (add_item/retire_item/verdict). phase=/severity=/decidability=/
    # prevents=/applies= are add_item's item-definition fields (body= is
    # shared with the file-kind region-rewrite grammar above). verdict=
    # (shared with the review-verdict field above) + evidence=/
    # fingerprint=/checked_by= record an item's check result; inputs=
    # ({input-name: revision}) records what the verdict consumed, and
    # consumed= scopes op='forget' to verdicts that read that input. name=/
    # note_kind=/re=/about= (origin= shared above) mint an add_note; name=
    # alone selects remove_note.
    op: str | None = None,
    item: str | None = None,
    target: str | int | None = None,
    phase: str | None = None,
    severity: str | None = None,
    decidability: str | None = None,
    prevents: str | None = None,
    applies: str | None = None,
    evidence: dict[str, Any] | None = None,
    fingerprint: str | None = None,
    checked_by: str | None = None,
    inputs: dict[str, Any] | None = None,
    consumed: str | None = None,
    name: str | None = None,
    note_kind: str | None = None,
    re: str | None = None,
    about: Any = None,
    # profile (see precis-profile-help): palette/fonts merge per key, the
    # rest replace. owner= is checked by ProfileHandler — a caller with a
    # user identity may only name their own login. name= is shared above.
    palette: dict[str, Any] | None = None,
    fonts: dict[str, Any] | None = None,
    logos: list[Any] | None = None,
    sponsor_line: str | None = None,
    owner: str | None = None,
    default: bool | None = None,
    # every kind (local-mesh-upkeep §2b): why this edit was made. Recorded
    # on the ref's or link's revisions row; dispatch consumes it, so no
    # handler declares it. Omitted → "edit(kind='<kind>')".
    reason: str | None = None,
    # FastMCP-injected Context — binds the MCP session for the dispatch
    # (ledger attribution on the write path, gr504485). Invisible to
    # clients (``skip_names``).
    ctx: Context | None = None,
) -> str:
    """Edit a ref's content.

    File modes (**Required**): `find-replace` (default): `find=` + `text=`
    (`text=''` deletes the span); `insert`: `find=`, `text=`,
    `where='before'|'after'`; `append` / `replace`: `text=`.
    `replace` with `id='slug~selector'` rewrites a chunk.

    todo: `mode='replace', body=...` updates details; `text=` updates title.
    quest needs explicit `mode='replace'`. memory: `ops=`, or `mode='audit'` (no `text=`).
    Draft `replace-content` rewrites a block; `insert` edits around an anchor.
    To add an adjacent paragraph, use draft `put` with `args={'at': {'before': 'dc<id>'}}`.

    Anchors: `before=`, `after=`, `match=`, `nth=`. `base_sha=` guards
    against stale edits. `dry_run=True` previews; `reason=` records why.
    `text={'$ref': '<handle>'}` uses the body from a recent exact `get`.

    Full reference: get {"path": "skill/get", "id": "precis-edit-help"}.
    """
    text = _coerce_text_body(text)
    err = _check_text_payload_size("edit", text if isinstance(text, str) else None)
    if err is not None:
        return err
    core_edit = core_kind_for(kind, id) is not None
    payload: dict[str, Any] = {
        "kind": kind,
        "id": id,
        "mode": mode if core_edit or mode is not None else "find-replace",
        "text": text,
        "title": title,
        "body": body,
        "doi": doi,
        "arxiv": arxiv,
        "year": year,
        "journal": journal,
        "entry_type": entry_type,
        "abstract": abstract,
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "url": url,
        "booktitle": booktitle,
        "editors": editors,
        "publisher": publisher,
        "supplement_of": supplement_of,
        "hook": hook,
        "find": find,
        "before": before,
        "after": after,
        "where": where,
        "match": match,
        "nth": nth,
        "allow_rename": allow_rename,
        "dry_run": dry_run,
        "pick_candidate": pick_candidate,
        "testable_by": testable_by,
        "motivation": motivation,
        "refine": refine,
        "move": move,
        "base_sha": base_sha,
        "not_abbrev": not_abbrev,
        "is_abbrev": is_abbrev,
        "sub": sub,
        "authors": authors,
        "authoring": authoring,
        "word_target": word_target,
        "origin": origin,
        "permission": permission,
        "voice": voice,
        "lang": lang,
        "language": language,
        "table": table,
        "caption": caption,
        "regen": regen,
        "cell": cell,
        "footer": footer,
        "review": review,
        "verdict": verdict if core_edit or verdict is not None else "approved",
        "dedup": dedup,
        "scaffold": scaffold,
        "vocab": vocab,
        "notes": notes,
        "viewbox": viewbox,
        "apply": apply,
        "ops": ops,
        "op": op,
        "item": item,
        "target": target,
        "phase": phase,
        "severity": severity,
        "decidability": decidability,
        "prevents": prevents,
        "applies": applies,
        "evidence": evidence,
        "fingerprint": fingerprint,
        "checked_by": checked_by,
        "inputs": inputs,
        "consumed": consumed,
        "name": name,
        "note_kind": note_kind,
        "re": re,
        "about": about,
        "palette": palette,
        "fonts": fonts,
        "logos": logos,
        "sponsor_line": sponsor_line,
        "owner": owner,
        "default": default,
        "reason": reason,
    }
    # ``args=`` and ``meta=`` ride the ``__extras__`` channel (the same
    # accepted-kwargs gate ``_invoke_handler`` already runs for get()/put()'s
    # args=) rather than flat payload keys — a flat key would just vanish into
    # a non-accepting handler's ``**_kw`` catch-all, the exact silent swallow
    # gr301897 closed for ``meta``. Handlers that declare an explicit
    # ``args`` parameter (structure/pcb op payloads) still receive the dict
    # unflattened; every other handler gets the keys flattened and
    # whitelist-checked, which is what makes ``args={...}`` the one door for
    # kind-specific edit fields (mcp-verb-schema-diet).
    extras: dict[str, Any] = dict(args) if args else {}
    if meta is not None:
        extras["meta"] = meta
    if extras:
        payload["__extras__"] = extras
    # See ``get`` for the ``str | CallToolResult`` return contract.
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        if kind is None and core_kinds():
            return _dispatch(
                "edit",
                payload,
                ctx=ctx,
                wrapper_defaults=frozenset(
                    key
                    for key, value in (("mode", mode), ("verdict", verdict))
                    if value is None
                ),
            )
        return _dispatch("edit", payload, ctx=ctx)
    finally:
        serve_ledger.unbind(token)


def delete(
    # See ``search`` for the Optional-required pattern (round-2 picky N-1).
    kind: str | None = None,
    id: str | int | None = None,
    # draft (see precis-draft-help): retiring a heading with children needs
    # mode='cascade' (delete contents) or 'promote' (lift them to the parent).
    mode: str | None = None,
    # python line-range ids (…~L<a>-<b>): the sha= of the read's ``range:``
    # line; the delete lands on the lines that hash to it or refuses.
    base_sha: str | None = None,
    # numeric-ref kinds: why it goes — a 'deleted' ref_events row so a
    # later get()'s Gone names the survivor ('merged into meNNN').
    reason: str | None = None,
    # memory/finding: preview memory prose mentions, name any-kind successor,
    # or explicitly leave successor-less mentions for the gardener. anki takes
    # superseded_by too — a same-kind 'ak<N>' successor for a duplicate fold.
    dry_run: bool | None = None,
    superseded_by: str | None = None,
    force: bool | None = None,
    # gripe/todo: args={'comment': K} hides comment K (add 'restore': True to
    # undo); see precis-delete-help.
    args: dict[str, Any] | None = None,
    # FastMCP-injected Context — binds the MCP session for the dispatch
    # (ledger attribution on the write path, gr504485).
    ctx: Context | None = None,
) -> str:
    """Delete a ref or addressed region.

    Numeric refs soft-delete and remain recoverable.

    File kinds with selector in `id=` (markdown, plaintext, tex,
    python): delete the addressed chunk/symbol/line range.
    For markdown/plaintext/tex, no selector plus
    `args={'confirm': 'delete-file-<slug>'}` removes the file and retires
    its ref. Use `dry_run=True` to preview and `reason=` to audit ref retirement.
    Use `create {"path": "<kind>/edit", "mode": "find-replace", "find": "…",
    "text": ""}` to delete a matched span. To empty a markdown/plaintext/tex
    file, pass its complete `/raw` source, including any final newline, as
    `find=` and omit the selector. `base_sha=` (python line
    ranges, the `range:` line's `sha=`) pins the delete to the read's
    content; it refuses if the lines changed.

    Cache-backed kinds refuse deletion. Paper accepts only `args={'comment': K}`.

    Full reference: get {"path": "skill/get", "id": "precis-delete-help"}.
    """
    payload: dict[str, Any] = {
        "kind": kind,
        "id": id,
        "mode": mode,
        "base_sha": base_sha,
        "reason": reason,
        "dry_run": dry_run,
        "superseded_by": superseded_by,
        "force": force,
    }
    if args:
        reserved_err = _check_reserved_args(args, reserved=("kind", "id", "mode"))
        if reserved_err is not None:
            return reserved_err
        payload["__extras__"] = dict(args)
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        return _dispatch("delete", payload, ctx=ctx)
    finally:
        serve_ledger.unbind(token)


def tag(
    # See ``search`` for the Optional-required pattern (round-2 picky N-1).
    kind: str | None = None,
    # A list is the batch form (e.g. paper/gripe/alert/todo): the same edit on every
    # id in one transaction.
    id: str | int | list[str | int] | None = None,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    # todo (see precis-todo-tree-help): meta= merges keys into the todo's
    # ``refs.meta`` — a closed, handler-enforced allowlist
    # (``rotation_root``/``worker_mintable``/``schedule``/``llm_tier``;
    # ``guards.check_meta_keys_promotable``), not a general meta bag.
    # Declared at the verb level (the gr262482 pattern) so strict-schema MCP
    # clients don't strip it — TodoHandler.tag already implements the
    # promotion; only this door was missing (gr301897). Other kinds' tag()
    # don't declare meta and swallow it via **_kw (a no-op, not an error).
    meta: dict[str, Any] | None = None,
    # todo / gripe / quest / job (see precis-todo-tree-help): the canonical
    # ``refs.prio`` column (1..10, lower = hotter). Same declared-at-the-
    # verb-level story as meta= above — the handlers took ``prio=`` all
    # along but it never reached the MCP schema or the dispatch payload.
    prio: int | None = None,
    # paper and numeric-ref kinds: why the tag change — recorded as an
    # ``agent/retagged`` ref_events row per affected ref (view='log'),
    # so a mass fold/cleanup says why. Same handler-declared door as
    # delete()'s reason= (gr503546); kinds whose tag doesn't declare it
    # refuse reason= loudly.
    reason: str | None = None,
    # FastMCP-injected Context — binds the MCP session for the dispatch
    # (ledger attribution on the write path, gr504485).
    ctx: Context | None = None,
) -> str:
    """Add and/or remove tags on an existing ref (atomic).

    An added closed UPPERCASE tag replaces the value for its prefix.
    Flags toggle. Open tags are free-form. A disallowed axis raises
    `[error:BadInput] axis not allowed on kind 'K'`.

    Per-kind closed-prefix gating (summary):
    {kind_allowed_axes}
    finding: unrestricted. python/calc/math: tag unsupported.
    Prefix ownership still applies to axes listed here.

    `meta=` (todo only) promotes allowlisted keys such as `llm_tier`.
    `prio=` (todo/gripe/quest/job) sets priority (1..10, lower=hotter).

    get {"path": "skill/get", "id": "precis-tag-help"} for recipes or
    search {"t": "skill", "q": "add remove tags refs"} for discovery.
    `precis-tags` has the full axis matrix.
    """
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        return _dispatch(
            "tag",
            {
                "kind": kind,
                "id": id,
                "add": add,
                "remove": remove,
                "meta": meta,
                "prio": prio,
                "reason": reason,
            },
            ctx=ctx,
        )
    finally:
        serve_ledger.unbind(token)


def _tag_axis_summary() -> str:
    """Group matching sets and abbreviate paper's categorizer axes to fit tools/list."""
    groups: dict[str, list[str]] = {}
    for kind, axes in sorted(_KIND_ALLOWED_AXES.items()):
        if not axes:
            continue
        categorizer_axes = (
            axes.intersection(_CATEGORIZER_AXES) if kind == "paper" else set()
        )
        labels = sorted(axes - categorizer_axes)
        if categorizer_axes:
            labels.append("categorizer axes")
        groups.setdefault("+".join(labels), []).append(kind)
    return "\n".join(f"{'/'.join(kinds)}: {axes}." for axes, kinds in groups.items())


# Normalize the template before expanding it on both Python 3.12 and 3.13.
tag.__doc__ = (inspect.getdoc(tag) or "").replace(
    "{kind_allowed_axes}",
    _tag_axis_summary(),
)


def link(
    # See ``search`` for the Optional-required pattern (round-2 picky N-1).
    kind: str | None = None,
    # A list is the fan-in batch form (numeric-ref kinds with batch_ids —
    # memory/gripe/todo/alert): every id linked to the one target=/rel=
    # in a single transaction.
    id: str | int | list | None = None,
    target: str | None = None,
    mode: str | None = None,
    rel: str | None = None,
    # diagram kinds (mermaid/figure, see precis-mermaid-help):
    # element=<node/element id> binds it to the chunk it depicts (target=
    # the chunk handle). Declared at the verb level so strict-schema MCP
    # clients don't strip it.
    element: str | None = None,
    meta: dict[str, Any] | None = None,
    # memory/finding/paper/taxon/todo/gripe (gr626896, gr657045,
    # gr662070): the edge's
    # why — the kwarg spelling of meta={'reason': …}; reason='.' marks
    # reviewed-obvious. Declared at the verb level so the refusal that
    # suggests it (_check_reason_contribution's next=) names a call that
    # works. Kinds whose link() doesn't declare it refuse it like meta=.
    reason: str | None = None,
    # Structure provenance note, or a reason= alias on finding and todo.
    # Declared at the verb level like reason= so
    # strict-schema clients keep it; kinds without a note-taking
    # link() refuse it like meta=.
    note: str | None = None,
    # Content kinds use these native names; legacy kinds validate them normally.
    relation: str | None = None,
    remove: bool | None = None,
    # FastMCP-injected Context — binds the MCP session for the dispatch
    # (ledger attribution on the write path, gr504485).
    ctx: Context | None = None,
) -> str:
    """Add or remove a typed link between two refs.

    `target=` accepts a universal handle (`pa5`, `td158`) or
    `kind:identifier[~selector]`. For file-backed targets, only the
    `python` and `md` indexes require slug addressing with a kind
    prefix. Stored `markdown`, `plaintext`, and `tex` refs accept
    `md<N>`, `pl<N>`, and `tx<N>` handles, respectively.
    `mode='add'` (default) creates;
    `mode='remove'` with `rel=` removes one (target, rel) pair,
    without `rel=` removes every link to the target. `rel=` defaults
    to `related-to` on add.
    `note=` aliases `reason=` on finding and todo links. Structure
    links use `note=` for provenance. Use `reason=` for the edge's why
    on memory, paper, taxon, and gripe links.

    Full reference: get {"path": "skill/get", "id": "precis-link-help"}, or
    search {"t": "skill", "q": "typed links between refs"} for a topical lookup.
    `precis-relations` lists the rels agents write by hand (cites, blocks, ...).
    """
    session = _ctx_session(ctx)
    token = serve_ledger.bind(session, _ctx_raw_args(ctx))
    try:
        return _dispatch(
            "link",
            {
                "kind": kind,
                "id": id,
                "target": target,
                "mode": mode
                if core_kind_for(kind, id) is not None or mode is not None
                else "add",
                "rel": rel,
                "element": element,
                "meta": meta,
                "reason": reason,
                "note": note,
                "relation": relation,
                "remove": remove,
            },
            ctx=ctx,
            **(
                {"wrapper_defaults": frozenset({"mode"})}
                if kind is None and mode is None and core_kinds()
                else {}
            ),
        )
    finally:
        serve_ledger.unbind(token)


# ---------------------------------------------------------------------------
# CLI per-arg help strings.
#
# The MCP-facing tool descriptions (verb docstrings above) carry only a
# tight summary + wire-level constraints + a pointer to the per-verb help
# skill (see docs/backlog/mcp-cold-start-token-budget.md). The CLI surface
# still benefits from explicit per-arg ``--help`` strings, so we keep
# them here adjacent to the functions rather than scraping the trimmed
# docstrings. The CLI argparse adapter in :mod:`precis.tools.cli_adapter`
# reads these via :data:`TOOL_REGISTRY[<verb>]['cli_help']`.
# ---------------------------------------------------------------------------

_GET_HELP: dict[str, str] = {
    "kind": "Which kind to read from (e.g. 'paper', 'memory', 'calc').",
    "id": "Identifier — slug for slug kinds, int for numeric kinds.",
    "view": "Display variant (kind-specific; e.g. 'abstract', 'bibtex').",
    "q": "Free-text query (compute-style kinds in lieu of id).",
    "args": "Typed extras as a dict (callgraph, runtrace, ...). "
    "Reserved keys (kind/id/view/q) rejected.",
}

_SEARCH_HELP: dict[str, str] = {
    "q": "Free-text query (lexical + semantic, hybrid-fused). Result rows: "
    "handle, summary, remaining_words (body words past the summary: a "
    "dive signal, not a quota), link counts, tags; legend in "
    "precis-search-help.",
    "mode": "Ranking: 'hybrid' (default) | 'lexical' (exact keyword/"
    "phrase/identifier, embedder-independent) | 'semantic' | 'verbatim' "
    "(chunks whose KeyBERT keywords contain ALL query words; GIN, exact — "
    "plus the whole query as one text substring when the scan is bounded: "
    "one ref, or the memory corpus).",
    "kind": "Restrict to a kind (or comma-list, '*', omit for fan-out).",
    "scope": "Restrict to one ref's blocks (slug or numeric id).",
    "page_size": "Max results returned. Positive int ≤ 100 (default 10).",
    "page": "Removed — search returns a bounded top-N set, not pages. "
    "page=2 refuses; refine q= or raise page_size= instead.",
    "status": "Status filter for kinds that carry STATUS: tags "
    "(e.g. 'open', 'triaged'); see the kind's skill for values.",
    "tags": "Per-kind tag filters (closed-vocab axes + open tags).",
    "reach": "Patent/EDGAR only: 'both' (default) | 'local' | 'remote'.",
    "exclude": "Ref slugs to drop from results (hand-skip; raise "
    "page_size= or refine q= to reach more hits).",
    "uncited": "Drop every source a draft (handle/slug/id) already cites, "
    "directly or via a cited claim hub's supporters.",
    "batch": "Memory only: 1–8 labelled independent searches — a JSON "
    "list like "
    '\'[{"key": "jane", "q": "Jane"}, {"key": "bill", "q": "Bill"}]\'.',
}

_PUT_HELP: dict[str, str] = {
    "kind": "Which kind to write to.",
    "mode": "File kinds (markdown/plaintext/tex/python): 'create' (only). "
    "Paid-cache kinds (websearch/perplexity-reasoning/perplexity-research): "
    "'import' registers a free web-UI answer. paper 'fetch-si'; structure "
    "rerun/neb/md/analyze/trust; machine sync. Numeric-ref kinds "
    "mostly omit mode=. Exceptions: gripe create/comment (confirm id= selection); "
    "job retry/retarget/setting/wake/extend/garden-reject; memory process; "
    "measure recheck; fleet report; todo plan requires args={'template': '<name>', ...} "
    "without title/text/tags/link. Template catalog: precis-todo-help. "
    "For a spec-linked todo with custom text/link, omit mode.",
    "id": "Target ref. Omit to create on numeric-ref kinds.",
    "text": "Content for create.",
    "tags": "Tags to add.",
    "untags": "Tags to remove.",
    "link": "Add a link 'kind:identifier[~selector]'.",
    "unlink": "Remove a link. Same canonical form as link=.",
    "rel": "Relation slug for link/unlink. Defaults to 'related-to'.",
}

_EDIT_HELP: dict[str, str] = {
    "kind": "Which kind to edit.",
    "id": "Existing ref id, optionally with selector for region edits.",
    "mode": "File kinds (markdown/plaintext/tex/python): 'find-replace' "
    "(default) | 'append' | 'insert' | 'replace'. todo: "
    "replace/find-replace/insert/delete/gate; quest: replace (explicit)/pause/resume; "
    "memory: replace/find-replace/insert/append/delete/audit — or "
    "ops=[{find,text,...}] for several anchored ops in one call; "
    "finding: replace/find-replace; fleet/learning: replace. "
    "Draft: replace-content or insert (requires find=, text= and where=); "
    "paper/structure ignore mode=.",
    "text": "Replacement / inserted content. Required for every mode "
    "except 'reorder' and memory 'audit' (no text=). Pass text='' "
    "on find-replace to delete the matched span.",
    "find": "Literal anchor string. Required for find-replace and insert.",
    "before": "Literal bytes immediately preceding find=.",
    "after": "Literal bytes immediately following find=.",
    "where": "'before' or 'after'. Required for insert.",
    "match": "'unique' (default) | 'first' | 'all' | 'nth'.",
    "nth": "1-based index when match='nth'.",
    "allow_rename": "Opt in to qualname-drop gate override (Python).",
    "dry_run": "Preview without writing (True | 'diff' | 'full').",
    "meta": "Metadata patch (pres/draft only); other kinds reject it loudly.",
}

_DELETE_HELP: dict[str, str] = {
    "kind": "Which kind to delete from.",
    "id": "Ref id (or 'slug~SELECTOR' for region deletes on file kinds).",
}

_TAG_HELP: dict[str, str] = {
    "kind": "Kind owning the ref.",
    "id": "Ref id.",
    "add": "Tags to add.",
    "remove": "Tags to remove.",
    "meta": "todo only: allowlisted meta keys to promote (e.g. llm_tier).",
}

_LINK_HELP: dict[str, str] = {
    "kind": "Kind owning the source ref.",
    "id": "Source id(s).",
    "target": "Canonical link target 'kind:id[~selector]'.",
    "mode": "'add' (default) | 'remove'.",
    "rel": "Relation slug. Defaults to 'related-to' on add.",
    "reason": "Edge why (meta.reason). '.' = reviewed-obvious. "
    "memory/finding/paper/taxon/todo/gripe only. "
    "note= is an alias on finding and todo.",
    "note": "Edge reason on finding and todo, or provenance note on structure.",
}

CLI_HELP: dict[str, dict[str, str]] = {
    "get": _GET_HELP,
    "search": _SEARCH_HELP,
    "put": _PUT_HELP,
    "edit": _EDIT_HELP,
    "delete": _DELETE_HELP,
    "tag": _TAG_HELP,
    "link": _LINK_HELP,
}
