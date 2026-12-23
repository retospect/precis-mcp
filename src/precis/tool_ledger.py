"""Tool-call ledger — one row per ``runtime.dispatch()`` call.

Records verb / kind / input-key-set / outcome / latency to postgres
(``tool_calls``, migration 0133), written from the single chokepoint every
verb call passes through regardless of caller —
:meth:`precis.runtime.dispatch.DispatchMixin.dispatch_with_status` — so it
covers the MCP server, the CLI, and in-process agent ticks alike (unlike
``precis.tools.core._log_tool_call``'s plain-text server log, which only
sees the MCP/CLI surface).

**Bounded content only.** ``input_keys`` carries the top-level input
kwarg *names* the caller passed — never their values, and never a nested
body. Those names come from each verb wrapper's fixed Python signature
(``kind=``, ``id=``, ``q=``, ...), not from agent-supplied strings, so
there is no channel for a value to masquerade as a key name. The one
partial exception — the ``args={...}`` extras passthrough some handlers
accept (e.g. ``random.get``'s ``len=``/``alphabet=``) — is itself a single
top-level key (``"__extras__"``) in the captured set; its *nested* keys
(themselves declared param names, validated against the handler's
signature before the call) are deliberately not flattened in, keeping the
"top-level kwargs only" contract exact.

Migration 0209 relaxes "no payload content" *boundedly* (Reto ruling
2026-10-14: the ledger must include ``arg_sample``): the sampled arg
values are masked + truncated scalars, payload keys appear as lengths,
credential-shaped keys are ``<redacted>``, and ``error_head`` is one
masked first line — so a session-mining pass can see *why* a call
failed and *what shape* was sent without the ledger ever holding a raw
payload.

Migration 0210 adds caller attribution (gr484070): ``client`` records
the MCP client's self-declared ``clientInfo`` (``name/version``, plus a
``_meta`` model id when sent) — verbatim, ``NULL`` when there is no
bound session or no declaration.

``result_count`` — 0133's reserved column — is populated from
:attr:`precis.response.Response.result_count`, which collection-rendering
code paths set (search/list/count views, batch gets, links/log views on
the numeric-ref family, ``utils.search_merge.merge_and_render``);
``None`` where the response doesn't enumerate a result set. ``result_ids``
(0304) carries the recall audit's other half — WHICH ref ids the body
enumerated (:attr:`precis.response.Response.result_ids`, capped at
:data:`RESULT_IDS_MAX` at write): "what handles did that memory search
surface" answers off the row itself, no body re-parsing. Correlation:
``session_id``/``seq`` bind MCP-session calls; ``agentlog_id``/``source``
cover the in-process agent loop via ``LlmRequest.env_overlay`` →
:func:`precis.utils.llm.router._overlay_tick_context` (the spawned-claude
path's env back-doors have no subprocess on that transport). ``source`` is
the PRODUCING JOB (``LlmRequest.source``: ``dream``, ``plan_tick``, …) from
``PRECIS_CURRENT_SOURCE``, never the model tier; a containerized
``claude -p`` gets both vars via ``agent_container.RUN_CONTEXT_ENV_KEYS``.

``result_bytes`` (the UTF-8 byte count of the response text) is also on the
plain-text ``mcp_call`` log line as ``response_bytes``, next to
``response_tokens_est`` (``response_bytes // 4``) — counts only, never
content (memory-ablation-bench slice 1). Migration 0297 lifts that token
estimate into ``result_tokens_est`` on this table itself (gr604903): the
log line only covers MCP-surface calls, but the ledger row is written for
every dispatch (MCP, CLI, in-process bench alike), so cumulative
tokens-to-first-gold is one window function over ``(session_id, seq)`` —
the queryable per-call token log the memory-ablation bench's primary
metric reads.

Migration 0325 records *whether the error ack helped* (gr613469):
``error_head`` keeps only the ack's first line, so ``next:`` uptake was
never measurable from the ledger (the td605104 baseline had to mine job
transcripts to learn 129/130 acks carried only the generic
``get(kind='skill', …)`` doc pointer). On an error row the dispatcher
runs :func:`next_call_summary` over the rendered body and stores the
first *concrete* next — a ``  next:`` line that IS a call
(``get``/``search``/``put``/``edit``/``delete``/``tag``/``link(``) and
not the doc pointer — as ``error_next_concrete`` plus the suggested
call's ``error_next_verb``/``error_next_kind``, the join keys for "did
the agent take the hint" (:func:`precis.workers.call_errors.
hint_followthrough` reports the share).

Operational, **not corpus** — never embedded (peer to
:mod:`precis.route_log` / :mod:`precis.agentlog` / alerts).

**Dark by construction.** The writer is best-effort over the caller's
:class:`~precis.store.Store` (whatever the runtime already has bound —
this module carries no process-global store of its own); any write
failure is swallowed so a ledger problem can never break the tool call it
is measuring, and reported as one throttled WARNING so it is not silent.

**On a copied database** (gr8887526) ``tool_calls`` stays in ``public``:
it is operational, not content, and is not one of the frozen tables. No
reader here joins a content table, ``agentlog_id`` has no foreign key, and
``result_ids`` are core record ids because the copy kept the old ids
(``tests/test_tool_ledger_core.py``).

**Mining example** — "which verb/kind/arg-shape confuses agents", the
motivating query, replacing a forensic transcript-mining pass::

    SELECT verb, kind, error_type, count(*) AS n
    FROM tool_calls
    WHERE ts > now() - interval '7 days'
      AND outcome = 'error'
    GROUP BY verb, kind, error_type
    ORDER BY n DESC;

Per-profile usage / error rate (keeps ``PRECIS_MCP_PROFILE`` honest)::

    SELECT profile, verb,
           count(*) AS calls,
           count(*) FILTER (WHERE outcome = 'error') AS errors
    FROM tool_calls
    WHERE ts > now() - interval '7 days'
    GROUP BY profile, verb
    ORDER BY calls DESC;

A ``/whatneedsdoing`` step-6 confusion-mining pass should query this table
directly instead of regex-scraping ``plan_tick`` transcripts wherever the
window is covered (this table only has rows from the moment migration
0133 shipped forward — older windows still need the transcript path).
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from precis import worktree_server
from precis.errors import ResultBudgetExceeded
from precis.mcpd.calls import extract

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg import Connection

    from precis.store import Store

log = logging.getLogger(__name__)

# Known cost, accepted by design: the write is a SYNCHRONOUS single INSERT
# on the dispatch path (one pooled round-trip per verb call, even for verbs
# that otherwise touch no DB). Fail-open, never load-bearing — but if this
# ever shows up in latency profiles, the levers are sampling or a queued
# writer, not dropping the ledger.

#: Retention floor for the GC valve (days). ``tool_calls`` gets a row per
#: verb call — much higher write volume than ``llm_call_log`` — so this
#: defaults tighter than that table's 90-day window. Env-overridable.
RETENTION_DAYS_ENV = "PRECIS_TOOL_CALLS_RETENTION_DAYS"
DEFAULT_RETENTION_DAYS = 30

#: Rows pruned per sweep — bounded so the first drain of a long-unpruned
#: table stays a short DELETE, mirroring ``sweeper._gc_worker_logs``'s
#: batch pattern (this table has the same shape: one insert-only row per
#: high-frequency event).
_GC_BATCH = 50_000

#: Fleet-wide advisory-lock key for :func:`gc` (ascii ``"toolgc"``). Every
#: host runs a sweeper pass; without single-flight, concurrent hosts would
#: pile up overlapping batched DELETEs on the same table — the exact
#: failure mode ``route_log.gc`` and ``sweeper._gc_worker_logs`` were both
#: fixed for. Xact-scoped: released at commit/rollback.
_GC_LOCK = 0x746F6F6C6763


#: ``error_type`` marker on an ``ok`` row whose body the result budget cut
#: to a head + outline (``_result_budget.fit_result_body``). Not an error:
#: every error-mining query filters ``outcome = 'error'``.
BUDGET_FITTED = "ResultBudgetFitted"

#: Cap on ``result_ids`` per row (0304) — a bounded audit trail like
#: ``arg_sample``; ``result_count`` still names the full set size, so a
#: truncated list is visible as ``len(result_ids) < result_count``.
RESULT_IDS_MAX = 256


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    """One dispatch call to log. The dispatcher fills this from what it
    already computed for the response — no extra lookups on the hot path."""

    verb: str
    #: Raw caller-supplied ``kind=`` (pre-resolution) — ``None`` when the
    #: caller omitted it (itself a useful confusion signal: "missing
    #: kind=" calls are exactly the friction this ledger exists to find).
    kind: str | None
    #: Top-level input kwarg NAMES only — never values. Sorted by the
    #: caller for a stable, dedupable JSON representation.
    input_keys: list[str]
    #: ``'ok'`` | ``'error'``.
    outcome: str
    error_type: str | None = None
    #: Items the response enumerated (:attr:`Response.result_count`) —
    #: 0133's "reserved" column, populated since the handlers carry it.
    result_count: int | None = None
    #: Ref ids the response enumerated (:attr:`Response.result_ids`) —
    #: 0304's recall-audit column; truncated to :data:`RESULT_IDS_MAX`
    #: at write, NULL when the response enumerates nothing.
    result_ids: list[int] | None = None
    latency_ms: int | None = None
    agentlog_id: int | None = None
    source: str | None = None
    profile: str | None = None
    #: Opaque per-MCP-session key (0209) — ``None`` for CLI / inproc /
    #: direct-dispatch calls (those correlate by ``agentlog_id``).
    session_id: str | None = None
    #: Per-``session_id`` call ordinal; ``None`` when ``session_id`` is.
    seq: int | None = None
    #: Byte length of the rendered response body (0209).
    result_bytes: int | None = None
    #: Response-token estimate — ``result_bytes // 4`` (0297, gr604903),
    #: the same estimator as the ``mcp_call`` log line's
    #: ``response_tokens_est``. Written for every dispatch, not just
    #: MCP-surface ones, so tokens-to-first-gold is computable from this
    #: table alone.
    result_tokens_est: int | None = None
    #: First line of the rendered error body — masked, bounded (0209).
    error_head: str | None = None
    #: Bounded JSON of scalar argument values — masked, truncated,
    #: credential-shaped keys dropped (0209).
    arg_sample: str | None = None
    #: The MCP client's own declaration — ``clientInfo`` ``name/version``
    #: from the initialize handshake, plus `` (model:<id>)`` when the
    #: client sent a model id in the initialize ``_meta`` (0210,
    #: gr484070). ``None`` for CLI / inproc / direct-dispatch calls and
    #: for clients that send no clientInfo. Stored verbatim, never
    #: inferred — "which client keeps tripping on this call" is the
    #: mining question this answers.
    client: str | None = None
    #: Whether the rendered error ack carried a concrete corrected call —
    #: the first ``next:`` line that IS a runnable call rather than the
    #: doc pointer (0325, gr613469; :func:`next_call_summary`). ``False``
    #: on error rows without one; ``None`` on ok rows (no ack to measure).
    error_next_concrete: bool | None = None
    #: The suggested call's verb/kind — the join keys for "did the agent
    #: take the hint". ``None`` unless ``error_next_concrete``.
    error_next_verb: str | None = None
    error_next_kind: str | None = None


#: Seconds between two WARNINGs about refused ledger writes (gr8887526).
#: The write runs once per verb call, so a dead ledger would otherwise
#: warn on every call.
WRITE_WARN_INTERVAL_S = 300.0

#: When the last write-failure WARNING went out (``time.monotonic``), and
#: how many failures the window has kept quiet since.
_WRITE_WARN: dict[str, Any] = {"at": None, "quiet": 0}
_WRITE_WARN_LOCK = threading.Lock()


def _warn_write_failed(exc: Exception) -> None:
    """One WARNING per :data:`WRITE_WARN_INTERVAL_S`; the next one counts
    the failures in between. The traceback stays at DEBUG."""
    now = time.monotonic()
    with _WRITE_WARN_LOCK:
        at = _WRITE_WARN["at"]
        if at is not None and now - at < WRITE_WARN_INTERVAL_S:
            _WRITE_WARN["quiet"] += 1
            return
        quiet = int(_WRITE_WARN["quiet"])
        _WRITE_WARN["at"] = now
        _WRITE_WARN["quiet"] = 0
    log.warning(
        "tool_ledger: tool-call row not written (%s: %s)%s",
        type(exc).__name__,
        error_head(str(exc)) or "",
        f"; {quiet} more since the last warning" if quiet else "",
    )


def record_call(store: Store | None, rec: ToolCallRecord) -> None:
    """Write one ledger row — best-effort, never raises.

    No-op when ``store`` is ``None`` (stateless runtime, DB-free tests).
    Any write failure (missing table on a pre-0133 DB, a refused grant,
    connection hiccup) is caught — the ledger is diagnostic, never
    load-bearing for the call it is measuring — and logged as one
    throttled WARNING (traceback at DEBUG), so a dead ledger is seen.
    """
    if store is None:
        return
    try:
        _write(store, rec)
    except Exception as exc:
        log.debug("tool_ledger: record_call failed", exc_info=True)
        try:
            _warn_write_failed(exc)
        except Exception:
            # The report must not break the call either; keep its own
            # failure visible at the ledger's DEBUG level.
            log.debug("tool_ledger: write-failure warning failed", exc_info=True)


def _write(store: Store, rec: ToolCallRecord) -> None:
    with store.pool.connection() as conn:
        seq = rec.seq
        if rec.session_id is not None and "-st:" in rec.session_id:
            # Stateless groups survive processes. Allocate their persisted
            # ordinal in the same transaction as the row, serializing all
            # writers of this group (including overlapping server processes).
            conn.execute("SET LOCAL lock_timeout = '250ms'")
            conn.execute("SET LOCAL statement_timeout = '250ms'")
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (rec.session_id,),
            )
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM tool_calls WHERE session_id = %s",
                (rec.session_id,),
            ).fetchone()
            assert row is not None
            seq = int(row[0])
        conn.execute(
            """
            INSERT INTO tool_calls (
                agentlog_id, source, profile, verb, kind, input_keys,
                outcome, error_type, result_count, latency_ms,
                session_id, seq, result_bytes, result_tokens_est,
                error_head, arg_sample, client, result_ids,
                error_next_concrete, error_next_verb, error_next_kind
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s, %s, %s::bigint[],
                      %s, %s, %s)
            """,
            (
                rec.agentlog_id,
                rec.source,
                rec.profile,
                rec.verb,
                rec.kind,
                json.dumps(sorted(rec.input_keys)),
                rec.outcome,
                rec.error_type,
                rec.result_count,
                rec.latency_ms,
                rec.session_id,
                seq,
                rec.result_bytes,
                rec.result_tokens_est,
                rec.error_head,
                rec.arg_sample,
                rec.client,
                (
                    [int(i) for i in rec.result_ids[:RESULT_IDS_MAX]]
                    if rec.result_ids
                    else None
                ),
                rec.error_next_concrete,
                rec.error_next_verb,
                rec.error_next_kind,
            ),
        )
        conn.commit()


# ── session_id / seq (migration 0209) ─────────────────────────────────────
#
# ``session_id`` is minted once per bound MCP-session object — the same
# object ``serve_ledger`` already keys its per-call binding on, so the two
# can't disagree about which session a call belongs to. A WeakKeyDictionary
# means the entry dies with the session; ``id(session)`` is deliberately
# NOT the fallback because CPython reuses ids after GC (two sessions, one
# id = corrupted adjacency). ``seq`` is the per-session call ordinal —
# gaps are fine (a failed ledger write skips a number; ordering is all
# mining needs).

_SESSION_IDS: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
_SEQ_COUNTERS: dict[str, int] = {}
_SESSION_LOCK = threading.Lock()

#: ``PRECIS_MCP_STATELESS_HTTP`` (gr660588): the opt-in streamable-http
#: mode where the SDK mints a fresh ServerSession per request — or binds
#: none — so keying the ledger on the session object would give every
#: call its own ``session_id`` (seq always 1). Read live, mirroring
#: ``runtime.scope``'s env-signal rule (tests flip it mid-process); the
#: serving side applies the same flag to ``FastMCP.settings`` in
#: ``server._run_network_transport``.
_STATELESS_ENV = "PRECIS_MCP_STATELESS_HTTP"
_STATELESS_ON = ("1", "true", "yes", "on")


def _stateless_http() -> bool:
    return os.environ.get(_STATELESS_ENV, "").strip().lower() in _STATELESS_ON


def _bound_owner_key() -> str | None:
    """The authenticated owner's durable key, when one is stamped."""
    try:
        from precis import principal

        return principal.current_owner_key()
    except Exception:
        return None


