"""TCP keepalive for every precis→Postgres connection (gr807861).

The kernel default detects a dead peer only after ~2 h (first keepalive
probe at 7200 s). A subnet move on 2026-11-28 left two workers blocked in
a read on half-open sockets to the pooler for ~17 minutes: every query
waited on ``psycopg``'s socket with no timeout, the 600 s activity warning
fired and changed nothing, and only a manual restart recovered them.

:func:`with_tcp_keepalive` folds the libpq keywords below into any DSN
(psycopg passes them through to libpq unchanged):

* ``keepalives=1`` — enable TCP keepalive probes.
* ``keepalives_idle=30`` — first probe after 30 s idle.
* ``keepalives_interval=10`` / ``keepalives_count=3`` — probe every 10 s,
  declare the peer dead after 3 unanswered probes.
* ``tcp_user_timeout=60000`` — abort the connection after 60 s of
  unacknowledged sent data.

A dead peer therefore errors the query in about a minute, and the caller
reconnects through the pool instead of freezing. Apply it at EVERY
production ``psycopg.connect`` / pool-creation site — a DSN that skips it
is the next silent freeze. (The ``bench/`` and ``skill_eval/`` harnesses
are deliberately excluded: their tests fake the ``psycopg`` module, and a
dev bench benefits nothing from keepalives.)
"""

from __future__ import annotations

from psycopg.conninfo import make_conninfo

#: The libpq keywords folded into every DSN by :func:`with_tcp_keepalive`.
#: Values are strings/ints as libpq accepts; see the module docstring for
#: what each buys and why these numbers.
TCP_KEEPALIVE_KWARGS: dict[str, int] = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 60000,
}


def with_tcp_keepalive(dsn: str) -> str:
    """Return ``dsn`` with the :data:`TCP_KEEPALIVE_KWARGS` folded in.

    Works for both URI and keyword/value DSNs (``make_conninfo`` parses
    either); other settings are preserved, and the keepalive keywords
    OVERRIDE whatever the DSN names for them — a DSN that disables
    keepalives or sets a 7200 s idle gets the minute-scale values back,
    which is the point. An empty DSN is returned unchanged so
    ``None``/``""``-guarded callers keep their shape.
    """
    if not dsn:
        return dsn
    return make_conninfo(dsn, **TCP_KEEPALIVE_KWARGS)


__all__ = ["TCP_KEEPALIVE_KWARGS", "with_tcp_keepalive"]
