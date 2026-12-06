"""Garden proposals — the reviews-ledger write and read side.

A proposal is a ``reviews`` row (migration 0185) with
``verdict='proposed'``, ``actor='graph-garden'`` and a JSON ``note``
payload::

    {"garden": {"v": 1, "key": "<action>:<kind>:<id>:<other>",
                "action": "merge|split|relink|prune|tag",
                "detector": "…", "title": "…",
                "evidence": {...}, "payload": {...},
                "rationale": "…"}}

``verdict='proposed'`` + the ``garden`` key make the row
distinguishable from an approved/rejected review (and from other
actors' proposed rows, e.g. per-chunk reviews). The row's
``content_sha`` pins the target's state at proposal time — an edit to
the target makes the proposal non-current without touching the row,
which is the review surface's "stale" signal.

**Dedup** is by ``key``: a candidate whose key already has a pending
(``proposed``) garden row is not re-proposed, and neither is a key whose
newest verdict is ``rejected`` while the target's sha is unchanged. An
``approved`` verdict, or an edit to the target after a rejection,
re-opens the key — the graph moved on, so the question is legitimately
open again.
The ledger folds by descending review ID. Merge-key writers allocate
IDs under the same advisory lock, while `at` is the transaction start
time and can precede a decision the writer saw under that lock.
An explicit undo remains rejected on the restored content; anchor-rot undo
matches across main SHAs so a repository commit cannot undo that decision.

**Proposer rejections are rows too** (gr506046). A candidate the
proposer turns down gets a ``rejected`` graph-garden row
(:func:`record_rejection`, ``note.garden.proposer_reject``) stamped with
the proposer's prompt version. Without it the same unchanged candidates
were re-asked every run: on prod 2026-10-22/23 one taxon pair took 16
calls and each run spent 16-20 calls on rejects it had already made. The
row blocks the key while the target is unchanged *and* the prompt
version matches — a new prompt is a new judge, so its first run
re-asks. These rows are not decisions on a proposal: the pending view
skips them and only the runner's :func:`key_block` honours them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput, NotFound
from precis.graph.garden.candidates import GardenCandidate
from precis.utils.handle_registry import parse as parse_handle
from precis.utils.handle_registry import try_format as _format_handle

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)

#: The reviews.actor value every garden row carries — the discriminator
#: the read view filters on (and the "who" an auditor sees).
GARDEN_ACTOR = "graph-garden"

#: The payload schema version, stamped into ``reviews.version`` and
#: ``note.garden.v`` — bump when the JSON shape changes so old rows stay
#: readable.
GARDEN_VERSION = "garden.v1"

DEFAULT_PENDING_PROPOSAL_LIMIT = 200

#: Shared with the consumer so reviewer evidence needs no consumer import.
MEMORY_APPLY_ACTIONS = frozenset({"rewrite", "supersede", "retire", "compact", "split"})

#: Candidate re-checks shared by consumer eligibility and the memory apply door.
MEMORY_APPLY_DETECTORS = {
    "dangling_mention": "dangling_mention_candidates",
    "anchor_rot": "anchor_rot_candidates",
    "thread_shape": "thread_shape_candidates",
    "compact": "compact_candidates",
    "grab_bag": "grab_bag_candidates",
    "griped": "griped_candidates",
    "host_facts": "host_facts_candidates",
}


def is_memory_action(action: str, detector: str) -> bool:
    """Whether a proposal is a memory action — ``split`` is the one
    ambiguous action: a polysemy taxon/concept split stays a legacy graph
    proposal, so only a memory apply detector may emit a memory split."""
    return action in MEMORY_APPLY_ACTIONS and (
        action != "split" or detector in MEMORY_APPLY_DETECTORS
    )


@dataclass(frozen=True, slots=True)
class GardenProposal:
    """One ``reviews`` row decoded as a garden proposal.

    ``target_retired`` marks a proposal whose ref target already has a
    tombstone — the retirement completed elsewhere, so the pending row is
    redundant however fresh its sha pin looks (retirement does not move
    ``precis_target_sha``). ``retired_successor`` is the tombstone's
    successor handle, or ``None`` for a successorless retirement (and for
    live targets). A retired target also forces ``current`` False: the
    live target the proposal was written against is gone."""

    review_id: int
    target_kind: str
    target_id: int
    action: str
    key: str
    detector: str
    title: str
    payload: dict[str, Any]
    evidence: dict[str, Any]
    rationale: str
    model: str | None
    at: Any
    current: bool
    target_retired: bool = False
    retired_successor: str | None = None

    def stale_marker(self) -> str:
        """The bracketed flag the pending views print after the target.

        A retired target outranks a plain sha drift: the marker names the
        retirement and its successor so an operator can tell a proposal
        that still has a live target from a retirement already completed
        elsewhere (gr714718)."""
        if self.target_retired:
            if self.retired_successor:
                return f"  [stale: target retired → {self.retired_successor}]"
            return "  [stale: target retired (no successor)]"
        if not self.current:
            return "  [stale: target changed]"
        return ""


def proposal_ref_ids(proposal: GardenProposal) -> list[int]:
    """Named refs whose own contents support a proposal's review."""
    ids = [proposal.target_id] if proposal.target_kind == "ref" else []
    for key in ("winner", "loser", "parent"):
        val = proposal.payload.get(key)
        if isinstance(val, int):
            ids.append(val)
    if is_memory_action(proposal.action, proposal.detector):
        hub = proposal.payload.get("hub")
        if isinstance(hub, int):
            ids.append(hub)
        elif isinstance(hub, str):
            parsed_hub = parse_handle(hub)
            if parsed_hub is not None and not parsed_hub[1]:
                ids.append(parsed_hub[2])
        successors = [
            proposal.payload.get("successor"),
            proposal.payload.get("delete_successor"),
        ]
        successors.extend(
            mention.get("successor")
            for mention in proposal.evidence.get("mentions", [])
            if isinstance(mention, dict)
        )
        if proposal.action == "compact":
            successors.extend(_compact_plan_ref_values(proposal))
            for values in (proposal.evidence.get("related") or {}).values():
                ids.extend(v for v in values if isinstance(v, int))
        for successor in successors:
            if isinstance(successor, int):
                ids.append(successor)
            elif isinstance(successor, str):
                parsed = parse_handle(successor)
                if parsed is not None and not parsed[1]:
                    ids.append(parsed[2])
        if proposal.detector == "griped":
            # The reviewer reads the claims side by side like the evaluator.
            for section in ("memories", "entities"):
                for entry in proposal.evidence.get(section, []):
                    if isinstance(entry, dict) and isinstance(entry.get("ref_id"), int):
                        ids.append(int(entry["ref_id"]))
    elif proposal.detector == "dangling_mention":
        for mention in proposal.evidence.get("mentions", []):
            successor = parse_handle(str(mention.get("successor") or ""))
            if successor is not None and not successor[1]:
                ids.append(successor[2])
    return list(dict.fromkeys(ids))


