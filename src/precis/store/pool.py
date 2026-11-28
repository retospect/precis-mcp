"""psycopg 3 connection pool factory.

Per-connection setup registers pgvector codecs lazily — only when the
`vector` extension exists in the target database — so the pool also
works against a freshly-created DB before migrations have applied the
extension.

JSONB round-trip happens via the `Jsonb()` adapter wrapper at call
sites; we don't register a global dict-as-jsonb adapter because that
breaks ordinary JSON columns and is too implicit.

Advisory-lock holders must NOT go through this pool, and must not rely on
session state at all (gr463966). A session-scoped
``pg_try_advisory_lock``/``pg_advisory_unlock`` pair is bound to one
backend; behind pgbouncer ``pool_mode = transaction`` the two statements
land on different backends, so the lock neither excludes nor releases, and
a pooled psycopg connection handed back mid-hold would also let an
unrelated caller inherit it. Long-lived holders
(:class:`precis.ingest.claim.Claim`, ``chunk_keywords``, ``anki_sync``) use
:func:`precis.store.advisory.try_xact_advisory_lock` instead: a dedicated
``psycopg.connect()`` holding a transaction-scoped
``pg_try_advisory_xact_lock``, which pins one pgbouncer server connection
for exactly the hold and cannot outlive its transaction (see that
module's docstring). Most other bare ``psycopg.connect(`` sites (worker
one-offs, the DB log handler, the migration runner, admin-DSN schema
dump/doc scripts) are dedicated connections for unrelated reasons, so
this isn't a "these N sites" list to keep in sync, just the pattern to
recognise if you see it again.

Every one of those seams — this pool factory included, via
:func:`precis.utils.db.with_tcp_keepalive` — carries TCP keepalive
parameters (gr807861), so a dead peer errors the query in about a minute
instead of blocking on the kernel's ~2-hour default.
"""

from __future__ import annotations

import atexit
import os
import re
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from psycopg import Connection, sql
from psycopg_pool import ConnectionPool

from precis.store.revision_context import apply_revision_context
from precis.utils.db import with_tcp_keepalive

#: A syntactically valid Postgres role name (lower-snake, ≤63 chars). Guards the
#: ``SET ROLE`` below against a malformed / injected ``PRECIS_MCP_DB_ROLE`` even
#: though ``sql.Identifier`` already quotes it — a privilege boundary refuses
#: anything that isn't an obvious role name rather than quoting garbage.
_ROLE_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _db_role_enforced() -> bool:
    """Whether connections should ``SET LOCAL ROLE`` to ``PRECIS_MCP_DB_ROLE``
    (tier-2 of the per-todo envelope, §13). DARK default: OFF.

    Reads a SEPARATE flag from the role var itself: ``PRECIS_MCP_DB_ROLE`` is
    already exported to every agentic ``claude -p`` subprocess today (harmless,
    unconsumed), so keying enforcement on its mere presence would silently turn
    write-isolation on across the fleet at deploy. ``PRECIS_MCP_DB_ROLE_ENFORCE``
    is the explicit opt-in.

    Since migration slice S1 (multi-user-overhaul) the role is applied
    **per transaction** via ``SET LOCAL ROLE`` — safe under pgbouncer
    *transaction* pooling (a session ``SET ROLE`` both failed to persist and
    leaked across tenants, which is why the flag used to require a direct DSN).
    """
    return os.environ.get("PRECIS_MCP_DB_ROLE_ENFORCE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _apply_db_role(conn: Connection) -> None:
    """Issue ``SET LOCAL ROLE <PRECIS_MCP_DB_ROLE>`` inside the transaction.

    ``SET LOCAL`` scopes the role to the current transaction — valid under
    pgbouncer transaction pooling (unlike the old session ``SET ROLE``). The
    first ``execute`` opens the psycopg transaction, so calling this at
    checkout applies the role to everything the caller then runs until
    commit/rollback.

    Fails CLOSED: if the flag is on and the connecting role can't assume the
    target (the ``agent_rw`` → ``agent_ro`` membership isn't granted), the
    ``SET LOCAL ROLE`` raises and the checkout is refused — a write-isolation
    boundary must break loudly, never silently run over-privileged. No-op
    whenever the flag is off or the var is unset.

    PREREQUISITE: the connecting role must be a member of the target role
    (``GRANT agent_ro TO agent_rw``), provisioned out-of-tree in prod.
    """
    if not _db_role_enforced():
        return
    role = (os.environ.get("PRECIS_MCP_DB_ROLE") or "").strip()
    if not role:
        return
    if not _ROLE_NAME_RE.match(role):
        raise ValueError(f"PRECIS_MCP_DB_ROLE {role!r} is not a valid role name")
    if conn.autocommit:
        raise ValueError(
            "PRECIS_MCP_DB_ROLE_ENFORCE=1 on an autocommit connection — "
            "SET LOCAL ROLE needs a transaction; refusing (fail closed)"
        )
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))


