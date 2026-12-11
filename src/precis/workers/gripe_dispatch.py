"""``gripe_dispatch`` — turn fixable gripes into ``gripe-fix-direct`` chains.

The dark factory's intake (`me692430`, td564019 cut
3; Reto 2026-11-04: "the codex chain should run indep of claude"): until
now a gripe reached a build lane only when someone typed
``put(kind='todo', mode='plan', args={'template': 'gripe-fix-direct',
'gripe_id': N})``. This scheduled pass mints that chain itself, bounded
by what the build lanes can take, so an agent-filed code gripe becomes a
codex build with no human and no Claude step in front.

Dark unless ``service_config`` lights ``gripe_dispatch`` for the calling
host (:func:`gripe_dispatch_enabled`, the ``gripe_triage`` gate shape:
an exact-host row beats ``*``; prio 0 or no row reads dark). Lighting it
is an enablement and rides Reto's go, not a code change.

Each fire:

* **Supply.** Unlanded chains = live plan roots ``related-to`` a gripe
  whose STATUS is not terminal **and whose build has not landed**: an
  ``op`` node of a :data:`_BUILD_OPS` type under the root, non-terminal,
  whose ``task_class`` resolves to ``code``. A chain parked on the
  sha-in-prod gate, on validate or on the non-blocking review holds no
  slot (gr584410). Only running jobs and explicit claims count as live
  in the census. Every doable node is queued, including builds waiting
  on file overlap; the executor skips held builds and takes the next
  job by score. Capacity is the free executor supply on live code-capable
  hosts, using the claim loop's caps and reservations. Mint up to
  ``factory.gripe_dispatch.queue_depth`` (default 2) queued builds per
  free slot, less already queued builds (gr702610). This bounds how much
  gripe text is frozen ahead of execution. Parked work costs no seat and
  is never thrown away by a timer (Reto 2026-11-16: "put a todo on the
  thing, park the branch, use the slot otherwise"), so the count of
  parked chains is no longer a brake: :data:`MAX_PARKED_KEY` (default
  :data:`DEFAULT_MAX_PARKED`, 500) is a last-resort backstop only — at
  it the pass mints nothing (release-waiver chains excepted) and logs
  why. What stops the factory is a *cause*: the breaker below.
* **Breaker** (:mod:`precis.plans.lane_breaker`, before minting). When the
  newest ``K`` (setting ``factory.gripe_dispatch.breaker_parks``, default
  5) ended builds on one lane — or one host — all failed of the same
  engine cause (the lane-auth allowlist, an HTTP 401/403, the router's
  quota/rate/budget/transport classes, ``failure_class=infra``, a host
  refusal) across at least two build nodes, ONE ask-user todo names the
  lane or host, the cause and the job ids, and new builds stop going to
  it: ``lanes.lane_backoffs`` holds it out of every lane pick and its
  host out of the claim. Every other lane and host keeps
  dispatching. Closing the ask resets the breaker.
* **Stall sweep** (:func:`sweep_stalled`, before minting). A parked chain
  whose whole plan has stalled — no node under the root is live (a build
  blocked-by a running review, or held behind another build's files, is
  waiting, not stalled), nothing has moved on any plan node
  (``updated_at``, tag stamps, jobs) for setting :data:`STALL_HOURS_KEY`
  hours (default 6) and no ask is open in the plan — is NOT closed. It
  gets ONE ask-user todo, ``td<root>: chain stalled <age> — resume, start
  over, or drop?``, blocking its build nodes, naming the state found and
  where the parked work is (``meta.parked``, ``plan_dispatch``'s park
  stamp: the host, the hub attempt ref — or the attempt folder when the
  push was withheld/failed, gr741695) if any. The open ask keeps the
  chain out of the sweep and out of dispatch; closing it re-arms the
  build (``plan_dispatch._step_rearm``: resume from the saved hub
  attempt, pinned to its host — or ``start over``, which drops the saved
  ref and rebuilds from the base); dropping it is closing the root
  ``won't-do``. The gripe's open tag ``chain-stalls:<n>``
  counts the asks. At most :data:`_STALL_BATCH` asks a pass.
* **Moot resolve** (:func:`resolve_moot_gripes`, first, gr759153). A
  build that finds its gripe's fix already on main drops the plan with
  ``moot: gr<N> already fixed by <sha> — plan dropped (td<M>)`` on the
  gripe and leaves it ``triaged``; the chain's root closes, so the
  live-todo exclusion below no longer holds it. Each pass, a
  CI-signature gripe (:data:`CI_SIGNATURE_TAGS`: ``origin:ci-watch`` or
  ``ci:nightly``) in a dispatchable status whose newest ``moot:`` postdates
  its last triage or status change, and whose sha is verified on main
  (GitHub compare, else the fix repo's ``origin/main``), gets
  ``resolved: <sha9> (main, release pending) — moot: already fixed
  (td<M>)`` and ``STATUS:auto_verify`` through the land's own writer; an
  unverified sha is left as it is (the candidate read still skips it),
  and one neither source answered for waits an hour
  (``meta.moot_recheck_after``). Only CI signatures: a wrong
  ancestry-only close self-corrects there (a later red nightly on a
  newer head reports again), on any other gripe it would close a real
  report silently. At most :data:`_MOOT_SWEEP_BATCH` gripes a pass.
* **Candidates** (:func:`candidates`): live gripes with STATUS ``open``,
  ``triaged``, or ``ready_for_fix``, tagged any of :data:`FIX_CLASS_TAGS` (``fix:code``,
  ``fix:skill``, ``fix:docs``, ``fix:web``, ``fix:mcp``; Reto
  2026-11-10), waiting :data:`_MIN_AGE_MINUTES`
  since the latest ``STATUS:triaged`` or fix-class attachment (filing
  time only if neither timestamp is known), with no open ``blocked-by``
  target of any kind — a todo or gripe blocker that has not reached a
  blocker-terminal STATUS holds the gripe out of dispatch, and it
  returns once the blocker closes (gr656970) —, not held by live work
  on them (a live plan root ``related-to`` them: a chain, hand-minted or
  ours, already exists; an open ask todo, ``meta.ask``, ``related-to``
  them; a hand build ``related-to`` them, a todo with a live
  ``claimed-by:`` lease or STATUS ``doing`` — ``scripts/fleet-wave``
  claims the todo and never moves the gripe; a todo-factory build
  ``related-to`` them, a source todo tagged ``factory:build``; or a
  live todo linked ``fixes`` them, the gripe's hand work item, which
  holds with no expiry — a stale ``fixes`` todo is released by closing
  it. A plain ``related-to`` from any other todo, such as a follow-up
  note, an umbrella listing its slices or a closed chain's review node,
  does not hold the gripe, gr761574; a linked todo carrying a terminal
  STATUS is closed work and never holds it, gr609044), no live
  ``meta.dispatch_cooldown_until`` stamp (``plan_dispatch``'s moot close
  writes it when a ``moot:`` drop could not resolve the gripe, so an
  unproven claim pauses the re-mint loop instead of feeding it,
  gr759153), on a CI-signature gripe no ``moot:`` comment newer than
  both the newest ``triage:`` comment and the newest STATUS stamp (the
  gripe's own chain already
  found it fixed and nobody re-triaged or re-opened it since — a
  re-triage makes it eligible again, gr759153), none
  of the hold tags (``fix:reto``, ``reto:ask``, ``disagreement``,
  ``flood``, ``hold:no-dispatch``, ``hold:no-autoclose``,
  ``rescue:intake``), and the **filer-trust rule** below.
* **Filer trust** (setting :data:`TRUST_KEY` = ``factory.gripe_trust``).
  ``all`` (the default) skips the filer check: every filer is trusted
  (Reto 2026-11-10: "This is a legacy issue, they are all trusted for
  now, let them go. We turn on more serious trust in a bit."); the hold
  tags, the live-linked-todo check, the age floor and the lane capacity
  still apply. ``filer`` restores BUILDER's condition (2026-11-04): only
  a gripe **filed by a Claude Code client or a human account, or
  machine-filed with a ``ci.sig``** is a candidate, because the gripe
  text rides the build body verbatim and lands on main with no triage in
  front, so a reader-intake or worker-filed gripe never reaches a lane by
  this door. ``meta.filed_by`` carries the stamp
  (:mod:`precis.filing_origin`); under ``filer`` a gripe without one is
  skipped. An unrecognised value reads as ``filer`` (fail closed). The
  ``ci.sig`` exception is the ci_watch door: a gripe carrying
  ``meta.ci.sig`` and the worker stamp ``filed_by.principal =
  worker:ci_watch`` is machine-filed from the repo's own CI output about
  its own code — not reader intake — so the untrusted-text exclusion
  does not apply. The principal key is the door, not the client: a
  stdio ``precis serve`` client (an agent host's spawned server, a
  container's local serve) gets no bound principal, so every write of
  its run falls through to ``worker:<PRECIS_CURRENT_SOURCE|cli>`` —
  only the ``job_inproc`` tick's own bound source
  (``executors/job_inproc.py`` sets ``tick_context(source = spec.name)``)
  lands :data:`precis.workers.job_types.ci_watch.WORKER_PRINCIPAL`, the
  one constant both sides name. Order: ``dispatch_score`` (higher is
  hotter, :mod:`precis.utils.dispatch_score`, gr604593) then oldest.
  No ``project:`` tag may name a project in :data:`_ELSEWHERE_PROJECTS`
  (autocatpath, or its legacy spelling catpath: another repository); any
  other value, or none, is this repository. Those gripes receive one skip comment and consume no
  build slots: the factory cannot land their code. A gripe skipped earlier
  is picked once its project leaves that set (the skip comment only
  limits the note, never the pick).
* **Release-waiver gripes** (tag :data:`WAIVER_TAG_PREFIX`
  ``release-waiver:r<N>`` plus ``meta.release_waiver``, filed by
  :mod:`precis.plans.red_waiver` when the release gate deployed past a
  known-red test — Reto 2026-11-10: "treated as a broken build") are
  picked ahead of the rest: no :data:`_MIN_AGE_MINUTES` settle delay, no
  filer-trust check, minted before — and not counted against — the lane
  slots, and the chain root carries ``meta.claim_band = release`` so its
  build and land jobs claim at the release legs' class
  (``executors/_common._CLASS_RANK_CASE``), ahead of ordinary builds.
  The hold tags and a live linked todo still apply.
* **Coordinator route** (gr645163, Reto 2026-11-12 "escalate to next
  model"): a picked gripe whose report asks to write a deny path or is
  prod-graph only mints no chain — work no builder lane may write skips
  the builders (:mod:`precis.plans.route`, the same classifier
  ``plan_dispatch._step_dispatch`` runs on each todo's brief; a bare
  mention of a deny path does not route, gr685970). One
  ``ask-coordinator`` ask carries the report for the coordinator — the
  ruling's "with the diff/brief attached" — and the gripe holds
  ``hold:no-dispatch``; removing the tag returns it to dispatch. A
  gripe tagged :data:`ROUTE_BUILDER_TAG` (``route:builder``) skips the
  deny-path leg of the route — the coordinator's read-the-report
  override for an incidental mention; a graph-only report still routes,
  and the mint/write gates downstream still refuse a build that
  actually writes a deny path (gr645524).
* **Mint** through :func:`precis.plans.templates.mint_gripe_fix_direct`
  (unpinned: the build picks its cheapest fitting free lane at claim)
  and one ``dispatch:`` comment on the gripe naming the root. The
  ``related-to`` link the template writes is the idempotency marker: a
  re-fire sees the gripe linked and skips it, so a doubled tick
  converges. The pick's ``blocked-by`` read re-runs at each mint — a
  blocker linked between the candidate query and the mint holds the
  chain back (gr656970) — and again on the queued build's claim, which
  follows the ``related-to`` edge back to the gripe
  (:func:`precis.workers.executors._common.build_blocked_holds`).

The pass bills no model call and holds no transaction across the mint
(each mint is the template's own transaction).

**On core.** With gripe, todo and ``PRECIS_JOB_RUN=1`` all selected the pass
runs on the copied layout and touches no old table: candidates come from
:func:`precis.todocore.gripe_queue.dispatchable`, queue supply from
``job.run``, the mint, comments, asks and stall tags through ``Content``.
Any one of the three selected without the others raises
:class:`LayoutMismatch` naming the missing ones, before the pass reads
anything. :func:`mint_once` is the one mint (the pass and ``core_gripe_run``
share it): under a per-gripe advisory lock it refuses a gripe that already
has work in flight (:func:`precis.todocore.gripe_queue.holders`). Not yet on
core: the lane breaker (it reads ended old job rows) is skipped on
``job.run`` with an info line.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp_dispatch_pg import Content

from precis import jobapi
from precis import settings as psettings
from precis.jobrows.live import factory as jobrow_live
from precis.jobrun import Where
from precis.plans import governs as _governs
from precis.plans import lane_breaker as _lane_breaker
from precis.plans import lanes as _lanes
from precis.plans import route as _route
from precis.plans.nodes import finish_mint
from precis.plans.templates import gripe_report_texts, mint_gripe_fix_direct
from precis.plans.todo_chain import FACTORY_BUILD_TAG, SOURCE_TODO_KEY
from precis.principal import worker_comment_meta
from precis.store import Store
from precis.store.advisory import try_xact_advisory_lock
from precis.store.types import TODO_BODY_KIND, ChunkInsert, Tag
from precis.todo import (
    TERMINAL_TODO_STATUSES,
)
from precis.todo.blocked import dispatch_blocked_by
from precis.todo.guards import check_ask_meta
from precis.todocore import comments as todocore_comments
from precis.todocore import gripe_queue as todocore_gripe_queue
from precis.todocore import gripe_rules
from precis.todocore import plan as todocore_plan
from precis.todocore import read as todocore_read
from precis.todocore import status as todocore_status
from precis.todocore import tags as todocore_tags
from precis.todocore import verify as todocore_verify
from precis.todocore import write as todocore_write
from precis.todorows import body as todorows_body
from precis.todorows import data as todorows_data
from precis.todorows import locks as todorows_locks
from precis.todorows import queues as todorows_queues
from precis.todorows import tags as todorows_tags
from precis.todorows import tree as todorows_tree
from precis.utils import dispatch_score as _dscore
from precis.utils.hostname import host_name
from precis.workers.job_types import _slice_ws
from precis.workers.runner import BatchResult, inner_result_payload
from precis.workers.service_config import ALL_HOSTS, ServiceConfigResolver

log = logging.getLogger(__name__)

SERVICE_NAME = "gripe_dispatch"
# The candidate read's constants live in ``precis.todocore.gripe_rules``,
# below this worker so the todorows-diff checks can read them too.
_MIN_AGE_MINUTES = gripe_rules.MIN_AGE_MINUTES
_ELSEWHERE_PROJECTS: frozenset[str] = gripe_rules.ELSEWHERE_PROJECTS
_PROJECT_SKIP_PREFIX = gripe_rules.PROJECT_SKIP_PREFIX
FIX_CLASS_TAGS: tuple[str, ...] = gripe_rules.FIX_CLASS_TAGS
#: Task class the chain's build carries (templates leave it unset → code).
#: Every :data:`FIX_CLASS_TAGS` class mints it: a ``docs`` class fits only
#: the kimi lane (and ``*`` lanes), while a ``code`` build fits every
#: code lane (devin, kimi, claude-sub), so mapping fix:docs/fix:skill to
#: ``docs`` would narrow capacity and starve them. Slot supply and
#: demand stay on the one class.
_BUILD_TASK_CLASS = "code"
#: ``meta.op`` types whose live node holds a build slot — the slice run
#: itself and its land (gr584410). The chain tail — the ``sha-in-prod``
#: gate, the ``validate``-classed validate, the ``generate`` reviewer —
#: carries none of these ops or a non-code ``task_class``, so a chain
#: that has landed stops holding a slot while it waits on them.
_BUILD_OPS: tuple[str, ...] = ("run_slice", "land_slice")
HOLD_TAGS: tuple[str, ...] = gripe_rules.HOLD_TAGS
_DISPATCH_STATUSES: tuple[str, ...] = gripe_rules.DISPATCH_STATUSES
#: Plan-root STATUS values that no longer hold a lane slot.
_TERMINAL_STATUSES: tuple[str, ...] = ("done", "won't-do")
_AGENT_CLIENT_PREFIX = gripe_rules.AGENT_CLIENT_PREFIX
_HUMAN_ACTOR_PREFIX = gripe_rules.HUMAN_ACTOR_PREFIX
WAIVER_TAG_PREFIX = gripe_rules.WAIVER_TAG_PREFIX
_WAIVER_META_KEY = gripe_rules.WAIVER_META_KEY
_WAIVER_SQL = gripe_rules.WAIVER_SQL
#: Waiver gripes minted per fire, over and above the lane slots.
_WAIVER_BATCH = 5
#: Open tag a coordinator sets on a gripe after reading its report
#: (gr685970): the deny-path mention is incidental — the gripe skips
#: the deny-path coordinator route and mints its chain. It is NOT a
#: hold: it must stay out of :data:`HOLD_TAGS` so the gripe remains a
#: candidate. The mint/write gates downstream still refuse a build that
#: actually writes a deny path (gr645524).
ROUTE_BUILDER_TAG = "route:builder"
#: Registry key of the filer-trust switch (:func:`gripe_trust`).
TRUST_KEY = "factory.gripe_trust"
#: ``factory.gripe_trust`` values: ``all`` skips the filer check,
#: ``filer`` keeps the Claude Code / human / ``ci.sig`` rule.
TRUST_ALL = "all"
TRUST_FILER = "filer"
#: Registry key and default of the parked-chain backstop
#: (:func:`max_parked`): no longer a brake on ordinary pile-ups (parked
#: work costs no seat), only the last resort against a runaway.
MAX_PARKED_KEY = "factory.gripe_dispatch.max_parked"
DEFAULT_MAX_PARKED = 500
#: Registry key and default of the stall window (:func:`stall_hours`).
STALL_HOURS_KEY = "factory.gripe_dispatch.stall_hours"
DEFAULT_STALL_HOURS = 6
#: Stalled chains asked about per pass.
_STALL_BATCH = 10
#: Open tag counting the asks a gripe's stalled chains raised
#: (``chain-stalls:<n>``). It only counts: the open ask itself keeps the
#: chain out of dispatch and the sweep.
STALL_TAG_PREFIX = "chain-stalls:"
#: Options of the stall ask: resume re-arms the build on its saved branch,
#: ``start over`` drops the branch and rebuilds from the base, drop is
#: closing the root ``won't-do``.
_STALL_OPTIONS = ["resume", "start over", "drop"]
#: Gripe ``meta`` key ``plan_dispatch``'s moot close stamps when an
#: unverified ``moot:`` drops a gripe's plan without resolving it
#: (gr759153): an ISO-8601 UTC timestamp the candidate read honours —
#: a claim the tick could not prove pauses the re-mint loop instead of
#: feeding it. Written by :func:`plan_dispatch._cool_moot_gripe`.
DISPATCH_COOLDOWN_META = "dispatch_cooldown_until"
#: Registry key and default of the moot-drop dispatch cooldown
#: (:func:`moot_cooldown_hours`).
MOOT_COOLDOWN_KEY = "factory.gripe_dispatch.moot_cooldown_hours"
DEFAULT_MOOT_COOLDOWN_HOURS = 6
_MOOT_PREFIX = gripe_rules.MOOT_PREFIX
_TRIAGE_PREFIX = gripe_rules.TRIAGE_PREFIX
#: The sha a ``moot:`` comment names as the fix already on main. Read by
#: :func:`resolve_moot_gripes` and by ``ci_watch`` (its stale-run check).
MOOT_FIXED_RE = re.compile(
    r"^moot:.*?\balready fixed (?:by|in) ([0-9a-f]{7,40})\b",
    re.IGNORECASE | re.MULTILINE,
)
#: The ``(td<M>)`` tail naming the chain node whose moot dropped the plan.
_MOOT_TODO_RE = re.compile(r"\(td(\d+)\)\s*$")
_MOOT_GRIPE_RE = re.compile(r"\bgr(\d+)\b", re.IGNORECASE)
#: Moot gripes the resolve sweep reads per pass.
_MOOT_SWEEP_BATCH = 50
_MOOT_SINCE_TRIAGE_SQL = gripe_rules.MOOT_SINCE_TRIAGE_SQL
CI_SIGNATURE_TAGS: tuple[str, ...] = gripe_rules.CI_SIGNATURE_TAGS
_CI_SIGNATURE_SQL = gripe_rules.CI_SIGNATURE_SQL
MOOT_RECHECK_META = gripe_rules.MOOT_RECHECK_META
_MOOT_RECHECK_HOURS = 1
_MOOT_RECHECK_DUE_SQL = gripe_rules.MOOT_RECHECK_DUE_SQL


def gripe_trust(store: Store) -> str:
    """The resolved ``factory.gripe_trust`` mode: :data:`TRUST_ALL` (the
    registry default) or :data:`TRUST_FILER`. An unrecognised stored
    value reads as ``filer`` — a typo tightens the rule, never loosens it."""
    raw = psettings.get_str(TRUST_KEY, store=store)
    mode = (raw or TRUST_ALL).strip().lower()
    if mode in (TRUST_ALL, TRUST_FILER):
        return mode
    log.warning(
        "gripe_dispatch: %s=%r unrecognised; using %r", TRUST_KEY, raw, TRUST_FILER
    )
    return TRUST_FILER


def gripe_dispatch_enabled(
    store: Store, *, conn: Any = None, host: str | None = None
) -> bool:
    """True iff ``service_config`` lights ``gripe_dispatch`` for ``host``
    (default: this host): exact-host row over ``*``, prio 0 or no row
    reads dark. Never raises: a blip reads as dark."""
    h = host or host_name()
    try:
        if conn is None:
            return ServiceConfigResolver(store, h).enabled(
                SERVICE_NAME, default_on=False
            )
        row = conn.execute(
            "SELECT prio FROM service_config "
            "WHERE service = %s AND host IN (%s, %s) "
            "ORDER BY (host = %s) DESC LIMIT 1",
            (SERVICE_NAME, h, ALL_HOSTS, h),
        ).fetchone()
        return bool(row) and int(row[0]) > 0
    except Exception:
        log.warning("gripe_dispatch: service_config lookup failed", exc_info=True)
        return False


@dataclass(frozen=True, slots=True)
class DispatchPick:
    gripe_id: int
    title: str
    score: float
    #: A release-waiver gripe (:data:`WAIVER_TAG_PREFIX`).
    waiver: bool = False


def lane_capacity(
    store: Store | None, lanes: tuple[_lanes.Lane, ...] | None = None
) -> int:
    """Summed cap of the enabled lanes that fit the build's task class —
    no longer the minting capacity (free executor slots are:
    :func:`build_queue_supply`); kept for diagnostics —
    less a lane the breaker holds out (:mod:`precis.plans.lane_breaker`:
    its newest builds all died of one engine cause and an ask is open)."""
    table = _lanes.load_lanes(store) if lanes is None else lanes
    held = _lane_breaker.tripped_lanes(store) if store is not None else set()
    return sum(
        ln.cap
        for ln in table
        if ln.enabled and ln.fits(_BUILD_TASK_CLASS) and ln.name not in held
    )


@dataclass(frozen=True, slots=True)
class Chain:
    """A live plan root ``related-to`` a gripe, or to the source todo its
    ``meta.source_todo`` names, whose build is unlanded."""

    root_id: int
    #: Source gripes; empty for a todo chain.
    gripe_ids: tuple[int, ...]
    #: Non-terminal :data:`_BUILD_OPS` nodes of the chain (task class code).
    build_ids: tuple[int, ...]
    #: Some build node is live (:func:`precis.workers.job_types.
    #: plan_dispatch.live_nodes`): a running job or an explicit claim. A
    #: queued, undispatched or file-overlap-held build is not live; it
    #: counts as parked in the census (:data:`MAX_PARKED_KEY`).
    live: bool
    #: Every todo of the plan (tagged ``plan:<root>``, root included).
    plan_ids: tuple[int, ...] = ()
    #: Some node anywhere in the plan is live or waiting in the
    #: file-overlap hold (:func:`plan_dispatch.live_and_held_nodes`): the
    #: chain is moving, whatever its build is doing. A build whose source
    #: todo holds it for anything but an open blocker is not waiting: no
    #: dispatch or claim can pick it up, so it neither lives nor holds.
    plan_live: bool = True
    #: Source todos (:data:`~precis.plans.todo_chain.SOURCE_TODO_KEY`);
    #: empty for a gripe chain.
    todo_ids: tuple[int, ...] = ()


def _plan_nodes(store: Store, roots: list[int]) -> dict[int, tuple[int, ...]]:
    """``{root: every live todo tagged plan:<root>}``."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("todo"):
            content = todocore_read.reader(conn)
            return {
                root: tuple(row.id for row in todocore_plan.members(content, root))
                for root in roots
            }
        rows = todorows_tree.live_plan_nodes(conn, root_ids=roots)
    out: dict[int, list[int]] = {}
    for root, node in rows:
        out.setdefault(int(root), []).append(int(node))
    return {k: tuple(v) for k, v in out.items()}