def _stateless_session_id(session: object | None) -> str | None:
    """The ledger group under ``stateless_http``: owner + UTC hour.

    ``st:<owner>@<hour>`` keys on the durable credential identity — the
    same key the durable ``read_receipts`` rows use — so the ledger
    still correlates one principal's calls across requests, restarts and
    the fresh-per-request session objects the SDK hands out. The hour
    bucket keeps a long-running server's group from growing unboundedly
    while staying wider than one request. An ownerless, sessionless call
    (CLI / in-process) stays ``None`` — nothing here is more durable
    than the process that made it.
    """
    owner = _bound_owner_key()
    if owner is None and session is None:
        return None
    head = f"{worktree_server.session_prefix()}{_slice_prefix()}{socket.gethostname()}"
    return f"{head}-st:{owner or 'anon'}@{int(time.time() // 3600)}"


def _slice_prefix() -> str:
    """``"slice-td<id>-"`` inside a slice-token-attributed call, else ""."""
    try:
        from precis import slice_tokens

        sid = slice_tokens.current_slice_id()
    except Exception:
        return ""
    return f"slice-{sid}-" if sid else ""


def _session_id() -> str | None:
    """The currently-bound session's ledger id, minted on first use —
    ``None`` outside a session (CLI, inproc ticks, tests). Under
    ``PRECIS_MCP_STATELESS_HTTP`` the durable owner + hour groups the
    call instead — a per-request session object groups nothing."""
    try:
        from precis import serve_ledger

        session = serve_ledger.current_session()
    except Exception:
        return None
    if _stateless_http():
        return _stateless_session_id(session)
    if session is None:
        return None
    with _SESSION_LOCK:
        try:
            sid = _SESSION_IDS.get(session)
        except TypeError:
            sid = None
        if sid is None:
            # ``wt-<tree>-`` leads on a per-worktree server so its rows
            # sort apart from the shared server's (precis.worktree_server);
            # ``slice-td<id>-`` leads inside a slice-token call (gr543694).
            head = (
                f"{worktree_server.session_prefix()}{_slice_prefix()}"
                f"{socket.gethostname()}"
            )
            sid = f"{head}-{os.getpid()}-{uuid4().hex[:10]}"
            try:
                _SESSION_IDS[session] = sid
            except TypeError:
                # Unweakrefable session object — fall back to identity,
                # namespaced by pid so a recycled id can't alias a dead
                # session of another process.
                sid = f"{head}-{os.getpid()}-{id(session):x}"
        return sid


