"""Dossier — the living research synthesis a *process* owns.

Dossier-owned-by-process (quest layer slice 4a): a dossier belongs to a
**process, never an artifact** — ``owner_id`` is any ref (a quest today, but
also a standing topic review or a paper-writing pipeline); a "paper" is a
render/export of a process's dossier. The ``dossier-of``/``has-dossier``
relation carries no kind constraint (migration 0067) — widening the owner
set is migration-free, the coupling lives only in this module's Python.

An owning process keeps *two* records: the append-only ``quest_log``
LOGBOOK (episodic, immutable; :mod:`precis.quest.logbook`) and the DOSSIER —
a ``draft`` held via ``dossier-of`` (semantic: supported insights,
evaluated — each with its support, its falsifier, the strongest opposing
reading, the conditions it holds under and what follows downstream),
**rewritten every research cycle** and
doubling as the loop's *rolling context* (each tick reads the compact
dossier, not the whole logbook — context stays bounded).

The dossier body splits into a **narrative** (whole-rewritten prose) and a
**pinned ledger**. The narrative is **many small paragraph-level chunks,
one thought each**, unpinned: every :func:`rewrite_dossier` retires the
WHOLE existing unpinned set and inserts a fresh chunk per paragraph
(delete+reinsert, never in-place ``edit_text``, so per-chunk
embedding/summary recomputes per thought) — there is no stable narrative
chunk handle across ticks; :func:`read_narrative` joins whatever unpinned
chunks exist, in reading order, into one document. Growth is a
code-enforced ratchet, not a fixed cap: a rewrite may outgrow the previous
narrative by more than ~15%+50 words only with same-tick progress evidence
— :mod:`precis.quest.narrative_budget`, ``tick.py``'s
``_apply_narrative_gate``.

The **pinned ledger** is the *strategic* attempt tree: one node per
tried/abandoned/open *direction* (a whole direction, not a single ruled-out
structure — that per-candidate ledger lives on ``structure`` tags,
``tick.py``'s ``_ruled_out_handles``), children as refinements/variants,
each carrying a status (``open``/``active``/``tried``/``ruled-out``) — so a
rewrite can't silently drop a rule-out from free prose, and a whole
abandoned branch reads as a subtree, not an ambiguous flat list.

Storage is **real chunks, not a markdown blob**: a container chunk
(``meta.pinned='ledger'``, no content) holds each tree node as its own
CHILD chunk (``parent_chunk_id`` nesting; :meth:`DraftStore.reading_order`'s
DFS order = tree order), stamped ``meta.pinned='ledger-node'`` (excluded
from rewritable prose by the same truthy-``pinned`` filter in
:func:`rewrite_dossier`/:func:`read_narrative`) with status as a closed-axis
chunk tag (``ATTEMPT:<status>``, :data:`precis.store.types._CLOSED_VOCAB`).
:func:`add_attempt`/:func:`mark_attempt` are the only mutators
(:func:`append_ledger_entry` is the legacy pre-tree entry point, kept for
existing callers — adds a depth-0 node under the mapped status); every other
read goes through :class:`AttemptNode`, the in-memory forest, unaffected by
the storage move. Ruling out a node is a *stored*, per-node fact only — an
open/active descendant's status is never overwritten by an ancestor's
rule-out; the ancestor's shadow over it, and collapsing an
all-tried/ruled-out subtree to one summary line, are both **rendering-level**
(:func:`ledger_do_not_repropose`). A legacy markdown ledger (single-blob or
the older ``## Tried``/``## Ruled out``/``## Open`` three-section shape)
still reads via :func:`_parse_ledger`, and converts lazily in place on first
access (:func:`_migrate_legacy_ledger`) — ordered so a crash mid-conversion
leaves the legacy text intact (never destroy the source before the
replacement durably exists). :func:`read_ledger` re-renders the live forest
via :func:`_render_ledger` (no stored blob read); :func:`ledger_do_not_repropose`
accepts either the forest or legacy markdown text — the tick *prompt* shape
(:mod:`precis.quest.tick`) is unchanged. :func:`read_dossier` still joins
the whole body into one string (``view='dossier'`` + history); only the
tick prompt separates narrative from ledger (:func:`read_narrative`,
:func:`read_ledger`).

A third pinned family holds historical dialectic blocks and registered
measurement experiments (:func:`read_dialectic`). New evidence and
settlement live on served hypothesis findings (:func:`apply_dialectic_op`).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

#: The ledger's TEXT layer — the :class:`AttemptNode` forest shape,
#: quoted-text addressing (:func:`_match_nodes`), the near-dup upsert
#: machinery (:func:`_find_near_dup_node`/:func:`_is_near_dup`), and the
#: two prompt renders (:func:`ledger_do_not_repropose`,
#: :func:`ledger_open_nodes` + the open-list budget) — moved to
#: :mod:`precis.quest.directions` (retire-dossier slice 2), which is where
#: the todo-backed direction tree shares it. This module keeps only the
#: STORAGE (pinned chunks + ``ATTEMPT:`` tags); the names below are
#: re-exported so existing callers (``tick``, ``roadmap_tick``, tests)
#: need no change.
from precis.quest.directions import (
    _ATTEMPTS_HEADING,  # noqa: F401  (re-export)
    _DEAD_STATUSES,  # noqa: F401  (re-export)
    _HYP_DUP_JACCARD,  # noqa: F401  (re-export)
    _INDENT_WIDTH,  # noqa: F401  (re-export)
    _LEDGER_PLACEHOLDER,  # noqa: F401  (re-export)
    _LEGACY_HEADINGS,  # noqa: F401  (re-export)
    _OPEN_LEDGER_BUDGET_CHARS_DEFAULT,  # noqa: F401  (re-export)
    _OPEN_LEDGER_BUDGET_ENV,  # noqa: F401  (re-export)
    _PREFIX_MATCH_MIN_CHARS,  # noqa: F401  (re-export)
    _STATUS_PREFIX_RE,  # noqa: F401  (re-export)
    _STATUS_RANK,
    _STATUSES,
    _UNPLACED_PARENT_SHOW_CHARS,  # noqa: F401  (re-export)
    AttemptNode,
    _do_not_repropose_lines,  # noqa: F401  (re-export)
    _element_signature,
    _elements_conflict,  # noqa: F401  (re-export)
    _find_near_dup_node,
    _flatten_with_parent,
    _is_near_dup,
    _match_nodes,
    _normalize_node_text,
    _open_ledger_budget_chars,  # noqa: F401  (re-export)
    _parse_ledger,
    _prefix_query,  # noqa: F401  (re-export)
    _render_ledger,
    _resolve_text,  # noqa: F401  (re-export)
    _sig_tokens,
    _subtree_all_dead,  # noqa: F401  (re-export)
    _subtree_size,  # noqa: F401  (re-export)
    ledger_do_not_repropose,
    ledger_open_nodes,
)
from precis.store import Tag

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from precis.store import Store

_RELATION = "dossier-of"

#: The owner's reader-facing PAPER draft — a SEPARATE draft from the
#: dossier (the dossier is the internal thinking substrate; the paper is
#: what a human reads). Mirrors ``dossier-of`` exactly (asymmetric,
#: auto-mirrored inverse ``has-paper``), but this module does not mint the
#: paper draft — that pipeline is unbuilt (me689904). :func:`paper_ref_id` is a read-only resolver so callers
#: (the quest web dashboard) can link to a paper when one exists and
#: degrade gracefully when it doesn't. Keep in sync with the `relations`
#: seed in migration 0089_paper_of_relation.sql.
_PAPER_RELATION = "paper-of"

_SEED = (
    "_(No synthesis yet — this dossier is rewritten each research cycle. The "
    "first tick will replace this seed with the current understanding, each "
    "insight evaluated by its support, its falsifier, the strongest opposing "
    "reading, the conditions it holds under and what follows downstream.)_"
)

#: ``meta.pinned`` value stamped on every ledger tree-node chunk (as opposed
#: to ``"ledger"`` on the one container chunk they nest under) — the
#: narrative-body filters in :func:`rewrite_dossier`/:func:`read_narrative`
#: already exclude ANY truthy ``meta.pinned``, so this needs no filter change
#: there; it exists so :func:`_load_ledger_nodes` can pick node chunks out
#: from an ordinary child paragraph.
_LEDGER_NODE_PINNED = "ledger-node"


#: A fresh ledger container chunk starts blank — the tree lives in its
#: (initially absent) child node chunks now, not in the container's own
#: ``text``. :func:`read_ledger`'s markdown rendering of an empty forest
#: still shows :data:`_LEDGER_PLACEHOLDER` (via :func:`_render_ledger`); only
#: the on-disk seed changed.
_LEDGER_SEED = ""


#: The second pinned chunk (Slice 4c-4): the candidate lineage tree. Unlike
#: the ledger (model-authored, additive), this one is entirely CODE-
#: regenerated in place every tick via :func:`update_frontier_tree` — see
#: that function's docstring.
_FRONTIER_TREE_PINNED = "frontier-tree"
#: Deliberately distinct from :func:`precis.quest.frontier.render_frontier_tree`'s
#: own no-candidates text (``"_(No candidates yet.)_\n"``) — the two used to be
#: byte-identical, making a pinned chunk still holding the seed indistinguishable
#: from one regenerated every tick on a genuinely candidate-less quest
#: (docs/backlog/quest-frontier-tree-seed-indistinguishable-from-empty.md).
#: :func:`update_frontier_tree` always overwrites this on its first call, so
#: seeing this text after a tick has run is itself the bug signal.
_FRONTIER_TREE_SEED = "_(Frontier not yet generated.)_\n"


def dossier_ref_id(store: Store, owner_id: int) -> int | None:
    """The ref id of the owner's dossier draft, or ``None`` if it has none.

    Resolution is via the ``dossier-of`` edge, **not** the denormalized
    ``meta.dossier_of_owner`` back-pointer — so a pre-0064-§B dossier carrying
    only the legacy ``meta.dossier_of_quest`` key resolves identically, with no
    migration or backfill. Excludes a soft-deleted dossier draft
    — the ``dossier-of`` link row can outlive a ``delete()`` of the draft
    itself, and a caller resolving this id should see "no dossier" rather
    than a tombstoned ref.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT l.src_ref_id FROM links l "
            "JOIN refs r ON r.ref_id = l.src_ref_id "
            "WHERE l.dst_ref_id = %s AND l.relation = %s "
            "AND r.retired_at IS NULL LIMIT 1",
            (owner_id, _RELATION),
        ).fetchone()
    return int(row[0]) if row else None


