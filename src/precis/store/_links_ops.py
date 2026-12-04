"""Link CRUD against the v2 ``links`` table. Mixin on
:class:`precis.store.Store`.

v2 schema notes:

- ``links.id`` → ``links.link_id`` (column renamed; aliased back
  to ``id`` in SELECT so the dataclass shape stays stable)
- ``links.src_pos`` / ``dst_pos`` (int, with v1 ``-1`` sentinel for
  "ref-level") → ``src_chunk_id`` / ``dst_chunk_id`` (NULL for
  ref-level; FK to ``chunks(chunk_id)``)
- UNIQUE ``(src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id,
  relation) NULLS NOT DISTINCT`` — NULLS NOT DISTINCT preserves
  the v1 dedup invariant for ref-level edges (two NULL chunk_ids
  collide as duplicates the way v1's two -1 sentinels did).

API-side ``pos`` (the chunk's ord) is the agent-facing convention;
this module translates pos↔chunk_id at the boundary:

- On INSERT: ``pos!=None`` triggers ``SELECT chunk_id FROM chunks
  WHERE ref_id = %s AND ord = %s`` lookup (raises ``BadInput`` on
  missing chunk — caller's contract is "the chunk exists").
- On SELECT: LEFT JOIN ``chunks`` twice (one per endpoint) and
  project ``ord`` back as ``pos``. NULL chunk_id → NULL ord →
  None ``pos`` directly; no sentinel translation.

Inverse-relation rewrite at read time
(``relation='cited-by'`` → match ``cites`` rows with the ref on
the dst side) carries over unchanged from v1. Writes go the other
way: a passive spelling (``cited-by``) is stored as its active row
with the ends swapped (:data:`_CANONICAL_FLIP`).

Machine-edge evidence can pin an exact external-fetch cache ref and ordinal
because those caches expose record handles rather than flat chunk handles.
Garden review rechecks the passage hash without following cache refreshes.

Mixin assumes the concrete Store provides ``self.pool``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast, get_args

from psycopg import Connection
from psycopg.errors import CheckViolation, ForeignKeyViolation, InFailedSqlTransaction
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from precis.errors import BadInput, NotFound
from precis.store._argument_ops import retracted_endpoint
from precis.store._mappers import (
    _REFS_COLS_ALIASED,
    _lookup_chunk_id,
    _row_to_bib_entry,
    _row_to_link,
    _row_to_ref,
    _row_to_s2_neighbor,
)
from precis.store._secret_scope import (
    link_fence,
    secret_fence,
    secret_fence_for,
)
from precis.store._tag_filter import build_tag_filter
from precis.store.revision_context import (
    RevisionContext,
    TrustAct,
    current_revision_context,
    trust_door,
)
from precis.store.types import (
    FINDING_TRUST_TIERS,
    ActorSlug,
    BibEntry,
    EdgeProposal,
    Link,
    Ref,
    Relation,
    RelationConstraint,
    S2Direction,
    S2Neighbor,
)
from precis.utils import handle_registry
from precis.utils.callform import render_verb
from precis.utils.inject_scan import cache_body_notice

if TYPE_CHECKING:
    from precis.store import Store

#: Walk cap for :meth:`LinksMixin.ancestors` — deeper than any real DAG the
#: acyclic relations carry (assembly trees, quest ladders, prerequisite
#: chains), shallow enough that a pre-existing cycle terminates fast.
_ANCESTOR_MAX_DEPTH = 64

#: Walk cap for :meth:`LinksMixin.supersede_targets_bulk` — a preprint→
#: published upgrade chain is one hop in practice (the hygiene collapse
#: keeps it that way); the cap is only a cycle backstop.
_SUPERSEDE_MAX_DEPTH = 8


def _resolve_chunk_id_for_link(
    conn: Connection, ref_id: int, ord_: int | None
) -> int | None:
    """Translate ``pos`` (= ``chunks.ord``) → ``chunks.chunk_id``.

    Returns ``None`` when ``ord_`` is ``None`` (ref-level link).
    Raises ``BadInput`` when ``ord_`` is set but no chunk exists at
    ``(ref_id, ord)`` — silently inserting NULL there would dedupe
    against the wrong row under the NULLS NOT DISTINCT unique
    constraint and corrupt the link graph.
    """
    if ord_ is None:
        return None
    chunk_id = _lookup_chunk_id(conn, ref_id, ord_)
    if chunk_id is None:
        raise BadInput(
            f"no chunk at (ref_id={ref_id}, ord={ord_}) — "
            "can't link to a chunk that doesn't exist",
            next=f"check chunks: {render_verb('get', '<kind>', id=ref_id)}",
        )
    return chunk_id


def _reground_link_chunk(
    conn: Connection,
    chunk_id: int | None,
    *,
    endpoint_ref_id: int,
    old_ref_id: int,
    new_ref_id: int,
) -> int | None:
    """Re-ground a chunk endpoint across a ref merge.

    A merge repoints ``old_ref_id``'s link endpoints onto
    ``new_ref_id``; copying ``chunk_id`` verbatim *on the repointed
    endpoint* would cross the edge — ``chunks.ref_id`` stays the loser
    while the link's endpoint names the winner (gr520025). Only an
    endpoint whose ref is the loser moves, so only its chunk is
    re-grounded: onto ``new_ref_id``'s identical-text chunk (min
    chunk_id on ties), or de-grounded to NULL (ref-level) when the
    winner has no text twin.

    An endpoint whose ref isn't ``old_ref_id`` isn't repointed, so its
    chunk stays verbatim even when the loser owns it — a crossed link
    (``other_ref ~ loser's chunk``) is pre-existing damage, and
    re-grounding it would pin the winner's chunk on a ref that never
    named it: more damage, not less. A chunk owned by neither is
    likewise verbatim. A missing row can't happen: the chunk FK is
    ``ON DELETE CASCADE``.
    """
    if chunk_id is None or endpoint_ref_id != old_ref_id:
        return chunk_id
    row = conn.execute(
        "SELECT ref_id, text FROM chunks WHERE chunk_id = %s", (chunk_id,)
    ).fetchone()
    if row is None or int(row[0]) != old_ref_id:
        return chunk_id
    match = conn.execute(
        "SELECT min(chunk_id) FROM chunks WHERE ref_id = %s AND text = %s",
        (new_ref_id, row[1]),
    ).fetchone()
    return int(match[0]) if match and match[0] is not None else None


#: ``links`` FK constraint names → the (relation-owning) app-layer
#: explanation for a caller. Mirrors the ``ADD CONSTRAINT`` names in
#: ``0001_initial.sql`` — Postgres reports the *name*, not the column,
#: in ``ForeignKeyViolation.diag.constraint_name``.
_LINK_FK_CONSTRAINT_HINT: dict[str, str] = {
    "links_relation_fkey": "relation",
    "links_src_ref_id_fkey": "src ref",
    "links_dst_ref_id_fkey": "dst ref",
    "links_src_chunk_id_fkey": "src chunk",
    "links_dst_chunk_id_fkey": "dst chunk",
    "links_set_by_fkey": "set_by actor",
}


def _reraise_link_fk_violation(
    exc: ForeignKeyViolation,
    *,
    relation: str,
    src_ref_id: int,
    dst_ref_id: int,
) -> BadInput:
    """Translate a raw ``links`` INSERT FK violation into a clean ``BadInput``.

    gr250037: ``link(kind='todo', id=N, target='gripe:M', rel='fixes')``
    raised a raw ``[error:Internal] ... ForeignKeyViolation`` on a
    deployment whose ``relations`` table was missing the ``fixes``/
    ``fixed-by`` seed rows. The handler-layer pre-flight
    (:func:`precis.utils.link_tag_ops.validate_relation`) doesn't
    catch this class of gap: a **built-in** relation (one already in the
    static ``Relation`` Literal) is accepted via the fast literal-only
    path *without* a live ``relations`` table check — that live check
    only runs for relations the literal doesn't already know. So a
    stale/drifted vocabulary sails past the app-layer guard and the raw
    FK reaches Postgres.

    ``src_chunk_id``/``dst_chunk_id`` can't actually reach this (already
    guarded by :func:`_resolve_chunk_id_for_link` above, which raises
    ``BadInput`` before the INSERT); named here anyway for defense in
    depth against a future caller that skips that helper.
    """
    constraint = getattr(exc.diag, "constraint_name", None) or ""
    what = _LINK_FK_CONSTRAINT_HINT.get(constraint, constraint or "an endpoint")
    if constraint == "links_relation_fkey":
        # Lazy: the store layer sits below ``precis.utils`` in the import
        # order; the did-you-mean pool is the literal + the alias
        # spellings, resolved to canonical slugs by the helper.
        from precis.utils.relations import closest_relations

        close = closest_relations(relation, get_args(Relation))
        hint = f" — did you mean {', '.join(repr(c) for c in close)}?" if close else ""
        return BadInput(
            f"unknown relation: {relation!r} (not registered in the "
            f"relations vocabulary){hint}",
            next=[
                *([f"retry with rel={close[0]!r}"] if close else []),
                "pick a registered relation, or if this should be a "
                "built-in relation, the vocabulary seed migration hasn't "
                "landed on this deployment — file a gripe",
            ],
        )
    if constraint == "links_src_ref_id_fkey":
        return BadInput(
            f"link source ref_id={src_ref_id} does not exist",
            next=f"check it exists: {render_verb('get', '<kind>', id=src_ref_id)}",
        )
    if constraint == "links_dst_ref_id_fkey":
        return BadInput(
            f"link target ref_id={dst_ref_id} does not exist",
            next=f"check it exists: {render_verb('get', '<kind>', id=dst_ref_id)}",
        )
    return BadInput(
        f"link write rejected: {what} does not exist",
        next="check both endpoints exist and the relation is registered",
    )


# Passive-side spellings stored as their active form with the ends swapped:
# ``served-by`` A->B is the row ``serves`` B->A, so the quest-side and the
# server-side call write the identical edge and the readers' inbound walk of
# ``serves`` never sees a row whose src is the quest itself.
# The active side is the one the server's own writers use (and that carries
# the 0180 functional / acyclic constraint); the passive slugs stay
# registered, so callers may still say them.
_CANONICAL_FLIP = {
    "served-by": "serves",
    "cited-by": "cites",
    "has-draft": "draft-of",
    "has-plan": "plan-of",
    "prerequisite-of": "has-prerequisite",
    "represented-by": "represents",
    "has-dossier": "dossier-of",
    "has-paper": "paper-of",
}


def canonical_relation(relation: Any) -> str | None:
    """The active spelling ``relation`` is stored as (ends swapped) by
    :meth:`LinksMixin.add_link`, or None when it is stored as written."""
    return _CANONICAL_FLIP.get(relation) if isinstance(relation, str) else None


def _blocked_by_cycle_error(conn: Connection, path: list[int]) -> BadInput:
    """Render the witness without exposing refs outside the caller's scope."""
    rows = conn.execute(
        "SELECT r.ref_id, r.kind FROM refs r WHERE r.ref_id = ANY(%s) AND "
        + secret_fence("r", path="blocked_by_cycle"),
        (path,),
    ).fetchall()
    handles = {
        ref_id: handle_registry.try_format(kind, ref_id) or f"{kind}:{ref_id}"
        for ref_id, kind in rows
    }
    loop = " -> ".join(handles.get(ref_id, "[hidden]") for ref_id in path)
    return BadInput(
        f"blocked-by cycle: {loop}",
        next="remove an obsolete dependency from the loop or choose another blocker",
    )


def _refuse_retired_represents_concept(
    conn: Connection, src_ref_id: int, dst_ref_id: int
) -> None:
    """Refuse a ``represents`` edge against a retired concept (gr742735).

    ``represents`` is the edge that homes an anki card under its concept;
    attaching a card to a concept whose retire already ran — or is
    mid-flight — strands the card on ``/learning``'s orphan shelf while
    it keeps syncing to Anki: the cascade in ``RefsMixin.retire_ref``
    already decided the card's homes. ``FOR SHARE`` makes this write wait
    out an in-flight retire (the retiring transaction holds the row's
    write lock through its cascade), then liveness is re-checked on the
    fresh version — so the edge either lands while the concept is
    provably live (and a later cascade sees it) or is refused. A
    ``kind='anki'`` endpoint gets the same wait-then-recheck: a re-home
    whose concept is live may still arrive behind a concurrent cascade
    that retired the card itself. Endpoints of other kinds pass
    untouched.
    """
    rows = conn.execute(
        "SELECT ref_id, retired_at FROM refs "
        "WHERE ref_id = ANY(%s) AND kind = 'concept' "
        "ORDER BY ref_id FOR SHARE",
        (sorted({src_ref_id, dst_ref_id}),),
    ).fetchall()
    dead = [int(r[0]) for r in rows if r[1] is not None]
    if dead:
        raise BadInput(
            f"cannot link 'represents' — concept cn{dead[0]} is retired; "
            "the edge would leave the card syncing to Anki with no live "
            "concept listing it",
            next=(
                're-point the card at a live concept — create {"path": "concept/put"} '
                "a replacement first if the old one was deleted — then "
                "link again"
            ),
        )

    # Take the card lock after the concept lock, matching the cascade.
    # A writer adding a second home and a cascade must see one another
    # in commit order even though they lock different concept rows. The
    # wait alone is not enough: a re-home onto a *live* concept can still
    # wait behind the cascade of the card's other concept — which lets
    # the card's retire commit first — so liveness is re-checked on the
    # fresh row or the link reports success on a card the cascade just
    # retired.
    if rows:
        dead_cards = [
            int(r[0])
            for r in conn.execute(
                "SELECT ref_id, retired_at FROM refs "
                "WHERE ref_id = ANY(%s) AND kind = 'anki' "
                "ORDER BY ref_id FOR SHARE",
                (sorted({src_ref_id, dst_ref_id}),),
            ).fetchall()
            if r[1] is not None
        ]
        if dead_cards:
            raise BadInput(
                f"cannot link 'represents' — card ak{dead_cards[0]} is "
                "retired; re-homing it cannot bring it back and the next "
                "anki_sync is already slated to remove its note",
                next=(
                    'create {"path": "anki/put"} a fresh card against the live '
                    "concept instead of re-homing the retired one"
                ),
            )


def _canonical_edge(
    relation: Any,
    src_ref_id: int,
    dst_ref_id: int,
    src_pos: int | None,
    dst_pos: int | None,
) -> tuple[Any, int, int, int | None, int | None]:
    active = canonical_relation(relation)
    if active is None:
        return relation, src_ref_id, dst_ref_id, src_pos, dst_pos
    return active, dst_ref_id, src_ref_id, dst_pos, src_pos


# Standard SELECT projection for links: maps link_id back to id and
# resolves chunk_id endpoints back to ord via LEFT JOIN against
# chunks. Mirrors :func:`_row_to_link`'s tuple layout.
_LINK_SELECT_PROJ = (
    "l.link_id AS id, "
    "l.src_ref_id, "
    "sc.ord AS src_pos, "
    "l.dst_ref_id, "
    "dc.ord AS dst_pos, "
    "l.relation, "
    "l.set_by, "
    "l.meta, "
    "l.created_at, "
    "l.src_chunk_id, "
    "l.dst_chunk_id"
)
_LINK_SELECT_FROM = (
    "FROM links l "
    "LEFT JOIN chunks sc ON sc.chunk_id = l.src_chunk_id "
    "LEFT JOIN chunks dc ON dc.chunk_id = l.dst_chunk_id"
)


def _linked_refs_where(
    ref_id: int, *, kind: str, direction: Literal["out", "in", "both"]
) -> tuple[list[str], list[Any]]:
    """WHERE clauses + params shared by :meth:`LinksMixin.linked_refs_page`
    and :meth:`LinksMixin.count_linked_refs` — a correlated ``EXISTS``
    against ``links`` (indexed on ``src_ref_id``/``dst_ref_id``) rather
    than a JOIN, so a ref touched by both an outbound and an inbound edge
    to the same target contributes one row, not two."""
    if direction == "out":
        exists = (
            "EXISTS (SELECT 1 FROM links l WHERE l.src_ref_id = %s "
            "AND l.dst_ref_id = r.ref_id)"
        )
        dir_params: list[Any] = [ref_id]
    elif direction == "in":
        exists = (
            "EXISTS (SELECT 1 FROM links l WHERE l.dst_ref_id = %s "
            "AND l.src_ref_id = r.ref_id)"
        )
        dir_params = [ref_id]
    else:
        exists = (
            "EXISTS (SELECT 1 FROM links l WHERE "
            "(l.src_ref_id = %s AND l.dst_ref_id = r.ref_id) "
            "OR (l.dst_ref_id = %s AND l.src_ref_id = r.ref_id))"
        )
        dir_params = [ref_id, ref_id]
    clauses = [
        "r.retired_at IS NULL",
        "r.kind = %s",
        exists,
        secret_fence("r", path="linked_refs"),
        secret_fence_for(str(int(ref_id)), path="linked_refs"),
    ]
    return clauses, [kind, *dir_params]


# One statement serves both hops. ``x`` = every link touching an anchor, once
# per side; ``e`` = the far end joined in with the presented relation
# (stored rel for ``out``; the relation's inverse slug for ``in`` — the same
# rewrite ``links_for`` applies) and the request's filters; ``ret_ok`` admits
# retired far ends as tombstone rows. Output: one 'c' row per (rel, far kind)
# with the full edge count, then up to ``lim`` edge rows ('r'), newest first.
# Layout: (tag, anchor, far, dir, rel, kind, title, state, n, retired,
# far trust, link trust) — the trust pair is 'origin · confidence' (0214).
#: ``neighbourhood(viewer=)`` default: resolve the acting identity.
_ACTING_VIEWER = object()

