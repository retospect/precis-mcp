"""``factory_rescue`` — one rescue tag, one gripe per failure signature.

Dark-factory td574946: every factory failure ends in done or rescue.
S1 built :func:`enter_rescue`; S2 built the stall watchdog
(:func:`run_stall_pass`); S3 adds the second tick pass,
:func:`run_rescue_pass` — a node sitting in RESCUE gets ONE read-only
diagnose task (``claude-sub`` lane — or the ``pick_lane`` fallback when
that pin is dead, gr604579 — ``meta.rescue_for``), a ``rescue:
REARM`` verdict re-arms it once with a corrected brief, and anything
else files ONE ask-user todo blocking the node. A node that closes
terminal still tagged — its job ran after all, the slice landed, a
hand close won — has its live rescue ask settled ``won't-do`` and its
blocker edge removed by the same pass. A ``done`` close also sheds the tag
(gr812810).

The stall clock ignores rescue comments and tags so the watchdog's own
writes cannot restart the timer. Idle time discounts measured dispatcher
downtime. Registry and parameter-schema refusals hold without a ruling
ask because dispatch must fix the mint. An answered ask permits one
re-arm and one escalation for the same class and newest job.

A node in RESCUE carries the open tag ``rescue:<class>``. ``enter_rescue``
is the one writer: it tags the node once, files or finds ONE live gripe
per failure signature (``rescue-sig:<sha12>``), links node → gripe, and
records the evidence as a comment. The signature normalises the failing
test / error line / last log line so a job handle or timestamp does not
split one failure into many gripes; the lookup+create run under one
``pg_advisory_xact_lock`` inside ``store.atomic()`` so two concurrent
callers cannot both file (the ``release_poll`` mint-lock pattern).

Two classes of failure read differently downstream:

* task classes (``builder`` … ``intake``) — the work failed; the gripe
  collects every node the same signature defeated;
* engine classes (``engine=True`` in :data:`BOUNDS`) — the factory's own
  machinery failed; their gripe additionally carries
  ``cluster:dark-factory``, the same cluster label triage puts on engine
  design gripes. An engine gripe still never re-enters a build lane by
  the intake door: ``_file_sig_gripe`` writes no ``fix:code`` and no
  Claude-Code/human ``filed_by`` (gr591017 — the tag itself is no
  dispatch hold; holding it also held human-filed engine gripes).

A plan root is tagged and commented but never linked: ``land_slice``
takes a root's lowest ``related-to`` gripe as the ``resolved:`` target,
so a rescue link there would misfile the land.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from psycopg import Connection

from precis.errors import BadInput, NotFound
from precis.plans.logbook import log_plan_event
from precis.plans.nodes import (
    DISPATCH_HOLD_KEY,
    RESCUE_PASS_LOCK_KEY,
    any_verdict,
    finish_mint,
    node_kind,
    validate_plan_meta,
)
from precis.plans.templates import PENDING_SHA, REVIEW_TASK_CLASS
from precis.store.types import TODO_BODY_KIND, ChunkInsert, Tag
from precis.todo import BLOCKER_TERMINAL_STATUSES, TERMINAL_TODO_STATUSES
from precis.todo.guards import check_ask_meta
from precis.todo.views import _fetch_subtree
from precis.utils import handle_registry

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)

#: ``pg_advisory_xact_lock`` key (the "rescue__" bytes) serialising the
#: signature-gripe lookup+create inside :func:`enter_rescue`.
_SIG_LOCK_KEY = 0x7265736375655F5F

#: Gripe STATUS values that retire a signature gripe: a closed one is
#: never reused — the same failure surfacing again files a fresh gripe.
_TERMINAL_GRIPES: tuple[str, ...] = ("done", "won't-do", "abandoned", "wontfix")

#: Comment chunk kinds, mirroring ``handlers.todo._COMMENT_KIND`` /
#: ``handlers.gripe``'s (workers never import handlers).
_COMMENT_KIND = {"todo": "todo_comment", "gripe": "gripe_comment"}

#: Log lines kept on the evidence comment and the gripe body.
_LOG_TAIL_LINES = 40
#: Normalised signature-key length cap.
_KEY_CAP = 300

_HEX_RUN = re.compile(r"[0-9a-f]{7,}")
_DIGIT_RUN = re.compile(r"\d+")
_WS_RUN = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class Bound:
    """One failure class's bounds, as data (td574946 S1).

    ``retries`` is the budget a caller honours before rescuing (ruling
    2: attempt 2 on the same lane, attempt 3 climbs one rung, then
    rescue); ``engine`` marks the classes whose failure is the factory's
    own machinery — their gripe carries ``cluster:dark-factory``.
    """

    retries: int
    engine: bool
    note: str = ""


#: The failure classes a node can enter rescue under. Nothing reads the
#: table in S1 but ``enter_rescue``'s ``engine`` flag; callers land in
#: later slices.
BOUNDS: dict[str, Bound] = {
    "builder": Bound(retries=3, engine=False),
    "land": Bound(retries=3, engine=False),
    "review": Bound(retries=2, engine=False),
    "release": Bound(retries=2, engine=False),
    "lane": Bound(
        retries=0, engine=False, note="a lane waits on a deadline, not retries"
    ),
    "intake": Bound(retries=3, engine=False),
    "stalled": Bound(retries=0, engine=True),
    "cancelled": Bound(retries=0, engine=True),
    "terminal-root": Bound(retries=0, engine=True),
    "tick-raises": Bound(retries=0, engine=True),
    "tick-silent": Bound(retries=0, engine=True),
    "post-land-write": Bound(retries=0, engine=True),
    "wait-deadline": Bound(retries=0, engine=True),
    "infra": Bound(retries=0, engine=True),
}


@dataclass(frozen=True, slots=True)
class RescueEvidence:
    """What a caller knows about the failure.

    ``log_tail`` keeps only its last 40 lines on write. ``failing_test``
    wins the signature key, then ``error_line``, then the last non-empty
    ``log_tail`` line — in that order so the strongest identity leads.
    """

    step: str = ""
    log_tail: str = ""
    job: str | None = None
    diff_stat: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    failing_test: str | None = None
    error_line: str | None = None


@dataclass(frozen=True, slots=True)
class RescueResult:
    """What one ``enter_rescue`` call did.

    ``skipped`` non-empty means the call wrote nothing: the kill-switch
    reason, or the node's existing ``rescue:`` tag. ``tagged`` is this
    call's tag write; ``gripe_id`` the signature gripe the node joined
    (the node itself when it is a gripe); ``gripe_created`` whether this
    call filed it.
    """

    skipped: str = ""
    tagged: bool = False
    gripe_id: int | None = None
    gripe_created: bool = False


def _norm_key(text: str) -> str:
    """Collapse a signature key's volatile parts.

    Hex runs of 7+ chars → ``<sha>`` FIRST: a sha containing digits must
    still collapse as one blob — digit runs first would shatter it.
    Then digit runs → ``#`` (job ids, timestamps), whitespace collapsed,
    cut at 300 chars.
    """
    s = _HEX_RUN.sub("<sha>", text.lower())
    s = _DIGIT_RUN.sub("#", s)
    return _WS_RUN.sub(" ", s).strip()[:_KEY_CAP]


def _sig_key(cls: str, ev: RescueEvidence) -> tuple[str, str]:
    """``(normalised key, 12-char signature)`` for this failure."""
    key = ev.failing_test or ev.error_line
    if not key:
        tail = [ln for ln in ev.log_tail.splitlines() if ln.strip()]
        key = tail[-1] if tail else ""
    key = _norm_key(key)
    sig = hashlib.sha256(f"{cls}\n{key}".encode()).hexdigest()[:12]
    return key, sig


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-_LOG_TAIL_LINES:])


def _comment(
    store: Store, conn: Connection, ref_id: int, chunk_kind: str, text: str
) -> None:
    """Append ``text`` as the ref's next comment chunk (the
    ``gripe_dispatch._comment`` shape: ord = max ord + 1, append-only)."""
    row = conn.execute(
        "SELECT coalesce(max(ord), -1) + 1 FROM chunks WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()
    store.chunks.insert_chunks(
        ref_id,
        [
            ChunkInsert(
                ord=int(row[0]) if row else 0,
                text=text,
                meta={"chunk_kind": chunk_kind},
            )
        ],
        conn=conn,
    )


def _file_sig_gripe(
    store: Store,
    conn: Connection,
    cls: str,
    key: str,
    sig: str,
    node_handle: str,
    ev: RescueEvidence,
    bound: Bound,
) -> int:
    """Insert the signature gripe (the ``bounded_heal._file_cap_gripe``
    shape): one ref, one ``gripe_body`` chunk, ``STATUS:open``, the
    ``rescue-sig:<sig>`` + ``origin:factory-rescue`` tags — and
    ``cluster:dark-factory`` for an engine class. Never ``fix:code`` and
    never a Claude-Code/human ``filed_by``, so it can never be a
    ``gripe_dispatch.candidates`` row."""
    title = f"[rescue] {cls}: {key}"
    if len(title) > 200:
        title = title[:197].rstrip() + "…"
    body_lines = [
        f"rescue class: {cls}",
        f"signature key: {key}",
        f"first node: {node_handle}",
    ]
    if ev.job:
        body_lines.append(f"job: {ev.job}")
    if ev.step:
        body_lines.append(f"step: {ev.step}")
    if ev.branch:
        body_lines.append(f"branch: {ev.branch}")
    if ev.head_sha:
        body_lines.append(f"head: {ev.head_sha}")
    body_lines += ["", "log tail:", _tail(ev.log_tail)]
    ref = store.insert_ref(kind="gripe", slug=None, title=title, meta={}, conn=conn)
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(
                ord=0,
                text="\n".join(body_lines),
                meta={"chunk_kind": "gripe_body"},
            )
        ],
        conn=conn,
    )
    store.add_tag(
        ref.id,
        Tag.closed("STATUS", "open"),
        set_by="system",
        replace_prefix=True,
        conn=conn,
    )
    store.add_tag(ref.id, Tag.open(f"rescue-sig:{sig}"), set_by="system", conn=conn)
    store.add_tag(ref.id, Tag.open("origin:factory-rescue"), set_by="system", conn=conn)
    if bound.engine:
        store.add_tag(
            ref.id,
            Tag.open("cluster:dark-factory"),
            set_by="system",
            conn=conn,
        )
    return int(ref.id)


def _evidence_comment(cls: str, ev: RescueEvidence) -> str:
    lines = [f"rescue: {cls}"]
    if ev.job:
        lines.append(f"job: {ev.job}")
    if ev.step:
        lines.append(f"step: {ev.step}")
    if ev.branch or ev.head_sha:
        lines.append(f"branch: {ev.branch or '?'} @ {ev.head_sha or '?'}")
    if ev.diff_stat:
        lines += ["diff stat:", ev.diff_stat]
    lines += ["log tail:", _tail(ev.log_tail)]
    return "\n".join(lines)


def _live_sig_gripe(conn: Connection, sig: str) -> int | None:
    """The live gripe carrying ``rescue-sig:<sig>``, or ``None``."""
    row = conn.execute(
        """
        SELECT g.ref_id FROM refs g
         WHERE g.kind = 'gripe' AND g.retired_at IS NULL
           AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = g.ref_id AND t.namespace = 'OPEN'
                          AND t.value = %s)
           AND COALESCE(
                 (SELECT s.value FROM ref_tags rs
                    JOIN tags s ON s.tag_id = rs.tag_id
                   WHERE rs.ref_id = g.ref_id AND s.namespace = 'STATUS'
                   LIMIT 1),
                 'open') <> ALL(%s)
         ORDER BY g.ref_id LIMIT 1
        """,
        (f"rescue-sig:{sig}", list(_TERMINAL_GRIPES)),
    ).fetchone()
    return int(row[0]) if row else None


def _refusal_reason(hold: Any) -> str | None:
    """The reason a ``meta.dispatch_hold`` record is the tick's own
    refused mint — an unregistered job_type or a params-schema
    rejection, an engine defect no ruling answers (gr764807) — else
    ``None`` (no hold, or an ordinary dispatcher wait)."""
    if isinstance(hold, dict) and hold.get("refused"):
        return str(hold.get("reason") or "refused dispatch")
    return None


def _refusal(
    store: Store, ref_id: int, *, conn: Connection | None = None
) -> str | None:
    """``_refusal_reason`` on the CURRENT persisted ``dispatch_hold`` —
    read off the live row, never a plan snapshot: the snapshot ages
    over a pass and dispatch can stamp the refusal mid-pass, so the
    tag and ask transitions judge the live row (gr764807 review)."""
    ref = store.fetch_refs_by_ids([ref_id], include_deleted=False, conn=conn).get(
        ref_id
    )
    return _refusal_reason(ref.meta.get(DISPATCH_HOLD_KEY)) if ref is not None else None


def enter_rescue(
    store: Store,
    node: int,
    cls: str,
    evidence: RescueEvidence,
    *,
    expect_gate: dict[str, Any] | None = None,
) -> RescueResult:
    """Put ``node`` (a todo or gripe ref id) in RESCUE under class ``cls``.

    Writes, in order: the ``rescue:<cls>`` tag (once — a repeat call is
    a no-op), a ``related-to`` link to the signature gripe (never for a
    plan root — see the module docstring), the evidence comment. The
    signature gripe is found-or-filed under one transaction and the
    advisory lock, so N nodes on one signature share exactly one gripe;
    a node that IS a gripe (class ``intake``) is its own signature
    gripe — nothing is filed and no self-link is attempted. The tag
    check runs twice: once unlocked as a fast path, then again under
    the advisory lock so two racing calls on one node cannot both tag.
    A ``no-op:``/``moot:``/``validated:`` verdict line in the evidence's
    ``log_tail`` skips the whole rescue — a dropped-plan ruling is not
    a failure signature, no gripe is filed, no tag is set (gr602896).
    ``expect_gate`` is the gate spec a stall-pass caller judged — a
    stale read. Under the lock the row's live ``meta->'gate'`` and
    STATUS are rechecked through the one guarded helper's core
    (:func:`precis.workers.job_types.plan_dispatch._gate_write_recheck`):
    a spec rewritten since the read (the
    post-land fill, an ``edit``) owns its own verdict, so the old
    spec's closed verdict never tags the replacement nor files a gripe
    for its sha; a node that went terminal is never rescued either
    (gr807328 review).
    """
    from precis.workers.job_types import plan_dispatch as _pd

    reason = _pd.read_only_reason(store)
    if reason is not None:
        log.info("factory_rescue: read-only (%s) — no writes", reason)
        return RescueResult(skipped=reason)

    ref = store.fetch_refs_by_ids([node], include_deleted=False).get(node)
    if ref is None:
        raise NotFound(
            f"ref {node} not found (or retired)",
            next="enter_rescue takes a live todo or gripe ref id",
        )
    if ref.kind not in ("todo", "gripe"):
        raise BadInput(
            f"rescue takes a todo or gripe ref, got kind {ref.kind!r}",
            options=["todo", "gripe"],
        )

    open_tags = [str(t.value) for t in store.tags_for(node) if t.namespace == "open"]
    held = next((t for t in open_tags if t.startswith("rescue:")), None)
    if held is not None:
        return RescueResult(skipped=f"already in rescue ({held})")

    bound = BOUNDS.get(cls)
    if bound is None:
        raise BadInput(
            f"unknown rescue class {cls!r}",
            options=sorted(BOUNDS),
        )

    verdict = any_verdict(evidence.log_tail)
    if verdict is not None:
        # gr602896: a verdict line in the failure's log tail is a
        # dropped-plan ruling, not a failure signature — no gripe, no
        # tag; the tick's verdict step owns the close.
        return RescueResult(
            skipped=f"log tail carries a verdict ({verdict[0]}: {verdict[1][:120]})"
        )

    key, sig = _sig_key(cls, evidence)
    kind = str(ref.kind)
    node_handle = handle_registry.format_handle(kind, node)
    is_gripe = kind == "gripe"
    # A plan root carries ``plan:<its own id>``; linking it to the rescue
    # gripe would make land_slice._plan_gripe write ``resolved:`` on it.
    is_plan_root = f"plan:{node}" in open_tags

    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SIG_LOCK_KEY,))
        # Recheck under the lock: a racer that passed the unlocked check
        # while the winner was mid-transaction sees its committed
        # ``rescue:`` tag here (READ COMMITTED snapshots per statement).
        held = next(
            (
                str(t.value)
                for t in store.tags_for(node, conn=conn)
                if t.namespace == "open" and str(t.value).startswith("rescue:")
            ),
            None,
        )
        if held is not None:
            return RescueResult(skipped=f"already in rescue ({held})")
        if expect_gate is not None:
            # gr807328 review: the caller judged a spec it read
            # unlocked — a rewrite since (the post-land fill, an
            # ``edit``) owns its own verdict, so the old spec's closed
            # verdict must not tag the replacement nor file a gripe
            # for its sha; and a gate a concurrent close ended — the
            # tick's own ``_step_gates``, a hand ``done`` — is never
            # rescued. The recheck is the one guarded helper's core,
            # run on this transaction's connection.
            skip, status = _pd._gate_write_recheck(store, conn, node, expect_gate)
            if skip == "retired":
                return RescueResult(skipped="gate ref retired since the read")
            if skip == "spec-changed":
                return RescueResult(
                    skipped="gate spec changed since the read — no rescue"
                )
            if skip in ("terminal", "paused"):
                return RescueResult(skipped=f"STATUS:{status} under the lock")
        if is_gripe:
            gripe_id, gripe_created = node, False
        else:
            found = _live_sig_gripe(conn, sig)
            gripe_created = found is None
            gripe_id = (
                _file_sig_gripe(
                    store, conn, cls, key, sig, node_handle, evidence, bound
                )
                if found is None
                else int(found)
            )
        store.add_tag(node, Tag.open(f"rescue:{cls}"), set_by="system", conn=conn)
        if not is_gripe and not is_plan_root:
            store.add_link(
                src_ref_id=node,
                dst_ref_id=gripe_id,
                relation="related-to",
                set_by="system",
                conn=conn,
            )
        _comment(
            store, conn, node, _COMMENT_KIND[kind], _evidence_comment(cls, evidence)
        )
        if not is_gripe and not gripe_created:
            # A second or later node on one signature leaves a line on the
            # shared gripe naming the node and the commit it held.
            note = f"rescue: {cls} — {node_handle}"
            if evidence.branch:
                note += f" · branch {evidence.branch}"
            if evidence.head_sha:
                note += f" @ {evidence.head_sha}"
            _comment(store, conn, gripe_id, "gripe_comment", note)
    log.warning(
        "factory_rescue: %s -> %s (gripe %s, %s)",
        node_handle,
        cls,
        gripe_id,
        "filed" if gripe_created else "found",
    )
    return RescueResult(tagged=True, gripe_id=gripe_id, gripe_created=gripe_created)


# ── Stall watchdog (td574946 S2) ────────────────────────────────────
#
# ``run_stall_pass`` is the first caller of ``enter_rescue``: the
# ``factory_rescue_tick`` job's stall pass — DB-only but for one host
# read, a live job's session-log mtime (:func:`_job_log_at`, gr626270)
# — which the job's target host persists as ``meta.log_fresh_at`` and a
# local stat adds only when the pin says this host may hold the file
# (td639132) — and a stalled gate's evaluation, whose prod-head miss
# may fall back to a breaker-bounded GitHub ancestry check
# (:func:`precis.plans.gates.sha_deployed`, gr807328). It finds the
# plan nodes
# that went silent past their stage deadline and sends each to RESCUE —
# never dispatched, a cancelled newest job, queued/build/land/review
# overrunning (a queued job only once its ``(job_type, executor)``
# queue stops draining — a still-moving queue is a wait, gr625325), a
# sha-in-prod gate that never opens — at its deadline the pass evaluates
# the gate itself (``plan_dispatch._step_gates``'s own evaluator): an
# open verdict is the tick's missed close, healed done like the
# post-land-write fill; a still-closed verdict's reason rides the rescue
# signature so a deploy drought, a missing prod-head record and a
# malformed spec file different gripes (gr807328) — a root closed under
# an open node — a stale non-terminal job left under it is cleared
# ``STATUS:cancelled`` outright instead of rescued, linked onto the
# same signature gripe (gr730548) — a land's post-land write that
# never landed (recoverable
# when the build's ``landed:`` comment names the sha — the pass fills
# the gate itself first, gr576154, but never a ``landed:`` comment older
# than the REVERT handoff a review REVERT leaves on the build, td626034)
# — plus the ``tick-silent`` heartbeat
# on plan_dispatch itself. A hold is not a
# stall: ``waiting-for:``, ``halt``, paused, an open ask, ``rescue:`` or
# a live ``blocked-by`` target exempt a node — and so does a job-less
# node at a non-``open`` STATUS or under a ``claimed-by:`` lease, a
# hand-worked node the dispatch tick could never mint for (gr659982),
# and a live job parked on ``not_before`` — a run_slice outage park or
# a land_slice deferral — whose owning poll owns the wake (gr643076).
# The dispatcher's own deliberate silences are holds too (gr681342,
# review td688453): a queued job the ``parent_not_paused`` gate refuses
# (a ``_DOABLE_EXCLUSION_TAGS`` tag or a live ``claimed-by:`` lease on
# the parent), the coordinator's ``hold:no-dispatch``, the td603849
# file-overlap sequence (its mint queues; the claim loop skips the job
# until the blocker lands, gr702610), the free-failure backoff, a
# ``child-failed:``-latched transient park's ``retry_after``, a mint the
# tick's own registry/schema check refused (``dispatch_hold`` stamped
# ``refused``, an engine defect no ruling answers, gr764807) — and a
# queued job the claim loop can never take (gr685082, gr788297): its
# placement tokens (a pinned lane's ``<adapter>_bin``, td543917)
# advertised by no live host together, or every host able to take it
# stopped by an operator claim hold — the executor cap's hold-at-zero
# (``claim.executor_cap.<executor>[.<host>] = 0``, the arming runbook's
# gr752561 hold), a ``claim.max_running.<job_type> = 0`` type stop, or a
# live ``service_config`` reserve on a ``respect_reserve`` lane. The
# judgment reads the live job's own meta. A lane's park, backoff, cap or
# disabled state still permits claim. Submit parks or fails the row, so
# the queue-liveness rule still judges a silent queue it never drains.
# Release plans belong to
# ``release_poll::watch_stuck`` and are skipped. Read-only (kill switch
# or ``dry_run``) it lists ``would_rescue`` and writes nothing.

#: ``plan_dispatch`` is silent once its newest tick signal — a
#: ``worker_logs`` pass heartbeat or a succeeded job's STATUS stamp —
#: is this old, with the recurring tick todo's own signals as the
#: second source (the todo is rescued once, class ``tick-silent``).
TICK_SILENT_AFTER = timedelta(minutes=30)

#: ``worker_logs`` identities a dispatcher tick records liveness under:
#: ``plan_tick`` is the lane ticker's pass (``cli/worker._plan_tick_pass``
#: mints ``payload.handler='plan_tick'`` rows each cycle); ``plan_dispatch``
#: covers the pass ever registering under the service's own name. Same
#: name list ``health_checks.liveness_by_handler`` would answer for.
_TICK_PASS_NAMES: tuple[str, ...] = ("plan_tick", "plan_dispatch")

#: Per-stage stall deadlines. Release stages are deliberately absent —
#: ``release_poll::watch_stuck`` owns them. The ``queued`` deadline is a
#: QUEUE-liveness bound, not a per-job age bound: a queued job is silent
#: by construction, so it rescues only when the queue itself has not
#: moved in the window (:func:`_queue_moved_at`, gr625325) — a draining
#: queue makes any wait inside it a hold.
STAGE_DEADLINES: dict[str, timedelta] = {
    "idle": timedelta(minutes=20),
    "queued": timedelta(minutes=30),
    "build": timedelta(hours=5),
    "land": timedelta(hours=6),
    "review": timedelta(minutes=45),
    "gate": timedelta(hours=72),
}

_NOTES_CAP = 60


@dataclass
class StallResult:
    """What one stall pass did (or, read-only, would have done).

    ``rescued`` / ``would_rescue`` carry ``(ref id, class, stage)``;
    ``held`` counts the judged-shaped nodes an exemption covered;
    ``read_only`` is the kill-switch reason that forced the dry run.
    """

    dry_run: bool
    read_only: str | None = None
    rescued: list[tuple[int, str, str]] = field(default_factory=list)
    would_rescue: list[tuple[int, str, str]] = field(default_factory=list)
    held: int = 0
    notes: list[str] = field(default_factory=list)
    #: Builds this pass's rescues freed from a file-overlap hold, with the
    #: hold's reason (:func:`_release_overlap`, gr778684).
    freed: dict[int, str] = field(default_factory=dict, repr=False)

    def counts(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rescued": len(self.rescued),
            "would_rescue": len(self.would_rescue),
            "held": self.held,
            "dry_run": self.dry_run,
        }
        if self.read_only:
            out["read_only"] = self.read_only
        return out

    def summary(self) -> str:
        return (
            f"factory_rescue_tick: rescued={len(self.rescued)} "
            f"would_rescue={len(self.would_rescue)} held={self.held} "
            f"dry_run={self.dry_run}"
        )

    def render(self) -> str:
        lines = [self.summary()]
        if self.read_only:
            lines.append(
                f"read-only ({self.read_only}): would_rescue lists what it "
                "would rescue; nothing was written"
            )
        shown = self.notes[:_NOTES_CAP]
        lines += [f"- {n}" for n in shown]
        if len(self.notes) > len(shown):
            lines.append(f"- … {len(self.notes) - len(shown)} more")
        return "\n".join(lines)


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _held_tags(open_tags: Any, *, ignore: str | None = None) -> str | None:
    """The hold an open tag grants, or ``None`` — spec ruling 1.

    ``ignore`` skips a prefix the caller accounts for itself (the rescue
    pass passes ``"rescue:"`` — being in rescue is why the node is
    judged, never a hold)."""
    for v in open_tags:
        if ignore is not None and str(v).startswith(ignore):
            continue
        if str(v).startswith("waiting-for:"):
            return f"waiting-for ({v})"
        if v == "halt" or str(v).startswith("halt:"):
            return f"halt ({v})"
        # ``rescue:`` only — ``rescue-sig:`` is a different tag.
        if str(v).startswith("rescue:"):
            return f"in rescue ({v})"
        if v == "ask-user" or str(v).startswith("ask-user:"):
            return f"ask-user ({v})"
    return None


def _held_in_plan(plan: Any, n: Any) -> str | None:
    held = _held_tags(n.open_tags)
    if held:
        return held
    if plan.paused(n):
        return "paused"
    if plan.open_asks(n):
        return "an open ask blocks it"
    if plan.blocked(n):
        return "blocked-by a live node"
    return None


def _ancestor_ids(conn: Any, ref_id: int) -> list[int]:
    """The parent chain above ``ref_id`` (the ``_held_db`` walk, 12 deep)."""
    ancestors: list[int] = []
    seen = {ref_id}
    cur = ref_id
    for _ in range(12):
        row = conn.execute(
            "SELECT parent_id FROM refs WHERE ref_id = %s", (cur,)
        ).fetchone()
        if row is None or row[0] is None or int(row[0]) in seen:
            break
        cur = int(row[0])
        seen.add(cur)
        ancestors.append(cur)
    return ancestors


def _held_db(store: Store, ref_id: int) -> str | None:
    """``_held_in_plan`` for a node no ``_Plan`` covers (the tick todo)."""
    open_tags = [str(t.value) for t in store.tags_for(ref_id) if t.namespace == "open"]
    held = _held_tags(open_tags)
    if held:
        return held
    with store.pool.connection() as conn:
        ids = [ref_id, *_ancestor_ids(conn, ref_id)]
        paused = conn.execute(
            """
            SELECT 1 FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t USING (tag_id)
             WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
               AND t.namespace = 'STATUS' AND t.value = 'paused' LIMIT 1
            """,
            (ids,),
        ).fetchone()
        if paused:
            return "paused"
        live_blocker = conn.execute(
            """
            SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE l.src_ref_id = ANY(%s) AND l.relation = 'blocked-by'
               AND b.retired_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
             LIMIT 1
            """,
            (ids, sorted(BLOCKER_TERMINAL_STATUSES)),
        ).fetchone()
        if live_blocker:
            return "blocked-by a live node"
        ask = conn.execute(
            """
            SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE l.src_ref_id = %s AND l.relation = 'blocked-by'
               AND b.retired_at IS NULL
               AND (b.meta ? 'ask' OR EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = b.ref_id AND t.namespace = 'OPEN'
                        AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')))
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
             LIMIT 1
            """,
            (ref_id, sorted(BLOCKER_TERMINAL_STATUSES)),
        ).fetchone()
    if ask:
        return "an open ask blocks it"
    return None


def _signal_rows(store: Store, ids: list[int]) -> dict[int, tuple[Any, ...]]:
    """``{ref_id: (created_at, tag_set, chunk_at, event_at)}`` — the
    signal sources of the stall clock, one query for every ref.

    The rescue pass's own bookkeeping never counts (gr764807): on a
    non-job ref the OPEN ``rescue:*`` tag rows and comment chunks
    opening ``rescue:`` are excluded — the evidence comment, every
    ``rescue:`` note the pass leaves, the tag itself. One such comment
    resetting the clock re-tripped the node it explained on every pass
    (175 of gr697793's 190). A job's rows are unfiltered: a claimed,
    logging job is live regardless."""
    if not ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.created_at,
                   (SELECT max(rt.created_at) FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND (r.kind = 'job' OR t.namespace <> 'OPEN'
                            OR t.value NOT LIKE 'rescue:%%')),
                   (SELECT max(c.created_at) FROM chunks c
                     WHERE c.ref_id = r.ref_id
                       AND (r.kind = 'job'
                            OR c.chunk_kind
                               NOT IN ('todo_comment', 'gripe_comment')
                            OR c.text NOT LIKE 'rescue:%%')),
                   (SELECT max(e.ts) FROM ref_events e
                     WHERE e.ref_id = r.ref_id)
              FROM refs r WHERE r.ref_id = ANY(%s)
            """,
            (ids,),
        ).fetchall()
    return {int(r[0]): tuple(r[1:]) for r in rows}


def _unblocked_at(store: Store, plan: Any, n: Any) -> datetime | None:
    """When the node's newest ``blocked-by`` predecessor went terminal.

    A node blocked on its build is not dispatchable until the build is
    done, so its idle clock cannot start before that moment (gr586180:
    a reviewer that sat blocked for 2 h was "146 min idle" 25 s after
    the build landed). Covers the node's own ``blocked-by`` targets and
    its ancestors' — the same set ``_Plan.blocked`` waits on — and only
    targets already terminal; the STATUS tag stamp is the done time."""
    done_ids = [
        b.id
        for node in (n, *plan.ancestors(n))
        for b in plan.blockers.get(node.id, [])
        if plan.status_of(b) in BLOCKER_TERMINAL_STATUSES
    ]
    if not done_ids:
        return None
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT max(rt.created_at) FROM ref_tags rt
              JOIN tags t USING (tag_id)
             WHERE rt.ref_id = ANY(%s) AND t.namespace = 'STATUS'
            """,
            (done_ids,),
        ).fetchone()
    return row[0] if row is not None else None


def _job_log_at(j: Any) -> datetime | None:
    """Newest observed mtime of a detached job's session log, or ``None``.

    The log lives on the job's TARGET host: the owning ssh_node poll
    stats it each pass and persists ``meta.log_fresh_at`` — the
    cluster-wide signal this unpinned tick reads (td639132: a watchdog
    claimed by another host statting ``compute_handle.log`` locally saw
    only its own filesystem, so fresh builder logs were invisible and
    live builds still rescued on DB silence). A direct stat still counts
    when this host may hold the file — the job unpinned, or pinned to
    ``PRECIS_NODE`` — covering the window before a job's first stamp
    lands (gr626270): a run_slice session writes its progress to the
    log, not to job events, so a build whose log still moves is alive
    past its last DB stamp, and one whose log stopped is dead at the
    deadline whether or not its pid still lives."""
    stamps: list[datetime] = []
    raw = j.meta.get("log_fresh_at")
    if isinstance(raw, str):
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            stamp = None
        if stamp is not None:
            stamps.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC))
    handle = j.meta.get("compute_handle")
    if isinstance(handle, dict):
        params = j.meta.get("params")
        pinned = params.get("target_node") if isinstance(params, dict) else None
        path = handle.get("log")
        if (
            isinstance(path, str)
            and path
            and (pinned is None or pinned == os.environ.get("PRECIS_NODE"))
        ):
            try:
                stamps.append(datetime.fromtimestamp(Path(path).stat().st_mtime, UTC))
            except OSError:
                pass
    return max(stamps) if stamps else None


#: The ``not_before`` stamp shape every parking plugin writes on
#: ``meta.compute_handle`` (run_slice's ``_NOT_BEFORE_FMT``; land_slice,
#: ci_rerun and release_confirm's ``_TS_FMT``).
_PARK_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _job_parked_until(j: Any) -> datetime | None:
    """When a parked job's silence clock restarts — the ``not_before``
    stamp on its compute handle — or ``None``.

    A plugin that defers parks the live job: ``not_before`` on the
    handle, no process, the owning poll resubmitting at the stamp —
    run_slice's outage park (a lane's quota window closed on the
    session), land_slice's refusal deferral, ci_rerun's settle. Silence
    until then is the park doing its work, not a stall (gr643076: a
    quota park to 11:00Z was rescued at 05:10Z on 306 min of engineered
    silence). The stamp joins the signal set the way ``unblocked_at``
    does: a future one holds the node; a past one re-zeros the deadline
    at the relaunch instant, so the first slow signal after a long park
    is not a stall either. An unreadable stamp adds nothing — the poll
    itself reads one as due-now, so the job is judged like any other."""
    handle = j.meta.get("compute_handle")
    if not isinstance(handle, dict):
        return None
    raw = handle.get("not_before")
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw), _PARK_TS_FMT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _node_signals(
    n: Any,
    jobs: list[Any],
    rows: dict[int, tuple[Any, ...]],
    unblocked_at: datetime | None = None,
) -> tuple[datetime, str, list[str]]:
    """``(newest ts, its label, the log lines)`` — the newest signal of a
    node is the latest of its created_at, its tag set times, its newest
    comment chunk, its newest event, per child job its created_at,
    STATUS stamp, newest chunk, newest event and park relaunch instant
    (:func:`_job_parked_until`, gr643076), the node's session-log mtime
    once (:func:`_job_log_at`, the newest over its jobs — one per-todo
    log, gr681342), and ``unblocked_at`` — when its
    newest ``blocked-by`` predecessor finished (the idle clock starts
    when the node became dispatchable, not when it was created)."""
    signals: list[tuple[str, datetime]] = []
    created, tag_set, chunk_at, event_at = rows.get(n.id, (n.created_at,) + (None,) * 3)
    signals.append(("todo created", created))
    if unblocked_at is not None:
        signals.append(("blocked-by predecessor done", unblocked_at))
    if tag_set is not None:
        signals.append(("tag set", tag_set))
    if chunk_at is not None:
        signals.append(("newest comment", chunk_at))
    if event_at is not None:
        signals.append(("newest event", event_at))
    node_log_at: datetime | None = None
    for j in jobs:
        jrow = rows.get(j.id)
        jcreated = jrow[0] if jrow else j.created_at
        signals.append((f"job jo{j.id} created", jcreated))
        if jrow is not None and jrow[1] is not None:
            signals.append((f"job jo{j.id} status set", jrow[1]))
        if jrow is not None and jrow[2] is not None:
            signals.append((f"job jo{j.id} newest comment", jrow[2]))
        if jrow is not None and jrow[3] is not None:
            signals.append((f"job jo{j.id} newest event", jrow[3]))
        log_at = _job_log_at(j)
        if log_at is not None and (node_log_at is None or log_at > node_log_at):
            node_log_at = log_at
        parked_at = _job_parked_until(j)
        if parked_at is not None:
            signals.append((f"job jo{j.id} parked until", parked_at))
    if node_log_at is not None:
        # One per-todo session log (run_slice.log) serves every job of the
        # node, so each job "reading" the same mtime was one signal
        # repeated and read as per-job liveness (gr681342).
        signals.append(("node log mtime", node_log_at))
    label, ts = max(signals, key=lambda s: s[1])
    lines = [f"signals for td{n.id}:"] + [f"- {lbl}: {_iso(t)}" for lbl, t in signals]
    return ts, label, lines


def _job_signals(
    j: Any, rows: dict[int, tuple[Any, ...]]
) -> tuple[datetime, str, list[str]]:
    """``(newest ts, its label, the log lines)`` for a job judged on its
    own — the ``_node_signals`` per-job signal set: created, STATUS
    stamp, newest comment, newest event, session-log mtime and park
    relaunch instant (:func:`_job_parked_until`)."""
    jrow = rows.get(j.id)
    signals: list[tuple[str, datetime]] = [
        ("job created", jrow[0] if jrow is not None else j.created_at)
    ]
    if jrow is not None:
        if jrow[1] is not None:
            signals.append(("status set", jrow[1]))
        if jrow[2] is not None:
            signals.append(("newest comment", jrow[2]))
        if jrow[3] is not None:
            signals.append(("newest event", jrow[3]))
    log_at = _job_log_at(j)
    if log_at is not None:
        signals.append(("log mtime", log_at))
    parked_at = _job_parked_until(j)
    if parked_at is not None:
        signals.append(("parked until", parked_at))
    label, ts = max(signals, key=lambda s: s[1])
    lines = [f"signals for jo{j.id}:"] + [f"- {lbl}: {_iso(t)}" for lbl, t in signals]
    return ts, label, lines


def _queue_moved_at(store: Store, job_type: str, executor: str) -> datetime | None:
    """When the queue ``(job_type, executor)`` last drained — the newest
    durable CLAIM stamp of a same-cohort job: ``meta.last_claimed_at``
    (re-stamped on every successful claim — the stamp that keeps the
    clock honest through a yield → re-queue → re-claim, gr625325 review),
    ``meta.started_at`` (the first claim, set-if-absent at the
    lease-identity stamp — covers jobs claimed before
    ``last_claimed_at`` shipped), or a ``meta.reclaims[].at`` reclaim
    instant.

    A queued job's own signals stop at mint — sitting queued IS its
    state — so the queue's drain is the liveness signal (gr625325: 195
    validate chains unblocked by one deploy minted 148 queued jobs; 32
    ``run_slice`` waits filed twelve moot showstopper asks). The cohort
    is both keys: claims draw per executor, and another type's drain
    does not shorten this type's backlog. The current STATUS row cannot
    stand in for a claim: a STATUS write is DELETE+INSERT, so a
    completion or cancellation re-dates the row (a mass-cancel reads as
    a fresh drain while nothing was claimed), and a yield/re-queue puts
    the row back on a claimable value — erasing the stamp of the claim
    that just happened and making a live queue read as dead. Only the
    meta claim stamps survive both rewrites. ``None`` — the queue never
    moved, or a job too malformed to name its queue — falls back to the
    plain deadline, so a lone queued job still rescues on schedule."""
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT max(ts) FROM (
                SELECT precis_try_timestamptz(r.meta->>'last_claimed_at') AS ts
                  FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND r.meta->>'executor' = %s
                UNION ALL
                SELECT precis_try_timestamptz(r.meta->>'started_at') AS ts
                  FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND r.meta->>'executor' = %s
                UNION ALL
                SELECT precis_try_timestamptz(rc.elem->>'at')
                  FROM refs r
                  JOIN LATERAL jsonb_array_elements(
                         COALESCE(r.meta->'reclaims', '[]'::jsonb)
                       ) AS rc(elem) ON TRUE
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND r.meta->>'executor' = %s
            ) claims
            """,
            (
                job_type,
                executor,
                job_type,
                executor,
                job_type,
                executor,
            ),
        ).fetchone()
    return row[0] if row is not None else None