def current_session_key() -> tuple[str | None, int | None]:
    """PEEK at the ``(session_id, seq)`` the NEXT ledger row for this
    session will take — reads without consuming. Code that must name
    the in-flight call's ledger row (e.g. ``precis_se``'s op-trace
    frames) uses this; the ledger's own write consumes the same value
    via :func:`_mint_session_key`, so both agree on the seq.
    ``(None, None)`` outside a session. Stateless groups return ``(sid, None)``:
    their ordinal is only known at write time, allocated under a database
    lock in :func:`_write`. Exposing a process counter would falsely correlate
    trace frames with unrelated persisted calls after a restart."""
    sid = _session_id()
    if sid is None:
        return None, None
    if _stateless_http():
        return sid, None
    with _SESSION_LOCK:
        return sid, _SEQ_COUNTERS.get(sid, 0) + 1


def _mint_session_key() -> tuple[str | None, int | None]:
    """CONSUME the next ``(session_id, seq)`` — the tool ledger's one
    writer; everything else peeks via :func:`current_session_key`."""
    sid = _session_id()
    if sid is None:
        return None, None
    if _stateless_http():
        return sid, None
    with _SESSION_LOCK:
        n = _SEQ_COUNTERS.get(sid, 0) + 1
        _SEQ_COUNTERS[sid] = n
        return sid, n


