"""Read historical evidence and validate claim links on stored references."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput
from precis.store._links_ops import claim_link_door
from precis.store.types import ActorSlug
from precis.taproot.canon import (
    TAPROOT_CLAIM,
    TAPROOT_NAMESPACE,
)
from precis.taproot.claim_type import (
    claim_type_of,
    policy_for,
)
from precis.utils.coerce import num_finite
from precis.utils.relations import validate_relation

if TYPE_CHECKING:
    from precis.store.store import Store
log = logging.getLogger(__name__)
CLAIM_LINK_RELATIONS: frozenset[str] = frozenset(
    {"refines", "conjunct-of", "disputes", "explains"}
)
EXPLAINS_RELATION = "explains"
EVIDENCE_SRC_KINDS: frozenset[str] = frozenset(
    {"paper", "patent", "edgar", "datasheet"}
)
PATHWAY_EVIDENCE_KINDS: frozenset[str] = frozenset({"pathway"})


def _is_claim_hub(ref_id: int, *, conn: Any) -> bool:
    """True iff ``ref_id`` is a live ``finding`` carrying ``TAPROOT:claim``."""
    row = conn.execute(
        """
        SELECT 1
        FROM refs r
        JOIN ref_tags rt ON rt.ref_id = r.ref_id
        JOIN tags t ON t.tag_id = rt.tag_id
                   AND t.namespace = %(ns)s AND t.value = %(val)s
        WHERE r.ref_id = %(rid)s AND r.kind = 'finding' AND r.retired_at IS NULL
        LIMIT 1
        """,
        {"ns": TAPROOT_NAMESPACE, "val": TAPROOT_CLAIM, "rid": ref_id},
    ).fetchone()
    return row is not None


def _hub_claim_type(ref_id: int, *, conn: Any) -> str | None:
    """The hub's persisted ``refs.meta.claim_type`` (``None`` if unsorted)."""
    row = conn.execute("SELECT meta FROM refs WHERE ref_id = %s", (ref_id,)).fetchone()
    return claim_type_of(row[0] if row is not None else None)


CLAIMED_BARRIER_META_KEY = "claimed_barrier"
CLAIMED_BARRIER_STD_META_KEY = "claimed_barrier_std"


def _pathway_graph_barriers(meta: dict[str, Any]) -> list[tuple[float, float]]:
    """``(barrier, barrier_std)`` per reaction step of a pathway's stored
    graph — ``meta['graph']['links']``, the shape
    :func:`precis_pathway.persist.pathway_meta` writes (``graph_json``
    verbatim). ``kind='supply'`` stoichiometry bridges carry no activation
    barrier and are skipped (same filter as
    :func:`precis.utils.reaction_graph._reaction_edges`), as is any link
    whose barrier didn't survive as a finite number."""
    graph = meta.get("graph")
    links = graph.get("links") if isinstance(graph, dict) else None
    out: list[tuple[float, float]] = []
    for e in links or []:
        if not isinstance(e, dict) or e.get("kind") == "supply":
            continue
        b = num_finite(e.get("barrier"))
        if b is None:
            continue
        out.append((b, num_finite(e.get("barrier_std")) or 0.0))
    return out


def pathway_barrier_mismatch(
    *, claimed: float, claimed_std: float | None, pathway_meta: dict[str, Any]
) -> str | None:
    """Why a claim's stated barrier disagrees with the pathway's own
    results, or ``None`` when it matches — the read/write-shared half of
    the magnitude re-check.

    The stated barrier must land within tolerance of SOME reaction-step
    barrier in the pathway's graph (:func:`_pathway_graph_barriers`): the
    stated uncertainty when the claim gives one, ``2 * barrier_std`` of
    that step when it doesn't. The note names the claimed number and the
    nearest computed one (so a refusal reads as evidence, not a bare
    no). A pathway with no computable barrier at all mismatches outright —
    a claim that states a number the pathway never produced has nothing
    to stand on.
    """
    barriers = _pathway_graph_barriers(pathway_meta)
    if not barriers:
        return (
            "the pathway reports no reaction-step barrier in "
            "results.graph.links to check against"
        )
    for b, std in barriers:
        tol = claimed_std if claimed_std is not None else 2 * std
        if abs(claimed - b) <= tol:
            return None
    nearest_b, nearest_std = min(barriers, key=lambda bs: abs(claimed - bs[0]))
    tol = claimed_std if claimed_std is not None else 2 * nearest_std
    return (
        f"claimed barrier {claimed:g} eV vs the pathway's computed "
        f"{nearest_b:g}±{nearest_std:g} eV (nearest of {len(barriers)} "
        f"step(s), tolerance {tol:g} eV)"
    )