_NBH_SQL = """
WITH inv(slug, inv) AS (
  SELECT * FROM unnest(%(slugs)s::text[], %(invs)s::text[])
),
x AS (
  SELECT l.link_id, l.created_at AS lat, l.src_ref_id AS anchor,
         l.dst_ref_id AS far, 'out'::text AS dir, l.relation AS rel,
         l.trust_origin || ' · ' || l.trust_confidence AS ltrust,
         l.src_chunk_id AS sck, l.dst_chunk_id AS dck
    FROM links l WHERE l.src_ref_id = ANY(%(anchors)s::bigint[])
  UNION ALL
  SELECT l.link_id, l.created_at, l.dst_ref_id, l.src_ref_id, 'in',
         COALESCE(inv.inv, l.relation),
         l.trust_origin || ' · ' || l.trust_confidence,
         l.src_chunk_id, l.dst_chunk_id
    FROM links l LEFT JOIN inv ON inv.slug = l.relation
   WHERE l.dst_ref_id = ANY(%(anchors)s::bigint[])
),
e AS (
  SELECT x.*, r.kind AS fkind, r.title AS ftitle,
         COALESCE((SELECT t.value FROM ref_tags rt
                     JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                    ORDER BY t.value LIMIT 1), 'live') AS fstate,
         (r.retired_at IS NOT NULL) AS fret,
         r.trust_origin || ' · ' || r.trust_confidence AS ftrust
    FROM x JOIN refs r ON r.ref_id = x.far
   WHERE (%(ret_ok)s::bool OR r.retired_at IS NULL)
     AND NOT (x.far = ANY(%(excl)s::bigint[]))
     AND /*SECRET_FAR*/ TRUE
     AND (%(viewer)s::text IS NULL OR r.kind <> 'profile'
          OR r.owner_login IS NULL OR r.owner_login = %(viewer)s::text)
     AND (%(rels)s::text[] IS NULL OR x.rel = ANY(%(rels)s::text[]))
     AND (%(kinds)s::text[] IS NULL OR r.kind = ANY(%(kinds)s::text[]))
     AND (%(since)s::timestamptz IS NULL OR r.created_at >= %(since)s::timestamptz)
     AND (%(until)s::timestamptz IS NULL OR r.created_at < %(until)s::timestamptz)
)
SELECT 'c'::text, NULL::bigint, NULL::bigint, NULL::text, rel, fkind,
       NULL::text, NULL::text, count(*)::bigint, NULL::bool, NULL::text,
       NULL::text, NULL::bigint, NULL::bigint, NULL::bigint
  FROM e GROUP BY rel, fkind
UNION ALL
SELECT * FROM (
  SELECT 'r'::text, anchor, far, dir, rel, fkind, ftitle, fstate, 0::bigint,
         fret, ftrust, ltrust, link_id, sck, dck
    FROM e ORDER BY lat DESC, link_id DESC
   LIMIT %(lim)s::int
) rr
"""


# ``neighbourhood(intra_edges=True)``: the stored links the anchored walk
# skips — every link whose ref-level endpoints are both already in the
# kept hop-1 set (hop-1 ↔ hop-1, including the chunk-level self-loops the
# schema admits on a kept node), plus the focus's own self-loops. No refs
# join: endpoint eligibility is the kept set itself, so the owner/kind/
# date/trust filters and ``cap`` that admitted it apply unchanged.
_INTRA_SQL = """
SELECT l.src_ref_id, l.dst_ref_id, l.relation,
       l.trust_origin || ' · ' || l.trust_confidence,
       l.link_id, l.src_chunk_id, l.dst_chunk_id
  FROM links l
 WHERE ((l.src_ref_id = ANY(%(ids)s::bigint[])
         AND l.dst_ref_id = ANY(%(ids)s::bigint[]))
        OR (l.src_ref_id = %(focus)s AND l.dst_ref_id = %(focus)s))
   AND (%(rels)s::text[] IS NULL OR l.relation = ANY(%(rels)s::text[]))
 ORDER BY l.link_id
"""


#: :meth:`LinksMixin.link_path` bounds: the "path depth 4" ruling
#: (``web-graph-navigation.md`` decisions, 2026-10-06) and the visited-node
#: budget past which the search reports ``budget_hit`` instead of going on.
PATH_MAX_DEPTH = 4
PATH_NODE_BUDGET = 20_000

# One BFS level for ``link_path``: every link touching the frontier whose
# two ends are live, in link_id order so the chosen path is deterministic.
_PATH_SQL = """
SELECT x.src_ref_id, x.dst_ref_id, x.relation FROM (
  SELECT l.link_id, l.src_ref_id, l.dst_ref_id, l.relation
    FROM links l WHERE l.src_ref_id = ANY(%(f)s::bigint[])
  UNION
  SELECT l.link_id, l.src_ref_id, l.dst_ref_id, l.relation
    FROM links l WHERE l.dst_ref_id = ANY(%(f)s::bigint[])
) x
JOIN refs s ON s.ref_id = x.src_ref_id AND s.retired_at IS NULL
JOIN refs d ON d.ref_id = x.dst_ref_id AND d.retired_at IS NULL
WHERE x.src_ref_id <> x.dst_ref_id
  AND /*SECRET_LINK*/ TRUE
  AND (%(rels)s::text[] IS NULL OR x.relation = ANY(%(rels)s::text[]))
ORDER BY x.link_id
LIMIT %(lim)s::int
"""


def _nbh_edge(
    anchor_id: int,
    anchor_kind: str,
    r: tuple[Any, ...],
    h: Callable[[str, int], str],
    *,
    ids: bool = False,
) -> dict[str, Any]:
    """One edge dict from a ``_NBH_SQL`` row, stored direction preserved;
    ``trust`` is the link's own origin · confidence (0214). ``ids`` adds
    the physical ``link_id`` and the stored chunk endpoints (nullable)."""
    a, f = h(anchor_kind, anchor_id), h(r[5], int(r[2]))
    src, dst = (a, f) if r[3] == "out" else (f, a)
    e = {"src": src, "dst": dst, "rel": r[4], "dir": r[3], "trust": r[11]}
    if ids:
        e.update(link_id=int(r[12]), src_chunk_id=r[13], dst_chunk_id=r[14])
    return e


# ── machine-edge write rule (graph-gardener-value slice 1) ─────────────
#
# A stored edge adds value only when it holds something retrieval cannot
# recompute on demand — stance, a connection below the similarity floor,
# a settled judgment, provenance (me693885,
# "The argument"). Per the 2026-10-21 ruling there is **one door**: the
# gate lives inside the trust-state link admission,
# :meth:`LinksMixin.add_link`, not in a separate checker a caller could
# forget. Every machine writer passes it; doors that only *repoint*
# existing edges (``graph.garden.apply``'s merge/undo, ``migrate_links``)
# write raw INSERTs and are not new machine edges, so they never reach
# it.

#: A write is a *machine* edge write when the resolved trust origin is
#: ``generated`` or ``computed`` **and** the context names the model behind
#: it (``precis.model``). The second half matters: an agent's plain
#: ``link`` verb call on a converted kind resolves ``generated`` yet
#: carries no model identity — one shared MCP credential cannot say which
#: model wrote the edge — so agent-without-model and human writes stay
#: untouched (the ruling's explicit carve-out).
_MACHINE_EDGE_ORIGINS: frozenset[str] = frozenset({"generated", "computed"})

#: Human-only relations for a machine writer. A machine ``related-to``
#: restates what the index already computes — the fisheye renders stored
#: links, so duplicating the similarity index only adds noise.
MACHINE_EDGE_HUMAN_ONLY: frozenset[str] = frozenset({"related-to", "see-also"})

#: Structural relations a machine writer may never write directly: they
#: reach the graph only as gardener-ledger proposals, judged by the
#: consumer before the reviewed relink door writes them. Both spellings
#: of each inverse pair are listed so the direction of the write cannot
#: dodge the rule. The writer-facing door
#: (:meth:`LinksMixin.add_link_or_propose`, gr723211) files a
#: ref-level structural call carrying the machine evidence contract as a
#: ``relink`` proposal and returns a receipt; ``add_link`` itself keeps
#: refusing the direct write.
MACHINE_EDGE_STRUCTURAL: frozenset[str] = frozenset(
    {
        "specialises",
        "generalises",
        "part-of",
        "contains",
        "instance-of",
        "has-instance",
    }
)

#: The ``links.meta`` key a garden-applied relink edge carries —
#: ``{"relink_id", "proposal", "review", "at"}``, where ``review`` is
#: the approved reviews row that opened the structural door for exactly
#: this edge (:func:`_reviewed_structural_edge`, gr507641). The undo
#: path finds the edge by ``meta->'garden_relink'->>'relink_id'``.
GARDEN_RELINK_META = "garden_relink"

#: The ``links.meta`` key a memory-sourced edge carries: the dst
#: endpoint's content sha (``precis_target_sha`` — a chunk's sha for a
#: chunk-grounded edge, the ref's otherwise) as it stood when the edge
#: was last written (gr568170, Doorstop-style suspect links). A reader
#: derives "suspect" lazily — stored sha ≠ the target's sha now — so a
#: target edit never propagates a write back onto its incident edges.
ASSERTED_FINGERPRINT_META = "asserted_fingerprint"

#: The ``links.meta`` keys the conflict path writes when a re-link
#: refreshes a drifted :data:`ASSERTED_FINGERPRINT_META` — the reviewed
#: clear's actor (``set_by``) and UTC time.
SUSPECT_CLEARED_BY_META = "suspect_cleared_by"
SUSPECT_CLEARED_AT_META = "suspect_cleared_at"

#: Edge-validity keys a caller may not supply: the store stamps them
#: itself, and a hand-set value would forge a valid edge or a fake clear.
_EDGE_VALIDITY_META_KEYS = frozenset(
    {
        ASSERTED_FINGERPRINT_META,
        SUSPECT_CLEARED_BY_META,
        SUSPECT_CLEARED_AT_META,
    }
)

#: Who may approve a reviewed structural write — an allowlist, not a
#: deny-list: the garden consumer's identity, or a human. The review
#: schema's own convention marks human rows ``model IS NULL``
#: (:meth:`Store.record_target_review`); a row carrying a model name or
#: a machine ledger/worker slug is not an approver.
_NON_HUMAN_ACTORS: frozenset[str] = frozenset(
    {
        "agent",
        "system",
        "chase",
        "dream",
        "weave",
        "orcid",
        "graph-garden",
        "garden-reviewer",
        "garden-reviewer-fable",
    }
)

#: Set while :func:`precis.graph.garden.apply.apply_relink` performs its
#: gated write — the door resolved the proposal in this transaction, so
#: the inner ``add_link`` may carry the ``garden_relink`` stamp.
_RELINK_DOOR: ContextVar[bool] = ContextVar("precis_relink_door", default=False)

#: The stance/provenance relations a machine edge may carry (the
#: 2026-10-21 list): stance and provenance are exactly what retrieval
#: cannot recompute, so these skip the co-retrieval distance check.
#: ``explains`` is in the list but is handled by the claim-hub routing
#: below — it is not an evidence edge (migration 0203). ``cites``
#: joined by ruling (Reto 2026-10-24, gr513768): a citation edge is a
#: bibliography fact the index cannot recompute either, and exempting
#: it unblocks the ``cite_resolve`` passage layer — the evidence-pin
#: and writer-annotation requirements below still apply to it.
MACHINE_EDGE_STANCE: frozenset[str] = frozenset(
    {
        "supports",
        "disputes",
        "qualifies",
        "derived-from",
        "establishes",
        "corroborates",
        "refines",
        "explains",
        "cites",
    }
)

#: The writer annotation every accepted machine edge records in
#: ``links.meta``: model identity, prompt version, run id, and one
#: ``why`` sentence — the reason a reader cannot get from the pin alone.
#: The trust fields themselves (``trust_origin``, ``trust_confidence=hunch``)
#: are stamped by the 0214 triggers from the write context, and
#: ``grounding=sourced`` is the presence of the evidence pins — neither is
#: a meta key here.
MACHINE_EDGE_META_KEYS: tuple[str, ...] = ("model", "prompt_version", "run_id", "why")

#: Set while :func:`precis.taproot.hub.link_claims` performs its gated
#: write — the door already ran the claim-hub and cycle checks, so the
#: inner ``add_link`` must not route the edge back into it.
_CLAIM_LINK_DOOR: ContextVar[bool] = ContextVar("precis_claim_link_door", default=False)


@contextmanager
def relink_apply_door() -> Iterator[None]:
    """Mark the enclosed ``add_link`` call as the relink apply door's own
    write — the only place a machine structural edge is admitted and
    the only place ``meta.garden_relink`` is accepted."""
    token = _RELINK_DOOR.set(True)
    try:
        yield
    finally:
        _RELINK_DOOR.reset(token)


@contextmanager
def claim_link_door() -> Iterator[None]:
    """Mark the enclosed ``add_link`` calls as the claim-link door's own
    writes (the ``explains`` route must not re-enter the door it came
    through)."""
    token = _CLAIM_LINK_DOOR.set(True)
    try:
        yield
    finally:
        _CLAIM_LINK_DOOR.reset(token)


def _machine_write_context() -> RevisionContext | None:
    """The active context when this write is a machine-edge write
    (:data:`_MACHINE_EDGE_ORIGINS` + a model identity), else ``None``."""
    ctx = current_revision_context()
    if ctx is None or ctx.trust_origin not in _MACHINE_EDGE_ORIGINS:
        return None
    if not (ctx.model or "").strip():
        return None
    return ctx


def _cache_evidence_selector(handle: str) -> tuple[str, int, int] | None:
    """Decode a single ordinal on an exact external-fetch cache ref."""
    base, selector = handle_registry.split_selector(handle)
    parsed = handle_registry.parse(base)
    if (
        parsed is None
        or parsed[1]
        or parsed[0] not in {"web", "websearch", "perplexity-research", "youtube"}
        or selector is None
        or re.fullmatch(r"[0-9]{1,10}", selector) is None
    ):
        return None
    return parsed[0], parsed[2], int(selector)


def _edge_evidence_pins(meta: dict[str, Any] | None) -> list[str]:
    """The chunk handles ``meta['evidence']`` names — ``pc…`` in the common
    case, but any registered chunk code counts (``fb``, ``mc``, …): a pin
    can also name a single stored passage on an external-fetch cache ref."""
    evidence = (meta or {}).get("evidence")
    if isinstance(evidence, str):
        evidence = [evidence]
    if not isinstance(evidence, (list, tuple)):
        return []
    pins: list[str] = []
    for item in evidence:
        if not isinstance(item, str):
            continue
        parsed = handle_registry.parse(item)
        if (parsed is not None and parsed[1]) or _cache_evidence_selector(item):
            pins.append(item)
    return pins


#: The reviewed-obvious link reason (gr626896): ``meta.reason = '.'``
#: declares "I looked; the relation itself is the whole story". The
#: spelled-out ``'reviewed-obvious'`` form is canonicalised to it at write
#: time so every read surface renders a period.
LINK_REASON_OBVIOUS = "."


def _ws_collapse(text: str) -> str:
    """Whitespace-normalise for the reason-duplication check: collapse every
    whitespace run to one space and strip. Conservative by contract — case,
    punctuation, negation and numbers all still distinguish (gr626896)."""
    return " ".join(text.split())


def _endpoint_display_texts(title: Any, meta: Any) -> list[tuple[str, str]]:
    """``(field name, text)`` pairs a link row / ring neighbour displays for
    an endpoint: its ``title``, the ``meta.hook`` index line, and a part's
    ``datasheet_facts.brief.one_line`` distillation (``_neighbor_label``)."""
    out = [("title", str(title or ""))]
    m = meta if isinstance(meta, dict) else {}
    hook = m.get("hook")
    if isinstance(hook, str):
        out.append(("summary", hook))
    brief = (m.get("datasheet_facts") or {}).get("brief") or {}
    one = brief.get("one_line") if isinstance(brief, dict) else None
    if isinstance(one, str):
        out.append(("summary", one))
    return out


def _check_reason_contribution(
    c: Connection, meta: dict[str, Any] | None, *, src_ref_id: int, dst_ref_id: int
) -> None:
    """gr626896: refuse a ``meta.reason`` that restates an endpoint's title
    or displayed summary verbatim (whitespace aside). A link explanation is
    for incremental information — what the edge adds beyond what the row
    already shows — so a literal copy carries nothing. Deliberately
    equality-only after whitespace collapse: no bag-of-words gate, so the
    same vocabulary in a real bridge passes and changed negation/numbers
    are never folded away."""
    reason = (meta or {}).get("reason")
    if not isinstance(reason, str):
        return
    r = _ws_collapse(reason)
    if not r or r == LINK_REASON_OBVIOUS:
        return
    rows = c.execute(
        "SELECT ref_id, title, meta FROM refs WHERE ref_id = ANY(%s)",
        ([src_ref_id, dst_ref_id],),
    ).fetchall()
    for ref_id, title, rmeta in rows:
        which = "source" if int(ref_id) == src_ref_id else "target"
        for field, text in _endpoint_display_texts(title, rmeta):
            if text and _ws_collapse(text) == r:
                raise BadInput(
                    f"meta.reason restates the {which} endpoint's {field} "
                    f"verbatim ({r!r}) — it adds nothing the displayed "
                    "context doesn't already say",
                    next=(
                        "write the incremental contribution (what this "
                        "edge adds), or pass reason='.' when the relation "
                        "itself is the whole story (reviewed-obvious)"
                    ),
                )


def _card_cosine_distance(
    c: Connection, src_ref_id: int, dst_ref_id: int
) -> float | None:
    """The minimum cosine distance between the two refs'
    ``card_combined`` vectors under the default embedder — the distance
    the ``+recall`` rung itself would see. ``None`` when either side has
    no embedded card: the index then has nothing to offer the pair, so
    the edge cannot be a retrieval restatement."""
    row = c.execute(
        """
        SELECT min(av.vector <=> bv.vector)
          FROM chunks ac
          JOIN chunk_embeddings av ON av.chunk_id = ac.chunk_id
              AND av.status = 'ok' AND av.vector IS NOT NULL
          JOIN embedders ae ON ae.name = av.embedder AND ae.is_default
          JOIN chunks bc
              ON bc.ref_id = %(d)s AND bc.chunk_kind = 'card_combined'
              AND bc.retired_at IS NULL
          JOIN chunk_embeddings bv ON bv.chunk_id = bc.chunk_id
              AND bv.embedder = av.embedder
              AND bv.status = 'ok' AND bv.vector IS NOT NULL
         WHERE ac.ref_id = %(s)s AND ac.chunk_kind = 'card_combined'
           AND ac.retired_at IS NULL
        """,
        {"s": src_ref_id, "d": dst_ref_id},
    ).fetchone()
    return None if row is None or row[0] is None else float(row[0])


def _require_machine_annotation(meta: dict[str, Any] | None) -> None:
    """Refuse a machine edge missing its writer annotation
    (:data:`MACHINE_EDGE_META_KEYS`) — the row must record who/what made
    it and one sentence of why."""
    missing = [
        key
        for key in MACHINE_EDGE_META_KEYS
        if not str((meta or {}).get(key) or "").strip()
    ]
    if missing:
        raise BadInput(
            f"machine-edge-annotation: a machine-written edge records "
            f"meta.{', meta.'.join(missing)} — missing here",
            next=(
                "set meta={'model': <writer model>, 'prompt_version': <ver>, "
                "'run_id': <run>, 'why': <one sentence a reader can't get "
                "from the pin>}"
            ),
        )


