"""Shared link/tag CRUD helpers for handlers that aren't text-mutable.

The MCP critic flagged that read-only kinds — ``paper``, the
Perplexity ``research``/``think``/``websearch`` caches, ``conv``,
``oracle`` — couldn't accept ``link=`` / ``tags=`` ops at all.
Their ``supports_put=False`` (or import-only) made cross-linking
between, say, a memory and the paper that backs it a one-way
street: the memory could `link='paper:slug'` to the paper but
not the other way round.

The fix is to enable link/tag CRUD on read-only kinds **without**
opening up text mutation. This module factors out the validation
and store-call wiring that was inlined in
``_numeric_ref.NumericRefHandler.put`` so paper + cache handlers
can call the same logic without depending on
``NumericRefHandler``'s create/delete/text-update machinery.

The functions are deliberately free-standing rather than methods
on a mixin so the call sites stay obvious — each handler owns
its own ``put`` shape and just delegates the link/tag bits to
these helpers.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.store import Store, Tag
from precis.store._links_ops import canonical_relation
from precis.store.types import EdgeProposal, Relation, RelationConstraint
from precis.utils.link_target import (
    LinkTarget,
    canonical_python_target,
    check_python_alias,
    mint_lazy_link_target,
    parse_link_target,
)
from precis.utils.relations import (  # noqa: F401  (re-export)
    _DEFAULT_RELATION,
    _VALID_RELATIONS,
    validate_relation,
)

log = logging.getLogger(__name__)


def require_tag_ops(kind: str, add: list[str] | None, remove: list[str] | None) -> None:
    """Reject a ``tag()`` call that supplies neither ``add=`` nor ``remove=``.

    Shared by every handler's ``tag()`` so the guard (and its agent-
    facing wording) lives in one place.
    """
    if not add and not remove:
        raise BadInput(
            f"{render_verb('tag', kind, id='<id>')} requires add= or remove=",
            next=f"{render_verb('tag', kind, id='<id>', add=['topic-...'])}",
        )


def require_link_target(kind: str, target: str | None) -> str:
    """Reject a ``link()`` call with no ``target=``; return the target.

    Shared across handlers. Returns the (now non-``None``) target so
    callers re-narrow the type by assigning the result.
    """
    if target is None:
        raise BadInput(
            f"{render_verb('link', kind, id='<id>')} requires target=",
            next=f"{render_verb('link', kind, id='<id>', target='pa5')}",
        )
    return target


def validate_link_mode(mode: str) -> str:
    """Validate a ``link()`` ``mode=`` is ``add`` or ``remove``; return it.

    Shared across handlers so the (identical) check and message don't
    drift between kinds.
    """
    if mode not in ("add", "remove"):
        raise BadInput(
            f"link mode must be 'add' or 'remove', got {mode!r}",
            options=["add", "remove"],
        )
    return mode


def merge_link_reason(
    meta: dict[str, Any] | None,
    reason: Any,
    *,
    mode: str,
) -> dict[str, Any] | None:
    """Fold ``link()``'s ``reason=`` kwarg into ``meta['reason']``.

    ``reason=`` is the kwarg spelling of ``meta={'reason': …}`` — the
    form the ``_check_reason_contribution`` refusal's ``next=``
    suggests (``reason='.'``, the reviewed-obvious marker, gr626896).
    It rides the same door as ``meta=``: add-only, and the two
    spellings must agree when both are given — an edge carries one
    reason, so two different values can't collapse silently.
    """
    if reason is None:
        return meta
    if mode == "remove":
        raise BadInput(
            "reason= only applies when adding a link",
            next="drop reason=, or use mode='add'",
        )
    if not isinstance(reason, str) or not reason.strip():
        raise BadInput(
            f"reason= must be a non-empty string, got {reason!r}",
            next="reason='.' marks the edge reviewed-obvious; a sentence "
            "records what the edge adds",
        )
    if meta is not None and "reason" in meta:
        if meta["reason"] == reason:
            return meta
        raise BadInput(
            "reason= and meta['reason'] disagree — the edge carries one reason",
            next="pass one spelling: reason='…' or meta={'reason': '…'}",
        )
    return {**(meta or {}), "reason": reason}


#: Display cap on a link row's ``meta.reason`` — one whitespace-collapsed
#: line, cut like the teaser columns around it (gr626896: the reason,
#: including the reviewed-obvious ``'.'``, must display where the edge does).
LINK_REASON_DISPLAY_CAP = 80


def link_reason_suffix(reason: Any) -> str:
    """``" — <reason>"`` for a link row whose edge meta carries a
    ``reason`` value; ``""`` when absent, non-str or blank. Shared by
    every link-row surface (``_links_render``'s ``Links:`` table,
    ``NumericRefHandler``'s ``view='links'``, the eye's ring rows) so
    the reason renders identically everywhere — the reviewed-obvious
    marker ``'.'`` prints as a bare period. A ``considered`` edge's why
    is composed first by :func:`link_why`; pass its ``.text`` here, or
    call :func:`link_why_suffix` on the whole meta."""
    if not isinstance(reason, str):
        return ""
    text = " ".join(reason.split())
    if not text:
        return ""
    if len(text) > LINK_REASON_DISPLAY_CAP:
        text = text[: LINK_REASON_DISPLAY_CAP - 1].rstrip() + "…"
    return f" — {text}"


#: How a ``considered`` edge's ``meta.verdict`` reads in a link row
#: (``precis.store._consideration_ops.CONSIDER_VERDICTS``).
CONSIDERED_VERDICT_LABELS: dict[str, str] = {
    "not-useful": "not useful",
    "uncertain": "uncertain",
    "useful": "useful",
}


@dataclass(frozen=True, slots=True)
class LinkWhy:
    """An edge's displayed why. ``text`` is what the row appends after
    `` — ``; ``verdict`` is set only for a ``considered`` edge (the raw
    ``meta.verdict`` slug), so a ring can count verdicts per group
    without re-reading the edge meta."""

    text: str
    verdict: str | None = None


def link_why(meta: Any) -> LinkWhy | None:
    """The why a link row shows for an edge's ``meta``, or ``None`` when
    it carries none.

    A plain edge shows ``meta.reason`` (gr626896). A ``considered`` edge
    (gr662069, spec me626852) carries a verdict block instead of a bare
    reason, and its row must show the verdict *as such* — an abstract-only
    rejection reads differently from a full-text one — so the why is
    composed: ``not useful (abstract, 2026-11-14): lithium-only; the
    question is sodium``. ``depth='none'`` prints as ``no text`` (it is
    acquisition state, never a rejection). The date is the UTC day of
    ``meta.checked_at``; the composition is the one string every link
    surface (links table, ``view='links'``, the eye's rings) appends.
    """
    m = meta if isinstance(meta, dict) else {}
    verdict = m.get("verdict")
    reason = m.get("reason")
    if not isinstance(verdict, str) or not verdict.strip():
        return LinkWhy(reason) if isinstance(reason, str) and reason.strip() else None
    verdict = verdict.strip()
    label = CONSIDERED_VERDICT_LABELS.get(verdict, verdict)
    depth = m.get("depth")
    qualifiers: list[str] = []
    if isinstance(depth, str) and depth.strip():
        qualifiers.append("no text" if depth.strip() == "none" else depth.strip())
    checked = m.get("checked_at")
    if isinstance(checked, str) and len(checked) >= 10:
        qualifiers.append(checked[:10])
    head = f"{label} ({', '.join(qualifiers)})" if qualifiers else label
    because = " ".join(reason.split()) if isinstance(reason, str) else ""
    return LinkWhy(f"{head}: {because}" if because else head, verdict=verdict)


def link_why_suffix(meta: Any) -> str:
    """:func:`link_reason_suffix` over :func:`link_why` — the one call a
    link-row renderer makes on an edge's ``meta``."""
    why = link_why(meta)
    return link_reason_suffix(why.text) if why is not None else ""


def _endpoint_kinds(
    store: Store,
    a_ref_id: int | None,
    b_ref_id: int | None,
    *,
    new_kind: str | None = None,
) -> dict[int | None, str]:
    """``refs.kind`` for two ref ids, in one round trip. A ``None`` id is
    the node a create-time put has not inserted yet: it reads as
    ``new_kind`` under the ``None`` key."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, kind FROM refs WHERE ref_id = ANY(%s)",
            ([i for i in (a_ref_id, b_ref_id) if i is not None],),
        ).fetchall()
    kinds: dict[int | None, str] = {int(r[0]): str(r[1]) for r in rows}
    if new_kind is not None and None in (a_ref_id, b_ref_id):
        kinds[None] = new_kind
    return kinds


def _both_live_claim_hubs(store: Store, a_ref_id: int, b_ref_id: int) -> bool:
    """True iff both refs are live ``TAPROOT:claim`` findings.

    Local import: :mod:`precis.taproot.hub` imports
    :func:`validate_relation` from this module at module scope, so a
    top-level import here would be circular.
    """
    from precis.taproot.hub import _is_claim_hub

    with store.pool.connection() as conn:
        return _is_claim_hub(a_ref_id, conn=conn) and _is_claim_hub(b_ref_id, conn=conn)


_TAXON_HIERARCHY_RELATIONS: frozenset[str] = frozenset({"specialises", "generalises"})


def _contract_required_key_next(
    key: str,
    *,
    child_id: int | None,
    child_handle: str,
    target_raw: str | None = None,
) -> str:
    """The ``next=`` recovery call for a start-node contract refusal.

    ``child_id=None`` is a ``put`` still minting the child: the fix is
    the same put with the key in its ``meta=`` kwarg — naming the call
    matters (gr635830: the caller re-worded ``text`` five times because
    the old hint never said where ``meta`` goes; node keys are not read
    from the text). A stored child takes ``edit`` when the key is
    editable (``pointer``, the boundary keys); a mint-only key
    (``dimension_kind``, ``si_vector``, …) can't be patched — the fix is
    a fresh put that carries it, since ``edit`` refuses those keys.
    """
    if child_id is None:
        link = {"link": str(target_raw), "rel": "specialises"} if target_raw else {}
        return (
            "same put with the key in meta= (node keys aren't read from "
            "text): "
            f"{render_verb('put', 'taxon', text='<name> — <definition>', meta={key: '<value>'}, **link)}"
        )
    from precis.taxonomy.nodes import EDITABLE_KEYS

    if key in EDITABLE_KEYS | {"canonical_unit", "display_unit"}:
        return (
            f"{render_verb('edit', 'taxon', id=str(child_handle), meta={key: '<value>'})}, "
            "then re-link"
        )
    return (
        f"{key!r} is set at mint and not editable — {child_handle} can't "
        f"gain it: put a fresh taxon with meta={{{key!r}: '<value>'}} "
        "under the parent instead"
    )


def _taxon_endpoint(
    store: Store, ref_id: int | None, kind: str | None, meta: dict[str, Any] | None
) -> tuple[str, str, str, dict[str, Any]]:
    """``(handle, name, kind, meta)`` of one hierarchy endpoint. A stored
    ref is read from ``refs``; ``ref_id=None`` is the not-yet-inserted node of
    a create-time ``put(link=)``, described by its would-be ``kind``/``meta``."""
    from precis.utils import handle_registry

    if ref_id is None:
        m = dict(meta or {})
        return "(new node)", str(m.get("name") or "?"), str(kind), m
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT kind, title, meta FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    if row is None:
        raise NotFound(f"ref id={ref_id} not found")
    k, title, m = str(row[0]), str(row[1] or ""), dict(row[2] or {})
    handle = handle_registry.try_format(k, ref_id) or f"{k}:{ref_id}"
    return handle, str(m.get("name") or title or "?"), k, m


def guard_taxon_hierarchy(
    store: Store,
    src_ref_id: int | None,
    target: LinkTarget,
    relation: str,
    *,
    src_kind: str | None = None,
    src_meta: dict[str, Any] | None = None,
) -> None:
    """Enforce the taxon hierarchy rules on an add-mode ``specialises`` /
    ``generalises`` link (me693578 AC 3-4). Shared by
    every add-mode link door, beside
    :func:`guard_and_route_contradicts_disputes`.

    Fires only when ``relation`` is ``specialises``/``generalises`` AND at
    least one endpoint is a ``taxon``; two non-taxon refs keep using the pair
    exactly as before. Raises :class:`BadInput` unless:

    * both endpoints are ``taxon`` (the message names the offender's handle
      and kind), and the target is ref-level (no ``dst_pos``);
    * the edge is not a self-link and closes no cycle;
    * every start node reachable from the PARENT (the parent itself when it
      is one) has its ``meta.contract.required_keys`` present and non-null in
      the CHILD's meta.

    ``specialises`` is src=child -> dst=parent; ``generalises`` is the
    inverse, src=parent -> dst=child. ``src_ref_id=None`` is a create-time
    link whose source node does not exist yet: pass its would-be
    ``src_kind``/``src_meta`` and the check runs before any insert, so a
    refused put writes nothing.
    """
    if relation not in _TAXON_HIERARCHY_RELATIONS:
        return
    s_handle, s_name, s_kind, s_meta = _taxon_endpoint(
        store, src_ref_id, src_kind, src_meta
    )
    d_meta: dict[str, Any]
    if target.pending:
        # A dry run's not-yet-minted anchor: no row to read, and a lazy
        # anchor is never a taxon, so only the both-ends rule can bite.
        d_handle, d_name, d_kind, d_meta = target.raw, "?", target.kind, {}
    else:
        d_handle, d_name, d_kind, d_meta = _taxon_endpoint(
            store, target.ref_id, None, None
        )
    if s_kind != "taxon" and d_kind != "taxon":
        return
    for handle, name, kind in ((s_handle, s_name, s_kind), (d_handle, d_name, d_kind)):
        if kind != "taxon":
            raise BadInput(
                f"{relation!r} on a taxon needs a taxon at both ends: "
                f"{handle} {name!r} is kind={kind!r}",
                next=(
                    "link taxon to taxon; to attach a non-taxon ref to a "
                    "taxon use rel='instance-of'"
                ),
            )
    if target.pos is not None:
        raise BadInput(
            f"a taxon hierarchy edge links whole nodes, not a chunk "
            f"(target {target.raw!r})",
            next="drop the ~position from target=",
        )
    child_id: int | None
    parent_id: int | None
    if relation == "specialises":
        child_id, parent_id = src_ref_id, target.ref_id
        child, parent = (s_handle, s_name, s_meta), (d_handle, d_name, d_meta)
    else:
        child_id, parent_id = target.ref_id, src_ref_id
        child, parent = (d_handle, d_name, d_meta), (s_handle, s_name, s_meta)
    if parent_id is None:
        # create-time ``generalises``: the new node would be the parent of an
        # existing child; it has no ancestors, so no cycle, and the only
        # start node it reaches is itself — its own contract binds the child.
        p_meta = parent[2]
        if p_meta.get("start"):
            for key in (p_meta.get("contract") or {}).get("required_keys") or []:
                if child[2].get(key) is None:
                    raise BadInput(
                        f"{child[0]} {child[1]!r} needs {key!r}: the new start "
                        f"node {parent[1]!r} requires it of everything beneath it",
                        next=[
                            _contract_required_key_next(
                                key, child_id=child_id, child_handle=child[0]
                            ),
                            "or drop 'contract' from the new start node's meta=",
                        ],
                    )
        return
    if child_id is not None and store.taxon_would_cycle(child_id, parent_id):
        raise BadInput(
            f"that link would make a cycle: {child[0]} {child[1]!r} specialises "
            f"{parent[0]} {parent[1]!r}, but {parent[0]} is already "
            f"{child[0]} itself or below it",
            next="a taxon hierarchy is acyclic; pick a parent that is not a descendant",
        )
    child_meta = child[2]
    for start_id in store.taxon_start_nodes_reached(parent_id):
        s_h, s_n, _k, start_meta = _taxon_endpoint(store, start_id, None, None)
        required = (start_meta.get("contract") or {}).get("required_keys") or []
        for key in required:
            if child_meta.get(key) is None:
                raise BadInput(
                    f"{child[0]} {child[1]!r} needs {key!r}: start node "
                    f"{s_h} {s_n!r} requires it of everything beneath it",
                    next=_contract_required_key_next(
                        key,
                        child_id=child_id,
                        child_handle=child[0],
                        target_raw=target.raw,
                    ),
                )


def _ref_label(ref_id: int | None, kind: str) -> str:
    """``kind:id`` handle for an error message (the registry's short handle
    when the kind has one); ``the new <kind>`` for a node not inserted yet."""
    from precis.utils import handle_registry

    if ref_id is None:
        return f"the new {kind}"
    return handle_registry.try_format(kind, ref_id) or f"{kind}:{ref_id}"


def _constrained_edge(
    store: Store, rel: str, src_ref_id: int | None, dst_ref_id: int | None
) -> tuple[RelationConstraint, int | None, int | None] | None:
    """The constraint row an ``rel`` edge is checked against, with the edge's
    ends as that row reads them, or ``None`` when the relation is
    unconstrained. An inverse slug of a constrained relation resolves to
    the constrained row with the ends swapped."""
    constraints = store.relation_constraints()
    rc = constraints.get(rel)
    if rc is not None and rc.constrained:
        return rc, src_ref_id, dst_ref_id
    inv = constraints.get(rc.inverse_slug) if rc and rc.inverse_slug else None
    if inv is None or not inv.constrained:
        return None
    return inv, dst_ref_id, src_ref_id


def _check_functional(
    store: Store,
    rc: RelationConstraint,
    s_id: int | None,
    d_id: int | None,
    *,
    deferred_kind: str | None = None,
    conn: Any = None,
) -> None:
    """The ``functional`` rule of :func:`check_relation_constraints`: the
    owner end ``d_id`` may hold at most one live source. ``deferred_kind``
    lets a holder of that kind through (``src_may_exist``)."""
    if not rc.functional or d_id is None:
        return
    held = store.functional_conflict(rc.slug, d_id, exclude_src_ref_id=s_id, conn=conn)
    if held is None:
        return
    kinds = _endpoint_kinds(store, held, d_id)
    if deferred_kind is not None and kinds.get(held) == deferred_kind:
        return
    raise BadInput(
        f"{rc.slug!r} is functional: {_ref_label(d_id, kinds.get(d_id, '?'))} "
        f"already has {_ref_label(held, kinds.get(held, '?'))}",
        next=(
            "unlink the existing one first ("
            f"{render_verb('link', '<kind>', id='<id>', target='<target>', rel=rc.slug, mode='remove')}"
            "), or work on the existing one"
        ),
    )


def check_functional_slot(
    store: Store,
    rel: str,
    src_ref_id: int,
    target: LinkTarget,
    *,
    conn: Any = None,
) -> None:
    """The ``functional`` rule alone, for a create door that checked its
    link with ``src_may_exist`` and now knows the ref its put resolved to:
    refuses unless the slot is free or ``src_ref_id`` itself holds it — the
    link verb's idempotent re-add (gr753894). ``conn`` reads on the
    caller's open transaction."""
    edge = _constrained_edge(store, rel, src_ref_id, target.ref_id)
    if edge is None:
        return
    rc, s_id, d_id = edge
    if s_id != d_id:
        _check_functional(store, rc, s_id, d_id, conn=conn)


def check_relation_constraints(
    store: Store,
    rel: str,
    src_ref_id: int | None,
    target: LinkTarget,
    *,
    src_kind: str | None = None,
    src_may_exist: bool = False,
) -> None:
    """Refuse an add-mode link that breaks the relation's constraint row
    (migration 0180: ``domain_kinds`` / ``range_kinds`` / ``functional`` /
    ``acyclic``). The one validator at both generic link doors
    (:func:`apply_link_ops`, ``NumericRefHandler.link``) and at every
    create door, all through :func:`guard_add_link`, mirroring how
    ``Tag.parse_strict`` is the one choke point for tags. A relation with no
    constraint row is a no-op.

    A write that uses the inverse slug of a constrained relation
    (``has-draft`` for ``draft-of``) is checked as the constrained edge
    with its ends swapped, so the inverse is not a bypass.

    * domain / range: ``refs.kind`` of the source / target must be in the
      set; the error names the relation, the offending end and the allowed
      kinds, then the relation's description (the rule's rationale).
    * ``functional``: the target (the owner end, e.g. the project of a
      ``draft-of``) may hold at most one live source; a second raises
      naming the existing one. ``mode='remove'`` the old edge first.
    * ``acyclic``: refused when the target already reaches the source
      along the relation (:meth:`Store.ancestors`, either stored direction,
      depth-capped).

    ``transitive`` is stored for readers; it checks nothing here.

    ``src_ref_id=None`` is a create-time link whose source node does not
    exist yet (gr753894): pass its would-be ``src_kind`` — the row is
    uncommitted at put time, so the kind cannot be read back — and the
    check runs before any insert. A new node cannot own a taken slot or
    close a cycle, but an existing target may already hold the
    ``functional`` slot.

    ``src_may_exist`` is for a create door whose put can resolve onto an
    existing ref of ``src_kind`` (a finding-hub put that converges): a
    ``functional`` slot held by a live ref of that kind is not refused
    here, because the holder may be the very ref the put lands on and the
    link verb lets a ref re-add an edge it holds. Such a door calls
    :func:`check_functional_slot` once it knows its ref.

    A ``pending`` target (a dry run's not-yet-minted anchor) has no row:
    its ``kind`` is checked, and it holds no slot and closes no cycle.
    """
    edge = _constrained_edge(store, rel, src_ref_id, target.ref_id)
    if edge is None:
        return
    rc, s_id, d_id = edge
    if rc.domain_kinds is not None or rc.range_kinds is not None:
        kinds = _endpoint_kinds(store, s_id, d_id, new_kind=src_kind)
        if target.pending:
            kinds[target.ref_id] = target.kind
        for end, ref_id, allowed, column in (
            ("source", s_id, rc.domain_kinds, "domain_kinds"),
            ("target", d_id, rc.range_kinds, "range_kinds"),
        ):
            kind = kinds.get(ref_id) if ref_id is not None else src_kind
            if allowed is None or kind is None or kind in allowed:
                continue
            allowed_s = ", ".join(sorted(allowed))
            why = f" — {rc.description}" if rc.description else ""
            pending = target.pending and ref_id == target.ref_id
            label = target.raw if pending else _ref_label(ref_id, kind)
            raise BadInput(
                f"{rc.slug!r} {column} = {allowed_s}: {end} "
                f"{label} is kind {kind!r}{why}",
                next=(
                    f"link a {allowed_s} ref as the {end} of {rc.slug!r}, "
                    f'or pick another rel= (get {{"path": "skill/get", "id": "precis-relations"}}'
                    f" lists each relation's kinds)"
                ),
            )
    if s_id == d_id:
        return  # add_link refuses the self-loop with its own message
    if target.pending:
        return
    _check_functional(
        store,
        rc,
        s_id,
        d_id,
        deferred_kind=src_kind if src_may_exist and src_ref_id is None else None,
    )
    if s_id is None or d_id is None:
        return
    if rc.acyclic and d_id in store.ancestors(rc.slug, s_id):
        kinds = _endpoint_kinds(store, s_id, d_id)
        raise BadInput(
            f"{rc.slug!r} would form a cycle: "
            f"{_ref_label(d_id, kinds.get(d_id, '?'))} already reaches "
            f"{_ref_label(s_id, kinds.get(s_id, '?'))} along {rc.slug!r}",
            next=f"{rc.slug!r} is acyclic - pick a target that is not above the source",
        )


def guard_add_link(
    store: Store,
    src_ref_id: int | None,
    target: LinkTarget,
    relation: str,
    *,
    src_kind: str | None = None,
    src_meta: dict[str, Any] | None = None,
    src_may_exist: bool = False,
) -> None:
    """Every refusal an add-mode edge can earn before it is written: the
    taxon hierarchy rules (:func:`guard_taxon_hierarchy`), then the
    relation's constraint row (:func:`check_relation_constraints`).

    The one call for every door that writes an edge — the link verb
    (:func:`apply_link_ops`, ``NumericRefHandler.link``) and each create
    door's ``put(link=, rel=)`` — so a put cannot write an edge ``link()``
    refuses (gr753894). ``src_ref_id=None`` with ``src_kind``/``src_meta``
    is the create-time form: it runs before the insert, so a refused put
    writes nothing.
    """
    guard_taxon_hierarchy(
        store, src_ref_id, target, relation, src_kind=src_kind, src_meta=src_meta
    )
    check_relation_constraints(
        store,
        relation,
        src_ref_id,
        target,
        src_kind=src_kind,
        src_may_exist=src_may_exist,
    )


def resolve_add_link(
    store: Store,
    src_ref_id: int | None,
    link: str,
    relation: str,
    *,
    src_kind: str | None = None,
    src_meta: dict[str, Any] | None = None,
    src_may_exist: bool = False,
    hub: Any = None,
) -> LinkTarget:
    """Resolve an add-mode ``link=`` spec to the target its edge may be
    written to: mint a lazy target (:func:`mint_lazy_link_target`), parse
    it, then run :func:`guard_add_link`. Shared by :func:`apply_link_ops`
    and the create doors (``src_ref_id=None`` + ``src_kind``), which call
    it before their insert (gr753894).

    The mint comes first, as at the link verb, so a refusal after it leaves
    the lazy anchor (a chunkless ``skill``/``python``/``part`` row or an
    ingested file ref) behind. That row is the target's, not the put's: a
    refused put still writes no ref of its own kind and no edge."""
    link = canonical_python_target(link, hub=hub)
    mint_lazy_link_target(link, store=store, hub=hub)
    target = parse_link_target(link, store=store)
    guard_add_link(
        store,
        src_ref_id,
        target,
        relation,
        src_kind=src_kind,
        src_meta=src_meta,
        src_may_exist=src_may_exist,
    )
    return target


def guard_and_route_contradicts_disputes(
    store: Store,
    src_ref_id: int,
    target: LinkTarget,
    relation: Relation,
) -> int | None:
    """Enforce the ``disputes`` write-door policy for an add-mode link:
    delegate a live claim-pair ``disputes`` to
    :func:`precis.taproot.hub.link_claims`.

    Shared by every add-mode link door — the generic ``link()`` handlers
    (:func:`apply_link_ops`, ``NumericRefHandler.link``) and any future
    one — so the policy lives in exactly one place
    (docs/backlog/disputes-edge-nonblocking-disagreement.md D1-D4; a
    second copy of this guard is exactly how the gap this function
    closes was introduced).

    Returns ``None`` when the caller should proceed with its own plain
    ``store.add_link`` write. Returns the number of links added (0 or 1)
    when this helper already performed the write — the claim-pair
    ``disputes`` delegation.

    Only ``disputes`` gets extra routing here. The ``contradicts`` endpoint
    rule (claim-graph ``contradicts`` is adjudication-derived; only
    ``memory``<->``memory`` is fileable, D2) is the ``relations`` row's
    ``domain_kinds``/``range_kinds``, enforced by
    :func:`check_relation_constraints` at the same doors.

    * ``disputes`` — between two live ``TAPROOT:claim`` findings at
      ref-level, this delegates to :func:`precis.taproot.hub.link_claims`
      (the claim-pair door, D4) instead of a plain ``add_link``: it's
      idempotent and enforces both endpoints are live claim hubs. Any
      other endpoint shape (paper->hub, a chunk-position target, etc.)
      returns ``None`` so the caller falls through to its plain write —
      claim-hub links are ref-level only, and a non-claim-hub ``disputes``
      edge (e.g. a review note on a finding) is exactly what
      :func:`precis.taproot.hub.reattach_as_disputes` also writes plainly.
    """
    if (
        relation == "disputes"
        and target.pos is None
        and _both_live_claim_hubs(store, src_ref_id, target.ref_id)
    ):
        from precis.taproot.hub import link_claims

        added = link_claims(
            store,
            from_hub_ref_id=src_ref_id,
            to_hub_ref_id=target.ref_id,
            relation="disputes",
            set_by="agent",
        )
        return 1 if added else 0
    return None


def reaudit_route_edge(
    store: Store,
    hub: Any,
    src_ref_id: int,
    target: LinkTarget,
    relation: str | None,
) -> None:
    """Re-derive ``AUDIT:missing-route`` on the memory whose outgoing route
    edge this link write moved (gr688899, review td771291).

    A memory's route edge can be written through another kind's door —
    ``paper -cited-by-> memory`` stores ``memory -cites-> paper`` — where
    the memory's own ``link`` door never sees it and no body write
    follows. The audit reads only the memory's *outgoing* route set, so
    the re-derivation runs on the stored edge's source end: ``src`` for
    an active ``cites`` / ``derived-from`` and for a wildcard remove
    (:meth:`Store.remove_link` with no ``rel`` deletes ``src -> target``
    rows only — the target's own outgoing set cannot have moved),
    ``target`` for a passive spelling. Fails open: a stale flag is
    recoverable through ``edit(kind='memory', mode='audit')``, a failed
    link write is not.
    """
    from precis.content import stood_down

    if stood_down("memory", "route audit") or hub is None:
        return
    from precis.handlers.memory import _ROUTE_RELATIONS

    try:
        if relation is not None:
            flipped = canonical_relation(relation)
            stored_src = target.ref_id if flipped is not None else src_ref_id
            if (flipped or relation) not in _ROUTE_RELATIONS:
                return
        else:
            stored_src = src_ref_id
        if stored_src == target.ref_id:
            if target.pending or target.kind != "memory":
                return
            reaudit_id = target.ref_id
        else:
            if _endpoint_kinds(store, src_ref_id, None).get(src_ref_id) != "memory":
                return
            reaudit_id = src_ref_id
        memory = hub.sibling("memory")
        if memory is not None:
            memory.reaudit_route(reaudit_id)
    except Exception:
        log.warning("memory route re-audit failed open", exc_info=True)


def apply_link_ops(
    store: Store,
    src_ref_id: int,
    *,
    link: str | None,
    unlink: str | None,
    rel: str | None,
    src_pos: int | None = None,
    meta: dict[str, Any] | None = None,
    merge_meta: bool = False,
    hub: Any = None,
) -> tuple[int, int, list[EdgeProposal]]:
    """Apply ``link=`` / ``unlink=`` operations against ``src_ref_id``.

    Returns ``(n_added, n_removed, proposals)`` so the calling handler can
    render an honest ack. ``parse_link_target`` resolves the
    string spec to a ``(ref_id, pos)`` pair via the store; bad
    targets raise ``BadInput`` before we touch any rows. The write goes
    through :meth:`Store.add_link_or_propose`: a machine-context
    structural edge carrying its evidence contract files a garden
    proposal and lands in ``proposals`` (gr723211) instead of counting
    toward ``n_added``.

    Caller passes either ``link=`` (add) or ``unlink=`` (remove);
    the seven-verb ``link()`` method enforces that they're not both
    set at the call boundary. ``meta=``/``merge_meta=`` (add-only) ride
    straight through to :meth:`Store.add_link` — e.g. a structure
    design's paper-provenance rationale note (gr161577,
    ``links.meta['note']``, ``merge_meta=True`` so re-linking updates
    it). ``merge_meta`` defaults to ``False`` — every other caller of
    this function keeps today's no-op-on-conflict behaviour untouched.

    The relation constraint row (domain/range kinds, functional, acyclic)
    is enforced by :func:`check_relation_constraints`; the ``disputes``
    claim-pair delegation (docs/backlog/disputes-edge-nonblocking-
    disagreement.md D1-D4) lives in
    :func:`guard_and_route_contradicts_disputes`. Both are shared with
    every other add-mode link door.

    ``hub=`` rides to :func:`mint_lazy_link_target` so file-kind
    targets (``markdown:<slug>`` …) lazy-mint their ref on first link;
    callers on a handler should pass ``getattr(self, 'hub', None)``.
    """
    relation = validate_relation(rel, store=store)

    n_added = 0
    n_removed = 0
    proposals: list[EdgeProposal] = []

    if link is not None:
        target = resolve_add_link(store, src_ref_id, link, relation, hub=hub)
        routed = guard_and_route_contradicts_disputes(
            store, src_ref_id, target, relation
        )
        if routed is not None:
            n_added = routed
        else:
            written = store.add_link_or_propose(
                src_ref_id=src_ref_id,
                src_pos=src_pos,
                dst_ref_id=target.ref_id,
                dst_pos=target.pos,
                relation=relation,
                meta=meta,
                merge_meta=merge_meta,
            )
            if isinstance(written, EdgeProposal):
                proposals.append(written)
            else:
                n_added = 1
        if n_added:
            reaudit_route_edge(store, hub, src_ref_id, target, relation)
        # A link to a part queues its datasheet pull + facts read —
        # the same jobs ``get(kind='part')`` runs, idempotent (gr520243).
        if n_added and target.kind == "part" and hub is not None:
            from precis.vendor import datasheets

            datasheets.queue_pull_facts_for_part_ref(
                store, hub.sibling("job"), target.ref_id
            )

    if unlink is not None:
        unlink = canonical_python_target(unlink, hub=hub, store=store, remove=True)
        check_python_alias(unlink, hub=hub)
        target = parse_link_target(unlink, store=store, include_retired=True)
        # ``rel=`` on unlink is per-relation; absence means "any
        # link to this target at this position". Mirrors
        # ``NumericRefHandler._update``'s behaviour.
        n_removed = store.remove_link(
            src_ref_id=src_ref_id,
            src_pos=src_pos,
            dst_ref_id=target.ref_id,
            dst_pos=target.pos,
            relation=relation if rel is not None else None,
        )
        if n_removed:
            reaudit_route_edge(
                store, hub, src_ref_id, target, relation if rel is not None else None
            )

    return n_added, n_removed, proposals


def apply_tag_ops(
    store: Store,
    kind: str,
    ref_id: int,
    *,
    tags: list[str] | None,
    untags: list[str] | None,
    ttl_days: int | None = None,
    expires_at: datetime | None = None,
    conn: Any = None,
) -> tuple[int, int]:
    """Apply ``tags=`` / ``untags=`` against ``ref_id``.

    Returns ``(n_added, n_removed)``. Both lists go through
    :meth:`Tag.parse_strict` with the kind passed in so per-kind
    axis enforcement catches closed-axis tags on kinds that
    don't list the axis (e.g. ``STATUS:open`` on a paper).

    Closed-prefix add semantics: a new closed-prefix value
    *replaces* any existing value under the same prefix
    (``STATUS:done`` displaces ``STATUS:open``). This matches
    the workflow expectation that there's only one STATUS at a
    time.

    Validation runs *first* across both lists. The MCP critic
    flagged that the previous loop interleaved parse + write,
    so a bad tag mid-list left the earlier writes committed and
    the later writes skipped — partial state the agent had no way
    to detect. Now any ``BadInput`` is raised before any DB
    write happens; the writes themselves run inside a single
    transaction so a downstream constraint violation rolls back
    every part of the call. (Critic MAJOR #1, read-only-kinds side.)

    ``ttl_days`` / ``expires_at`` (migration 0010) stamps an
    expiry on the *added* tag rows. Passing ``ttl_days=30`` means
    ``expires_at = now() + 30 days`` resolved at call time. The two
    are mutually exclusive; pass at most one. Re-tagging the same
    tag with a fresh ``ttl_days`` refreshes the expiry (the
    underlying ``add_tag`` does ``ON CONFLICT DO UPDATE``). Pass
    neither to keep the prior semantics (no expiry).

    ``conn`` lets a create-path (citation / finding ``put``) apply the
    user's ``tags=`` inside its own transaction so the new ref and its
    tags commit (or roll back) atomically. When ``None`` (the default)
    the writes run in a fresh ``store.tx()`` as before.
    """
    if ttl_days is not None and expires_at is not None:
        raise BadInput(
            "ttl_days= and expires_at= are mutually exclusive",
            next="pass at most one of ttl_days=N or expires_at=<iso8601>",
        )
    resolved_expires: datetime | None = None
    if ttl_days is not None:
        if not isinstance(ttl_days, int) or ttl_days <= 0:
            raise BadInput(
                f"ttl_days must be a positive integer, got {ttl_days!r}",
                next="ttl_days=30",
            )
        resolved_expires = datetime.now(tz=UTC) + timedelta(days=ttl_days)
    elif expires_at is not None:
        resolved_expires = expires_at

    parsed_add: list[Tag] = (
        [Tag.parse_strict(s, kind=kind) for s in tags] if tags else []
    )
    parsed_remove: list[Tag] = (
        [Tag.parse_strict(s, kind=kind) for s in untags] if untags else []
    )

    # A bare flag that canonicalised to a closed spelling names every
    # stored shape the token can take (gr802627): removal clears the
    # closed row plus any legacy FLAG/OPEN row. Explicit ``AXIS:v`` /
    # ``OPEN:v`` spellings stay single-form.
    remove_forms: list[list[Tag]] = [
        (
            [t, Tag.flag(t.value), Tag.open(t.value)]
            if t.namespace == "closed" and ":" not in s
            else [t]
        )
        for s, t in zip(untags or [], parsed_remove)
    ]

    def _write(c: Any) -> tuple[int, int]:
        n_added = 0
        n_removed = 0
        for tag in parsed_add:
            store.add_tag(
                ref_id,
                tag,
                set_by="agent",
                replace_prefix=(tag.namespace == "closed"),
                expires_at=resolved_expires,
                conn=c,
            )
            n_added += 1
        for forms in remove_forms:
            # ``remove_tag`` is silent on misses — a value-mismatch
            # ``untags=['STATUS:open']`` against a STATUS:done row
            # is a no-op. Counter ticks optimistically; see the
            # NumericRefHandler tests for the established contract.
            for form in forms:
                store.remove_tag(ref_id, form, conn=c)
            n_removed += 1
        return n_added, n_removed

    # Reuse the caller's transaction when given one; otherwise open
    # our own so the add/remove batch stays atomic.
    if conn is not None:
        return _write(conn)
    with store.tx() as own_conn:
        return _write(own_conn)


def format_link_tag_ack(
    *,
    kind: str,
    ref_label: str,
    n_links_added: int,
    n_links_removed: int,
    n_tags_added: int,
    n_tags_removed: int,
    proposals: Sequence[EdgeProposal] = (),
) -> str:
    """Render a one-line ack summarising what changed.

    Used by the read-only handlers that gain link/tag CRUD via
    these helpers so their put-response wording is consistent.
    Empty operations are dropped from the line so an
    ``unlink``-only call doesn't lie about adding things. A
    machine-edge proposal (:func:`apply_link_ops`, gr723211) is named
    by its pending review id so the caller reads a receipt, not a
    link count that never happened.
    """

    def _pluralise(n: int, noun: str) -> str:
        # English plural-s — the previous format emitted ``+2 tag``
        # and ``+2 link`` which read as typos to a 7B caller (MCP
        # critic NIT 2026-05-02).
        return f"{noun}" if n == 1 else f"{noun}s"

    parts: list[str] = []
    if n_links_added:
        parts.append(f"+{n_links_added} {_pluralise(n_links_added, 'link')}")
    if n_links_removed:
        parts.append(f"-{n_links_removed} {_pluralise(n_links_removed, 'link')}")
    if proposals:
        ids = ", ".join(str(p.review_id) for p in proposals)
        parts.append(
            f"{len(proposals)} link {_pluralise(len(proposals), 'proposal')} "
            f"filed for judge review ({ids})"
        )
    if n_tags_added:
        parts.append(f"+{n_tags_added} {_pluralise(n_tags_added, 'tag')}")
    if n_tags_removed:
        parts.append(f"-{n_tags_removed} {_pluralise(n_tags_removed, 'tag')}")
    if not parts:
        # No-op — the handler should have rejected before reaching
        # this point, but render something sensible anyway.
        return f"updated {kind} {ref_label} (no changes)"
    return f"updated {kind} {ref_label}: {', '.join(parts)}"


__all__ = [
    "apply_link_ops",
    "apply_tag_ops",
    "check_functional_slot",
    "check_relation_constraints",
    "format_link_tag_ack",
    "guard_add_link",
    "guard_and_route_contradicts_disputes",
    "guard_taxon_hierarchy",
    "reaudit_route_edge",
    "require_link_target",
    "require_tag_ops",
    "validate_link_mode",
    "validate_relation",
]