def _unlanded_chains(
    store: Store,
) -> list[tuple[int, tuple[int, ...], tuple[int, ...], tuple[int, ...]]]:
    """``(root, gripes, todos, build nodes)`` of every live plan root
    ``related-to`` a gripe — or ``related-to`` the todo its
    ``meta.source_todo`` names; a link to any other todo makes no chain —
    with its non-terminal build nodes.

    A chain is unlanded while an ``op`` node of a :data:`_BUILD_OPS` type
    under the root (every plan node carries the ``plan:<root>`` tag)
    whose ``meta.task_class`` resolves to :data:`_BUILD_TASK_CLASS` —
    unset reads ``code``, as ``plan_dispatch`` resolves it — has a
    STATUS that is not terminal. Once the build has landed the chain
    tail (gate, validate, review) may run on for hours without holding
    a lane slot (gr584410)."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("todo"):
            rows = todocore_plan.targets_and_builds(
                todocore_read.reader(conn),
                build_ops=list(_BUILD_OPS),
                build_task_class=_BUILD_TASK_CLASS,
                terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
                source_todo_key=SOURCE_TODO_KEY,
                terminal_statuses=list(_TERMINAL_STATUSES),
            )
            if any(row[1] for row in rows) and not todocore_read.on_core("gripe"):
                raise RuntimeError("open build roots need the gripe core gate")
        else:
            if todocore_read.on_core("gripe"):
                raise RuntimeError("open build roots for core gripes need core todos")
            rows = todorows_tree.live_plan_targets_and_builds(
                conn,
                build_ops=list(_BUILD_OPS),
                build_task_class=_BUILD_TASK_CLASS,
                terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
                source_todo_key=SOURCE_TODO_KEY,
                terminal_statuses=list(_TERMINAL_STATUSES),
            )
    return [
        (
            int(r[0]),
            tuple(int(x) for x in r[1]),
            tuple(int(x) for x in r[2]),
            tuple(int(x) for x in r[3]),
        )
        for r in rows
        if r[3]
    ]


def open_build_roots(store: Store, gripe_ids: Any) -> dict[int, list[int]]:
    """``{gripe_id: [chain root ids, sorted]}`` for the named gripes — each
    gripe with a live plan root ``related-to`` it whose build has not
    landed (:func:`_unlanded_chains`' predicate, the factory's own
    in-flight definition). scripts/ship's land-notify asks before writing
    ``resolved:`` on a subject-named gripe: an open build means the land
    is at most a partial hand part of the fix, so the gripe keeps its
    status (gr686283)."""
    wanted = {int(g) for g in gripe_ids}
    if not wanted:
        return {}
    out: dict[int, list[int]] = {}
    for root, gids, _todos, _builds in _unlanded_chains(store):
        for gid in gids:
            if gid in wanted:
                out.setdefault(gid, []).append(root)
    return {gid: sorted(roots) for gid, roots in out.items()}


def chains(store: Store) -> list[Chain]:
    """Every unlanded chain, marked running or waiting/parked.

    A load failure conservatively reads every chain live. Queue supply is
    counted separately, so a waiting chain never consumes an executor slot.
    """
    rows = _unlanded_chains(store)
    if not rows:
        return []
    from precis.workers.executors._common import (
        source_gripe_holds,
        source_todo_holds,
    )
    from precis.workers.job_types.plan_dispatch import live_and_held_nodes

    roots = [r[0] for r in rows]
    try:
        live, held = live_and_held_nodes(store, roots)
        plans = _plan_nodes(store, roots)
        with store.pool.connection() as conn:
            all_builds = [b for _, _, _, builds in rows for b in builds]
            # Only an open blocker reads a todo chain as moving: a
            # withdrawn tag, hold tag or terminal source is a stall.
            blocker_holds = source_todo_holds(conn, all_builds, blockers_only=True)
            sequencing = {
                **blocker_holds,
                **source_gripe_holds(conn, all_builds),
            }
            todo_holds = source_todo_holds(conn, all_builds)
    except Exception:
        log.warning(
            "gripe_dispatch: build liveness read failed; counting every chain live",
            exc_info=True,
        )
        live = {b for r in rows for b in r[3]}
        held = set()
        blocker_holds = {}
        todo_holds = {}
        sequencing = {}
        plans = {}
    # An open jobless or queued build whose source todo holds it for
    # anything but an open blocker cannot be dispatched or claimed, so it
    # is not moving: the chain parks and reaches the stalled sweep.
    held -= set(todo_holds) - set(blocker_holds)
    return [
        Chain(
            root,
            gids,
            builds,
            bool(live & set(builds)),
            plans.get(root, ()),
            # No plan read means no evidence of a stall: read it moving.
            # A source-gripe hold, or a source-todo open blocker, also
            # protects parked and jobless builds.
            root not in plans
            or bool((live | held) & set(plans[root]))
            or any(b in sequencing for b in builds),
            tids,
        )
        for root, gids, tids, builds in rows
    ]


def open_chain_count(store: Store) -> int:
    """Gripe chains holding a build slot: unlanded chains with a source
    gripe whose build is live. Todo chains are counted apart: they never
    gate the gripe pass.

    A parked build (``ask-user``, ``waiting-for:*``, ``child-failed:*``,
    paused, blocked, file-overlap held, claim-less and job-less) holds no
    slot — its branch is saved and :func:`sweep_stalled` asks about it
    once the plan has stood still (gr687946)."""
    return sum(1 for c in chains(store) if c.gripe_ids and c.live)


def parked_chain_count(store: Store) -> int:
    """Unlanded gripe chains whose build is not live."""
    return sum(1 for c in chains(store) if c.gripe_ids and not c.live)


def max_parked(store: Store) -> int:
    """``factory.gripe_dispatch.max_parked`` — the last-resort backstop on
    parked chains; unset or below 1 reads :data:`DEFAULT_MAX_PARKED`."""
    raw = psettings.get_int(MAX_PARKED_KEY, store=store)
    return raw if raw is not None and raw >= 1 else DEFAULT_MAX_PARKED


def stall_hours(store: Store) -> int:
    """``factory.gripe_dispatch.stall_hours``; unset or below 1 reads
    :data:`DEFAULT_STALL_HOURS`."""
    raw = psettings.get_int(STALL_HOURS_KEY, store=store)
    return raw if raw is not None and raw >= 1 else DEFAULT_STALL_HOURS


def moot_cooldown_hours(store: Store) -> int:
    """``factory.gripe_dispatch.moot_cooldown_hours`` — the dispatch
    cooldown a moot drop that could not resolve its gripe stamps
    (:data:`DISPATCH_COOLDOWN_META`, gr759153); unset or negative reads
    :data:`DEFAULT_MOOT_COOLDOWN_HOURS`, 0 disables the cooldown."""
    raw = psettings.get_int(MOOT_COOLDOWN_KEY, store=store)
    return raw if raw is not None and raw >= 0 else DEFAULT_MOOT_COOLDOWN_HOURS


def _sha_on_main(store: Store, sha: str) -> bool | None:
    """Whether ``sha`` is an ancestor of main: GitHub's compare API first
    (prod workers have no checkout, :func:`precis.plans.gates._github_ancestor`),
    whose ``True``/``False`` is the verdict; on no answer, the fix repo's
    ``origin/main`` without a fetch
    (:func:`precis.workers.factory_rescue._sha_on_main`), whose ``True``
    is. Neither answering is ``None`` — the gripe is left as it is and
    the sweep waits :data:`_MOOT_RECHECK_HOURS` before asking again."""
    from precis.plans import gates as _gates

    verdict = _gates._github_ancestor(store, sha, "main")
    if verdict is not None:
        return verdict
    from precis.workers import factory_rescue as _rescue

    return True if _rescue._sha_on_main(sha, fetch=False) else None


def _sha_on_main_cached(sha: str) -> bool | None:
    """Read-only ancestry check for preview mode: consults only the in-process
    GitHub ancestor cache and the local repo's ``origin/main`` (no fetch, no
    HTTP, and no ``external_rate_limits`` token update)."""
    from precis.plans import gates as _gates

    verdict = _gates._ANCESTOR_CACHE.get((sha, "main"))
    if verdict is not None:
        return verdict
    from precis.workers import factory_rescue as _rescue

    return True if _rescue._sha_on_main(sha, fetch=False) else None


def resolve_moot_gripes(
    store: Store,
    *,
    dry_run: bool = False,
    unverified: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve the gripes a dispatched chain already found fixed (gr759153).

    A CI-signature gripe (:data:`CI_SIGNATURE_TAGS`) in a dispatchable status
    whose newest ``moot:`` comment is newer than its last triage or
    status change (:data:`_MOOT_SINCE_TRIAGE_SQL`) and names ``already
    fixed by <sha>`` for this gripe gets, when the sha is verified on
    main (:func:`_sha_on_main`), ``resolved:
    <sha9> (main, release pending) — moot: already fixed (td<M>)`` and
    ``STATUS:auto_verify`` (on core via :func:`precis.todocore.verify.move`
    so the moot predicate re-check and the write share one locked
    transaction; off core via ``land_slice._resolve_gripe``);
    ``gripe_validate`` closes it once the sha is
    on prod. An unverified sha, a moot naming another gripe, or a gripe
    tagged ``hold:no-autoclose`` is left alone — the candidate read still
    keeps it out of dispatch. A sha neither GitHub nor the local repo
    answered for stamps :data:`MOOT_RECHECK_META` an hour out, and the
    sweep skips the gripe until then. In ``dry_run=True`` mode only cached or
    local ancestry evidence is consulted (never GitHub / ``with_backoff``),
    and gripes needing a live lookup are appended to ``unverified`` if given.
    Any other gripe is never read here: ancestry alone may close only a CI
    signature. One gripe's failure never stops the pass. Returns ``{gripe,
    sha}`` per resolved gripe."""
    from precis.workers.job_types import land_slice as _ls

    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            rows: list[Any] = todocore_gripe_queue.moot_candidates(
                todocore_read.reader(conn),
                _queue_rules(_ownership(store), trust_all=True),
                recheck_key=MOOT_RECHECK_META,
                limit=_MOOT_SWEEP_BATCH,
            )
        else:
            rows = gripe_rules.old_moot_rows(conn, limit=_MOOT_SWEEP_BATCH)
    resolved: list[dict[str, Any]] = []
    for gid_raw, text_raw in rows:
        gid, text = int(gid_raw), str(text_raw or "")
        m = MOOT_FIXED_RE.search(text)
        if m is None:
            continue
        named = _MOOT_GRIPE_RE.search(text)
        if named is not None and int(named.group(1)) != gid:
            continue
        sha = m.group(1).lower()
        try:
            verdict = _sha_on_main_cached(sha) if dry_run else _sha_on_main(store, sha)
            if verdict is None:
                if dry_run:
                    if unverified is not None:
                        unverified.append({"gripe": gid, "sha": sha[:9]})
                    continue
                until = datetime.now(UTC) + timedelta(hours=_MOOT_RECHECK_HOURS)
                if _stamp_gripe_if_moot(
                    store,
                    gid,
                    text,
                    {MOOT_RECHECK_META: until.isoformat().replace("+00:00", "Z")},
                ):
                    log.info(
                        "gripe_dispatch: gr%d moot sha %s unanswered — recheck after %s",
                        gid,
                        sha[:9],
                        until.isoformat(),
                    )
                else:
                    log.info(
                        "gripe_dispatch: gr%d is no longer the moot candidate read "
                        "— left as it stands",
                        gid,
                    )
                continue
            if not verdict:
                log.info(
                    "gripe_dispatch: gr%d moot names %s, not verified on main — left",
                    gid,
                    sha[:9],
                )
                continue
            if dry_run:
                resolved.append({"gripe": gid, "sha": sha[:9]})
                continue
            td = _MOOT_TODO_RE.search(text)
            detail = "moot: already fixed" + (f" (td{td.group(1)})" if td else "")
            if todocore_read.on_core("gripe"):
                if _resolve_moot_on_core(store, gid, sha, detail, text):
                    resolved.append({"gripe": gid, "sha": sha[:9]})
                else:
                    log.info(
                        "gripe_dispatch: gr%d is no longer the moot candidate read "
                        "— left as it stands",
                        gid,
                    )
                continue
            did = _ls._resolve_gripe(store, gid, sha, detail, status="auto_verify")
        except Exception:
            log.warning(
                "gripe_dispatch: moot resolve of gr%d failed", gid, exc_info=True
            )
            continue
        if "STATUS:auto_verify" in did:
            resolved.append({"gripe": gid, "sha": sha[:9]})
    return resolved