def reapply_tx_settings(conn: Connection) -> None:
    """Re-send the transaction-local settings a checkout applied, in the
    checkout's own order.

    :meth:`PrecisPool.connection` opens each caller's transaction with the
    envelope role (:func:`_apply_db_role`) then the revision context —
    both ``SET LOCAL``-scoped, so a mid-scope commit or rollback drops
    them: the resumed transaction would run unenforced and unattributed.
    Callers that cross such a boundary inside a checked-out scope (e.g.
    ``workers/hub_refine``'s pre-dispatch commits) re-apply the pair
    before resuming statements; pass-specific labels ride on top at the
    call site. Under a pinned checkout no boundary is ever crossed here,
    so this never runs — the pin re-sends its own settings instead.
    """
    _apply_db_role(conn)
    apply_revision_context(conn)


def _configure_connection(conn: Connection) -> None:
    """Per-connection setup. Called by the pool's `configure=` hook.

    Must leave the connection in IDLE state — psycopg pool rejects
    connections still inside a transaction. We commit after the
    introspection SELECT to be safe.
    """
    try:
        # Pin every session to UTC, regardless of the server's default
        # ``TimeZone``. Homebrew initdb bakes the host-detected zone
        # (e.g. ``GB`` on the cluster Macs) into the base config; that
        # both renders timestamps in local/DST time and makes psycopg
        # emit "unknown PostgreSQL timezone: 'GB'; will use UTC" because
        # it can't map the alias to a Python zoneinfo. Precis is UTC
        # throughout, so make the session say so explicitly — this holds
        # even against a dev/test/freshly-initdb'd DB whose server
        # default has not (yet) been overridden to UTC.
        conn.execute("SET TIME ZONE 'UTC'")
        has_vector = conn.execute(
            "SELECT 1 FROM pg_type WHERE typname = 'vector' LIMIT 1"
        ).fetchone()
        if has_vector is not None:
            from pgvector.psycopg import register_vector

            register_vector(conn)
        # Tier-2 write-isolation moved to :meth:`PrecisPool.connection`
        # (``SET LOCAL ROLE`` per transaction at checkout). A session
        # ``SET ROLE`` here was broken under pgbouncer transaction pooling
        # — it failed to persist and leaked across tenants.
    finally:
        conn.commit()


#: Project-wide default pool size. Imported by ``Store.connect`` so
#: both entry points agree on the same cap — previously they differed
#: (``Store.connect`` defaulted to 8, ``create_pool`` to 10), and the
#: lower number silently won for any caller routing through
#: ``Store.connect``. One source of truth.
DEFAULT_POOL_MIN_SIZE: int = 2
DEFAULT_POOL_MAX_SIZE: int = 10