def _compact_plan_ref_values(proposal: GardenProposal) -> list[Any]:
    """Refs a compaction plan names — excerpts the reviewer needs.

    ``{"put": i}`` placeholders index the plan's own puts; they mint no
    ref and are skipped here."""
    plan = proposal.payload.get("plan")
    if not isinstance(plan, dict):
        return []
    values: list[Any] = []
    for edit in plan.get("edits") or []:
        if isinstance(edit, dict):
            values.append(edit.get("ref"))
    shell = plan.get("shell") or {}
    if isinstance(shell, dict):
        values.append(shell.get("successor"))
    for put in plan.get("puts") or []:
        if not isinstance(put, dict):
            continue
        values.extend(put.get("qualifies") or [])
        for link in put.get("links") or []:
            if isinstance(link, dict):
                values.append(link.get("dst"))
    return [v for v in values if isinstance(v, (int, str)) and not isinstance(v, dict)]


def memory_successor_refusal(
    payload: dict[str, Any], evidence: dict[str, Any]
) -> str | None:
    """Refuse document successors until their content can be shown and pinned.

    An ``md:`` or ``python:`` route has no ref content SHA. Treating it like a
    missing handle silently omits the evidence on which preservation depends.
    """
    successors = [payload.get("successor"), payload.get("delete_successor")]
    successors.extend(
        mention.get("successor")
        for mention in evidence.get("mentions", [])
        if isinstance(mention, dict)
    )
    matched = next(
        (
            value
            for value in successors
            if isinstance(value, str) and value.startswith(("md:", "python:"))
        ),
        None,
    )
    if matched is not None:
        return (
            f"{matched.split(':', 1)[0]}: successors are unsupported: their "
            "source content cannot be shown and pinned; use a live ref "
            "successor and propose again"
        )
    return None


def _retirement_successor_pin(
    store: Store, target: int, *, conn: Any = None
) -> dict[str, Any]:
    """Read the delete door's inferred route without changing detector evidence."""
    from precis.content import stood_down

    if message := stood_down("memory", "retirement successor pin"):
        from precis.errors import Unsupported

        raise Unsupported(
            message, next="retry after this feature moves to the new layout"
        )

    from precis.dispatch import Hub

    if conn is None:
        with store.pool.connection() as c:
            return _retirement_successor_pin(store, target, conn=c)
    row = conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'memory' "
        "AND retired_at IS NULL",
        (target,),
    ).fetchone()
    if row is None:
        return {"delete_successor_error": "the memory is no longer live"}
    try:
        handle, successor, _kind = (
            Hub(store=store)
            .sibling("memory")
            ._delete_successor(target, row[0] or {}, conn=conn)
        )
    except (BadInput, NotFound) as exc:
        return {"delete_successor_error": str(exc)}
    sha = (
        conn.execute("SELECT precis_target_sha('ref', %s)", (successor,)).fetchone()[0]
        if successor is not None
        else None
    )
    return {"delete_successor": handle, "delete_successor_sha": sha}


@dataclass(frozen=True, slots=True)
class MemoryRetirementDrift:
    """Changed evidence is retryable; an unresolved route needs repair."""

    reason: str
    why: str


def memory_retirement_drift(
    store: Store, proposal: GardenProposal
) -> MemoryRetirementDrift | None:
    """Refuse unread or changed inferred successor evidence before paid review."""
    if proposal.action != "retire" or proposal.detector not in MEMORY_APPLY_DETECTORS:
        return None
    current = _retirement_successor_pin(store, proposal.target_id)
    if error := current.get("delete_successor_error"):
        return MemoryRetirementDrift(
            "apply_refused", f"the retirement successor cannot be resolved: {error}"
        )
    # Legacy proposals without a route need no extra evidence, but cannot
    # acquire a successor invisibly. Newly emitted proposals pin None too.
    for key in ("delete_successor", "delete_successor_sha"):
        if current[key] != proposal.payload.get(key):
            return MemoryRetirementDrift(
                "stale",
                "the retirement successor or its content changed; propose again",
            )
    if proposal.payload.get("delete_successor_error"):
        return MemoryRetirementDrift(
            "stale",
            "the retirement successor was not resolved when proposed; propose again",
        )
    return None


def _undo_key(key: str) -> str:
    """Undo pins restored content across main commits and retirement routes."""
    action, *parts = key.split(":")
    if action in {"supersede", "retire", "merge"} and len(parts) >= 2:
        return ":".join(("retire", *parts[:2]))
    prefix, marker, _main_sha = key.rpartition(":anchor_rot:")
    return prefix + marker if marker else key