def _resolve_moot_on_core(
    store: Store, gripe_id: int, sha: str, detail: str, text: str
) -> bool:
    """On core, re-check the full moot predicate and write ``resolved:`` and
    ``STATUS:auto_verify`` inside one locked ``todocore.verify.move``
    transaction."""
    rules = _queue_rules(_ownership(store), trust_all=True)
    comment = f"resolved: {sha[:9]} (main, release pending) — {detail}"

    def _compose(content: Content) -> str | None:
        if not todocore_gripe_queue.still_moot(
            content,
            gripe_id,
            rules,
            recheck_key=MOOT_RECHECK_META,
            text=text,
        ):
            return None
        return comment

    with store.pool.connection() as conn:
        outcome = todocore_verify.move(
            conn,
            gripe_id,
            _compose,
            "auto_verify",
            only_from=rules.statuses,
        )
    return outcome == "moved"


def _stamp_gripe_if_moot(
    store: Store, gripe_id: int, text: str, values: dict[str, Any]
) -> bool:
    """Merge ``values`` into the gripe's metadata; on core, re-check the
    moot predicate and write inside the same locked transaction."""
    if not todocore_read.on_core("gripe"):
        store.stamp_ref_meta(gripe_id, values)
        return True
    rules = _queue_rules(_ownership(store), trust_all=True)
    with store.pool.connection() as conn, conn.transaction():
        content = todocore_read.reader(conn)
        if not todocore_verify.is_live(content, gripe_id):
            return False
        content.lock([gripe_id], wait=True)
        if not todocore_gripe_queue.still_moot(
            content,
            gripe_id,
            rules,
            recheck_key=MOOT_RECHECK_META,
            text=text,
        ):
            return False
        todocore_write.stamp(content, gripe_id, values)
    return True