def _reviewed_structural_edge(
    c: Connection,
    *,
    relation: str,
    src_ref_id: int,
    dst_ref_id: int,
    meta: dict[str, Any] | None,
) -> bool:
    """The one admitted machine structural write (gr507641), bound to
    *this* approval: the write must come from the apply door itself
    (:data:`_RELINK_DOOR` — a crafted ``meta`` elsewhere never enters
    here), ``meta.garden_relink.review`` must name an ``approved``
    garden resolution row written by an approver (the consumer or a
    human — never a ledger machine identity), the stamp's ``relink_id``
    must equal that approval's recorded ``garden.applied``, the resolved
    proposal must be a relink naming exactly this edge, and the stamp
    is single-use — a live link carrying it, or an ``undone`` tombstone
    row recording it, refuses. Any mismatch returns False and the
    caller keeps refusing."""
    if not _RELINK_DOOR.get():
        return False
    stamp = (meta or {}).get(GARDEN_RELINK_META)
    review_id = stamp.get("review") if isinstance(stamp, dict) else None
    relink_id = stamp.get("relink_id") if isinstance(stamp, dict) else None
    if not isinstance(review_id, int) or not isinstance(relink_id, str):
        return False
    row = c.execute(
        "SELECT actor, model, note FROM reviews WHERE review_id = %s AND verdict = 'approved'",
        (review_id,),
    ).fetchone()
    if row is None:
        return False
    actor, model = str(row[0]), row[1]
    human = model is None and actor not in _NON_HUMAN_ACTORS
    if actor != "garden-consumer" and not human:
        return False
    try:
        decided = (json.loads(row[2] or "") or {}).get("garden") or {}
    except (TypeError, ValueError):
        return False
    if decided.get("applied") != relink_id:
        return False
    proposal_id = decided.get("resolves")
    if not isinstance(proposal_id, int):
        return False
    # Single-use: the relink edge or its undo tombstone already exists.
    if (
        c.execute(
            "SELECT 1 FROM links WHERE meta->'garden_relink'->>'relink_id' = %s "
            "LIMIT 1",
            (relink_id,),
        ).fetchone()
        is not None
    ):
        return False
    if (
        c.execute(
            "SELECT 1 FROM reviews WHERE note LIKE %s AND note ~ %s LIMIT 1",
            ('%"undone"%', f'"undone": "{relink_id}"[^0-9]'),
        ).fetchone()
        is not None
    ):
        return False
    from precis.graph.garden.proposals import GARDEN_ACTOR  # above store

    prop = c.execute(
        "SELECT target_kind, target_id, note FROM reviews "
        "WHERE review_id = %s AND actor = %s AND verdict = 'proposed'",
        (proposal_id, GARDEN_ACTOR),
    ).fetchone()
    if prop is None:
        return False
    try:
        garden = (json.loads(prop[2] or "") or {}).get("garden") or {}
    except (TypeError, ValueError):
        return False
    if garden.get("action") != "relink" or str(prop[0]) != "ref":
        return False
    payload = garden.get("payload") or {}
    child = payload.get("child")
    if not isinstance(child, int):
        child = int(prop[1])
    parent = payload.get("parent")
    return (
        child == src_ref_id
        and parent == dst_ref_id
        and relation == str(payload.get("relation") or "specialises")
    )


def _machine_edge_admission(
    store: LinksMixin,
    c: Connection,
    *,
    relation: str,
    src_ref_id: int,
    dst_ref_id: int,
    src_chunk_id: int | None,
    dst_chunk_id: int | None,
    meta: dict[str, Any] | None,
    set_by: str,
) -> Link | None:
    """The machine-edge gate inside link admission. Returns the written
    :class:`Link` when the edge was routed through another door
    (``explains`` between claim hubs), else ``None`` to proceed with the
    plain insert. Raises ``BadInput`` — one named rule per refusal — for
    a machine edge that must not be stored.

    ``explains`` is not an evidence edge (migration 0203): the
    evidence-chunk rule below belongs to the hubs' own paper→hub edges,
    never to the claim→claim advisory link itself — so it is exempt here
    and the write routes through :func:`precis.taproot.hub.link_claims`,
    which owns the hub/cycle checks.
    """
    in_claim_door = _CLAIM_LINK_DOOR.get()
    if relation == "explains" and not in_claim_door:
        if (
            src_chunk_id is not None
            or dst_chunk_id is not None
            or not _both_claim_hubs(c, src_ref_id, dst_ref_id)
        ):
            raise BadInput(
                "machine-edge-claim-hub: 'explains' is claim hub → claim hub "
                f"only (ref-level, both live TAPROOT:claim findings); "
                f"{src_ref_id} → {dst_ref_id} is not that",
                next=(
                    "claim-hub edges go through the claim-link door: "
                    "precis.taproot.hub.link_claims(store, "
                    "from_hub_ref_id=…, to_hub_ref_id=…, relation='explains')"
                ),
            )
        from precis.taproot.hub import link_claims

        link_claims(
            cast("Store", store),
            from_hub_ref_id=src_ref_id,
            to_hub_ref_id=dst_ref_id,
            relation=relation,
            set_by=set_by,
            meta=meta,
            conn=c,
        )
        row = c.execute(
            f"SELECT {_LINK_SELECT_PROJ} {_LINK_SELECT_FROM} "
            "WHERE l.src_ref_id = %s AND l.dst_ref_id = %s "
            "AND l.relation = %s AND l.src_chunk_id IS NULL "
            "AND l.dst_chunk_id IS NULL",
            (src_ref_id, dst_ref_id, relation),
        ).fetchone()
        assert row is not None, "link_claims wrote no explains row"
        return _row_to_link(row)
    if relation in MACHINE_EDGE_HUMAN_ONLY:
        raise BadInput(
            f"machine-edge-human-only: '{relation}' is a human gesture — "
            "a machine edge adds nothing the index does not already find",
            next="a human can file it through the web UI; a machine "
            "writer should pick a stance/provenance relation instead "
            f"({', '.join(sorted(MACHINE_EDGE_STANCE - {'explains'}))})",
        )
    if relation in MACHINE_EDGE_STRUCTURAL:
        if _reviewed_structural_edge(
            c,
            relation=relation,
            src_ref_id=src_ref_id,
            dst_ref_id=dst_ref_id,
            meta=meta,
        ):
            # The policy's own unblock condition: a recorded review
            # approved this exact edge. The review row carries the
            # model and the why, so the evidence-pin/annotation/distance
            # rules below do not apply.
            return None
        raise BadInput(
            f"machine-edge-structural: a machine writer may not write "
            f"'{relation}' directly — structural edges from machines are "
            "proposals, not writes",
            next="the link verb door files the gardener-ledger proposal "
            'for you: create {"path": "<kind>/link", "id": "<id>", '
            '"target": "<target>", "rel": "<rel>", "meta": '
            '{"model": "<model>", "prompt_version": "<prompt_version>", '
            '"run_id": "<run_id>", "why": "<why>", "evidence": '
            '["pc<chunk id>"]}} — and it returns a proposal receipt for '
            "the judge to decide (gr723211)",
        )
    pins = _edge_evidence_pins(meta)
    if relation != "explains" and not pins:
        raise BadInput(
            "machine-edge-no-evidence: a machine edge names at least one "
            "evidence chunk in meta.evidence",
            next="set meta.evidence to a list of passage pins such as "
            "'pc<chunk id>' or 'wb<ref id>~<ord>'",
        )
    _require_machine_annotation(meta)
    for pin in pins:
        if (selector := _cache_evidence_selector(pin)) and not _cache_evidence_text(
            c, selector
        ):
            raise BadInput(
                f"machine-edge-no-evidence: {pin!r} is not a live readable cache passage",
                next="read the cached source and cite a live passage in meta.evidence",
            )
    if relation not in MACHINE_EDGE_STANCE:
        from precis.utils.eye_render import RECALL_MAX_DISTANCE

        dist = _card_cosine_distance(c, src_ref_id, dst_ref_id)
        if dist is not None and dist <= RECALL_MAX_DISTANCE:
            raise BadInput(
                f"machine-edge-co-retrievable: '{relation}' between two "
                f"refs {dist:.3f} card-cosine apart sits inside the "
                f"+recall floor ({RECALL_MAX_DISTANCE}) — the index "
                "co-retrieves the pair, so the stored edge adds nothing",
                next="only edges RAG cannot recompute are worth storing: "
                "a stance/provenance relation, or a pair past the +recall "
                "distance floor",
            )
    return None


#: The garden proposal ``detector`` label a door-filed structural edge
#: carries — it names the door, not a scanner: these proposals come from
#: the writer's own ``link`` call, never from a detector pass.
LINK_DOOR_DETECTOR = "link_door"


def _edge_proposal_key(src_ref_id: int, dst_ref_id: int, relation: str) -> str:
    """The dedup key a door-filed structural proposal carries — the
    ``relink`` action's ``kind:id:other`` shape plus the relation, so an
    ``instance-of`` question on a pair never folds into a pending
    ``specialises`` on the same pair (or the orphan detector's own key)."""
    return f"relink:ref:{src_ref_id}:{dst_ref_id}:{relation}"


def _cache_evidence_text(
    conn: Connection, selector: tuple[str, int, int]
) -> str | None:
    row = conn.execute(
        "SELECT c.text, cs.meta FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
        "JOIN cache_state cs ON cs.ref_id = r.ref_id "
        "WHERE r.kind = %s AND r.ref_id = %s AND c.ord = %s "
        "AND c.retired_at IS NULL AND r.retired_at IS NULL AND "
        + secret_fence("r", path="chunk_text"),
        selector,
    ).fetchone()
    return str(row[0]) if row and row[0] and not cache_body_notice(row[1])[0] else None