def _gate_kind(n: Any) -> str | None:
    gate = n.meta.get("gate") or {}
    return str(gate.get("kind")) if isinstance(gate, dict) else None


def _is_sha_gate(n: Any) -> bool:
    return node_kind(n.meta) == "gate" and _gate_kind(n) == "sha-in-prod"


def _lane_verdict(
    store: Store, now: datetime, plan: Any, n: Any, params: dict[str, Any]
) -> str | None:
    """``None`` to judge normally; the ``error_line`` for a no-fit stall;
    ``"parked …"`` when all enabled fit lanes are unavailable (the live
    jobs on them are judged by their own deadlines).

    A reviewer without a lane pin is judged on the pick
    ``plan_dispatch._review_lane`` would make — the same three tables,
    shrunk first by every build vendor, then by the original builder's
    alone, then the full table. Each unsuccessful pick advances to the
    next table. A silent reviewer with an available fallback lane is
    subject to the normal stall deadline.
    """
    from precis.plans import lanes as _lanes
    from precis.workers.job_types import plan_dispatch as pd

    lane_table = _lanes.load_lanes(store)
    task_class = str(n.meta.get("task_class") or "code")
    vendors: tuple[str, ...] = ()
    if pd._is_reviewer(n) and "lane" not in params:
        task_class = REVIEW_TASK_CLASS
        vendors = pd._builder_vendors(plan, n, lane_table)
    fit = [ln for ln in lane_table if ln.enabled and ln.fits(task_class)]
    if not fit:
        return f"no enabled lane fits {task_class}"
    counts = _lanes.live_lane_counts(store)
    backoffs = _lanes.lane_backoffs(store, now)
    for _, table in pd._review_lane_tables(lane_table, vendors):
        if (
            _lanes.pick_lane(
                store, task_class, lanes=table, counts=counts, backoff=backoffs
            )
            is not None
        ):
            return None
    full = sorted(ln.name for ln in fit if counts.get(ln.name, 0) >= ln.cap)
    backed = sorted(ln.name for ln in fit if ln.name in backoffs)
    parked = sorted(ln.name for ln in fit if ln.parked)
    reasons = [
        f"{reason}: {', '.join(names)}"
        for reason, names in (
            ("full", full),
            ("backed off", backed),
            ("parked", parked),
        )
        if names
    ]
    return f"parked ({', '.join(reasons) or 'fit lanes busy'})"


#: How long past a dispatcher hold's end (free backoff, a transient
#: ``child-failed:`` park's ``retry_after``) the node still reads as
#: waiting: the tick runs about once a minute, so a node this far past
#: its ready time with no job minted is a real stall.
#: The idle clock restarts at the hold's end with this window, not the
#: 20-minute stage deadline (gr681342).
DISPATCH_GRACE = timedelta(minutes=5)


def _retry_after(j: Any) -> datetime | None:
    """The job's ``meta.retry_after`` (ISO, stamped by ``record_failure``
    on a transient failure), or ``None`` when absent or unreadable."""
    raw = j.meta.get("retry_after")
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _transient_park(n: Any, jobs: list[Any]) -> tuple[datetime, str] | None:
    """``(wake, reason)`` for ``n``'s ``child-failed:``-latched transient
    park, or ``None``.

    ``meta.retry_after`` binds ONLY this park — mirror of
    :func:`precis.workers.sweeper._transient_retry_after`: every job a
    live ``child-failed:<id>`` tag names must be one of the node's jobs
    and carry the stamp; the wake is the latest of them, and one named
    job without it returns to the exponential cool-down's rules. The
    dispatch tick never reads the stamp — ``plan_dispatch._EXCLUSIONS``
    drops ``child-failed:`` precisely so the tick owns plan retries —
    so a bare ``retry_after`` on the newest job is no hold; honouring
    one parked a genuinely stalled node for the stamp's whole horizon
    (review td688453)."""
    latched = [v for v in n.open_tags if v.startswith("child-failed:")]
    if not latched:
        return None
    by_id = {j.id: j for j in jobs}
    stamps: list[datetime] = []
    for v in sorted(latched):
        tail = v.split(":", 1)[1]
        job = by_id.get(int(tail)) if tail.isdigit() else None
        stamp = _retry_after(job) if job is not None else None
        if stamp is None:
            return None
        stamps.append(stamp)
    ids = [v.split(":", 1)[1] for v in sorted(latched)]
    return max(stamps), f"retry_after on {', '.join(f'jo{i}' for i in ids)}"


#: A gap between ``plan_dispatch`` tick heartbeats longer than this is
#: dispatcher downtime, not a slow pass (gr764807). Well under
#: ``TICK_SILENT_AFTER`` — the dead-tick alarm — and well over the
#: service's per-cycle spacing.
_TICK_GAP_AFTER = timedelta(minutes=15)