#: Env overrides for the two sizes above. A shared long-lived MCP server
#: (one process serving every session on a dev machine, rather than one
#: container per session) needs a pool sized against the *fleet* of
#: sessions, and the deployment that decides that number is a wrapper
#: script, not a code change — so the numbers have to be settable without
#: editing this file. Unset / unparseable / non-positive falls back to the
#: constant, because a bad value here must not be the thing that stops a
#: server booting.
POOL_MIN_SIZE_ENV = "PRECIS_DB_POOL_MIN_SIZE"
POOL_MAX_SIZE_ENV = "PRECIS_DB_POOL_MAX_SIZE"


def _env_pool_size(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def resolved_pool_min_size() -> int:
    """``PRECIS_DB_POOL_MIN_SIZE`` or :data:`DEFAULT_POOL_MIN_SIZE`."""
    return _env_pool_size(POOL_MIN_SIZE_ENV, DEFAULT_POOL_MIN_SIZE)


def resolved_pool_max_size() -> int:
    """``PRECIS_DB_POOL_MAX_SIZE`` or :data:`DEFAULT_POOL_MAX_SIZE`."""
    return _env_pool_size(POOL_MAX_SIZE_ENV, DEFAULT_POOL_MAX_SIZE)


#: Recycle idle connections after this many seconds. Kept strictly
#: BELOW pgbouncer's ``server_idle_timeout`` (default 600s) so precis
#: retires a pooled connection before pgbouncer tears down the server
#: link underneath it. When the two clocks are equal there is a race
#: window where pgbouncer has already recycled the backend but the
#: pool still hands the client connection out, and the next query
#: dies with ``OperationalError`` — the intermittent, recovers-on-
#: retry failures we saw on the MCP write path. 300s leaves a 2x
#: margin under pgbouncer.
DEFAULT_POOL_MAX_IDLE_SECONDS: float = 300.0

#: Force-recycle even active connections after this many seconds.
#: Kept under pgbouncer's ``server_lifetime`` (default 3600s) for the
#: same race-avoidance reason as ``max_idle`` above. Without this a
#: long-running worker can hold one connection for days; if Postgres
#: (or pgbouncer) recycles it the next query crashes.
DEFAULT_POOL_MAX_LIFETIME_SECONDS: float = 1800.0


def _close_pool_ref(ref: weakref.ReferenceType[ConnectionPool]) -> None:
    pool = ref()
    if pool is not None and not pool.closed:
        pool.close()


def _close_at_exit(pool: ConnectionPool) -> None:
    """Close ``pool`` at interpreter exit if its owner never did.

    psycopg's own exit finalizer waits 5 s per pool thread when a pool
    is left open (3 workers + scheduler = ~20 s of apparent hang on
    every one-shot CLI that forgot ``store.close()``, gripe #458351).
    Weak ref so a pool that is closed and dropped is not kept alive.
    """
    atexit.register(_close_pool_ref, weakref.ref(pool))


#: The connection a :func:`pin_connection` scope has pinned for the current
#: thread/context, or ``None``. Read by :meth:`PrecisPool.connection`.
_PINNED: ContextVar[Connection | None] = ContextVar("precis_pinned_conn", default=None)


def connection_is_pinned() -> bool:
    """Whether retries must defer to the owner of an outer transaction."""
    return _PINNED.get() is not None


#: Monotonic deadline (``time.monotonic()``) past which pool checkouts in
#: this context may not wait — set by the cross-kind fan-out so a
#: straggler outliving its call deadline stops queueing for connections
#: (a default 30 s checkout could hold a shared executor worker through
#: repeated waits after its results were already discarded, starving the
#: next call to an all-TimeoutError fan-out — gr664970). ``None`` = no
#: bound.
POOL_CHECKOUT_DEADLINE: ContextVar[float | None] = ContextVar(
    "precis_pool_checkout_deadline", default=None
)

#: Bounded-call scope for pool use inside one request — the cross-kind
#: fan-out sets it per worker — as ``(deadline_monotonic_s,
#: per_statement_cap_ms)``. While set, a :meth:`PrecisPool.connection`
#: checkout that did not name its own ``timeout`` waits at most the
#: remaining budget (instead of the pool's unbounded default, which let
#: a saturated pool hold a fan-out worker for the whole call), and every
#: statement the checkout runs is capped server-side by a
#: transaction-local ``statement_timeout`` — a non-ANN straggler
#: statement dies at the call deadline like the ANN scan already did
#: (gr664954). The cap is frozen at the value each ``set_config`` wrote:
#: a checkout that issues a *further* statement (a probe or retry after
#: the first query) must re-apply via :func:`apply_checkout_budget` or
#: the later statement inherits the stale checkout-time bound and can
#: outlive the deadline. ``None`` = unbounded, the default everywhere
#: else.
CHECKOUT_BUDGET: ContextVar[tuple[float, float] | None] = ContextVar(
    "precis_checkout_budget", default=None
)


def checkout_budget_cap_ms() -> int | None:
    """The per-statement cap (ms) the active :data:`CHECKOUT_BUDGET`
    scope allows a statement starting *now*, or ``None`` unbounded.

    ``min(per_statement_cap_ms, remaining_ms)``, floored at 1: an
    expired deadline must still yield a 1 ms cap —
    ``statement_timeout = 0`` would *disable* the limit and let a
    statement that should never have started run uncapped.
    """
    budget = CHECKOUT_BUDGET.get()
    if budget is None:
        return None
    return max(1, int(min(budget[1], (budget[0] - time.monotonic()) * 1000)))


def apply_checkout_budget(conn: Connection) -> None:
    """Cap this transaction's ``statement_timeout`` at the
    :data:`CHECKOUT_BUDGET` scope's tightest bound *now*. No-op outside
    a scope.

    :meth:`PrecisPool.connection` runs this at checkout. A caller that
    issues a further statement on the same checkout (the lexical AND
    leg's probe / OR retry, a gate read before the real query) must
    call it again first — the server keeps the value each
    ``set_config`` wrote, so a statement started late would otherwise
    inherit the checkout-time cap and hold a bounded-call worker past
    the call deadline (gr664954, review td665127). Transaction-local
    (``is_local=true``), like ``SET LOCAL ROLE``: pgbouncer transaction
    mode must not see it leak to another client.
    """
    cap_ms = checkout_budget_cap_ms()
    if cap_ms is None:
        return
    conn.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (str(cap_ms),),
    )