def _idle_hours(store: Store, node_ids: tuple[int, ...]) -> float:
    """Hours since anything moved on ``node_ids`` (the whole plan): a
    node's ``updated_at``, any tag stamp on it (a STATUS or hold tag), or
    a job under it."""
    return plan_idle_hours(store, list(node_ids))


def plan_idle_hours(store: Store, node_ids: list[int]) -> float:
    """Hours since the nodes, their tags or their jobs last moved: on
    ``job.run`` the runs parented on the nodes, else the old job rows."""
    with store.pool.connection() as conn:
        if jobapi.on_run():
            runs = jobapi.runs(conn, Where(parent=node_ids))
            return todocore_gripe_queue.idle_hours(
                todocore_read.reader(conn),
                node_ids,
                [
                    t
                    for r in runs
                    for t in (r.created_at, r.claimed_at, r.started_at, r.finished_at)
                ],
            )
        row = jobrow_live.plan_idle_hours(conn, node_ids=node_ids)
    return float(row[0]) if row and row[0] is not None else 0.0


def _open_ask(store: Store, root_id: int) -> bool:
    """A non-terminal ask todo (``ask-user`` tag or ``meta.ask``) sits in
    the plan: a human may be waiting, so the chain is not stalled."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("todo"):
            return todocore_plan.ask(
                todocore_plan.members(todocore_read.reader(conn), root_id),
                TERMINAL_TODO_STATUSES,
            )
        return (
            todorows_tree.live_plan_ask(
                conn,
                plan_tag=f"plan:{root_id}",
                terminal_statuses=sorted(TERMINAL_TODO_STATUSES),
            )
            is not None
        )


def _stall_count(store: Store, gripe_id: int) -> tuple[int, list[str]]:
    """The gripe's ``chain-stalls:<n>`` count and the tag values held."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            values = [
                name
                for name in todocore_tags.open_tags(
                    todocore_read.reader(conn), [gripe_id]
                ).get(gripe_id, [])
                if name.startswith(STALL_TAG_PREFIX)
            ]
        else:
            rows = todorows_tags.matching_open_values(
                conn, ref_id=gripe_id, pattern=STALL_TAG_PREFIX + "%"
            )
            values = [str(r[0]) for r in rows]
    count = 0
    for v in values:
        tail = v[len(STALL_TAG_PREFIX) :]
        if tail.isdigit():
            count = max(count, int(tail))
    return count, values


def _set_stall_tag(store: Store, id: int, held: list[str], stalls: int) -> None:
    """Replace the held ``chain-stalls:<n>`` tags with ``chain-stalls:<stalls>``."""
    if todocore_read.on_core("gripe"):
        with store.pool.connection() as conn, conn.transaction():
            todocore_read.reader(conn).tag(
                id, remove=held, add=[f"{STALL_TAG_PREFIX}{stalls}"]
            )
        return
    for v in held:
        store.remove_tag(id, Tag.open(v))
    store.add_tag(id, Tag.open(f"{STALL_TAG_PREFIX}{stalls}"), set_by="system")


def _comment_todo(store: Store, todo_id: int, text: str) -> None:
    """A worker-stamped ``todo_comment`` on a plan root."""
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn, conn.transaction():
            todocore_write.append_comment(todocore_read.reader(conn), todo_id, text)
        return
    existing = store.chunks.list_chunks_for_ref(todo_id)
    ord_ = max((int(c.ord) for c in existing), default=0) + 1
    store.chunks.insert_chunks(
        todo_id,
        [
            ChunkInsert(
                ord=ord_,
                text=text,
                meta={"chunk_kind": "todo_comment", **worker_comment_meta()},
            )
        ],
    )


def sweep_stalled(
    store: Store,
    parked: list[Chain],
    *,
    limit: int = _STALL_BATCH,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Ask about chains stalled with no human waiting (gr687946; parked
    work is saved, never thrown away — Reto 2026-11-16).

    A parked chain — build not live, no node of its plan live or held in
    a sequencing or file-overlap hold (including a blocked source gripe,
    whether or not the build has queued), no open ask
    in the plan, and nothing moved on ANY plan node (``updated_at``, tag
    stamps, jobs) for :func:`stall_hours` — gets ONE ask-user todo,
    ``td<root>: chain stalled <age> — resume, start over, or drop?``,
    blocking its build nodes and naming the state found and where the
    parked work is (``meta.parked``). The chain is never closed: the open
    ask keeps it out of dispatch and of this sweep (an open ask in the
    plan shields it), and closing the ask re-arms the build —
    ``plan_dispatch._step_rearm``, which resumes from the hub attempt the
    park record names (pinned to its host) or, on ``start over``, drops
    the saved ref and cuts from the base. Each source gripe or todo carries
    ``chain-stalls:<n>`` (replaced per ask); the count no longer holds
    the source — the open ask does. At most ``limit`` chains are asked
    about per pass, idlest first. Returns one dict per ask: ``root``,
    ``gripes``, ``idle_hours``, ``stalls``, ``ask`` (and ``todos`` for a
    todo chain)."""
    hours = stall_hours(store)
    due: list[tuple[float, Chain]] = []
    for c in parked:
        try:
            # Stalled is a property of the whole plan: nothing live in
            # it (an upstream review or brief the build is blocked-by
            # may legitimately run long), nothing touched for the window.
            if c.plan_live or not c.plan_ids:
                continue
            idle = _idle_hours(store, c.plan_ids)
            if idle >= hours and not _open_ask(store, c.root_id):
                due.append((idle, c))
        except Exception:
            log.warning(
                "gripe_dispatch: stall check on td%d failed", c.root_id, exc_info=True
            )
    due.sort(key=lambda x: (-x[0], x[1].root_id))
    asked: list[dict[str, Any]] = []
    if dry_run:
        for idle, c in due[:limit]:
            entry: dict[str, Any] = {
                "root": c.root_id,
                "gripes": list(c.gripe_ids),
                "idle_hours": round(idle, 1),
            }
            if c.todo_ids:
                entry["todos"] = list(c.todo_ids)
            asked.append(entry)
        return asked
    for idle, c in due[:limit]:
        try:
            result = _ask_stalled(store, c, idle, hours)
            if result is not None:
                asked.append(result)
        except Exception:
            log.warning(
                "gripe_dispatch: asking about stalled td%d failed",
                c.root_id,
                exc_info=True,
            )
    if asked:
        log.info(
            "gripe_dispatch: asked about %d stalled chain(s): %s",
            len(asked),
            ", ".join(f"td{z['root']}" for z in asked),
        )
    return asked


def _ask_stalled(
    store: Store, c: Chain, idle: float, hours: int
) -> dict[str, Any] | None:
    from precis.store.advisory import try_xact_advisory_lock
    from precis.workers.job_types.plan_dispatch import (
        TICK_LOCK_IDLE_TIMEOUT,
        TICK_LOCK_KEY,
    )

    # The census is only a shortlist. A tick can re-arm or dispatch the
    # plan before we get here; exclude ticks through the ask writes.
    if store.dsn is None:
        return None
    with try_xact_advisory_lock(
        store.dsn, TICK_LOCK_KEY, idle_timeout=TICK_LOCK_IDLE_TIMEOUT
    ) as got:
        if not got:
            return None
        current = next((x for x in chains(store) if x.root_id == c.root_id), None)
        if current is None or current.live or current.plan_live or not current.plan_ids:
            return None
        fresh_idle = _idle_hours(store, current.plan_ids)
        if fresh_idle < hours or _open_ask(store, current.root_id):
            return None
        return _write_stalled_ask(store, current, fresh_idle)


#: ``meta.parked`` / ``meta.push.state`` values whose work is in no hub,
#: only in the attempt folder on ``push.host`` (the same set
#: ``plan_dispatch._FOLDER_ONLY_STATES`` keys on, gr741695).
_FOLDER_ONLY_STATES = frozenset({_slice_ws.WITHHELD, _slice_ws.FAILED})


def _chain_state(store: Store, c: Chain) -> tuple[str, list[str], bool]:
    """``(state, parked lines, hub_saved)`` of the chain's build nodes:
    STATUS and the park-ish tags each carries, and where its saved work
    is (``meta.parked``: host, ref, sha, head, wip, state, at, job —
    ``plan_dispatch``'s park stamp). ``hub_saved`` is True when any
    record names work a host's hub holds (a non-folder-only record with
    a ``ref``) — the only state a ``resume`` continues a saved commit
    from; the ask's resume instructions branch on it (gr742630)."""
    with store.pool.connection() as conn:
        rows: list[tuple[Any, ...]]
        if todocore_read.on_core("todo"):
            rows = todocore_read.parked_and_holds(
                todocore_read.reader(conn), list(c.build_ids)
            )
        else:
            rows = todorows_data.parked_and_hold_tags(conn, ref_ids=list(c.build_ids))
    states: list[str] = []
    saved: list[str] = []
    hub_saved = False
    for ref_id, parked, status, tags in rows:
        states.append(
            f"td{ref_id} STATUS:{status or 'open'}" + (f" [{tags}]" if tags else "")
        )
        if (
            isinstance(parked, dict)
            and parked.get("ref")
            and parked.get("state") not in _FOLDER_ONLY_STATES
        ):
            hub_saved = True
        line = _parked_line(ref_id, parked)
        if line:
            saved.append(line)
    return "; ".join(states) or "no build node found", saved, hub_saved


def _parked_line(ref_id: int, parked: Any) -> str | None:
    """The ask-body sentence for one build's ``meta.parked`` record, or
    ``None`` when the record names no work: the hub attempt ref a resume
    continues from (pinned to its host), the folder-only case a resume
    does not read, and the newer-folder note — mirroring
    ``plan_dispatch._park_line`` / ``_park_newer_line`` (gr741695)."""
    if not isinstance(parked, dict):
        return None
    head = str(parked.get("head") or parked.get("sha") or "")[:12]
    host = str(parked.get("host") or "")
    state = parked.get("state")
    if state in _FOLDER_ONLY_STATES:
        return (
            f"td{ref_id}: work is only in the attempt folder "
            f"`slice-td{ref_id}-j{parked.get('job')}` on `{host}` "
            f"(head `{head}`; state {state}) — the hub holds nothing. A "
            f"resume re-arms td{ref_id} from the newest work a hub holds, "
            "or the base; it does not read that folder, so recover the "
            "commits from it by hand first."
        )
    ref = parked.get("ref")
    if ref:
        wip = (
            " (the top commit is a `wip:` snapshot of the uncommitted tree)"
            if parked.get("wip")
            else ""
        )
        line = (
            f"td{ref_id}: work saved in the hub of `{host}` at ref `{ref}` "
            f"(head `{head}`{wip}) — a resume re-arms td{ref_id} to "
            f"continue from that commit on {host}."
        )
        fol = parked.get("folder")
        if isinstance(fol, dict):
            line += (
                f" Newer work, not in the hub: folder "
                f"`slice-td{ref_id}-j{fol.get('job')}` on `{fol.get('host')}` "
                f"(head `{str(fol.get('head') or '')[:12]}`, "
                f"{fol.get('state')}) — a resume does not read it: recover "
                "its commits by hand first, or they are lost."
            )
        return line
    if head and host:
        # A pre-gr741695 record ({host, worktree, head}) naming the old
        # branch-and-worktree model: say what it actually holds.
        return (
            f"td{ref_id}: branch slice/{ref_id} saved on `{host}` (worktree "
            f"`{parked.get('worktree')}`, head `{head}`)"
        )
    return None


def _mint_stalled_ask(
    store: Store, c: Chain, title: str, body: str, meta: dict[str, Any]
) -> int:
    """The ask todo itself, linked ``blocked-by`` from every build node of
    the chain — one transaction, ending in ``finish_mint``."""
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            ask = todocore_write.mint_ask(
                content,
                title=title,
                text=body,
                parent_id=c.root_id,
                meta=meta,
                tags=["STATUS:open", "ask-user", "showstopper"],
            )
            for build in c.build_ids:
                content.link(build, "blocked-by", ask)
        return ask
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=title,
            meta=meta,
            parent_id=c.root_id,
            conn=conn,
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        for value in ("ask-user", "showstopper", f"plan:{c.root_id}"):
            store.add_tag(ref.id, Tag.open(value), set_by="system", conn=conn)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": TODO_BODY_KIND})],
            conn=conn,
        )
        for build in c.build_ids:
            store.add_link(
                src_ref_id=build,
                dst_ref_id=ref.id,
                relation="blocked-by",
                conn=conn,
            )
        finish_mint(store, ref.id, conn=conn)
    return int(ref.id)