def _tick_dead_time(store: Store, since: datetime, now: datetime) -> timedelta:
    """How much of ``[since, now]`` the ``plan_dispatch`` tick was
    provably not ticking (gr764807): heartbeat gaps longer than
    ``_TICK_GAP_AFTER``, each gap less the grace a slow pass keeps,
    plus the same excess in the silence after the newest beat.

    A ``worker_logs`` row is a beat only for a completed,
    dispatch-capable pass — the runner's digest row carrying every
    ``PassResult.counts()`` key, ``report_only`` false, no ``skipped``
    and no error (gr764807 review). A throttled call mints a bare
    zero-counts row, a lock-skipped or read-only pass reports without
    ticking, and a crashed pass is the downtime itself: all four minted
    rows would otherwise erase the gap they prove. A succeeded
    ``plan_dispatch`` job's STATUS stamp is a beat only when its
    ``meta.plan_dispatch`` (the pass's own ``counts()``) says the pass
    ran — not a dry run, not skipped.

    No beat at or before the end of the window
    returns 0: unmeasurable downtime is never discounted. The shape
    this answers is a long silence BETWEEN beats — the 2026-11-16/17
    landing freeze and outage, whose hours the idle clock counted as
    the node's own."""
    from precis.workers.job_types import plan_dispatch as pd

    # The producer's own list: ``cli/worker._plan_tick_pass`` merges
    # every ``counts()`` key but ``dry_run`` into ``BatchResult.extra``,
    # so a row carrying all of them ran a real pass.
    count_keys = sorted(
        k for k in pd.PassResult(dry_run=False).counts() if k != "dry_run"
    )
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            WITH beats AS NOT MATERIALIZED (
                SELECT rt.created_at AS ts
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = 'plan_dispatch'
                   AND r.meta->'plan_dispatch'->>'dry_run' = 'false'
                   AND NOT (r.meta->'plan_dispatch' ? 'skipped')
                   AND t.namespace = 'STATUS' AND t.value = 'succeeded'
                   AND rt.created_at <= %s
                UNION ALL
                SELECT ts FROM worker_logs
                 WHERE ((payload ? 'handler'
                         AND payload->>'handler' = ANY(%s))
                        OR pass = ANY(%s))
                   AND payload ?& %s::text[]
                   AND payload->>'report_only' = 'false'
                   AND NOT (payload ? 'skipped')
                   AND NOT (payload ? 'error')
                   AND NOT (payload ? 'error_class')
                   AND ts <= %s
            )
            SELECT ts FROM beats WHERE ts > %s
            UNION ALL
            SELECT max(ts) FROM beats WHERE ts <= %s
            ORDER BY ts
            """,
            (
                now,
                list(_TICK_PASS_NAMES),
                list(_TICK_PASS_NAMES),
                count_keys,
                now,
                since,
                since,
            ),
        ).fetchall()
    beats = [ts for (ts,) in rows if ts is not None]
    dead = timedelta(0)
    prev = None
    for ts in [*beats, now]:
        if prev is not None:
            dead += max(timedelta(0), ts - max(since, prev + _TICK_GAP_AFTER))
        prev = ts
    return dead


def _dispatcher_hold(
    now: datetime, plan: Any, n: Any, jobs: list[Any]
) -> tuple[datetime, str] | None:
    """``(ready time, reason)`` while the dispatcher is deliberately not
    minting for this node, or ``None``. Two holds: the free-failure
    backoff (:func:`plan_dispatch.free_backoff_ready_at`, the dispatch
    step's own formula) and a ``child-failed:``-latched transient park
    (:func:`_transient_park`, the sweeper's own wake time — the only
    place ``meta.retry_after`` binds). The later ready time wins, and a
    hold still counts for :data:`DISPATCH_GRACE` after its end (the
    idle clock restarts there)."""
    from precis.workers.job_types import plan_dispatch as pd

    newest = jobs[-1] if jobs else None
    if newest is None:
        return None
    holds: list[tuple[datetime, str]] = []
    free_reason, run = pd._free_run(plan, n)
    if free_reason is not None:
        ready = pd.free_backoff_ready_at(newest.created_at, run)
        if ready is not None:
            holds.append((ready, f"free-backoff: '{free_reason}' x{run}"))
    retry = _transient_park(n, jobs)
    if retry is not None:
        holds.append(retry)
    live = [h for h in holds if now < h[0] + DISPATCH_GRACE]
    return max(live, key=lambda h: h[0]) if live else None


def _no_dispatch_hold(plan: Any, n: Any) -> str | None:
    """``hold:no-dispatch`` on ``n`` or an ancestor — the coordinator's
    park rides the whole subtree through the tick's exclusion walk
    (``plan_dispatch._excluded``; gr645524). The reason names the tag's
    holder."""
    for node in (n, *plan.ancestors(n)):
        if "hold:no-dispatch" in node.open_tags:
            return "hold:no-dispatch" + (f" on td{node.id}" if node is not n else "")
    return None


def _overlap_hold(store: Store, plan: Any, n: Any) -> str | None:
    """The td603849 file-overlap hold's reason while a started, unlanded
    build in the same repo touches a file this build's brief names (the
    same repo-relative path; ``dispatch_score.shared_files``) — the mint
    is not refused: the build's job queues and the executor claim loop
    skips it until the blocker is on main (gr702610). The claim's own
    read (``plan_dispatch._overlap_holds``) for this one candidate, so
    the reason never names a hold the claim does not apply (gr734976:
    this used to read file names from builder handoffs and ignored the
    land target): only ``run_slice`` tasks wait (generators commit
    nothing), a node never holds itself, and the blocker's governing
    ``repo:`` and land target must match."""
    from precis.workers.job_types import plan_dispatch as pd

    started = pd._started_slices(store)
    started.pop(n.id, None)
    if not started:
        return None
    hit = pd._overlap_holds(plan, store, started, [n]).get(n.id)
    if hit is None:
        return None
    hid, shared = hit
    return _overlap_text(hid, started[hid].state, shared)


def _overlap_text(hid: int, state: str, shared: frozenset[str]) -> str:
    """The overlap hold's reason line: holder, its state, the shared files."""
    named = sorted(p for p in shared if "/" in p) or sorted(shared)
    return (
        f"file-overlap hold — waits on td{hid} ({state}): both "
        f"touch {', '.join(f'`{p}`' for p in named[:3])}"
        f"{' …' if len(named) > 3 else ''}; claims once td{hid} "
        "is on main"
    )


#: Event a build freed by a rescue gets (on its queued ``run_slice`` job,
#: else on the todo): the newest-signal read (:func:`_signal_rows`)
#: counts it, so the build's silence is measured from the release
#: (gr778684).
OVERLAP_RELEASED_EVENT = "overlap-hold-released"


def _overlap_waiter(plan: Any, m: Any) -> tuple[bool, Any]:
    """``(waits, job)``: ``m`` is in one of the two shapes a file-overlap
    hold keeps waiting — no live job (an idle build, ``job`` ``None``) or
    a queued ``run_slice`` (``job``)."""
    from precis.workers.job_types import plan_dispatch as pd

    if m.status in TERMINAL_TODO_STATUSES:
        return False, None
    live = next(
        (x for x in reversed(plan.jobs(m)) if x.status not in pd._JOB_TERMINAL),
        None,
    )
    if live is None:
        return True, None
    if live.status == "queued" and live.meta.get("job_type") == "run_slice":
        return True, live
    return False, None


def _release_overlap(
    store: Store, plan: Any, res: StallResult, before: dict[int, Any]
) -> None:
    """After a rescue write: every build anywhere in the plan that a
    holder the rescue released (in ``before``, the holders read just
    before the write, and gone now) was blocking, and that no remaining
    holder still blocks, gets :data:`OVERLAP_RELEASED_EVENT` and lands in
    :attr:`StallResult.freed` (gr778684). Written here rather than when
    the build is judged, so the judging order does not matter: a build
    judged earlier in the pass was parked by the live hold, and its clock
    still restarts at the release. Once per build per pass."""
    from precis.workers.job_types import plan_dispatch as pd

    after = pd._started_slices(store)
    if set(after) >= set(before):
        return  # the rescue released no holder: nothing to scan
    released = {hid: s for hid, s in before.items() if hid not in after}
    waiters: dict[int, tuple[Any, Any]] = {}
    for m in plan.todos():
        waits, job = _overlap_waiter(plan, m)
        if waits and m.id not in res.freed:
            waiters[m.id] = (m, job)
    if not waiters:
        return
    hits = pd._overlap_holds(plan, store, released, [m for m, _w in waiters.values()])
    if not hits:
        return
    # Every remaining holder, a freed waiter that holds files itself
    # included (``_overlap_holds`` never lets a node hold itself).
    still = pd._overlap_holds(plan, store, after, [waiters[i][0] for i in hits])
    for mid, (hid, shared) in sorted(hits.items()):
        if mid in still:
            continue
        m, job = waiters[mid]
        text = _overlap_text(hid, released[hid].state, shared)
        store.append_event(
            job.id if job is not None else mid,
            source="factory_rescue",
            event=OVERLAP_RELEASED_EVENT,
            payload={"todo": mid, "holder": hid, "hold": text},
        )
        res.freed[mid] = text
        res.notes.append(
            f"td{mid}: {text} until this pass's rescue released it — "
            "the stall clock restarts at the release"
        )