@contextmanager
def pin_connection(conn: Connection) -> Iterator[None]:
    """Make every :meth:`PrecisPool.connection` checkout in this context
    hand back ``conn`` instead of a fresh pooled connection.

    This is what lets ``StoreCore.atomic`` run a whole batch — including
    store ops that open their own connection rather than taking
    ``conn=`` — inside one transaction. Nested checkouts get a savepoint
    (``conn.transaction()``) rather than the base pool's ``with conn:``
    commit, so nothing inside the scope commits on its own; the outer
    scope decides. Per-thread (``ContextVar``): a worker thread spawned
    inside the scope is not pinned.
    """
    token = _PINNED.set(conn)
    try:
        yield
    finally:
        _PINNED.reset(token)


class PrecisPool(ConnectionPool):
    """The store's pool: a :class:`ConnectionPool` that sends the active
    :func:`~precis.store.revision_context.revision_context` to each
    connection it hands out, so migration 0185's revisions triggers see
    who changed a ref or link and why. Outside a context it behaves
    exactly like the base pool, except inside a :func:`pin_connection`
    scope, where every checkout is the pinned connection."""

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[Connection]:
        pinned = _PINNED.get()
        if pinned is not None:
            with pinned.transaction():
                # Re-send (or clear) on every checkout: transaction-local
                # settings outlive a nested context's savepoint, so the
                # writes after it would otherwise run under its producer.
                apply_revision_context(pinned, clear=True)
                yield pinned
            return
        deadline = POOL_CHECKOUT_DEADLINE.get()
        if deadline is not None:
            # A fan-out straggler's checkout may not outwait its call
            # deadline — its results are discarded anyway, and the wait
            # would hold a shared executor worker (gr664970).
            timeout = min(
                timeout if timeout is not None else self.timeout,
                max(deadline - time.monotonic(), 0.0),
            )
        budget = CHECKOUT_BUDGET.get()
        if timeout is None and budget is not None:
            # The scope's deadline, not the pool's unbounded wait — a
            # saturated pool must not hold a bounded call's worker
            # hostage (gr664954).
            timeout = max(0.0, budget[0] - time.monotonic())
        with super().connection(timeout=timeout) as conn:
            if budget is not None:
                # Transaction-local (is_local=true), like the SET LOCAL
                # ROLE below — pgbouncer transaction mode must not see
                # it leak to another client. Capped at the smaller of
                # the scope's per-statement cap and its remaining
                # budget, so a checkout taken late in the call cannot
                # overrun the deadline on this first statement. A
                # caller issuing a *further* statement on this checkout
                # must re-apply — the value is frozen here (gr664954,
                # review td665127).
                apply_checkout_budget(conn)
            # Tier-2: ``SET LOCAL ROLE`` opens the transaction the caller's
            # statements then run in — same seam apply_revision_context uses.
            # Runs BEFORE the context so the writes after it are already
            # scoped to the envelope role.
            _apply_db_role(conn)
            apply_revision_context(conn)
            yield conn