# ── client attribution (migration 0210, gr484070) ────────────────────────
#
# The client's self-declared identity, read off the bound MCP session's
# initialize params. ``session.client_params`` is fixed for the life of
# the session, so this is a plain attribute read — no caching needed.

#: ``_meta`` keys a client may use to declare the model it runs
#: (``InitializeRequestParams.Meta`` is ``extra="allow"`` — anything
#: here is client-supplied, recorded verbatim).
_CLIENT_MODEL_KEYS = ("model", "model_id", "modelId", "llm")
#: Bound on the rendered label — clientInfo is agent-supplied text.
_CLIENT_CHARS = 200


def current_client() -> str | None:
    """``name/version`` (+ `` (model:<id>)``) for the currently-bound MCP
    session's clientInfo, or ``None`` outside a session / when the client
    declared none."""
    try:
        from precis import serve_ledger

        session = serve_ledger.current_session()
    except Exception:
        return None
    if session is None:
        return None
    try:
        # ServerSession.client_params — InitializeRequestParams | None.
        # ``session`` is typed ``object`` (the binding is transport-
        # agnostic), so the attribute is reached by getattr, not annotation.
        params = getattr(session, "client_params", None)
    except Exception:
        return None
    if params is None:
        return None
    info = getattr(params, "clientInfo", None)
    name = getattr(info, "name", None)
    if not name:
        return None
    version = getattr(info, "version", None)
    label = f"{name}/{version}" if version else str(name)
    model = _client_model(getattr(params, "meta", None))
    if model:
        label = f"{label} (model:{model})"
    return label[:_CLIENT_CHARS]


def current_client_model() -> str | None:
    """Model declared by the bound client, independent of its clientInfo label."""
    try:
        from precis import serve_ledger

        session = serve_ledger.current_session()
        params = getattr(session, "client_params", None)
        meta = getattr(params, "meta", None)
        for key in _CLIENT_MODEL_KEYS:
            value = getattr(meta, key, None)
            if isinstance(value, str) and value:
                return value
    except Exception:
        return None
    return None


def _client_model(meta: Any) -> str | None:
    """The model id the client declared in initialize ``_meta``, if any."""
    if meta is None:
        return None
    for key in _CLIENT_MODEL_KEYS:
        v = getattr(meta, key, None)
        if isinstance(v, str) and v:
            return " ".join(v.split())[:80]
    return None


# ── arg_sample / error_head / result_bytes (migration 0209) ──────────────

#: Per string value in the sample — enough to see a q= shape, never a body.
_SAMPLE_STR_CHARS = 80
#: Whole-arg_sample JSON budget — a call's arg shape, not its payload.
_SAMPLE_TOTAL_CHARS = 2000
#: Max scalar entries inside one list / dict in the sample.
_SAMPLE_ITEMS = 5
#: Keys whose values are agent-authored free text — recorded as
#: ``"<N chars>"`` so the sample still names the arg without carrying
#: its body. ``title=`` is payload the same way ``text=`` is (the
#: no-leak ledger test treats it as such).
_SAMPLE_PAYLOAD_KEYS = frozenset(
    {
        "text",
        "body",
        "content",
        "prompt",
        "command",
        "title",
        "detail",
        "message",
        "note",
        "reason",
    }
)
#: Keys that name credentials by shape — replaced with ``<redacted>``
#: before the value is even looked at (mask_secrets on the value is the
#: second line of defence, not the first).
_SECRETISH_KEY_RE = re.compile(
    r"(?i)(secret|token|password|passwd|api[_-]?key|authorization|credential)"
)