def _write_stalled_ask(store: Store, c: Chain, idle: float) -> dict[str, Any]:
    state, saved, hub_saved = _chain_state(store, c)
    age = f"{idle:.0f} h"
    handle = f"td{c.root_id}"
    title = f"{handle}: chain stalled {age} — resume, start over, or drop?"
    found = (
        f"build node(s) not live (no live job, claim or doable state) and no "
        f"live node in the plan, plan untouched for {age}, no open ask. "
        f"State: {state}."
    )
    where = (
        " ".join(saved)
        if saved
        else "No saved work is stamped on the build (it never reached "
        "park-save, or nothing was uncommitted or ahead of the base)."
    )
    # The resume instruction matches the saved-work state the ask names —
    # a saved hub commit, folder-only work, or none (gr742630): promising
    # "continue from the saved commit" in the folder-only or no-work case
    # contradicts the parked lines above it.
    if hub_saved:
        resume = (
            "`resume` re-arms the build to carry on from the saved commit "
            "on the build host named above (the hub ref pins the build to "
            "that host)"
        )
        start_over = "`start over` deletes the saved hub ref and rebuilds from the base"
    elif saved:
        resume = (
            "`resume` re-arms the build from the newest work a hub holds, "
            "or the base when a hub holds none — it does not read the "
            "attempt folder(s) named above, so recover their commits by "
            "hand first"
        )
        start_over = "`start over` rebuilds from the base"
    else:
        resume = "`resume` re-arms the build; with no saved work it cuts from the base"
        start_over = "`start over` rebuilds from the base"
    meta: dict[str, Any] = {
        "ask": {
            "kind": "ruling",
            "options": list(_STALL_OPTIONS),
            "blocks": f"td{c.build_ids[0]}",
            "context": f"{handle} stalled {age}: {state}"[:600],
        }
    }
    check_ask_meta(meta)
    origin = "; ".join(
        part
        for part in (
            f"gripe {', '.join(f'gr{g}' for g in c.gripe_ids)}" if c.gripe_ids else "",
            f"source todo {', '.join(f'td{t}' for t in c.todo_ids)}"
            if c.todo_ids
            else "",
        )
        if part
    )
    body = (
        f"The plan under {handle} ({origin}) "
        f"has stood still for {age}: {found}\n\n{where}\n\n"
        "Nothing was closed and nothing is thrown away. Answer with the "
        f"option you pick and close this todo: {resume}; {start_over}; "
        f"`drop` — close {handle} STATUS:won't-do. `resume` lifts "
        "STATUS:paused on the build; a `waiting-for:*` hold (waiting on "
        "files) stays until lifted by hand."
    )
    ask = _mint_stalled_ask(store, c, title, body, meta)
    _comment_todo(
        store,
        c.root_id,
        f"gripe_dispatch: chain stalled {age} — ask td{ask} (resume, start over, "
        f"or drop). {found}",
    )
    stalls = 0
    for gid in c.gripe_ids:
        prev, held = _stall_count(store, gid)
        stalls = prev + 1
        _set_stall_tag(store, gid, held, stalls)
        _append_comment(
            store,
            gid,
            f"dispatch: chain {handle} stalled {age} — ask td{ask} "
            f"(resume, start over, or drop); stall {stalls}.",
        )
    for tid in c.todo_ids:
        prev, held = _stall_count(store, tid)
        stalls = prev + 1
        _set_stall_tag(store, tid, held, stalls)
        _comment_todo(
            store,
            tid,
            f"dispatch: chain {handle} stalled {age} — ask td{ask} "
            f"(resume, start over, or drop); stall {stalls}.",
        )
    out: dict[str, Any] = {
        "root": c.root_id,
        "gripes": list(c.gripe_ids),
        "idle_hours": round(idle, 1),
        "stalls": stalls,
        "ask": ask,
    }
    if c.todo_ids:
        out["todos"] = list(c.todo_ids)
    return out


_RELATED_HOLD_SQL = gripe_rules.RELATED_HOLD_SQL


def plain_related_todos(
    store: Store, todo_ids: list[int], gripe_id: int | None = None
) -> list[int]:
    """The live, non-terminal todos among ``todo_ids`` whose ``related-to``
    edge to a gripe would NOT hold it out of dispatch (gr761574) — the
    ones the todo link receipt warns about. A terminal todo holds nothing
    and needs no warning; a holding shape (:data:`_RELATED_HOLD_SQL`)
    does hold, and so does a todo already linked ``fixes`` ``gripe_id``."""
    if not todo_ids:
        return []
    with store.pool.connection() as conn:
        rows = todorows_queues.plain_related_todos(
            conn,
            ref_ids=list(todo_ids),
            terminal_statuses=sorted(TERMINAL_TODO_STATUSES),
            gripe_id=gripe_id,
            related_hold_sql=_RELATED_HOLD_SQL,
        )
    return [int(r[0]) for r in rows]


def _ownership(store: Store) -> Any:
    from precis.workers import release_test_fixes

    return release_test_fixes.ownership(store)


def _queue_rules(ownership: Any, *, trust_all: bool) -> todocore_gripe_queue.Rules:
    """The candidate read's constants and reservations, for the core reader."""
    return gripe_rules.queue_rules(ownership, trust_all=trust_all)


def candidates(store: Store, limit: int) -> list[DispatchPick]:
    """The next ``limit`` dispatchable gripes, release-waiver gripes first,
    then hottest score then oldest."""
    return _candidate_picks(store, limit, supported_projects=True)


def _candidate_picks(
    store: Store,
    limit: int,
    *,
    supported_projects: bool,
    waiver: bool | None = None,
) -> list[DispatchPick]:
    """Select supported gripes or unsupported ones still needing a note.
    ``waiver`` ``True`` keeps only release-waiver gripes, ``False`` drops
    them, ``None`` keeps both (waivers sort first either way)."""
    if limit <= 0:
        return []
    ownership = _ownership(store)
    trust_all = gripe_trust(store) == TRUST_ALL
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            return [
                DispatchPick(p.id, p.title, p.score, p.waiver)
                for p in todocore_gripe_queue.dispatchable(
                    todocore_read.reader(conn),
                    _queue_rules(ownership, trust_all=trust_all),
                    limit=limit,
                    supported_projects=supported_projects,
                    waiver=waiver,
                )
            ]
        rows = gripe_rules.old_dispatchable_rows(
            conn,
            ownership,
            trust_all=trust_all,
            limit=limit,
            supported_projects=supported_projects,
            waiver=waiver,
        )
    return [
        DispatchPick(int(r[0]), str(r[1] or ""), float(r[2]), bool(r[3])) for r in rows
    ]


def build_queue_supply(
    store: Store, *, exclude_todo_chains: bool = False
) -> tuple[int, int]:
    """Free host executor slots and queued builds; lane caps are not capacity.

    ``exclude_todo_chains`` leaves out queued builds whose plan root is a
    live todo ``related-to`` the todo its ``meta.source_todo`` names —
    the chain inventory's validation, not metadata alone: the gripe pass
    must not lose slots to todo-sourced builds.

    Use the claimer's live host advertisements, executor cap and reserved
    bands. An unavailable host contributes nothing, and a queued or held
    build consumes no running slot.
    """
    from precis.workers.executors import _common as claims
    from precis.workers.service_config import ServiceConfigResolver

    with store.pool.connection() as conn:
        advertised = claims.advertised_by_host(conn)
        build_cap = claims.job_type_running_caps(conn).get("run_slice")
        free = 0
        for host, tokens in advertised.items():
            if "builder" not in tokens:
                continue
            if not ServiceConfigResolver(store, host).enabled(
                "job_ssh_node", default_on=True
            ):
                continue
            if claims.reserve_active(conn, host):
                continue
            cap, reserve = claims.executor_lane_limits(conn, "ssh_node", host)
            if cap is None:
                continue
            running = _running_build_counts(conn, host)
            total = sum(running.values())
            own = reserve.get("run_slice", 0)
            available = max(cap - (sum(reserve.values()) - own) - total, 0)
            available = max(available, own - running.get("run_slice", 0))
            available = max(0, min(cap - total, available))
            if build_cap is not None:
                available = min(
                    available, max(build_cap - running.get("run_slice", 0), 0)
                )
            free += available
        if jobapi.on_run():
            queued_runs = jobapi.runs(
                conn, Where(job_type="run_slice", states=("queued",))
            )
            return free, todocore_gripe_queue.queued_builds(
                todocore_read.reader(conn),
                [r.parent for r in queued_runs],
                terminal_todo=TERMINAL_TODO_STATUSES,
                exclude_todo_chains=exclude_todo_chains,
                build_ops=_BUILD_OPS,
                build_task_class=_BUILD_TASK_CLASS,
                source_todo_key=SOURCE_TODO_KEY,
                terminal_statuses=_TERMINAL_STATUSES,
            )
        row = jobrow_live.queued_build_supply(
            conn,
            terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
            chain_params=[list(_TERMINAL_STATUSES), SOURCE_TODO_KEY]
            if exclude_todo_chains
            else [],
            # The inventory's validation, not metadata alone: the
            # meta-carrying ancestor must be a live plan root with a
            # related-to edge to the todo its source_todo names.
            chain_filter_sql=todorows_tree.exclude_todo_chain_ancestors_sql()
            if exclude_todo_chains
            else "",
        )
    return free, int(row[0]) if row else 0


def _running_build_counts(conn: Any, host: str) -> dict[str, int]:
    """``{job_type: running ssh_node runs}`` the host holds: ``job.run`` rows
    when selected, else the old job rows."""
    if jobapi.on_run():
        counted = jobapi.count(
            conn,
            Where(executor="ssh_node", states=("running",), holder_host=host),
            by=("job_type",),
        )
        return {str(c.key[0]): c.n for c in counted if c.n}
    return {
        str(jt): int(n) for jt, n in jobrow_live.running_build_types(conn, host=host)
    }