def paper_ref_id(store: Store, owner_id: int) -> int | None:
    """The ref id of the owner's reader-facing PAPER draft, or ``None``.

    Resolved via the ``paper-of`` edge — the same shape as
    :func:`dossier_ref_id`, but a distinct draft: the dossier is the
    process's internal rewritten synthesis, the paper is a separate,
    human-facing projection of it (docs/decisions/0064-dossier-thinking-
    substrate-and-paper-projection.md). Nothing in this module creates a
    paper draft — that pipeline doesn't exist yet — so this always
    returns ``None`` until some other writer links one in with
    ``rel='paper-of'``. Excludes a soft-deleted paper draft — see
    :func:`dossier_ref_id`.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT l.src_ref_id FROM links l "
            "JOIN refs r ON r.ref_id = l.src_ref_id "
            "WHERE l.dst_ref_id = %s AND l.relation = %s "
            "AND r.retired_at IS NULL LIMIT 1",
            (owner_id, _PAPER_RELATION),
        ).fetchone()
    return int(row[0]) if row else None


def _owner_title(store: Store, owner_id: int) -> str:
    """The owner ref's title (any kind), used only as the dossier's default name.

    A direct ``refs`` read rather than ``store.get_ref(kind=…, id=…)`` — the
    latter requires a hardcoded ``kind`` (that was the quest coupling
    dossier-owned-by-process removes), and the title is only a cosmetic
    seed, so no ``Store`` abstraction is warranted.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s AND retired_at IS NULL",
            (owner_id,),
        ).fetchone()
    return str(row[0]) if row and row[0] else f"ref {owner_id}"


def _find_pinned_chunk(chunks: list[Any], pinned: str) -> Any | None:
    """The non-heading chunk whose ``meta.pinned == pinned`` — shared by the
    ledger (``"ledger"``) and the frontier tree (``"frontier-tree"``, Slice
    4c-4); each pinned value picks out one distinct chunk."""
    for c in chunks:
        if c.chunk_kind != "heading" and (c.meta or {}).get("pinned") == pinned:
            return c
    return None


def _ensure_ledger_chunk_for_ref(store: Store, dossier_id: int) -> str:
    """:func:`ensure_ledger_chunk`, given an already-resolved dossier ref id.

    Internal — avoids the ``ensure_dossier`` ↔ ``ensure_ledger_chunk``
    recursion (``ensure_dossier`` calls this directly after seeding the
    narrative rather than going back through the public entry point).
    """
    chunks = store.drafts.reading_order(dossier_id)
    found = _find_pinned_chunk(chunks, "ledger")
    if found is not None:
        return str(found.dc)
    created = store.drafts.add_chunks(
        ref_id=dossier_id, chunk_kind="paragraph", text=_LEDGER_SEED, split=False
    )
    handle = str(created[0].dc)
    store.drafts.patch_chunk_meta(handle, {"pinned": "ledger"})
    return handle


def _ensure_frontier_tree_chunk_for_ref(store: Store, dossier_id: int) -> str:
    """The frontier-tree sibling of :func:`_ensure_ledger_chunk_for_ref` —
    creates the ``meta.pinned='frontier-tree'`` chunk (seeded empty) if
    absent, else returns its existing handle. Internal — see
    :func:`update_frontier_tree` for the public, code-regenerating entry
    point."""
    chunks = store.drafts.reading_order(dossier_id)
    found = _find_pinned_chunk(chunks, _FRONTIER_TREE_PINNED)
    if found is not None:
        return str(found.dc)
    created = store.drafts.add_chunks(
        ref_id=dossier_id,
        chunk_kind="paragraph",
        text=_FRONTIER_TREE_SEED,
        split=False,
    )
    handle = str(created[0].dc)
    store.drafts.patch_chunk_meta(handle, {"pinned": _FRONTIER_TREE_PINNED})
    return handle


def update_frontier_tree(store: Store, owner_id: int) -> str:
    """Regenerate the owner's pinned frontier-tree chunk from the current
    candidate lineage (:func:`precis.quest.frontier.render_frontier_tree`).

    Called at the end of each quest tick, **after harvest**, so the tree
    reflects freshly-measured barriers/energies (:mod:`precis.quest.tick`).
    Unlike the ledger (model-authored, additive across ticks), this chunk is
    entirely **code**-regenerated — whole-rewritten in place on every call,
    never touched by the model, and excluded from the narrative rewrite the
    same way the ledger is (:func:`rewrite_dossier`, :func:`read_narrative`
    — both filter on ANY ``meta.pinned`` value now, not just ``"ledger"``).
    Creates the dossier (and the chunk) if the owner has none yet. Returns
    the chunk's handle.
    """
    from precis.quest.frontier import render_frontier_tree

    did = ensure_dossier(store, owner_id)
    handle = _ensure_frontier_tree_chunk_for_ref(store, did)
    markdown = render_frontier_tree(store, owner_id)
    store.drafts.edit_text(handle, markdown, source={"reason": "quest-frontier-tree"})
    return handle


def ensure_ledger_chunk(store: Store, owner_id: int) -> str:
    """Return the handle of the owner's pinned ledger chunk.

    Idempotent, and heals a dossier that predates dossier-owned-by-process (narrative-only,
    no ledger chunk yet) by creating+pinning one lazily — a live owner grows
    its ledger on its next read/append rather than needing a migration.
    Creates the dossier itself (via :func:`ensure_dossier`) if the owner has
    none yet.
    """
    did = ensure_dossier(store, owner_id)
    return _ensure_ledger_chunk_for_ref(store, did)


def ensure_dossier(store: Store, owner_id: int, *, title: str | None = None) -> int:
    """Return the owner's dossier ref id, creating a seeded draft if absent.

    ``owner_id`` is any ref — a quest today, or any other process that owns a
    living synthesis. Idempotent: the ``create_draft`` dup-guard
    enforces one dossier per owner, but we look up first so a concurrent/second
    call returns the existing id rather than raising. A fresh dossier is seeded
    with BOTH the narrative body and the pinned ledger; an *existing* dossier
    is returned as-is (a pre-A dossier heals its ledger lazily via
    :func:`ensure_ledger_chunk`, not here — see the module docstring).
    """
    existing = dossier_ref_id(store, owner_id)
    if existing is not None:
        return existing
    stmt = _owner_title(store, owner_id).splitlines()[0]
    ref, _heading = store.drafts.create_draft(
        name=f"dossier-{owner_id}",
        title=title or f"Dossier — {stmt[:80]}",
        project_ref_id=owner_id,
        meta={"dossier_of_owner": owner_id},
        relation=_RELATION,
    )
    store.drafts.add_chunks(
        ref_id=ref.id, chunk_kind="paragraph", text=_SEED, split=False
    )
    _ensure_ledger_chunk_for_ref(store, ref.id)
    return int(ref.id)


def _chunk_pk(handle: str) -> int:
    """A draft chunk's ``dc<id>`` handle → its ``chunk_id``."""
    from precis.utils import handle_registry

    parsed = handle_registry.parse(str(handle).strip())
    if parsed is None or not parsed[1]:
        raise AssertionError(f"chunk handle {handle!r} is not a dc address")
    return parsed[2]