def _parent_gate_tag(store: Store, now: datetime, n: Any) -> str | None:
    """The open tag on ``n`` that makes ``parent_not_paused`` refuse to
    claim its jobs, or ``None`` — the shared ``_DOABLE_EXCLUSION_TAGS``
    set plus a live ``claimed-by:`` lease (``ref_tags.expires_at`` in
    the future, matching the clause's lease arm; an unstamped legacy
    claim row does not gate). A terminal parent is exempt, as in the
    gate itself (gr575883)."""
    from precis.store._todo_sql import _DOABLE_EXCLUSION_TAGS

    if n.status in TERMINAL_TODO_STATUSES:
        return None
    for v in n.open_tags:
        for t in _DOABLE_EXCLUSION_TAGS:
            if v == t or (t.endswith(":") and v.startswith(t)):
                return str(v)
    if not any(v.startswith("claimed-by:") for v in n.open_tags):
        return None
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
             WHERE rt.ref_id = %s AND t.namespace = 'OPEN'
               AND t.value LIKE 'claimed-by:%%'
               AND rt.expires_at IS NOT NULL AND rt.expires_at > %s
             ORDER BY rt.expires_at DESC LIMIT 1
            """,
            (n.id, now),
        ).fetchone()
    return str(row[0]) if row else None


#: Executors whose claim honors the operator reserve (``respect_reserve``
#: at the ``claim_executor_jobs`` call sites — ``ssh_node``,
#: ``claude_docker``, ``job_inproc``): a live ``service_config``
#: ``reserve`` row on the claiming host or ``*`` stops their fresh claims.
_RESERVE_CLAIM_EXECUTORS: tuple[str, ...] = (
    "ssh_node",
    "claude_docker",
    "job_inproc",
)


def _queued_claim_hold(store: Store, j: Any) -> str | None:
    """Why the claim loop cannot take this queued job right now, or
    ``None`` when a live host can claim it (the silence is the queue's).

    A queued job's claim holds, read off the LIVE job's own ``meta``
    (``job_type``, ``executor``, ``params``, ``adapter``) — never the
    todo's current op or lane: a land stays judged as a land, and a pin
    the job never carried is not invented.

    * the placement gate (td543917, ``_common._placement_ok``): a
      ``run_slice`` pinned to a lane, or stamped ``meta.adapter`` by a
      prior submit, needs that adapter's ``<a>_bin`` token — a job whose
      tokens no live host advertises together is never claimed
      (gr685082);
    * the operator claim holds that stop every host able to take it
      (gr788297): the executor cap's hold-at-zero — ``claim.executor_cap.
      <executor>[.<host>] = 0``, the arming runbook's gr752561 hold that
      ``plan_dispatch._zero_cap_hosts`` already names — a
      ``claim.max_running.<job_type> = 0`` type stop, and a live
      ``service_config`` reserve on a ``respect_reserve`` lane. The
      ``target_node`` pin narrows "every host" to the pinned one.

    A lane's park, backoff, cap or disabled state is NOT a claim hold. The
    claim takes such a row without reading any of them; the lane's verdict
    is made at submit (``run_slice.submit`` parks it into ``waiting_time``
    or fails it). Neither is a busy lane at its running cap — a full lane
    drains on a completion, the same way a draining queue does (gr625325).
    Those queued rows get no exemption, so a silent queue the claim never
    drains still rescues (gr685082).
    """
    from precis.workers.executors import _common
    from precis.workers.service_config import reserve_active

    meta = j.meta
    pin = (meta.get("params") or {}).get("target_node")
    executor = str(meta.get("executor") or "")
    job_type = str(meta.get("job_type") or "")
    with store.pool.connection() as conn:
        advertised = _common.advertised_by_host(conn)
        lane_adapters = _common.lane_adapter_map(conn)
        gap = _common.placement_gap(meta, advertised, lane_adapters)
        if gap:
            tokens = ", ".join(sorted(gap))
            if pin:
                return f"pinned host {pin} does not advertise all of {tokens}"
            return f"no live host advertises all of {tokens}"
        if _common.job_type_running_caps(conn).get(job_type) == 0:
            return f"job_type {job_type} held at claim.max_running 0"
        needed = _common.effective_placement(meta, advertised, lane_adapters)
        capable = [
            h
            for h, have in advertised.items()
            if needed <= have and (pin is None or h == str(pin))
        ]
        if executor and capable:
            hosts_without_zero_cap = [
                h
                for h in capable
                if _common.executor_lane_limits(conn, executor, h)[0] != 0
            ]
            if not hosts_without_zero_cap:
                if pin:
                    return (
                        f"pinned host {pin} has {executor} cap 0 "
                        f"(claim.executor_cap.{executor}.{pin})"
                    )
                return (
                    f"every host that could claim it has {executor} cap 0 "
                    f"(claim.executor_cap.{executor}[.<host>])"
                )
            if executor in _RESERVE_CLAIM_EXECUTORS and all(
                reserve_active(conn, h) for h in hosts_without_zero_cap
            ):
                if pin:
                    return f"pinned host {pin} is under an operator reserve"
                if len(hosts_without_zero_cap) < len(capable):
                    return (
                        f"every host that could claim it has {executor} cap 0 "
                        "or is under an operator reserve"
                    )
                return "every host that could claim it is under an operator reserve"
    return None


def _stage_for(
    store: Store, now: datetime, plan: Any, n: Any, is_gate: bool
) -> tuple[str, str, Any, str] | None:
    """``(class, stage, newest job or None, stable error_line)`` by stage
    precedence: refusal, cancelled, post-land-write, gate, queued, land/review/
    build by live job, idle. ``None`` when the node is parked."""
    from precis.workers.job_types import plan_dispatch as pd

    jobs = plan.jobs(n)
    j = jobs[-1] if jobs else None
    hold_rec = n.meta.get(DISPATCH_HOLD_KEY)
    if not is_gate and isinstance(hold_rec, dict) and hold_rec.get("refused"):
        # gr764807: the tick's own registry/schema check refused the
        # mint — an engine defect no retry/rewrite/drop ruling answers.
        # The node is held and reported, never rescued; the stamp
        # clears on the first pass the refusal lifts.
        return (
            "parked",
            "parked",
            j,
            f"refused dispatch — {hold_rec.get('reason') or '?'}",
        )
    if not is_gate and j is not None and j.status == "cancelled":
        # The dispatcher re-queues allowlisted jobs up to its consecutive
        # cancellation limit. Side-effecting jobs go straight to rescue
        # because their effects may already have reached the target.
        return "cancelled", "idle", j, "newest job cancelled"
    if is_gate:
        # Read ``sha`` only from a dict ``args``: a truthy non-dict
        # value is the evaluator's own closed verdict ("args must be a
        # dict") once ``_judge_node``'s guarded ``evaluate`` runs —
        # never an ``AttributeError`` aborting the whole pass here
        # (gr807328 review).
        args = n.meta["gate"].get("args")
        sha = args.get("sha") if isinstance(args, dict) else None
        if str(sha) == PENDING_SHA and not plan.blocked(n):
            return (
                "post-land-write",
                "idle",
                j,
                "sha-in-prod gate still holds the placeholder sha "
                "after the build landed",
            )
        return "stalled", "gate", j, "stage gate silent past its deadline"
    live = next((x for x in reversed(jobs) if x.status not in pd._JOB_TERMINAL), None)
    if live is not None:
        parked_at = _job_parked_until(live)
        if parked_at is not None and parked_at > now:
            # The live job is parked into the future — a run_slice
            # outage park or a land_slice refusal deferral: no process,
            # the owning poll resubmits at the stamp. Its silence until
            # then is deliberate — a wait, like a lane park (gr643076).
            handle = live.meta.get("compute_handle") or {}
            outage = str(handle.get("outage") or "")
            why = f" ({outage} outage park)" if outage else " (deferred)"
            return (
                "parked",
                "parked",
                live,
                f"job jo{live.id} parked until {_iso(parked_at)}{why}",
            )
        if live.status == "queued":
            gate_tag = _parent_gate_tag(store, now, n)
            if gate_tag is not None:
                # The claim gate (``parent_not_paused``) refuses this job
                # until the tag clears — its silence is the gate's, and
                # the operator should see which tag holds it (gr681342).
                return (
                    "parked",
                    "parked",
                    live,
                    f"waiting (job jo{live.id} queued, gated by {gate_tag})",
                )
            claim_hold = _queued_claim_hold(store, live)
            if claim_hold is not None:
                # Placement or operator holds keep every live host from
                # claiming the job, so the node waits (gr685082, gr788297).
                return (
                    "parked",
                    "parked",
                    live,
                    f"waiting (job jo{live.id} queued, {claim_hold})",
                )
            return (
                "stalled",
                "queued",
                live,
                "stage queued silent past its deadline",
            )
        jt = str(live.meta.get("job_type") or "")
        if jt == "land_slice":
            return "stalled", "land", live, "stage land silent past its deadline"
        if jt == "run_slice" and pd._is_reviewer(n):
            return (
                "stalled",
                "review",
                live,
                "stage review silent past its deadline",
            )
        return "stalled", "build", live, "stage build silent past its deadline"
    tag_hold = _no_dispatch_hold(plan, n)
    if tag_hold is not None:
        # The coordinator's no-dispatch hold (or one on an ancestor) —
        # the tick's first exclusion, before lanes or mints: the node's
        # silence is the hold's (review td688453).
        return "parked", "parked", j, f"waiting ({tag_hold})"
    overlap = _overlap_hold(store, plan, n)
    if overlap is not None:
        # The td603849 sequence: a started, unlanded build owns the
        # shared files first; the claim loop re-checks the hold until
        # the blocker is on main.
        return "parked", "parked", j, f"waiting ({overlap})"
    gap_hold = n.meta.get(pd.DISPATCH_HOLD_KEY)
    if isinstance(gap_hold, dict) and str(gap_hold.get("reason") or "").startswith(
        pd.HOST_GAP_HOLD
    ):
        # The tick holds the node on its hub-pinned host's missing lane
        # binary (gr778684): a review waits on the one host-gap ask, a
        # build until its pin drops — a wait, not a per-node stall ask.
        return "parked", "parked", j, f"waiting ({gap_hold['reason']})"
    hold_rec = n.meta.get(DISPATCH_HOLD_KEY)
    if isinstance(hold_rec, dict) and hold_rec.get("refused"):
        # gr764807: the tick's own registry/schema check refused the
        # mint — an engine defect no retry/rewrite/drop ruling answers.
        # The node is held and reported, never rescued; the stamp
        # clears on the first pass the refusal lifts.
        return (
            "parked",
            "parked",
            j,
            f"refused dispatch — {hold_rec.get('reason') or '?'}",
        )
    job_type, params = pd._resolve_op(n)
    if job_type == pd.DEFAULT_OP:
        verdict = _lane_verdict(store, now, plan, n, params)
        if verdict is not None:
            if verdict.startswith("parked"):
                return "parked", "parked", j, verdict
            return "stalled", "idle", j, verdict
    hold = _dispatcher_hold(now, plan, n, jobs)
    if hold is not None:
        ready, why = hold
        if ready > now:
            return (
                "parked",
                "parked",
                j,
                f"held by the dispatcher until {_iso(ready)} ({why})",
            )
        return (
            "parked",
            "parked",
            j,
            f"waiting ({why}; dispatch due since {_iso(ready)})",
        )
    return "stalled", "idle", j, "stage idle silent past its deadline"


def _branch_head(plan: Any, n: Any) -> str | None:
    """The head the newest committing ``run_slice`` job left on the
    slice's branch — the first token of the newest
    ``meta.branch_commits`` line (run_slice stamps
    ``git log --oneline origin/main..HEAD``, newest first)."""
    for j in reversed(plan.jobs(n)):
        if j.meta.get("job_type") != "run_slice":
            continue
        commits = j.meta.get("branch_commits") or []
        first = str(commits[0]).split() if commits else []
        if first:
            return first[0]
    return None


#: The reset/rearm boundary a review REVERT leaves on the requeued todo
#: (``plan_dispatch._review_revert``): its ``handoff: review: REVERT — …``
#: comment. A ``landed:`` comment OLDER than it names a sha the revert
#: took off main — recovering it would refill the gate with the reverted
#: commit (td626034). The ``(review td…; reverted by td…`` trailer is the
#: machine-written half, so a builder's own handoff quoting the verdict
#: never reads as the boundary.
_REVERT_HANDOFF_RE = re.compile(
    r"^handoff: review: REVERT\b[\s\S]*\(review td\d+; reverted by td\d+"
)


def _landed_lines(store: Store, plan: Any, gate: Any) -> Iterator[tuple[int, str]]:
    """``(build todo id, line)`` for every ``landed:`` line on the gate's
    ``blocked-by`` targets, newest chunk first. A blocker's scan stops at
    its newest REVERT handoff (:data:`_REVERT_HANDOFF_RE`): a ``landed:``
    line older than the reset/rearm boundary names a sha the revert took
    off main, never one the gate may be filled with (td626034)."""
    for b in plan.blockers.get(gate.id, []):
        chunks = sorted(
            store.chunks.list_chunks_for_ref(b.id),
            key=lambda c: int(c.ord),
            reverse=True,
        )
        for c in chunks:
            text = str(c.text).strip()
            if _REVERT_HANDOFF_RE.match(text):
                break
            for line in text.splitlines():
                if line.strip().lower().startswith("landed:"):
                    yield b.id, line.strip()


def _landed_line(store: Store, plan: Any, gate: Any) -> str | None:
    """The ``landed: <sha>`` comment the gate's build left, if any — never
    one older than the reset/rearm boundary (:func:`_landed_lines`)."""
    for _bid, line in _landed_lines(store, plan, gate):
        return line
    return None


#: ``landed: <sha>`` — the comment line whose sha a missed post-land
#: write still owes the pending gate (gr576154). ``landed: nothing`` (a
#: no-diff reland's :data:`land_slice.NO_DIFF_NOTE`) parses to no sha.
_LANDED_SHA_RE = re.compile(r"^landed:\s*([0-9a-f]{7,40})\b", re.IGNORECASE)


def _landed_sha(store: Store, plan: Any, gate: Any) -> tuple[int, str] | None:
    """``(build todo id, sha)`` the newest ``landed: <sha>`` comment on the
    gate's ``blocked-by`` targets names — the write land_slice owed the
    gate (gr576154); ``None`` when no landed comment parses to a sha.
    Comments older than the reset/rearm boundary are skipped
    (:func:`_landed_lines`, td626034). A build landed in another repo
    (``meta.landed_repo``) names a sha that repo owns, never one the
    precis ``sha-in-prod`` gate waits on: it is skipped."""
    from precis.plans import lanes as _lanes

    for bid, line in _landed_lines(store, plan, gate):
        ref = store.get_ref(kind="todo", id=bid)
        other = ((ref.meta or {}) if ref is not None else {}).get(
            _lanes.LANDED_REPO_KEY
        )
        if other not in (None, "", _lanes.DEFAULT_REPO):
            continue
        m = _LANDED_SHA_RE.match(line)
        if m is not None and m.group(1).lower() != PENDING_SHA:
            return bid, m.group(1).lower()
    return None


def _note_source_landed(
    store: Store, conn: Connection, gate_id: int, sha: str, build_id: int
) -> None:
    """The ``landed: <sha9>`` comment a todo-chain land owes its source
    todo, written in the gate fill's transaction: a filled gate is never
    revisited, and ``todo_chain.close_source`` needs the comment. No-op
    for a plan whose root carries no ``meta.source_todo``."""
    from precis.plans.todo_chain import has_landed_comment, source_of_root

    tags = [t for t in store.tags_for(gate_id, conn=conn) if t.namespace == "open"]
    plan = next(
        (
            str(t.value)[5:]
            for t in tags
            if str(t.value).startswith("plan:") and str(t.value)[5:].isdigit()
        ),
        None,
    )
    if plan is None:
        return
    source = source_of_root(store, int(plan), conn=conn)
    if source is None or has_landed_comment(store, source, sha, conn=conn):
        return
    _comment(
        store,
        conn,
        source,
        _COMMENT_KIND["todo"],
        f"landed: {sha[:9]} — built by td{build_id} (stall-pass fill)",
    )


def _fill_gate(store: Store, gate_id: int, sha: str, build_id: int) -> bool:
    """The post-land write ``land_slice._write_gate`` owed the gate, run by
    the stall pass: ``meta.gate.args.sha = sha`` plus the lander's audit
    comment, under a ``FOR UPDATE`` recheck so a fill committed since the
    pass read the node is never overwritten (the ``edit(mode='gate')``
    shape). ``False`` when the row is gone or no longer pending — the
    gate is filled either way, so there is nothing left to rescue."""
    with store.atomic() as conn:
        row = conn.execute(
            "SELECT meta->'gate' FROM refs "
            "WHERE ref_id = %s AND retired_at IS NULL FOR UPDATE",
            (gate_id,),
        ).fetchone()
        if row is None or not isinstance(row[0], dict):
            return False
        gate = row[0]
        args = dict(gate.get("args") or {})
        if str(args.get("sha") or "") != PENDING_SHA:
            return False
        _note_source_landed(store, conn, gate_id, sha, build_id)
        args["sha"] = sha
        store.stamp_ref_meta(gate_id, {"gate": {**gate, "args": args}}, conn=conn)
        _comment(
            store,
            conn,
            gate_id,
            _COMMENT_KIND["todo"],
            f"sha: {sha} — landed by td{build_id} (stall-pass fill)",
        )
    return True


def _close_open_gate(
    store: Store, plan: Any, n: Any, why: str, now: datetime
) -> list[str]:
    """The ``plan_dispatch._step_gates`` close an OPEN gate was owed, run
    by the stall pass (gr807328): ``meta.gate_result``, ``STATUS:done``
    with the ``status:done`` event the tick's writer posts, and the audit
    comment — one transaction under the one guarded helper's
    :func:`precis.workers.job_types.plan_dispatch._locked_gate` recheck of
    the live gate spec and terminal status: a ``won't-do`` ruled, or a spec
    rewritten (the post-land fill, an ``edit``), since the pass read the
    node is never closed over — the old spec's verdict does not close
    the replacement nor its source — then the chain source's close,
    ``_close_chain_source``'s best-effort (a miss is
    ``todo_chain.sweep_landed_sources``'s). Returns the pass notes;
    ``[]`` when the node went terminal or was retired under the lock
    (nothing closed — and nothing left to rescue)."""
    from precis.plans import gates as _gates
    from precis.plans.todo_chain import SOURCE_TODO_KEY, close_source
    from precis.workers.job_types import plan_dispatch as pd

    sha = (_gates._args(n.meta["gate"]) or {}).get("sha")
    root = next((a for a in plan.ancestors(n) if SOURCE_TODO_KEY in a.meta), None)
    with pd._locked_gate(store, n.id, n.meta["gate"]) as (conn, skip, _status):
        if skip == "retired":
            return []  # the gate row was retired since the pass read it
        if skip == "spec-changed":
            # A spec rewritten while ``evaluate`` ran — the lander's
            # post-land fill, an ``edit`` — owns its own verdict: a
            # close here would mark the replacement done on the old
            # spec's word and close its source on the old sha (gr807328
            # review). Skip; the next pass judges the new spec.
            return [
                f"td{n.id}: gate spec changed since evaluation — no close, no rescue"
            ]
        if skip in ("terminal", "paused"):
            return []
        store.stamp_ref_meta(
            n.id,
            {"gate_result": {"open": True, "why": why, "at": _iso(now)}},
            conn=conn,
        )
        store.add_tag(
            n.id,
            Tag.closed("STATUS", "done"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        store.append_event(
            n.id, source="factory_rescue", event="status:done", conn=conn
        )
        _comment(
            store,
            conn,
            n.id,
            _COMMENT_KIND["todo"],
            f"gate open: {why} (stall-pass close)",
        )
        notes = [f"td{n.id}: gate open ({why}) — closed done, no rescue"]
        if root is None or not isinstance(sha, str):
            return notes
        # The source close rides the gate row lock: released first, a
        # concurrent REVERT could reset the gate and still leave the
        # source done for the old sha (gr807328 review). A savepoint
        # keeps a failed source close off the gate close.
        try:
            with conn.transaction():
                closed = close_source(store, root.id, sha, conn=conn)
            if closed:
                notes.append(
                    f"td{root.id}: source todo td{root.meta[SOURCE_TODO_KEY]} "
                    f"closed ({sha[:9]} is in prod)"
                )
        except Exception as exc:  # the gate close stands; log the miss
            log.warning(
                "factory_rescue: closing the source of td%d failed",
                root.id,
                exc_info=True,
            )
            notes.append(f"td{root.id}: source todo close FAILED ({exc})")
        return notes


def _rescue(
    store: Store,
    res: StallResult,
    ref_id: int,
    cls: str,
    stage: str,
    ev: RescueEvidence,
    plan: Any = None,
    expect_gate: dict[str, Any] | None = None,
) -> None:
    refused = _refusal(store, ref_id)
    if refused is not None:
        # gr764807 review: the stamp landed after this pass's plan
        # snapshot, where ``_stage_for`` reads — held and reported like
        # the snapshot-visible refusal, never tagged. A tag still
        # landing through the residual window (or a hand
        # ``enter_rescue``) is held by ``_rescued_hold`` on the rescue
        # pass instead — waiting, never judged into the ask.
        res.held += 1
        res.notes.append(f"td{ref_id}: refused dispatch — {refused}; held")
        return
    if res.dry_run:
        res.would_rescue.append((ref_id, cls, stage))
        res.notes.append(f"td{ref_id}: would rescue ({cls}, stage {stage})")
        return
    before = None
    if plan is not None:
        # A rescue can release an overlap hold (a rescued pre-land review
        # frees its build's ``pending_land``, gr778684): read the holders
        # just before the write so :func:`_release_overlap` can restart
        # the clock of every build the release frees.
        from precis.workers.job_types import plan_dispatch as pd

        before = pd._started_slices(store)
    try:
        r = enter_rescue(store, ref_id, cls, ev, expect_gate=expect_gate)
    except Exception as exc:  # one failing node must not stop the pass
        log.warning("factory_rescue: rescue of td%d raised", ref_id, exc_info=True)
        res.notes.append(f"td{ref_id}: rescue failed ({type(exc).__name__}: {exc})")
        return
    if r.tagged:
        res.rescued.append((ref_id, cls, stage))
        res.notes.append(
            f"td{ref_id}: rescued ({cls}, stage {stage}, gripe gr{r.gripe_id})"
        )
        if before:
            try:
                _release_overlap(store, plan, res, before)
            except Exception as exc:  # the rescue stands; log the miss
                log.warning(
                    "factory_rescue: overlap release after td%d raised",
                    ref_id,
                    exc_info=True,
                )
                res.notes.append(
                    f"td{ref_id}: overlap release failed ({type(exc).__name__})"
                )
    elif r.skipped:
        res.notes.append(f"td{ref_id}: rescue skipped ({r.skipped})")


def _evidence(
    n: Any,
    cls: str,
    stage: str,
    j: Any,
    newest: datetime,
    label: str,
    lines: list[str],
    deadline: timedelta,
    now: datetime,
    error_line: str,
    *,
    branch: str | None = None,
    head_sha: str | None = None,
) -> RescueEvidence:
    deadline_min = int(deadline.total_seconds() // 60)
    age_min = int((now - newest).total_seconds() // 60)
    step = (
        f"stage {stage}; deadline {deadline_min} min; newest signal {label} "
        f"at {_iso(newest)}, {age_min} min ago"
    )
    job = handle_registry.format_handle("job", j.id) if j is not None else None
    return RescueEvidence(
        step=step,
        log_tail="\n".join(lines),
        job=job,
        branch=branch,
        head_sha=head_sha,
        error_line=error_line,
    )


def _clear_dead_root_job(
    store: Store,
    res: StallResult,
    j: Any,
    cls: str,
    root: int,
    ev: RescueEvidence,
) -> None:
    """Terminalize a stale non-terminal job under a closed plan root —
    the ``terminal-root`` clear (gr730548): the root it would report to
    is done, so the job's result has no consumer, and nothing else
    reaps it — its executor's self-healing reclaim only fires where a
    claim can reach, and the dead-root closes merely defer on it. The
    signature is ``enter_rescue``'s minus the ``rescue:`` tag a job
    never reads back: the signature gripe is found-or-filed under the
    same advisory lock and the job linked onto it (the dedupe a rescued
    todo gets — same class, same error line, one gripe), then the job
    ends ``STATUS:cancelled`` — the plan closed under it, this is no
    task failure — with the evidence as a ``job_event``, ``meta.error``
    naming the cause, and the reservation released (the sweeper's
    transition shape)."""
    if res.dry_run:
        res.would_rescue.append((j.id, cls, "idle"))
        res.notes.append(f"jo{j.id}: would clear dead-root job ({cls}, stage idle)")
        return
    from precis.workers.executors._common import release_job_reservation
    from precis.workers.job_types import plan_dispatch as pd

    bound = BOUNDS[cls]
    key, sig = _sig_key(cls, ev)
    handle = handle_registry.format_handle("job", j.id)
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SIG_LOCK_KEY,))
        # Recheck under the lock: a racer that already terminalized the
        # row — an executor's final write, a claim finishing — wins.
        status = next(
            (
                str(t.value)
                for t in store.tags_for(j.id, conn=conn)
                if t.prefix == "STATUS"
            ),
            "queued",
        )
        if status in pd._JOB_TERMINAL:
            res.notes.append(f"jo{j.id}: STATUS {status} under the lock; not cleared")
            return
        found = _live_sig_gripe(conn, sig)
        gripe_created = found is None
        gripe_id = (
            _file_sig_gripe(store, conn, cls, key, sig, handle, ev, bound)
            if found is None
            else int(found)
        )
        store.add_tag(
            j.id,
            Tag.closed("STATUS", "cancelled"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        _comment(store, conn, j.id, "job_event", _evidence_comment(cls, ev))
        store.add_link(
            src_ref_id=j.id,
            dst_ref_id=gripe_id,
            relation="related-to",
            set_by="system",
            conn=conn,
        )
        store.stamp_ref_meta(
            j.id,
            {
                "error": (
                    f"factory_rescue: cancelled — plan root td{root} is closed; "
                    "a dead root's child has no consumer and no reaper"
                )
            },
            conn=conn,
        )
        store.append_event(
            j.id,
            source="factory_rescue",
            event="dead-root-job-cleared",
            payload={"root": root, "cls": cls, "gripe": gripe_id},
            conn=conn,
        )
        release_job_reservation(conn, j.id)
        if not gripe_created:
            _comment(
                store, conn, gripe_id, "gripe_comment", f"rescue: {cls} — {handle}"
            )
    res.rescued.append((j.id, cls, "idle"))
    res.notes.append(f"jo{j.id}: cleared ({cls}, stage idle, gripe gr{gripe_id})")


def _breaker_wait_started(store: Store, j: Any) -> datetime | None:
    """Clock a pinned breaker's wait from the first recorded park."""
    from precis.plans.lane_breaker import tripped_lanes
    from precis.plans.lanes import LANE_PARK_WHY
    from precis.workers.job_types.run_slice import breaker_park_note

    if j.status != "waiting_time" or j.meta.get("job_type") != "run_slice":
        return None
    lane = (j.meta.get("params") or {}).get("lane")
    if not isinstance(lane, str) or not lane:
        return None
    prefix = LANE_PARK_WHY + breaker_park_note(lane)
    wake = j.meta.get("wake_when") or {}
    why = (wake.get("payload") or {}).get("why")
    if not isinstance(why, str) or not why.startswith(prefix):
        return None
    if lane not in tripped_lanes(store):
        return None
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT min(created_at) FROM chunks
             WHERE ref_id = %s AND chunk_kind = 'job_event' AND retired_at IS NULL
               AND starts_with(text, %s)
            """,
            (j.id, prefix),
        ).fetchone()
    return row[0] if row else None


def _judge_node(
    store: Store, now: datetime, plan: Any, n: Any, is_gate: bool, res: StallResult
) -> None:
    held = _held_in_plan(plan, n)
    if held is not None:
        res.held += 1
        return
    jobs = plan.jobs(n)
    if not jobs and (
        n.status != "open" or any(v.startswith("claimed-by:") for v in n.open_tags)
    ):
        # gr659982: a job-less node dispatch could never claim this pass
        # is a hand lease — the tick mints only ``STATUS:open``,
        # unclaimed candidates, and the factory's own ``doing`` /
        # ``claimed-by:`` stamps ride a live ``run_slice`` job, so
        # job-less means a human moved it (``doing``/``blocked``/a
        # hand claim). Its silence is the claimer's work time, never a
        # stall; a stale hand claim is hygiene's CLAIM_STALE release.
        res.held += 1
        res.notes.append(
            f"td{n.id}: STATUS:{n.status} with no job — a hand-worked node, not a stall"
        )
        return
    verdict = _stage_for(store, now, plan, n, is_gate)
    if verdict is None:
        return
    cls, stage, j, error_line = verdict
    if cls == "parked":
        res.held += 1
        res.notes.append(f"td{n.id}: {error_line} — a parked node is not a stall")
        return
    ids = [n.id] + [x.id for x in jobs]
    newest, label, lines = _node_signals(
        n, jobs, _signal_rows(store, ids), _unblocked_at(store, plan, n)
    )
    breaker_since = _breaker_wait_started(store, j) if j is not None else None
    if breaker_since is not None:
        newest, label = breaker_since, "first lane-breaker park"
        error_line = "pinned lane held by an open lane-breaker ask past its deadline"
        lines.append(f"lane check: {error_line}")
    deadline = STAGE_DEADLINES[stage]
    dead = timedelta(0)
    if stage == "idle" and now - newest > deadline:
        # gr764807: silence while the dispatcher itself was not ticking
        # is the outage's, not the node's — an idle node had no mint to
        # miss. The job stages keep the raw clock: a live job is not
        # the tick's silence. The scan runs only for a node already
        # past its deadline — an idle node inside it cannot rescue
        # whatever the probe answers — and a probe failure discounts
        # nothing rather than ending the pass.
        try:
            dead = _tick_dead_time(store, newest, now)
        except Exception as exc:
            log.warning(
                "factory_rescue: dead-time scan for td%d raised; counting no downtime",
                n.id,
                exc_info=True,
            )
            res.notes.append(
                f"td{n.id}: dead-time scan failed ({type(exc).__name__}: {exc})"
            )
    idle_since = newest + dead
    if dead:
        lines.append(f"dispatcher downtime in the idle window: {dead} not counted")
    if now - idle_since <= deadline:
        if dead:
            res.held += 1
            res.notes.append(
                f"td{n.id}: {dead} of its idle silence was dispatcher "
                "downtime — the tick's clock, not the node's"
            )
        return
    if is_gate and cls == "stalled":
        # gr807328: evaluate the gate itself before rescuing it — an OPEN
        # verdict means the dispatch tick's gate step missed the close
        # and the silence was the tick's, not the gate's: heal the close
        # (``_fill_gate``'s shape) instead of filing. A still-CLOSED
        # verdict's reason is the real failure — it rides the signature,
        # so "no prod head recorded", "not in prod yet" and a malformed
        # spec file different gripes. An ``evaluate`` fault falls through
        # to the rescue: the verdict is unknown and the node IS silent
        # past its deadline (one bad gate must not stop the pass —
        # ``_rescue``'s guard). A ``_close_open_gate`` write fault does
        # NOT fall through: the verdict was open, so the gate is owed the
        # close, not a rescue tag and a stalled gripe filed on the open
        # verdict's evidence — it stays on this path and the next pass
        # retries the close (gr807328 review). Both writes recheck the
        # spec under their lock — ``_close_open_gate`` for the heal,
        # ``enter_rescue``'s ``expect_gate`` for the rescue — a spec
        # rewritten while ``evaluate`` ran owns its own verdict.
        from precis.plans import gates as _gates

        try:
            gverdict = _gates.evaluate(store, n.meta["gate"], todo_id=n.id, now=now)
        except Exception as exc:
            log.warning(
                "factory_rescue: gate check of td%d raised", n.id, exc_info=True
            )
            res.notes.append(
                f"td{n.id}: gate check failed ({type(exc).__name__}: {exc})"
            )
        else:
            if not gverdict.open:
                error_line = f"{error_line}; gate verdict: {gverdict.why}"
            elif res.dry_run:
                res.notes.append(
                    f"td{n.id}: would close the open gate ({gverdict.why}); no rescue"
                )
                return
            else:
                try:
                    notes = _close_open_gate(store, plan, n, gverdict.why, now)
                except Exception as exc:
                    log.warning(
                        "factory_rescue: stall-pass close of open gate "
                        "td%d rolled back",
                        n.id,
                        exc_info=True,
                    )
                    res.notes.append(
                        f"td{n.id}: gate open ({gverdict.why}) but the close "
                        f"write failed ({type(exc).__name__}: {exc}) — "
                        "no rescue; the next pass retries"
                    )
                else:
                    res.notes += notes or [
                        f"td{n.id}: gate open ({gverdict.why}) but already "
                        "terminal — no close, no rescue"
                    ]
                return
    if not is_gate and stage in ("idle", "queued"):
        from precis.workers.executors._common import source_holds
        from precis.workers.job_types import plan_dispatch as pd

        waiting_to_build = (
            j is not None and j.meta.get("job_type") == pd.DEFAULT_OP
            if stage == "queued"
            else pd._resolve_op(n)[0] == pd.DEFAULT_OP
            and pd._reland_params(plan, n, store) is None
        )
        if waiting_to_build:
            with store.pool.connection() as conn:
                source_held = n.id in source_holds(conn, [n.id])
            if source_held:
                res.held += 1
                return
    if stage == "queued" and j is not None:
        # gr625325: the queue itself is the clock — a same-(job_type,
        # executor) job CLAIMED inside the window (``meta.last_claimed_at``
        # / ``meta.started_at`` or a reclaim, never a STATUS rewrite)
        # means the queue is draining and this job is a wait, not a
        # stall. Only a queue that hasn't moved is a stall.
        jt = str(j.meta.get("job_type") or "")
        ex = str(j.meta.get("executor") or "")
        moved = _queue_moved_at(store, jt, ex) if jt and ex else None
        if moved is not None and now - moved <= deadline:
            res.held += 1
            res.notes.append(
                f"td{n.id}: queue moving — {jt} last claimed {_iso(moved)} "
                f"(executor {ex}); a wait, not a stall"
            )
            return
        if jt == "run_slice":
            # gr702610: the mint now queues held builds — a job the
            # claim-time overlap hold skips never claims, so its queue
            # can sit still past the deadline while the holder builds.
            # (Only run_slice claims skip; a queued land is never held.)
            overlap = _overlap_hold(store, plan, n)
            if overlap is not None:
                res.held += 1
                res.notes.append(f"td{n.id}: {overlap} — a wait, not a stall")
                return
    if not is_gate and n.id in res.freed:
        # A rescue earlier in this pass released the overlap hold this
        # build waited on and restarted its clock (:func:`_release_overlap`,
        # gr778684): its silence is the hold's, not a stall.
        res.held += 1
        res.notes.append(f"td{n.id}: freed this pass — a wait, not a stall")
        return
    branch = head_sha = None
    head = _branch_head(plan, n)
    if head is not None:
        from precis.workers.job_types.run_slice import slice_branch

        branch, head_sha = slice_branch(n.id), head
    if cls == "post-land-write":
        # gr576154: a build whose landed comment names the sha makes the
        # missed post-land write recoverable — fill the gate the land
        # owed it instead of rescuing (a hand land, a lander killed
        # between ship's push and its gate write, a no-diff reland).
        hit = _landed_sha(store, plan, n)
        if hit is not None:
            build_id, sha = hit
            if res.dry_run:
                res.notes.append(
                    f"td{n.id}: would fill the gate's pending sha from "
                    f"td{build_id}'s landed comment ({sha[:9]}); no rescue"
                )
            elif _fill_gate(store, n.id, sha, build_id):
                res.notes.append(
                    f"td{n.id}: gate sha filled from td{build_id}'s landed "
                    f"comment ({sha[:9]}) — post-land write healed, no rescue"
                )
            else:
                res.notes.append(
                    f"td{n.id}: gate no longer holds the placeholder — "
                    "post-land write recovered, no rescue"
                )
            return
        landed = _landed_line(store, plan, n)
        if landed:
            lines.append(f"build: {landed}")
    if error_line.startswith("no enabled lane"):
        lines.append(f"lane check: {error_line}")
    ev = _evidence(
        n,
        cls,
        stage,
        j,
        newest,
        label,
        lines,
        deadline,
        now,
        error_line,
        branch=branch,
        head_sha=head_sha,
    )
    _rescue(
        store,
        res,
        n.id,
        cls,
        stage,
        ev,
        plan,
        expect_gate=n.meta["gate"] if is_gate else None,
    )


def _release_skip_roots(plan: Any) -> set[int]:
    """Roots whose nodes the watchdog never judges: ``release-pass`` plans
    (release stages belong to ``release_poll::watch_stuck``) and any root
    with a live non-terminal ``release-stuck:*`` todo under it."""
    skip: set[int] = set()
    for root in plan.roots:
        rn = plan.nodes.get(root)
        if rn is not None and "release-pass" in rn.open_tags:
            skip.add(root)
            continue
        for tn in plan.todos():
            if tn.root != root or tn.status in TERMINAL_TODO_STATUSES:
                continue
            if any(v.startswith("release-stuck:") for v in tn.open_tags):
                skip.add(root)
                break
    return skip


def _subtree_plan(store: Store, root: int) -> Any:
    """A ``_Plan`` over one (possibly terminal) root's subtree — the
    ``_load`` shape so ``paused`` / ``blocked`` / ``open_asks`` work."""
    from precis.workers.job_types import plan_dispatch as pd

    rows = _fetch_subtree(store, root)
    placement = {int(r["id"]): (root, int(r["depth"])) for r in rows}
    if not placement:
        return pd._Plan(roots=[root], nodes={}, blockers={})
    ids = sorted(placement)
    with store.pool.connection() as conn:
        ref_rows = conn.execute(
            """
            SELECT r.ref_id, r.kind, r.parent_id, r.title, r.meta, r.created_at,
                   r.prio,
                   (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1)
              FROM refs r
             WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
            """,
            (ids,),
        ).fetchall()
        tag_rows = conn.execute(
            """
            SELECT rt.ref_id, t.value, rt.created_at
              FROM ref_tags rt JOIN tags t USING (tag_id)
             WHERE rt.ref_id = ANY(%s) AND t.namespace = 'OPEN'
            """,
            (ids,),
        ).fetchall()
        link_rows = conn.execute(
            """
            SELECT l.src_ref_id, b.ref_id, b.created_at, b.meta ? 'ask',
                   EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = b.ref_id AND t.namespace = 'OPEN'
                              AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')),
                   (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS' LIMIT 1)
              FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE l.relation = 'blocked-by' AND l.src_ref_id = ANY(%s)
               AND b.retired_at IS NULL
            """,
            (ids,),
        ).fetchall()
    nodes: dict[int, Any] = {}
    for ref_id, kind, parent_id, title, meta, created_at, prio, status in ref_rows:
        r, depth = placement[int(ref_id)]
        nodes[int(ref_id)] = pd._Node(
            id=int(ref_id),
            kind=str(kind),
            parent_id=int(parent_id) if parent_id is not None else None,
            title=str(title or ""),
            meta=dict(meta or {}),
            status=str(status or ("open" if kind == "todo" else "queued")),
            created_at=created_at,
            prio=int(prio) if prio is not None else None,
            depth=depth,
            root=r,
        )
    for ref_id, value, set_at in tag_rows:
        node = nodes.get(int(ref_id))
        if node is not None:
            node.open_tags[str(value)] = set_at
    for node in nodes.values():
        if node.parent_id is not None and node.parent_id in nodes:
            nodes[node.parent_id].children.append(node.id)
    blockers: dict[int, list[Any]] = {}
    for src, dst, created_at, has_ask, ask_tag, status in link_rows:
        blockers.setdefault(int(src), []).append(
            pd._Blocker(
                id=int(dst),
                status=str(status or "open"),
                is_ask=bool(has_ask) or bool(ask_tag),
                created_at=created_at,
            )
        )
    return pd._Plan(roots=[root], nodes=nodes, blockers=blockers)


def _terminal_root_ids(conn: Any) -> list[int]:
    """``plan:<n>`` roots (from open tags on live todos) whose own STATUS
    is terminal — ``_candidate_roots`` drops them, so the watchdog finds
    the non-terminal nodes they closed over here."""
    values = conn.execute(
        """
        SELECT DISTINCT t.value
          FROM ref_tags rt JOIN tags t USING (tag_id)
          JOIN refs r ON r.ref_id = rt.ref_id
         WHERE t.namespace = 'OPEN' AND t.value LIKE 'plan:%%'
           AND r.kind = 'todo' AND r.retired_at IS NULL
        """
    ).fetchall()
    ids = {int(v[5:]) for (v,) in values if str(v)[5:].isdigit()}
    if not ids:
        return []
    rows = conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.ref_id = ANY(%s) AND r.kind = 'todo' AND r.retired_at IS NULL
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open') = ANY(%s)
         ORDER BY r.ref_id
        """,
        (sorted(ids), sorted(TERMINAL_TODO_STATUSES)),
    ).fetchall()
    return [int(r[0]) for r in rows]


def _heartbeat(store: Store, now: datetime, res: StallResult) -> None:
    """The tick-silent check: plan_dispatch is silent once every source
    that records a tick is older than ``TICK_SILENT_AFTER`` — the
    newest ``worker_logs`` heartbeat of the service pass (the lane
    ticker's ``plan_tick`` handler rows; the
    ``health_checks.liveness_by_handler`` attribution shape, inlined so
    a read error fails the pass instead of reading as silence), a
    succeeded ``plan_dispatch`` job's STATUS stamp, and — the second
    source — the recurring tick todo's own signals. Silent rescues the
    ONE live recurring tick todo, once — its ``rescue:`` tag then
    exempts it. A lane ticker (``--only plan_tick``) ticks with no job
    row and a paused recurring todo in prod: its pass heartbeat alone
    answers "alive" (gr576145); with no live todo and nothing moving
    there is nothing to tag, so the check just notes the gap."""
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT max(rt.created_at)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'plan_dispatch'
               AND t.namespace = 'STATUS' AND t.value = 'succeeded'
            """
        ).fetchone()
        job_at = row[0] if row else None
        row = conn.execute(
            """
            SELECT max(ts) FROM worker_logs
             WHERE ((payload ? 'handler'
                     AND payload->>'handler' = ANY(%s))
                    OR pass = ANY(%s))
               AND ts > now() - interval '7 days'
            """,
            (list(_TICK_PASS_NAMES), list(_TICK_PASS_NAMES)),
        ).fetchone()
        pass_at = row[0] if row else None
        last_pass = max((t for t in (job_at, pass_at) if t is not None), default=None)
        if last_pass is not None and now - last_pass <= TICK_SILENT_AFTER:
            return
        rows = conn.execute(
            """
            SELECT r.ref_id FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'plan_dispatch'
               AND r.meta ? 'schedule'
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
             ORDER BY r.ref_id LIMIT 1
            """,
            (sorted(TERMINAL_TODO_STATUSES),),
        ).fetchall()
    if not rows:
        note = "tick-silent: no live recurring plan_dispatch todo"
        note += (
            f"; newest tick signal {_iso(last_pass)} is stale"
            if last_pass is not None
            else "; no pass heartbeat or succeeded job recorded"
        )
        res.notes.append(note)
        return
    tid = int(rows[0][0])
    held = _held_db(store, tid)
    if held is not None:
        res.notes.append(f"tick-silent: tick todo td{tid} held ({held}); not judged")
        return
    created, tag_set, chunk_at, event_at = _signal_rows(store, [tid])[tid]
    signals = [
        (lbl, ts)
        for lbl, ts in (
            ("todo created", created),
            ("tag set", tag_set),
            ("newest comment", chunk_at),
            ("newest event", event_at),
        )
        if ts is not None
    ]
    newest = max(ts for _lbl, ts in signals)
    # Second source: a todo whose own signals moved inside the window is
    # not silent — a todo armed under TICK_SILENT_AFTER ago had no
    # window to pass even with no recorded pass.
    if now - newest <= TICK_SILENT_AFTER:
        return
    lines = [
        f"signals for td{tid}:",
        f"- newest pass heartbeat: {_iso(pass_at) if pass_at else 'none in 7d'}",
        f"- newest succeeded job: {_iso(job_at) if job_at else 'none'}",
    ]
    lines += [f"- {lbl}: {_iso(ts)}" for lbl, ts in signals]
    if last_pass is None:
        age_min = int((now - newest).total_seconds() // 60)
        step = (
            f"plan_dispatch ran no pass in {age_min} min "
            "(no pass heartbeat or succeeded job recorded)"
        )
    else:
        age_min = int((now - last_pass).total_seconds() // 60)
        step = (
            f"plan_dispatch ran no pass in {age_min} min "
            f"(newest tick signal at {_iso(last_pass)})"
        )
    ev = RescueEvidence(
        step=step, log_tail="\n".join(lines), error_line="plan_dispatch has run no pass"
    )
    _rescue(store, res, tid, "tick-silent", "heartbeat", ev)


def _terminal_root_stamps(conn: Any, roots: list[int]) -> dict[int, datetime]:
    """``{root id: newest STATUS tag stamp}`` — when each dead root went
    terminal (the ``_unblocked_at`` read: the STATUS stamp is the done
    time). A missing row falls out; the judge then reads the root as
    long dead."""
    if not roots:
        return {}
    rows = conn.execute(
        """
        SELECT rt.ref_id, max(rt.created_at)
          FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = ANY(%s) AND t.namespace = 'STATUS'
         GROUP BY rt.ref_id
        """,
        (roots,),
    ).fetchall()
    return {int(r): ts for r, ts in rows}


def _judge_terminal_roots(
    store: Store, now: datetime, plan: Any, res: StallResult
) -> None:
    """Non-terminal, non-held nodes under a root whose STATUS is terminal
    — the root was closed over open work: class ``terminal-root``, the
    idle deadline on the node's own newest signal (so a root closed
    together with its nodes in one tick is not flagged mid-write) AND on
    the close itself (gr576155): the orphan is born at the root's
    STATUS stamp, so a root dead seconds over a node idle for days is a
    new orphan, not an old stall — the dead-root reapers (the dispatch
    sweep, the orphan close) work inside that grace before a rescue
    files.

    The same subtree's stale non-terminal JOBS are cleared, not rescued
    (gr730548): a job under a dead root has no consumer and no reaper —
    the executor's own reclaim only fires where a claim can reach, and
    the dead-root closes only defer on it — so a signal-dead one ends
    ``STATUS:cancelled`` on the spot, linked onto the signature gripe a
    rescued todo joins. A job still signalling is left to land."""
    from precis.workers.job_types import plan_dispatch as pd

    with store.pool.connection() as conn:
        roots = _terminal_root_ids(conn)
        term_at = _terminal_root_stamps(conn, roots)
    for root in roots:
        mini = _subtree_plan(store, root)
        rn = mini.nodes.get(root)
        if rn is not None and "release-pass" in rn.open_tags:
            continue
        if any(
            v.startswith("release-stuck:")
            for tn in mini.todos()
            if tn.status not in TERMINAL_TODO_STATUSES
            for v in tn.open_tags
        ):
            continue
        judged = [
            n
            for n in mini.todos()
            if n.id != root
            and n.status not in TERMINAL_TODO_STATUSES
            and n.id not in plan.nodes
        ]
        dead_jobs = [
            n
            for n in mini.nodes.values()
            if n.kind == "job"
            and n.status not in pd._JOB_TERMINAL
            and n.id not in plan.nodes
        ]
        rows = _signal_rows(
            store,
            [n.id for n in judged]
            + [j.id for n in judged for j in mini.jobs(n)]
            + [j.id for j in dead_jobs],
        )
        closed_at = term_at.get(root)
        deadline = STAGE_DEADLINES["idle"]
        for n in judged:
            held = _held_in_plan(mini, n)
            if held is not None:
                res.held += 1
                continue
            jobs = mini.jobs(n)
            newest, label, lines = _node_signals(n, jobs, rows)
            lines.append(
                f"root td{root} STATUS {rn.status if rn else '?'}"
                + (f" at {_iso(closed_at)}" if closed_at is not None else "")
            )
            if now - newest <= deadline:
                continue
            if closed_at is not None and now - closed_at <= deadline:
                continue
            head = _branch_head(mini, n)
            branch = head_sha = None
            if head is not None:
                from precis.workers.job_types.run_slice import slice_branch

                branch, head_sha = slice_branch(n.id), head
            ev = _evidence(
                n,
                "terminal-root",
                "idle",
                jobs[-1] if jobs else None,
                newest,
                label,
                lines,
                deadline,
                now,
                "plan root is closed under an open node",
                branch=branch,
                head_sha=head_sha,
            )
            _rescue(store, res, n.id, "terminal-root", "idle", ev, plan)
        for j in dead_jobs:
            held = _held_in_plan(mini, j)
            if held is not None:
                res.held += 1
                continue
            newest, label, lines = _job_signals(j, rows)
            lines.append(
                f"root td{root} STATUS {rn.status if rn else '?'}"
                + (f" at {_iso(closed_at)}" if closed_at is not None else "")
            )
            if now - newest <= deadline:
                continue
            if closed_at is not None and now - closed_at <= deadline:
                continue
            ev = _evidence(
                j,
                "terminal-root",
                "idle",
                j,
                newest,
                label,
                lines,
                deadline,
                now,
                "plan root is closed under an open node",
            )
            _clear_dead_root_job(store, res, j, "terminal-root", root, ev)


def run_stall_pass(store: Store, now: datetime, dry_run: bool = False) -> StallResult:
    """One watchdog pass over every plan subtree (see the section header).

    ``now`` is passed in (timezone-aware UTC). The pass is DB-only but
    for two outside reads — the mtime of a live job's session log, the
    liveness signal a run_slice writes progress to (gr626270), which the
    job's target host persists as ``meta.log_fresh_at`` and a local stat
    adds only when the job's pin says this host may hold the file
    (td639132); and one gate evaluation per stalled gate — the tick's
    own ``gates.evaluate``, whose prod-head miss may fall back to a
    breaker-bounded GitHub ancestry check (gr807328). The pass writes
    nothing while the factory is switched off: ``read_only_reason``
    forces a dry run that still lists every ``would_rescue`` node.
    """
    from precis.workers.job_types import plan_dispatch as pd

    res = StallResult(dry_run=dry_run)
    reason = pd.read_only_reason(store)
    if reason is not None:
        res.dry_run = True
        res.read_only = reason
    _heartbeat(store, now, res)
    plan = pd._load(store)
    skip_roots = _release_skip_roots(plan)
    for n in plan.todos():
        is_gate = _is_sha_gate(n)
        if not is_gate and not pd._dispatchable(plan, n):
            continue
        if n.root in skip_roots or n.status in TERMINAL_TODO_STATUSES:
            res.held += 1
            continue
        _judge_node(store, now, plan, n, is_gate, res)
    _judge_terminal_roots(store, now, plan, res)
    return res


# ── Diagnose and re-arm (td574946 S3) ──────────────────────────────
#
# ``run_rescue_pass`` is the ``factory_rescue_tick`` job's second pass —
# it acts on a node that sits in RESCUE. A task-class rescue
# (``BOUNDS[c].engine is False``) with no earlier re-arm mints ONE
# diagnose task — a read-only Claude session on the ``claude-sub`` lane
# (a dead pin falls back to ``pick_lane``, :data:`DIAGNOSE_LANE`)
# whose ``meta.rescue_for`` marks it so it is judged through its node,
# never selected — and links the node ``blocked-by`` it, so the tick
# leaves the node alone while it waits (``rescue:`` is not in
# ``_DOABLE_EXCLUSION_TAGS``). The session's verdict rides its final
# message: ``rescue: REARM — <corrected brief>`` re-arms the node once
# (tag off, ``STATUS:doing`` back to ``open``, ``meta.rescue`` plus the
# ``rearmed_*`` floor stamps, a
# ``brief:`` comment the rebuilt run reads back through
# ``run_slice._brief_parts``. The run starts in a fresh clone on the
# host whose hub holds the task's pushed work: at launch
# ``_slice_ws.resolve_start`` selects the newest eligible attempt ref
# there — ``meta.build_ref``, unless a newer attempt supersedes it or
# the build floor excludes it — or the run starts from the job's
# configured base when none is selected, gr741695); ``rescue: NOFIX
# fixed <sha> — <why>`` closes the node
# ``won't-do`` and the plan's gripe ``verify`` with no ask once ``<sha>``
# is an ancestor of origin/main in the worker's fix repo (gr635531; an
# unverifiable sha falls through to the ask below); ``rescue: NOFIX —
# <why>``, a failed or unparsable
# diagnose, a second rescue (``meta.rescue.n >= 1``) and every engine
# class file ONE ``ask-user`` ruling todo blocking the node — EXCEPT a
# node under a closed ancestor (gr576258): a ``terminal-root`` rescue,
# or any class whose own parent chain holds a ``won't-do``, has nothing
# to retry (every such ask came back "won't do"), so the pass closes
# the node ``STATUS:won't-do`` with one note and files no ask — a
# bounded batch of ``ORPHAN_BATCH`` closes per pass, so an old orphan
# backlog drains in a few ticks instead of one ask a tick. The same
# bounded close applies to an already-old rescue (gr666159): a node
# whose last real signal predates ``STALE_ASK_AFTER`` is dead work —
# one ask per LIVE node, so the stale node closes ``won't-do`` and any
# ask still open on it is superseded with it, never a flood — but a
# nonterminal child job defers the close even when every signal
# predates the bound (the orphan path's live-job guard, td673697
# review): the job may still land. Before any of that judging the pass
# settles the episodes a close outlived (gr812810):
# ``_rescued_nodes`` sees only ``open``/``doing``, so a node that
# reached a terminal STATUS still tagged — its job ran after all, the
# slice landed, a hand close won — kept its ruling ask open and parked
# the plan behind a dead question; ``_closed_rescued`` finds those and
# ``_settle_rescued_close`` closes the node's live rescue asks ``won't-do``
# and removes their blocker edges. A ``done`` node sheds its rescue tag. A rescued
# gripe is skipped with a note (``meta.ask.blocks`` takes a todo handle
# only). Read-only while the factory is switched off; ``dry_run`` lists
# ``would`` and writes nothing.

#: Lane the diagnose task is pinned to (migration 0280's ``claude-sub``
#: account: task_classes ``*``, adapter ``claude_p``, the session MCP on).
#: A disabled, parked or backed-off pin falls back to ``pick_lane`` at mint
#: (:func:`_resolve_lane_pin`, gr604579): the hard pin died at submit in
#: 0 s while ``claude-sub`` sat parked, and every retry-cap ask landed on
#: a human for a mechanical cause. The mint always stamps
#: ``params.lane_capability: "mcp"`` so a wait — or a pin that dies
#: between mint and submit — never relaxes onto a lane with no write
#: MCP (td610544).
DIAGNOSE_LANE = "claude-sub"

#: ``meta.task_class`` of the diagnose task: off ``code`` so a clean
#: no-commit exit closes it done (``run_slice._no_commit_kind``); the
#: task's ``meta.retries`` is 1 — one failure is final, no climb to a
#: second model.
DIAGNOSE_TASK_CLASS = "diagnose"

#: ``pg_advisory_xact_lock`` key (the "rescuep3" bytes) serialising the
#: rescue pass's mint/ask/re-arm writes (the ``_SIG_LOCK_KEY`` pattern):
#: two ticks, or a tick and a hand run, mint one diagnose task, file one
#: ask and re-arm once per rescue episode.
_RESCUE_PASS_LOCK_KEY = RESCUE_PASS_LOCK_KEY

#: Cap on the diagnose task's brief (its whole instruction) and on the
#: re-arm ``brief:`` comment.
_DIAGNOSE_BODY_CAP = 6000
_REARM_BRIEF_CAP = 6000
#: Per-section caps inside the diagnose brief; when the whole would
#: exceed the body cap the job tail is shrunk first, then the evidence
#: comment, then the gripe body.
_EVIDENCE_CAP = 2500
_GRIP_BODY_CAP = 1500
_JOB_TAIL_CAP = 3000
#: ``meta.ask.context`` cap (``todo.guards._ASK_CONTEXT_CAP``, restated).
_ASK_CONTEXT_CAP = 600
#: The ``<why>`` fragment on the rescue ask's title.
_ASK_WHY_CAP = 60
#: Bound on the orphan won't-do closes one rescue pass writes
#: (gr576258): a closed-root backlog drains at this many nodes a tick —
#: no longer one ask a tick — without one pass writing unbounded.
ORPHAN_BATCH = 20

#: A rescued node whose last real signal is older than this is
#: "already-old" (gr666159): the stall it reports is ancient — every
#: ask filed on one came back "drop it", and ~62 of them flooded the
#: queue in one night. One ask per LIVE node: stale nodes close
#: ``won't-do`` in the bounded batch like orphans, never a showstopper.
STALE_ASK_AFTER = timedelta(hours=24)

_DIAGNOSIS_RE = re.compile(
    r"rescue:\s*(REARM|NOFIX)\b[\s:]*(?:[—–-]+\s*)?(.*)",
    re.IGNORECASE | re.DOTALL,
)
#: The structured already-fixed NOFIX body (gr635531): the ``rest`` of
#: ``rescue: NOFIX fixed <sha> — <why>``. The sha is 7-40 hex; plain
#: prose ("fixed by …") never matches, so a legacy NOFIX stays a NOFIX.
_NOFIX_FIXED_RE = re.compile(
    r"fixed\s+([0-9a-f]{7,40})\b[\s:]*(?:[—–-]+\s*)?(.*)",
    re.IGNORECASE | re.DOTALL,
)
#: A bare commit sha (no leading ``-``, so never an option to git).
_SHA_RE = re.compile(r"[0-9a-f]{7,40}")
#: A ``rescue:`` verdict token for the disagreement check: two verdict
#: lines at line starts that disagree are no verdict at all.
_DIAGNOSIS_LINE_RE = re.compile(r"rescue:\s*(REARM|NOFIX)\b", re.IGNORECASE)
#: Markdown line-start markers a verdict token may directly follow.
_MD_MARKERS = " \t-*#>"
#: The evidence comment's ``branch: X @ Y`` line.
_BRANCH_RE = re.compile(r"^branch:\s*(\S+)\s*@\s*(\S+)", re.MULTILINE)


@dataclass
class RescuePassResult:
    """What one rescue pass did (or, read-only, would have done).

    ``diagnosing`` / ``rearmed`` / ``asked`` / ``closed`` carry the node
    ids this pass wrote for (``closed`` the orphans set ``won't-do``,
    gr576258); ``settled`` the nodes already terminal whose live rescue
    asks this pass closed with them (gr812810); ``would`` the
    ``(node id, action)`` pairs a dry run lists
    (``"diagnose"`` / ``"rearm"`` / ``"ask"`` / ``"close"`` /
    ``"settle"``); ``waiting``
    the nodes a hold or an in-flight diagnose covered; ``read_only``
    the kill-switch reason that forced the dry run.
    """

    dry_run: bool
    read_only: str | None = None
    diagnosing: list[int] = field(default_factory=list)
    rearmed: list[int] = field(default_factory=list)
    asked: list[int] = field(default_factory=list)
    closed: list[int] = field(default_factory=list)
    settled: list[int] = field(default_factory=list)
    would: list[tuple[int, str]] = field(default_factory=list)
    waiting: int = 0
    notes: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "diagnose_minted": len(self.diagnosing),
            "rearmed": len(self.rearmed),
            "asked": len(self.asked),
            "closed": len(self.closed),
            "settled": len(self.settled),
            "would": len(self.would),
            "waiting": self.waiting,
            "dry_run": self.dry_run,
        }
        if self.read_only:
            out["read_only"] = self.read_only
        return out

    def summary(self) -> str:
        return (
            f"factory_rescue_tick: diagnose minted={len(self.diagnosing)} "
            f"rearmed={len(self.rearmed)} asked={len(self.asked)} "
            f"closed={len(self.closed)} settled={len(self.settled)} "
            f"would={len(self.would)} waiting={self.waiting} "
            f"dry_run={self.dry_run}"
        )

    def render(self) -> str:
        lines = [self.summary()]
        if self.read_only:
            lines.append(
                f"read-only ({self.read_only}): would lists what it "
                "would do; nothing was written"
            )
        shown = self.notes[:_NOTES_CAP]
        lines += [f"- {n}" for n in shown]
        if len(self.notes) > len(shown):
            lines.append(f"- … {len(self.notes) - len(shown)} more")
        return "\n".join(lines)


def parse_diagnosis(text: str) -> tuple[str, str] | None:
    """``(REARM|NOFIX, rest)`` of one ``rescue:`` verdict line, or ``None``.

    The ``plan_dispatch.parse_verdict`` grammar minus the fallback token
    scan: a leading ``handoff:`` is stripped, the FIRST non-empty line
    must carry the verdict — ``rescue: REARM — <corrected brief>`` (the
    brief may span the lines after; DOTALL) or ``rescue: NOFIX — <why>``
    — and an empty rest is no verdict for either. Two verdict lines at
    line starts that disagree are no verdict either; anything else is
    ``None``, and the node's ask then says "unparsable".
    """
    body = text.strip()
    if body.lower().startswith("handoff:"):
        body = body[len("handoff:") :].strip()
    verdicts: set[str] = set()
    for hit in _DIAGNOSIS_LINE_RE.finditer(body):
        i = hit.start() - 1
        while i >= 0 and body[i] in _MD_MARKERS:
            i -= 1
        if i < 0 or body[i] == "\n":
            verdicts.add(hit.group(1).upper())
    if len(verdicts) > 1:
        return None
    m = _DIAGNOSIS_RE.match(body)
    if m is None:
        return None
    verdict, rest = m.group(1).upper(), m.group(2).strip()
    if not rest:
        return None
    return verdict, rest


def parse_nofix_fixed(rest: str) -> tuple[str, str] | None:
    """``(sha, why)`` when a NOFIX verdict's ``rest`` is the structured
    already-fixed form ``fixed <sha> — <why>`` (gr635531), else ``None``
    (a plain NOFIX). ``why`` may be empty; the sha is lower-cased."""
    m = _NOFIX_FIXED_RE.match(rest.strip())
    if m is None:
        return None
    return m.group(1).lower(), m.group(2).strip()


def _rescued_nodes(store: Store) -> list[tuple[int, str, Any]]:
    """``(ref id, class, tag set time)`` for every live todo carrying an
    open ``rescue:<cls>`` tag (``rescue-sig:`` is a different tag; the
    LIKE keeps it out), STATUS open or doing. A diagnose task
    (``meta.rescue_for``) is judged through its node, never selected.
    The tag's ``ref_tags.created_at`` dates this rescue episode."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (r.ref_id) r.ref_id, t.value, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
               AND NOT (r.meta ? 'rescue_for')
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs
                        JOIN tags s ON s.tag_id = rs.tag_id
                       WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                       LIMIT 1),
                     'open') IN ('open', 'doing')
             ORDER BY r.ref_id, rt.created_at
            """,
        ).fetchall()
    return [
        (int(ref_id), str(value)[len("rescue:") :], tag_at)
        for ref_id, value, tag_at in rows
    ]


def _rescued_gripes(store: Store) -> list[int]:
    """Live gripes carrying ``rescue:<cls>`` — the pass can neither
    diagnose nor ask them (``meta.ask.blocks`` takes a todo handle
    only); each is a note, left for the intake lane's own path."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
             ORDER BY r.ref_id
            """,
        ).fetchall()
    return [int(r[0]) for r in rows]


def _closed_rescued(
    conn: Any, ref_id: int | None = None
) -> list[tuple[int, str, list[int]]]:
    """Terminal rescued nodes with their live rescue ask IDs (gr812810).

    The ask must name this node in ``meta.ask.blocks`` and carry the
    rescue class stamp or the original rescue title. Other ruling asks
    can block the same node. The pass scan and locked recheck use the
    same provenance check.
    """
    rows = conn.execute(
        """
            SELECT DISTINCT ON (r.ref_id) r.ref_id, t.value,
                   array_agg(DISTINCT b.ref_id ORDER BY b.ref_id)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
              JOIN links l ON l.src_ref_id = r.ref_id AND l.relation = 'blocked-by'
              JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.ref_id = COALESCE(%s, r.ref_id)
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
               AND NOT (r.meta ? 'rescue_for')
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs
                        JOIN tags s ON s.tag_id = rs.tag_id
                       WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                       LIMIT 1),
                     'open') = ANY(%s)
               AND b.kind = 'todo' AND b.retired_at IS NULL
               AND l.src_chunk_id IS NULL AND l.dst_chunk_id IS NULL
               AND b.meta->'ask'->>'blocks' = 'td' || r.ref_id
               AND (b.meta ? 'rescue_cls'
                    OR starts_with(b.title, 'td' || r.ref_id || ': in rescue ('))
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs JOIN tags s USING (tag_id)
                       WHERE rs.ref_id = b.ref_id AND s.namespace = 'STATUS' LIMIT 1),
                     'open') <> ALL(%s)
             GROUP BY r.ref_id, t.value
             ORDER BY r.ref_id, t.value
            """,
        (ref_id, sorted(TERMINAL_TODO_STATUSES), sorted(BLOCKER_TERMINAL_STATUSES)),
    ).fetchall()
    return [(int(rid), value[len("rescue:") :], asks) for rid, value, asks in rows]


def _rescued_hold(store: Store, n: Any) -> str | None:
    """The hold that leaves a rescued node waiting (the pass's rule a):
    the ``_held_tags`` set minus the node's own ``rescue:`` tag — being
    in rescue is why the node is judged, never a hold — plus a refused
    ``dispatch_hold`` read off the live row (gr764807 review: the stamp
    can land after the tag and after this pass's plan load; the tick's
    own refusal is an engine defect the pass waits on, never asks) and
    STATUS paused on it or an ancestor. ``blocked-by`` and open asks
    are NOT holds here: the diagnose task and the episode's ask are
    exactly those blockers, and the pass judges them itself."""
    held = _held_tags(n.open_tags, ignore="rescue:")
    if held is not None:
        return held
    refused = _refusal(store, n.id)
    if refused is not None:
        return f"refused dispatch — {refused}"
    with store.pool.connection() as conn:
        ids = [n.id, *_ancestor_ids(conn, n.id)]
        paused = conn.execute(
            """
            SELECT 1 FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t USING (tag_id)
             WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
               AND t.namespace = 'STATUS' AND t.value = 'paused' LIMIT 1
            """,
            (ids,),
        ).fetchone()
    return "paused" if paused else None


def _episode_ask(conn: Any, ref_id: int, tag_at: Any) -> int | None:
    """The ask this rescue episode already filed: a live ``blocked-by``
    target ask-shaped (``meta.ask`` or an ``ask-user`` tag) minted at or
    after the ``rescue:`` tag went on. Status-free on purpose — a node
    still tagged after its ask was answered is not asked again; the
    plan tick's ``_step_rearm`` clears the tag when the answer re-arms
    the node (td584381 S1a F1)."""
    row = conn.execute(
        """
        SELECT b.ref_id FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
         WHERE l.src_ref_id = %s AND l.relation = 'blocked-by'
           AND b.retired_at IS NULL AND b.created_at >= %s
           AND (b.meta ? 'ask' OR EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = b.ref_id AND t.namespace = 'OPEN'
                    AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')))
         ORDER BY b.ref_id LIMIT 1
        """,
        (ref_id, tag_at),
    ).fetchone()
    return int(row[0]) if row else None


def _open_class_ask(conn: Any, ref_id: int, cls: str) -> int | None:
    """The OPEN ask-shaped ``blocked-by`` target already covering this
    rescue class — stamped ``meta.rescue_cls`` at mint, or titled like
    the pre-stamp shape (``td<N>: in rescue (<cls>) — …``). One open ask
    per node and class (gr598110): a tick that finds it comments, never
    mints a second — the ``_episode_ask`` bound misses it only because
    a re-tag moved ``tag_at``."""
    rows = conn.execute(
        """
        SELECT b.ref_id, b.title, b.meta->>'rescue_cls'
          FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
         WHERE l.src_ref_id = %s AND l.relation = 'blocked-by'
           AND b.retired_at IS NULL
           AND (b.meta ? 'ask' OR EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = b.ref_id AND t.namespace = 'OPEN'
                    AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')))
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                   LIMIT 1),
                 'open') <> ALL(%s)
         ORDER BY b.ref_id
        """,
        (ref_id, sorted(BLOCKER_TERMINAL_STATUSES)),
    ).fetchall()
    for bid, title, rcls in rows:
        if rcls == cls or f"in rescue ({cls})" in str(title or ""):
            return int(bid)
    return None


def _diagnose_task_id(conn: Any, ref_id: int, tag_at: Any) -> int | None:
    """The live todo minted to diagnose this node in this episode
    (``meta.rescue_for`` and minted at or after the tag), or ``None``."""
    row = conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.meta->>'rescue_for' = %s
           AND r.created_at >= %s
         ORDER BY r.ref_id DESC LIMIT 1
        """,
        (str(ref_id), tag_at),
    ).fetchone()
    return int(row[0]) if row else None