def create_pool(
    dsn: str,
    *,
    min_size: int | None = None,
    max_size: int | None = None,
    open_timeout: float = 10.0,
    max_idle: float = DEFAULT_POOL_MAX_IDLE_SECONDS,
    max_lifetime: float = DEFAULT_POOL_MAX_LIFETIME_SECONDS,
    **kwargs: Any,
) -> ConnectionPool:
    """Create a psycopg connection pool with pgvector codec registered.

    The pool is opened immediately so callers can use it without a
    separate ``open()`` call. Caller owns the pool — close with
    ``pool.close()`` on shutdown.

    Fail-fast: ``open_timeout`` bounds how long ``pool.open(wait=True)``
    will block waiting for ``min_size`` healthy connections. If the DB
    is unreachable we raise ``PoolTimeout`` instead of hanging forever.

    ``min_size``/``max_size`` default to ``None``, meaning "whatever
    :data:`POOL_MIN_SIZE_ENV` / :data:`POOL_MAX_SIZE_ENV` say, else the
    module constants". An explicit argument always wins — callers that
    size a pool for their own reasons (tests, one-off scripts) are not
    overridden by a machine-wide env var.

    ``max_idle`` and ``max_lifetime`` recycle connections on a clock
    so a NAT / firewall idle-timeout or a Postgres restart bounds the
    failure mode to one request rather than wedging the worker until
    manual intervention.
    """
    resolved_min = resolved_pool_min_size() if min_size is None else min_size
    resolved_max = resolved_pool_max_size() if max_size is None else max_size
    pool = PrecisPool(
        conninfo=with_tcp_keepalive(dsn),
        min_size=resolved_min,
        max_size=resolved_max,
        max_idle=max_idle,
        max_lifetime=max_lifetime,
        configure=_configure_connection,
        # Validate liveness on checkout. pgbouncer (transaction mode)
        # recycles server connections on its own clock, so a pooled
        # client connection can outlive the backend it routes to. Without
        # a check, the pool hands out that dead connection and the request
        # fails with OperationalError; ``check_connection`` runs a cheap
        # ``SELECT 1`` and transparently discards+replaces a dead one
        # instead. This is the primary fix for the intermittent MCP
        # write failures; the sub-pgbouncer ``max_idle``/``max_lifetime``
        # above narrow the race, ``check`` closes it.
        check=ConnectionPool.check_connection,
        open=False,
        **kwargs,
    )
    pool.open(wait=True, timeout=open_timeout)
    _close_at_exit(pool)
    return pool