def _edge_evidence_text(store: Store, conn: Connection, handle: str) -> str | None:
    if selector := _cache_evidence_selector(handle):
        return _cache_evidence_text(conn, selector)
    resolved = store.resolve_handle(handle, conn=conn)
    if resolved is None or resolved.chunk_id is None:
        return None
    row = conn.execute(
        "SELECT c.text FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
        "WHERE c.chunk_id = %s AND c.retired_at IS NULL "
        "AND r.retired_at IS NULL AND " + secret_fence("r", path="chunk_text"),
        (resolved.chunk_id,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _evidence_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def link_door_evidence(
    store: Store, conn: Connection, evidence: dict[str, Any]
) -> dict[str, str] | None:
    """Read the current text only if every cited passage matches its pin."""
    pins = evidence.get("pins")
    shas = evidence.get("chunk_shas")
    if not isinstance(pins, list) or not pins or not isinstance(shas, dict):
        return None
    excerpts = {}
    for handle in pins:
        if not isinstance(handle, str):
            return None
        text = _edge_evidence_text(store, conn, handle)
        if text is None or shas.get(handle) != _evidence_sha(text):
            return None
        excerpts[handle] = text
    return excerpts


def _propose_machine_edge(
    store: LinksMixin,
    c: Connection,
    *,
    model: str | None,
    relation: str,
    src_ref_id: int,
    dst_ref_id: int,
    meta: dict[str, Any],
    set_by: str,
) -> Link | EdgeProposal:
    """File a machine structural edge to the garden ledger (gr723211,
    the 2026-11-19 ruling): the gated ``link`` call's evidence becomes a
    judge-reviewed ``relink`` proposal and the receipt, not a refusal,
    returns. The consumer's Opus review decides it; an approved verdict
    writes the edge through :func:`~precis.graph.garden.apply.apply_relink`
    — which re-verifies this proposal, both endpoint sha pins, liveness
    and the cycle check before its own gated write.

    Returns the existing :class:`Link` when the asked-for edge already
    exists (the desired state holds — the same no-op ``add_link``'s
    conflict path gives). Dedup is the ledger's own: a pending proposal
    for this edge answers ``filed=False``; a rejection on unchanged
    content keeps the key closed and the call is refused. The proposal
    is ref-level — a chunk-position structural call never reaches here
    (the door delegates it to ``add_link``'s standing refusal).
    """
    from precis.graph.garden.candidates import GardenCandidate
    from precis.graph.garden.proposals import (
        _parse_note,
        emit_proposal,
        resolve_proposal,
    )

    ledger = cast("Store", store)
    key = _edge_proposal_key(src_ref_id, dst_ref_id, relation)
    c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    # The asked-for edge already exists — the desired state holds.
    row = c.execute(
        f"SELECT {_LINK_SELECT_PROJ} {_LINK_SELECT_FROM} "
        "WHERE l.src_ref_id = %s AND l.dst_ref_id = %s AND l.relation = %s "
        "AND l.src_chunk_id IS NULL AND l.dst_chunk_id IS NULL",
        (src_ref_id, dst_ref_id, relation),
    ).fetchone()
    if row is not None:
        return _row_to_link(row)

    # The same "reason restates the endpoint" bar the write path runs.
    _check_reason_contribution(c, meta, src_ref_id=src_ref_id, dst_ref_id=dst_ref_id)

    rows = c.execute(
        "SELECT ref_id, kind, title, retired_at IS NULL, "
        "  precis_target_sha('ref', ref_id) "
        "FROM refs WHERE ref_id = ANY(%s)",
        ([src_ref_id, dst_ref_id],),
    ).fetchall()
    endpoints = {int(r[0]): r for r in rows}
    dead = [
        rid_
        for rid_ in (src_ref_id, dst_ref_id)
        if rid_ not in endpoints or not endpoints[rid_][3]
    ]
    if dead:
        raise BadInput(
            f"machine-edge-structural: endpoint ref {dead[0]} is missing "
            "or retired — a proposal on a dead node is noise",
            next="link only live refs",
        )
    s_title = str(endpoints[src_ref_id][2] or f"ref {src_ref_id}")
    d_title = str(endpoints[dst_ref_id][2] or f"ref {dst_ref_id}")
    shas = {str(rid_): str(r[4]) for rid_, r in endpoints.items() if r[4]}
    writer = {
        "model": str(meta.get("model") or ""),
        "prompt_version": str(meta.get("prompt_version") or ""),
        "run_id": str(meta.get("run_id") or ""),
        "set_by": set_by,
    }
    pins = _edge_evidence_pins(meta)
    chunk_shas = {}
    for handle in pins:
        passage = _edge_evidence_text(ledger, c, handle)
        if passage is None:
            raise BadInput(
                f"machine-edge-structural: evidence {handle!r} is not a live readable chunk",
                next="cite a live passage in meta.evidence",
            )
        chunk_shas[handle] = _evidence_sha(passage)

    for rev in ledger.reviews_for("ref", src_ref_id, conn=c):
        previous = _parse_note(rev.note)
        if previous is None or previous.get("key") != key:
            continue
        if rev.verdict == "proposed":
            if (
                rev.current
                and (previous.get("payload") or {}).get("shas") == shas
                and link_door_evidence(ledger, c, previous.get("evidence") or {})
                is not None
            ):
                return EdgeProposal(
                    review_id=int(rev.review_id),
                    src_ref_id=src_ref_id,
                    dst_ref_id=dst_ref_id,
                    relation=relation,
                    filed=False,
                )
            resolve_proposal(
                ledger,
                int(rev.review_id),
                actor="graph-garden",
                verdict="rejected",
                extra={"reason": "stale", "retryable": True},
                conn=c,
            )
        break

    evidence: dict[str, Any] = {
        "pins": pins,
        "chunk_shas": chunk_shas,
        "writer": writer,
    }
    if meta.get("reason"):
        evidence["reason"] = meta["reason"]

    rid = emit_proposal(
        cast("Store", store),
        GardenCandidate(
            detector=LINK_DOOR_DETECTOR,
            action="relink",
            target_kind="ref",
            target_id=src_ref_id,
            other_id=dst_ref_id,
            title=f"{relation}: {s_title} → {d_title}",
            evidence=evidence,
            payload={
                "child": src_ref_id,
                "parent": dst_ref_id,
                "relation": relation,
                "shas": shas,
            },
        ),
        rationale=str(meta.get("why") or ""),
        model=model,
        key=key,
        conn=c,
    )
    if rid is None:
        raise BadInput(
            f"machine-edge-structural: '{relation}' {src_ref_id} → "
            f"{dst_ref_id} was already proposed and rejected on unchanged "
            "content — the judge's verdict closes the key",
            next="an edit to the source re-opens it; a different target or "
            "relation is a new question, not a retry",
        )
    return EdgeProposal(
        review_id=rid,
        src_ref_id=src_ref_id,
        dst_ref_id=dst_ref_id,
        relation=relation,
        filed=True,
    )


#: Stance relations a quest endpoint refuses outright — a quest relates to
#: a finding by ``serves`` (finding → quest) alone.
_QUEST_STANCE_FORBIDDEN: frozenset[str] = frozenset({"supports", "supported-by"})


def _touches_quest(c: Connection, src_ref_id: int, dst_ref_id: int) -> bool:
    """True iff either endpoint is a ``quest`` ref (kind lookup, live or
    retired — a retired endpoint is the caller's problem, not this rule's)."""
    rows = c.execute(
        "SELECT kind FROM refs WHERE ref_id = ANY(%s)",
        ([src_ref_id, dst_ref_id],),
    ).fetchall()
    return any(str(r[0]) == "quest" for r in rows)


def _both_claim_hubs(c: Connection, src_ref_id: int, dst_ref_id: int) -> bool:
    """True iff both endpoints are live ``TAPROOT:claim`` findings — the
    ``explains`` contract (lazy import: ``taproot.hub`` sits above the
    store layer)."""
    from precis.taproot.hub import _is_claim_hub

    return _is_claim_hub(src_ref_id, conn=c) and _is_claim_hub(dst_ref_id, conn=c)


class LinksMixin:
    """v2 link insert / remove / read with inverse-relation rewrite."""

    pool: ConnectionPool

    def links_missing_reason(
        self,
        *,
        relations: list[str] | None = None,
        include_structural: bool = False,
        src_kind: str | None = None,
        dst_kind: str | None = None,
        focus_ref_id: int | None = None,
        direction: str = "both",
        space: str | None = None,
        under: int | None = None,
        endpoint: str = "src",
        cursor: str | None = None,
        limit: int = 25,
        count_only: bool = False,
    ) -> dict[str, Any]:
        """Read missing rationales without touching suspect fingerprints.

        Stored edge IDs (not offsets) survive backfills and deletions. This
        is a live scan: newly committed higher IDs appear on later pages;
        lower IDs committed late require a fresh scan. Cursors bind filters,
        not row revisions, and remain usable after their edge is removed.
        Space/subtree constraints apply to the selected stored endpoint.
        Non-string reason payloads are unsupported review states, not missing.
        """
        restart = 'get {"path": "memory/get", "id": "/links"}'
        if direction not in ("out", "in", "both") or endpoint not in (
            "src",
            "dst",
            "either",
        ):
            raise BadInput("invalid direction or endpoint", next=restart)
        if not 1 <= limit <= 100:
            raise BadInput("limit must be 1..100", next=restart)
        if focus_ref_id is None and direction != "both":
            raise BadInput("direction requires a focus ref", next=restart)
        # Passive spellings select the same stored edge, never an inverse copy.
        rels = (
            sorted({canonical_relation(r) or r for r in relations})
            if relations is not None
            else None
        )
        signature = hashlib.sha256(
            json.dumps(
                [
                    rels,
                    include_structural,
                    src_kind,
                    dst_kind,
                    focus_ref_id,
                    direction,
                    space,
                    under,
                    endpoint,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()[:16]
        after = 0
        if cursor is not None:
            match = (
                re.fullmatch(r"missing:([0-9a-f]{16}):([0-9]{1,19})", cursor)
                if isinstance(cursor, str)
                else None
            )
            if (
                match is None
                or match[1] != signature
                or int(match[2]) > 9223372036854775807
            ):
                raise BadInput("malformed or stale missing-reason cursor", next=restart)
            after = int(match[2])
        clauses = ["l.relation <> 'considered'"]
        params: list[Any] = []
        for key in ("reason", "why"):
            clauses.append(
                f"(l.meta->'{key}' IS NULL OR l.meta->'{key}' = 'null'::jsonb "
                f"OR (jsonb_typeof(l.meta->'{key}') = 'string' "
                f"AND l.meta->>'{key}' !~ '[^[:space:]]'))"
            )
        if not include_structural:
            from precis.store.types import _INVERSE_RELATIONS
            from precis.taproot.eligibility import STRUCTURAL_RELATIONS

            structural = STRUCTURAL_RELATIONS | {
                inverse
                for relation, inverse in _INVERSE_RELATIONS.items()
                if relation in STRUCTURAL_RELATIONS
            }
            clauses += [
                "NOT (l.relation = ANY(%s))",
                "NOT (l.set_by = 'system' AND (l.meta ? 'via' OR l.meta ? 'why'))",
            ]
            params.append(sorted(structural))
        if rels is not None:
            clauses.append("l.relation = ANY(%s)")
            params.append(rels)
        for alias, kind in (("s", src_kind), ("d", dst_kind)):
            if kind is not None:
                clauses.append(f"{alias}.kind = %s")
                params.append(kind)
        if focus_ref_id is not None:
            sides = (
                ["src"]
                if direction == "out"
                else ["dst"]
                if direction == "in"
                else ["src", "dst"]
            )
            clauses.append(
                "(" + " OR ".join(f"l.{side}_ref_id = %s" for side in sides) + ")"
            )
            params.extend([focus_ref_id] * len(sides))
        sides = ["src", "dst"] if endpoint == "either" else [endpoint]
        endpoint_predicates: list[str] = []
        endpoint_params: list[Any] = []
        if space is not None:
            endpoint_predicates.append(
                "EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                "WHERE rt.ref_id = l.{side}_ref_id AND t.namespace = 'SPACE' AND t.value = %s)"
            )
            endpoint_params.append(space)
        if under is not None:
            endpoint_predicates.append(
                "l.{side}_ref_id IN (WITH RECURSIVE subtree(id) AS "
                "(SELECT %s::bigint UNION SELECT x.src_ref_id FROM links x "
                "JOIN subtree p ON x.dst_ref_id = p.id WHERE x.relation = 'part-of') "
                "SELECT id FROM subtree)"
            )
            endpoint_params.append(under)
        if endpoint_predicates:
            clauses.append(
                "("
                + " OR ".join(
                    "("
                    + " AND ".join(p.format(side=side) for p in endpoint_predicates)
                    + ")"
                    for side in sides
                )
                + ")"
            )
            params.extend(endpoint_params * len(sides))
        base = (
            " FROM links l JOIN refs s ON s.ref_id = l.src_ref_id JOIN refs d ON d.ref_id = l.dst_ref_id WHERE "
            + " AND ".join(clauses)
        )
        with self.pool.connection() as conn:
            total_row = conn.execute("SELECT count(*)" + base, params).fetchone()
            total = int(total_row[0]) if total_row else 0
            if count_only:
                return {"rows": [], "total": total, "next_cursor": None, "done": True}
            records = conn.execute(
                "SELECT l.link_id, l.src_ref_id, s.kind, l.dst_ref_id, d.kind, "
                "l.relation, l.src_chunk_id, l.dst_chunk_id, l.set_by, "
                "precis_link_sha_of(l), left(s.title, 120), left(d.title, 120)"
                + base
                + " AND l.link_id > %s ORDER BY l.link_id LIMIT %s",
                [*params, after, limit + 1],
            ).fetchall()
        keys = (
            "link_id",
            "src",
            "src_kind",
            "dst",
            "dst_kind",
            "relation",
            "src_chunk_id",
            "dst_chunk_id",
            "set_by",
            "rev",
            "src_title",
            "dst_title",
        )
        rows = [
            dict(zip(keys, row, strict=True), reason_state="missing")
            for row in records[:limit]
        ]
        done = len(records) <= limit
        return {
            "rows": rows,
            "total": total,
            "done": done,
            "next_cursor": None
            if done
            else f"missing:{signature}:{rows[-1]['link_id']}",
        }

    # Provided by ArgumentGraphMixin. Called after a retraction / concern
    # edge is added or removed so the argument-graph STALE: flag stays a
    # pure function of current graph reachability.
    argument_ripple_retraction: Any
    # Provided by ConsiderationMixin — appends one judgment row for a
    # ``considered`` edge write inside the same transaction.
    record_consideration: Any
    # Provided by ConsiderationMixin — stamps ``withdrawn_at`` on a
    # pair's judgment rows when a door deletes its ``considered`` edge,
    # so a deliberate withdrawal differs from a chunk-cascade edge loss.
    withdraw_considerations: Any
    withdraw_consideration_pair: Any
    # Provided by ConsiderationMixin — re-points the ``considered``
    # judgment ledger onto the canonical refs and resolves each merged
    # pair's current verdict (``migrate_links``'s post-delete pass).
    migrate_considerations: Any
    # Provided by GroundingsMixin — endpoint groundings for the
    # slice-2b definition-only link-time refusal.
    grounding_set: Any

    def valid_relations(self, *, refresh: bool = False) -> frozenset[str]:
        """All relation slugs registered in the ``relations`` table.

        ``links.relation`` has an FK to ``relations(slug)``, so this
        table is the authoritative link vocabulary: a plugin kind seeds
        its own relations here in its migration (as it must for the FK).
        The handler-layer pre-flight check
        (:func:`precis.utils.link_tag_ops.validate_relation`)
        consults this set so a plugin relation is accepted without a
        core edit to the ``Relation`` literal — the literal stays the
        static typo-safety hint for the built-ins.

        Cached for the process lifetime: the vocabulary is static once
        migrations have run. ``refresh=True`` re-reads — used on a
        validation *miss* so a relation registered mid-process (a test,
        or a plugin migrated after the store opened) is still picked up
        before the caller rejects. The cache lives in ``__dict__`` (via
        ``getattr``) rather than a class annotation so a dataclass
        ``Store`` doesn't turn it into a field.
        """
        cached = getattr(self, "_valid_relations_cache", None)
        if cached is None or refresh:
            with self.pool.connection() as c:
                rows = c.execute("SELECT slug FROM relations").fetchall()
            cached = frozenset(str(r[0]) for r in rows)
            self._valid_relations_cache = cached
        return cached

    def inverse_relation(
        self,
        relation: str | None,
        *,
        refresh: bool = False,
        conn: Connection | None = None,
    ) -> str | None:
        """The inverse slug of ``relation`` from the ``relations`` table, or None.

        The authoritative source (gripe 160213): the ``relations.inverse_slug``
        column, seeded per-relation in each migration — **including plugin
        relations**, which the old static ``_INVERSE_RELATIONS`` dict in
        ``store/types.py`` did not know, so an asymmetric plugin relation never
        auto-mirrored on the :meth:`links_for` read filter. Cached for the
        process lifetime exactly like :meth:`valid_relations` (same ``__dict__``
        pattern, first-call load, ``refresh=True`` to re-read); the vocabulary
        is static once migrations have run, and plugin migrations run at startup
        before any link read. Every relation is a key (value ``None`` when it has
        no inverse), so an inverse-less relation never re-queries.
        """
        if relation is None:
            return None
        cached = getattr(self, "_inverse_relations_cache", None)
        if cached is None or refresh:
            sql = "SELECT slug, inverse_slug FROM relations"
            if conn is not None:
                rows = conn.execute(sql).fetchall()
            else:
                with self.pool.connection() as c:
                    rows = c.execute(sql).fetchall()
            cached = {
                str(r[0]): (str(r[1]) if r[1] is not None else None) for r in rows
            }
            self._inverse_relations_cache = cached
        return cached.get(relation)

    def relation_constraints(
        self, *, refresh: bool = False, conn: Connection | None = None
    ) -> dict[str, RelationConstraint]:
        """Every registered relation's constraint columns (migration 0180),
        keyed by slug — the data :func:`precis.utils.link_tag_ops.
        check_relation_constraints` enforces at the link doors.

        One read per store, cached exactly like :meth:`valid_relations`
        (same ``__dict__`` pattern; ``refresh=True`` re-reads; ``conn`` runs a cold
        read on the caller's connection). A slug absent
        from the map (registered after the cache loaded) is unconstrained.
        """
        cached = getattr(self, "_relation_constraints_cache", None)
        if cached is None or refresh:
            sql = (
                "SELECT slug, inverse_slug, description, domain_kinds, "
                "range_kinds, functional, transitive, acyclic FROM relations"
            )
            if conn is not None:
                rows = conn.execute(sql).fetchall()
            else:
                with self.pool.connection() as c:
                    rows = c.execute(sql).fetchall()
            cached = {
                str(r[0]): RelationConstraint(
                    slug=str(r[0]),
                    inverse_slug=str(r[1]) if r[1] is not None else None,
                    description=str(r[2] or ""),
                    domain_kinds=frozenset(r[3]) if r[3] is not None else None,
                    range_kinds=frozenset(r[4]) if r[4] is not None else None,
                    functional=bool(r[5]),
                    transitive=bool(r[6]),
                    acyclic=bool(r[7]),
                )
                for r in rows
            }
            self._relation_constraints_cache = cached
        return cached

    def ancestors(
        self,
        relation: str,
        ref_id: int,
        max_depth: int = _ANCESTOR_MAX_DEPTH,
        *,
        conn: Connection | None = None,
    ) -> set[int]:
        """Refs that reach ``ref_id`` by following ``relation`` edges
        (``x`` such that ``x -relation-> ... -relation-> ref_id``), ``ref_id``
        itself included only when a cycle leads back to it.

        An edge is read in either stored direction: a ``relation`` row
        ``s -> d``, or a row of the relation's inverse slug ``d -> s``
        (``contains`` / ``part-of``), so the walk does not care which side a
        writer used. Chunk-level endpoints collapse to their refs. The walk
        is depth-capped at ``max_depth`` so a pre-existing cycle terminates.

        ``conn`` runs the walk on the caller's connection, so edges written
        earlier in the caller's still-open transaction are visible (and no
        second pool connection is taken while the caller holds one).

        The one closure helper: ``acyclic`` enforcement
        (:func:`~precis.utils.link_tag_ops.check_relation_constraints`)
        and :meth:`~precis.store._component_ops.ComponentMixin.component_would_cycle`
        both call it, and later readers (taxon ``view='path'``, quest
        reweight) should too rather than roll their own CTE.

        Revisit when ``contains`` grows (deep se/BOM assembly trees): every
        add-mode link on an acyclic relation runs this walk, so its cost
        and the depth cap are the first things to measure there.
        """
        inverse = self.inverse_relation(relation, conn=conn)
        sql = """
        WITH RECURSIVE e(src, dst) AS (
          SELECT src_ref_id, dst_ref_id FROM links WHERE relation = %(rel)s
          UNION ALL
          SELECT dst_ref_id, src_ref_id FROM links WHERE relation = %(inv)s
        ),
        anc(ref_id, depth) AS (
          SELECT %(start)s::bigint, 0
          UNION
          SELECT e.src, a.depth + 1 FROM e JOIN anc a ON e.dst = a.ref_id
           WHERE a.depth < %(max)s
        )
        SELECT DISTINCT ref_id FROM anc WHERE depth > 0
        """
        params = {"rel": relation, "inv": inverse, "start": ref_id, "max": max_depth}
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.pool.connection() as c:
                rows = c.execute(sql, params).fetchall()
        return {int(r[0]) for r in rows}

    def functional_conflict(
        self,
        relation: str,
        dst_ref_id: int,
        *,
        exclude_src_ref_id: int | None = None,
        conn: Connection | None = None,
    ) -> int | None:
        """The live ref already holding the ``functional`` slot on
        ``dst_ref_id`` for ``relation``, or ``None`` when the slot is free.

        ``draft-of`` is ``draft -> project``: the 1:1 rule is "a project has
        at most one draft", so the *target* is the owner and a second live
        source is the conflict. Rows of the relation's inverse slug
        (``has-draft``, ``project -> draft``) count too. A retired
        counterpart does not hold the slot; ``exclude_src_ref_id`` lets a
        re-link of the very edge already there through. One query shared by
        the link validator and ``create_draft`` / ``fork_draft``.
        """
        inverse = self.inverse_relation(relation, conn=conn)
        sql = """
        SELECT cand FROM (
          SELECT l.src_ref_id AS cand FROM links l
           WHERE l.relation = %(rel)s AND l.dst_ref_id = %(dst)s
          UNION ALL
          SELECT l.dst_ref_id FROM links l
           WHERE l.relation = %(inv)s AND l.src_ref_id = %(dst)s
        ) x
        JOIN refs r ON r.ref_id = x.cand AND r.retired_at IS NULL
        WHERE x.cand IS DISTINCT FROM %(excl)s::bigint
        ORDER BY x.cand LIMIT 1
        """
        params = {
            "rel": relation,
            "inv": inverse,
            "dst": dst_ref_id,
            "excl": exclude_src_ref_id,
        }
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with self.pool.connection() as c:
                row = c.execute(sql, params).fetchone()
        return int(row[0]) if row is not None else None

    def add_link(
        self,
        *,
        src_ref_id: int,
        dst_ref_id: int,
        relation: Relation = "related-to",
        src_pos: int | None = None,
        dst_pos: int | None = None,
        set_by: ActorSlug = "agent",
        meta: dict[str, Any] | None = None,
        merge_meta: bool = False,
        preserve_fingerprint: bool = False,
        conn: Connection | None = None,
    ) -> Link:
        """Insert a link row, idempotent on the unique tuple.

        v2 ``UNIQUE (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id,
        relation) NULLS NOT DISTINCT`` preserves the v1 dedup invariant:
        re-inserting the same edge is a no-op via
        ``ON CONFLICT ... DO UPDATE SET set_by = links.set_by``, the
        same no-op-update trick used elsewhere so RETURNING fires on
        both insert and conflict paths.

        ``merge_meta=True`` additionally merges ``meta`` into the
        existing row's on a conflict (``links.meta || EXCLUDED.meta``)
        instead of leaving it untouched. **Opt-in** — default ``False``
        keeps today's behaviour byte-identical for every existing
        caller; flipping it globally would silently change conflict
        semantics for every other link-writing call site (cast_common,
        paper.acquire_reason, inbound_chase, draft, numeric_ref, …) from
        sticky-first-write to latest-wins-merge, which is out of scope
        for any one feature. A structure design's paper-provenance
        rationale note (gr161577) passes ``merge_meta=True`` so
        re-linking the same edge updates the note.

        Self-loop CHECK: same ref + same chunk endpoint (both NULL or
        both same chunk_id) is rejected by the schema; app-layer
        ``BadInput`` here so an agent mistake surfaces with a recovery
        hint rather than a psycopg ``CheckViolation``.

        One row per edge — asymmetric pairs (``cites`` / ``cited-by``)
        are NOT auto-mirrored, and a passive spelling is stored as the
        active row with the ends swapped (see :func:`_canonical_edge`). The "who cites me?" filter is handled
        at read time in :meth:`links_for`.

        Machine-edge write rule (graph-gardener-value slice 1): when the
        write context resolves to a machine writer (``trust_origin``
        ``generated``/``computed`` *and* a model identity), the write
        passes :func:`_machine_edge_admission` first — human-only
        relations, bare structural writes, missing evidence pins or
        writer annotation, and non-stance edges the index already
        co-retrieves are refused; ``explains`` between claim hubs routes
        through :func:`precis.taproot.hub.link_claims`. Human and
        agent-without-model writes are untouched.

        Edge validity (gr568170): when the *source* ref is a ``memory``,
        the write also stamps ``meta.asserted_fingerprint`` — the
        target's ``precis_target_sha`` at link time (the chunk's sha for
        a chunk-grounded dst). A re-link refreshes it; if the stored sha
        had drifted (the edge was suspect), the conflict path records
        the reviewed clear under ``suspect_cleared_by`` /
        ``suspect_cleared_at``. These keys are store-stamped only — a
        caller-supplied one is refused above.

        ``preserve_fingerprint=True`` marks the write as automatic
        synchronisation, not a reviewed re-link (the mention sync's
        re-add of a still-named target): the conflict path then leaves
        a stored fingerprint — and the suspect state it carries —
        untouched instead of refreshing it and stamping a clear nobody
        reviewed. A fresh INSERT still stamps the write-time sha.
        """

        relation, src_ref_id, dst_ref_id, src_pos, dst_pos = _canonical_edge(
            relation, src_ref_id, dst_ref_id, src_pos, dst_pos
        )
        if relation == "rejects":
            reason = (meta or {}).get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise BadInput(
                    "rejects requires a non-empty meta.reason",
                    next=(
                        'create {"path": "<kind>/link", "id": "<id>", '
                        '"target": "<target>", "rel": "rejects", '
                        '"meta": {"reason": "why this part was rejected"}}'
                    ),
                )

        if relation == "considered":
            # Verdict admission (me626852, gr662069): verdict/reason/depth
            # are required, stamped keys refused, checked_at normalised —
            # before any write, and before _do resolves the endpoints.
            from precis.store._consideration_ops import (
                validate_considered_meta,
            )

            meta = validate_considered_meta(meta)

        forged = _EDGE_VALIDITY_META_KEYS & (meta or {}).keys()
        if forged:
            raise BadInput(
                f"meta keys {sorted(forged)} are stamped by the link write "
                "itself (edge validity, gr568170)",
                next="drop them from meta= — re-linking an edge refreshes "
                "its asserted_fingerprint and records the clear",
            )

        # gr626896: the spelled-out marker canonicalises to '.' so every
        # read surface renders a period.
        if (meta or {}).get("reason") == "reviewed-obvious":
            meta = {**(meta or {}), "reason": LINK_REASON_OBVIOUS}

        is_dependency = relation in ("blocked-by", "blocks")

        def _do(c: Connection) -> Link:
            src_chunk_id = _resolve_chunk_id_for_link(c, src_ref_id, src_pos)
            dst_chunk_id = _resolve_chunk_id_for_link(c, dst_ref_id, dst_pos)

            # A reason that restates an endpoint's displayed text adds
            # nothing — refuse before any write (gr626896).
            _check_reason_contribution(
                c, meta, src_ref_id=src_ref_id, dst_ref_id=dst_ref_id
            )

            # Self-loop check: same ref + same chunk endpoint (both
            # NULL ⇒ ref-level self-loop; both same chunk_id ⇒
            # chunk-level self-loop). Dependencies use the trigger's
            # ref-level loop check and report its path.
            if (
                not is_dependency
                and src_ref_id == dst_ref_id
                and src_chunk_id == dst_chunk_id
            ):
                raise BadInput(
                    "cannot link a ref to itself at the same position",
                    next=(
                        "use different src_pos/dst_pos if linking chunks "
                        "within one ref, or pick a different target"
                    ),
                )

            # gr742735: a `represents`/`represented-by` edge (already
            # canonicalised above) may not home a card on a retired —
            # or mid-flight retiring — concept; the concept-row wait
            # pairs with `retire_ref`'s lock pass so the write either
            # beats the cascade into visibility or is refused.
            if relation == "represents":
                _refuse_retired_represents_concept(c, src_ref_id, dst_ref_id)

            # The garden_relink stamp is the apply door's own ledger —
            # a caller-supplied one (the `link` verb forwards meta= on
            # opted-in kinds) would fake the undo record and the gate
            # key, so outside the door it is refused outright.
            if (meta or {}).get(GARDEN_RELINK_META) is not None and not (
                _RELINK_DOOR.get()
            ):
                raise BadInput(
                    f"machine-edge-relink-stamp: meta.{GARDEN_RELINK_META} "
                    "is written by the relink apply door only",
                    next="apply a reviewed relink proposal through "
                    "precis.graph.garden.apply.apply_relink",
                )

            # A quest endpoint takes `serves` only — never a stance edge.
            # The 2026-09 norr-her agent writer filed ~960 backwards
            # quest→finding `supports` rows before this door existed
            # (re-pointed by scripts/_quest_supports_to_serves.py); the
            # check runs for every writer, not just machine edges, so a
            # hand/agent link gets the same refusal + pointer.
            if relation in _QUEST_STANCE_FORBIDDEN and _touches_quest(
                c, src_ref_id, dst_ref_id
            ):
                raise BadInput(
                    f"quest-supports-edge: '{relation}' never touches a "
                    f"quest ({src_ref_id} → {dst_ref_id}) — a quest is a "
                    "container, not evidence",
                    next=(
                        "a finding in a quest's service links with "
                        "rel='serves', finding → quest: "
                        'create {"path": "finding/link", "id": "fi<N>", "target": "qu<M>", "rel": "serves"}'
                    ),
                )

            # Machine-edge write rule (graph-gardener-value slice 1): the
            # one gate, inside this admission. A routed write (``explains``
            # between claim hubs → ``link_claims``) returns here instead
            # of the plain INSERT below. ``considered`` is exempt: the
            # verdict edge runs its own admission
            # (:func:`validate_considered_meta` — reason/depth/revision
            # pins) plus an append-only judgment row, which is exactly the
            # "what retrieval cannot recompute" record the gate exists to
            # protect; the generic evidence-pin/annotation contract does
            # not apply to a judgment ledger.
            if relation != "considered" and _machine_write_context() is not None:
                routed = _machine_edge_admission(
                    self,
                    c,
                    relation=relation,
                    src_ref_id=src_ref_id,
                    dst_ref_id=dst_ref_id,
                    src_chunk_id=src_chunk_id,
                    dst_chunk_id=dst_chunk_id,
                    meta=meta,
                    set_by=set_by,
                )
                if routed is not None:
                    return routed

            # Definition-only link-time refusal (graph-node-trust-state
            # slice 2b): an evidential edge grounded only in a definition
            # — its own groundings or a definition-only endpoint — is
            # refused before the INSERT, for every writer. The rule is the
            # edge's grounding, not who wrote it, so it sits beside (not
            # inside) the machine-edge gate, one door for all link
            # writers.
            from precis.taproot import eligibility

            if (
                eligibility.relation_class(relation)
                is eligibility.RelationClass.EVIDENTIAL
            ):
                edge_gs = eligibility.edge_groundings(relation, src_chunk_id, meta)
                use = eligibility.evidence_use(
                    relation,
                    edge_gs,
                    src_groundings=eligibility.node_groundings(
                        self.grounding_set("ref", src_ref_id, conn=c)
                    ),
                    dst_groundings=eligibility.node_groundings(
                        self.grounding_set("ref", dst_ref_id, conn=c)
                    ),
                )
                if not use.eligible:
                    raise BadInput(
                        eligibility.definition_only_message(
                            f"'{relation}' edge {src_ref_id} -> {dst_ref_id}"
                        ),
                        next="a definition supports structural navigation "
                        "only — attach a sourced or verified grounding "
                        "(pins on the endpoints' passage/finding) before "
                        "writing evidence on it",
                    )

            # Edge validity (gr568170): a memory-sourced edge records the
            # target's content sha at write time. The one SELECT doubles
            # as the source-kind gate — a non-memory src returns no row
            # and nothing is stamped.
            t_kind, t_id = (
                ("chunk", dst_chunk_id)
                if dst_chunk_id is not None
                else ("ref", dst_ref_id)
            )
            fp_row = c.execute(
                "SELECT precis_target_sha(%s, %s) "
                "FROM refs WHERE ref_id = %s AND kind = 'memory'",
                (t_kind, t_id, src_ref_id),
            ).fetchone()
            asserted_sha = fp_row[0] if fp_row else None

            ins_meta = dict(meta or {})
            if asserted_sha is not None:
                ins_meta[ASSERTED_FINGERPRINT_META] = asserted_sha
            strip_judgment = ""
            if relation == "considered":
                # Serialize the pair's judgment writes before any edge
                # write: concurrent verdicts at different chunk endpoints
                # hit no unique-index conflict, so without the pair lock
                # each side's supersede-DELETE (record_consideration)
                # could miss the other's uncommitted edge and both commit
                # live — a superseded not-useful would keep excluding
                # beside the newer verdict (review td662210).
                from precis.store._consideration_ops import (
                    CONSIDER_JUDGMENT_KEYS,
                    lock_consideration_pair,
                    stamp_considered,
                )

                lock_consideration_pair(c, src_ref_id, dst_ref_id)
                # The verdict edge pins both endpoint revisions it was
                # judged against (gr662069) — staleness is then a lazy
                # read, never a write back onto the edge.
                ins_meta = stamp_considered(
                    c,
                    src_ref_id=src_ref_id,
                    src_chunk_id=src_chunk_id,
                    dst_ref_id=dst_ref_id,
                    dst_chunk_id=dst_chunk_id,
                    meta=ins_meta,
                )
                # A re-judgment REPLACEs the judgment block: the conflict
                # path below strips the previous judgment's keys before
                # overlaying the new meta, so an optional key (passages,
                # actor/model/run/prompt) the new judgment omits is gone,
                # never silently retained from the earlier run.
                strip_judgment = "".join(
                    f" - '{key}'" for key in sorted(CONSIDER_JUDGMENT_KEYS)
                )
            kept_meta = f"(links.meta{strip_judgment})"
            # An explicit add claims an existing generated edge even when
            # no new edge metadata or fingerprint was supplied.
            promote_mention = (
                relation == "related-to"
                and not preserve_fingerprint
                and ins_meta.get("auto") != "mention"
            )
            if promote_mention:
                kept_meta = (
                    "CASE WHEN links.meta->>'auto' = 'mention' "
                    "THEN links.meta - 'auto' ELSE links.meta END"
                )

            extra_params: tuple[Any, ...] = ()
            if asserted_sha is not None and not preserve_fingerprint:
                # A re-link always refreshes the stored sha; caller meta
                # merges only under ``merge_meta`` (unchanged semantics).
                # When the stored sha had drifted the edge was suspect and
                # this reviewed re-link is the clear — record actor + UTC.
                # A re-judged ``considered`` edge is the same shape: the
                # latest verdict's stamped meta replaces the verdict keys.
                conflict_meta = (
                    dict(ins_meta) if (merge_meta or relation == "considered") else {}
                )
                conflict_meta[ASSERTED_FINGERPRINT_META] = asserted_sha
                meta_clause = (
                    f", meta = {kept_meta} || %s || CASE WHEN "
                    f"links.meta ? '{ASSERTED_FINGERPRINT_META}' AND "
                    f"links.meta->>'{ASSERTED_FINGERPRINT_META}' "
                    "IS DISTINCT FROM %s THEN "
                    f"jsonb_build_object('{SUSPECT_CLEARED_BY_META}', %s::text, "
                    f"'{SUSPECT_CLEARED_AT_META}', %s::text) "
                    "ELSE '{}'::jsonb END"
                )
                extra_params = (
                    Jsonb(conflict_meta),
                    asserted_sha,
                    set_by,
                    datetime.now(UTC).isoformat(),
                )
            elif merge_meta or relation == "considered":
                # ``considered`` always merges on conflict: one edge per
                # (scope, source) pair carries the LATEST verdict block;
                # the per-judgment history lives in `considerations`.
                meta_clause = f", meta = {kept_meta} || EXCLUDED.meta"
                if preserve_fingerprint:
                    # ``EXCLUDED.meta`` carries the fresh stamp for the
                    # INSERT path; the merge must not let it move a
                    # stored fingerprint either.
                    meta_clause = (
                        f", meta = {kept_meta} || (EXCLUDED.meta - "
                        f"'{ASSERTED_FINGERPRINT_META}')"
                    )
            elif promote_mention:
                meta_clause = f", meta = {kept_meta}"
            else:
                meta_clause = ""
            sql = (
                "INSERT INTO links "
                "  (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, "
                "   relation, set_by, meta) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT "
                "  (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation) "
                f"DO UPDATE SET set_by = links.set_by{meta_clause} "
                "RETURNING link_id"
            )
            try:
                # Recover from a cycle refusal before reading the witness refs.
                with c.transaction() if is_dependency else nullcontext():
                    row = c.execute(
                        sql,
                        (
                            src_ref_id,
                            src_chunk_id,
                            dst_ref_id,
                            dst_chunk_id,
                            relation,
                            set_by,
                            Jsonb(ins_meta),
                            *extra_params,
                        ),
                    ).fetchone()
            except CheckViolation as exc:
                if exc.diag.constraint_name != "links_blocked_by_acyclic":
                    raise
                path = json.loads(exc.diag.message_detail or "[]")
                raise _blocked_by_cycle_error(c, path) from None
            except ForeignKeyViolation as exc:
                # gr250037 — a raw FK violation here would otherwise
                # escape as ``[error:Internal] ... ForeignKeyViolation``
                # (dispatch's generic exception fallback). Translate to
                # the clean ``BadInput`` naming the actual gap; see
                # :func:`_reraise_link_fk_violation`.
                raise _reraise_link_fk_violation(
                    exc,
                    relation=relation,
                    src_ref_id=src_ref_id,
                    dst_ref_id=dst_ref_id,
                ) from exc
            assert row is not None, (
                "links INSERT returned no row — schema invariant violated"
            )
            link_id = int(row[0])

            if relation == "considered":
                # Append-only judgment history (gr662069): one row per
                # judgment, so canonical-identity dedup on the edge never
                # collapses two runs' verdicts.
                self.record_consideration(
                    c,
                    link_id=link_id,
                    src_ref_id=src_ref_id,
                    src_chunk_id=src_chunk_id,
                    dst_ref_id=dst_ref_id,
                    dst_chunk_id=dst_chunk_id,
                    meta=ins_meta,
                    set_by=set_by,
                )

            # Re-SELECT through the standard projection so the
            # returned Link carries the LEFT-JOIN-translated pos
            # fields (ord values, not chunk_id ints).
            fetched = c.execute(
                f"SELECT {_LINK_SELECT_PROJ} {_LINK_SELECT_FROM} WHERE l.link_id = %s",
                (link_id,),
            ).fetchone()
            assert fetched is not None

            # Argument-graph retraction push hook (build order
            # step 4) — a link-write hook, not a background sweep. Runs
            # inside the same connection/transaction as the INSERT above so
            # the STALE: recompute is atomic with the edge that triggered
            # it. Cheap no-op for the overwhelming majority of links
            # (anything but the 4 retraction/concern relation forms).
            distrusted = retracted_endpoint(relation, src_ref_id, dst_ref_id)
            if distrusted is not None:
                self.argument_ripple_retraction(c, distrusted)

            return _row_to_link(fetched)

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def add_link_or_propose(
        self,
        *,
        src_ref_id: int,
        dst_ref_id: int,
        relation: Relation = "related-to",
        src_pos: int | None = None,
        dst_pos: int | None = None,
        set_by: ActorSlug = "agent",
        meta: dict[str, Any] | None = None,
        merge_meta: bool = False,
        preserve_fingerprint: bool = False,
        conn: Connection | None = None,
    ) -> Link | EdgeProposal:
        """The writer-facing edge door — ``add_link`` plus the ruled
        machine-proposal outcome (gr723211, Reto 2026-11-19).

        Same contract as :meth:`add_link`, with one extra result: under a
        machine write context (:func:`_machine_write_context` — a
        ``generated``/``computed`` origin carrying a model identity), a
        ref-level *structural* edge carrying the full machine evidence
        contract — ``meta.evidence`` passage pins plus the
        :data:`MACHINE_EDGE_META_KEYS` annotation — is neither written
        nor refused. It is filed to the garden ledger as a
        judge-reviewed ``relink`` proposal and an :class:`EdgeProposal`
        receipt returns naming the pending ``reviews`` row. The garden
        consumer's review decides it; an approval writes the edge through
        the reviewed relink door
        (:func:`precis.graph.garden.apply.apply_relink`), a rejection
        keeps the proposal key closed while the source is unchanged.

        Everything else delegates to :meth:`add_link` unchanged:

        - a machine structural call missing the evidence contract —
          refused ``machine-edge-structural`` as before;
        - a structural call at a chunk position (``src_pos``/``dst_pos``)
          — proposals are ref-level, so the standing refusal;
        - the relink apply door's ``meta.garden_relink`` stamp — the
          gate inside ``add_link`` itself admits or refuses it;
        - every non-structural write and every non-machine context.

        The ``link()`` verb doors (:meth:`apply_link_ops`,
        ``NumericRefHandler._link``) call this so the caller reads a
        proposal receipt instead of a refusal; internal doors that only
        repoint edges keep ``add_link``. ``merge_meta`` /
        ``preserve_fingerprint`` ride through to the write path — on the
        proposal path no edge row is written, so both are no-ops.
        """
        rel_c, s_c, d_c, sp_c, dp_c = _canonical_edge(
            relation, src_ref_id, dst_ref_id, src_pos, dst_pos
        )
        ctx = _machine_write_context()
        if (
            ctx is not None
            and rel_c in MACHINE_EDGE_STRUCTURAL
            and sp_c is None
            and dp_c is None
            and s_c != d_c
            and not _RELINK_DOOR.get()
            and isinstance(meta, dict)
            and meta.get(GARDEN_RELINK_META) is None
            and _edge_evidence_pins(meta)
            and not [
                key
                for key in MACHINE_EDGE_META_KEYS
                if not str(meta.get(key) or "").strip()
            ]
        ):

            def _propose(c: Connection) -> Link | EdgeProposal:
                return _propose_machine_edge(
                    self,
                    c,
                    model=ctx.model,
                    relation=str(rel_c),
                    src_ref_id=s_c,
                    dst_ref_id=d_c,
                    meta=meta,
                    set_by=str(set_by),
                )

            if conn is not None:
                with conn.transaction():
                    return _propose(conn)
            with self.pool.connection() as c, c.transaction():
                return _propose(c)
        return self.add_link(
            src_ref_id=src_ref_id,
            dst_ref_id=dst_ref_id,
            relation=relation,
            src_pos=src_pos,
            dst_pos=dst_pos,
            set_by=set_by,
            meta=meta,
            merge_meta=merge_meta,
            preserve_fingerprint=preserve_fingerprint,
            conn=conn,
        )

    def remove_link(
        self,
        *,
        src_ref_id: int,
        dst_ref_id: int,
        relation: Relation | None = None,
        src_pos: int | None = None,
        dst_pos: int | None = None,
        conn: Connection | None = None,
    ) -> int:
        """Remove links matching ``(src, dst, [chunk pair, [relation]])``.

        ``relation=None`` removes **all** links between the given
        endpoints regardless of relation. Returns the number of
        rows deleted; missing links are a silent no-op.

        Uses ``IS NOT DISTINCT FROM`` for the chunk_id predicates so
        ``None`` ↔ NULL matching aligns with the UNIQUE NULLS NOT
        DISTINCT semantics on the index.

        A passive ``relation`` (``served-by``, ``cited-by``, ...) removes
        the canonical active edge with the ends swapped (see
        :func:`_canonical_edge`).
        """
        if relation is not None:
            relation, src_ref_id, dst_ref_id, src_pos, dst_pos = _canonical_edge(
                relation, src_ref_id, dst_ref_id, src_pos, dst_pos
            )

        def _do(c: Connection) -> int:
            src_chunk_id = _resolve_chunk_id_for_link(c, src_ref_id, src_pos)
            dst_chunk_id = _resolve_chunk_id_for_link(c, dst_ref_id, dst_pos)
            clauses = [
                "src_ref_id = %s",
                "src_chunk_id IS NOT DISTINCT FROM %s",
                "dst_ref_id = %s",
                "dst_chunk_id IS NOT DISTINCT FROM %s",
            ]
            params: list[Any] = [
                src_ref_id,
                src_chunk_id,
                dst_ref_id,
                dst_chunk_id,
            ]
            if relation is not None:
                clauses.append("relation = %s")
                params.append(relation)
            # RETURNING feeds the ``considered`` withdrawal stamp: an
            # explicit door delete marks the pair's judgments withdrawn
            # (review td662210) — unlike a chunk-cascade edge loss, which
            # no door sees and which therefore stays 'edge-lost' in the
            # reconsider queue.
            sql = (
                f"DELETE FROM links WHERE {' AND '.join(clauses)} "
                "RETURNING src_ref_id, src_chunk_id, dst_ref_id, "
                "dst_chunk_id, relation"
            )
            deleted = c.execute(sql, params).fetchall()
            n = len(deleted)
            withdrawn = [r[:4] for r in deleted if r[4] == "considered"]
            if withdrawn:
                self.withdraw_considerations(c, withdrawn)
            elif relation in (None, "considered"):
                # No live edge matched (e.g. a chunk cascade already took
                # it): the pair's orphan judgment is still withdrawable.
                self.withdraw_consideration_pair(c, src_ref_id, dst_ref_id)

            # Argument-graph retraction push hook, remove side (the argument graph
            # §5/R5: "every retraction-edge add *or* remove reruns the
            # bounded walk"). Only fires when the caller named the exact
            # relation removed (the common ``unlink(rel=...)`` shape) — a
            # wildcard ``relation=None`` removal doesn't tell us which
            # relation(s) it deleted, so it's out of scope for the hook.
            if n and relation is not None:
                distrusted = retracted_endpoint(relation, src_ref_id, dst_ref_id)
                if distrusted is not None:
                    self.argument_ripple_retraction(c, distrusted)

            return n

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def links_for(
        self,
        ref_id: int,
        *,
        direction: Literal["out", "in", "both"] = "both",
        relation: Relation | None = None,
    ) -> list[Link]:
        """Fetch links touching ``ref_id``.

        Inverse-relation rewrite carries over unchanged from v1:
        ``relation='cited-by'`` matches ``cited-by`` rows (legacy:
        ``add_link`` now stores ``cites``) on this ref's side OR
        ``cites`` rows on the opposite side, so the rewrite is the way
        to surface "who cites me?" links.
        """
        # Inverse from the DB `relations.inverse_slug` (gripe 160213), so a
        # plugin relation's inverse mirrors on read too — not just the built-ins
        # the old static `_INVERSE_RELATIONS` dict knew.
        inverse = self.inverse_relation(relation)

        def _direction_clause(direction_: str) -> tuple[str, list[Any]]:
            if direction_ == "out":
                return "l.src_ref_id = %s", [ref_id]
            if direction_ == "in":
                return "l.dst_ref_id = %s", [ref_id]
            return (
                "(l.src_ref_id = %s OR l.dst_ref_id = %s)",
                [ref_id, ref_id],
            )

        clauses: list[str] = []
        params: list[Any] = []

        if inverse is None:
            d_clause, d_params = _direction_clause(direction)
            clauses.append(d_clause)
            params.extend(d_params)
            if relation is not None:
                clauses.append("l.relation = %s")
                params.append(relation)
        else:
            opposite_dir = {"out": "in", "in": "out", "both": "both"}[direction]
            d_left, p_left = _direction_clause(direction)
            d_right, p_right = _direction_clause(opposite_dir)
            clauses.append(
                f"(({d_left} AND l.relation = %s) OR ({d_right} AND l.relation = %s))"
            )
            params.extend([*p_left, relation, *p_right, inverse])

        clauses.append(link_fence(path="links_for"))
        sql = (
            f"SELECT {_LINK_SELECT_PROJ} {_LINK_SELECT_FROM} "
            f"WHERE {' AND '.join(clauses)} "
            # link_id tie-break: created_at alone is nondeterministic for
            # links minted in one transaction (now() is txn-frozen), which
            # shuffles every capped-window consumer (e.g. quest gaps'
            # _GAPS_TAG_MAX_STRUCTURES slice) under parallel load.
            "ORDER BY l.created_at ASC, l.link_id ASC"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        # Dedupe by link_id — under inverse rewrite + direction='both'
        # a row could match both halves of the OR; cheap defensive
        # dedupe.
        seen: set[int] = set()
        out: list[Link] = []
        for r in rows:
            link_id = r[0]
            if link_id in seen:
                continue
            seen.add(link_id)
            out.append(_row_to_link(r))
        return out

    def supersede_targets_bulk(self, ref_ids: list[int]) -> dict[int, int]:
        """``{superseded_ref_id: live_upgrade_target}`` for any of ``ref_ids``
        that a ``supersedes`` chain points away from (gr690851).

        One recursive-CTE query for the whole input set — the preprint→
        published upgrade resolves cite keys and the retraction walk through
        this map, and both walk *batches* of supporters, so the alternative
        (one :meth:`links_for` per ref) would re-introduce the per-hub N+1
        the batch cite-key map exists to kill. The walk follows
        ``published --supersedes--> preprint`` edges to the terminal *live*
        ref (chains collapse to one hop here, mirroring
        :func:`~precis.ingest.paper_hygiene.collapse_superseded_chains`);
        retired targets and ``depth >= _SUPERSEDE_MAX_DEPTH`` (cycle
        backstop) terminate a chain early — a partial answer beats an
        infinite one, and the acyclic constraint makes the case unreachable
        anyway. Refs with no incoming ``supersedes`` edge are absent from
        the result (callers treat absence as "resolves to itself")."""
        ids = sorted({int(i) for i in ref_ids})
        if not ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"""
                WITH RECURSIVE walk(root_id, cur_id, depth) AS (
                  SELECT r.ref_id, r.ref_id, 0
                    FROM refs r
                   WHERE r.ref_id = ANY(%s)
                  UNION ALL
                  SELECT w.root_id, l.src_ref_id, w.depth + 1
                    FROM walk w
                    JOIN links l ON l.relation = 'supersedes'
                                AND l.dst_ref_id = w.cur_id
                                AND l.src_ref_id <> l.dst_ref_id
                    JOIN refs s ON s.ref_id = l.src_ref_id
                               AND s.retired_at IS NULL
                   WHERE w.depth < {_SUPERSEDE_MAX_DEPTH}
                )
                SELECT DISTINCT ON (root_id) root_id, cur_id
                  FROM walk
                 ORDER BY root_id, depth DESC
                """,
                (ids,),
            ).fetchall()
        return {int(root): int(cur) for root, cur in rows if int(cur) != int(root)}

    def serves_links_in_window(
        self,
        quest_id: int,
        since: datetime | None,
        until: datetime | None,
        *,
        kinds: tuple[str, ...] | list[str] | None = None,
    ) -> list[tuple[Link, Ref]]:
        """Inbound ``serves`` edges on ``quest_id`` whose ``links.created_at``
        falls in ``[since, until)`` (``until`` exclusive, either bound
        optional), each paired with its (live) serving ref — newest link
        first.

        The store read behind ``view='literature'`` (gr592952): the weekly
        "what literature arrived" report needs the arrival window on the
        EDGE (when the ref entered the quest's service), not the ref's own
        creation — a paper minted last year linked yesterday is an arrival
        too. ``kinds`` narrows the serving ref's kind (``paper`` /
        ``finding``); retired refs are skipped. The full set comes back —
        the handler pages the render.
        """
        clauses = ["l.dst_ref_id = %s", "l.relation = 'serves'", "r.retired_at IS NULL"]
        params: list[Any] = [quest_id]
        if kinds:
            clauses.append("r.kind = ANY(%s)")
            params.append(list(kinds))
        if since is not None:
            clauses.append("l.created_at >= %s")
            params.append(since)
        if until is not None:
            clauses.append("l.created_at < %s")
            params.append(until)
        sql = (
            f"SELECT {_LINK_SELECT_PROJ}, {_REFS_COLS_ALIASED} "
            f"{_LINK_SELECT_FROM} JOIN refs r ON r.ref_id = l.src_ref_id "
            f"WHERE {' AND '.join(clauses)} "
            # link_id tie-break: created_at alone is nondeterministic for
            # links minted in one transaction (now() is txn-frozen) —
            # same reason as links_for's ORDER BY.
            "ORDER BY l.created_at DESC, l.link_id DESC"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        # The join projects the 11 link columns (mirroring
        # :data:`_LINK_SELECT_PROJ`) then the 33 ref columns
        # (:data:`_REFS_COLS_ALIASED`); slice per mapper's layout.
        return [(_row_to_link(r[:11]), _row_to_ref(r[11:])) for r in rows]

    def neighbourhood(
        self,
        kind: str,
        ref_id: int,
        *,
        depth: int = 1,
        rels: list[str] | None = None,
        kinds: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        trust: str | None = None,
        cap: int = 200,
        include_retired: bool = False,
        link_ids: bool = False,
        intra_edges: bool = False,
        viewer: str | object | None = _ACTING_VIEWER,
    ) -> dict[str, Any]:
        """The ref-level link neighbourhood of one ref, as plain data.

        Profile owner filter (gr490266): ``viewer`` is the web login the
        result is for — default the acting identity
        (:func:`precis.profiles.acting_login`); ``None`` = unidentified,
        no filter. Another owner's ``kind='profile'`` row is a missing
        focus (``NotFound``) and never a node, edge, tombstone or count —
        filtered in the SQL, so ``cap``/``counts``/hop 2 stay exact.

        Shape (shared by the web graph route and the agent walk)::

            {"focus": {kind, id, label, trust},
             "nodes": [{kind, id, label, state, trust}],
             "edges": [{src, dst, rel, dir, trust}],
             "counts": {rel: {kind: n}}, "truncated": bool,
             # depth=2 only:
             "counts2": {rel: {kind: n}}}

        Conventions:

        - ``src`` / ``dst`` are the computed handles
          (:func:`~precis.utils.handle_registry.try_format`, e.g. ``me4641``)
          — the form every agent-facing render already uses — falling back
          to ``"<kind>:<id>"`` for a kind with no handle code. Edge
          ``src``/``dst`` keep the *stored* direction; ``dir`` is that
          direction from the anchor's side (``out`` = anchor is ``src``).
        - ``rel`` is the stored relation for ``out`` edges and, for ``in``
          edges whose relation has an inverse slug, the inverse — exactly
          the rewrite :meth:`links_for` applies for ``relation='cited-by'``
          (``inverse_relation``, the ``relations.inverse_slug`` column), so
          "X cites focus" reads ``cited-by`` from the focus's side.
          ``rels=`` filters on that presented slug.
        - ``label`` = ref title (handle when blank). ``state`` = the ref's
          ``STATUS:`` tag value, else ``"live"``. Retired refs are never
          returned. ``trust`` on the focus, every node and every edge is
          that row's ``"<origin> · <confidence>"`` stamp (migration 0214,
          graph-node-trust-state slice 1) — display only, carried in the
          same statements (no extra round trip), and a different axis from
          the ``trust=`` finding-tier filter below.
        - ``since`` / ``until`` bound the *linked* ref's ``created_at``
          (inclusive / exclusive); ``kinds`` filters the linked ref's kind.
        - ``trust`` (``verified|signed|disputed|any``) applies to
          ``finding`` neighbours at hop 1 only, via the claim-hub posture
          read (``nanopub.overview.hub_rows``). The tier predicate is
          ``nanopub.overview.passes_trust`` — the one definition, shared
          with finding search (``handlers.finding``); it lives in nanopub
          because the store layer may not import handlers. A finding with
          no publish posture fails every tier but ``any``. Costs one extra
          round trip; hop 2 (counts) ignores it.
        - ``include_retired`` keeps retired far ends as tombstone rows
          (``retired: True`` on the node; they still count in ``counts``
          — a retired endpoint is still an edge's answer to "what touches
          this") and reports the focus's own ``state``/``retired``. The
          web outline view (``?view=outline``, gr486410) is the consumer;
          the default path is byte-identical to before.
        - ``link_ids`` adds ``link_id`` and the stored ``src_chunk_id`` /
          ``dst_chunk_id`` (nullable) to every edge, so parallel chunk
          links stay distinguishable — the graph JSON route's contract
          (td470556); off by default, same statement either way.
        - ``intra_edges`` also returns the links the anchored walk skips:
          edges between two kept hop-1 nodes and ref-level self-loops
          (``src_ref_id = dst_ref_id`` — the schema admits those only at
          chunk level). They carry ``dir`` ``"self"`` when ``src = dst``,
          ``"cross"`` otherwise, ``rel`` the stored slug; ``rels=``
          matches a stored slug or its inverse. An edge is eligible only
          when both endpoints are already in the returned set (the focus
          counts), so the owner/kind/date/trust filters and ``cap`` that
          admitted them apply unchanged — another owner's profile can
          never be an intra-edge endpoint (gr490266). Never counted in
          ``counts``. One extra round trip; the graph JSON route is the
          consumer (td470556).
        - ``cap`` bounds hop-1 nodes: when more exist the first ``cap``
          (newest links first) come back with ``truncated: True`` and
          ``counts`` still covering every matching edge.
        - ``depth=2`` adds the second hop over the (kept) hop-1 node set,
          excluding the focus and hop-1 nodes. If it has more than ``cap``
          edges it is reported as ``counts2`` only; otherwise its
          edges/nodes are also returned, tagged ``hop: 2``.

        Round trips: one for the focus, one (hop 1), one (hop 2) [+ one for
        ``trust``] [+ one for ``intra_edges``] [+ one on first call per
        process for the inverse map].
        """
        if depth not in (1, 2):
            raise BadInput(f"depth must be 1 or 2, got {depth!r}")
        trust_v = (trust or "").strip().lower() or None
        if trust_v is not None and trust_v not in FINDING_TRUST_TIERS:
            raise BadInput(
                f"unknown trust={trust!r}", options=list(FINDING_TRUST_TIERS)
            )
        if cap < 1:
            raise BadInput("cap must be >= 1")

        self.inverse_relation("cites")  # warm the cache
        inv_map: dict[str, str] = {
            s: i
            for s, i in getattr(self, "_inverse_relations_cache", {}).items()
            if i is not None
        }

        def _h(k: str, i: int) -> str:
            return handle_registry.try_format(k, i) or f"{k}:{i}"

        if viewer is _ACTING_VIEWER:
            from precis import profiles

            viewer_login = profiles.resolve_viewer(cast("Store", self), viewer)
        else:
            viewer_login = cast("str | None", viewer)

        def _run(
            conn: Connection,
            anchors: list[int],
            excl: list[int],
            limit: int | None,
        ) -> tuple[list[tuple[Any, ...]], dict[str, dict[str, int]]]:
            params = {
                "anchors": anchors,
                "excl": excl,
                "slugs": list(inv_map),
                "invs": list(inv_map.values()),
                "rels": list(rels) if rels is not None else None,
                "kinds": list(kinds) if kinds is not None else None,
                "since": since,
                "until": until,
                "lim": limit,
                "ret_ok": include_retired,
                "viewer": viewer_login,
            }
            data: list[tuple[Any, ...]] = []
            counts: dict[str, dict[str, int]] = {}
            # Row layout: (tag, anchor, far, dir, rel, kind, title, state,
            # n, retired, ftrust, ltrust, link_id, src_chunk, dst_chunk)
            nbh_sql = _NBH_SQL.replace(
                "/*SECRET_FAR*/ TRUE", secret_fence("r", path="neighbourhood")
            )
            for r in conn.execute(nbh_sql, params).fetchall():
                if r[0] == "c":
                    counts.setdefault(r[4], {})[r[5]] = int(r[8])
                else:
                    data.append(r)
            return data, counts

        with self.pool.connection() as conn:
            frow = conn.execute(
                "SELECT title, retired_at IS NOT NULL,"
                " COALESCE((SELECT t.value FROM ref_tags rt"
                "   JOIN tags t ON t.tag_id = rt.tag_id"
                "   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'"
                "   ORDER BY t.value LIMIT 1), 'live'),"
                " trust_origin || ' · ' || trust_confidence,"
                " owner_login"
                " FROM refs r WHERE ref_id = %s AND kind = %s AND "
                + secret_fence("r", path="neighbourhood"),
                (ref_id, kind),
            ).fetchone()
            if frow is None or (
                kind == "profile"
                and viewer_login
                and frow[4]
                and frow[4] != viewer_login
            ):
                raise NotFound(f"no {kind} ref with id {ref_id}")
            filter_trust = trust_v is not None and trust_v != "any"
            data1, counts1 = _run(
                conn, [ref_id], [ref_id], None if filter_trust else cap + 1
            )

            if filter_trust:
                assert trust_v is not None
                data1 = self._nbh_trust_filter(data1, trust_v)
                counts1 = {}
                for r in data1:
                    bucket = counts1.setdefault(r[4], {})
                    bucket[r[5]] = bucket.get(r[5], 0) + 1

            total1 = sum(n for kk in counts1.values() for n in kk.values())
            nodes: list[dict[str, Any]] = []
            seen: dict[int, str] = {}
            edges: list[dict[str, Any]] = []
            for r in data1:
                far = int(r[2])
                if far not in seen:
                    if len(seen) >= cap:
                        continue
                    seen[far] = r[5]
                    n = {
                        "kind": r[5],
                        "id": far,
                        "label": r[6] or _h(r[5], far),
                        "state": r[7],
                        "trust": r[10],
                    }
                    if r[9]:
                        n["retired"] = True
                    nodes.append(n)
                edges.append(_nbh_edge(ref_id, kind, r, _h, ids=link_ids))
            focus: dict[str, Any] = {
                "kind": kind,
                "id": ref_id,
                "label": frow[0] or _h(kind, ref_id),
                "trust": frow[3],
            }
            if include_retired:
                focus["state"] = frow[2]
                if frow[1]:
                    focus["retired"] = True
            result: dict[str, Any] = {
                "focus": focus,
                "nodes": nodes,
                "edges": edges,
                "counts": counts1,
                "truncated": total1 > len(edges),
            }
            if depth == 2 and seen:
                hop1_ids = sorted(seen)
                data2, counts2 = _run(conn, hop1_ids, [ref_id, *hop1_ids], cap + 1)
                result["counts2"] = counts2
                total2 = sum(n for kk in counts2.values() for n in kk.values())
                if total2 <= cap:
                    seen2: set[int] = set()
                    for r in data2:
                        far = int(r[2])
                        if far not in seen2:
                            seen2.add(far)
                            n = {
                                "kind": r[5],
                                "id": far,
                                "label": r[6] or _h(r[5], far),
                                "state": r[7],
                                "trust": r[10],
                                "hop": 2,
                            }
                            if r[9]:
                                n["retired"] = True
                            nodes.append(n)
                        e = _nbh_edge(int(r[1]), seen[int(r[1])], r, _h, ids=link_ids)
                        e["hop"] = 2
                        edges.append(e)
            elif depth == 2:
                result["counts2"] = {}
            if intra_edges:
                rels_x: list[str] | None = None
                if rels is not None:
                    both = {**inv_map, **{v: k for k, v in inv_map.items()}}
                    expanded = set(rels)
                    for rel in rels:
                        inv = both.get(rel)
                        if inv:
                            expanded.add(inv)
                    rels_x = sorted(expanded)

                def _kh(i: int) -> str:
                    return _h(kind, i) if i == ref_id else _h(seen[i], i)

                for r in conn.execute(
                    _INTRA_SQL,
                    {"ids": sorted(seen), "focus": ref_id, "rels": rels_x},
                ):
                    src, dst = int(r[0]), int(r[1])
                    ie: dict[str, Any] = {
                        "src": _kh(src),
                        "dst": _kh(dst),
                        "rel": r[2],
                        "dir": "self" if src == dst else "cross",
                        "trust": r[3],
                    }
                    if link_ids:
                        ie.update(
                            link_id=int(r[4]),
                            src_chunk_id=r[5],
                            dst_chunk_id=r[6],
                        )
                    edges.append(ie)
        return result

    def _nbh_trust_filter(
        self, rows: list[tuple[Any, ...]], trust: str
    ) -> list[tuple[Any, ...]]:
        """Drop ``finding`` neighbours failing the ``trust`` tier (see
        :meth:`neighbourhood`); other kinds pass untouched."""
        from precis.nanopub.overview import hub_rows, passes_trust

        fids = sorted({int(r[2]) for r in rows if r[5] == "finding"})
        postures = (
            {h.ref_id: h for h in hub_rows(cast("Store", self), ref_ids=fids)}
            if fids
            else {}
        )
        return [
            r
            for r in rows
            if r[5] != "finding" or passes_trust(postures.get(int(r[2])), trust)
        ]

    def link_path(
        self,
        src_id: int,
        dst_id: int,
        *,
        depth: int = PATH_MAX_DEPTH,
        rels: list[str] | None = None,
        budget: int = PATH_NODE_BUDGET,
    ) -> dict[str, Any]:
        """The shortest typed-link path between two live refs (web graph
        navigation slice 5, ``GET /graph/path``).

        Links are walked either way (a path through "X cites focus" is as
        real as one through "focus cites X"); retired refs and self-links
        are never stepped on. Bidirectional BFS: each round expands the
        smaller frontier one full level (one round trip), so a hub with
        hundreds of links on one end does not set the cost; the first
        level at which the two searches meet carries the shortest length.
        ``rels`` admits a link whose stored relation or its inverse slug
        is listed, so ``cited-by`` and ``cites`` select the same rows.

        Returns ``{"ids": [src_id, ..., dst_id] | None, "links":
        [(src_ref_id, dst_ref_id, relation), ...], "budget_hit": bool}``;
        ``links[i]`` joins ``ids[i]`` and ``ids[i+1]`` in its *stored*
        direction. ``ids`` is None when no path exists within ``depth``
        links; ``budget_hit`` says the search stopped because the visited
        set passed ``budget`` nodes (or one level touched more than
        ``budget`` links), so None then means "not found within
        the budget", not "none exists". The two endpoints are not
        checked here — the caller resolves them first.
        """
        if not 1 <= depth <= PATH_MAX_DEPTH:
            raise BadInput(f"depth must be between 1 and {PATH_MAX_DEPTH}, got {depth}")
        if src_id == dst_id:
            return {"ids": [src_id], "links": [], "budget_hit": False}
        allowed: list[str] | None = None
        if rels:
            want = set(rels)
            for r in rels:
                inv = self.inverse_relation(r)
                if inv is not None:
                    want.add(inv)
            allowed = sorted(want)

        # parents[side][node] = (previous node, the joining link) on the
        # walk from that side's root; roots map to None.
        Step = tuple[int, tuple[int, int, str]]
        parents: tuple[dict[int, Step | None], dict[int, Step | None]] = (
            {src_id: None},
            {dst_id: None},
        )
        frontiers: list[list[int]] = [[src_id], [dst_id]]
        levels = [0, 0]
        meet: int | None = None
        budget_hit = False
        with self.pool.connection() as conn:
            while meet is None and levels[0] + levels[1] < depth:
                side = 0 if len(frontiers[0]) <= len(frontiers[1]) else 1
                front = frontiers[side]
                if not front:
                    break
                mine, other = parents[side], parents[1 - side]
                in_front = set(front)
                rows = conn.execute(
                    _PATH_SQL.replace(
                        "/*SECRET_LINK*/ TRUE",
                        link_fence("x.src_ref_id", "x.dst_ref_id", path="link_path"),
                    ),
                    {"f": front, "rels": allowed, "lim": budget + 1},
                ).fetchall()
                if len(rows) > budget:
                    budget_hit = True
                    break
                nxt: list[int] = []
                for s, d, rel in rows:
                    link = (int(s), int(d), str(rel))
                    for a, b in ((link[0], link[1]), (link[1], link[0])):
                        if a in in_front and b not in mine:
                            mine[b] = (a, link)
                            nxt.append(b)
                            if meet is None and b in other:
                                meet = b
                levels[side] += 1
                frontiers[side] = nxt
                if len(parents[0]) + len(parents[1]) > budget and meet is None:
                    budget_hit = True
                    break
        if meet is None:
            return {"ids": None, "links": [], "budget_hit": budget_hit}

        def _chain(side: int) -> tuple[list[int], list[tuple[int, int, str]]]:
            """Root-of-``side`` → meet, as node ids and the links between."""
            ids, links = [meet], []
            step = parents[side][meet]
            while step is not None:
                prev, link = step
                ids.append(prev)
                links.append(link)
                step = parents[side][prev]
            return ids[::-1], links[::-1]

        fwd_ids, fwd_links = _chain(0)
        back_ids, back_links = _chain(1)
        return {
            "ids": fwd_ids + back_ids[::-1][1:],
            "links": fwd_links + back_links[::-1],
            "budget_hit": False,
        }

    def linked_refs_page(
        self,
        ref_id: int,
        *,
        kind: str,
        direction: Literal["out", "in", "both"] = "both",
        limit: int = 20,
        offset: int = 0,
        exclude_tags: list[str] | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
    ) -> list[Ref]:
        """Page of live ``kind`` refs linked (any relation) to ``ref_id``,
        newest-``updated_at``-first, with a true DB-level LIMIT/OFFSET.

        Companion to :meth:`links_for` for callers that only want the
        *other-side refs* touching a heavily-linked target (gr311344's
        sibling fix — ``search(kind='job', link='gripe:42')``).
        :meth:`links_for` is unbounded: fetching every edge of a target
        with thousands of links (a long-lived quest/gripe), then every
        endpoint ref, then sorting/slicing in Python, does unbounded
        request-thread work before the caller ever reaches a page — the
        same hang class the bare-``get()`` links cap eliminates. This
        pushes the kind filter + ordering + LIMIT/OFFSET into one
        indexed SQL query instead, mirroring how
        :meth:`RefsMixin.list_refs` pages a ``tags=``-filtered listing.

        Relation-agnostic (no ``relation=`` filter, no inverse-relation
        rewrite) — the current caller wants every edge touching the
        target regardless of relation. Pair with
        :meth:`count_linked_refs` for the "N of K" header.
        """
        clauses, params = _linked_refs_where(ref_id, kind=kind, direction=direction)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        if include_ref_ids is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(include_ref_ids))
        if exclude_ref_ids:
            clauses.append("NOT (r.ref_id = ANY(%s))")
            params.append(list(exclude_ref_ids))
        params = [*params, limit, offset]
        sql = (
            f"SELECT {_REFS_COLS_ALIASED} FROM refs r WHERE "
            + " AND ".join(clauses)
            + " ORDER BY r.updated_at DESC LIMIT %s OFFSET %s"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_ref(r) for r in rows]

    def count_linked_refs(
        self,
        ref_id: int,
        *,
        kind: str,
        direction: Literal["out", "in", "both"] = "both",
        exclude_tags: list[str] | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
    ) -> int:
        """Exact count for :meth:`linked_refs_page` — the honest "N of K"
        denominator for a link-scoped listing (same WHERE, no LIMIT)."""
        clauses, params = _linked_refs_where(ref_id, kind=kind, direction=direction)
        for ex_tag in exclude_tags or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        if include_ref_ids is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(include_ref_ids))
        if exclude_ref_ids:
            clauses.append("NOT (r.ref_id = ANY(%s))")
            params.append(list(exclude_ref_ids))
        sql = "SELECT count(*) FROM refs r WHERE " + " AND ".join(clauses)
        with self.pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        assert row is not None
        return int(row[0])

    def count_links_for_refs(self, ref_ids: list[int]) -> dict[int, int]:
        """Return ``{ref_id: total_link_count}`` for a batch of refs.

        Total = incoming + outgoing edges, undeduped at the link_id
        level (a link with the same src and dst would count twice —
        not a real case in the schema). Designed for the list-view
        TOON column so a single SQL round-trip covers a page.
        Missing ref ids in the result dict mean zero links.
        """
        if not ref_ids:
            return {}
        fence = link_fence("src_ref_id", "dst_ref_id", path="count_links")
        sql = (
            "SELECT ref_id, COUNT(*)::int FROM ("
            "  SELECT src_ref_id AS ref_id FROM links "
            f"    WHERE src_ref_id = ANY(%s) AND {fence}"
            "  UNION ALL"
            "  SELECT dst_ref_id AS ref_id FROM links "
            f"    WHERE dst_ref_id = ANY(%s) AND {fence}"
            ") sub GROUP BY ref_id"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (ref_ids, ref_ids)).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}

    def count_links_for_chunks(
        self, chunk_ids: list[int]
    ) -> tuple[int, dict[int, int]]:
        """Return ``(distinct_link_count, {chunk_id: degree})`` for a batch.

        Chunk-granular twin of :meth:`count_links_for_refs` — the toc meta
        line's link read (fable-review design call b, WU6). One UNION ALL
        round-trip carries ``link_id`` so the caller gets both numbers it
        renders from a single query: the row-distinct total of links
        touching the set (an intra-range edge counts once, not twice) and
        each member's in+out degree (the same link counts once per
        endpoint). Backed by the partial ``links_{src,dst}_chunk_idx``
        indexes; missing chunk ids in the degree dict mean zero links.
        """
        if not chunk_ids:
            return 0, {}
        fence = link_fence("src_ref_id", "dst_ref_id", path="count_chunk_links")
        sql = (
            "SELECT link_id, chunk_id FROM ("
            "  SELECT link_id, src_chunk_id AS chunk_id FROM links "
            f"    WHERE src_chunk_id = ANY(%s) AND {fence}"
            "  UNION ALL"
            "  SELECT link_id, dst_chunk_id AS chunk_id FROM links "
            f"    WHERE dst_chunk_id = ANY(%s) AND {fence}"
            ") sub"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (list(chunk_ids), list(chunk_ids))).fetchall()
        return (
            len({int(r[0]) for r in rows}),
            dict(Counter(int(r[1]) for r in rows)),
        )

    def link_rel_summary_for_refs(
        self, ref_ids: list[int]
    ) -> dict[int, dict[tuple[str, str], int]]:
        """Return ``{ref_id: {(direction, relation): count}}`` for a batch.

        ``direction`` is ``'out'`` when ``ref_id`` is the link's ``src``,
        ``'in'`` when it's the ``dst`` — the raw stored ``relation``, no
        inverse-rewrite. One SQL round-trip covers a whole search page,
        same batching shape as :meth:`count_links_for_refs`. Missing ref
        ids in the result dict mean zero links.
        """
        if not ref_ids:
            return {}
        fence = link_fence("src_ref_id", "dst_ref_id", path="link_rel_summary")
        sql = (
            "SELECT ref_id, dir, relation, COUNT(*)::int FROM ("
            "  SELECT src_ref_id AS ref_id, 'out' AS dir, relation FROM links "
            f"    WHERE src_ref_id = ANY(%s) AND {fence}"
            "  UNION ALL"
            "  SELECT dst_ref_id AS ref_id, 'in' AS dir, relation FROM links "
            f"    WHERE dst_ref_id = ANY(%s) AND {fence}"
            ") sub GROUP BY ref_id, dir, relation"
        )
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (ref_ids, ref_ids)).fetchall()
        out: dict[int, dict[tuple[str, str], int]] = {}
        for ref_id, direction, relation, count in rows:
            out.setdefault(int(ref_id), {})[(str(direction), str(relation))] = int(
                count
            )
        return out

    @trust_door("computed")
    def migrate_links(
        self,
        old_ref_id: int,
        new_ref_id: int,
        *,
        conn: Connection,
        preserve_supersedes: bool = False,
    ) -> int:
        """Re-point every link touching ``old_ref_id`` onto ``new_ref_id``.

        The link-migration step of a memory ``supersede`` merge: when
        an old memory is absorbed into a freshly-minted consolidated
        one, its graph position must follow so the survivor inherits
        every edge (and inbound provenance from papers etc. is
        preserved rather than orphaned by the soft-delete).

        Requires a caller-supplied ``conn`` because it is only ever run
        inside the ``supersede`` transaction (insert survivor →
        migrate links → add ``supersedes`` edge → soft-delete old), so
        the whole merge is atomic.

        Mechanics (mirrors the design doc, §Consolidate behavior):

        1. INSERT a substituted copy of every link where ``old_ref_id``
           is on either endpoint, swapping that endpoint to
           ``new_ref_id``. A chunk on the repointed endpoint is
           re-grounded onto ``new_ref_id``'s identical-text chunk (or
           de-grounded to NULL) via :func:`_reground_link_chunk` —
           verbatim copies would cross the edge (gr520025); the
           unchanged endpoint's chunk stays verbatim even when the
           loser owns it (a crossed link is pre-existing damage, not
           compounded). A copy whose chunk endpoint de-grounded or
           re-grounded stamps ``meta.prior_ref_id`` +
           ``meta.prior_src_chunk_id``/``prior_dst_chunk_id`` with what
           it replaced — the step-2 delete would otherwise lose the
           original ground, where the garden path keeps the whole
           original row in ``record.links``.
           ``ON CONFLICT DO NOTHING`` dedups against the
           ``NULLS NOT DISTINCT`` unique index — a collapsed copy keeps
           the pre-existing twin's meta, no merge. Rows that would
           become self-loops after substitution are skipped (the schema
           CHECK would otherwise raise, not conflict). Each converted
           copy inserts under its own ``carry`` act naming the row it
           replaces, so the copy keeps the original's stamp — a
           considered edge stays considered across the merge rather
           than re-entering as a ``computed/hunch`` row (0214;
           graph-node-trust-state slice 1). A copy whose new ends are
           not trust-converted takes no act and stays unknown/unknown
           v0; a conflict-skipped copy leaves its act unbound, so the
           pre-existing twin edge keeps its own stamp.
        2. DELETE the original rows touching ``old_ref_id``.
        3. Reconcile the ``considered`` ledger:
           :meth:`ConsiderationMixin.migrate_considerations` re-points
           every judgment naming ``old_ref_id`` onto the canonical refs,
           resolves each merged pair's current verdict to its latest
           unwithdrawn judgment (a conflict-collapsed edge must not keep
           an older twin's verdict), and collapses duplicate live
           ``considered`` edges of a canonical pair — otherwise the
           stranded rows would read as ``edge-lost`` false
           reconsiderations (review td662210).

        Returns the number of old rows deleted (the migrated count;
        deduped duplicates collapse into existing survivor edges).

        Retirement sets ``preserve_supersedes`` to leave those edges on the
        tombstone: moving them would invent supersession between successors.

        Refuses, before touching anything, when ``old_ref_id`` carries
        measures (as subject, as measurand, or through the ``quantifies``
        edge a measure's ``primary_link_id`` points at): the link delete
        would hit that foreign key, and a measure left on a retired subject
        is stranded. Re-pointing measures by supersession is not built yet.
        """
        n_live, n_all = conn.execute(
            "SELECT count(*) FILTER (WHERE superseded_by IS NULL), count(*) "
            "FROM measures WHERE subject_ref_id = %(r)s OR measurand_ref_id = %(r)s "
            "   OR primary_link_id IN (SELECT link_id FROM links "
            "        WHERE src_ref_id = %(r)s OR dst_ref_id = %(r)s)",
            {"r": old_ref_id},
        ).fetchone() or (0, 0)
        if n_all:
            raise BadInput(
                f"ref {old_ref_id} has {n_live} live measure(s) ({n_all} counting "
                "superseded rows) about it or anchored to it; merging would strand them",
                next="supersede those measures onto the survivor first; re-pointing "
                "measures on merge is not built yet",
            )
        rows = conn.execute(
            """
            SELECT link_id, src_ref_id, dst_ref_id,
                   src_chunk_id, dst_chunk_id, relation, set_by, meta,
                   CASE WHEN src_ref_id = %(old)s THEN %(new)s ELSE src_ref_id END,
                   CASE WHEN dst_ref_id = %(old)s THEN %(new)s ELSE dst_ref_id END,
                   precis_trust_link_converted(ARRAY[
                       CASE WHEN src_ref_id = %(old)s THEN %(new)s ELSE src_ref_id END,
                       CASE WHEN dst_ref_id = %(old)s THEN %(new)s ELSE dst_ref_id END])
              FROM links
             WHERE (src_ref_id = %(old)s OR dst_ref_id = %(old)s)
               AND (NOT %(preserve_supersedes)s OR relation <> 'supersedes')
             ORDER BY link_id
            """,
            {
                "old": old_ref_id,
                "new": new_ref_id,
                "preserve_supersedes": preserve_supersedes,
            },
        ).fetchall()
        if rows:
            # A carry act binds to the first row of its relation inserted
            # while it is set, so each copy gets its own act — set per row
            # with the bound marker cleared. Both settings are
            # transaction-local; save and restore them so the caller's
            # context (and any create-time act it still expects to bind)
            # is what the merge's later writes see.
            prior_act, prior_bound = conn.execute(
                "SELECT current_setting('precis.trust_act', true),"
                "       current_setting('precis.trust_act_bound', true)"
            ).fetchone() or (None, None)
            try:
                for (
                    link_id,
                    src_ref,
                    dst_ref,
                    src_chunk,
                    dst_chunk,
                    relation,
                    set_by,
                    meta,
                    new_src,
                    new_dst,
                    converted,
                ) in rows:
                    new_src_chunk = _reground_link_chunk(
                        conn,
                        src_chunk,
                        endpoint_ref_id=int(src_ref),
                        old_ref_id=old_ref_id,
                        new_ref_id=new_ref_id,
                    )
                    new_dst_chunk = _reground_link_chunk(
                        conn,
                        dst_chunk,
                        endpoint_ref_id=int(dst_ref),
                        old_ref_id=old_ref_id,
                        new_ref_id=new_ref_id,
                    )
                    if new_src == new_dst and new_src_chunk == new_dst_chunk:
                        continue  # a self-loop after substitution
                    new_meta = dict(meta or {})
                    if new_src_chunk != src_chunk:
                        new_meta["prior_ref_id"] = old_ref_id
                        new_meta["prior_src_chunk_id"] = src_chunk
                    if new_dst_chunk != dst_chunk:
                        new_meta["prior_ref_id"] = old_ref_id
                        new_meta["prior_dst_chunk_id"] = dst_chunk
                    act = ""
                    if converted:
                        act = TrustAct(
                            action="carry",
                            target_kind="link",
                            create_match=str(relation),
                            carry_from=int(link_id),
                            reason=(
                                f"carried over the merge of ref {old_ref_id} "
                                f"into ref {new_ref_id}"
                            ),
                        ).to_json()
                    conn.execute(
                        "SELECT set_config('precis.trust_act', %s, true),"
                        "       set_config('precis.trust_act_bound', '', true)",
                        (act,),
                    )
                    conn.execute(
                        "INSERT INTO links (src_ref_id, src_chunk_id, "
                        "  dst_ref_id, dst_chunk_id, relation, set_by, meta) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (src_ref_id, src_chunk_id, dst_ref_id, "
                        "  dst_chunk_id, relation) DO NOTHING",
                        (
                            new_src,
                            new_src_chunk,
                            new_dst,
                            new_dst_chunk,
                            relation,
                            set_by,
                            Jsonb(new_meta),
                        ),
                    )
            finally:
                try:
                    conn.execute(
                        "SELECT set_config('precis.trust_act', %s, true),"
                        "       set_config('precis.trust_act_bound', %s, true)",
                        (prior_act or "", prior_bound or ""),
                    )
                except InFailedSqlTransaction:
                    pass  # a dead transaction keeps no settings to restore
        cur = conn.execute(
            "DELETE FROM links WHERE (src_ref_id = %(old)s OR dst_ref_id = %(old)s) "
            "AND (NOT %(preserve_supersedes)s OR relation <> 'supersedes')",
            {"old": old_ref_id, "preserve_supersedes": preserve_supersedes},
        )
        # Post-delete so the reconcile reads the final live-edge state:
        # judgments re-point onto the canonical refs and each merged
        # pair's surviving edge carries its latest judgment (review
        # td662210). A no-op when the loser was never judged.
        self.migrate_considerations(conn, old_ref_id=old_ref_id, new_ref_id=new_ref_id)
        return cur.rowcount or 0

    def unlink_ref(
        self,
        ref_id: int,
        *,
        conn: Connection,
        preserve_inbound_supersedes: bool = False,
    ) -> int:
        """Hard-delete link rows touching ``ref_id``, both directions.

        The memory soft-delete's edge cleanup (gr503031): a retired ref
        leaves dead ends in every neighbour's fisheye ring, so the delete
        drops its edges in the same transaction rather than orphaning
        them. ``supersedes`` edges to *this* node die with it — the
        tombstone trail lives on ``meta.superseded_by``, not on a ring
        edge — unless ``preserve_inbound_supersedes`` is set, which keeps
        inbound ``supersedes`` edges the way the memory delete door does:
        "new supersedes old" IS the tombstone trail (dangling_links skips
        them by design), and the scratch harvest relies on it staying
        readable from the survivor after the scratch node dissolves.
        Caller supplies ``conn`` so the delete and the retire are atomic.
        Returns the row count.
        """
        cur = conn.execute(
            "DELETE FROM links WHERE (src_ref_id = %(r)s OR dst_ref_id = %(r)s)"
            " AND NOT (%(keep)s AND dst_ref_id = %(r)s"
            "   AND relation = 'supersedes')",
            {"r": ref_id, "keep": preserve_inbound_supersedes},
        )
        return cur.rowcount or 0

    def dangling_links(
        self,
        *,
        kinds: tuple[str, ...] = ("memory",),
        conn: Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Link rows whose src or dst ref is retired or missing, where at
        least one endpoint resolves to one of ``kinds`` (a missing
        endpoint can still match through the other).

        ``supersedes`` rows are skipped: an edge to a superseded-and-
        retired original is the intended tombstone trail (the lint's
        prose-vs-edge check and :meth:`follow_supersede` read it), not a
        dead end. The ``precis memory prune-links`` report/prune reads
        this; ``dict`` rows carry ``link_id``, ``src_ref_id``,
        ``dst_ref_id``, ``relation`` plus ``src_state``/``dst_state`` in
        ``{'live', 'retired', 'missing'}`` for the listing.
        """
        sql = """
            SELECT l.link_id, l.src_ref_id, l.dst_ref_id, l.relation,
                   s.kind, s.retired_at IS NOT NULL,
                   d.kind, d.retired_at IS NOT NULL
              FROM links l
              LEFT JOIN refs s ON s.ref_id = l.src_ref_id
              LEFT JOIN refs d ON d.ref_id = l.dst_ref_id
             WHERE l.relation <> 'supersedes'
               AND (s.ref_id IS NULL OR s.retired_at IS NOT NULL
                    OR d.ref_id IS NULL OR d.retired_at IS NOT NULL)
               AND (s.kind = ANY(%s) OR d.kind = ANY(%s))
             ORDER BY l.link_id
        """

        def _do(c: Connection) -> list[dict[str, Any]]:
            rows = c.execute(sql, (list(kinds), list(kinds))).fetchall()
            out = []
            for lid, src, dst, rel, skind, sret, dkind, dret in rows:
                out.append(
                    {
                        "link_id": int(lid),
                        "src_ref_id": int(src),
                        "dst_ref_id": int(dst),
                        "relation": str(rel),
                        "src_state": (
                            "missing"
                            if skind is None
                            else "retired"
                            if sret
                            else "live"
                        ),
                        "dst_state": (
                            "missing"
                            if dkind is None
                            else "retired"
                            if dret
                            else "live"
                        ),
                        "src_kind": skind,
                        "dst_kind": dkind,
                    }
                )
            return out

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def delete_links(self, link_ids: list[int], *, conn: Connection) -> int:
        """Delete link rows by ``link_id`` — the write half of
        ``dangling_links``/``precis memory prune-links``. Caller supplies
        ``conn`` so the prune can be verified inside one transaction.
        Returns the row count."""
        if not link_ids:
            return 0
        # RETURNING feeds the ``considered`` withdrawal stamp (review
        # td662210): a prune through this door is an explicit withdrawal,
        # not a cascade loss — the pair's judgments leave the queue.
        # Garden undo replays deliberately bypass this door — their
        # delete is transient, the restored edge revives with its
        # judgments (``_delete_replay_links`` in garden apply).
        rows = conn.execute(
            "DELETE FROM links WHERE link_id = ANY(%s) "
            "RETURNING src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, "
            "relation",
            (list(link_ids),),
        ).fetchall()
        withdrawn = [r[:4] for r in rows if r[4] == "considered"]
        if withdrawn:
            self.withdraw_considerations(conn, withdrawn)
        return len(rows)

    # -- s2_neighbors (the Sources/Cited tabs' store) --------------------

    def replace_s2_neighbors(
        self,
        ref_id: int,
        direction: S2Direction,
        neighbors: list[dict[str, Any]],
        *,
        conn: Connection | None = None,
    ) -> int:
        """Replace all ``s2_neighbors`` rows for ``(ref_id, direction)`` with
        a fresh list — DELETE then INSERT, so a refresh is idempotent and
        never collides on ``s2_id`` (a neighbour list can repeat or omit
        ids). ``ord`` is assigned from list position (S2's own ordering;
        approximate bibliography order for ``direction='cites'``).

        Each dict may carry ``s2_id`` / ``doi`` / ``title`` / ``year`` /
        ``held_ref_id`` (all optional, ``None`` when absent) — resolution
        of ``held_ref_id`` against ``ref_identifiers`` is the caller's job
        (:mod:`precis.backfill.citation_recall`), this method is pure
        persistence. Returns the number of rows inserted (``len(neighbors)``).

        The DELETE+INSERT runs under the per-ref advisory lock
        :func:`lock_s2_neighbors` so a concurrent
        :meth:`update_s2_neighbor_held` serializes before or after the
        replacement — never stamping rows this call is about to delete.
        The lock covers only the write: a caller that resolves
        ``held_ref_id`` first must take it (:func:`lock_s2_neighbors`)
        **before** resolving, or a Fetch's mint+stamp can commit into the
        gap and be overwritten by the stale ``NULL`` this write then
        carries — :mod:`precis.backfill.citation_recall` does exactly
        that (gr823794).
        """

        def _do(c: Connection) -> int:
            # Held to the caller's commit: delete+insert is one critical
            # section per ref against update_s2_neighbor_held.
            lock_s2_neighbors(c, ref_id)
            c.execute(
                "DELETE FROM s2_neighbors WHERE ref_id = %s AND direction = %s",
                (ref_id, direction),
            )
            if not neighbors:
                return 0
            rows = [
                (
                    ref_id,
                    direction,
                    i,
                    nb.get("s2_id"),
                    nb.get("doi"),
                    nb.get("title"),
                    nb.get("year"),
                    nb.get("held_ref_id"),
                )
                for i, nb in enumerate(neighbors)
            ]
            cur = c.cursor()
            cur.executemany(
                "INSERT INTO s2_neighbors "
                "  (ref_id, direction, ord, s2_id, doi, title, year, held_ref_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                rows,
            )
            return len(rows)

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def list_s2_neighbors(
        self, ref_id: int, direction: S2Direction
    ) -> list[S2Neighbor]:
        """This ref's persisted S2 neighbour list for one ``direction``,
        ordered by ``ord`` (S2's own list order — approximate bibliography
        order for ``direction='cites'``). Empty list = never fetched (or
        the fetch returned nothing) — the signal the web layer uses to
        decide whether to trigger a first-view backfill fetch."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, direction, ord, s2_id, doi, title, year, "
                "       held_ref_id, fetched_at "
                "FROM s2_neighbors WHERE ref_id = %s AND direction = %s "
                "ORDER BY ord",
                (ref_id, direction),
            ).fetchall()
        return [_row_to_s2_neighbor(r) for r in rows]

    def list_bib_entries(self, ref_id: int) -> list[BibEntry]:
        """This ref's parsed bibliography (``paper_bib_entries``, migration
        0108), ordered by ``marker`` — the ``bib_parse`` worker's output,
        read here for the Sources tab (citation-sources-tab) to join onto
        ``s2_neighbors``/held ``cites`` rows and replace the positional
        badge with the real bracket marker. Empty list = the paper hasn't
        been claimed by ``bib_parse`` yet, or it has no bibliography-shaped
        chunks — the web layer's signal to fall back to today's
        positional-index rendering unchanged."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, marker, raw_text, authors, journal, year, "
                "       volume, first_page, doi, s2_id, held_ref_id "
                "FROM paper_bib_entries WHERE ref_id = %s ORDER BY marker",
                (ref_id,),
            ).fetchall()
        return [_row_to_bib_entry(r) for r in rows]

    def s2_neighbors_fresh(self, ref_id: int) -> bool:
        """Cheap presence check: has ``ref_id`` ever had its S2 neighbour
        list persisted (either direction)? **Not** a TTL check — the
        ``citation_edges`` ref_event (``citation_recall._is_fresh``) is the
        30-day staleness gate that decides whether to re-fetch; this is
        purely "is there anything to show yet", the signal the web layer
        needs to decide whether opening Sources/Cited should trigger an
        inline first-view backfill fetch."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM s2_neighbors WHERE ref_id = %s LIMIT 1",
                (ref_id,),
            ).fetchone()
        return row is not None

    def update_s2_neighbor_held(
        self,
        ref_id: int,
        held_ref_id: int,
        *,
        s2_id: str | None = None,
        doi: str | None = None,
        conn: Connection | None = None,
    ) -> int:
        """Stamp ``held_ref_id`` on every persisted ``s2_neighbors`` row of
        ``ref_id`` matching ``s2_id`` or ``doi`` — in **either** citation
        direction, since the same external paper is the same physical
        object whether it showed up as this paper's source or its citer.

        Called right after a single-row Fetch (``POST
        /papers/{ref_id}/fetch-ref``) mints or reuses the stub, so the row
        flips to held/queued immediately instead of waiting for the next
        ``citation_recall`` TTL refresh. No-op (returns 0, no query run) when
        neither identifier is given — the Fetch button never posts without
        at least one anyway (see ``routes/papers.py::fetch_ref``).

        Takes the same per-ref advisory lock (:func:`lock_s2_neighbors`)
        :meth:`replace_s2_neighbors` holds across its delete+insert, so the
        stamp can't land on rows a refresh then deletes: it waits out the
        replacement and marks the fresh rows (and a stamp committed first is
        re-derived by the refresh's own ``held_ref_id`` resolution, which
        the refresh performs under this same lock).
        """
        clauses: list[str] = []
        params: list[Any] = [held_ref_id, ref_id]
        if s2_id:
            clauses.append("s2_id = %s")
            params.append(s2_id)
        if doi:
            clauses.append("doi = %s")
            params.append(doi)
        if not clauses:
            return 0
        sql = (
            "UPDATE s2_neighbors SET held_ref_id = %s "
            f"WHERE ref_id = %s AND ({' OR '.join(clauses)})"
        )

        def _do(c: Connection) -> int:
            lock_s2_neighbors(c, ref_id)
            cur = c.execute(sql, params)
            return cur.rowcount or 0

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)


