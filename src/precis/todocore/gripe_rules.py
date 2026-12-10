"""What the gripe dispatch candidate read is made of, below its two callers.

The constants, SQL fragments and old-layout reads that ``precis.workers.
gripe_dispatch`` and the ``scripts/todorows-diff`` checks in
``precis.todocore.check`` both need. They sit here because todocore may not
import a worker; ``gripe_dispatch`` imports them back under their old names.

Five values come from layers todocore may not import (the terminal status
sets, the factory-build tag, ``ci_watch``'s principal and the nightly test
gripe predicate). They are copied here as literals, and
``tests/test_gripe_rules.py`` fails if a copy drifts from its origin.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from precis.todocore.gripe_queue import Rules
from precis.todorows import activity as todorows_activity
from precis.todorows import queues as todorows_queues
from precis.todorows import tags as todorows_tags
from precis.todorows import tree as todorows_tree
from precis.utils import dispatch_score as _dscore

#: Wait after triage, not filing: an old report may only just have been
#: classified as code work, and the filer needs time to retract that decision.
MIN_AGE_MINUTES = 15
#: ``project:`` values that live in another repository: the factory does not
#: build them. Owner ruling (Reto, 2026-11-22): "taproot is precis, a
#: subproject ... All these gripes should be either autocatpath or precis."
#: So a gripe is this repository or autocatpath, a separate checkout the
#: factory cannot land (gr611473); ``catpath`` is the legacy spelling of
#: autocatpath. Every other value, and no tag at all, is this repository
#: (gr752647), including infra/cluster/dft/local-compute/ops/deploy: those
#: still pass the ``FIX_CLASS_TAGS`` filter and the builders' own stop rules for
#: host steps. ``todo_dispatch`` reads the same set.
ELSEWHERE_PROJECTS: frozenset[str] = frozenset({"catpath", "autocatpath"})
PROJECT_SKIP_PREFIX = "dispatch: skipped unsupported project:"
#: Gripe tags that mark fixable work: code, skill, docs, web or MCP-surface
#: changes (Reto 2026-11-10). All of them land through the same
#: ``gripe-fix-direct`` chain and its repo-wide ``scripts/ship`` land.
FIX_CLASS_TAGS: tuple[str, ...] = (
    "fix:code",
    "fix:skill",
    "fix:docs",
    "fix:web",
    "fix:mcp",
)
#: Tags that keep a gripe out of the lane by this door. ``hold:no-autoclose``
#: marks Reto's never-close gripes (me547530): a land would write
#: ``resolved:`` on one, so they never enter a chain by this door (BUILDER
#: 2026-11-05). ``rescue:intake`` marks a gripe that failed three mints —
#: rescue state, not dispatchable work (td574946 S1, ruling 10).
#: ``cluster:dark-factory`` is deliberately absent (gr591017): it is also
#: the cluster label humans, agents and ``gripe_triage`` put on every
#: engine design gripe, while the rescue-filed gripes it was meant to
#: hold never carry ``fix:code`` (``factory_rescue._file_sig_gripe``) —
#: holding it starved the factory's own engine fixes and guarded nothing.
HOLD_TAGS: tuple[str, ...] = (
    "fix:reto",
    "reto:ask",
    "disagreement",
    "flood",
    "hold:no-dispatch",
    "hold:no-autoclose",
    "rescue:intake",
)
#: STATUS values a gripe may carry to be dispatched.
DISPATCH_STATUSES: tuple[str, ...] = ("open", "triaged", "ready_for_fix")
#: ``meta.filed_by.client`` prefix of a Claude Code session.
AGENT_CLIENT_PREFIX = "claude-code/"
#: ``meta.filed_by.actor`` prefix of a human account
#: (:mod:`precis.acting_user`).
HUMAN_ACTOR_PREFIX = "user:"
#: Tag prefix of a release-waiver gripe (``release-waiver:r<N>``,
#: ``plans/red_waiver``) — a broken build: it skips the settle delay and
#: the filer-trust check, mints ahead of the lane slots, and its chain
#: claims in the release band. Honored only with ``meta.release_waiver``
#: too (a JSON object, not null), which the waiver writer alone sets.
WAIVER_TAG_PREFIX = "release-waiver:"
WAIVER_META_KEY = "release_waiver"
#: The predicate over ``refs r`` — module constants only, never row data.
WAIVER_SQL = todorows_tags.release_waiver_sql(
    tag_prefix=WAIVER_TAG_PREFIX, meta_key=WAIVER_META_KEY
)
#: Prefix of the dispatch-outcome comment a chain's moot drop leaves on
#: its gripe (``plan_dispatch._gripe_verdict_note``: ``moot: gr<N>
#: already fixed by <sha> — plan dropped (td<M>)``, gr759153).
MOOT_PREFIX = "moot:"
#: Prefix of a triage comment (``gripe_triage``'s ``triage: …`` or a
#: human's): a re-triage after a moot re-opens the gripe to dispatch.
TRIAGE_PREFIX = "triage:"
#: The predicate over ``refs r`` (gr759153): the gripe's newest ``moot:``
#: comment is newer than its newest ``triage:`` comment and its newest
#: STATUS stamp — the dispatcher's own chain already found the fix on
#: main and nobody has re-triaged or re-opened the gripe since. Two
#: ``%s`` parameters: ``MOOT_PREFIX + '%'`` then ``TRIAGE_PREFIX + '%'``.
MOOT_SINCE_TRIAGE_SQL = todorows_activity.moot_since_triage_sql()
#: Open tags marking a CI-signature gripe — what ``ci_watch._insert_gripe``
#: stamps on every gripe it files (``origin:ci-watch``, plus ``ci:nightly``
#: for a nightly red). The moot resolve and the moot guard apply to these
#: only (coordinator ruling, gr759153): a wrong ancestry-only close
#: self-corrects there — a later red nightly on a newer head re-reports or
#: re-files the signature — while on any other gripe it would close a real
#: report silently (their unverified moots ride ``plan_dispatch``'s
#: dispatch cooldown instead).
CI_SIGNATURE_TAGS: tuple[str, ...] = ("origin:ci-watch", "ci:nightly")
#: The predicate over ``refs r``: the gripe carries a
#: :data:`CI_SIGNATURE_TAGS` tag — module constants only, never row data.
CI_SIGNATURE_SQL = todorows_tags.ci_signature_sql(
    tag_values_sql=", ".join(f"'{t}'" for t in CI_SIGNATURE_TAGS)
)
#: Gripe ``meta`` key ``resolve_moot_gripes`` stamps when neither
#: GitHub nor the local repo could answer for the moot's sha: an ISO-8601
#: UTC time before which the sweep does not ask again.
MOOT_RECHECK_META = "moot_recheck_after"
#: The predicate over ``refs r``: no future :data:`MOOT_RECHECK_META`
#: stamp (a malformed one fails open toward the re-check).
MOOT_RECHECK_DUE_SQL = (
    f"CASE WHEN r.meta->>'{MOOT_RECHECK_META}' "
    "~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?Z$' "
    f"AND pg_input_is_valid(r.meta->>'{MOOT_RECHECK_META}', 'timestamptz') "
    f"THEN (r.meta->>'{MOOT_RECHECK_META}')::timestamptz <= now() ELSE TRUE END"
)

# ── copies of values from layers todocore may not import ──────────────────

#: ``precis.todo.TERMINAL_TODO_STATUSES``.
TERMINAL_TODO_STATUSES: frozenset[str] = frozenset({"done", "won't-do", "auto-timeout"})
#: ``precis.todo.BLOCKER_TERMINAL_STATUSES``.
BLOCKER_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"done", "won't-do", "auto-timeout", "wontfix", "abandoned"}
)
#: ``precis.todo.blocker_terminal_sql()``.
BLOCKER_TERMINAL_SQL = (
    "("
    + ", ".join(
        "'" + v.replace("'", "''") + "'" for v in sorted(BLOCKER_TERMINAL_STATUSES)
    )
    + ")"
)
#: ``precis.plans.todo_chain.FACTORY_BUILD_TAG``.
FACTORY_BUILD_TAG = "factory:build"
#: ``precis.workers.job_types.ci_watch.WORKER_PRINCIPAL``.
CI_WATCH_PRINCIPAL = "worker:ci_watch"
#: ``precis.workers.release_test_fixes.TEST_GRIPE_SQL``.
TEST_GRIPE_SQL = """
    r.meta->'filed_by'->>'principal' = 'worker:ci_watch'
    AND r.meta->'ci'->>'wf' = 'nightly'
    AND starts_with(r.meta->'ci'->>'sig', 'ci:check.yml:tests/')
    AND strpos(r.meta->'ci'->>'sig', '::') > 0
