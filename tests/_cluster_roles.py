"""Owned teardown for cluster-global roles a test creates."""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from precis.store.schema_dump import _ROLE_LOCK_KEY


@contextmanager
def temporary_cluster_roles(
    dsn: str, roles: Sequence[str]
) -> Iterator[tuple[str, ...]]:
    """Create missing ``roles`` and drop exactly the ones this context created.

    Roles are cluster-global while pytest's databases are per-worker clones, so
    the lifecycle is serialized on the same advisory lock baseline generation
    takes. PostgreSQL advisory locks are database-scoped: the lock connection
    therefore uses the server's ``postgres`` database, matching schema_dump's
    maintenance connection. The lock is held for the whole use window; a dump
    that starts meanwhile waits instead of inventorying a half-lived test role.
    """
    admin_dsn = make_conninfo(dsn, dbname="postgres")
    conn = psycopg.connect(admin_dsn, autocommit=True)
    made: list[str] = []
    locked = False
    try:
        for _ in range(300):
            got = conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))", (_ROLE_LOCK_KEY,)
            ).fetchone()
            if got is not None and got[0]:
                locked = True
                break
            time.sleep(1)
        if not locked:
            raise RuntimeError(
                f"could not acquire the cluster role lock ({_ROLE_LOCK_KEY!r}) "
                "after 300s"
            )
        for role in roles:
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if exists is not None:
                continue
            try:
                conn.execute(
                    sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role))
                )
            except (psycopg.errors.DuplicateObject, psycopg.errors.UniqueViolation):
                continue  # a non-cooperating creator owns it; never drop it here
            made.append(role)
        yield tuple(made)
    finally:
        drop_error: psycopg.Error | None = None
        if locked:
            for role in reversed(made):
                try:
                    conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
                except psycopg.errors.UndefinedObject:
                    pass
                except psycopg.Error as exc:
                    if drop_error is None:
                        drop_error = exc
            try:
                conn.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s))", (_ROLE_LOCK_KEY,)
                )
            finally:
                conn.close()
        else:
            conn.close()
        if drop_error is not None:
            raise drop_error