def running_build_counts(store: Store, host: str) -> dict[str, int]:
    """:func:`_running_build_counts` on a pooled connection."""
    with store.pool.connection() as conn:
        return _running_build_counts(conn, host)


class LayoutMismatch(RuntimeError):
    """Gripes, todos and job runs are not all on core or all off it."""


class MintBusy(RuntimeError):
    """Another worker holds the gripe's mint lock; try again next pass."""


#: First key of the two-int4 advisory lock a mint holds on its gripe; the
#: second is ``hashtext('gr<id>')`` (``precis.store.advisory``).
_MINT_LOCK_NAMESPACE = 0x67724D54


class ChainExists(RuntimeError):
    """The gripe already has work in flight; no second chain is minted."""

    def __init__(self, gripe_id: int, todo_ids: list[int]) -> None:
        self.gripe_id = gripe_id
        self.todo_ids = todo_ids
        roots = ", ".join(f"td{t}" for t in todo_ids)
        super().__init__(f"gr{gripe_id} already has work in flight ({roots})")


def require_layout() -> None:
    """Refuse a half-core database before the pass reads or writes anything.

    The pass reads gripes, mints todos and counts queue supply: when any of
    the three has moved to core (``PRECIS_CORE_KINDS`` naming gripe or todo,
    ``PRECIS_JOB_RUN=1``) all must have, or a read and the write it feeds
    would disagree about which tables hold the work.
    """
    have = {
        "gripe": todocore_read.on_core("gripe"),
        "todo": todocore_read.on_core("todo"),
        "PRECIS_JOB_RUN=1": jobapi.on_run(),
    }
    if any(have.values()) and not all(have.values()):
        missing = ", ".join(name for name, on in have.items() if not on)
        raise LayoutMismatch(
            f"gripe_dispatch: refusing a half-core database; missing: {missing} "
            "(PRECIS_CORE_KINDS must name gripe and todo, and PRECIS_JOB_RUN must "
            "be 1, or none of them)"
        )


def mint_once(store: Store, gripe_id: int, *, claim_band: str | None = None) -> Any:
    """Mint ``gripe-fix-direct`` for a gripe that has no work in flight, and
    leave the ``dispatch:`` comment naming the root.

    The one duplicate guard (:func:`precis.todocore.gripe_queue.holders`) the
    pass and ``core_gripe_run mint`` share. It exists on core only: off core
    the pass relies on its candidate SQL excluding gripes with a chain, as it
    always did, and ``core_gripe_run`` requires core before it gets here. On
    core it runs under a
    transaction-scoped advisory lock on the gripe, held across the guard,
    the mint and the comment: a second worker that finds the lock taken
    raises :class:`MintBusy` (the next pass sees the chain), and one that
    wins it after the first released reads the committed chain and raises
    :class:`ChainExists`. A record lock (``Content.lock``) cannot do this
    job: the template mints on its own connection, and its link to the
    gripe locks the gripe's record, so the mint would wait on the lock its
    own caller holds.
    """
    if not todocore_read.on_core("gripe"):
        chain = mint_gripe_fix_direct(store, gripe_id=gripe_id, claim_band=claim_band)
        _comment_after_mint(store, gripe_id, chain.root_id)
        return chain
    if store.dsn is None:
        raise RuntimeError("gripe_dispatch: a core mint needs the store's dsn to lock")
    with try_xact_advisory_lock(
        store.dsn, _MINT_LOCK_NAMESPACE, text_key=f"gr{gripe_id}"
    ) as got:
        if not got:
            raise MintBusy(f"gr{gripe_id} is being minted by another worker")
        with store.pool.connection() as conn:
            held = todocore_gripe_queue.holders(
                todocore_read.reader(conn),
                [gripe_id],
                terminal_todo=TERMINAL_TODO_STATUSES,
                factory_build_tag=FACTORY_BUILD_TAG,
            )
        if gripe_id in held:
            raise ChainExists(gripe_id, held[gripe_id])
        chain = mint_gripe_fix_direct(store, gripe_id=gripe_id, claim_band=claim_band)
        _comment_after_mint(store, gripe_id, chain.root_id)
    return chain


def _comment_after_mint(store: Store, gripe_id: int, root_id: int) -> None:
    """The chain exists either way: a failed comment is logged, not raised."""
    try:
        _comment(store, gripe_id, root_id)
    except Exception:  # pragma: no cover
        log.warning("gripe_dispatch: comment on gr%d failed", gripe_id, exc_info=True)


@dataclass(frozen=True, slots=True)
class _EnqueueProjection:
    """Read-only projection of ``plan_dispatch.enqueue_roots``."""

    roots: list[int] = field(default_factory=list)
    builds: int = 0
    asks: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _QueuePlan:
    """Shared queue-supply and pick selection for live, dry-run and stand-down."""

    capacity: int
    queued: int
    depth: int
    open_chains: int
    parked: int
    todo_chains: int
    todo_parked: int
    max_parked: int
    slots: int
    parked_full: bool
    waivers: list[DispatchPick]
    ordinary: list[DispatchPick]
    would_enqueue_roots: list[int] = field(default_factory=list)
    would_enqueue_builds: int = 0
    would_enqueue_asks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def picks(self) -> list[DispatchPick]:
        return [*self.waivers, *self.ordinary]


@dataclass(frozen=True, slots=True)
class _Preview:
    """Read-only projection of one pass (shared by dry-run and stand-down)."""

    would_resolve_moot: list[dict[str, Any]]
    moot_unverified: list[dict[str, Any]]
    would_resolve_carried: list[dict[str, Any]]
    would_trip_breaker: list[dict[str, Any]]
    would_stall: list[dict[str, Any]]
    plan: _QueuePlan


def _project_enqueue(
    store: Store,
    census: list[Chain],
    *,
    stalled_roots: Collection[int] = (),
) -> _EnqueueProjection:
    """Read-only projection of ``plan_dispatch.enqueue_roots`` for ``census``.

    Returns an :class:`_EnqueueProjection` using the shared ``plan_dispatch``
    dispatch-eligibility pass (with ``dry_run=True``, read-only
    ``validate_submit``, and no advisory lock). Build nodes whose chain would
    first receive a stall ask in the same pass are excluded from both queued
    builds and coordinator asks; only non-generate ``run_slice`` jobs outside
    todo-sourced chains count toward projected queue depth.
    """
    if not census:
        return _EnqueueProjection()
    from precis.workers.job_types.plan_dispatch import DEFAULT_OP, enqueue_roots

    stalled_set = set(stalled_roots)
    stalled_builds = {
        b for c in census if c.root_id in stalled_set for b in c.build_ids
    }
    todo_roots = {c.root_id for c in census if c.todo_ids}
    res = enqueue_roots(store, [c.root_id for c in census], dry_run=True)
    jobs = [
        job
        for job in (getattr(res, "dispatched_jobs", None) or ())
        if job[1] not in stalled_builds
    ]
    roots = list(dict.fromkeys(int(r) for r, _, _, _ in jobs))
    new_queued = sum(
        1
        for r, _nid, job_type, is_generate in jobs
        if job_type == DEFAULT_OP and not is_generate and r not in todo_roots
    )
    asks = [
        {
            "root": int(root_id),
            "node": int(node_id),
            "kind": str(kind),
            "why": str(why),
            "effects": ["ask_todo", "blocked_by_link", "node_comment"],
        }
        for root_id, node_id, kind, why in (
            getattr(res, "coordinator_asks", None) or ()
        )
        if node_id not in stalled_builds
    ]
    return _EnqueueProjection(roots=roots, builds=new_queued, asks=asks)


def _select_picks(
    store: Store,
    census: list[Chain],
    *,
    projected_queued: int = 0,
    exclude_gripes: Collection[int] = (),
    would_enqueue_roots: list[int] | None = None,
    would_enqueue_asks: list[dict[str, Any]] | None = None,
    log_parked_full: bool = False,
) -> _QueuePlan:
    """Compute queue capacity, remaining slots and candidate picks."""
    capacity, current_queued = build_queue_supply(store, exclude_todo_chains=True)
    queued = current_queued + projected_queued
    # Gripes keep priority: only gripe chains count toward the backstop;
    # todo chains are reported apart.
    open_chains = sum(1 for c in census if c.gripe_ids and c.live)
    parked = sum(1 for c in census if c.gripe_ids and not c.live)
    todo_chains = [c for c in census if c.todo_ids and not c.gripe_ids]
    cap_parked = max_parked(store)
    depth = max(
        1, psettings.get_int("factory.gripe_dispatch.queue_depth", store=store) or 2
    )
    slots = max(depth * capacity - queued, 0)
    parked_full = parked >= cap_parked
    if parked_full and log_parked_full:
        log.info(
            "gripe_dispatch: parked=%d reached the backstop %s=%d — minting no "
            "new chains (waiver chains excepted) until the parked ones are ruled",
            parked,
            MAX_PARKED_KEY,
            cap_parked,
        )
    excluded = set(exclude_gripes)
    # A broken build (release-waiver gripe) mints at once and ahead of the
    # slot count: no settle delay, no slot needed — its chain claims in the
    # release band, so the lanes take it before ordinary builds.
    waiver_raw = _candidate_picks(
        store,
        _WAIVER_BATCH + len(excluded),
        supported_projects=True,
        waiver=True,
    )
    waivers = [w for w in waiver_raw if w.gripe_id not in excluded][:_WAIVER_BATCH]
    slots = max(slots - len(waivers), 0)
    if parked_full or slots <= 0:
        ordinary: list[DispatchPick] = []
    else:
        ordinary_raw = _candidate_picks(
            store,
            slots + len(excluded),
            supported_projects=True,
            waiver=False,
        )
        ordinary = [p for p in ordinary_raw if p.gripe_id not in excluded][:slots]
    return _QueuePlan(
        capacity=capacity,
        queued=queued,
        depth=depth,
        open_chains=open_chains,
        parked=parked,
        todo_chains=len(todo_chains),
        todo_parked=sum(1 for c in todo_chains if not c.live),
        max_parked=cap_parked,
        slots=slots,
        parked_full=parked_full,
        waivers=waivers,
        ordinary=ordinary,
        would_enqueue_roots=list(would_enqueue_roots or ()),
        would_enqueue_builds=projected_queued,
        would_enqueue_asks=list(would_enqueue_asks or ()),
    )


def _preview_pass(store: Store) -> _Preview:
    """Compute every read-only sweep, enqueue projection, and pick list."""
    moot_unverified: list[dict[str, Any]] = []
    try:
        would_resolve_moot = resolve_moot_gripes(
            store, dry_run=True, unverified=moot_unverified
        )
    except Exception:
        log.warning("gripe_dispatch: dry-run moot resolve sweep failed", exc_info=True)
        would_resolve_moot = []
    from precis.workers import release_test_fixes

    moot_ids = {int(m["gripe"]) for m in would_resolve_moot}
    carried = release_test_fixes.carried_gripes_to_resolve(
        store,
        release_test_fixes.ownership(store),
        already_settled=moot_ids,
    )
    would_resolve_carried = [
        {"gripe": gid, "sha": fix.head[:9], "rn": fix.rn} for gid, fix in carried
    ]
    resolved_ids = moot_ids | {gid for gid, _ in carried}
    would_trip_breaker = _run_breaker(store, dry_run=True)
    census = chains(store)
    would_stall = sweep_stalled(store, [c for c in census if not c.live], dry_run=True)
    enqueue_proj = _project_enqueue(
        store,
        census,
        stalled_roots={int(s["root"]) for s in would_stall},
    )
    plan = _select_picks(
        store,
        census,
        projected_queued=enqueue_proj.builds,
        exclude_gripes=resolved_ids,
        would_enqueue_roots=enqueue_proj.roots,
        would_enqueue_asks=enqueue_proj.asks,
    )
    return _Preview(
        would_resolve_moot=would_resolve_moot,
        moot_unverified=moot_unverified,
        would_resolve_carried=would_resolve_carried,
        would_trip_breaker=would_trip_breaker,
        would_stall=would_stall,
        plan=plan,
    )


def _would_dispatch_count(store: Store) -> int:
    """Read-only count of gripes the pass would pick if the stop were off."""
    try:
        require_layout()
        return len(_preview_pass(store).plan.picks)
    except LayoutMismatch:
        return 0
    except Exception:
        log.warning("gripe_dispatch: stand-down would-count failed", exc_info=True)
        return 0