def _sample_value(v: Any, depth: int) -> Any:
    """One JSON-safe, bounded, masked rendering of an argument value."""
    from precis.utils.secret_scan import mask_secrets

    if v is None or isinstance(v, bool | int | float):
        return v
    if isinstance(v, str):
        s = " ".join(v.split())  # single-line, TSV-safe
        s = mask_secrets(s, warn=False)
        if not s:
            # Explicitly-sent empty strings get the same marker payload
            # keys produce (gr503460 forensics): without it, "" and an
            # omitted key are indistinguishable in the ledger.
            return "<0 chars>"
        return s[:_SAMPLE_STR_CHARS] + ("…" if len(s) > _SAMPLE_STR_CHARS else "")
    if isinstance(v, (list, tuple)):
        if depth >= 2 or not v:
            return f"<{len(v)} items>" if v else []
        return [_sample_value(e, depth + 1) for e in v[:_SAMPLE_ITEMS]] + (
            ["…"] if len(v) > _SAMPLE_ITEMS else []
        )
    if isinstance(v, dict):
        # Dict args other than the extras passthrough are payload-shaped
        # (meta=, options=) — their key NAMES are the shape signal, not
        # their values.
        return f"<dict, {len(v)} keys>"
    return f"<{type(v).__name__}>"


def arg_sample(args: dict[str, Any]) -> str | None:
    """Bounded JSON of a call's argument values — the "what shape did the
    agent actually send" payload the ledger lacked (0209).

    Scalars pass through masked + truncated; ``text=``/``body=`` payloads
    are summarized by length; credential-shaped keys are ``<redacted>``
    outright. Keys are added in sorted order until the ~2KB budget runs
    out so the JSON is always parseable — never truncated mid-value.
    Returns ``None`` when ``args`` is empty.
    """
    if not args:
        return None
    out: dict[str, Any] = {}
    used = 2  # the braces
    for k in sorted(str(k) for k in args):
        v = args.get(k)
        if v is None:
            continue  # wrapper defaults aren't caller input (input_keys rule)
        if _SECRETISH_KEY_RE.search(k):
            sv: Any = "<redacted>"
        elif k in _SAMPLE_PAYLOAD_KEYS:
            sv = f"<{len(v)} chars>" if isinstance(v, str) else f"<{type(v).__name__}>"
        elif k == "meta" and isinstance(v, dict):
            # meta key names are the shape (meta.job_type is a group_by
            # target); meta VALUES are payload — never sampled.
            keys = sorted(str(x) for x in v)[:8]
            sv = "<dict: " + ",".join(keys) + ("…" if len(v) > 8 else "") + ">"
        elif k in ("__extras__", "args") and isinstance(v, dict):
            # The extras passthrough holds declared scalar params
            # (random.get's len=/alphabet=) — sample one level down,
            # secretish keys redacted there too.
            sv = {}
            for i, (ek, ev) in enumerate(v.items()):
                if i >= _SAMPLE_ITEMS:
                    sv["…"] = f"{len(v) - _SAMPLE_ITEMS} more keys"
                    break
                ek_s = str(ek)
                sv[ek_s] = (
                    "<redacted>"
                    if _SECRETISH_KEY_RE.search(ek_s)
                    else _sample_value(ev, 1)
                )
        else:
            sv = _sample_value(v, 0)
        piece = len(json.dumps(k)) + len(json.dumps(sv, ensure_ascii=False)) + 2
        if used + piece > _SAMPLE_TOTAL_CHARS:
            break
        out[k] = sv
        used += piece
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def error_head(body: str) -> str | None:
    """First line of a rendered error body — whitespace-collapsed,
    masked, bounded. The failure-family signature for mining."""
    from precis.utils.secret_scan import mask_secrets

    line = " ".join(body.split("\n", 1)[0].split())
    if not line:
        return None
    return mask_secrets(line, warn=False)[:200]


# ── error_next_* (migration 0325, gr613469) ─────────────────────────────
#
# ``error_head`` keeps only the ack's first line, so ``next:`` uptake was
# never measurable from the ledger. :func:`next_call_summary` is the
# read-back: it parses the rendered body's ``  next:`` lines for the
# first line that IS a runnable call — the same ``verb(`` shape
# :func:`precis.errors.render_corrected_call` emits — and reports it so
# the dispatcher can store it on the error row.

#: A ``next:`` line that starts a call — one of the seven surface verbs.
_NEXT_CALL_RE = re.compile(r"^(get|search|put|edit|delete|tag|link)\(")
#: The doc pointer — "open the skill" is documentation, not a corrected
#: call (the td605104 baseline's 129/130).
_NEXT_SKILL_POINTER_RE = re.compile(r"^get\(\s*kind='skill'")
#: ``kind='…'`` inside the suggested call text.
_NEXT_KIND_RE = re.compile(r"\bkind='([^']+)'")


def _new_form_next(call: str) -> tuple[bool, str | None, str | None] | None:
    """``next_call_summary``'s answer for a ``<tool> {json}`` line, or
    ``None`` when ``call`` does not start with a new-form call. The ledger
    keeps the legacy verb and kind (contract v1), so the call is read back
    through :func:`precis.mcpd.wire.to_legacy`."""
    from precis.mcpd.wire import Refusal, to_legacy  # wire imports the tools

    found = extract(call)
    if not found or found[0][0][0] != 0:
        return None
    _, tool, path, params = found[0]
    legacy = to_legacy(tool, params if path is None else {"path": path, **params})
    if isinstance(legacy, Refusal):
        return False, None, None
    verb, payload = legacy
    kind = payload.get("kind")
    if verb == "get" and kind == "skill":
        return False, None, None
    return True, verb, kind if isinstance(kind, str) and kind else None