#: Text prefix of the per-ref ``s2_neighbors`` advisory-lock key — see
#: :func:`lock_s2_neighbors`.
_S2_NEIGHBORS_LOCK_PREFIX = "s2-neighbors"


def s2_neighbors_lock_key(ref_id: int) -> str:
    """The per-ref ``s2_neighbors`` advisory-lock key text
    (:func:`lock_s2_neighbors`) — shared with tests probing the lock via
    ``pg_try_advisory_xact_lock(hashtextextended(…, 0))``."""
    return f"{_S2_NEIGHBORS_LOCK_PREFIX}:{int(ref_id)}"


def lock_s2_neighbors(c: Connection, ref_id: int) -> None:
    """Serialize ``s2_neighbors`` writers for one ref to transaction end.

    :meth:`LinksMixin.replace_s2_neighbors` takes this across its
    delete+insert refresh and :meth:`LinksMixin.update_s2_neighbor_held`
    across its held-stamp (gr823794: unlocked, the stamp can hit rows an
    in-flight refresh then deletes, and the committed replacements carry
    no held id). A caller that resolves ``held_ref_id`` before writing —
    :mod:`precis.backfill.citation_recall`'s refresh — must take it
    *before* resolving too: the resolution is the read half of the same
    critical section, and a Fetch mint+stamp committing into the gap
    would be overwritten by the refresh's stale ``NULL``. Re-entrant per
    session (Postgres counts advisory holds), so ``replace_s2_neighbors``
    under a lock the caller already holds proceeds without waiting.

    The key is a single bigint via ``hashtextextended`` (the
    ``_draft_ops`` convention): the ``(int4, int4)`` overload's
    ``integer`` halves would reject bigint ``ref_id`` values above 2^31−1,
    and a text key can never collide with the per-ref int namespaces
    (``_cad_ops.FIELD_PUT_LOCK_NAMESPACE``,
    ``precis_se.persist.TREE_LOCK_NAMESPACE``).
    """
    c.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (s2_neighbors_lock_key(ref_id),),
    )