def _terminal_ancestor(store: Store, ref_id: int) -> tuple[int, str] | None:
    """``(ref id, STATUS)`` of the terminal ancestor that decides the
    orphan close — the ``_ancestor_ids`` walk, nearest first
    (gr576258). A ``won't-do`` anywhere up the chain wins over a nearer
    terminal: a done parent must not mask a dead ancestor's won't-do
    (td598267 — the masked leaf minted a diagnose or filed an ask for
    work the won't-do already ended)."""
    with store.pool.connection() as conn:
        ids = _ancestor_ids(conn, ref_id)
        if not ids:
            return None
        rows = conn.execute(
            """
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open')
              FROM refs r
             WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
            """,
            (ids,),
        ).fetchall()
    status = {int(rid): str(v) for rid, v in rows}
    term: tuple[int, str] | None = None
    for aid in ids:
        s = status.get(aid)
        if s == "won't-do":
            return aid, s
        if term is None and s in TERMINAL_TODO_STATUSES:
            term = aid, s
    return term


def _live_ask_blockers(conn: Any, ref_id: int) -> list[int]:
    """Live ask-shaped ``blocked-by`` targets on the node — the
    ``_episode_ask`` shape minus the episode bound: a watchdog close
    supersedes every pending ruling, not just this rescue's."""
    rows = conn.execute(
        """
        SELECT b.ref_id FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
         WHERE l.src_ref_id = %s AND l.relation = 'blocked-by'
           AND b.retired_at IS NULL
           AND (b.meta ? 'ask' OR EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = b.ref_id AND t.namespace = 'OPEN'
                    AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')))
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                   LIMIT 1),
                 'open') <> ALL(%s)
         ORDER BY b.ref_id
        """,
        (ref_id, sorted(BLOCKER_TERMINAL_STATUSES)),
    ).fetchall()
    return [int(r[0]) for r in rows]