def next_call_summary(body: str) -> tuple[bool, str | None, str | None]:
    """``(concrete, verb, kind)`` of the first corrected call an error
    body's ``next:`` lines name — 0325's "did the ack offer a runnable
    fix" measure.

    A ``  next:`` line is concrete when it *is* a call — the new
    ``<tool> {"path": "<kind>/<verb>", ...}`` form or the legacy ``verb(``
    with one of the seven surface verbs — and is not the generic doc
    pointer (a ``skill`` get): a skill get points at documentation, not
    at the corrected retry. ``verb`` and ``kind`` are the legacy words
    either way. Prose hints ("to comment: put(…)", "if a skill showed
    this call …") never match — only a line whose first character starts
    the call counts. The first concrete line wins: the raise site's own
    corrected call leads, the dispatcher-appended pointers sort after it.
    """
    for line in body.splitlines():
        if not line.startswith("  next: "):
            continue
        call = line.removeprefix("  next: ").strip()
        summary = _new_form_next(call)
        if summary is not None:
            if summary[0]:
                return summary
            continue
        m = _NEXT_CALL_RE.match(call)
        if m is None or _NEXT_SKILL_POINTER_RE.match(call):
            continue
        kind = _NEXT_KIND_RE.search(call)
        return True, m.group(1), kind.group(1) if kind else None
    return False, None, None


def gc(store: Store, *, retention_days: int = DEFAULT_RETENTION_DAYS) -> int:
    """Delete ``tool_calls`` rows past the retention window, one bounded
    batch per pass. Returns rows deleted (0 when another host holds the
    single-flight lock, or nothing was aged).

    Mirrors ``sweeper._gc_worker_logs``: single-flight advisory lock +
    ``LIMIT``-bounded batch, because this table shares its shape (insert-
    only, one row per high-frequency event, fleet-wide sweeper callers).
    """
    with store.pool.connection() as conn:
        got = conn.execute(
            "SELECT pg_try_advisory_xact_lock(%s)", (_GC_LOCK,)
        ).fetchone()
        if not got or not got[0]:
            return 0  # another host is already pruning — don't pile on
        cur = conn.execute(
            "DELETE FROM tool_calls WHERE call_id IN ("
            "  SELECT call_id FROM tool_calls"
            "  WHERE ts < now() - (%s || ' days')::interval"
            "  LIMIT %s"
            ")",
            (retention_days, _GC_BATCH),
        )
        deleted = cur.rowcount or 0
        conn.commit()
    return deleted


# ── agent-facing reads (gr520238 ask 3) ────────────────────────────────
#
# Until these the ledger was write-only: "which views did that run call"
# needed a prod-psql regex over job transcripts. The agentlog surface
# exposes three shapes — ``get(kind='agentlog', id=N, view='calls')`` reads
# one run's own calls, ``get(kind='agentlog', id='/calls?…')`` is the
# cross-run mining view (GROUP BY + the newest matching rows), and
# ``get(kind='agentlog', id='/sessions?…')`` is the per-session roll-up
# (:func:`sessions_rollup`, block-navigation slice 2). arg_sample
# / error_head are already masked + bounded at write time, so rendering
# them here carries no payload.

#: Default / cap rows a calls read returns — same posture as job /logs.
CALLS_DEFAULT_LIMIT = 100
CALLS_MAX_LIMIT = 200
#: Default look-back window for the mining view (hours); the cap matches
#: the ledger's retention so a wider ask can't seq-scan dead history.
CALLS_DEFAULT_SINCE_HOURS = 168
CALLS_MAX_SINCE_HOURS = DEFAULT_RETENTION_DAYS * 24

_CALL_COLS = (
    "call_id, ts, agentlog_id, source, profile, verb, kind, input_keys, "
    "outcome, error_type, result_count, latency_ms, session_id, seq, "
    "result_bytes, result_tokens_est, error_head, arg_sample, client, "
    "result_ids, error_next_concrete, error_next_verb, error_next_kind"
)


def record_calls(
    conn: Connection, subjects: dict[int, str]
) -> list[tuple[int, datetime, str, str]]:
    """Newest 100 record/call pairs among the last 10,000 calls by call_id.

    The caller authorizes every subject in this read snapshot. Match only
    the exact kind and numeric ID or handle, or a successful returned ID.
    A direct match takes precedence when the same call also returned it.
    """
    from precis.utils.callform import LEGACY_VERBS
    from precis.utils.secret_scan import mask_secrets

    prefixes = {"todo": "td", "gripe": "gr"}
    wanted = {i: k for i, k in subjects.items() if k in prefixes}
    if not wanted:
        return []
    rows = conn.execute(
        """
        WITH recent AS MATERIALIZED (
            SELECT call_id, ts, client, source, kind, verb, outcome,
                   arg_sample->>'id' AS target, result_ids
              FROM tool_calls ORDER BY call_id DESC LIMIT 10000
        ), matches AS (
            SELECT id, call_id, ts, client, source, kind, verb, outcome,
                   target IN (id::text, handle) AS direct,
                   outcome = 'ok' AND id = ANY(result_ids) AS returned
              FROM recent
              JOIN unnest(%s::bigint[], %s::text[], %s::text[])
                   AS subject(id, kind, handle) USING (kind)
             WHERE verb = ANY(%s::text[]) AND outcome IN ('ok', 'error')
        )
        SELECT id, ts, client, source, kind, verb, outcome, direct
          FROM matches WHERE direct OR returned
         ORDER BY ts DESC, call_id DESC, id LIMIT 100
        """,
        (
            list(wanted),
            list(wanted.values()),
            [f"{prefixes[k]}{i}" for i, k in wanted.items()],
            list(LEGACY_VERBS),
        ),
    ).fetchall()
    calls = []
    for i, at, client, source, kind, verb, outcome, direct in rows:
        label = (client or "").strip() or (source or "").strip() or "MCP"
        actor = mask_secrets(" ".join(label.split()), warn=False)[:_CLIENT_CHARS]
        action = (
            f"{kind}/{verb} · {outcome}" if direct else f"Returned by {kind}/{verb}"
        )
        calls.append((i, at, actor, action))
    return calls