def link_claims(
    store: Store,
    *,
    from_hub_ref_id: int,
    to_hub_ref_id: int,
    relation: str = "refines",
    set_by: ActorSlug = "agent",
    meta: dict[str, Any] | None = None,
    conn: Any = None,
) -> bool:
    """Write one hub ``--relation--> hub`` advisory claim-link. Returns
    ``True`` if a new edge was written, ``False`` if it already existed.

    ``relation`` must be one of :data:`CLAIM_LINK_RELATIONS` (``refines``,
    ``conjunct-of``, ``disputes``, ``explains``) and a registered relation
    (:func:`validate_relation`). ``explains`` points explaining hub ->
    explained hub (``from`` = the mechanism, ``to`` = the effect) and may not
    close a cycle of ``explains`` edges (:class:`BadInput`).
    **Both** endpoints must be live ``TAPROOT:claim`` findings, and differ
    (a hub can't link to itself).

    The single write door for claim->claim links, sibling of
    :func:`attach_evidence` for paper->hub edges. Unlike evidence, a
    claim-link carries **no evidence flow** — hubs keep their own
    paper->hub edges. The fisheye Claims ring (:mod:`precis.utils.refeye`)
    surfaces only ``refines`` today; ``conjunct-of`` isn't rendered there
    yet (``docs/backlog/fisheye-conjunct-of-surfacing.md``). Idempotent: an
    identical ``(from, to, relation)`` edge is a no-op returning ``False``.
    """
    if relation not in CLAIM_LINK_RELATIONS:
        raise BadInput(
            f"invalid claim-link relation: {relation!r}",
            options=sorted(CLAIM_LINK_RELATIONS),
            next=f"relation must be one of {sorted(CLAIM_LINK_RELATIONS)}",
        )
    if from_hub_ref_id == to_hub_ref_id:
        raise BadInput(
            f"a claim hub cannot {relation} itself (ref_id={from_hub_ref_id})",
            next="from and to must be two distinct claim hubs",
        )
    # FK/vocab pre-flight (raises BadInput on an unregistered slug).
    validated = validate_relation(relation, store=store)

    def _do(c: Any) -> bool:
        for ref_id, label in ((from_hub_ref_id, "from"), (to_hub_ref_id, "to")):
            if not _is_claim_hub(ref_id, conn=c):
                raise BadInput(
                    f"{label}_hub_ref_id={ref_id} is not a TAPROOT:claim finding",
                    next=(
                        "claim-links join two claim hubs — mint the sharper "
                        "claim as its own hub (precis taproot mint) first"
                    ),
                )
        if validated == "disputes":
            src_type = _hub_claim_type(from_hub_ref_id, conn=c)
            if not policy_for(src_type).disputes_counterparty:
                raise BadInput(
                    f"a {src_type} hub (fi{from_hub_ref_id}) cannot dispute "
                    "another claim — it states the common case, which never "
                    "contradicts a specific result",
                    next=(
                        "link the specific claim to it with relation='refines' "
                        "instead; reclassify on /claim/<head> if the type is wrong"
                    ),
                )
        existing = c.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = %s",
            (from_hub_ref_id, to_hub_ref_id, validated),
        ).fetchone()
        if existing is not None:
            return False
        # Walked on the caller's connection so explains edges written earlier
        # in the same open transaction are seen. Concurrent writers in other
        # transactions can still race a cycle in — acceptable for an advisory
        # edge.
        if validated == EXPLAINS_RELATION and to_hub_ref_id in store.ancestors(
            EXPLAINS_RELATION, from_hub_ref_id, conn=c
        ):
            raise BadInput(
                f"fi{from_hub_ref_id} --explains--> fi{to_hub_ref_id} would "
                "close an explains cycle (the target already explains the "
                "source, directly or through a chain)",
                next="explains is directed mechanism -> effect; check the "
                "direction of the pair",
            )
        # ``claim_link_door``: under a machine-writer context the
        # machine-edge gate in ``add_link`` would route this ``explains``
        # write straight back here — the marker tells it this door already
        # ran the hub/cycle checks. ``meta`` carries the machine writer's
        # annotation (model/prompt_version/run_id/why) the gate requires.
        with claim_link_door():
            store.add_link(
                src_ref_id=from_hub_ref_id,
                dst_ref_id=to_hub_ref_id,
                relation=validated,
                set_by=set_by,
                meta=meta,
                conn=c,
            )
        log.info(
            "taproot: linked hub %s --%s--> hub %s",
            from_hub_ref_id,
            validated,
            to_hub_ref_id,
        )
        return True

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)