def _chunk_ord(store: Store, ref_id: int, handle: str) -> int:
    """The integer ``chunks.ord`` for ``handle`` (a ``dc<id>`` address) —
    the identity
    :meth:`TagsMixin.add_tag`'s ``pos=`` addresses (it resolves ``(ref_id,
    pos)`` straight to ``chunks.ord``, confirmed against
    ``_resolve_chunk_id``/``_lookup_chunk_id`` in ``store/_tags_ops.py`` /
    ``store/_mappers.py``). NOT the same thing as the fractional ``pos``
    sort-key string :class:`DraftChunk` exposes for tree ordering — and
    :class:`DraftChunk` (from :meth:`DraftStore.reading_order` /
    :meth:`DraftStore.add_chunks`) doesn't carry ``ord`` at all, so a caller
    that needs it for a specific chunk does a targeted lookup here; a caller
    that needs it for every chunk of a ref uses the established bulk pattern,
    :meth:`DraftStore.chunk_ord_map` (``chunk_id -> ord``, e.g.
    ``workers/classify.py``'s claim query)."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ord FROM chunks WHERE ref_id = %s AND chunk_id = %s",
            (ref_id, _chunk_pk(handle)),
        ).fetchone()
    assert row is not None, f"chunk handle {handle!r} not found on ref {ref_id}"
    return int(row[0])


def _attempt_statuses(store: Store, chunk_ids: list[int]) -> dict[int, str]:
    """``chunk_id -> status`` for every ledger-node chunk in ``chunk_ids``,
    read from its ``ATTEMPT:<status>`` chunk tag in one query. A node chunk
    with no ATTEMPT tag (shouldn't happen — every writer stamps one, see
    :func:`_write_node_chunk`) is simply absent from the map; callers default
    to ``"open"``, matching the old parser's clamp-unrecognised-to-open
    behaviour."""
    if not chunk_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ct.chunk_id, t.value FROM chunk_tags ct "
            "JOIN tags t ON t.tag_id = ct.tag_id "
            "WHERE ct.chunk_id = ANY(%s) AND t.namespace = 'ATTEMPT'",
            (chunk_ids,),
        ).fetchall()
    return {int(r[0]): str(r[1]) for r in rows}


def _write_node_chunk(
    store: Store,
    dossier_id: int,
    parent_handle: str,
    text: str,
    status: str,
    parent_unresolved: str | None = None,
) -> Any:
    """Create one ledger-node chunk as a child of ``parent_handle`` (the
    ledger container, or another node's own chunk) and stamp it: ``split=
    False`` so a multi-line node text can never fan out into several chunks,
    ``meta.pinned='ledger-node'`` (:data:`_LEDGER_NODE_PINNED` — keeps it out
    of the narrative body for free, see the module docstring), and its
    ``ATTEMPT:<status>`` chunk tag (``replace_prefix=True`` — harmless here
    since a freshly created chunk carries no prior tag, but keeps this the
    same call :func:`mark_attempt` uses to swap an existing one). Returns the
    created :class:`~precis.store._draft_ops.DraftChunk`. ``parent_unresolved``
    (the ``parent`` text an ``add`` could not resolve) rides in the chunk meta
    when set. Shared by
    :func:`add_attempt` and the legacy-migration materializer
    (:func:`_materialize_legacy_forest`)."""
    created = store.drafts.add_chunks(
        ref_id=dossier_id,
        chunk_kind="paragraph",
        text=text,
        at={"into": parent_handle},
        split=False,
    )
    chunk = created[0]
    meta: dict[str, Any] = {"pinned": _LEDGER_NODE_PINNED}
    if parent_unresolved:
        meta["parent_unresolved"] = parent_unresolved
    store.drafts.patch_chunk_meta(chunk.dc, meta)
    ord_ = _chunk_ord(store, dossier_id, chunk.dc)
    store.add_tag(
        dossier_id, Tag.closed("ATTEMPT", status), pos=ord_, replace_prefix=True
    )
    return chunk


def _node_children(
    store: Store, dossier_id: int, parent_chunk_id: int | None
) -> list[tuple[AttemptNode, int]]:
    """Live ledger-node children of a container/node chunk_id, paired with
    each node's own ``chunk_id`` (:class:`AttemptNode` itself only carries
    the ``handle``, and recursion needs the id to keep descending).
    Parent-chunk_id-scoped — unlike :func:`_match_nodes`'s tree-wide text
    search, this only looks at one level — used solely by the legacy-
    migration materializer's crash-recovery dedup
    (:func:`_materialize_legacy_forest`)."""
    chunks = store.drafts.reading_order(dossier_id)
    kids = [
        c
        for c in chunks
        if c.parent_chunk_id == parent_chunk_id
        and (c.meta or {}).get("pinned") == _LEDGER_NODE_PINNED
    ]
    if not kids:
        return []
    statuses = _attempt_statuses(store, [c.chunk_id for c in kids])
    return [
        (
            AttemptNode(
                text=c.text,
                status=statuses.get(c.chunk_id, "open"),
                children=[],
                handle=str(c.dc),
            ),
            c.chunk_id,
        )
        for c in kids
    ]


def _materialize_legacy_forest(
    store: Store,
    dossier_id: int,
    container_handle: str,
    container_chunk_id: int,
    forest: list[AttemptNode],
) -> None:
    """Write a legacy-markdown-parsed ``forest`` as real ledger-node chunks
    nested under the container — the materialization step of
    :func:`_migrate_legacy_ledger`. Recurses depth-first; at each level, a
    node whose text+status already exists among the parent's LIVE children is
    reused rather than duplicated, which is what makes a retried backfill
    (the caller never blanks the legacy source text until this returns
    without raising, so a crash mid-conversion just re-runs it) safe against
    double-creating the nodes an earlier, interrupted attempt already wrote.
    """

    def walk(
        parent_handle: str, parent_chunk_id: int, nodes: list[AttemptNode]
    ) -> None:
        existing = {
            (n.text, n.status): (n, chunk_id)
            for n, chunk_id in _node_children(store, dossier_id, parent_chunk_id)
        }
        for n in nodes:
            hit = existing.get((n.text, n.status))
            if hit is not None:
                existing_node, chunk_id = hit
                handle = existing_node.handle
                assert handle is not None
            else:
                created = _write_node_chunk(
                    store, dossier_id, parent_handle, n.text, n.status
                )
                handle, chunk_id = str(created.dc), created.chunk_id
            walk(handle, chunk_id, n.children)

    walk(container_handle, container_chunk_id, forest)


def _migrate_legacy_ledger(store: Store, dossier_id: int, container: Any) -> None:
    """Convert a legacy markdown ledger (the pre-real-chunks ``##
    Attempts``/three-section blob living in the container chunk's own
    ``text``) into node chunks + ``ATTEMPT:`` tags, in place. Triggered
    lazily by :func:`_load_ledger_nodes` on first access to a dossier whose
    container still holds non-blank text; idempotent (a migrated container's
    text is blank, so ``bool(container.text.strip())`` is false on any later
    access).

    Ordering invariant: the legacy text is blanked ONLY after
    :func:`_materialize_legacy_forest` returns — a crash before that line
    leaves the legacy text intact for the next access to retry (retry-safe
    against double-writing, see that function). Never destroy the source
    before the replacement durably exists.
    """
    forest = _parse_ledger(container.text)
    if forest:
        _materialize_legacy_forest(
            store, dossier_id, str(container.dc), container.chunk_id, forest
        )
    store.drafts.edit_text(container.dc, "", source={"reason": "quest-ledger-migrate"})


def _load_ledger_nodes(
    store: Store, dossier_id: int, *, migrate: bool = True
) -> list[AttemptNode]:
    """The pinned ledger's attempt forest, loaded from real chunks — each
    node its own child chunk of the ``pinned='ledger'`` container
    (``parent_chunk_id`` nesting), tagged ``ATTEMPT:<status>`` — rather than
    parsed from a markdown blob (the storage move this module went through;
    see the module docstring). :meth:`Store.reading_order`'s DFS pre-order
    already puts a parent chunk before its children, so one pass builds the
    tree.

    Migrates a legacy markdown ledger in place on first access
    (:func:`_migrate_legacy_ledger`) when the container chunk still holds
    non-blank text — idempotent, see that function's docstring.
    ``migrate=False`` instead parses the legacy text in memory and returns
    the forest without converting it — the read-only contract behind
    :func:`read_ledger_nodes`' ``heal=False`` (the tick dry run, which must
    assemble context without writing).

    Returns ``[]`` when the dossier has no ledger container chunk yet (the
    caller is responsible for :func:`ensure_ledger_chunk` first — every
    public entry point that reaches this already does, via
    :func:`_ledger_roots`).
    """
    chunks = store.drafts.reading_order(dossier_id)
    container = _find_pinned_chunk(chunks, "ledger")
    if container is None:
        return []
    legacy: list[AttemptNode] = []
    if container.text.strip():
        if not migrate:
            # Preview: keep live node chunks (an interrupted migration may
            # have written some, with handles) and overlay the legacy text
            # the way a real migration would reuse/append, writing nothing.
            legacy = _parse_ledger(container.text)
        else:
            _migrate_legacy_ledger(store, dossier_id, container)
            chunks = store.drafts.reading_order(dossier_id)  # re-fetch
    roots = _nodes_from_chunks(store, chunks, container.chunk_id)
    return _overlay_legacy(roots, legacy) if legacy else roots


def _overlay_legacy(
    live: list[AttemptNode], legacy: list[AttemptNode]
) -> list[AttemptNode]:
    """In-memory mirror of :func:`_materialize_legacy_forest`: a legacy node
    whose text+status matches a live sibling reuses it (handle kept, children
    merged); the rest are appended."""
    out = list(live)
    index = {(n.text, n.status): n for n in out}
    for n in legacy:
        hit = index.get((n.text, n.status))
        if hit is None:
            out.append(n)
        else:
            hit.children = _overlay_legacy(hit.children, n.children)
    return out


def _nodes_from_chunks(
    store: Store, chunks: list[Any], container_chunk_id: int
) -> list[AttemptNode]:
    node_chunks = [
        c for c in chunks if (c.meta or {}).get("pinned") == _LEDGER_NODE_PINNED
    ]
    if not node_chunks:
        return []
    statuses = _attempt_statuses(store, [c.chunk_id for c in node_chunks])
    by_chunk_id: dict[int, AttemptNode] = {}
    roots: list[AttemptNode] = []
    for c in node_chunks:
        node = AttemptNode(
            text=c.text,
            status=statuses.get(c.chunk_id, "open"),
            children=[],
            handle=str(c.dc),
            seq=c.chunk_id,
            parent_unresolved=(c.meta or {}).get("parent_unresolved") or None,
        )
        by_chunk_id[c.chunk_id] = node
        if c.parent_chunk_id == container_chunk_id:
            roots.append(node)
        elif c.parent_chunk_id is not None:
            parent = by_chunk_id.get(c.parent_chunk_id)
            if parent is not None:
                parent.children.append(node)
            # else: parent retired/not a node chunk — dropped, mirroring
            # reading_order's exclusion of an unreachable subtree.
    return roots


def read_dossier(store: Store, owner_id: int) -> tuple[int | None, str | None, str]:
    """``(dossier_ref_id, body_handle, body_text)`` for the owner.

    Returns ``(None, None, "")`` when the owner has no dossier yet. The body
    is every non-heading chunk in reading order (narrative + pinned ledger,
    once both exist), joined — the ``view='dossier'`` handler + history read
    this whole-body join; only the tick *prompt* separates narrative from
    ledger (:func:`read_narrative`, :func:`read_ledger`). The ledger's
    contribution is its rendered markdown (:func:`_render_ledger` over
    :func:`_load_ledger_nodes`), standing in for its now-several underlying
    node chunks — those are skipped individually here so the join doesn't
    show each node's bare text out of context, blank lines where the
    (now-empty) container chunk used to carry the whole tree, or lose the
    tree's status/indentation shape.
    """
    did = dossier_ref_id(store, owner_id)
    if did is None:
        return None, None, ""
    chunks = store.drafts.reading_order(did)
    body = [c for c in chunks if c.chunk_kind != "heading"]
    handle = body[0].dc if body else None
    parts: list[str] = []
    for c in body:
        pinned = (c.meta or {}).get("pinned")
        if pinned in (
            _LEDGER_NODE_PINNED,
            _DIALECTIC_HYP_PINNED,
            _DIALECTIC_ENTRY_PINNED,
        ):
            continue
        if pinned == "ledger":
            parts.append(_render_ledger(_load_ledger_nodes(store, did)))
        elif pinned == _DIALECTIC_PINNED:
            parts.append(_render_dialectic(store, _load_dialectic_blocks(store, did)))
        else:
            parts.append(c.text)
    text = "\n\n".join(parts)
    return did, handle, text


def read_narrative(store: Store, owner_id: int) -> str:
    """The model-rewritten narrative, reassembled into one document (no
    pinned chunk, no heading).

    Feeds the tick prompt's ``{dossier}`` slot — the ledger is surfaced
    separately (:func:`read_ledger`) as an explicit constraint, and the
    frontier tree is a code-rendered artifact, neither folded into the
    rewritable prose. Excludes ANY pinned chunk (``meta.pinned`` truthy —
    ``"ledger"`` or ``"frontier-tree"``), not just the ledger, so a future
    pinned chunk needs no code change here. Returns ``""`` when the owner
    has no dossier, or has no narrative chunks yet.

    **Symmetric with :func:`rewrite_dossier` by contract**: the write side
    replaces the WHOLE unpinned set every rewrite (retire-all + insert-fresh
    — module docstring), so joining every live unpinned chunk here, in
    reading order, is always exactly what the last rewrite wrote — never a
    mix of fresh and stranded chunks, even one externally introduced between
    ticks (retiring the whole set each rewrite removes it by construction).
    """
    did = dossier_ref_id(store, owner_id)
    if did is None:
        return ""
    chunks = store.drafts.reading_order(did)
    body = [
        c
        for c in chunks
        if c.chunk_kind != "heading" and not (c.meta or {}).get("pinned")
    ]
    return "\n\n".join(c.text for c in body)


def read_ledger(store: Store, owner_id: int) -> str:
    """The pinned ledger's markdown rendering (:func:`_render_ledger` over
    :func:`_load_ledger_nodes`) — a thin, on-the-fly re-projection of the
    live forest (storage is real chunks; see module docstring), preserving
    the tick-prompt markdown shape (:mod:`precis.quest.tick`).

    Heals a pre-A dossier with no ledger yet (:func:`ensure_ledger_chunk`)
    and migrates a legacy markdown ledger on first access (see
    :func:`_load_ledger_nodes`) — always returns a well-formed (if empty)
    rendering, migration-free.
    """
    ensure_ledger_chunk(store, owner_id)
    did = dossier_ref_id(store, owner_id)
    assert did is not None  # ensure_ledger_chunk just guaranteed a dossier
    return _render_ledger(_load_ledger_nodes(store, did))


def read_ledger_nodes(
    store: Store, owner_id: int, *, heal: bool = True
) -> list[AttemptNode]:
    """The pinned ledger's live attempt forest — the structured counterpart
    of :func:`read_ledger` (the markdown projection drops per-node meta such
    as :attr:`AttemptNode.parent_unresolved`).

    ``heal=False`` is the non-writing contract (gr681306's tick dry run):
    no dossier draft, seed or ledger container is created for an owner
    that has none — the forest is just empty — and a legacy markdown
    ledger is parsed in memory rather than migrated in place
    (:func:`_load_ledger_nodes`' ``migrate``). The assembled context then
    shows what is stored today, which is what a preview must return.
    """
    if heal:
        ensure_ledger_chunk(store, owner_id)
        did = dossier_ref_id(store, owner_id)
        assert did is not None  # ensure_ledger_chunk just guaranteed a dossier
    else:
        did = dossier_ref_id(store, owner_id)
        if did is None:
            return []
    return _load_ledger_nodes(store, did, migrate=heal)


def _ledger_roots(store: Store, owner_id: int) -> tuple[str, int, list[AttemptNode]]:
    """``(container_handle, dossier_id, roots)`` of the owner's pinned
    ledger — the shared read-modify-write preamble for :func:`add_attempt` /
    :func:`mark_attempt` / :func:`append_ledger_entry`. Heals a pre-A dossier
    lacking a ledger chunk on the way in (:func:`ensure_ledger_chunk`), and
    migrates a legacy markdown ledger in place on first access
    (:func:`_load_ledger_nodes`)."""
    handle = ensure_ledger_chunk(store, owner_id)
    did = dossier_ref_id(store, owner_id)
    assert did is not None  # ensure_ledger_chunk just guaranteed a dossier
    return handle, did, _load_ledger_nodes(store, did)


def _set_node_status(
    store: Store, dossier_id: int, node: AttemptNode, status: str
) -> None:
    """Replace ``node``'s own ``ATTEMPT:`` chunk tag with ``status`` —
    the storage primitive behind :func:`mark_attempt` (text-addressed) and
    :func:`add_attempt`'s near-dup status-advance merge (chunk-addressed,
    so it can update the exact matched node without re-running
    :func:`_match_nodes` — a global near-dup match is resolved by chunk
    identity, not by re-parsing its text, which could re-hit an ambiguous
    same-text-in-two-branches collision the first lookup already resolved).
    """
    assert node.handle is not None  # every loaded node carries a handle
    ord_ = _chunk_ord(store, dossier_id, node.handle)
    store.add_tag(
        dossier_id, Tag.closed("ATTEMPT", status), pos=ord_, replace_prefix=True
    )


def add_attempt(
    store: Store,
    owner_id: int,
    text: str,
    parent: str | None = None,
    status: str = "open",
) -> bool:
    """Add one node to the pinned attempt tree; return ``True`` iff a NEW
    node chunk was created.

    Blank ``text`` is a no-op. ``status`` clamps to ``"open"`` when not one
    of :data:`_STATUSES`.

    **Dedup-before-insert.** The WHOLE ledger (every branch, not just
    ``parent``'s siblings) is scanned for a near-dup of ``text``
    (:func:`_find_near_dup_node` — token-Jaccard, the measure
    :mod:`precis.quest.tick` also uses for hypothesis dedup). A hit UPSERTS,
    never appends: same status → no-op; different status → advances the
    match to the incoming status only if further along :data:`_STATUS_RANK`
    (``open < active < tried < ruled-out``, via :func:`_set_node_status`) —
    never regresses. A match ignores the requested ``parent`` (reused where
    it already lives, never re-parented). A node with no significant tokens
    (:func:`_sig_tokens`, e.g. `"c"`) never near-dup-matches, so same-named
    leaves in different branches stay distinct via ``parent=``
    disambiguation (:func:`_match_nodes`).

    Absent a near-dup, the narrower guard still applies: exact
    byte-identical text+status among ``parent``'s siblings is also a no-op.
    ``parent`` (optional) is the exact text of an existing node the new one
    joins as a child — matched trimmed + case-insensitive
    (:func:`_match_nodes`; a unique ≥40-char prefix also resolves). A
    ``parent`` that matches zero or >1 nodes is NOT a reason to drop the
    node: it is added as a root instead (logged) — dropping lost the new
    direction and cascade-failed every later op naming it (gr462891).
    ``parent=None`` adds a root (depth-0) node under the ledger CONTAINER
    chunk.

    ``text`` is whitespace-normalized (:func:`_normalize_node_text`) before
    storage or comparison. Creates at most one new chunk
    (:func:`_write_node_chunk`) — no whole-ledger rewrite. Heals a
    pre-real-chunks dossier lacking a ledger chunk on the way in.
    """
    stripped_text = _normalize_node_text(text)
    if not stripped_text:
        return False
    st = status if status in _STATUSES else "open"
    container_handle, did, roots = _ledger_roots(store, owner_id)

    near_dup = _find_near_dup_node(roots, stripped_text)
    if near_dup is not None:
        if st != near_dup.status and _STATUS_RANK[st] > _STATUS_RANK[near_dup.status]:
            _set_node_status(store, did, near_dup, st)
        return False

    matches = _match_nodes(roots, parent) if parent is not None else []
    unresolved: str | None = None
    if len(matches) == 1:
        target_node = matches[0]
        target_children = target_node.children
        parent_handle = target_node.handle
        assert parent_handle is not None  # every loaded node carries a handle
    else:
        if parent is not None:
            unresolved = _normalize_node_text(parent) or None
            log.info(
                "add_attempt: owner %s parent %r matched %d nodes; added as a root",
                owner_id,
                parent,
                len(matches),
            )
        target_children = roots
        parent_handle = container_handle
    if any(n.text == stripped_text and n.status == st for n in target_children):
        return False
    _write_node_chunk(
        store, did, parent_handle, stripped_text, st, parent_unresolved=unresolved
    )
    return True


def mark_attempt(
    store: Store,
    owner_id: int,
    node: str,
    status: str,
    parent: str | None = None,
) -> bool:
    """Set an existing attempt node's status; return ``True`` iff applied.

    ``node`` is matched by exact text — trimmed, whitespace-normalized
    (:func:`_normalize_node_text`), case-insensitive, with the unique-prefix
    fallback (:func:`_match_nodes`);
    ``parent`` disambiguates when the same text appears in two branches
    (also normalized before matching). Zero or >1 matches, or a ``status``
    outside :data:`_STATUSES`, is a no-op — degrade-don't-crash, never a
    guess. Only the matched node's own stored status changes; a descendant's
    status is untouched (an inherited-ruled-out shadow, and a dead-subtree
    collapse, are both rendering-level — see :func:`ledger_do_not_repropose`).
    Applied via :func:`_set_node_status` (``add_tag(...,
    replace_prefix=True)`` — the v1 "at most one value per closed prefix on
    a target" invariant), not a whole-ledger rewrite. Heals a pre-A dossier
    lacking a ledger chunk on the way in.
    """
    if status not in _STATUSES:
        return False
    node_text = _normalize_node_text(node or "")
    if not node_text:
        return False
    _container_handle, did, roots = _ledger_roots(store, owner_id)
    matches = _match_nodes(roots, node_text, parent)
    if len(matches) != 1:
        return False
    _set_node_status(store, did, matches[0], status)
    return True


@dataclass
class DedupMerge:
    """One near-duplicate cluster collapsed by :func:`dedup_ledger` — its
    dry-run/real-run report unit. ``prior_status``/``new_status`` differ
    only when a cluster member's status was further along
    :data:`_STATUS_RANK` than the survivor's own."""

    survivor_text: str
    survivor_handle: str
    prior_status: str
    new_status: str
    #: ``(text, status)`` of every node the survivor absorbed.
    absorbed: list[tuple[str, str]] = field(default_factory=list)


def _cluster_ledger_nodes(
    nodes: list[tuple[AttemptNode, int]],
) -> list[list[tuple[AttemptNode, int]]]:
    """Group ``(node, chunk_ord)`` pairs into near-duplicate clusters
    (:func:`_is_near_dup` — not reimplemented here), oldest node
    (lowest ``ord``, an insertion-serial — :func:`_chunk_ord`) first.

    Greedy single pass: the oldest not-yet-clustered node anchors a new
    cluster, and every remaining node whose text near-dups the ANCHOR's
    (not each other — one-vs-anchor, mirroring :func:`_find_near_dup_node`'s
    own one-vs-forest comparison rather than requiring full pairwise
    transitivity) joins it. Only clusters with more than one member are
    returned — a lone node is not a merge."""
    ordered = sorted(nodes, key=lambda pair: pair[1])
    clusters: list[list[tuple[AttemptNode, int]]] = []
    used: set[int] = set()
    for i, (anchor, anchor_ord) in enumerate(ordered):
        if anchor_ord in used:
            continue
        cluster = [(anchor, anchor_ord)]
        used.add(anchor_ord)
        for node, ord_ in ordered[i + 1 :]:
            if ord_ in used:
                continue
            if _is_near_dup(node.text, [anchor.text]):
                cluster.append((node, ord_))
                used.add(ord_)
        if len(cluster) > 1:
            clusters.append(cluster)
    return clusters


def dedup_ledger(
    store: Store, owner_id: int, *, dry_run: bool = False
) -> list[DedupMerge]:
    """One-off cleanup of an existing ledger that accumulated near-duplicate
    attempt nodes before :func:`add_attempt`'s upsert discipline
    (dossier-hygiene design) landed.

    Groups every ledger node into near-duplicate clusters
    (:func:`_cluster_ledger_nodes`, token-Jaccard via :func:`_is_near_dup` —
    the same measure :func:`add_attempt`'s upsert path and
    :func:`_find_near_dup_node` use, not reimplemented here). Per cluster:
    the OLDEST node (lowest chunk ``ord``) survives; its status advances to
    the most-advanced status found anywhere in the cluster
    (:data:`_STATUS_RANK`, never regresses — :func:`_set_node_status`, same
    primitive :func:`mark_attempt` uses); every other cluster member's live
    children are re-parented onto the survivor (``move_chunk(...,
    {"into": survivor_handle})``) before the member itself is retired
    (``retire_chunk`` — delete, never an in-place update, matching every
    other ledger mutator in this module).

    ``dry_run=True`` computes and returns the same report without writing
    anything. Returns one :class:`DedupMerge` per cluster with more than one
    member, in no particular order; a ledger with no near-duplicates
    returns ``[]``. Idempotent: re-running after a real (non-dry) merge
    finds no more clusters, since only one survivor per cluster remains.
    """
    _container_handle, did, roots = _ledger_roots(store, owner_id)
    nodes_with_ord: list[tuple[AttemptNode, int]] = []
    for node, _parent in _flatten_with_parent(roots):
        assert node.handle is not None  # every loaded node carries a handle
        nodes_with_ord.append((node, _chunk_ord(store, did, node.handle)))
    merges: list[DedupMerge] = []
    for cluster in _cluster_ledger_nodes(nodes_with_ord):
        (survivor, _survivor_ord), *absorbed = cluster
        assert survivor.handle is not None
        best_status = survivor.status
        for node, _ord in absorbed:
            if _STATUS_RANK[node.status] > _STATUS_RANK[best_status]:
                best_status = node.status
        merges.append(
            DedupMerge(
                survivor_text=survivor.text,
                survivor_handle=survivor.handle,
                prior_status=survivor.status,
                new_status=best_status,
                absorbed=[(node.text, node.status) for node, _ord in absorbed],
            )
        )
        if dry_run:
            continue
        for node, _ord in absorbed:
            assert node.handle is not None
            for child in node.children:
                assert child.handle is not None
                store.drafts.move_chunk(
                    child.handle,
                    {"into": survivor.handle},
                    source={"reason": "quest-dossier-dedup"},
                )
            store.drafts.retire_chunk(
                node.handle, source={"reason": "quest-dossier-dedup"}
            )
        if best_status != survivor.status:
            _set_node_status(store, did, survivor, best_status)
    return merges


#: `append_ledger_entry`'s legacy ``section`` vocabulary → the attempt-tree
#: status it maps to (identity today, kept as an explicit table since the two
#: vocabularies are allowed to diverge later). An unrecognised section clamps
#: to ``"open"`` — unchanged behavior from the pre-tree ledger.
_SECTION_TO_STATUS: dict[str, str] = {
    "tried": "tried",
    "ruled-out": "ruled-out",
    "open": "open",
}


def append_ledger_entry(store: Store, owner_id: int, section: str, text: str) -> bool:
    """Add one depth-0 attempt node under ``section``'s status.

    The pre-attempt-tree entry point, kept for its existing callers (the
    tick's ``ledger_add`` payload op): ``section`` is one of ``tried`` /
    ``ruled-out`` / ``open``, an unrecognised value clamps to ``open``, and
    this is exactly :func:`add_attempt` with ``parent=None`` and
    ``status=<mapped section>`` — same dedup, same blank-text no-op, same
    healing. New callers should reach for :func:`add_attempt` /
    :func:`mark_attempt` directly when they need a child node or a status
    change on an existing one.
    """
    return add_attempt(
        store, owner_id, text, status=_SECTION_TO_STATUS.get(section, "open")
    )


#: A lone markdown heading line (``## Best leads`` etc.) — used by
#: :func:`_split_narrative_paragraphs` to fold a heading into its following
#: paragraph rather than mint it its own chunk (a heading alone carries no
#: topical content of its own to embed/search on).
_HEADING_LINE_RE = re.compile(r"^#{1,6}\s")


def _split_narrative_paragraphs(markdown: str) -> list[str]:
    """Split a narrative rewrite into paragraph-level chunk texts — one
    thought each (the narrative-chunking design, module docstring:
    "otherwise it's semantic mush").

    Splits on blank-line paragraph boundaries (the same rule
    :func:`precis.store._draft_ops._split_blocks` uses for a generic
    ``put``, duplicated here rather than imported — a private helper of a
    different module, and this one additionally folds headings, below). A
    block that is *only* a single markdown heading line is merged into the
    paragraph that follows it, when there is one, rather than kept as its
    own chunk. Blank/whitespace-only blocks are dropped — never an empty
    chunk. An entirely blank ``markdown`` returns ``[]``.
    """
    text = markdown.replace("\r\n", "\n").replace("\r", "\n")
    raw = [p.strip() for p in text.split("\n\n")]
    raw = [p for p in raw if p]
    out: list[str] = []
    i = 0
    while i < len(raw):
        block = raw[i]
        if _HEADING_LINE_RE.match(block) and "\n" not in block and i + 1 < len(raw):
            out.append(block + "\n\n" + raw[i + 1])
            i += 2
        else:
            out.append(block)
            i += 1
    return out


def rewrite_dossier(store: Store, owner_id: int, markdown: str) -> int:
    """Whole-rewrite the owner's dossier NARRATIVE to ``markdown``; return its
    ref id.

    Splits ``markdown`` into paragraph-level chunks
    (:func:`_split_narrative_paragraphs`) and replaces the WHOLE existing
    unpinned narrative set with them: every prior narrative chunk is
    RETIRED (soft-deleted) and every new paragraph inserted fresh — never
    an in-place ``edit_text`` — so the per-chunk embedding/summary cascade
    re-runs per paragraph, and because the paragraph count varies tick to
    tick there is no stable 1:1 chunk to edit onto anyway. ANY pinned chunk
    (``meta.pinned`` truthy: the ledger, and the code-regenerated frontier
    tree — Slice 4c-4) is untouched, same exclusion as before each survives
    every rewrite byte-identical. New chunks land immediately before the
    ledger container (:func:`ensure_ledger_chunk`), preserving the
    narrative-before-ledger reading order every other reader assumes.

    A blank/whitespace-only ``markdown`` retires the old narrative chunks
    and leaves none in their place — :func:`read_narrative` then degrades to
    ``""``, same as a fresh, not-yet-ticked dossier.
    """
    did = ensure_dossier(store, owner_id)
    chunks = store.drafts.reading_order(did)
    old_body = [
        c
        for c in chunks
        if c.chunk_kind != "heading" and not (c.meta or {}).get("pinned")
    ]
    ledger_handle = _ensure_ledger_chunk_for_ref(store, did)
    paragraphs = _split_narrative_paragraphs(markdown)
    for c in old_body:
        store.drafts.retire_chunk(c.dc, source={"reason": "quest-tick"})
    for p in paragraphs:
        store.drafts.add_chunks(
            ref_id=did,
            chunk_kind="paragraph",
            text=p,
            at={"before": ledger_handle},
            split=False,
        )
    return did


# --- Dialectic blocks (quest-dossier-dialectic §Mechanism) -------------------
#
# Historical blocks keep earlier argument and verdict text readable.
# Only experiment registration still writes these blocks.

_DIALECTIC_PINNED = "dialectic"
_DIALECTIC_HYP_PINNED = "dialectic-hyp"
_DIALECTIC_ENTRY_PINNED = "dialectic-entry"
_DIALECTIC_ROLES: tuple[str, ...] = ("support", "counter", "experiment")
#: Evidence-edge relation minted per role — the cited handle SUPPORTS /
#: CONTRADICTS the hypothesis finding. `experiment` mints no edge at apply
#: time: its `tests` edge (migration 0142, measurement → hypothesis) is
#: minted later by the measurement-ruling pass
#: (:func:`precis.quest.rulings.mint_measurement_rulings`) once a trusted
#: measurement actually runs the pre-registration.
_DIALECTIC_EDGE_RELATION: dict[str, str] = {
    "support": "supports",
    # `counter` files `disputes`, not `contradicts` (migration 0151 split):
    # a dialectic counter is an LLM-drafted question about the hypothesis,
    # not an adjudicated conflict — `contradicts` is adjudication-derived
    # only, and would hard-block the hypothesis's own mint at
    # `nanopub/gates.py::check_contradicts`. The `meta={"dialectic":
    # "counter"}` stamp keeps the role queryable regardless of slug.
    "counter": "disputes",
}
_DIALECTIC_SEED = ""
#: An inline evidence handle in an entry's text, e.g. ``[fi263615]``,
#: ``[st262842]``, ``[pc2837304]`` — two-letter code + decimal id, the
#: universal handle grammar (:mod:`precis.utils.handle_registry`).
_DIALECTIC_HANDLE_RE = re.compile(r"\[([a-z]{2}\d+)\]")
#: Edge fan-out cap per support/counter entry (see
#: :func:`_mint_evidence_edges`).
_DIALECTIC_MAX_EDGES_PER_ENTRY = 8


@dataclass
class DialecticEntry:
    """One dialectic entry — a support/counter why-clause or the block's
    discriminating experiment. ``handle`` is the entry chunk's own ``dc``
    handle (stable across ticks — entries are never whole-rewritten)."""

    role: str
    text: str
    handle: str | None = None
    #: Experiment entries only — measurement rulings already minted for this
    #: pre-registration (``{key: ruling finding id}``, written by
    #: :func:`precis.quest.rulings.mint_measurement_rulings`); the render
    #: surfaces each as a ``measured:`` line and the pass skips minted keys.
    rulings: dict[str, Any] = field(default_factory=dict)


@dataclass
class DialecticBlock:
    """One live hypothesis's dialectic block. ``settled`` non-empty collapses
    the render to that one linked sentence (entries are kept as history)."""

    hypothesis_id: int
    entries: list[DialecticEntry] = field(default_factory=list)
    settled: str = ""
    handle: str | None = None
    chunk_id: int | None = None


def _ensure_dialectic_chunk_for_ref(store: Store, dossier_id: int) -> str:
    """The dialectic sibling of :func:`_ensure_ledger_chunk_for_ref` —
    creates the ``meta.pinned='dialectic'`` container (appended at the END of
    the doc, after the ledger, so :func:`rewrite_dossier`'s
    insert-before-ledger placement keeps reading order stable:
    narrative → ledger → dialectic) if absent, else returns its handle."""
    chunks = store.drafts.reading_order(dossier_id)
    found = _find_pinned_chunk(chunks, _DIALECTIC_PINNED)
    if found is not None:
        return str(found.dc)
    created = store.drafts.add_chunks(
        ref_id=dossier_id, chunk_kind="paragraph", text=_DIALECTIC_SEED, split=False
    )
    handle = str(created[0].dc)
    store.drafts.patch_chunk_meta(handle, {"pinned": _DIALECTIC_PINNED})
    return handle


def ensure_dialectic_chunk(store: Store, owner_id: int) -> str:
    """Return the handle of the owner's pinned dialectic container chunk,
    creating dossier and container as needed (mirrors
    :func:`ensure_ledger_chunk`'s lazy healing — a live owner grows its
    dialectic on first access, migration-free)."""
    did = ensure_dossier(store, owner_id)
    return _ensure_dialectic_chunk_for_ref(store, did)


def _load_dialectic_blocks(store: Store, dossier_id: int) -> list[DialecticBlock]:
    """The dialectic forest, loaded from real chunks. Returns ``[]`` when the
    dossier has no dialectic container yet. :meth:`DraftStore.reading_order`'s
    DFS pre-order puts a block before its entries, so one pass builds it."""
    chunks = store.drafts.reading_order(dossier_id)
    container = _find_pinned_chunk(chunks, _DIALECTIC_PINNED)
    if container is None:
        return []
    by_chunk_id: dict[int, DialecticBlock] = {}
    out: list[DialecticBlock] = []
    for c in chunks:
        meta = c.meta or {}
        pinned = meta.get("pinned")
        if pinned == _DIALECTIC_HYP_PINNED and c.parent_chunk_id == container.chunk_id:
            try:
                hid = int(str(meta.get("hypothesis")))
            except ValueError:
                continue
            block = DialecticBlock(
                hypothesis_id=hid,
                settled=str(meta.get("settled") or ""),
                handle=str(c.dc),
                chunk_id=c.chunk_id,
            )
            by_chunk_id[c.chunk_id] = block
            out.append(block)
        elif pinned == _DIALECTIC_ENTRY_PINNED and c.parent_chunk_id in by_chunk_id:
            role = str(meta.get("role") or "")
            if role in _DIALECTIC_ROLES:
                raw_rulings = meta.get("rulings")
                by_chunk_id[c.parent_chunk_id].entries.append(
                    DialecticEntry(
                        role=role,
                        text=c.text,
                        handle=str(c.dc),
                        rulings=dict(raw_rulings)
                        if isinstance(raw_rulings, dict)
                        else {},
                    )
                )
    return out


def _hypothesis_is_refuted(store: Store, finding_id: int) -> bool:
    """True when the finding carries ``STATUS:refuted``. NOTE:
    :class:`~precis.store.Tag`'s ``namespace`` is the tag-KIND discriminator
    (``closed``/``flag``/``open``); the closed prefix lives in ``prefix`` —
    filtering on ``namespace == "STATUS"`` silently never matches
    (docs/backlog/quest-status-tag-prefix-misread.md)."""
    try:
        tags = store.tags_for(finding_id)
    except Exception:
        return False
    return any(
        str(getattr(t, "prefix", "") or "") == "STATUS"
        and str(getattr(t, "value", "") or "") == "refuted"
        for t in tags
    )


def _render_dialectic(store: Store, blocks: list[DialecticBlock]) -> str:
    """Markdown projection of the dialectic forest for the tick prompt and
    the whole-body dossier view — code-rendered (never model-authored), same
    standing as :func:`_render_ledger`'s output."""
    if not blocks:
        return "(no dialectic blocks yet)"
    lines: list[str] = []
    for b in blocks:
        ref = store.get_ref(kind="finding", id=b.hypothesis_id)
        title = str(getattr(ref, "title", "") or "").strip() or "(finding missing)"
        head = f"- [fi{b.hypothesis_id}] {title}"
        if _hypothesis_is_refuted(store, b.hypothesis_id):
            lines.append(head + " — REFUTED (do not re-propose)")
            continue
        if b.settled:
            lines.append(head + f" — SETTLED: {b.settled}")
            continue
        lines.append(head)
        by_role: dict[str, list[DialecticEntry]] = {}
        for e in b.entries:
            by_role.setdefault(e.role, []).append(e)
        for role in _DIALECTIC_ROLES:
            for e in by_role.get(role, []):
                lines.append(f"  - {role}: {e.text}")
                lines.extend(_measurement_ruling_lines(store, e))
        if not by_role.get("experiment"):
            lines.append(
                "  - experiment: (MISSING — every live hypothesis needs its "
                "discriminating experiment; emit one via `dialectic_ops`)"
            )
    return "\n".join(lines)


def _measurement_ruling_lines(store: Store, entry: DialecticEntry) -> list[str]:
    lines = []
    for fid in entry.rulings.values():
        try:
            rid = int(fid)
        except (TypeError, ValueError):
            continue
        ref = store.get_ref(kind="finding", id=rid)
        title = (ref.title or "").strip() if ref is not None else "(ruling missing)"
        lines.append(f"  - measured: [fi{rid}] {title}")
    return lines


def read_registered_experiments(
    store: Store, owner_id: int, *, governed: set[int], open_ids: set[int]
) -> str:
    """Read active measurement registrations for the tick prompt."""
    did = dossier_ref_id(store, owner_id)
    if did is None:
        return ""
    lines = []
    for block in _load_dialectic_blocks(store, did):
        fid = block.hypothesis_id
        if block.settled or (fid in governed and fid not in open_ids):
            continue
        if fid not in governed and _hypothesis_is_refuted(store, fid):
            continue
        for entry in block.entries:
            if entry.role == "experiment":
                lines.append(f"- [fi{fid}] {entry.text}")
                lines.extend(_measurement_ruling_lines(store, entry))
    return "\n".join(lines)


def read_dialectic(store: Store, owner_id: int) -> str:
    """The dialectic blocks' markdown rendering — a thin on-the-fly
    projection of the live chunks (never a stored blob), mirroring
    :func:`read_ledger`. Heals a dossier with no dialectic container yet."""
    ensure_dialectic_chunk(store, owner_id)
    did = dossier_ref_id(store, owner_id)
    assert did is not None  # ensure_dialectic_chunk just guaranteed a dossier
    return _render_dialectic(store, _load_dialectic_blocks(store, did))


def _resolve_hypothesis_id(store: Store, raw: object) -> int | None:
    """``"fi263615"`` / ``"[fi263615]"`` / ``263615`` → the finding's ref id,
    or ``None`` when the handle is malformed, isn't a finding, or doesn't
    resolve to a live ref (degrade-don't-crash, the ledger-op contract)."""
    from precis.utils import handle_registry

    text = str(raw or "").strip().strip("[]")
    if not text:
        return None
    if text.isdigit():
        fid = int(text)
    else:
        parsed = handle_registry.parse(text)
        if parsed is None:
            return None
        kind, is_chunk, fid = parsed
        if kind != "finding" or is_chunk:
            return None
    ref = store.get_ref(kind="finding", id=fid)
    return int(ref.id) if ref is not None else None


def _chunk_owner_ref_id(store: Store, chunk_id: int) -> int | None:
    """The ``ref_id`` a chunk handle's chunk belongs to (evidence handles in
    entry text may be universal CHUNK handles, e.g. ``pc<id>``; the edge
    targets the owning ref)."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM chunks WHERE chunk_id = %s", (chunk_id,)
        ).fetchone()
    return int(row[0]) if row is not None else None


def _mint_evidence_edges(store: Store, hypothesis_id: int, role: str, text: str) -> int:
    """Mint one ``supports``/``disputes`` link per resolvable inline
    handle in ``text`` → the hypothesis finding. Idempotent (``add_link``'s
    unique-tuple no-op); a handle that doesn't resolve, points at the
    hypothesis itself, or FK-fails is skipped, never a raise. Returns the
    number of new edges written."""
    from precis.utils import handle_registry

    relation = _DIALECTIC_EDGE_RELATION.get(role)
    if relation is None:
        return 0
    existing = {
        edge.src_ref_id
        for edge in store.links_for(hypothesis_id, direction="in", relation=relation)
    }
    minted = 0
    # Cap per entry: each handle costs DB round-trips and writes into the
    # corpus-wide links graph — a handle-stuffed model payload must not fan
    # out unboundedly. A why-clause legitimately cites a few handles, not 8+.
    handles = list(dict.fromkeys(_DIALECTIC_HANDLE_RE.findall(text)))[
        :_DIALECTIC_MAX_EDGES_PER_ENTRY
    ]
    for h in handles:
        parsed = handle_registry.parse(h)
        if parsed is None:
            continue
        evidence_kind, is_chunk, hid = parsed
        if is_chunk:
            ev_ref = _chunk_owner_ref_id(store, hid)
        else:
            ref = store.get_ref(kind=evidence_kind, id=hid)
            ev_ref = ref.id if ref is not None else None
        if ev_ref is None or ev_ref == hypothesis_id or ev_ref in existing:
            continue
        try:
            store.add_link(
                src_ref_id=ev_ref,
                dst_ref_id=hypothesis_id,
                relation=relation,
                meta={"dialectic": role, "reason": text, "evidence_handle": h},
            )
        except Exception:
            log.info(
                "dialectic: evidence edge %s -%s-> fi%s not minted",
                h,
                relation,
                hypothesis_id,
            )
            continue
        existing.add(ev_ref)
        minted += 1
    return minted


def _find_dialectic_block(
    blocks: list[DialecticBlock], hypothesis_id: int
) -> DialecticBlock | None:
    for b in blocks:
        if b.hypothesis_id == hypothesis_id:
            return b
    return None


def _ensure_dialectic_block(
    store: Store, dossier_id: int, container_handle: str, hypothesis_id: int
) -> tuple[DialecticBlock, bool]:
    """``(block, created)`` — the hypothesis's block, minted under the
    container if absent. Idempotent on ``meta.hypothesis``."""
    blocks = _load_dialectic_blocks(store, dossier_id)
    found = _find_dialectic_block(blocks, hypothesis_id)
    if found is not None:
        return found, False
    created = store.drafts.add_chunks(
        ref_id=dossier_id,
        chunk_kind="paragraph",
        text=f"[fi{hypothesis_id}]",
        at={"into": container_handle},
        split=False,
    )
    chunk = created[0]
    store.drafts.patch_chunk_meta(
        chunk.dc,
        {"pinned": _DIALECTIC_HYP_PINNED, "hypothesis": hypothesis_id},
    )
    block = DialecticBlock(
        hypothesis_id=hypothesis_id,
        handle=str(chunk.dc),
        chunk_id=chunk.chunk_id,
    )
    return block, True


def _experiment_signature(text: str) -> frozenset[str]:
    """The discriminating-parameter signature of a proposed test — the
    tokens a paraphrase KEEPS and a substantive revision changes:
    digit-bearing words (conditions: ``600``, ``0.5``, ``n4``, ``13co`` —
    NFKC folds sub/superscripts so ``N₄`` and ``¹³CO`` count), two-letter
    element symbols (:func:`_element_signature`), and ALL-CAPS acronyms
    (techniques: XPS, STM, DFT). Rewording a proposal preserves all three;
    changing a condition, the chemistry or the technique breaks at least
    one. What the signature cannot separate lexically — a direction flip
    ("rises" vs "drops") at identical parameters — it deliberately
    ignores."""
    norm = unicodedata.normalize("NFKC", text or "")
    sig: set[str] = set()
    for tok in re.findall(r"[A-Za-z0-9]+", norm):
        if any(c.isdigit() for c in tok) or (len(tok) >= 2 and tok.isupper()):
            sig.add(tok.lower())
    sig.update(s.lower() for s in _element_signature(norm))
    return frozenset(sig)


def _experiment_key(text: str) -> str:
    """The proposed test's fingerprint for the stall clock — built on the
    discriminating signature so a reworded re-proposal hashes to the SAME
    key and earns no progress. A parameter-free proposal (empty signature)
    falls back to its significant-token set so a verbatim repeat still
    dedups — a pure rewording there is a sweep no lexical measure can
    separate from a new idea."""
    sig = _experiment_signature(text)
    if sig:
        return "p:" + ",".join(sorted(sig))
    return "t:" + ",".join(sorted(_sig_tokens(text)))


def _same_proposed_test(old: str, new: str) -> bool:
    """True when ``new`` restates the test ``old`` already proposes — a
    paraphrase, not a substantive advance. Equal signatures say "same
    conditions, same chemistry, same technique": the wording difference
    carries no new pre-registration. When neither text carries a
    discriminating token (both signatures empty — a parameter-free
    proposal), the ledger's near-dup measure (:func:`_is_near_dup`) is the
    fallback."""
    old_sig, new_sig = _experiment_signature(old), _experiment_signature(new)
    if old_sig or new_sig:
        return old_sig == new_sig
    return _is_near_dup(new, [old])


def apply_dialectic_op(store: Store, owner_id: int, op: dict[str, Any]) -> bool:
    """Apply evidence or a verdict to a served hypothesis finding."""
    from precis.quest.hypotheses import is_hypothesis
    from precis.quest.logbook import MEASURED_BY, append_entry

    kind = op.get("op")
    if kind not in ("open", "support", "counter", "experiment", "settle"):
        return False
    hid = _resolve_hypothesis_id(store, op.get("hypothesis"))
    if hid is None:
        return False
    ref = store.get_ref(kind="finding", id=hid)
    if ref is None:
        return False
    if not is_hypothesis(ref):
        # Older dossiers can still maintain their registered experiments.
        if kind in ("open", "experiment"):
            return _apply_dialectic_experiment(store, owner_id, hid, op)
        return False
    if not any(
        edge.dst_ref_id == owner_id
        for edge in store.links_for(hid, direction="out", relation="serves")
    ):
        return False
    if kind == "experiment":
        # Measurement pre-registration still uses the existing experiment block.
        return _apply_dialectic_experiment(store, owner_id, hid, op)
    text = _normalize_node_text(str(op.get("text") or ""))
    if not text or kind == "open":
        return False
    if kind in ("support", "counter"):
        return _mint_evidence_edges(store, hid, kind, text) > 0

    verdict = op.get("verdict")
    if verdict not in ("refuted", "supported", "inconclusive"):
        return False
    ruling = None
    if verdict == "refuted":
        ruling = _resolve_hypothesis_id(store, op.get("ruling"))
        if ruling is None or ruling == hid:
            return False

    with store.atomic() as conn:
        conn.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (hid,))
        tags = store.tags_for(hid)
        if Tag.closed("STATUS", "refuted") in tags:
            return False
        current = store.get_ref(kind="finding", id=hid, conn=conn)
        if current is None or (current.meta or {}).get("hypothesis_verdict") == verdict:
            return False
        if ruling is not None:
            store.add_link(
                src_ref_id=hid, dst_ref_id=ruling, relation="superseded-by", conn=conn
            )
            store.add_tag(
                hid, Tag.closed("STATUS", "refuted"), replace_prefix=True, conn=conn
            )
        else:
            store.add_tag(hid, Tag.open("settled"), conn=conn)
        store.stamp_ref_meta(
            hid,
            {"hypothesis_verdict": verdict, "hypothesis_verdict_reason": text},
            conn=conn,
        )
        append_entry(
            store,
            owner_id,
            text=f"hypothesis [fi{hid}] settled — {verdict}",
            entry_type="milestone",
            by=MEASURED_BY,
        )
    return True


def _apply_dialectic_experiment(
    store: Store, owner_id: int, hid: int, op: dict[str, Any]
) -> bool:
    """Keep the existing material measurement pre-registration path."""
    kind = op.get("op")
    text = _normalize_node_text(str(op.get("text") or ""))
    if kind == "experiment" and not text:
        return False
    container_handle = ensure_dialectic_chunk(store, owner_id)
    did = dossier_ref_id(store, owner_id)
    assert did is not None
    block, created = _ensure_dialectic_block(store, did, container_handle, hid)

    if kind == "open":
        if block.settled:
            assert block.handle is not None
            store.drafts.patch_chunk_meta(block.handle, {"settled": ""})
            return True
        return created

    predicts = _normalize_node_text(str(op.get("predicts") or ""))
    if predicts:
        text = f"{text} (predicts: {predicts})"
    existing = next((e for e in block.entries if e.role == "experiment"), None)
    if existing is not None:
        if existing.text == text or _same_proposed_test(existing.text, text):
            return False
        assert existing.handle is not None
        store.drafts.edit_text(
            existing.handle, text, source={"reason": "quest-dialectic"}
        )
        return True

    assert block.handle is not None
    created_chunks = store.drafts.add_chunks(
        ref_id=did,
        chunk_kind="paragraph",
        text=text,
        at={"into": block.handle},
        split=False,
    )
    store.drafts.patch_chunk_meta(
        created_chunks[0].dc,
        {"pinned": _DIALECTIC_ENTRY_PINNED, "role": "experiment"},
    )
    return True


__all__ = [
    "AttemptNode",
    "DedupMerge",
    "DialecticBlock",
    "DialecticEntry",
    "add_attempt",
    "append_ledger_entry",
    "apply_dialectic_op",
    "dedup_ledger",
    "dossier_ref_id",
    "ensure_dialectic_chunk",
    "ensure_dossier",
    "ensure_ledger_chunk",
    "ledger_do_not_repropose",
    "ledger_open_nodes",
    "mark_attempt",
    "paper_ref_id",
    "read_dialectic",
    "read_dossier",
    "read_ledger",
    "read_ledger_nodes",
    "read_narrative",
    "rewrite_dossier",
    "update_frontier_tree",
]