def calls_for_agentlog(
    store: Store, agentlog_id: int, *, limit: int = CALLS_DEFAULT_LIMIT
) -> tuple[int, list[dict[str, Any]]]:
    """``(total, rows)`` — one run's own calls, oldest-first, capped to
    the newest ``limit``. The ``view='calls'`` read on a concrete
    agentlog."""
    from psycopg.rows import dict_row

    with store.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        total_row = cur.execute(
            "SELECT count(*) FROM tool_calls WHERE agentlog_id = %s",
            (int(agentlog_id),),
        ).fetchone()
        rows = cur.execute(
            f"SELECT {_CALL_COLS} FROM tool_calls WHERE agentlog_id = %s "
            "ORDER BY ts DESC, call_id DESC LIMIT %s",
            (int(agentlog_id), int(limit)),
        ).fetchall()
    rows.reverse()
    return (int(total_row["count"]) if total_row else 0), rows


def memory_route(store: Store) -> list[dict[str, Any]] | None:
    """The session's last ten memory reads, oldest first, for a gripe.

    Reuse the ledger's masked argument samples, never re-read caller input.
    This diagnostic lookup is isolated from the filing transaction: a missing
    ledger or timed-out read must not prevent the complaint from being filed.
    """
    from psycopg.rows import dict_row

    try:
        session_id, _ = current_session_key()
        if session_id is None:
            return None
        with store.pool.connection() as conn, conn.transaction():
            conn.execute("SET LOCAL statement_timeout = '250ms'")
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    "SELECT session_id, seq, verb, kind, arg_sample, result_ids "
                    "FROM tool_calls WHERE session_id = %s "
                    "AND (kind = 'memory' OR (kind IS NULL AND verb = 'get' "
                    "AND btrim(arg_sample->>'id') "
                    "~ '^(me[0-9]+|memory:(me)?[0-9]+)(~|/|$)')) "
                    "AND verb IN ('get', 'search') "
                    "ORDER BY seq DESC NULLS LAST, call_id DESC LIMIT 10",
                    (session_id,),
                ).fetchall()
        rows.reverse()
        return rows
    except Exception:
        log.debug("tool_ledger: memory route unavailable", exc_info=True)
        return None


def calls_mining(
    store: Store,
    *,
    verb: str | None = None,
    kind: str | None = None,
    view: str | None = None,
    source: str | None = None,
    agentlog: int | None = None,
    errors: bool = False,
    since_hours: int = CALLS_DEFAULT_SINCE_HOURS,
    limit: int = CALLS_DEFAULT_LIMIT,
) -> dict[str, Any]:
    """The cross-run ``/calls`` read: matching-row count, the
    ``GROUP BY (verb, kind, arg_sample->>'view')`` confusion-mining
    summary, and the newest ``limit`` matching rows (oldest-first for
    reading). Every filter binds as a parameter — never formatted."""
    from datetime import UTC, datetime, timedelta

    from psycopg.rows import dict_row

    cutoff = datetime.now(UTC) - timedelta(hours=since_hours)
    where = ["ts >= %(cutoff)s"]
    sql_params: dict[str, Any] = {"cutoff": cutoff}
    if verb:
        where.append("verb = %(verb)s")
        sql_params["verb"] = verb
    if kind:
        where.append("kind = %(kind)s")
        sql_params["kind"] = kind
    if view:
        where.append("arg_sample->>'view' = %(view)s")
        sql_params["view"] = view
    if source:
        where.append("source = %(source)s")
        sql_params["source"] = source
    if agentlog is not None:
        where.append("agentlog_id = %(agentlog)s")
        sql_params["agentlog"] = int(agentlog)
    if errors:
        where.append("outcome = 'error'")
    where_sql = " AND ".join(where)
    with store.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        total_row = cur.execute(
            f"SELECT count(*) AS n FROM tool_calls WHERE {where_sql}",
            sql_params,
        ).fetchone()
        groups = cur.execute(
            "SELECT verb, kind, arg_sample->>'view' AS view, count(*) AS n, "
            "count(*) FILTER (WHERE outcome = 'error') AS errors "
            f"FROM tool_calls WHERE {where_sql} "
            "GROUP BY verb, kind, arg_sample->>'view' "
            "ORDER BY n DESC, verb, kind LIMIT 25",
            sql_params,
        ).fetchall()
        rows = cur.execute(
            f"SELECT {_CALL_COLS} FROM tool_calls WHERE {where_sql} "
            "ORDER BY ts DESC, call_id DESC LIMIT %(limit)s",
            {**sql_params, "limit": int(limit)},
        ).fetchall()
    rows.reverse()
    return {
        "total": int(total_row["n"]) if total_row else 0,
        "groups": groups,
        "rows": rows,
    }


