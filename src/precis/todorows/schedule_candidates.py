"""Which recurring todos the schedule pass looks at: the shared eligibility rules.

The schedule worker and the todocore comparison harness
(``precis.todocore.check``) read the same candidate set, the first from the old
layout and the second against core. The rules live here, below both, so
neither imports the other.
"""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor

from precis.todorows import queues

#: Meta marker for the Watches umbrella. The handler's
#: ``check_not_builtin`` rejects ``delete`` on refs carrying any
#: ``meta.builtin`` value, so deleting Watches takes an explicit DB
#: write — the umbrella can't be lost to a stray agent call.
WATCHES_BUILTIN = "watches-root"

#: STATUS values that make a **one-shot** (``meta.schedule.at``) recurring
#: root ineligible for the next sweep: paused (operator opt-out), or one of
#: the done-class terminals ``_process_one_shot`` self-tags after
#: firing/expiring.
ONE_SHOT_INELIGIBLE_STATUSES_SQL = "('paused', 'done', 'won''t-do', 'auto-timeout')"

#: STATUS values that make a **cron** (``meta.schedule.cron``) recurring
#: root ineligible for the next sweep: paused only. A cron recurring never
#: self-tags a done-class terminal — its ``STATUS`` is fully operator-owned
#: (or, historically, a stale tag from before the schedule kind existed) —
#: so excluding it on ``done``/``won't-do``/``auto-timeout`` would silently
#: and permanently stop the cadence (the news_poll / cast-watch outage this
#: guards against: a cron-shaped recurring picked up a stray ``STATUS:done``
#: and vanished from the candidate set for good).
CRON_INELIGIBLE_STATUSES_SQL = "('paused')"

#: Both branches share the "is this the one-shot shape" test: a JSONB
#: ``?`` key-exists check against ``meta.schedule`` (already available on
#: both the enumeration and per-row queries below).
IS_ONE_SHOT_SQL = "r.meta->'schedule' ? 'at'"

#: The two ineligible sets above, for the core candidate read.
ONE_SHOT_INELIGIBLE_STATUSES = frozenset({"paused", "done", "won't-do", "auto-timeout"})
CRON_INELIGIBLE_STATUSES = frozenset({"paused"})


def eligible_recurring_ids(
    conn: Connection[Any] | Cursor[Any], *, limit: int
) -> list[tuple[Any, ...]]:
    """The old-layout read of the recurring todos the pass may tick."""
    return queues.eligible_recurring_todo_ids(
        conn,
        is_one_shot_sql=IS_ONE_SHOT_SQL,
        one_shot_ineligible_statuses_sql=ONE_SHOT_INELIGIBLE_STATUSES_SQL,
        cron_ineligible_statuses_sql=CRON_INELIGIBLE_STATUSES_SQL,
        excluded_builtin=WATCHES_BUILTIN,
        limit=limit,
    )