def _plan_root_of(n: Any) -> int | None:
    """The integer in the node's open ``plan:<id>`` tag; a node outside
    every plan (the tick's recurring todo) falls back to its own
    ``parent_id``, then ``None``."""
    for v in n.open_tags:
        if str(v).startswith("plan:") and str(v)[5:].isdigit():
            return int(str(v)[5:])
    return n.parent_id


def _cap(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: cap - 1].rstrip() + "…"


def _line1(text: str, cap: int = 120) -> str:
    line = text.strip().splitlines()[0] if text.strip() else "?"
    return _cap(line, cap)


def _newest_comment(store: Store, ref_id: int, prefix: str) -> str | None:
    """The ref's newest comment starting ``prefix`` (by ``(ord, id)``)."""
    chunks = sorted(
        (
            c
            for c in store.chunks.list_chunks_for_ref(ref_id)
            if c.chunk_kind == "todo_comment" and c.text
        ),
        key=lambda c: (int(c.ord), int(c.id)),
        reverse=True,
    )
    for c in chunks:
        text = str(c.text).strip()
        if text.lower().startswith(prefix):
            return text
    return None


def _sig_gripe_of(store: Store, ref_id: int) -> tuple[int, str, str] | None:
    """``(id, title, body)`` of the node's signature gripe — its
    ``related-to`` target carrying an open ``rescue-sig:`` tag — or
    ``None``."""
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT b.ref_id, b.title FROM links l
              JOIN refs b ON b.ref_id = l.dst_ref_id
              JOIN ref_tags rt ON rt.ref_id = b.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE l.src_ref_id = %s AND l.relation = 'related-to'
               AND b.retired_at IS NULL AND b.kind = 'gripe'
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue-sig:%%'
             ORDER BY b.ref_id LIMIT 1
            """,
            (ref_id,),
        ).fetchone()
    if row is None:
        return None
    gid, title = int(row[0]), str(row[1] or "")
    body = "\n\n".join(
        str(c.text)
        for c in store.chunks.list_chunks_for_ref(gid)
        if c.chunk_kind == "gripe_body" and c.text
    )
    return gid, title, body


def _job_tail(store: Store, job_id: int) -> str:
    """The last 40 lines of the job's newest ``job_event`` chunk plus its
    ``job_summary`` chunk."""
    chunks = [
        c
        for c in store.chunks.list_chunks_for_ref(job_id)
        if c.chunk_kind in ("job_event", "job_summary") and c.text
    ]
    if not chunks:
        return ""
    events = [c for c in chunks if c.chunk_kind == "job_event"]
    summaries = [c for c in chunks if c.chunk_kind == "job_summary"]
    tail = (
        str(max(events, key=lambda c: (int(c.ord), int(c.id))).text) if events else ""
    )
    tail = "\n".join(tail.splitlines()[-_LOG_TAIL_LINES:])
    if summaries:
        summary = str(max(summaries, key=lambda c: (int(c.ord), int(c.id))).text)
        tail += f"\n\njob summary:\n{summary}" if tail else f"job summary:\n{summary}"
    return tail


def _branch_of(plan: Any, n: Any, evidence: str | None) -> tuple[str, str | None]:
    """``(slice/<id>, head sha)`` — the evidence comment's ``branch: X @
    Y`` line when it carries one, else ``slice_branch(id)`` plus the
    newest committing job's head (``_branch_head``)."""
    from precis.workers.job_types.run_slice import slice_branch

    branch, head = slice_branch(n.id), _branch_head(plan, n)
    if evidence:
        m = _BRANCH_RE.search(evidence)
        if m:
            if m.group(1) != "?":
                branch = m.group(1)
            if m.group(2) != "?":
                head = m.group(2)
    return branch, head


def _diagnose_body(store: Store, plan: Any, n: Any, cls: str) -> str:
    """The diagnose task's whole brief — what the session is, the
    evidence, the read-only bounds, the verdict grammar — under the
    ``_DIAGNOSE_BODY_CAP`` cap (the evidence shrinks before the grammar
    does)."""
    from precis.workers.job_types.run_slice import _brief_parts

    node_body, latest, _latest_ord = _brief_parts(store, n.id)
    evidence = _newest_comment(store, n.id, "rescue:") or "(no rescue: comment)"
    sig = _sig_gripe_of(store, n.id)
    jobs = plan.jobs(n)
    tail = _job_tail(store, jobs[-1].id) if jobs else ""
    branch, head = _branch_of(plan, n, evidence)
    ev_cap, gripe_cap, tail_cap = _EVIDENCE_CAP, _GRIP_BODY_CAP, _JOB_TAIL_CAP
    while True:
        lines = [
            f"You are a read-only diagnosis of td{n.id}, rescued under "
            f"class {cls}. Decide whether a corrected brief lets a fresh "
            "build succeed and answer with the grammar at the end — "
            "nothing else.",
            "",
            "## The rescued todo",
            f"td{n.id}: {n.title}",
            _cap(node_body, 800),
        ]
        if latest:
            lines += ["", "## Its newest brief:/handoff: comment", _cap(latest, 500)]
        lines += ["", "## The rescue evidence", _cap(evidence, ev_cap)]
        if sig is not None:
            gid, gtitle, gbody = sig
            lines += [
                "",
                "## The signature gripe",
                f"gr{gid}: {gtitle}",
                _cap(gbody, gripe_cap),
            ]
        lines += [
            "",
            "## Its newest job's tail",
            _cap(tail, tail_cap) if tail else "(no jobs on the node)",
            "",
            "## Its branch",
            f"{branch} @ {head or '?'}",
            "",
            "## What you may do",
            "Read through the precis MCP (`get`, `search` of todo, gripe, "
            f"job) and run read-only git (`git show {head or '<sha>'}`, "
            f"`git log {head or '<sha>'}`, `git diff origin/main..."
            f"{head or '<sha>'}`). The work is in the build host's hub "
            f"under `refs/factory/build/{n.id}/`, not on a local branch: "
            "if your clone lacks the commit, run `git fetch -q origin "
            f"'+refs/factory/build/{n.id}/*:refs/remotes/build/*'` once; "
            "if that fails, say so and use the head sha and the log tail. "
            "You may NOT `put`, `edit`, "
            "`tag`, `link` or `delete` anything, mint nothing, commit "
            "nothing, push or ship nothing, and do not tag this todo "
            "done (the tick reads your reply and closes it).",
            "",
            "## How to answer",
            "Reply with ONE first line, exactly one of:",
            "- `rescue: REARM — <corrected brief>` (the brief may "
            "continue on the lines after; name files, tests and what "
            "the existing branch already does, so the builder continues "
            "from it)",
            "- `rescue: NOFIX — <why>` (the cause is outside the brief: "
            "engine, infrastructure, a denied path, a missing secret, a "
            "task that cannot be done as asked, or you cannot tell)",
            "- `rescue: NOFIX fixed <sha> — <why>` (the defect the todo "
            "names is already fixed on main: `<sha>` is the commit that "
            "fixed it, in any plan — name its hex sha, 7-40 chars, never "
            "a branch; the tick verifies it is an ancestor of origin/main "
            "and closes the todo and gripe itself. Use it ONLY when you "
            "read that commit's diff against the gripe)",
            "Then, in a line or two, what you read.",
        ]
        body = "\n".join(lines)
        if len(body) <= _DIAGNOSE_BODY_CAP:
            return body
        if tail_cap > 600:
            tail_cap = 600
        elif ev_cap > 1000:
            ev_cap = 1000
        elif gripe_cap > 500:
            gripe_cap = 500
        else:
            return _cap(body, _DIAGNOSE_BODY_CAP)


def _read_diagnosis(
    store: Store, task_id: int, since: Any
) -> tuple[tuple[str, str] | None, str | None]:
    """``(verdict, raw line)`` from the diagnose task's comments posted
    at or after ``since`` — the newest job's ``created_at``, so an older
    comment never counts. A comment STARTING ``rescue:`` wins over a
    ``handoff:`` whose own body starts ``rescue:``, newest first within
    each class (the ``plan_dispatch._read_verdict`` shape)."""
    from precis.workers.job_types import plan_dispatch as pd

    comments: list[Any] = []
    for c in pd._comments(store, task_id):
        if c.created_at < since:
            break
        comments.append(c)
    for c in comments:
        text = str(c.text)
        if text.strip().lower().startswith("rescue:"):
            return parse_diagnosis(text), text.strip()
    for c in comments:
        text = str(c.text)
        body = text.strip().lower()
        if body.startswith("handoff:") and (
            body[len("handoff:") :].strip().startswith("rescue:")
        ):
            return parse_diagnosis(text), text.strip()
    return None, None


def _resolve_lane_pin(
    store: Store, pin: str, task_class: str
) -> tuple[dict[str, str], str]:
    """``(op params, fallback note)`` for a factory-minted task pinned
    to lane ``pin`` (gr604579 — the node-pin rule: a pinned lane that is
    disabled falls back to ``pick_lane`` with a comment naming the
    fallback).

    ``({"lane": pin, "lane_capability": "mcp"}, "")`` while the pin
    names an enabled, unparked lane outside backoff. A dead or held pin
    can strand the job in a failure or wait, so the mint falls back to
    :func:`lanes.pick_lane` over the write-MCP lanes (the capability the
    pin was for: a diagnose reads through the precis MCP, an audit files
    gripes through it — a free code-fit lane without it is no fallback).
    ``({"lane_capability": "mcp"}, note)`` when no enabled MCP lane
    fits: the task mints unpinned but still bound — the capability stamp
    keeps submit's pick on MCP lanes and the lane-wait park holds it, so
    the wait never relaxes onto a lane with no write MCP (td610544). The
    same stamp rides a held pin: one that dies between mint and submit —
    or a retry climb onto a lane that never offered the capability —
    re-picks instead of failing.
    """
    from precis.plans import lanes as _lanes
    from precis.workers.job_types._slice_adapters import ADAPTERS

    table = _lanes.load_lanes(store)
    lane = next((ln for ln in table if ln.name == pin), None)
    backoffs = _lanes.lane_backoffs(store)
    if lane is not None and lane.enabled and not lane.parked and pin not in backoffs:
        return {"lane": pin, "lane_capability": "mcp"}, ""
    why = (
        "unknown"
        if lane is None
        else "disabled"
        if not lane.enabled
        else f"parked ({lane.parked_reason or '?'})"
        if lane.parked
        else "backed off (host refusal or lane-breaker ask)"
    )
    mcp = tuple(
        ln for ln in table if (a := ADAPTERS.get(ln.adapter)) is not None and a.mcp
    )
    picked = _lanes.pick_lane(store, task_class, lanes=mcp, backoff=backoffs)
    params: dict[str, str] = {"lane_capability": "mcp"}
    if picked is None:
        note = (
            f"pinned lane {pin!r} {why}; no enabled MCP lane fits "
            f"{task_class!r} — minted on the capability alone, the "
            "lane-wait park holds it"
        )
    else:
        params["lane"] = picked.name
        note = (
            f"pinned lane {pin!r} {why}; fell back to {picked.name!r} "
            f"(pick_lane {task_class!r})"
        )
    log.warning("factory_rescue: %s", note)
    return params, note


def _hold_mid_judgment(
    store: Store, conn: Connection, res: RescuePassResult, ref_id: int
) -> bool:
    """Honor a dispatch refusal committed before rescue took the lock."""
    refused = _refusal(store, ref_id, conn=conn)
    if refused is None:
        return False
    res.waiting += 1
    res.notes.append(f"td{ref_id}: refused dispatch — {refused} (stamped mid-judgment)")
    return True


def _review_episode_ended(conn: Connection, ref_id: int, cls: str, tag_at: Any) -> bool:
    """Lane failover can supersede a review episode while rescue judges it."""
    return (
        cls == "review"
        and conn.execute(
            """
        SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = %s AND rt.created_at = %s
           AND t.namespace = 'OPEN' AND t.value = 'rescue:review'
        """,
            (ref_id, tag_at),
        ).fetchone()
        is None
    )