#: Base of the ``paper_note`` ord<0 band — note K stores at
#: ``_NOTE_ORD_BASE + K - 1`` (handlers/paper.py's constant, mirrored
#: here — as in migration 0262 — because the store does not import the
#: handler layer).
_NOTE_ORD_BASE = -1_000_000


def _carry_notes_to_survivor(
    conn: Any, *, survivor_ref_id: int, loser_ref_id: int
) -> int:
    """Carry the loser's live ``paper_note`` chunks onto the survivor.

    Notes (gr521094) are agent-authored timeline, not body: they sit in
    the ``ord < 0`` band body moves deliberately skip. Cards stay
    behind on the retired loser (the survivor keeps its own — they are
    derived, not authored), but a note annotates the *paper*, so it
    rides to the survivor: each is INSERTed at the survivor's next free
    note ord — created order and ``set_by`` (author) preserved — and
    DELETEd on the loser. DELETE + INSERT, never UPDATE. The loser's
    ``meta.hidden_comments`` markers remap onto the new note numbers.

    Shared by every paper-merge path: ingest's ``merge_duplicate``
    (which ``dedup.merge_refs``, the web UI's resolver, delegates to)
    and ``_reconcile_orphan_stub``.
    """
    rows = conn.execute(
        "SELECT ord, set_by, text, meta, created_at FROM chunks "
        "WHERE ref_id = %s AND chunk_kind = 'paper_note' "
        "AND retired_at IS NULL ORDER BY ord, chunk_id",
        (loser_ref_id,),
    ).fetchall()
    if not rows:
        return 0
    row = conn.execute(
        "SELECT COALESCE(MAX(ord), %s - 1) + 1 FROM chunks "
        "WHERE ref_id = %s AND chunk_kind = 'paper_note'",
        (_NOTE_ORD_BASE, survivor_ref_id),
    ).fetchone()
    next_ord = int(row[0])
    for i, (_, set_by, text, meta, created_at) in enumerate(rows):
        conn.execute(
            "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text, "
            "meta, created_at) "
            "VALUES (%s, %s, %s, 'paper_note', %s, %s, "
            "COALESCE(%s::timestamptz, now()))",
            (
                survivor_ref_id,
                set_by,
                next_ord + i,
                text,
                Jsonb(meta or {}),
                created_at,
            ),
        )
    conn.execute(
        "DELETE FROM chunks WHERE ref_id = %s AND chunk_kind = 'paper_note' "
        "AND retired_at IS NULL",
        (loser_ref_id,),
    )
    loser_hidden = conn.execute(
        "SELECT COALESCE(meta->'hidden_comments', '[]'::jsonb) "
        "FROM refs WHERE ref_id = %s",
        (loser_ref_id,),
    ).fetchone()[0]
    remapped = [
        (next_ord + i) - _NOTE_ORD_BASE + 1
        for i, r in enumerate(rows)
        if (int(r[0]) - _NOTE_ORD_BASE + 1) in {int(k) for k in loser_hidden or []}
    ]
    if remapped:
        # Same atomic union _comment_timeline._set_hidden uses.
        conn.execute(
            "UPDATE refs SET meta = jsonb_set(COALESCE(meta, '{}'::jsonb), "
            "'{hidden_comments}', (SELECT COALESCE(jsonb_agg(DISTINCT v "
            "ORDER BY v), '[]'::jsonb) FROM ("
            "SELECT (x)::int AS v FROM jsonb_array_elements_text("
            "COALESCE(meta->'hidden_comments', '[]'::jsonb)) x "
            "UNION SELECT unnest(%s::int[])) s)), updated_at = now() "
            "WHERE ref_id = %s",
            (remapped, survivor_ref_id),
        )
    return len(rows)


__all__ = ["LinksMixin"]