"""
#: gr761574: a non-terminal todo (alias ``t``) whose ``related-to`` edge
#: holds a gripe out of dispatch — a plan root (the chain test
#: ``_unlanded_chains`` uses), an open ask (``meta.ask``, the
#: coordinator route's and the stall sweep's), or a hand build: a live
#: ``claimed-by:`` lease or STATUS ``doing`` (``scripts/fleet-wave``
#: claims the todo and never moves the gripe), or a todo-factory build:
#: the source todo carries ``factory:build`` (:data:`FACTORY_BUILD_TAG`)
#: from mint until its chain closes, queued or running, while the chain
#: root is ``related-to`` the todo, not the gripe. ``%%`` because both users
#: run it with bound parameters; never NULL (a todo with no ``meta.ask``
#: reads FALSE), so ``plain_related_todos`` can negate it.
RELATED_HOLD_SQL = todorows_tree.related_work_in_flight_sql(
    factory_build_tag=FACTORY_BUILD_TAG
)


def queue_rules(ownership: Any, *, trust_all: bool) -> Rules:
    """The candidate read's constants and reservations, for the core reader.

    ``ownership`` is the release owner's reservation state
    (``release_test_fixes.Ownership``): ``pending_all`` and ``pending``.
    """
    return Rules(
        statuses=DISPATCH_STATUSES,
        fix_tags=FIX_CLASS_TAGS,
        hold_tags=HOLD_TAGS,
        min_age=timedelta(minutes=MIN_AGE_MINUTES),
        trust_all=trust_all,
        agent_client_prefix=AGENT_CLIENT_PREFIX,
        human_actor_prefix=HUMAN_ACTOR_PREFIX,
        ci_watch_principal=CI_WATCH_PRINCIPAL,
        elsewhere_projects=ELSEWHERE_PROJECTS,
        project_skip_prefix=PROJECT_SKIP_PREFIX,
        moot_prefix=MOOT_PREFIX,
        triage_prefix=TRIAGE_PREFIX,
        ci_signature_tags=CI_SIGNATURE_TAGS,
        waiver_prefix=WAIVER_TAG_PREFIX,
        waiver_key=WAIVER_META_KEY,
        pending_all=ownership.pending_all,
        pending_signatures=ownership.pending,
        blocker_terminal=BLOCKER_TERMINAL_STATUSES,
        terminal_todo=TERMINAL_TODO_STATUSES,
        factory_build_tag=FACTORY_BUILD_TAG,
    )


def old_dispatchable_rows(
    conn: Any,
    ownership: Any,
    *,
    trust_all: bool,
    limit: int,
    supported_projects: bool,
    waiver: bool | None,
) -> list[tuple[Any, ...]]:
    """The old-layout candidate read: ``(id, title, score, waiver)`` rows from
    the frozen tables. The ``scripts/todorows-diff`` check compares
    :func:`precis.todocore.gripe_queue.dispatchable` against it."""
    waiver_filter = {None: "TRUE", True: WAIVER_SQL, False: f"NOT {WAIVER_SQL}"}[waiver]
    return todorows_queues.dispatchable_gripes(
        conn,
        statuses=list(DISPATCH_STATUSES),
        pending_all=ownership.pending_all,
        pending_signatures=sorted(ownership.pending),
        fix_tags=list(FIX_CLASS_TAGS),
        min_age_minutes=MIN_AGE_MINUTES,
        trust_all=trust_all,
        agent_client_pattern=AGENT_CLIENT_PREFIX + "%",
        human_actor_pattern=HUMAN_ACTOR_PREFIX + "%",
        ci_watch_principal=CI_WATCH_PRINCIPAL,
        elsewhere_projects=sorted(ELSEWHERE_PROJECTS),
        unsupported_projects=not supported_projects,
        supported_projects=supported_projects,
        project_skip_pattern=PROJECT_SKIP_PREFIX + "%",
        hold_tags=list(HOLD_TAGS),
        moot_pattern=MOOT_PREFIX + "%",
        triage_pattern=TRIAGE_PREFIX + "%",
        terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
        limit=limit,
        score_sql=_dscore.score_sql(),
        waiver_sql=WAIVER_SQL,
        waiver_filter_sql=waiver_filter,
        test_gripe_sql=TEST_GRIPE_SQL,
        ci_signature_sql=CI_SIGNATURE_SQL,
        moot_since_triage_sql=MOOT_SINCE_TRIAGE_SQL,
        terminal_sql=BLOCKER_TERMINAL_SQL,
        related_hold_sql=RELATED_HOLD_SQL,
    )


def old_moot_rows(conn: Any, *, limit: int) -> list[tuple[Any, ...]]:
    """The old-layout moot candidate read: ``(gripe, newest moot comment)``."""
    return todorows_queues.moot_gripes_for_recheck(
        conn,
        moot_pattern=MOOT_PREFIX + "%",
        statuses=list(DISPATCH_STATUSES),
        triage_pattern=TRIAGE_PREFIX + "%",
        limit=limit,
        ci_signature_sql=CI_SIGNATURE_SQL,
        moot_since_triage_sql=MOOT_SINCE_TRIAGE_SQL,
        recheck_due_sql=MOOT_RECHECK_DUE_SQL,
    )