def _mint_diagnose(
    store: Store,
    res: RescuePassResult,
    n: Any,
    cls: str,
    tag_at: Any,
    plan: Any,
) -> None:
    """Mint the ONE diagnose task for the node and link the node
    ``blocked-by`` it — one transaction under the advisory lock, the
    existence check repeated inside, so two ticks (or a hand run) mint
    one. Never ``templates.mint_plan_task``: a task stamped afterwards
    would sit one window as a ``code`` node the tick could dispatch."""
    if res.dry_run:
        res.would.append((n.id, "diagnose"))
        res.notes.append(f"td{n.id}: would mint a diagnose task ({cls})")
        return
    lane_params, lane_note = _resolve_lane_pin(
        store, DIAGNOSE_LANE, DIAGNOSE_TASK_CLASS
    )
    meta: dict[str, Any] = {
        "op": {"type": "run_slice", "params": lane_params},
        "task_class": DIAGNOSE_TASK_CLASS,
        "retries": 1,
        "rescue_for": n.id,
    }
    problems = validate_plan_meta(meta)
    if problems:
        raise BadInput(
            f"diagnose task meta: {'; '.join(problems)}",
            next="fix the meta shape before minting",
        )
    body = _diagnose_body(store, plan, n, cls)
    root = _plan_root_of(n)
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        if _review_episode_ended(conn, n.id, cls, tag_at):
            return
        if _hold_mid_judgment(store, conn, res, n.id):
            return
        # Recheck under the lock: a racing tick that minted while this
        # pass read sees its task committed here, and this pass writes
        # nothing (the ``enter_rescue`` tag-check pattern).
        if _diagnose_task_id(conn, n.id, tag_at) is not None:
            res.notes.append(
                f"td{n.id}: a diagnose task appeared under the lock; skipped"
            )
            return
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=f"diagnose td{n.id}'s rescue ({cls})",
            meta=meta,
            parent_id=root,
            conn=conn,
        )
        # A parented put carries a default llm_tier; the pinned lane owns it.
        conn.execute(
            "UPDATE refs SET meta = meta - 'llm_tier' WHERE ref_id = %s",
            (ref.id,),
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        # A node outside every plan: the task tags itself plan root so
        # the tick can still dispatch it.
        store.add_tag(
            ref.id,
            Tag.open(f"plan:{root if root is not None else ref.id}"),
            set_by="system",
            conn=conn,
        )
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": TODO_BODY_KIND})],
            conn=conn,
        )
        store.add_link(
            src_ref_id=n.id,
            dst_ref_id=ref.id,
            relation="blocked-by",
            set_by="system",
            conn=conn,
        )
        if lane_note:
            _comment(store, conn, ref.id, "todo_comment", f"lane: {lane_note}")
        finish_mint(store, ref.id, conn=conn)
    res.diagnosing.append(n.id)
    res.notes.append(
        f"td{n.id}: minted diagnose task td{ref.id} ({cls})"
        + (f"; {lane_note}" if lane_note else "")
    )


