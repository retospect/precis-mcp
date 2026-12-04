"""``precis garden`` — the graph gardener's human-facing surface.

The ``graph_garden`` job only ever *proposes*: ``reviews`` rows with
``verdict='proposed'`` and a JSON evidence payload (migration 0185;
``precis.graph.garden``). This command is where a human reads them and
acts:

* ``precis garden proposals`` — the pending-proposal read view: every
  garden proposal still awaiting a verdict, newest first, flagged
  ``stale`` when the target has drifted past the sha the proposal was
  written against. Consumer holds show their reason and follow-up.
* ``precis garden apply <review_id>`` — the explicit apply door.
  For ``action=merge`` proposals the loser's links repoint onto the
  winner, the loser retires as an alias, and the proposal flips to
  ``approved`` (the second bar) — all one transaction. For
  ``action=compact`` proposals it runs the reviewed per-sentence plan
  as one undoable unit — the only door a compaction applies through;
  the consumer never applies one itself. Relink proposals apply through
  the consumer's reviewed door (gr507641), not this verb; other actions
  are still manual work.
* ``precis garden undo <apply_id>`` — reverse an applied
  merge from the reversal record on the loser (``meta.garden_merge``),
  or delete the edge a relink wrote (``links.meta.garden_relink``,
  ids ``garden-relink:…``). Memory rewrites, supersedes and retirements
  restore their saved node/link snapshots and reject the restored key.
* ``precis garden accept <review_id> [--why …]`` — rule on one held
  decision proposal from the held-proposal digest (gr739890): records
  the human ruling that alone lets an apply door touch a human-origin
  or considered node, then runs the proposal's apply door. A ruled
  paper merge re-checks the identity evidence live rather than the
  stored sha pins, so later content drift does not stale it, and a
  pair already folded into one survivor closes as ``already_merged``
  (gr815299). A review whose merge ``undo`` reversed accepts again —
  the pair re-applies under a fresh verdict row, the ruling preserved
  (gr815299). Rejecting instead closes the proposal.
* ``precis garden restore <slug-or-id>`` — revive a superseded paper
  without reversing migrated content. This operator-only CLI resolves the
  original row, bypassing redirects; garden merges must use ``undo`` so
  their recorded link reversal stays intact.
* ``precis garden review [--per-day N] [--min-age-days N]`` — the
  sampled reviewer burn-down: a frontier-tier model verdict on the
  oldest open proposals, recorded as non-terminal ``garden-reviewer``
  rows (the proposal stays open for a human).
* ``precis garden stats`` — the per-detector reviewer agreement rate
  plus pending counts, and the grounding-coverage block: substantive-claim
  denominators and scan boundaries from the audit rows (gr634490).
  Reporting only, no gate.

Non-merge proposals get ``precis garden reject <review_id>`` to retire
them from the queue without an apply. Rejecting an ``apply_error`` hold
reopens its key for a fresh proposal after the error is fixed; the
``apply_refused`` hold a refused ruled merge leaves rejects the same
way — the ruling stands, the key re-opens (gr815299).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import TYPE_CHECKING

from precis.cli._common import bind_process_store, resolve_dsn
from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.store import Store

if TYPE_CHECKING:
    from precis.graph.garden.apply import MergeRecord


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the ``garden`` subparser on ``sub``."""
    p = sub.add_parser(
        "garden",
        help="Read/act on graph-gardener proposals (merge apply + undo).",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    gp = p.add_subparsers(dest="garden_cmd", required=True)

    prop = gp.add_parser("proposals", help="List pending graph-gardener proposals.")
    prop.add_argument(
        "--action",
        choices=[
            "merge",
            "split",
            "relink",
            "prune",
            "tag",
            "rewrite",
            "supersede",
            "retire",
            "compact",
        ],
        default=None,
        help="Show only proposals of one action kind.",
    )
    prop.add_argument("--limit", type=int, default=200)
    prop.add_argument("--dsn", default=None, help="Database URL override.")

    for name, helptext, arg in (
        (
            "apply",
            "Apply an accepted proposal (merge or compact).",
            "review_id",
        ),
        (
            "reject",
            "Reject a pending proposal (it leaves the pending view).",
            "review_id",
        ),
        (
            "accept",
            "Rule on a held decision proposal: record the ruling and apply it.",
            "review_id",
        ),
        (
            "undo",
            "Undo an applied merge, relink or memory action by its recorded id.",
            "apply_id",
        ),
    ):
        sp = gp.add_parser(name, help=helptext)
        sp.add_argument(arg, help=f"The {arg} to act on.")
        sp.add_argument(
            "--by",
            default=None,
            help="Actor recorded on the verdict/merge (default: $USER).",
        )
        sp.add_argument("--dsn", default=None, help="Database URL override.")
        if name == "accept":
            sp.add_argument(
                "--why",
                default=None,
                help="Reason recorded on the ruling (default: a digest accept).",
            )

    restore = gp.add_parser(
        "restore", help="Restore a superseded paper without moving content back."
    )
    restore.add_argument(
        "ref", metavar="slug-or-id", help="Cite key, pa handle or ref id."
    )
    restore.add_argument("--by", default=None, help="Recorded actor (default: $USER).")
    restore.add_argument("--dsn", default=None, help="Database URL override.")
    restore.add_argument("--reason", default=None, help="Reason for restoration.")
    restore.add_argument(
        "--dry-run", action="store_true", help="Validate without writes."
    )

    rev = gp.add_parser(
        "review",
        help="Sampled reviewer verdicts on the oldest open proposals.",
    )
    rev.add_argument("--per-day", type=int, default=20)
    rev.add_argument("--min-age-days", type=int, default=3)
    rev.add_argument(
        "--fable-per-day",
        type=int,
        default=5,
        help="How many of the day's sampled proposals the Fable "
        "re-review also sees (0 disables it).",
    )
    rev.add_argument("--dsn", default=None, help="Database URL override.")

    st = gp.add_parser(
        "stats",
        help="Reviewer agreement rate per detector (report only).",
    )
    st.add_argument("--dsn", default=None, help="Database URL override.")
    return p


def _actor(args: argparse.Namespace) -> str:
    return args.by or os.environ.get("USER") or "human"


def _proposals(args: argparse.Namespace, store: Store) -> None:
    from precis.graph.garden.proposals import pending_proposals, proposal_holds

    rows = pending_proposals(store, action=args.action, limit=args.limit)
    if not rows:
        print("no pending garden proposals")
        return
    holds = proposal_holds(store, [p.review_id for p in rows])
    for p in rows:
        print(
            f"review {p.review_id}: {p.action} {p.target_kind}:{p.target_id}"
            f"{p.stale_marker()}\n    {p.title} — {p.rationale}"
        )
        if hold := holds.get(p.review_id):
            print(f"    held: {hold['held']} — {hold.get('why', '')}")
            if hold.get("apply"):
                print(f"    next: {hold['apply']}")
        for k, v in sorted(p.evidence.items()):
            print(f"    {k}: {v}")
        if p.payload:
            print(f"    payload: {p.payload}")


def _apply(args: argparse.Namespace, store: Store) -> None:
    from precis.graph.garden.apply import apply_merge
    from precis.graph.garden.proposals import pending_proposal

    review_id = int(args.review_id)
    prop = pending_proposal(store, review_id)
    if prop is None:
        print(
            f"no pending garden proposal review_id={review_id}",
            file=sys.stderr,
        )
        sys.exit(2)
    if prop.action == "compact":
        from precis.graph.garden.apply import apply_compact

        compact = apply_compact(store, review_id, actor=_actor(args))
        print(
            f"compacted ref {compact['target']} ({compact['compact_id']}) — "
            f"{len(compact['edits'])} edit(s), "
            f"{len(compact['puts'])} minted child(ren), "
            f"shell {compact['shell']['fate']}; "
            f"`precis garden undo {compact['compact_id']}` reverses"
        )
        return
    if prop.action != "merge":
        print(
            f"review {review_id} is a {prop.action!r} proposal — the apply "
            "door handles merges and compaction plans only; carry it out "
            f"by hand or `precis garden reject {review_id}`.",
            file=sys.stderr,
        )
        sys.exit(2)
    loser, winner = prop.payload.get("loser"), prop.payload.get("winner")
    if not isinstance(loser, int) or not isinstance(winner, int):
        print(
            f"review {review_id} has no loser/winner payload — refusing",
            file=sys.stderr,
        )
        sys.exit(2)
    rec = apply_merge(store, loser, winner, actor=_actor(args), review_id=review_id)
    _print_merge(rec)


def _print_merge(rec: MergeRecord) -> None:
    body = (
        f"kept body from ref {rec.body_source} ({rec.body_chunks} chunks); "
        if rec.body_source is not None
        else ""
    )
    print(
        f"merged ref {rec.loser} into {rec.winner} "
        f"({rec.merge_id}) — {len(rec.links)} edge(s) replayed; "
        f"{body}`precis garden undo {rec.merge_id}` reverses"
    )


def _accept(args: argparse.Namespace, store: Store) -> None:
    """Rule on one held decision proposal: record the human ruling and
    apply the proposal through its reviewed door (gr739890)."""
    from precis.graph.garden import apply as doors
    from precis.graph.garden import retraction
    from precis.graph.garden.consumer import decision_record
    from precis.graph.garden.digest import DECISION_HOLDS
    from precis.graph.garden.proposals import (
        applied_merge_proposal,
        pending_proposal,
        proposal_holds,
        record_human_ruling,
    )

    review_id = int(args.review_id)
    prop = pending_proposal(store, review_id)
    retry = False
    if prop is None:
        # The merge may have been applied and later undone: undo_merge
        # restores the refs but leaves the terminal verdict, so the
        # review no longer reads pending. Accepting it again re-applies
        # the pair — a fresh ruling and verdict row, the originals
        # untouched (gr815299).
        prop = applied_merge_proposal(store, review_id)
        if prop is None:
            print(
                f"review {review_id} is neither pending nor the latest applied merge; "
                "check `precis garden proposals` for a newer pending review",
                file=sys.stderr,
            )
            sys.exit(2)
        retry = True
    if retry:
        if prop.payload.get("kind") != "paper":
            # The retry door re-checks paper identity evidence; a
            # non-paper pair has no evidence check to re-run, so the
            # retry would skip the sha pins and the live duplicate
            # check it cannot replace (review td816400).
            print(
                f"review {review_id}'s undone merge is not a paper pair — "
                "the retry re-checks paper identity evidence only; "
                "re-propose the merge and rule on the fresh review",
                file=sys.stderr,
            )
            sys.exit(2)
        rl, rw = prop.payload.get("loser"), prop.payload.get("winner")
        try:
            done = (
                isinstance(rl, int)
                and isinstance(rw, int)
                and doors.merge_already_done(store, rl, rw)
            )
        except doors.MergeRefused as exc:
            print(f"garden: {exc}", file=sys.stderr)
            sys.exit(2)
        if done:
            print(
                f"review {review_id} is already applied — refs {rl} and {rw} "
                "resolve to one live ref; `precis garden undo <merge_id>` "
                "first if the merge was wrong"
            )
            return
    else:
        hold = proposal_holds(store, [review_id]).get(review_id, {})
        if hold.get("held") not in DECISION_HOLDS:
            print(
                f"review {review_id} is held as {hold.get('held')!r} — accept rules "
                "decision holds only (human protection, paper identity); use "
                f"`precis garden apply {review_id}` or "
                f"`precis garden reject {review_id}` instead",
                file=sys.stderr,
            )
            sys.exit(2)
    actor = _actor(args)
    why = args.why or "accepted from the held-proposal digest"
    record_human_ruling(store, prop, actor=actor, why=why)
    extra = decision_record(
        prop, outcome="applied", why=f"human ruling by {actor}: {why}", model=None
    )
    try:
        if prop.action == retraction.ACTION:
            try:
                retraction.apply(store, prop, actor=actor, model=None, extra=extra)
            except retraction.RetractionApplyRefused as exc:
                print(str(exc), file=sys.stderr)
                sys.exit(2)
            print(f"Recorded retraction verdict for dc{prop.target_id}")
            return
        if prop.action == "rewrite":
            rec = doors.apply_rewrite(
                store, review_id, actor=actor, verdict_extra=extra
            )
            print(
                f"applied rewrite on ref {rec.target} ({rec.rewrite_id}) — "
                f"`precis garden undo {rec.rewrite_id}` reverses"
            )
            return
        if prop.action == "supersede":
            superseded = doors.apply_supersede(
                store, review_id, actor=actor, verdict_extra=extra
            )
            print(
                f"superseded ref {superseded['target']} by me{superseded['successor']} "
                f"(`precis garden undo garden-supersede:{superseded['target']}:{review_id}` "
                "reverses)"
            )
            return
        if prop.action == "retire":
            retired = doors.apply_retire(
                store, review_id, actor=actor, verdict_extra=extra
            )
            print(
                f"retired ref {retired['target']} "
                f"(`precis garden undo garden-retire:{retired['target']}:{review_id}` "
                "reverses)"
            )
            return
        if prop.action == "split":
            split = doors.apply_split(
                store, review_id, actor=actor, verdict_extra=extra
            )
            print(
                f"split ref {split.target} ({split.split_id}) — "
                f"`precis garden undo {split.split_id}` reverses"
            )
            return
        if prop.action == "compact":
            compact = doors.apply_compact(
                store, review_id, actor=actor, verdict_extra=extra
            )
            print(
                f"compacted ref {compact['target']} ({compact['compact_id']}) — "
                f"{len(compact['edits'])} edit(s), "
                f"{len(compact['puts'])} minted child(ren), "
                f"shell {compact['shell']['fate']}; "
                f"`precis garden undo {compact['compact_id']}` reverses"
            )
            return
        if prop.action == "relink":
            relinked = doors.apply_relink(
                store, review_id, actor=actor, verdict_extra=extra
            )
            print(
                f"relinked review {review_id} ({relinked.relink_id}) — "
                f"`precis garden undo {relinked.relink_id}` reverses"
            )
            return
        if prop.action == "merge":
            loser, winner = prop.payload.get("loser"), prop.payload.get("winner")
            if not isinstance(loser, int) or not isinstance(winner, int):
                print(
                    f"review {review_id} has no loser/winner payload — refusing",
                    file=sys.stderr,
                )
                sys.exit(2)
            if retry:
                remerged = doors.apply_merge(
                    store,
                    loser,
                    winner,
                    actor=actor,
                    review_id=review_id,
                    human_ruling=True,
                    reapply=True,
                    verdict_extra=extra,
                )
                if isinstance(remerged, doors.AlreadyMerged):
                    print(
                        f"review {review_id} closed: refs {loser} and {winner} "
                        "already resolve to one live ref"
                    )
                    return
                print(
                    f"re-merged ref {remerged.loser} into {remerged.winner} "
                    f"({remerged.merge_id}) — the earlier merge was undone; "
                    f"{len(remerged.links)} edge(s) replayed; "
                    f"`precis garden undo {remerged.merge_id}` reverses"
                )
                return
            merged = doors.apply_merge(
                store,
                loser,
                winner,
                actor=actor,
                review_id=review_id,
                # A human ruling decides the identity question — the paper
                # gate does not re-refuse a pair Reto accepted (gr739890),
                # and later content drift does not stale it: the apply
                # door re-checks the ruling's evidence live instead
                # (gr815299). The already-merged close is decided under
                # the same endpoint locks as the apply.
                human_ruling=True,
                close_if_merged=True,
                verdict_extra=extra,
            )
            if isinstance(merged, doors.AlreadyMerged):
                print(
                    f"review {review_id} closed: refs {loser} and {winner} "
                    "already resolve to one live ref"
                )
                return
            _print_merge(merged)
            return
        print(
            f"review {review_id} is a {prop.action!r} proposal with no apply "
            "door — the ruling is recorded; carry the action out by hand or "
            f"`precis garden reject {review_id}`.",
            file=sys.stderr,
        )
        sys.exit(2)
    except (doors.MergeRefused, BadInput, NotFound) as exc:
        hint = (
            f" next: inspect the pair and any newer review in `precis garden proposals`; "
            f"after resolving the refusal, retry `precis garden accept {review_id}`."
            if retry and not exc.next
            else ""
        )
        if isinstance(exc, doors.MergeRefused) and not retry and prop.action == "merge":
            # The ruled apply refused — leave the refusal visible as the
            # proposal's newest hold (``apply_refused``), so the pending
            # view names why it still waits and `garden reject` records
            # a retryable rejection instead of closing the key for good.
            from precis.graph.garden.consumer import _hold_for_human

            _hold_for_human(
                store,
                prop,
                reason="apply_refused",
                why=f"the ruled merge apply refused ({exc.reason}): {exc.why}",
                identity=exc.detail if isinstance(exc.detail, dict) else None,
                apply=(
                    exc.next
                    if isinstance(exc.next, str)
                    else f"`precis garden reject {review_id}` — recorded "
                    "retryable, the merge key re-opens for a fresh proposal"
                ),
            )
            if not exc.next:
                hint += (
                    f" next: `precis garden reject {review_id}` closes the "
                    "pending review — the rejection is recorded retryable, "
                    "so the merge key re-opens for a fresh proposal"
                )
        print(
            f"garden: ruling recorded but apply refused on review {review_id}: {exc}{hint}",
            file=sys.stderr,
        )
        sys.exit(2)


def _reject(args: argparse.Namespace, store: Store) -> None:
    from precis.graph.garden.proposals import proposal_holds, resolve_proposal

    review_id = int(args.review_id)
    hold = proposal_holds(store, [review_id]).get(review_id, {})
    extra = (
        {"reason": hold["held"], "retryable": True}
        if hold.get("held") in {"apply_error", "unresolved", "apply_refused"}
        else None
    )
    row = resolve_proposal(
        store, review_id, actor=_actor(args), verdict="rejected", extra=extra
    )
    if row is None:
        print(
            f"no pending garden proposal review_id={args.review_id}",
            file=sys.stderr,
        )
        sys.exit(2)
    suffix = " — retryable after the held issue is fixed" if extra else ""
    print(f"rejected proposal {args.review_id}{suffix}")


def _undo(args: argparse.Namespace, store: Store) -> None:
    from precis.graph.garden.apply import (
        undo_compact,
        undo_merge,
        undo_relink,
        undo_retirement,
        undo_rewrite,
        undo_split,
    )

    apply_id = args.apply_id
    if apply_id.startswith("garden-compact:"):
        counts = undo_compact(store, apply_id, actor=_actor(args))
        print(
            f"undid {apply_id}: {counts['edits_restored']} body edit(s) restored, "
            f"{counts['puts_retired']} minted node(s) retired, "
            f"{counts['links_restamped']} link(s) restamped"
        )
        return
    if apply_id.startswith("garden-split:"):
        counts = undo_split(store, apply_id, actor=_actor(args))
        print(
            f"undid {apply_id}: {counts['children_deleted']} child(ren) removed, "
            f"parent restored, {counts['links_restored']} link(s) restored"
        )
        return
    if apply_id.startswith(("garden-supersede:", "garden-retire:")):
        counts = undo_retirement(store, apply_id, actor=_actor(args))
        print(
            f"undid {apply_id}: memory restored, {counts['links_restored']} link(s) restored, "
            f"{counts['links_restamped']} link(s) restamped"
        )
        return
    if apply_id.startswith("garden-rewrite:"):
        counts = undo_rewrite(store, apply_id, actor=_actor(args))
        print(
            f"undid {apply_id}: prior body restored, "
            f"{counts['links_restored']} link(s) restored"
        )
        return
    if apply_id.startswith("garden-relink:"):
        counts = undo_relink(store, apply_id, actor=_actor(args))
        print(f"undid {apply_id}: {counts['links_deleted']} link(s) deleted")
        return
    counts = undo_merge(store, apply_id)
    print(
        f"undid {apply_id}: {counts['links_restored']} link(s) "
        f"restored, {counts['links_deleted']} merge-made deleted, "
        f"{counts['aliases_removed']} alias(es) removed"
    )


def _restore(args: argparse.Namespace, store: Store) -> None:
    from precis.store.revision_context import revision_context

    address = args.ref.strip()
    numeric = re.fullmatch(r"(?:pa)?([0-9]+)", address)
    scope = (
        "retired_at, meta.superseded_by and meta.dedup cleared; "
        "incoming supersedes edges removed. Identifiers, body/PDF, "
        "bibliography references and ordinary links are not moved back; "
        "audit history is preserved. cite_keys the merge re-homed to the "
        "survivor move back onto the restored ref, and the loser's own "
        "cite_key_alias redirects move back as aliases — survivor-owned "
        "keys stay put."
    )
    with (
        revision_context(
            args.reason,
            actor=_actor(args),
            trust_origin="human",
            trust_actor_type="operator",
        ),
        store.tx() as conn,
    ):
        # Resolve and lock the original row together: normal handle resolution
        # follows the redirect and would restore the winner instead. A merged
        # ref's cite_key no longer sits on the tombstone — the gr524022 fold
        # re-homes it as cite_key_alias on the survivor and stamps the moved
        # sets on the loser (meta.rehomed_cite_keys /
        # meta.rehomed_cite_key_aliases) — so the marker, not any alias on
        # the survivor, pins which loser owned the key. A live ref
        # that holds the key outright only matches when no retired ref
        # claims it (the marker wins — it is the merge's own record).
        if numeric:
            rows = conn.execute(
                "SELECT r.ref_id, r.kind, r.retired_at, r.meta "
                "FROM refs r WHERE r.ref_id = %s FOR UPDATE OF r",
                (int(numeric[1]),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT r.ref_id, r.kind, r.retired_at, r.meta, "
                "COALESCE(r.meta->'rehomed_cite_keys' ? %s, false) "
                "AS keyed "
                "FROM refs r WHERE "
                "r.kind = 'paper' AND ("
                "  (r.retired_at IS NOT NULL "
                "   AND (r.meta->'rehomed_cite_keys' ? %s "
                "        OR r.meta->'rehomed_cite_key_aliases' ? %s)) "
                "  OR (EXISTS (SELECT 1 FROM ref_identifiers i "
                "              WHERE i.ref_id = r.ref_id "
                "                AND i.id_kind = 'cite_key' "
                "                AND i.id_value = %s) "
                "      AND NOT EXISTS (SELECT 1 FROM refs l "
                "                      WHERE l.retired_at IS NOT NULL "
                "                        AND (l.meta->'rehomed_cite_keys' "
                "                             ? %s "
                "                             OR l.meta->"
                "'rehomed_cite_key_aliases' ? %s)))) "
                "ORDER BY keyed DESC, r.retired_at DESC, r.ref_id "
                "FOR UPDATE OF r",
                (address, address, address, address, address, address),
            ).fetchall()
        if len(rows) > 1 and bool(rows[1][4]) == bool(rows[0][4]):
            # Ambiguous only among same-rank claims: a rehomed_cite_keys
            # match outranks an alias-only one — the key's true owner is
            # the loser it was taken from, not a later fold the redirect
            # moved through — so a unique top rank wins outright.
            tied = [r for r in rows if bool(r[4]) == bool(rows[0][4])]
            ids = ", ".join(f"pa{r[0]}" for r in tied)
            raise BadInput(
                f"{address!r} resolves to {len(tied)} merged papers — "
                f"address one by id: {ids}",
                next=[f"precis garden restore pa{r[0]}" for r in tied],
            )
        row = rows[0] if rows else None
        if row is None and not numeric:
            # Pre-marker merges (folded before the rehomed_cite_keys
            # record existed) leave no claim, so the query above finds
            # nothing — and a live-alias hit below would read "already
            # live" while the loser stays retired. Fall back to the old
            # resolution: chase the cite_key_alias to its holder, then
            # the holder's supersedes edge back to the loser. A survivor
            # that absorbed several losers can't be pinned by key alone
            # — refuse and name each candidate's explicit id. One marker
            # still vetoes the chase even here: a value recorded as a
            # loser's adopted_displaced_key is provably the SURVIVOR's
            # own pre-merge key, never any loser's — the PK puts that
            # alias on the survivor the marker names.
            rows = conn.execute(
                "SELECT r.ref_id, r.kind, r.retired_at, r.meta "
                "FROM refs r WHERE r.kind = 'paper' "
                "AND EXISTS (SELECT 1 FROM ref_identifiers i "
                "            JOIN links l ON l.src_ref_id = i.ref_id "
                "              AND l.relation = 'supersedes' "
                "            WHERE l.dst_ref_id = r.ref_id "
                "              AND i.id_kind = 'cite_key_alias' "
                "              AND i.id_value = %s) "
                "AND NOT EXISTS (SELECT 1 FROM refs l "
                "               WHERE l.retired_at IS NOT NULL "
                "                 AND l.meta->>'adopted_displaced_key' "
                "                     = %s) "
                "FOR UPDATE OF r",
                (address, address),
            ).fetchall()
            if len(rows) > 1:
                ids = ", ".join(f"pa{r[0]}" for r in rows)
                raise BadInput(
                    f"{address!r} resolves to {len(rows)} merged papers — "
                    f"address one by id: {ids}",
                    next=[f"precis garden restore pa{r[0]}" for r in rows],
                )
            row = rows[0] if rows else None
        if row is None:
            # No retired ref claims the key — but it may still resolve to a
            # LIVE ref through a cite_key_alias (the survivor's own displaced
            # key, or an adopted key). Say that plainly instead of NotFound.
            live = store.get_ref(kind="paper", id=address)
            if live is not None:
                print(f"no change: pa{live.id} is already live.")
                return
            raise NotFound(f"no paper ref for {address!r}")
        ref_id, kind, retired_at, meta = row[0], row[1], row[2], row[3]
        if kind != "paper":
            raise BadInput(f"ref {ref_id} is {kind}, not paper")
        handle = f"pa{ref_id}"
        # Validate even on dry runs; the store repeats this guard for callers
        # that enter through other operator paths.
        if "garden_merge" in meta:
            record = meta["garden_merge"]
            merge_id = (
                record.get("merge_id", "<merge-id>")
                if isinstance(record, dict)
                else "<merge-id>"
            )
            raise BadInput(
                f"{handle} has a garden merge reversal record",
                next=f"precis garden undo {merge_id}",
            )
        if retired_at is None:
            print(f"no change: {handle} is already live.")
            return
        if meta.get("superseded_by") is None:
            raise BadInput(
                f"{handle} is retired but not superseded",
                next=f"{render_verb('edit', 'paper', id=str(handle), args={'retire': False, 'reason': '<why>'})}",
            )
        notes: list[str] = []
        if args.dry_run:
            # Run the real restore inside a savepoint that always rolls
            # back — a dry run surfaces the same refusals (and notes)
            # the real run would raise instead of promising a restore
            # that then refuses.
            with conn.transaction(force_rollback=True):
                store.restore_superseded_ref(ref_id, conn=conn, notes=notes)
            print(f"DRY RUN (no write) — would restore {handle}: {scope}")
            for note in notes:
                print(f"  note: {note}")
            return
        store.restore_superseded_ref(ref_id, conn=conn, notes=notes)
        store.append_event(
            ref_id,
            source="garden.restore",
            event="restored_superseded",
            payload={
                "superseded_by": meta["superseded_by"],
                "reason": args.reason,
                "actor": _actor(args),
            },
            conn=conn,
        )
    print(f"restored {handle}: {scope}")
    for note in notes:
        print(f"  note: {note}")


def _review(args: argparse.Namespace, store: Store) -> None:
    from precis.graph.garden.reviewer import review_sample

    rep = review_sample(
        store,
        per_day=args.per_day,
        min_age_days=args.min_age_days,
        fable_per_day=args.fable_per_day,
    )
    paused = " — paused (model window)" if rep.paused else ""
    print(
        f"reviewed {rep.sampled} proposal(s): {rep.approvals} approve, "
        f"{rep.rejections} reject, {rep.errors} error(s); "
        f"fable re-reviewed {rep.fable_sampled} "
        f"({rep.fable_errors} error(s)){paused}"
    )


def _stats(args: argparse.Namespace, store: Store) -> None:
    from precis.graph.garden import grounding as grounding_mod
    from precis.graph.garden.consumer import reject_reasons
    from precis.graph.garden.reviewer import agreement_stats
    from precis.graph.garden.smells import MEMORY_DETECTORS, pending_detector_counts

    pending = pending_detector_counts(store)
    stats = agreement_stats(store)
    reasons = reject_reasons(store)
    detectors = sorted(set(MEMORY_DETECTORS) | set(stats) | set(pending) | set(reasons))
    for det in detectors:
        s = stats.get(det, {})
        rate = f"{s['rate']:.0%}" if s.get("sampled") else "—"
        frate = f"{s['fable_rate']:.0%}" if s.get("fable_sampled") else "—"
        print(
            f"{det}: pending={pending.get(det, 0)} "
            f"sampled={s.get('sampled', 0)} approval={rate} "
            f"fable={s.get('fable_sampled', 0)} opus-fable={frate}"
            + (
                " rejects="
                + ",".join(f"{k}:{v}" for k, v in sorted(reasons[det].items()))
                if det in reasons
                else ""
            )
        )
    print(grounding_mod.grounding_stats_report(store))


def run(args: argparse.Namespace) -> None:
    store = Store.connect(resolve_dsn(args.dsn))
    bind_process_store(store)
    try:
        {
            "proposals": _proposals,
            "apply": _apply,
            "accept": _accept,
            "reject": _reject,
            "undo": _undo,
            "restore": _restore,
            "review": _review,
            "stats": _stats,
        }[args.garden_cmd](args, store)
    except (BadInput, NotFound) as exc:
        print(f"garden: {exc}", file=sys.stderr)
        sys.exit(2)


__all__ = ["add_parser", "run"]