def _stand_down(store: Store, stop: Any) -> BatchResult:
    """Stand down under the factory stop: write nothing, report one line."""
    would = _would_dispatch_count(store)
    line = stop.stood_down(would, "dispatch")
    result = BatchResult(
        handler=SERVICE_NAME,
        claimed=0,
        ok=0,
        failed=0,
        extra={
            "stood_down": line,
            "read_only": stop.reason(),
        },
    )
    log.warning(
        "gripe_dispatch: %s (%s)",
        line,
        stop.describe(),
        extra={"payload": inner_result_payload(result)},
    )
    return result


def _run_dry_run(store: Store, *, stop: Any, enabled: bool) -> BatchResult:
    """Compute what one pass would mint, route, resolve or ask; write nothing."""
    preview = _preview_pass(store)
    plan = preview.plan
    resolved_ids = {int(m["gripe"]) for m in preview.would_resolve_moot} | {
        int(c["gripe"]) for c in preview.would_resolve_carried
    }
    would_note_unsupported = _note_unsupported_projects(
        store, dry_run=True, exclude_gripes=resolved_ids
    )
    picks = plan.picks
    deny = _lanes.deny_paths_for(store) + _governs.governed_skill_paths()
    held: list[int] = []
    would_route: list[dict[str, Any]] = []
    would_mint: list[dict[str, Any]] = []
    for c in picks:
        if dispatch_blocked_by(store, [c.gripe_id], kind="gripe"):
            held.append(c.gripe_id)
            continue
        try:
            report = _route_report(store, c)
            deny_set = () if _route_override(store, c.gripe_id) else deny
            routed = _route.coordinator_route(report, deny_set)
        except Exception:
            log.warning(
                "gripe_dispatch: dry-run route check on gr%d failed; assuming mint",
                c.gripe_id,
                exc_info=True,
            )
            routed = None
        if routed is not None:
            would_route.append({"gripe": c.gripe_id, "why": routed})
        else:
            would_mint.append({"gripe": c.gripe_id, "waiver": c.waiver})
    extra: dict[str, Any] = {
        "dry_run": True,
        "enabled": enabled,
        "lane_capacity": plan.capacity,
        "free_executor_slots": plan.capacity,
        "queued_builds": plan.queued,
        "queue_depth": plan.depth,
        "open_chains": plan.open_chains,
        "parked": plan.parked,
        "todo_chains": plan.todo_chains,
        "todo_parked": plan.todo_parked,
        "max_parked": plan.max_parked,
        "stalled": [],
        "moot_resolved": [],
        "breaker": [],
        "slots": plan.slots,
        "parked_full": plan.parked_full,
        "picked": len(plan.ordinary),
        "waivers": [w.gripe_id for w in plan.waivers],
        "minted": [],
        "would_mint": would_mint,
        "would_route": would_route,
        "would_resolve_moot": preview.would_resolve_moot,
        "moot_unverified": preview.moot_unverified,
        "would_resolve_carried": preview.would_resolve_carried,
        "would_stall": preview.would_stall,
        "would_note_unsupported": would_note_unsupported,
        "would_trip_breaker": preview.would_trip_breaker,
        "would_enqueue_roots": plan.would_enqueue_roots,
        "would_enqueue_builds": plan.would_enqueue_builds,
        "would_enqueue_asks": plan.would_enqueue_asks,
        "counts": {
            "would_mint": len(would_mint),
            "would_route": len(would_route),
            "would_resolve_moot": len(preview.would_resolve_moot),
            "moot_unverified": len(preview.moot_unverified),
            "would_resolve_carried": len(preview.would_resolve_carried),
            "would_stall": len(preview.would_stall),
            "would_note_unsupported": len(would_note_unsupported),
            "would_trip_breaker": len(preview.would_trip_breaker),
            "would_enqueue_roots": len(plan.would_enqueue_roots),
            "would_enqueue_builds": plan.would_enqueue_builds,
            "would_enqueue_asks": len(plan.would_enqueue_asks),
            "held": len(held),
        },
    }
    if held:
        extra["held"] = held
    if stop.on:
        extra["factory_stop"] = stop.describe()
        extra["stood_down"] = stop.stood_down(len(picks), "dispatch")
    result = BatchResult(
        handler=SERVICE_NAME,
        claimed=len(picks),
        ok=len(would_mint) + len(would_route),
        failed=0,
        extra=extra,
        report_only=True,
    )
    log.info(
        "gripe_dispatch: dry-run capacity=%d open=%d parked=%d queued=%d slots=%d "
        "would_mint=%d would_route=%d would_resolve=%d would_stall=%d "
        "would_enqueue_asks=%d",
        plan.capacity,
        plan.open_chains,
        plan.parked,
        plan.queued,
        plan.slots,
        len(would_mint),
        len(would_route),
        len(preview.would_resolve_moot) + len(preview.would_resolve_carried),
        len(preview.would_stall),
        len(plan.would_enqueue_asks),
        extra={"payload": inner_result_payload(result)},
    )
    return result


def run_gripe_dispatch_pass(
    store: Store, *, host: str | None = None, dry_run: bool = False
) -> BatchResult:
    """One fire: factory stop → enabled → queue deficit → candidates → one
    chain each. ``claimed`` is the number of gripes the tick tried, ``ok``
    the chains minted. With ``dry_run=True`` the pass writes nothing (no
    locks, comments, tags, asks or chains) and returns the counts and ids
    the first pass would touch. Every outcome line carries the result as
    ``extra={'payload': …}`` so the report lands in ``worker_logs`` — the
    pass runs inside a cadence fire, so without it the figures would be
    dropped (gr751763)."""
    from precis.workers import factory_stop

    stop = factory_stop.state(store)
    if stop.on and not dry_run:
        return _stand_down(store, stop)
    enabled = gripe_dispatch_enabled(store, host=host)
    if not dry_run and not enabled:
        result = BatchResult(handler=SERVICE_NAME, claimed=0, ok=0, failed=0)
        log.info(
            "gripe_dispatch: dark — no live service_config row; no-op",
            extra={"payload": inner_result_payload(result)},
        )
        return result
    require_layout()
    if dry_run:
        return _run_dry_run(store, stop=stop, enabled=enabled)
    # gr759153: a gripe its own chain found already fixed on main moves to
    # auto_verify before the candidate read, so it is not re-minted.
    try:
        moot_resolved = resolve_moot_gripes(store)
    except Exception:
        log.warning("gripe_dispatch: moot resolve sweep failed", exc_info=True)
        moot_resolved = []
    from precis.workers import release_test_fixes

    release_test_fixes.resolve_carried_gripes(
        store, release_test_fixes.ownership(store)
    )
    # Cause-based breaker first: a lane or host whose newest builds all died
    # of one engine cause stops taking builds (its ask is the only record),
    # before the capacity below is read.
    breaker = _run_breaker(store)
    from precis.workers.job_types.plan_dispatch import enqueue_roots

    census = chains(store)
    # gr687946: ask about stalled chains — nothing is closed, nothing thrown
    # away; the ask keeps the chain out of the next sweep. Before the
    # enqueue below: its fresh job stamps would read as plan movement.
    stalled = sweep_stalled(store, [c for c in census if not c.live])
    enqueue_roots(store, [c.root_id for c in census])
    _note_unsupported_projects(store)
    plan = _select_picks(store, census, log_parked_full=True)
    picks = plan.picks
    extra: dict[str, Any] = {
        "lane_capacity": plan.capacity,
        "free_executor_slots": plan.capacity,
        "queued_builds": plan.queued,
        "queue_depth": plan.depth,
        "open_chains": plan.open_chains,
        "parked": plan.parked,
        "todo_chains": plan.todo_chains,
        "todo_parked": plan.todo_parked,
        "max_parked": plan.max_parked,
        "stalled": stalled,
        "moot_resolved": moot_resolved,
        "breaker": breaker,
        "slots": plan.slots,
        # What the todo pass reads to decide whether the gripe pass left
        # build slots free (``todo_dispatch.offer_from``).
        "parked_full": plan.parked_full,
        "picked": len(plan.ordinary),
        "waivers": [w.gripe_id for w in plan.waivers],
        "minted": [],
    }
    ok = failed = 0
    # gr657066: governs:factory skills route to the coordinator like
    # deny-path text; the scan failing open matches the classifier's
    # own posture (the mint gates fail closed downstream).
    deny = _lanes.deny_paths_for(store) + _governs.governed_skill_paths()
    for c in picks:
        # gr656970: the candidate read judged ``blocked-by`` at pick
        # time — a blocker linked between then and the mint still holds
        # the chain; the read re-runs here, and ``candidates`` skips the
        # gripe next pass until the blocker closes. The claim re-gates
        # it too (``executors._common.build_blocked_holds`` follows the
        # chain's ``related-to`` edge back to the gripe).
        if dispatch_blocked_by(store, [c.gripe_id], kind="gripe"):
            log.info(
                "gripe_dispatch: gr%d blocked since the pick — no mint",
                c.gripe_id,
            )
            extra.setdefault("held", []).append(c.gripe_id)
            continue
        # gr645163: work no builder lane may write — the report asks to
        # write a deny path, or the fix is prod-graph only — skips the
        # chain and files the one coordinator ask with the report
        # attached. A classifier blip must not lose the mint, so it
        # fails open.
        report = ""
        try:
            report = _route_report(store, c)
            # gr685970: ``route:builder`` skips the deny-path leg only
            # (an empty deny set) — a graph-only report still routes.
            deny_set = () if _route_override(store, c.gripe_id) else deny
            routed = _route.coordinator_route(report, deny_set)
        except Exception:
            log.warning(
                "gripe_dispatch: route check on gr%d failed; minting anyway",
                c.gripe_id,
                exc_info=True,
            )
            routed = None
        if routed is not None:
            try:
                ask_id = _route_to_coordinator(store, c, routed, report)
            except Exception:
                failed += 1
                log.warning(
                    "gripe_dispatch: coordinator route for gr%d failed",
                    c.gripe_id,
                    exc_info=True,
                )
                continue
            if ask_id is None:
                log.info(
                    "gripe_dispatch: gr%d already held or worked — no coordinator ask",
                    c.gripe_id,
                )
                extra.setdefault("held", []).append(c.gripe_id)
                continue
            ok += 1
            extra.setdefault("routed", []).append({"gripe": c.gripe_id, "ask": ask_id})
            continue
        try:
            mint = mint_once(
                store,
                c.gripe_id,
                claim_band=_dscore.RELEASE_CLAIM_BAND if c.waiver else None,
            )
        except (ChainExists, MintBusy) as exists:
            log.info("gripe_dispatch: %s — no mint", exists)
            extra.setdefault("held", []).append(c.gripe_id)
            continue
        except Exception as exc:
            failed += 1
            log.warning("gripe_dispatch: mint for gr%d failed: %s", c.gripe_id, exc)
            try:
                fails = _record_mint_failure(store, c.gripe_id, exc)
            except Exception:
                log.warning(
                    "gripe_dispatch: failure note on gr%d failed",
                    c.gripe_id,
                    exc_info=True,
                )
                fails = []
            # Three failed mints rescue the gripe (td574946 S1): without
            # this the stateless pass retried the same mint forever.
            if len(fails) >= 3:
                try:
                    _rescue_intake(store, c.gripe_id, exc, fails)
                except Exception:
                    log.warning(
                        "gripe_dispatch: rescue for gr%d failed",
                        c.gripe_id,
                        exc_info=True,
                    )
            continue
        ok += 1
        extra["minted"].append({"gripe": c.gripe_id, "root": mint.root_id})
    enqueue_roots(store, [m["root"] for m in extra["minted"]])
    result = BatchResult(
        handler=SERVICE_NAME, claimed=len(picks), ok=ok, failed=failed, extra=extra
    )
    log.info(
        "gripe_dispatch: capacity=%d open=%d parked=%d queued=%d slots=%d minted=%d failed=%d",
        plan.capacity,
        plan.open_chains,
        plan.parked,
        plan.queued,
        plan.slots,
        ok,
        failed,
        extra={"payload": inner_result_payload(result)},
    )
    return result


