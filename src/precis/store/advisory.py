"""Transaction-scoped advisory locks that survive pgbouncer pooling (gr463966).

Prod fronts Postgres with pgbouncer in ``pool_mode = transaction``. There
every autocommit statement is its own transaction and may land on a
different server backend, so a session-scoped ``pg_try_advisory_lock`` and
its ``pg_advisory_unlock`` hit different backends: no mutual exclusion,
and the lock leaks on whichever pooled backend took it. A planned
``server_reset_query = DISCARD ALL`` would additionally drop any session
lock on release. Nothing may therefore depend on session state surviving
between transactions.

:func:`try_xact_advisory_lock` is the one sanctioned holder for passes
that are too long (or too cross-host) for a pooled connection:

* It opens a DEDICATED ``psycopg.connect`` (never the pool) with
  ``autocommit=False`` and takes ``pg_try_advisory_xact_lock`` as the
  first statement of the transaction. An open explicit transaction pins
  ONE pgbouncer server connection for its whole duration, so lock and
  release are on the same backend.
* The lock ends with the transaction (``rollback`` in the ``finally``),
  so ``DISCARD ALL`` and backend reuse cannot leak it.
* ``SET LOCAL idle_in_transaction_session_timeout = 0`` lifts prod's
  ``300s`` idle-in-transaction kill for THIS transaction only (the lock
  connection sits idle by design while the holder works on pool
  connections). It is ``SET LOCAL``, never a session ``SET``: a session
  ``SET`` through pgbouncer would stay on the pooled backend and poison
  unrelated clients.
* If the process dies, pgbouncer closes the server connection whose
  client vanished mid-transaction, which releases the lock.

Cost: one server connection is held per running holder for the pass. The
lock connection ONLY holds the lock; real work keeps using the store pool.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg import sql

from precis.utils.db import with_tcp_keepalive

log = logging.getLogger(__name__)


@contextmanager
def try_xact_advisory_lock(
    dsn: str,
    key: int,
    *,
    text_key: str | None = None,
    idle_timeout: str = "0",
    application_name: str | None = None,
) -> Iterator[bool]:
    """Try a transaction-scoped advisory lock; yield whether it was won.

    ``key`` alone uses the one-bigint form
    (``pg_try_advisory_xact_lock(bigint)``). With ``text_key`` the two-int4
    form is used and the second key is ``hashtext(text_key)`` computed in
    SQL, so ``key`` must fit int4 (anki's per-user lock: namespace +
    ``hashtext(login)``).

    Yields ``False`` on a miss (another holder owns it; nothing is held).
    On ``True`` the lock is held until the ``with`` block exits, normally or
    by exception; exit rolls back and closes the dedicated connection.

    ``idle_timeout`` is the ``SET LOCAL idle_in_transaction_session_timeout``
    value (default ``"0"`` = unbounded); a holder with a known upper bound
    passes one (e.g. ``"900s"``) so a hung holder loses the lock.
    ``application_name`` (``SET LOCAL``) labels the connection in
    ``pg_stat_activity``.
    """
    conn = psycopg.connect(with_tcp_keepalive(dsn))
    try:
        conn.execute(
            sql.SQL("SET LOCAL idle_in_transaction_session_timeout = {}").format(
                sql.Literal(idle_timeout)
            )
        )
        if application_name is not None:
            conn.execute(
                sql.SQL("SET LOCAL application_name = {}").format(
                    sql.Literal(application_name)
                )
            )
        if text_key is None:
            row = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s)", (key,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))",
                (key, text_key),
            ).fetchone()
        yield bool(row and row[0])
    finally:
        try:
            conn.rollback()
        except (psycopg.OperationalError, psycopg.InterfaceError):
            # The server dropped the connection (e.g. an idle-in-transaction
            # timeout): it already released the lock, and the holder's work
            # on other connections stands, so don't raise over it.
            log.warning(
                "advisory lock connection lost before rollback (idle timeout?)"
                " — the server already released the lock"
            )
        finally:
            conn.close()


@contextmanager
def xact_advisory_lock(dsn: str, key: int, *, wait_seconds: float) -> Iterator[bool]:
    """Blocking acquire of a transaction-scoped advisory lock, bounded wait.

    The ``pg_advisory_xact_lock`` counterpart of
    :func:`try_xact_advisory_lock`: same dedicated-connection +
    transaction-pinning shape (pgbouncer-safe — the lock ends with the
    transaction whatever the pooler does), but waits up to
    ``wait_seconds`` for the holder instead of failing immediately. Used
    where a second starter must queue behind the first's unit of work —
    the startup auto-migrate gate — rather than skip.

    Yields ``True`` once the lock is held (released at the ``with``
    block's exit, normally or by exception). Yields ``False`` when
    ``wait_seconds`` elapsed first — ``lock_timeout`` fired, nothing is
    held. ``statement_timeout`` is neutralised for this transaction so a
    role default shorter than the lock budget can't kill the wait.
    ``wait_seconds=0`` is one non-blocking attempt (same as the try
    variant, minus ``text_key``).
    """
    conn = psycopg.connect(with_tcp_keepalive(dsn))
    try:
        conn.execute("SET LOCAL statement_timeout = 0")
        conn.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
        conn.execute(f"SET LOCAL lock_timeout = {int(wait_seconds * 1000)}")
        acquired = True
        try:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
        except psycopg.errors.LockNotAvailable:
            acquired = False
        yield acquired
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()


__all__ = ["try_xact_advisory_lock", "xact_advisory_lock"]