def _rearm_node(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    plan: Any,
    n: Any,
    cls: str,
    tag_at: Any,
    task_id: int,
    brief: str,
    pd: Any,
) -> None:
    """REARM, one transaction: the ``rescue:<cls>`` tag off, a
    ``STATUS:doing`` node back to ``open`` (``_rescued_nodes`` selects
    doing nodes, but ``plan_dispatch._step_dispatch`` only runs
    ``STATUS:open`` — without the reset the cleared rescue leaves the
    node unrunnable), ``meta.rescue`` plus the re-arm floor stamps
    (``rearmed_after_job`` floors the attempt count at the newest ended
    job; ``rearmed_ask_at`` + a non-"land again" ``rearmed_answer`` keep
    ``plan_dispatch._reland_params`` from re-minting a land of the old
    branch), the audit comment, then the corrected ``brief:`` comment
    LAST — the newest ``brief:``/``handoff:`` is what the rebuilt run
    reads — and the diagnose task closed done. A node carrying a gate
    spec rechecks it under the ``FOR UPDATE`` row lock the gate closers
    take (gr807328 review): the advisory lock below is the rescue
    pass's own and the gate closer does not hold it, so a watchdog
    ``done`` landing since this pass read the node is never reopened
    over, and a spec rewritten since owns its own verdict."""
    if res.dry_run:
        res.would.append((n.id, "rearm"))
        res.notes.append(f"td{n.id}: would re-arm from td{task_id}")
        return
    jobs = plan.jobs(n)
    ended = [j for j in jobs if j.status in pd._JOB_ENDED]
    # The ``_step_rearm`` rule (gr586688, td584381 S1d): a succeeded
    # ``land_slice`` as the newest ended job means the slice already
    # landed — flooring the todo on its own land would hold it open for
    # a duplicate build of landed work.
    landed = bool(
        ended
        and ended[-1].status == "succeeded"
        and ended[-1].meta.get("job_type") == "land_slice"
    )
    evidence = _newest_comment(store, n.id, "rescue:")
    branch, head = _branch_of(plan, n, evidence)
    stamp: dict[str, Any] = {
        "rescue": {
            "n": 1,
            "at": _iso(now),
            "diagnose": f"td{task_id}",
            "cls": cls,
        },
        "rearmed_ask_at": _iso(now),
        "rearmed_answer": "rescue: REARM",
    }
    if ended and not landed:
        stamp["rearmed_after_job"] = ended[-1].id
    if not landed:
        stamp.update(pd._cancel_rearm_stamp(jobs))
    at = f" at {head}" if head else ""
    resume = (
        f"Resume: the run starts in a fresh clone. The rescue evidence "
        f"names {branch}{at}. The worker uses `resolve_start` to select the "
        "attempt in the build host's hub, honoring the todo's "
        "`meta.build_ref` unless a newer attempt supersedes it or the build "
        "floor excludes it. The job records the selected attempt in "
        "`meta.start`. If the final `resolve_start` result is `None`, the run starts "
        "from the job's configured base (`meta.base`): rebuild from this "
        "brief. If the recorded ref still names the newest eligible attempt "
        "and is missing or moved, `resolve_start` raises `RefMoved` and the job ends "
        "attempt-free before the session starts — an operator puts the "
        "ref back or clears `meta.build_ref`."
    )
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        if _review_episode_ended(conn, n.id, cls, tag_at):
            return
        if _hold_mid_judgment(store, conn, res, n.id):
            return
        # Recheck under the lock: a racer that removed the tag (or
        # re-armed) while this pass read wins; this pass writes nothing.
        tags_now = store.tags_for(n.id, conn=conn)
        current = [str(t.value) for t in tags_now if t.namespace == "open"]
        if f"rescue:{cls}" not in current:
            res.notes.append(f"td{n.id}: rescue tag gone under the lock; not re-armed")
            return
        # The same for a racer that moved the node off the statuses
        # ``_rescued_nodes`` selects (a close, a pause) — and a ``doing``
        # node must come back ``open`` or the cleared rescue still
        # leaves it undispatchable.
        status = next((str(t.value) for t in tags_now if t.prefix == "STATUS"), "open")
        if status not in ("open", "doing"):
            res.notes.append(f"td{n.id}: STATUS {status} under the lock; not re-armed")
            return
        spec = n.meta.get("gate")
        if isinstance(spec, dict):
            # gr807328 review: serialize with the gate closers on the
            # one guarded row lock — the advisory lock above is the
            # rescue pass's own and the gate closer does not hold it,
            # so without this recheck a watchdog ``done`` landing since
            # this pass read the node could be reopened over; and a
            # spec rewritten since owns its own verdict (the corrected
            # brief was written for the old one).
            skip, live = pd._gate_write_recheck(store, conn, n.id, spec)
            if skip is not None:
                why = (
                    f"already {live} under the lock"
                    if skip == "terminal"
                    else pd._GATE_SKIP_WHY[skip]
                )
                res.notes.append(f"td{n.id}: gate {why} — no re-arm")
                return
        store.remove_tag(n.id, Tag.open(f"rescue:{cls}"), conn=conn)
        if status == "doing":
            store.add_tag(
                n.id,
                Tag.closed("STATUS", "open"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
        store.stamp_ref_meta(n.id, stamp, conn=conn)
        _comment(
            store,
            conn,
            n.id,
            "todo_comment",
            f"rescue: re-armed from td{task_id} (n=1)",
        )
        _comment(
            store,
            conn,
            n.id,
            "todo_comment",
            f"brief: {_cap(brief, _REARM_BRIEF_CAP)}\n\n{resume}",
        )
        store.add_tag(
            task_id,
            Tag.closed("STATUS", "done"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
    res.rearmed.append(n.id)
    res.notes.append(
        f"td{n.id}: re-armed from td{task_id} (n=1); the rebuilt run starts "
        "on the attempt `resolve_start` selects in the build host's hub at "
        "launch, or the job's configured base when none is selected"
    )


def _ask_node(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    plan: Any,
    n: Any,
    cls: str,
    tag_at: Any,
    why: str,
    *,
    diagnose: str | None,
    reply: str | None,
    pd: Any,
    escalation: dict[str, Any] | None = None,
) -> int | Literal["refused"] | None:
    """File the ONE ruling ask for this rescue episode — the
    ``plan_dispatch._mint_ask`` insert shape (``_mint_ask`` itself is
    unusable: it reads ``plan.jobs(n)[-1]`` and is retry-cap worded; a
    rescued node may have no job) — link the node ``blocked-by`` it,
    stamp ``meta.rescue`` (an existing ``n`` kept; ``n=1`` when a
    diagnose ran this episode) and comment the node. Returns the ask's
    id, ``"refused"`` for a dispatch hold, or ``None`` when no ask is filed."""
    # gr666159, the same rule on every ask path — the diagnose branches
    # reach here without ``_judge_rescued``'s stale check: never mint an
    # ask on a node whose last real signal is already old; it closes
    # ``won't-do`` in the bounded batch instead — and like every close,
    # never under a live child job (the orphan path's guard, td673697
    # review).
    last_at = _stall_activity_at(store, plan, n)
    if now - last_at > STALE_ASK_AFTER:
        if any(j.status not in pd._JOB_TERMINAL for j in plan.jobs(n)):
            # The orphan path's live-job guard (td673697 review): a
            # nonterminal child job may still land — every one of its
            # signals can predate the bound while it runs — so deferring
            # beats closing won't-do under it.
            res.waiting += 1
            res.notes.append(f"td{n.id}: live job with stale signals; not closed")
            return None
        if len(res.closed) >= ORPHAN_BATCH:
            res.waiting += 1
            res.notes.append(f"td{n.id}: stale; close batch full this pass")
        else:
            return _close_stale(store, now, res, n, cls, last_at)
        return None
    if res.dry_run:
        res.would.append((n.id, "ask"))
        res.notes.append(f"td{n.id}: would ask ({_line1(why)})")
        return None
    root = _plan_root_of(n)
    evidence = _newest_comment(store, n.id, "rescue:")
    branch, head = _branch_of(plan, n, evidence)
    title = (
        f"td{n.id}: in rescue ({cls}) — {_cap(why, _ASK_WHY_CAP)}: "
        "retry, rewrite the brief, or drop it?"
    )
    meta: dict[str, Any] = {
        "ask": {
            "kind": "ruling",
            "options": list(pd._ASK_OPTIONS),
            "blocks": f"td{n.id}",
            "context": _cap(f"{branch} @ {head or '?'}: {why}", _ASK_CONTEXT_CAP),
        },
        # The class this ask covers — ``_open_class_ask`` dedups a
        # re-flagged episode on it (gr598110).
        "rescue_cls": cls,
    }
    if cls == "cancelled":
        jobs = plan.jobs(n)
        if jobs and jobs[-1].status == "cancelled":
            meta["rescue_job"] = jobs[-1].id
    check_ask_meta(meta)
    lines = [f"td{n.id} sits in rescue ({cls}): {why}."]
    if diagnose is not None:
        lines += [
            "",
            f"Diagnose {diagnose} ran on it; its reply: "
            f"{_cap(reply or 'no usable reply', 400)}",
        ]
    if evidence:
        lines += ["", "The rescue evidence on the node:", evidence]
    lines += [
        "",
        f"Branch: {branch} @ {head or '?'}",
        "",
        "'retry with a different lane/model' re-arms the node — closing "
        "this ask gives it a fresh retry budget and the plan tick clears "
        f"the `rescue:{cls}` tag itself; 'rewrite the brief' — leave a "
        "`brief:` comment or edit the node's body and close this ask, "
        "the rebuild runs on the new brief; 'won't do' — close the node "
        "STATUS:won't-do.",
    ]
    if cls == "post-land-write":
        # gr597921: a hand-landed slice never reaches land_slice's gate
        # write — fill the placeholder over MCP instead of re-landing.
        lines += [
            "",
            "If the build's landed: line names the sha, fill the gate "
            "directly: edit(kind='todo', id=<this gate>, mode='gate', "
            "args={'sha': '<landed sha>', 'landed_by': 'td<build todo>'})",
        ]
    body = "\n".join(lines)
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        if _review_episode_ended(conn, n.id, cls, tag_at):
            return "refused"
        # Recheck under the lock: a racer's ask for this episode is
        # committed here; this pass files no second one.
        if _episode_ask(conn, n.id, tag_at) is not None:
            res.notes.append(f"td{n.id}: an ask appeared under the lock; skipped")
            return None
        if _hold_mid_judgment(store, conn, res, n.id):
            return "refused"
        open_ask = _open_class_ask(conn, n.id, cls)
        if open_ask is not None:
            # One open ask per node and class (gr598110): a racer's — or
            # an older episode's still-open — same-class ask gets the
            # comment, the node gets no second ask.
            _comment(
                store,
                conn,
                open_ask,
                "todo_comment",
                f"rescue: still {cls} — td{n.id} re-flagged this class; "
                "this open ask covers it (no new ask filed)",
            )
            _comment(
                store,
                conn,
                n.id,
                "todo_comment",
                f"rescue: {cls} re-flagged; ask td{open_ask} still open",
            )
            res.notes.append(
                f"td{n.id}: ask td{open_ask} ({cls}) still open; commented"
            )
            return None
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=title,
            meta=meta,
            parent_id=root,
            conn=conn,
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        for value in ("ask-user", "showstopper"):
            store.add_tag(ref.id, Tag.open(value), set_by="system", conn=conn)
        if root is not None:
            store.add_tag(ref.id, Tag.open(f"plan:{root}"), set_by="system", conn=conn)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": TODO_BODY_KIND})],
            conn=conn,
        )
        store.add_link(
            src_ref_id=n.id,
            dst_ref_id=ref.id,
            relation="blocked-by",
            conn=conn,
        )
        prev = n.meta.get("rescue")
        rescue_meta = dict(prev) if isinstance(prev, dict) else {}
        rescue_meta["at"] = _iso(now)
        rescue_meta["ask"] = f"td{ref.id}"
        if diagnose is not None:
            rescue_meta["n"] = 1
            rescue_meta["diagnose"] = diagnose
        stamp = {"rescue": rescue_meta}
        if escalation is not None:
            stamp["rescue_answered"] = {**escalation, "escalated": int(ref.id)}
        store.stamp_ref_meta(n.id, stamp, conn=conn)
        _comment(
            store,
            conn,
            n.id,
            "todo_comment",
            f"rescue: asked td{ref.id} ({_line1(why, 80)})",
        )
        finish_mint(store, ref.id, conn=conn)
    res.asked.append(n.id)
    res.notes.append(f"td{n.id}: asked td{ref.id} ({_line1(why)})")
    if root is not None:
        log_plan_event(
            store, n.id, f"ask td{ref.id} raised (blocks td{n.id})", root=root
        )
    return int(ref.id)


def _nudge_open_ask(
    store: Store,
    res: RescuePassResult,
    n: Any,
    cls: str,
    ask_id: int,
) -> None:
    """The same-class ask is already open: the tick leaves the repeat on
    it (one open ask per node and class, gr598110) and notes it on the
    node — never a new ask."""
    if res.dry_run:
        res.would.append((n.id, "ask"))
        res.notes.append(f"td{n.id}: would comment on open ask td{ask_id} ({cls})")
        return
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        _comment(
            store,
            conn,
            ask_id,
            "todo_comment",
            f"rescue: still {cls} — td{n.id} re-flagged this class; this "
            "open ask covers it (no new ask filed)",
        )
        _comment(
            store,
            conn,
            n.id,
            "todo_comment",
            f"rescue: {cls} re-flagged; ask td{ask_id} still open",
        )
    res.waiting += 1
    res.notes.append(f"td{n.id}: ask td{ask_id} ({cls}) still open; commented")


def _rearm_answered(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    n: Any,
    cls: str,
    stamp: dict[str, Any],
) -> None:
    """A ``rescue:<cls>`` re-tag after ``_step_rearm`` already cleared it
    on the answered ask — and no job ran since — is the same episode:
    the answer stands (gr598110, td598406). The tag off, ``STATUS:doing``
    back to ``open`` and every dead ``claimed-by:`` lease released (a
    stuck claim kept ``_step_dispatch`` from the node — the reason it
    re-tagged at all).

    ONCE per episode (gr764807): ``rescue_answered.rearmed`` marks the
    episode spent, so the NEXT re-tag on the same newest job escalates
    (:func:`_judge_rescued`) instead of re-arming again — the re-arm's
    own ``rescue:`` comment no longer counts as a signal, but a node
    the tick still cannot mint for would otherwise ping-pong through
    here on every pass pair."""
    ask = stamp.get("ask")
    if res.dry_run:
        res.would.append((n.id, "rearm"))
        res.notes.append(f"td{n.id}: would re-arm (ask td{ask} answered)")
        return
    released: list[str] = []
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        if _review_episode_ended(conn, n.id, cls, n.open_tags.get("rescue:review")):
            return
        if _hold_mid_judgment(store, conn, res, n.id):
            return
        # Recheck under the lock (the ``_rearm_node`` pattern): a racer
        # that removed the tag (or moved the node) wins; this pass
        # writes nothing.
        tags_now = store.tags_for(n.id, conn=conn)
        current = [str(t.value) for t in tags_now if t.namespace == "open"]
        if f"rescue:{cls}" not in current:
            res.notes.append(f"td{n.id}: rescue tag gone under the lock; not re-armed")
            return
        status = next((str(t.value) for t in tags_now if t.prefix == "STATUS"), "open")
        if status not in ("open", "doing"):
            res.notes.append(f"td{n.id}: STATUS {status} under the lock; not re-armed")
            return
        store.remove_tag(n.id, Tag.open(f"rescue:{cls}"), conn=conn)
        if status == "doing":
            store.add_tag(
                n.id,
                Tag.closed("STATUS", "open"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
        released = [v for v in current if v.startswith("claimed-by:")]
        for v in released:
            store.remove_tag(n.id, Tag.open(v), conn=conn)
        store.stamp_ref_meta(
            n.id,
            {"rescue_answered": {**stamp, "rearmed": _iso(now)}},
            conn=conn,
        )
        _comment(
            store,
            conn,
            n.id,
            "todo_comment",
            f"rescue: {cls} re-tagged after ask td{ask} was answered — the "
            "answer stands; re-armed, no new ask",
        )
    res.rearmed.append(n.id)
    suffix = f"; released {', '.join(released)}" if released else ""
    res.notes.append(f"td{n.id}: re-armed (ask td{ask} already answered){suffix}")


def _stall_activity_at(store: Store, plan: Any, n: Any) -> datetime:
    """The node's last real activity. On the node itself every signal
    counts except the rescue pass's own bookkeeping — the OPEN
    ``rescue:*`` tag rows and comment chunks opening ``rescue:`` (the
    evidence comment and every note the pass leaves; the
    ``_newest_comment(…, "rescue:")`` convention), the same filter
    :func:`_signal_rows` applies everywhere — so a human comment,
    a re-armed ``brief:`` or a fresh STATUS after the tag keeps the
    node live instead of reading as silence (gr666159 review). A child
    job's signals are unfiltered — a job still claimed or still logging
    means the node is live regardless — and a nonterminal job defers
    the stale close even when every one of its signals predates the
    bound (the guard both stale paths share with the orphan path,
    td673697 review)."""
    jobs = plan.jobs(n)
    ids = [n.id, *[j.id for j in jobs]]
    newest, _label, _lines = _node_signals(
        n, jobs, _signal_rows(store, ids), _unblocked_at(store, plan, n)
    )
    return newest


def _close_wont_do(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    n: Any,
    cls: str,
    note: str,
) -> Literal["refused"] | None:
    """The won't-do close shared by the orphan and stale paths: STATUS +
    one audit comment + ``meta.rescue`` stamped (an existing ``n`` kept
    — the count is about re-arms, not closes), and every live ask on
    the node closed with it so none is left orphaned. The
    ``rescue:<cls>`` tag stays — the record of why the node died. A
    node carrying a gate spec rechecks it under the ``FOR UPDATE`` row
    lock the gate closers take (gr807328 review): the advisory lock
    below is the rescue pass's own and the gate closer does not hold
    it, so without the row-lock recheck a watchdog ``done`` landing
    since this pass read the node could be overwritten with the
    won't-do — and a spec rewritten since owns its own verdict.
    Returns ``"refused"`` when a dispatch refusal committed mid-judgment
    blocks the close — the caller propagates it so a diagnose verdict
    is not spent on a held node (td765909 review) — else ``None``."""
    if res.dry_run:
        res.would.append((n.id, "close"))
        res.notes.append(f"td{n.id}: would close won't-do ({note})")
        return None
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        if _review_episode_ended(conn, n.id, cls, n.open_tags.get("rescue:review")):
            return "refused"
        if _hold_mid_judgment(store, conn, res, n.id):
            return "refused"
        # Recheck under the lock (the ``_rearm_node`` pattern): a racer
        # that moved the node off the statuses ``_rescued_nodes``
        # selects — a close, a pause — wins; this pass writes nothing.
        tags_now = store.tags_for(n.id, conn=conn)
        status = next((str(t.value) for t in tags_now if t.prefix == "STATUS"), "open")
        if status not in ("open", "doing"):
            res.notes.append(f"td{n.id}: STATUS {status} under the lock; not closed")
            return None
        spec = n.meta.get("gate")
        if isinstance(spec, dict):
            # gr807328 review: serialize with the gate closers on the
            # one guarded row lock — a gate the watchdog's
            # ``_close_open_gate`` (or the tick's ``_step_gates``) ended
            # since this pass read the node keeps its terminal status,
            # and a spec rewritten since owns its own verdict.
            from precis.workers.job_types import plan_dispatch as _pd

            skip, live = _pd._gate_write_recheck(store, conn, n.id, spec)
            if skip is not None:
                why = (
                    f"already {live} under the lock"
                    if skip == "terminal"
                    else _pd._GATE_SKIP_WHY[skip]
                )
                res.notes.append(f"td{n.id}: gate {why} — no won't-do close")
                return None
        store.add_tag(
            n.id,
            Tag.closed("STATUS", "won't-do"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        _comment(store, conn, n.id, "todo_comment", f"rescue: {note}")
        prev = n.meta.get("rescue")
        rescue_meta = dict(prev) if isinstance(prev, dict) else {}
        rescue_meta["at"] = _iso(now)
        rescue_meta["cls"] = cls
        rescue_meta["closed"] = "won't-do"
        store.stamp_ref_meta(n.id, {"rescue": rescue_meta}, conn=conn)
        for ask_id in _live_ask_blockers(conn, n.id):
            store.add_tag(
                ask_id,
                Tag.closed("STATUS", "won't-do"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
            _comment(
                store,
                conn,
                ask_id,
                "todo_comment",
                f"superseded — td{n.id} closed by the watchdog",
            )
    res.closed.append(n.id)
    res.notes.append(f"td{n.id}: closed won't-do ({note})")
    root = _plan_root_of(n)
    if root is not None:
        log_plan_event(store, n.id, note, root=root)
    return None


def _close_orphan(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    n: Any,
    cls: str,
    term: tuple[int, str],
) -> None:
    """Close the orphan ``STATUS:won't-do`` — there is nothing to retry
    under a done or won't-do root, and every ask the pass filed on one
    came back "won't do" (gr576258)."""
    aid, astatus = term
    label = "root" if aid == _plan_root_of(n) else "ancestor"
    _close_wont_do(
        store, now, res, n, cls, f"{label} td{aid} is {astatus}; closed by the watchdog"
    )


def _close_stale(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    n: Any,
    cls: str,
    last_at: datetime,
) -> Literal["refused"] | None:
    """Close the stale rescue ``STATUS:won't-do`` — the node's last real
    signal predates ``STALE_ASK_AFTER``, so the stall it reports is
    already-old work with nothing left to rule on (gr666159). Returns
    ``_close_wont_do``'s ``"refused"`` when a mid-judgment dispatch
    refusal blocked the close."""
    hours = int(STALE_ASK_AFTER.total_seconds() // 3600)
    return _close_wont_do(
        store,
        now,
        res,
        n,
        cls,
        f"silent since {_iso(last_at)} (> {hours}h); stale rescue "
        "closed by the watchdog",
    )


def _close_diagnose(
    store: Store,
    res: RescuePassResult,
    task_id: int,
    status: str,
    note: str | None,
    *,
    superseded: Any = (),
    ask_id: int | None = None,
) -> None:
    """Close the diagnose task once its verdict is spent (``done``
    after REARM or NOFIX, ``won't-do`` with a comment after a failure
    or an unparsable reply), and close a retry-cap ask the tick filed
    on it as ``superseded by td<ask>`` — no ask left orphaned."""
    if res.dry_run:
        return
    with store.atomic() as conn:
        store.add_tag(
            task_id,
            Tag.closed("STATUS", status),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        if note:
            _comment(store, conn, task_id, "todo_comment", note)
        for b in superseded:
            store.add_tag(
                b.id,
                Tag.closed("STATUS", "won't-do"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
            _comment(
                store,
                conn,
                b.id,
                "todo_comment",
                f"superseded by td{ask_id}",
            )


def _settle_rescued_close(
    store: Store,
    res: RescuePassResult,
    ref_id: int,
    cls: str,
) -> None:
    """A node carrying ``rescue:<cls>`` closed terminal with its ruling
    ask still open (gr812810): the gap healed — the job ran after all
    or the slice landed — or a hand close won, so the question has no
    answer left. Settle it the unplaced-ask way
    (``plan_dispatch._step_unplaced``). Close this node's live rescue asks
    ``won't-do`` and remove their ``blocked-by`` edges in one transaction.
    A ``done`` node sheds its rescue tags. Other terminal statuses retain
    them as a record of the episode."""
    if res.dry_run:
        res.would.append((ref_id, "settle"))
        res.notes.append(
            f"td{ref_id}: would settle — terminal with rescue:{cls} and a live ask"
        )
        return
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        # Recheck under the lock (the ``_close_wont_do`` pattern): a
        # racer that re-opened the node wins; nothing is written.
        tags_now = store.tags_for(ref_id, conn=conn)
        status = next((str(t.value) for t in tags_now if t.prefix == "STATUS"), "open")
        if status not in TERMINAL_TODO_STATUSES:
            res.notes.append(f"td{ref_id}: STATUS {status} under the lock; not settled")
            return
        candidates = _closed_rescued(conn, ref_id)
        if not candidates:
            res.notes.append(
                f"td{ref_id}: no live rescue ask under the lock; not settled"
            )
            return
        ((_, cls, asks),) = candidates
        for ask_id in asks:
            store.add_tag(
                ask_id,
                Tag.closed("STATUS", "won't-do"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
            _comment(
                store,
                conn,
                ask_id,
                "todo_comment",
                f"superseded — td{ref_id} is {status}; nothing to retry",
            )
            store.remove_link(
                src_ref_id=ref_id, dst_ref_id=ask_id, relation="blocked-by", conn=conn
            )
        shed: list[str] = []
        if status == "done":
            shed = [
                str(t.value)
                for t in tags_now
                if t.namespace == "open" and str(t.value).startswith("rescue:")
            ]
            for v in shed:
                store.remove_tag(ref_id, Tag.open(v), conn=conn)
        _comment(
            store,
            conn,
            ref_id,
            "todo_comment",
            f"rescue: td{ref_id} is {status} — the {cls} episode's "
            f"{len(asks)} live ask(s) settled won't-do"
            + ("; rescue tag shed" if shed else ""),
        )
    res.settled.append(ref_id)
    res.notes.append(
        f"td{ref_id}: is {status} — {len(asks)} live ask(s) closed won't-do"
        + ("; rescue tag shed" if shed else "")
    )
    plan = _subtree_plan(store, ref_id)
    n = plan.nodes.get(ref_id)
    root = _plan_root_of(n) if n is not None else None
    if root is not None:
        log_plan_event(
            store,
            ref_id,
            f"rescue:{cls} settled — td{ref_id} is {status}; "
            f"{len(asks)} live ask(s) closed won't-do",
            root=root,
        )


def _fix_repo() -> Path | None:
    """The worker host's git checkout for ancestry reads: the fix repo
    (``PRECIS_FIX_REPO_DIR``, as ``plan_tick``'s python roots read it),
    else ``run_slice.slice_root()``. ``None`` when neither is a
    directory — the already-fixed close then fails closed to the ask."""
    from precis.workers.job_types import run_slice as _rs

    env = os.environ.get("PRECIS_FIX_REPO_DIR", "").strip()
    if env:
        p = Path(env)
        return p if p.is_dir() else None
    try:
        p = _rs.slice_root()
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None
    return p if p.is_dir() else None


def _sha_on_main(sha: str, *, fetch: bool) -> bool:
    """``True`` only when ``git merge-base --is-ancestor <sha>
    origin/main`` exits 0 in the fix repo (after a best-effort ``git
    fetch origin main`` when ``fetch``) — the check ``run_slice``'s
    ``_verified_moot`` uses, through its ``_git`` seam. A malformed sha,
    no repo, a non-ancestor, a missing object, git missing or a timeout
    is ``False``: fail closed."""
    if not _SHA_RE.fullmatch(sha):
        return False
    repo = _fix_repo()
    if repo is None:
        return False
    from precis.workers.job_types import run_slice as _rs

    try:
        if fetch:
            _rs._fetch_main(repo)
        check = _rs._git(["merge-base", "--is-ancestor", sha, "origin/main"], repo)
    except (OSError, subprocess.SubprocessError):
        return False
    return check.returncode == 0


def _gripe_resolve(
    store: Store,
    conn: Connection,
    gid: int,
    sha: str,
    why: str,
    n: Any,
) -> str:
    """``resolved: <sha> — <why>`` on the plan gripe and ``STATUS:verify``
    (``gripe_validate`` closes it once the sha is on prod) — unless the
    gripe carries ``hold:no-autoclose`` or is already terminal/verifying.
    Returns the one-line outcome."""
    from precis.workers.gripe_autoclose import HOLD_TAG
    from precis.workers.job_types import land_slice as _ls

    tags = store.tags_for(gid, conn=conn)
    if any(t.namespace == "open" and str(t.value) == HOLD_TAG for t in tags):
        return f"gr{gid}: left alone ({HOLD_TAG})"
    status = next((str(t.value) for t in tags if t.prefix == "STATUS"), "open")
    if status in _ls._GRIPE_SETTLED or status in _TERMINAL_GRIPES:
        return f"gr{gid}: left STATUS:{status}"
    _comment(
        store,
        conn,
        gid,
        _ls._GRIPE_COMMENT_KIND,
        f"resolved: {sha} — {why or 'already fixed on main'} "
        f"(found by the rescue diagnose of td{n.id})",
    )
    store.add_tag(
        gid,
        Tag.closed("STATUS", "verify"),
        set_by="system",
        replace_prefix=True,
        conn=conn,
    )
    return f"gr{gid}: resolved comment + STATUS:verify"


def _close_fixed(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    plan: Any,
    n: Any,
    cls: str,
    tag_at: Any,
    task_id: int,
    sha: str,
    why: str,
) -> bool:
    """The already-fixed NOFIX (gr635531): the diagnose named ``sha`` as
    the commit that fixed what the node's gripe describes. ``False`` —
    the caller files today's ask — unless the sha is an ancestor of
    origin/main (:func:`_sha_on_main`) and the plan has a gripe. ``True``
    once handled: the node is closed ``STATUS:won't-do`` with a comment
    naming the sha, the plan gripe resolved (:func:`_gripe_resolve`) and
    the diagnose task closed ``done``. The commit message need not name
    the plan: the diagnose already read the fix against the gripe."""
    if not _sha_on_main(sha, fetch=not res.dry_run):
        res.notes.append(
            f"td{n.id}: NOFIX names {sha} but it is not verifiably on "
            "origin/main; asking"
        )
        return False
    root = _plan_root_of(n)
    gid: int | None = None
    if root is not None:
        from precis.workers.job_types import land_slice as _ls

        try:
            gid = _ls._plan_gripe(store, f"plan:{root}")
        except Exception:  # a DB fault on the plan gripe fails closed
            log.warning("factory_rescue: plan gripe lookup for td%s raised", n.id)
    if gid is None:
        res.notes.append(
            f"td{n.id}: NOFIX fixed {sha} but the plan has no gripe; asking"
        )
        return False
    if res.dry_run:
        res.would.append((n.id, "close"))
        res.notes.append(f"td{n.id}: would close won't-do (already fixed by {sha})")
        return True
    gnote = ""
    with store.atomic() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_RESCUE_PASS_LOCK_KEY,))
        if _review_episode_ended(conn, n.id, cls, tag_at):
            return True
        if _hold_mid_judgment(store, conn, res, n.id):
            return True
        # Recheck under the lock (the ``_close_orphan`` pattern): a racer
        # that moved the node off open/doing wins; nothing is written.
        tags_now = store.tags_for(n.id, conn=conn)
        status = next((str(t.value) for t in tags_now if t.prefix == "STATUS"), "open")
        if status not in ("open", "doing"):
            res.notes.append(f"td{n.id}: STATUS {status} under the lock; not closed")
            return True
        store.add_tag(
            n.id,
            Tag.closed("STATUS", "won't-do"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        _comment(
            store,
            conn,
            n.id,
            "todo_comment",
            f"rescue: already fixed by {sha} (verified ancestor of "
            f"origin/main) — {why or 'no reason given'}; closed by the "
            f"rescue pass from diagnose td{task_id}",
        )
        prev = n.meta.get("rescue")
        rescue_meta = dict(prev) if isinstance(prev, dict) else {}
        rescue_meta["at"] = _iso(now)
        rescue_meta["cls"] = cls
        rescue_meta["closed"] = "won't-do"
        rescue_meta["fixed_by"] = sha
        store.stamp_ref_meta(n.id, {"rescue": rescue_meta}, conn=conn)
        gnote = _gripe_resolve(store, conn, gid, sha, why, n)
    _close_diagnose(store, res, task_id, "done", f"rescue: already fixed by {sha}")
    res.closed.append(n.id)
    res.notes.append(f"td{n.id}: closed won't-do, already fixed by {sha} ({gnote})")
    if root is not None:
        log_plan_event(store, n.id, f"already fixed by {sha}", root=root)
    return True


def _judge_diagnose(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    plan: Any,
    n: Any,
    cls: str,
    tag_at: Any,
    task_id: int,
    pd: Any,
) -> None:
    """A diagnose task already covers this episode: read its outcome —
    still in flight (``waiting``), a failure shape (file the node's ask
    and close it won't-do), a succeeded job (parse the verdict: REARM,
    NOFIX or unparsable)."""
    dplan = _subtree_plan(store, task_id)
    d = dplan.nodes.get(task_id)
    if d is None:
        res.notes.append(f"td{n.id}: diagnose task td{task_id} not loadable; skipped")
        return
    cap_asks = dplan.open_asks(d)
    djobs = dplan.jobs(d)
    dj = djobs[-1] if djobs else None
    failed: str | None = None
    if any(v.startswith("rescue:") for v in d.open_tags):
        failed = "the diagnose task is itself in rescue"
    elif d.status == "won't-do":
        failed = "the diagnose task is won't-do"
    elif cap_asks:
        failed = "the tick's own retry-cap ask blocks it"
    elif dj is not None and dj.status in ("failed", "cancelled"):
        failed = f"diagnose job jo{dj.id} {dj.status}"
    if failed is not None:
        ask_id = _ask_node(
            store,
            now,
            res,
            plan,
            n,
            cls,
            tag_at,
            failed,
            diagnose=f"td{task_id}",
            reply=None,
            pd=pd,
        )
        if ask_id == "refused":
            return
        _close_diagnose(
            store,
            res,
            task_id,
            "won't-do",
            f"rescue: diagnose ended — {failed}",
            superseded=cap_asks if ask_id is not None else (),
            ask_id=ask_id,
        )
        return
    if dj is None or dj.status not in pd._JOB_TERMINAL:
        res.waiting += 1
        res.notes.append(f"td{n.id}: diagnose td{task_id} in flight")
        return
    verdict, raw = _read_diagnosis(store, task_id, dj.created_at)
    if verdict is None:
        why = "the diagnose task's reply is unparsable (no rescue: verdict line)"
        if raw:
            why += f" — it said: {_line1(raw, 100)}"
        ask_id = _ask_node(
            store,
            now,
            res,
            plan,
            n,
            cls,
            tag_at,
            why,
            diagnose=f"td{task_id}",
            reply=raw,
            pd=pd,
        )
        if ask_id == "refused":
            return
        _close_diagnose(
            store,
            res,
            task_id,
            "won't-do",
            (
                f"rescue: unparsable reply — asked td{ask_id}"
                if ask_id
                else "rescue: unparsable reply"
            ),
        )
        return
    if verdict[0] == "REARM":
        _rearm_node(store, now, res, plan, n, cls, tag_at, task_id, verdict[1], pd)
        return
    fixed = parse_nofix_fixed(verdict[1])
    if fixed is not None and _close_fixed(
        store, now, res, plan, n, cls, tag_at, task_id, fixed[0], fixed[1]
    ):
        return
    ask_id = _ask_node(
        store,
        now,
        res,
        plan,
        n,
        cls,
        tag_at,
        f"NOFIX — {_line1(verdict[1])}",
        diagnose=f"td{task_id}",
        reply=raw,
        pd=pd,
    )
    if ask_id == "refused":
        return
    _close_diagnose(store, res, task_id, "done", None)


def _judge_rescued(
    store: Store,
    now: datetime,
    res: RescuePassResult,
    ref_id: int,
    cls: str,
    tag_at: Any,
    pd: Any,
) -> None:
    """One rescued node's path: held → waiting; a closed ancestor —
    the ``terminal-root`` class, or a ``won't-do`` anywhere up the
    node's own parent chain — → close won't-do, no ask (gr576258, a
    bounded ``ORPHAN_BATCH`` closes a pass); an ask already filed
    this episode → skip; a diagnose task → judge it; an already-old
    rescue with none of those live — the last real signal older than
    ``STALE_ASK_AFTER`` — → the same bounded close, one ask per live
    node (gr666159), deferred while a child job is nonterminal
    (td673697 review); an engine class, an unknown class or a second
    rescue → the ask directly; else mint the diagnose task."""
    plan = _subtree_plan(store, ref_id)
    n = plan.nodes.get(ref_id)
    if n is None:
        res.notes.append(f"td{ref_id}: node not loadable; skipped")
        return
    held = _rescued_hold(store, n)
    if held is not None:
        res.waiting += 1
        res.notes.append(f"td{ref_id}: held ({held}); not judged")
        return
    term = _terminal_ancestor(store, ref_id)
    if term is not None and (cls == "terminal-root" or term[1] == "won't-do"):
        if any(j.status not in pd._JOB_TERMINAL for j in plan.jobs(n)):
            # A live job may still land: deferring beats closing under
            # it (the ``_step_moot`` rule — never close over a live job).
            res.waiting += 1
            res.notes.append(
                f"td{ref_id}: live job under a closed ancestor; not closed"
            )
            return
        if len(res.closed) >= ORPHAN_BATCH:
            res.waiting += 1
            res.notes.append(
                f"td{ref_id}: orphan close batch full "
                f"({ORPHAN_BATCH} this pass); next tick"
            )
            return
        _close_orphan(store, now, res, n, cls, term)
        return
    # With the same class and newest job, the answer buys one re-arm
    # and one escalation. Once the escalation is answered, another
    # re-tag stays in rescue until the episode changes (gr764807).
    answered = n.meta.get("rescue_answered")
    if isinstance(answered, dict) and answered.get("cls") == cls:
        jobs = plan.jobs(n)
        if (jobs[-1].id if jobs else None) == answered.get("job"):
            if answered.get("escalated"):
                res.waiting += 1
                res.notes.append(
                    f"td{ref_id}: escalation td{answered['escalated']} already filed; "
                    "no new job"
                )
            elif answered.get("rearmed"):
                _ask_node(
                    store,
                    now,
                    res,
                    plan,
                    n,
                    cls,
                    tag_at,
                    f"re-armed once after ask td{answered.get('ask')} was "
                    "answered and it re-tripped with no new job — a "
                    "second ruling is a human call",
                    diagnose=None,
                    reply=None,
                    pd=pd,
                    escalation=answered,
                )
            else:
                _rearm_answered(store, now, res, n, cls, answered)
            return
    with store.pool.connection() as conn:
        ask = _episode_ask(conn, ref_id, tag_at)
        task_id = _diagnose_task_id(conn, ref_id, tag_at)
        open_ask = _open_class_ask(conn, ref_id, cls)
    if ask is not None:
        res.notes.append(f"td{ref_id}: ask td{ask} already covers this episode")
        return
    if open_ask is not None:
        _nudge_open_ask(store, res, n, cls, open_ask)
        return
    if task_id is not None:
        _judge_diagnose(store, now, res, plan, n, cls, tag_at, task_id, pd)
        return
    # gr666159: one ask per LIVE node — a stall whose last real signal
    # is already older than ``STALE_ASK_AFTER`` has nothing left to rule
    # on (every ask on an already-old node comes back "drop it"). Close
    # it won't-do in the same bounded batch as orphans, before any new
    # diagnose or ask is minted — but never under a live child job: its
    # signals can all predate the bound while it still runs, and the job
    # may still land (the orphan path's guard, td673697 review). Live
    # engagement — an episode ask, an open same-class ask, an in-flight
    # diagnose — was judged above and keeps its own path.
    last_at = _stall_activity_at(store, plan, n)
    if now - last_at > STALE_ASK_AFTER:
        if any(j.status not in pd._JOB_TERMINAL for j in plan.jobs(n)):
            # The orphan path's live-job guard (td673697 review): a
            # nonterminal child job may still land — every one of its
            # signals can predate the bound while it runs — so deferring
            # beats closing won't-do under it.
            res.waiting += 1
            res.notes.append(f"td{ref_id}: live job with stale signals; not closed")
            return
        if len(res.closed) >= ORPHAN_BATCH:
            res.waiting += 1
            res.notes.append(
                f"td{ref_id}: stale close batch full "
                f"({ORPHAN_BATCH} this pass); next tick"
            )
            return
        _close_stale(store, now, res, n, cls, last_at)
        return
    bound = BOUNDS.get(cls)
    if bound is None or bound.engine:
        # The ask survives for engine classes where a human choice
        # exists — a ``terminal-root`` whose closed ancestor is still
        # findable closes won't-do above instead (gr576258).
        why = (
            f"unknown rescue class {cls!r} (treated as engine)"
            if bound is None
            else (
                f"{cls} is an engine class — the factory's own machinery, not the brief"
            )
        )
        _ask_node(
            store,
            now,
            res,
            plan,
            n,
            cls,
            tag_at,
            why,
            diagnose=None,
            reply=None,
            pd=pd,
        )
        return
    prev = n.meta.get("rescue")
    if isinstance(prev, dict) and int(prev.get("n") or 0) >= 1:
        _ask_node(
            store,
            now,
            res,
            plan,
            n,
            cls,
            tag_at,
            "already re-armed once (meta.rescue.n >= 1); a second rescue "
            "is a human call",
            diagnose=str(prev.get("diagnose")) if prev.get("diagnose") else None,
            reply=None,
            pd=pd,
        )
        return
    _mint_diagnose(store, res, n, cls, tag_at, plan)


def run_rescue_pass(
    store: Store, now: datetime, dry_run: bool = False
) -> RescuePassResult:
    """One pass over every node sitting in RESCUE (see the section
    header). ``now`` is passed in (timezone-aware UTC). The pass writes
    nothing while the factory is switched off: ``read_only_reason``
    forces the dry run that still lists every ``would`` action, and one
    failing node is a note — the pass goes on."""
    from precis.workers.job_types import plan_dispatch as pd

    res = RescuePassResult(dry_run=dry_run)
    reason = pd.read_only_reason(store)
    if reason is not None:
        res.dry_run = True
        res.read_only = reason
    for gid in _rescued_gripes(store):
        res.notes.append(
            f"gr{gid}: a rescued gripe cannot be diagnosed or asked "
            "(meta.ask.blocks takes a todo handle only); skipped"
        )
    # gr812810: first settle the episodes the node outlived — a node
    # that closed terminal still tagged ``rescue:<cls>`` with its ruling
    # ask open parks the plan behind a dead question.
    with store.pool.connection() as conn:
        closed_rescued = _closed_rescued(conn)
    for ref_id, cls, _ in closed_rescued:
        try:
            _settle_rescued_close(store, res, ref_id, cls)
        except Exception as exc:  # one failing node must not stop the pass
            log.warning(
                "factory_rescue: rescue-pass settle on td%d raised",
                ref_id,
                exc_info=True,
            )
            res.notes.append(
                f"td{ref_id}: rescue settle failed ({type(exc).__name__}: {exc})"
            )
    for ref_id, cls, tag_at in _rescued_nodes(store):
        try:
            _judge_rescued(store, now, res, ref_id, cls, tag_at, pd)
        except Exception as exc:  # one failing node must not stop the pass
            log.warning(
                "factory_rescue: rescue pass on td%d raised",
                ref_id,
                exc_info=True,
            )
            res.notes.append(
                f"td{ref_id}: rescue pass failed ({type(exc).__name__}: {exc})"
            )
    return res


__all__ = [
    "BOUNDS",
    "DIAGNOSE_LANE",
    "DIAGNOSE_TASK_CLASS",
    "ORPHAN_BATCH",
    "STAGE_DEADLINES",
    "STALE_ASK_AFTER",
    "TICK_SILENT_AFTER",
    "Bound",
    "RescueEvidence",
    "RescuePassResult",
    "RescueResult",
    "StallResult",
    "enter_rescue",
    "parse_diagnosis",
    "run_rescue_pass",
    "run_stall_pass",
]