def _run_breaker(store: Store, *, dry_run: bool = False) -> list[dict[str, Any]]:
    """Open the one ask per newly tripped lane/host
    (:func:`precis.plans.lane_breaker.detect`). A blip never stops the
    pass: it logs and reports nothing."""
    opened: list[dict[str, Any]] = []
    if jobapi.on_run():
        # The breaker reads ended jobs from the old job rows; on ``job.run``
        # that read raises (and would poison a shared transaction). Skipped
        # until lane_breaker reads runs, and said so instead of a traceback.
        log.info("gripe_dispatch: lane breaker not on job.run yet — skipped")
        return opened
    try:
        k = _lane_breaker.breaker_parks(store)
        for trip in _lane_breaker.detect(store, k):
            entry: dict[str, Any] = {
                "scope": trip.scope,
                "name": trip.name,
                "cause": trip.cause,
                "jobs": list(trip.jobs),
                "lanes": list(trip.lanes),
            }
            if not dry_run:
                entry["ask"] = _lane_breaker.open_trip(store, trip, k)
            opened.append(entry)
    except Exception:
        log.warning("gripe_dispatch: breaker pass failed", exc_info=True)
    return opened


def _route_override(store: Store, gripe_id: int) -> bool:
    """True when the gripe carries :data:`ROUTE_BUILDER_TAG` — the
    coordinator's read-the-report override that skips the deny-path
    route (gr685970)."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            reader = todocore_read.reader(conn)
            return todocore_tags.has_open(reader, gripe_id, ROUTE_BUILDER_TAG)
        return (
            todorows_tags.open_value_marker(
                conn, ref_id=gripe_id, value=ROUTE_BUILDER_TAG
            )
            is not None
        )


def _route_report(store: Store, pick: DispatchPick) -> str:
    """The text the mint-time coordinator route judges for a gripe
    (gr645163): title plus every visible chunk — the same material
    ``mint_gripe_fix_direct`` embeds in the build body — minus routing
    notes (gr653037): the dispatcher's own ``dispatch: routes to the
    coordinator …`` comment quotes the deny path it routed on, and a
    coordinator note is about the routing, not the work."""
    parts = [
        t
        for t in gripe_report_texts(store, pick.gripe_id)
        if not _route.routing_note(t)
    ]
    return "\n\n".join([pick.title, *parts])


def _route_to_coordinator(
    store: Store, pick: DispatchPick, why: str, report: str
) -> int | None:
    """File the one ``ask-coordinator`` ask a routed gripe becomes
    (gr645163): the report rides the ask body — the ruling's "with the
    diff/brief attached" — the ask's ``related-to`` link keeps the gripe
    out of ``candidates`` while it is open, and ``hold:no-dispatch``
    keeps it out after, until a human re-judges the work (the
    coordinator removes the tag to release the gripe back to dispatch).
    Returns ``None`` on core when another pass or human already held or
    started work on the gripe before the record lock was acquired."""
    handle = f"gr{pick.gripe_id}"
    meta: dict[str, Any] = {
        "ask": {
            "kind": "ruling",
            "options": ["acknowledged"],
            "blocks": "nothing",
            "context": f"{handle}: {why}"[:600],
        }
    }
    check_ask_meta(meta)
    body = (
        f"gripe_dispatch classified {handle} ({pick.title!r}) as work no "
        f"builder lane may do: the report {why}. No gripe-fix chain was "
        "minted — the builder that ran it would refuse as won't-do or end "
        "with no commit (gr645163, the td643078/td638980 stalls). The "
        "report follows; a coordinator call: land it by hand, mint a "
        "builder outside the factory's deny rules, or drop the gripe — "
        "removing `hold:no-dispatch` returns it to dispatch.\n\n---\n\n"
        + report.strip()[:4000]
    )
    if todocore_read.on_core("todo"):
        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            if not todocore_verify.is_live(content, pick.gripe_id):
                return None
            content.lock([pick.gripe_id], wait=True)
            row = todocore_read.live(content, [pick.gripe_id], types=["gripe"]).get(
                pick.gripe_id
            )
            if (
                row is None
                or todocore_status.status(row) not in _DISPATCH_STATUSES
                or bool(set(HOLD_TAGS) & set(todocore_tags.open_names(row)))
            ):
                return None
            held = todocore_gripe_queue.holders(
                content,
                [pick.gripe_id],
                terminal_todo=TERMINAL_TODO_STATUSES,
                factory_build_tag=FACTORY_BUILD_TAG,
            )
            if pick.gripe_id in held:
                return None
            ask_id = todocore_write.mint_ask(
                content,
                title=f"{handle}: {why} — a coordinator call",
                text=body,
                parent_id=None,
                meta=meta,
                tags=[
                    "STATUS:open",
                    "ask-coordinator",
                    "ask-user",
                    "showstopper",
                ],
                links=[("related-to", pick.gripe_id)],
            )
            content.tag(pick.gripe_id, add=["hold:no-dispatch"])
            todocore_write.append_event(
                conn,
                pick.gripe_id,
                "hold",
                payload={
                    "reason": f"gripe_dispatch routed to the coordinator: {why}"[:400],
                    "review_by": f"{(datetime.now(UTC) + timedelta(days=14)):%Y-%m-%d}",
                    "tag": "hold:no-dispatch",
                },
            )
        _append_comment(
            store,
            pick.gripe_id,
            f"dispatch: routes to the coordinator — report {why}; ask td{ask_id}. "
            "No chain minted; `hold:no-dispatch` holds the gripe — remove the "
            "tag to release it back to dispatch.",
        )
        return ask_id
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=f"{handle}: {why} — a coordinator call",
            meta=meta,
            conn=conn,
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        for value in ("ask-coordinator", "ask-user", "showstopper"):
            store.add_tag(ref.id, Tag.open(value), set_by="system", conn=conn)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": TODO_BODY_KIND})],
            conn=conn,
        )
        store.add_link(
            src_ref_id=ref.id,
            dst_ref_id=pick.gripe_id,
            relation="related-to",
            conn=conn,
        )
        store.add_tag(
            pick.gripe_id,
            Tag.open("hold:no-dispatch"),
            set_by="system",
            conn=conn,
        )
        store.append_event(
            pick.gripe_id,
            source="system",
            event="hold",
            payload={
                "reason": f"gripe_dispatch routed to the coordinator: {why}"[:400],
                # Its own field, not text appended after the explanation —
                # the stale-hold listing displays it separately and must
                # not lose it to the reason's display-width cut
                # (td765975 review).
                "review_by": f"{(datetime.now(UTC) + timedelta(days=14)):%Y-%m-%d}",
                "tag": "hold:no-dispatch",
            },
            conn=conn,
        )
        finish_mint(store, ref.id, conn=conn)
    ask_id = int(ref.id)
    _append_comment(
        store,
        pick.gripe_id,
        f"dispatch: routes to the coordinator — report {why}; ask td{ask_id}. "
        "No chain minted; `hold:no-dispatch` holds the gripe — remove the "
        "tag to release it back to dispatch.",
    )
    return ask_id


_UNSUPPORTED_NOTE_BATCH = 100


def _note_unsupported_projects(
    store: Store,
    *,
    dry_run: bool = False,
    exclude_gripes: Collection[int] = (),
) -> list[int]:
    """Bound skip-note work per tick; noted gripes leave this queue."""
    limit = _UNSUPPORTED_NOTE_BATCH
    excluded = set(exclude_gripes)
    picks = _candidate_picks(store, limit + len(excluded), supported_projects=False)
    if excluded:
        picks = [pick for pick in picks if pick.gripe_id not in excluded][:limit]
    if dry_run:
        return [pick.gripe_id for pick in picks]
    elsewhere = ", ".join(f"project:{p}" for p in sorted(_ELSEWHERE_PROJECTS))
    for pick in picks:
        try:
            _append_comment(
                store,
                pick.gripe_id,
                f"{_PROJECT_SKIP_PREFIX} the precis factory lands only this "
                f"repository, not {elsewhere}; this gripe names one of them. "
                "No chain minted.",
                once_prefix=_PROJECT_SKIP_PREFIX,
            )
        except Exception:
            log.warning(
                "gripe_dispatch: project skip note on gr%d failed",
                pick.gripe_id,
                exc_info=True,
            )
    return [pick.gripe_id for pick in picks]


def _append_comment(
    store: Store, gripe_id: int, text: str, *, once_prefix: str | None = None
) -> None:
    from precis.store.types import ChunkInsert

    if todocore_read.on_core("gripe"):
        from precis.todocore import comments

        with store.pool.connection() as conn, conn.transaction():
            content = todocore_read.reader(conn)
            if once_prefix is not None:
                # Piece appends need no ordinal lock. A marker check does:
                # serialize it with the append so overlapping ticks converge.
                content.lock([gripe_id], wait=True)
                if any(
                    comments.like(piece.text or "", once_prefix + "%")
                    for piece in comments.pieces(
                        content, gripe_id, "gripe_comment", retired=True
                    )
                ):
                    return
            content.put(
                "gripe_comment",
                under=gripe_id,
                text=text,
                data={**worker_comment_meta()},
            )
        return
    with store.tx() as conn:
        if once_prefix is not None:
            # Serialize the check and append so overlapping ticks also converge.
            todorows_locks.lock_record(conn, ref_id=gripe_id)
            if todorows_body.gripe_comment_marker(
                conn, ref_id=gripe_id, pattern=once_prefix + "%"
            ):
                return
        ords = todorows_body.next_zero_based_ord(conn, ref_id=gripe_id)
        store.chunks.insert_chunks(
            gripe_id,
            [
                ChunkInsert(
                    ord=int(ords[0]) if ords else 0,
                    text=text,
                    meta={
                        "chunk_kind": "gripe_comment",
                        # worker-stamped — the G2 trust boundary (td575705).
                        **worker_comment_meta(),
                    },
                )
            ],
            conn=conn,
        )


def _comment(store: Store, gripe_id: int, root_id: int) -> None:
    _append_comment(
        store,
        gripe_id,
        f"dispatch: minted gripe-fix-direct td{root_id} (build picks its lane at "
        "dispatch, devin first; the land writes `resolved: <sha>` here)",
    )


#: Prefix of the mint-failure comments; the count of comments carrying
#: it is the failure count (the pass is stateless — the gripe's own
#: comment trail is the only ledger).
_MINT_FAIL_PREFIX = "dispatch: mint failed:"


def _record_mint_failure(store: Store, gripe_id: int, exc: Exception) -> list[str]:
    """Append this failure as a ``gripe_comment`` and return every
    ``dispatch: mint failed:`` comment text on the gripe, oldest first."""
    _append_comment(store, gripe_id, f"{_MINT_FAIL_PREFIX} {exc}")
    with store.pool.connection() as conn:
        if todocore_read.on_core("gripe"):
            return [
                str(piece.text or "")
                for piece in todocore_comments.pieces(
                    todocore_read.reader(conn), gripe_id, "gripe_comment"
                )
                if (piece.text or "").startswith(_MINT_FAIL_PREFIX)
            ]
        rows = todorows_body.ordered_matching_gripe_comments(
            conn, ref_id=gripe_id, pattern=_MINT_FAIL_PREFIX + "%"
        )
    return [str(r[0]) for r in rows]


def _rescue_intake(
    store: Store, gripe_id: int, exc: Exception, fails: list[str]
) -> None:
    """A gripe that failed three mints enters rescue itself (class
    ``intake``): it is its own signature gripe and ``rescue:intake`` is a
    hold tag, so it leaves ``candidates``."""
    from precis.workers import factory_rescue

    factory_rescue.enter_rescue(
        store,
        gripe_id,
        "intake",
        factory_rescue.RescueEvidence(
            step="gripe_dispatch mint",
            error_line=f"{type(exc).__name__}: {exc}",
            log_tail="\n".join(fails),
        ),
    )


__all__ = [
    "CI_SIGNATURE_TAGS",
    "FIX_CLASS_TAGS",
    "HOLD_TAGS",
    "MOOT_FIXED_RE",
    "MOOT_RECHECK_META",
    "ROUTE_BUILDER_TAG",
    "SERVICE_NAME",
    "TRUST_KEY",
    "WAIVER_TAG_PREFIX",
    "Chain",
    "DispatchPick",
    "candidates",
    "chains",
    "gripe_dispatch_enabled",
    "gripe_trust",
    "lane_capacity",
    "open_build_roots",
    "open_chain_count",
    "parked_chain_count",
    "resolve_moot_gripes",
    "run_gripe_dispatch_pass",
    "sweep_stalled",
]