def _parse_note(note: str | None) -> dict[str, Any] | None:
    """The ``note.garden`` payload of a review row, or None for a
    non-garden/unparseable note."""
    if not note:
        return None
    try:
        body = json.loads(note)
    except (TypeError, ValueError):
        return None
    g = body.get("garden") if isinstance(body, dict) else None
    return g if isinstance(g, dict) else None


def key_block(
    store: Store,
    target_kind: str,
    target_id: int,
    key: str,
    *,
    prompt_version: str | None = None,
    rejection_key: str | None = None,
    conn: Any = None,
) -> str | None:
    """Why ``key`` may not be proposed now: ``'pending'``, ``'rejected'``,
    or ``None`` when the slot is open.

    In descending review ID order, the first row carrying this garden key
    decides. A pending (``proposed``) row blocks. A ``rejected`` row blocks
    while the target is unchanged — its ``content_sha`` still matches the
    target's sha now (gr504843: the same unchanged candidate came back
    every tick). An edit to the target, or an ``approved`` verdict,
    re-opens the slot. A retryable rejection closes the old proposal but
    re-opens the key: stale supporting evidence needs a fresh review even
    when the target's content is unchanged. No actor filter: the verdict belongs to
    whoever resolved it, not to graph-garden.
    An undo rejection also matches anchor-rot keys across main SHAs and all
    retirement actions/successors, including merges losing this target, while
    restored target content is current.

    A proposer rejection (:func:`record_rejection`) blocks only a caller
    naming the same ``prompt_version`` — the runner, asking whether to
    re-ask. Without one (the emit path, after the runner decided) it
    does not block. With a separate rejection key, the proposer verdict
    is specific to the evidence while decisions and pending proposals
    still use the canonical key."""
    reviews = sorted(
        store.reviews_for(target_kind, target_id, conn=conn),
        key=lambda review: review.review_id,
        reverse=True,
    )
    # An undo rejects changing/removing the restored body. Repo movement or
    # a different retirement route cannot reopen it. Other rejections retain
    # exact-key scope.
    for rev in reviews:
        g = _parse_note(rev.note)
        if (
            g is not None
            and rev.verdict == "rejected"
            and rev.current
            and g.get("reason") == "undone"
            and _undo_key(str(g.get("key") or "")) == _undo_key(key)
        ):
            return "rejected"
    rejected = False
    for rev in reviews:
        g = _parse_note(rev.note)
        if g is None:
            continue
        row_key = g.get("key")
        if rejection_key is not None and g.get("proposer_reject"):
            if (
                row_key == rejection_key
                and rev.verdict == "rejected"
                and rev.current
                and g.get("prompt") == prompt_version
            ):
                rejected = True
            continue
        if row_key != key:
            continue
        if rev.verdict == "proposed":
            return "pending"
        if rev.verdict == "rejected" and rev.current and not g.get("retryable"):
            if g.get("proposer_reject") and g.get("prompt") != prompt_version:
                return None
            return "rejected"
        break
    return "rejected" if rejected else None


def _key_pending(store: Store, target_kind: str, target_id: int, key: str) -> bool:
    return key_block(store, target_kind, target_id, key) is not None


def proposal_key_pending(store: Store, candidate: GardenCandidate) -> bool:
    """True when this candidate's key may not be proposed: a pending
    garden row carries it, or its newest verdict is a rejection of the
    target's current content (dedup — re-minting must not pile up
    identical proposals or re-ask a decided question)."""
    return _key_pending(
        store, candidate.target_kind, candidate.target_id, candidate.key
    )


def _lock_merge_key(conn: Any, target_kind: str, target_id: int, key: str) -> None:
    """Serialize ledger changes for a merge key.

    Apply takes endpoint row locks before this ledger lock. Ledger-only
    writers must leave refs unlocked: even a third ref can be needed by
    the apply transaction's foreign-key checks when it replays links.
    """
    if target_kind == "ref" and key.startswith("merge:"):
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"garden-proposal:{target_kind}:{target_id}:{key}",),
        )