def sessions_rollup(
    store: Store,
    *,
    verb: str | None = None,
    session: str | None = None,
    since_hours: int = CALLS_DEFAULT_SINCE_HOURS,
    limit: int = CALLS_DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Per-session roll-up of the ledger — the block-navigation slice-2
    meter ("hops, bytes and budget refusals per session",
    `me694125`).

    One row per ``session_id`` (0209's key; NULL-session rows — CLI,
    inproc — correlate by ``agentlog_id`` instead and stay out): call
    count (``hops``), summed ``result_bytes`` (``resp_bytes``) and summed
    ``result_tokens_est`` (``resp_tokens``, 0297), error
    count, calls by verb, the count of *budget refusals* — calls
    :func:`precis._result_budget.fit_result_body` could not fit at all, carried
    on the row as ``error_type='ResultBudgetExceeded'`` — the count of
    *budget fits* — ``ok`` calls whose body was cut to head + outline,
    carried as ``error_type='ResultBudgetFitted'`` (:data:`BUDGET_FITTED`;
    the block-navigation signal now that refusals are last-resort) —
    and the wall span ``first_ts``→``last_ts``.
    Ordered most-recently-active first, capped at ``limit`` sessions.
    ``session`` is an exact prefix match (session ids are long);
    ``verb`` narrows both which sessions appear and what is counted.
    """
    from datetime import UTC, datetime, timedelta

    from psycopg.rows import dict_row

    cutoff = datetime.now(UTC) - timedelta(hours=since_hours)
    where = ["session_id IS NOT NULL", "ts >= %(cutoff)s"]
    sql_params: dict[str, Any] = {
        "cutoff": cutoff,
        "limit": int(limit),
        # Bound, not literal — a rename of the error class can't drift
        # from what the roll-up counts.
        "budget_err": ResultBudgetExceeded.__name__,
        "budget_fit": BUDGET_FITTED,
    }
    if verb:
        where.append("verb = %(verb)s")
        sql_params["verb"] = verb
    if session:
        # ``starts_with`` — a literal prefix, so a session-id fragment
        # can't smuggle LIKE wildcards.
        where.append("starts_with(session_id, %(session)s)")
        sql_params["session"] = session
    where_sql = " AND ".join(where)
    with store.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        total_row = cur.execute(
            "SELECT count(*) AS n FROM ("
            f"SELECT 1 FROM tool_calls WHERE {where_sql} GROUP BY session_id) s",
            sql_params,
        ).fetchone()
        rows = cur.execute(
            "SELECT session_id, count(*) AS hops, "
            "sum(result_bytes) AS resp_bytes, "
            "sum(result_tokens_est) AS resp_tokens, "
            "count(*) FILTER (WHERE outcome = 'error') AS errors, "
            "count(*) FILTER (WHERE error_type = %(budget_err)s) "
            "AS budget_refusals, "
            "count(*) FILTER (WHERE outcome = 'ok' "
            "AND error_type = %(budget_fit)s) AS budget_fits, "
            "min(ts) AS first_ts, max(ts) AS last_ts, "
            "EXTRACT(EPOCH FROM max(ts) - min(ts))::int AS span_seconds "
            f"FROM tool_calls WHERE {where_sql} "
            "GROUP BY session_id ORDER BY max(ts) DESC LIMIT %(limit)s",
            sql_params,
        ).fetchall()
        sids = [r["session_id"] for r in rows]
        verb_counts: dict[str, dict[str, int]] = {sid: {} for sid in sids}
        if sids:
            verb_where = ["session_id = ANY(%(sids)s)", "ts >= %(cutoff)s"]
            if verb:
                verb_where.append("verb = %(verb)s")
            for vr in cur.execute(
                "SELECT session_id, verb, count(*) AS n FROM tool_calls "
                f"WHERE {' AND '.join(verb_where)} GROUP BY session_id, verb",
                {**sql_params, "sids": sids},
            ).fetchall():
                verb_counts[vr["session_id"]][vr["verb"]] = int(vr["n"])
        for r in rows:
            r["calls_by_verb"] = verb_counts[r["session_id"]]
            r["resp_bytes"] = int(r["resp_bytes"] or 0)
            r["resp_tokens"] = int(r["resp_tokens"] or 0)
            r["budget_refusals"] = int(r["budget_refusals"])
            r["budget_fits"] = int(r["budget_fits"])
    return {
        "total": int(total_row["n"]) if total_row else 0,
        "rows": rows,
    }


def call_line(row: dict[str, Any]) -> str:
    """One ledger row as the agentlog surface renders it::

        2026-10-27T08:52:56Z agentlog 512345 get kind='paper' id='pa1' view='toc' → ok 137ms · result_bytes=2048 · result_tokens_est=512
        … search kind='job' → ERROR BadInput ([error:BadInput] kind …) · result_bytes=120 · result_tokens_est=30

    ``arg_sample`` was masked + bounded at write time, so it renders
    verbatim; ``kind=``/``id=``/``view=`` lead, the rest sort after.
    Every line names 0297's response-size fields (``result_tokens_est``
    is the ``mcp_call`` line's ``response_tokens_est``, gr604903), so
    opening this raw log itself confirms they are populated — ``-``
    marks a pre-0209/0297 row that carries none (gr618518)."""
    from precis.utils.timeutil import as_utc

    ts = as_utc(row.get("ts"))
    stamp = ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts is not None else "?"
    head = [stamp]
    if row.get("agentlog_id") is not None:
        head.append(f"agentlog {row['agentlog_id']}")
    head.append(str(row.get("verb") or "?"))

    items: list[tuple[str, Any]] = []
    sample = row.get("arg_sample")
    if isinstance(sample, dict):
        seen = {k for k in ("kind", "id", "view") if k in sample}
        items = [(k, sample[k]) for k in ("kind", "id", "view") if k in sample]
        items += sorted((k, v) for k, v in sample.items() if k not in seen)
    if row.get("kind") and not any(k == "kind" for k, _ in items):
        items.insert(0, ("kind", row["kind"]))
    args = " ".join(
        f"{k}={v!r}" if isinstance(v, str) else f"{k}={json.dumps(v)}" for k, v in items
    )

    if row.get("outcome") == "error":
        tail = f"→ ERROR {row.get('error_type') or 'error'}"
        if row.get("error_head"):
            tail += f" ({row['error_head']})"
    else:
        lat = row.get("latency_ms")
        tail = "→ ok" + (f" {int(lat)}ms" if isinstance(lat, int | float) else "")
    r_bytes = row.get("result_bytes")
    r_toks = row.get("result_tokens_est")
    tail += (
        f" · result_bytes={r_bytes if r_bytes is not None else '-'}"
        f" · result_tokens_est={r_toks if r_toks is not None else '-'}"
    )
    args_part = f" {args}" if args else ""
    return f"{' '.join(head)}{args_part} {tail}"


__all__ = [
    "CALLS_DEFAULT_LIMIT",
    "CALLS_DEFAULT_SINCE_HOURS",
    "CALLS_MAX_LIMIT",
    "CALLS_MAX_SINCE_HOURS",
    "DEFAULT_RETENTION_DAYS",
    "RESULT_IDS_MAX",
    "RETENTION_DAYS_ENV",
    "ToolCallRecord",
    "arg_sample",
    "call_line",
    "calls_for_agentlog",
    "calls_mining",
    "current_client",
    "current_session_key",
    "error_head",
    "gc",
    "memory_route",
    "next_call_summary",
    "record_call",
    "record_calls",
    "sessions_rollup",
]