def emit_proposal(
    store: Store,
    candidate: GardenCandidate,
    *,
    rationale: str,
    model: str | None = None,
    key: str | None = None,
    conn: Any = None,
) -> int | None:
    """Write one ``verdict='proposed'`` reviews row for ``candidate``.

    Returns the new ``review_id``, or ``None`` when an identical pending
    proposal already exists (the idempotency half of "bounded per tick,
    idempotent idem_key" — the ledger, not the job, carries the dedup so
    re-running the same window over an unchanged graph is a no-op).

    ``key`` overrides the dedup token — the runner passes the
    *pre-refinement* candidate key so a proposer changing the action
    (merge → re-axis) can't mint a second pending row for the same
    deterministic signal.
    """
    dedup_key = key or candidate.key
    if (
        conn is None
        and candidate.target_kind == "ref"
        and dedup_key.startswith("merge:")
    ):
        with store.pool.connection() as c:
            return emit_proposal(
                store, candidate, rationale=rationale, model=model, key=key, conn=c
            )
    if conn is not None:
        _lock_merge_key(conn, candidate.target_kind, candidate.target_id, dedup_key)
    if key_block(
        store, candidate.target_kind, candidate.target_id, dedup_key, conn=conn
    ):
        return None
    payload = dict(candidate.payload)
    if candidate.action == "retire" and candidate.detector in MEMORY_APPLY_DETECTORS:
        payload.update(_retirement_successor_pin(store, candidate.target_id, conn=conn))
    note = json.dumps(
        {
            "garden": {
                "v": 1,
                "key": dedup_key,
                "action": candidate.action,
                "detector": candidate.detector,
                "title": candidate.title,
                "evidence": candidate.evidence,
                "payload": payload,
                "rationale": rationale,
            }
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    review = store.record_target_review(
        candidate.target_kind,
        candidate.target_id,
        actor=GARDEN_ACTOR,
        verdict="proposed",
        model=model,
        version=GARDEN_VERSION,
        note=note,
        conn=conn,
    )
    return int(review.review_id)


def record_rejection(
    store: Store,
    candidate: GardenCandidate,
    *,
    rationale: str,
    prompt_version: str,
    model: str | None = None,
    reason: str | None = None,
    key: str | None = None,
) -> int:
    """Write the proposer's ``rejected`` row for ``candidate`` — the memory
    that keeps the next run from re-asking (see the module docstring).
    ``reason`` is a machine-readable code when a deterministic rule, not
    the model, rejected it. ``key`` overrides the dedup token, like
    :func:`emit_proposal`'s — a caller whose question key differs from
    ``candidate.key`` (e.g. pins external evidence sha) passes its own.
    Returns the new ``review_id``."""
    body: dict[str, Any] = {
        "v": 1,
        "key": key or candidate.key,
        "action": candidate.action,
        "detector": candidate.detector,
        "title": candidate.title,
        "evidence": candidate.evidence,
        "rationale": rationale,
        "proposer_reject": True,
        "prompt": prompt_version,
    }
    if reason:
        body["reason"] = reason
    note = json.dumps(
        {"garden": body},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    with store.pool.connection() as conn:
        _lock_merge_key(conn, candidate.target_kind, candidate.target_id, body["key"])
        review = store.record_target_review(
            candidate.target_kind,
            candidate.target_id,
            actor=GARDEN_ACTOR,
            verdict="rejected",
            model=model,
            version=GARDEN_VERSION,
            note=note,
            conn=conn,
        )
    return int(review.review_id)


def resolve_proposal(
    store: Store,
    review_id: int,
    *,
    actor: str,
    verdict: str,
    model: str | None = None,
    extra: dict[str, Any] | None = None,
    conn: Any = None,
) -> Any:
    """Append the terminal (``approved``/``rejected``) verdict for a
    pending proposal — the second bar of two-bars-per-action.

    The row echoes the proposal's ``key`` so both the dedup check and the
    read view fold the pair: newest row wins, and a decided key stops
    reading as pending. Returns the new :class:`Review`, or ``None`` when
    ``review_id`` is not a pending garden row — already decided, or not
    ours. A proposal row keeps ``verdict='proposed'`` after it is
    decided (the ledger is append-only), so "decided" means a second row
    carries ``garden.resolves=<review_id>``; the ``FOR UPDATE`` lock
    makes a concurrent resolver see that row instead of double-deciding.
    ``extra`` merges into the ``garden`` payload (an apply door
    passes e.g. ``{"applied": merge_id}``).
    """

    def _do(c: Any) -> Any:
        prop = c.execute(
            "SELECT target_kind, target_id, note FROM reviews "
            "WHERE review_id = %s AND actor = %s AND verdict = 'proposed'",
            (review_id, GARDEN_ACTOR),
        ).fetchone()
        if prop is None:
            return None
        g = _parse_note(prop[2]) or {}
        _lock_merge_key(c, prop[0], prop[1], str(g.get("key") or ""))
        locked = c.execute(
            "SELECT 1 FROM reviews WHERE review_id = %s FOR UPDATE", (review_id,)
        ).fetchone()
        if locked is None:
            return None
        decided = c.execute(
            "SELECT 1 FROM reviews WHERE note LIKE %s AND note ~ %s LIMIT 1",
            ('%"resolves"%', f'"resolves": {int(review_id)}[^0-9]'),
        ).fetchone()
        if decided is not None:
            return None
        body: dict[str, Any] = {
            "garden": {"v": 1, "key": g.get("key"), "resolves": int(review_id)}
        }
        if extra:
            body["garden"].update(extra)
        return store.record_target_review(
            str(prop[0]),
            int(prop[1]),
            actor=actor,
            verdict=verdict,
            model=model,
            version=GARDEN_VERSION,
            note=json.dumps(body, ensure_ascii=False, sort_keys=True),
            conn=c,
        )

    if conn is not None:
        return _do(conn)
    with store.pool.connection() as c:
        return _do(c)


def record_human_ruling(
    store: Store,
    prop: GardenProposal,
    *,
    actor: str,
    why: str = "",
    conn: Any = None,
) -> Any:
    """Record the human ruling that admits a held proposal's apply (gr739890).

    A ``garden_ruling`` review row on the target names exactly this
    proposal; :func:`~precis.graph.garden.apply.human_ruled` is the only
    check that lets an apply door touch a human-origin or considered
    memory — nothing is ever applied to such a node without it. The row
    is not a terminal verdict on the proposal: the apply door it admits
    resolves the proposal in its own transaction. The note carries no
    top-level ``garden`` object, so the pending fold never sees it.
    """
    note = json.dumps(
        {
            "garden_ruling": {
                "v": 1,
                "proposal": prop.review_id,
                "key": prop.key,
                "action": prop.action,
                "accepted_by": actor,
                "why": why,
            }
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return store.record_target_review(
        prop.target_kind,
        prop.target_id,
        actor=actor,
        verdict="approved",
        version=GARDEN_VERSION,
        note=note,
        conn=conn,
    )


def pending_proposals(
    store: Store,
    *,
    action: str | None = None,
    limit: int = DEFAULT_PENDING_PROPOSAL_LIMIT,
) -> list[GardenProposal]:
    """The read view: garden proposals still awaiting a verdict.

    A proposal stays *pending* while its row is the newest garden row for
    its key — a later ``approved``/``rejected`` row echoing the same key
    (via :func:`resolve_proposal`) retires it. The scan is not restricted
    to ``actor='graph-garden'``: the terminal verdict carries whoever
    decided it (a human, the apply door), so the fold has to read garden
    payloads regardless of actor. ``current=False`` marks proposals the
    target has drifted past (sha no longer matches); a ref target that
    already has a tombstone is also marked ``current=False`` and carries
    ``target_retired``/``retired_successor`` — retirement does not move
    the ref's sha, so without the explicit tombstone read the row would
    present as fresh (gr714718).

    Proposer rejections (graph-garden's own ``rejected`` rows) are left
    out of the scan: no proposal precedes them, so they decide nothing
    here, and they would crowd the over-read window.
    """
    # A filtered read must examine the same recent ledger window as the
    # full listing even when the caller asks for fewer matching rows.
    scan_limit = limit if action is None else max(limit, DEFAULT_PENDING_PROPOSAL_LIMIT)
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT review_id, target_kind, target_id, model, content_sha, "
            "       verdict, note, at, "
            "       coalesce(content_sha = precis_target_sha(target_kind, "
            "                target_id), false) AS current "
            "  FROM reviews WHERE note LIKE %s "
            "   AND NOT (actor = %s AND verdict = 'rejected' AND note LIKE %s) "
            " ORDER BY review_id DESC LIMIT %s",
            # over-read; superseded keys fold below
            ('%"garden"%', GARDEN_ACTOR, '%"proposer_reject": true%', scan_limit * 4),
        ).fetchall()
    seen_keys: set[str] = set()
    out: list[GardenProposal] = []
    for rid, tkind, tid, model, _sha, verdict, note, at, current in rows:
        g = _parse_note(note)
        if g is None:
            continue
        key = str(g.get("key") or "")
        if key in seen_keys:
            continue  # the newest row already determined this key's state
        seen_keys.add(key)
        if verdict != "proposed":
            continue
        if action is not None and str(g.get("action") or "") != action:
            continue
        out.append(_proposal_of(rid, tkind, tid, model, at, current, g))
        if len(out) >= limit:
            break
    return _annotate_tombstones(store, out)


def _proposal_of(
    rid: Any, tkind: Any, tid: Any, model: Any, at: Any, current: Any, g: dict[str, Any]
) -> GardenProposal:
    """The :class:`GardenProposal` of one ``proposed`` ledger row and its
    parsed ``note.garden`` payload ``g``."""
    return GardenProposal(
        review_id=int(rid),
        target_kind=str(tkind),
        target_id=int(tid),
        action=str(g.get("action") or ""),
        key=str(g.get("key") or ""),
        detector=str(g.get("detector") or ""),
        title=str(g.get("title") or ""),
        payload=g.get("payload") or {},
        evidence=g.get("evidence") or {},
        rationale=str(g.get("rationale") or ""),
        model=None if model is None else str(model),
        at=at,
        current=bool(current),
    )


def pending_proposal(store: Store, review_id: int) -> GardenProposal | None:
    """One pending proposal by its ``review_id``, else ``None`` (gr815107).

    The reading of :func:`pending_proposals` for a single row, with no
    window. That listing scans the newest ledger rows only, so a held
    proposal older than the window was listed under a wide ``limit`` and
    still could not be found by the accept and apply commands, which
    looked for it in the default listing.

    Pending means: the row is a ``proposed`` garden row, and no later
    garden row on its target carries its key. A proposal's key names its
    target, and every door writes its verdict on the proposal's own
    target (:func:`resolve_proposal`), so the target's rows are the
    whole fold for this key. Proposer rejections are left out as in the
    listing."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT review_id, target_kind, target_id, model, note, at, "
            "       coalesce(content_sha = precis_target_sha(target_kind, "
            "                target_id), false) AS current "
            "  FROM reviews WHERE review_id = %s AND verdict = 'proposed' "
            "   AND note LIKE %s",
            (int(review_id), '%"garden"%'),
        ).fetchone()
        if row is None:
            return None
        rid, tkind, tid, model, note, at, current = row
        g = _parse_note(note)
        if g is None:
            return None
        later = conn.execute(
            "SELECT note FROM reviews "
            " WHERE target_kind = %s AND target_id = %s AND note LIKE %s "
            "   AND NOT (actor = %s AND verdict = 'rejected' AND note LIKE %s) "
            "   AND review_id > %s",
            (
                tkind,
                tid,
                '%"garden"%',
                GARDEN_ACTOR,
                '%"proposer_reject": true%',
                rid,
            ),
        ).fetchall()
    key = str(g.get("key") or "")
    for (later_note,) in later:
        later_g = _parse_note(later_note)
        if later_g is not None and str(later_g.get("key") or "") == key:
            return None  # a newer row decided, or re-proposed, this key
    return _annotate_tombstones(
        store, [_proposal_of(rid, tkind, tid, model, at, current, g)]
    )[0]


def _applied_merge_decision(
    store: Store, review_id: int, *, conn: Any
) -> tuple[GardenProposal, dict[str, Any]] | None:
    row = conn.execute(
        "SELECT review_id, target_kind, target_id, model, note, at, "
        "       coalesce(content_sha = precis_target_sha(target_kind, "
        "                target_id), false) AS current "
        "FROM reviews WHERE review_id = %s AND verdict = 'proposed' AND actor = %s",
        (review_id, GARDEN_ACTOR),
    ).fetchone()
    if row is None:
        return None
    rid, kind, target, model, note, at, current = row
    garden = _parse_note(note)
    if garden is None or garden.get("action") != "merge" or not garden.get("key"):
        return None
    for review in sorted(
        store.reviews_for(kind, target, conn=conn),
        key=lambda review: review.review_id,
        reverse=True,
    ):
        decision = _parse_note(review.note)
        if decision is None or decision.get("key") != garden["key"]:
            continue
        if (
            review.verdict == "approved"
            and decision.get("resolves") == review_id
            and decision.get("outcome") == "applied"
            and isinstance(decision.get("applied"), str)
            and decision["applied"]
        ):
            return _proposal_of(rid, kind, target, model, at, current, garden), decision
        break
    return None


def applied_merge_proposal(store: Store, review_id: int) -> GardenProposal | None:
    """Read a retry candidate only while its applied verdict heads the key."""
    with store.pool.connection() as conn:
        applied = _applied_merge_decision(store, review_id, conn=conn)
    return applied[0] if applied is not None else None


@dataclass(frozen=True, slots=True)
class RulingEvidence:
    """What a human ruling answered, as recorded on the ledger.

    ``positive`` names the evidence kinds that held at ruling time
    (``same_doi``, ``same_pdf``, ``text_overlap``, …). ``titles`` pins
    each endpoint's recorded title (endpoint ref id → the title the
    detector saw), and ``dois`` each endpoint's recorded DOI values. The
    recheck compares the live pair against these recorded values, not
    just the evidence kinds: a body-only fetch leaves every pin
    standing, while replacing both titles with a new matching pair or
    swapping the sole recorded DOI must refuse — the ruling answered
    the papers it saw (review td816400)."""

    positive: frozenset[str]
    titles: dict[int, str]
    dois: dict[int, frozenset[str]]


def ruling_evidence(
    store: Store, review_id: int, *, conn: Any = None
) -> RulingEvidence | None:
    """Collect the recorded identity evidence — kinds and the title /
    DOI values themselves — from the proposal, decision holds and
    applied verdicts for this review, including its original application.
    A ruled apply refusal describes evidence observed on that attempt,
    so it cannot add requirements to the ruling."""

    def _do(c: Any) -> RulingEvidence | None:
        row = c.execute(
            "SELECT target_kind, target_id, note FROM reviews "
            "WHERE review_id = %s AND verdict = 'proposed' AND note LIKE %s",
            (int(review_id), '%"garden"%'),
        ).fetchone()
        if row is None:
            return None
        g = _parse_note(row[2]) or {}
        from precis.graph.garden.consumer import CONSUMER_ACTOR

        evidence = g.get("evidence") or {}
        positive: set[str] = set()
        titles: dict[int, str] = {}
        dois: dict[int, frozenset[str]] = {}

        def add_identity(identity: Any) -> None:
            if isinstance(identity, dict) and isinstance(
                identity.get("positive"), list
            ):
                positive.update(p for p in identity["positive"] if isinstance(p, str))

        add_identity(evidence)
        add_identity(evidence.get("identity"))
        add_identity(g.get("identity"))
        if evidence.get("doi") == "same":
            positive.add("same_doi")
        if evidence.get("same_pdf") is True:
            positive.add("same_pdf")
        # The detector records the values it matched on; the payload
        # names which endpoint each value belongs to (winner first).
        payload = g.get("payload") or {}
        recorded_titles = evidence.get("titles")
        recorded_dois = evidence.get("dois")
        if (
            isinstance(recorded_titles, list)
            and len(recorded_titles) == 2
            and isinstance(recorded_dois, list)
            and len(recorded_dois) == 2
            and isinstance(payload.get("winner"), int)
            and isinstance(payload.get("loser"), int)
        ):
            winner, loser = int(payload["winner"]), int(payload["loser"])
            titles[winner] = str(recorded_titles[0] or "")
            titles[loser] = str(recorded_titles[1] or "")
            for ref_id, side in ((winner, recorded_dois[0]), (loser, recorded_dois[1])):
                if isinstance(side, list):
                    dois[ref_id] = frozenset(
                        {str(d).lower() for d in side if str(d).strip()}
                    )
        for review in store.reviews_for(row[0], row[1], conn=c):
            decision = _parse_note(review.note)
            if decision is not None:
                if (
                    review.verdict == "approved"
                    and decision.get("resolves") == review_id
                    and decision.get("outcome") == "applied"
                ):
                    add_identity(decision.get("identity"))
                continue
            if review.actor != CONSUMER_ACTOR or review.verdict != "proposed":
                continue
            try:
                hold = json.loads(review.note or "").get("garden_review")
            except (TypeError, ValueError, AttributeError):
                continue
            if (
                isinstance(hold, dict)
                and hold.get("proposal") == review_id
                and hold.get("held") not in (None, "", "apply_refused")
            ):
                add_identity(hold.get("identity"))
        return RulingEvidence(
            positive=frozenset(positive),
            titles=titles,
            dois=dois,
        )

    if conn is not None:
        return _do(conn)
    with store.pool.connection() as c:
        return _do(c)


def record_merge_reapply(
    store: Store,
    review_id: int,
    *,
    actor: str,
    extra: dict[str, Any],
    conn: Any,
) -> Any:
    """Append a verdict only if the latest application has been reversed.

    The apply transaction holds both endpoint locks. Undo clears the
    loser's merge record and revives it under those same locks.
    """
    applied = _applied_merge_decision(store, review_id, conn=conn)
    if applied is None:
        return None
    prop, decision = applied
    loser, winner = extra["loser"], extra["winner"]
    # The applied direction can differ from the proposed one — the body
    # reversal keeps the fuller copy — so the pair is compared as a set.
    if (
        prop.target_kind != "ref"
        or prop.target_id not in (loser, winner)
        or {prop.payload.get("loser"), prop.payload.get("winner")} != {loser, winner}
        or {decision.get("loser"), decision.get("winner")} != {loser, winner}
    ):
        return None
    rows = conn.execute(
        "SELECT retired_at, meta ? 'garden_merge', meta ? 'superseded_by' "
        "FROM refs WHERE ref_id = ANY(%s)",
        ([loser, winner],),
    ).fetchall()
    if len(rows) != 2 or any(
        retired is not None or merged or redirected
        for retired, merged, redirected in rows
    ):
        return None
    body = {"garden": {**extra, "v": 1, "key": prop.key, "resolves": review_id}}
    return store.record_target_review(
        prop.target_kind,
        prop.target_id,
        actor=actor,
        verdict="approved",
        version=GARDEN_VERSION,
        note=json.dumps(body, ensure_ascii=False, sort_keys=True),
        conn=conn,
    )


def _annotate_tombstones(
    store: Store, proposals: list[GardenProposal]
) -> list[GardenProposal]:
    """Mark pending proposals whose ref target already has a tombstone.

    Retirement sets ``refs.retired_at`` without moving
    ``precis_target_sha``, so the sha pin still matches and the row would
    present as fresh. Each retired target becomes ``current=False`` with
    ``target_retired=True``; ``retired_successor`` carries the
    tombstone's ``meta.superseded_by`` (a handle string from the audited
    delete door, or a raw ref id from ``supersede`` — formatted here), or
    ``None`` for a successorless retirement. Both decisions stay in the
    audit history: this read annotates, nothing is resolved. Distinct
    pending rows on the same retired target each carry the mark.
    """
    ref_ids = sorted({p.target_id for p in proposals if p.target_kind == "ref"})
    if not ref_ids:
        return proposals
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta->>'superseded_by' FROM refs "
            "WHERE ref_id = ANY(%s) AND retired_at IS NOT NULL",
            (ref_ids,),
        ).fetchall()
    if not rows:
        return proposals
    raw_successor = {int(ref_id): raw for ref_id, raw in rows}
    digit_ids = [
        int(str(raw))
        for raw in raw_successor.values()
        if raw is not None and str(raw).isdigit()
    ]
    kind_of: dict[int, str] = {}
    if digit_ids:
        kind_of = {
            int(ref.id): str(ref.kind)
            for ref in store.fetch_refs_by_ids(digit_ids, include_deleted=True).values()
        }

    def successor_handle(raw: Any) -> str | None:
        if raw is None:
            return None
        text = str(raw)
        if text.isdigit():
            kind = kind_of.get(int(text))
            return _format_handle(kind, int(text)) if kind else f"ref {text}"
        return text

    tombstones = {
        ref_id: successor_handle(raw) for ref_id, raw in raw_successor.items()
    }
    return [
        replace(
            p,
            current=False,
            target_retired=True,
            retired_successor=tombstones[p.target_id],
        )
        if p.target_kind == "ref" and p.target_id in tombstones
        else p
        for p in proposals
    ]


def proposal_holds(store: Store, review_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Consumer holds on ``review_ids``, keyed by proposal id.

    A hold is the consumer's non-terminal ``garden_review`` note
    (``actor='garden-consumer'``, ``verdict='proposed'``) carrying
    ``held``/``why``/``apply`` — why the proposal waits on a human and
    what the follow-up is. The newest hold per proposal wins; notes that
    fail to parse or name a different ``proposal`` are skipped. Shared by
    the CLI's proposals/reject commands and the MCP
    ``/garden/proposals`` view + ``mode='garden-reject'`` door."""
    from precis.graph.garden.consumer import CONSUMER_ACTOR

    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT p.review_id, h.note FROM reviews p JOIN reviews h "
            "ON h.target_kind = p.target_kind AND h.target_id = p.target_id "
            "WHERE p.review_id = ANY(%s) AND h.actor = %s AND h.note LIKE %s "
            "ORDER BY h.review_id DESC",
            (review_ids, CONSUMER_ACTOR, '%"garden_review"%'),
        ).fetchall()
    holds: dict[int, dict[str, Any]] = {}
    for review_id, note in rows:
        try:
            hold = json.loads(note).get("garden_review")
        except (TypeError, ValueError, AttributeError):
            continue
        if (
            isinstance(hold, dict)
            and hold.get("proposal") == review_id
            and hold.get("held")
        ):
            holds.setdefault(review_id, hold)
    return holds


@dataclass(frozen=True, slots=True)
class MergeLedgerEntry:
    """One fold of the merge-action slice of the garden ledger
    (gr548660): the proposal row plus its terminal verdict."""

    review_id: int  # the proposal row's review_id (resolves target)
    target_kind: str
    target_id: int
    key: str
    detector: str
    title: str
    evidence: dict[str, Any]
    payload: dict[str, Any]  # the proposal's pair (loser/winner pre-verdict)
    rationale: str
    verdict: str  # 'proposed' (still pending) | 'approved' | 'rejected'
    model: str | None
    proposed_at: Any
    decided_at: Any | None
    decided_by: str | None  # actor on the terminal row
    merge_id: str | None  # garden.applied — the merge record's id
    loser_id: int | None  # garden.loser on the approved row
    winner_id: int | None  # garden.winner on the approved row
    outcome: str | None  # garden.outcome — 'applied' | 'already_merged'
    undone: bool
    current: bool  # the proposal row's content_sha still matches


class _MergeAcc:
    """Per-key fold state for :func:`merge_ledger`."""

    __slots__ = ("proposal", "terminal")

    def __init__(self) -> None:
        self.proposal: tuple[Any, dict[str, Any]] | None = None
        self.terminal: tuple[Any, dict[str, Any]] | None = None


def merge_ledger(
    store: Store,
    *,
    since: Any | None = None,
    limit: int = 200,
) -> list[MergeLedgerEntry]:
    """The merge-action slice of the garden review ledger (gr548660).

    Same fold as :func:`pending_proposals` — newest garden row per key
    decides, and a terminal row pairs with the ``proposed`` row it
    resolves — but keeps merge keys in every state (pending, approved,
    rejected), not just pending. ``merge_id`` / ``loser_id`` /
    ``winner_id`` / ``outcome`` come from the approved row's ``garden``
    extras (``resolve_proposal``'s ``extra`` on the apply path).
    ``outcome`` is ``'applied'`` for a real merge — its pair is the
    applied direction, which the body reversal can flip from the
    proposal's — and ``'already_merged'`` for a close that found both
    refs already resolving to one live survivor (gr815299): its pair is
    the proposed one and names the review's endpoints, not a merge.

    ``undone`` asks the loser ref whether it still carries
    ``meta.garden_merge`` for this merge — ``undo_merge`` clears that
    record and writes no ledger row, so the loser's own row is the only
    place the reversal shows. A rejected terminal carrying
    ``reason='undone'``/``undone=<id>`` (the relink convention) marks it
    too. ``since`` filters on the deciding row's ``at``.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT review_id, target_kind, target_id, model, content_sha, "
            "       verdict, note, at, actor, "
            "       coalesce(content_sha = precis_target_sha(target_kind, "
            "                target_id), false) AS current "
            "  FROM reviews WHERE note LIKE %s "
            "   AND NOT (actor = %s AND verdict = 'rejected' AND note LIKE %s) "
            " ORDER BY review_id DESC LIMIT %s",
            ('%"garden"%', GARDEN_ACTOR, '%"proposer_reject": true%', limit * 8),
        ).fetchall()

    accs: dict[str, _MergeAcc] = {}
    order: list[str] = []
    for row in rows:
        g = _parse_note(row[6])
        if g is None or g.get("proposer_reject"):
            continue
        key = str(g.get("key") or "")
        if key not in accs:
            accs[key] = _MergeAcc()
            order.append(key)
        acc = accs[key]
        if row[5] == "proposed":
            # Newest proposal wins (a re-opened key); an earlier terminal
            # already in the acc belongs to a previous decision round and
            # stays — the pair reads proposed again either way.
            if acc.proposal is None:
                acc.proposal = (row, g)
        elif acc.terminal is None and acc.proposal is None:
            acc.terminal = (row, g)

    cand: list[
        tuple[tuple[Any, dict[str, Any]], tuple[Any, dict[str, Any]] | None]
    ] = []
    for key in order:
        acc = accs[key]
        if acc.proposal is None:
            # A decided key whose proposal row fell off the over-read
            # window — without it the action is unverifiable, so skip.
            continue
        if str(acc.proposal[1].get("action") or "") != "merge":
            continue
        if since is not None:
            deciding = acc.terminal[0][7] if acc.terminal else acc.proposal[0][7]
            if deciding is not None and deciding < since:
                continue
        cand.append((acc.proposal, acc.terminal))
        if len(cand) >= limit:
            break

    # Undone detection: a merge is still applied only while the loser
    # carries its garden_merge record for this merge_id.
    losers: set[int] = set()
    for _prop, term in cand:
        if term is None or term[1].get("applied") is None:
            continue
        try:
            losers.add(int(term[1]["loser"]))
        except (KeyError, TypeError, ValueError):
            continue
    live_merges: dict[int, str] = {}
    if losers:
        with store.pool.connection() as conn:
            for rid, mid in conn.execute(
                "SELECT ref_id, meta->'garden_merge'->>'merge_id' "
                "FROM refs WHERE ref_id = ANY(%s)",
                (list(losers),),
            ).fetchall():
                if mid is not None:
                    live_merges[int(rid)] = str(mid)

    out: list[MergeLedgerEntry] = []
    for (prop_row, prop_g), term in cand:
        term_g: dict[str, Any] = term[1] if term is not None else {}
        merge_id = term_g.get("applied")
        try:
            loser = int(term_g["loser"]) if term_g.get("loser") is not None else None
        except (TypeError, ValueError):
            loser = None
        try:
            winner = int(term_g["winner"]) if term_g.get("winner") is not None else None
        except (TypeError, ValueError):
            winner = None
        undone = term_g.get("reason") == "undone" or term_g.get("undone") is not None
        if (
            merge_id is not None
            and not undone
            and loser is not None
            and live_merges.get(loser) != str(merge_id)
        ):
            undone = True
        out.append(
            MergeLedgerEntry(
                review_id=int(prop_row[0]),
                target_kind=str(prop_row[1]),
                target_id=int(prop_row[2]),
                key=str(prop_g.get("key") or ""),
                detector=str(prop_g.get("detector") or ""),
                title=str(prop_g.get("title") or ""),
                evidence=prop_g.get("evidence") or {},
                payload=prop_g.get("payload") or {},
                rationale=str(prop_g.get("rationale") or ""),
                verdict="proposed" if term is None else str(term[0][5]),
                model=None if prop_row[3] is None else str(prop_row[3]),
                proposed_at=prop_row[7],
                decided_at=None if term is None else term[0][7],
                decided_by=None if term is None else str(term[0][8]),
                merge_id=None if merge_id is None else str(merge_id),
                loser_id=loser,
                winner_id=winner,
                outcome=(
                    str(term_g["outcome"])
                    if term_g.get("outcome") is not None
                    else None
                ),
                undone=undone,
                current=bool(prop_row[9]),
            )
        )
    return out


__all__ = [
    "GARDEN_ACTOR",
    "GARDEN_VERSION",
    "GardenProposal",
    "MergeLedgerEntry",
    "emit_proposal",
    "is_memory_action",
    "key_block",
    "memory_retirement_drift",
    "memory_successor_refusal",
    "merge_ledger",
    "pending_proposal",
    "pending_proposals",
    "proposal_holds",
    "proposal_key_pending",
    "record_human_ruling",
    "record_rejection",
    "resolve_proposal",
]
