"""Named ``applies_when`` predicates for conditional modules.

A module names a predicate; the assembler includes it only when the
predicate returns true, gating its *capability* and its *data* together
("never show a capability you're suppressing, nor data with no
capability"). We use a small fixed set of named predicates rather than
free expressions — totality-tested like the handle registry (open
question 2, "lean: named predicates").

Each predicate is ``(ctx) -> bool`` and may stash a computed value in
``ctx.extras`` so the gated builder reuses it instead of re-querying.
"""

from __future__ import annotations

from collections.abc import Callable

from precis.utils.prompt.model import AssemblyContext


def _anchor_handle(ctx: AssemblyContext) -> str | None:
    """The change-request anchor handle for this tick, memoised in extras.

    Reads ``refs.meta->>'anchor'`` (the ``dc<id>`` a web change-request
    or per-heading menu filed against), normalising the legacy ``¶``
    prefix away. Cached under ``extras['anchor']`` so both the predicate
    and the doc_context builder share one query."""
    if "anchor" in ctx.extras:
        return ctx.extras["anchor"]
    handle: str | None = None
    if ctx.store is not None:
        with ctx.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta->>'anchor' FROM refs WHERE ref_id = %s", (ctx.ref_id,)
            ).fetchone()
        handle = ((row[0] if row else None) or "").lstrip("¶").strip() or None
    ctx.extras["anchor"] = handle
    return handle


def has_anchor(ctx: AssemblyContext) -> bool:
    """True when this tick is anchored to a specific draft chunk.

    Gates the ``doc_context`` window/references table — it is meaningless
    without an anchor to centre on."""
    return _anchor_handle(ctx) is not None


def has_styled_anchor(ctx: AssemblyContext) -> bool:
    """True when the anchored chunk sits inside a styled section.

    Gates loading the section-style skill body."""
    handle = _anchor_handle(ctx)
    if handle is None or ctx.store is None:
        return False
    return bool(ctx.store.drafts.section_style_for(handle))


def _review_kind(ctx: AssemblyContext) -> str | None:
    """The ``meta.review`` lens of this tick's todo, memoised in extras.

    A review-todo (filed by the draft reader's "review ▾" menu, or the
    ``review-all``/weave fanouts) carries ``meta.review = flow | cites |
    structure | adversarial | …`` plus, for the author-eligible lenses, an
    opt-in ``meta.author=true`` (``quest/weave_review.py``'s ``author=``
    fanout flag). Cached under ``extras['review']`` / ``extras['author']``
    so the predicate and the reviewer persona / section modules share one
    query."""
    if "review" in ctx.extras:
        return ctx.extras["review"]
    review: str | None = None
    author = False
    if ctx.store is not None:
        with ctx.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta->>'review', meta->>'author' FROM refs WHERE ref_id = %s",
                (ctx.ref_id,),
            ).fetchone()
        if row is not None:
            review = row[0] or None
            author = (row[1] or "").lower() == "true"
    ctx.extras["review"] = review
    ctx.extras["author"] = author
    return review


def has_review(ctx: AssemblyContext) -> bool:
    """True when this tick is a draft-section review (``meta.review`` set).

    Gates the reviewer-persona + section-under-review blocks (step 3 / Shot 3): when set, the planner tick reviews the anchored
    section and files anchored change requests instead of editing."""
    return _review_kind(ctx) is not None


def _doc_type(ctx: AssemblyContext) -> str | None:
    """The workspace genre on the tick's ref, falling back to the bound draft.

    Reads ``meta.workspace.doc_type``. A nonempty genre on the tick's ref
    takes precedence. The predicates and the ``doc-scaffold`` builder share
    the result cached under ``extras['doc_type']``."""
    if "doc_type" in ctx.extras:
        return ctx.extras["doc_type"]
    doc_type: str | None = None
    if ctx.store is not None:
        from precis.utils.workspace import Workspace

        with ctx.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (ctx.ref_id,)
            ).fetchone()
        ws = Workspace.from_meta(row[0]) if row else None
        doc_type = (ws.doc_type or "").strip() or None if ws else None
        if doc_type is None:
            # the genre may live on the bound draft rather than the todo
            bound = _bound_draft_ref(ctx)
            if bound is not None:
                with ctx.store.pool.connection() as conn:
                    drow = conn.execute(
                        "SELECT meta FROM refs WHERE ref_id = %s", (bound[0],)
                    ).fetchone()
                dws = Workspace.from_meta(drow[0]) if drow else None
                doc_type = (dws.doc_type or "").strip() or None if dws else None
    ctx.extras["doc_type"] = doc_type
    return doc_type


def has_doc_scaffold(ctx: AssemblyContext) -> bool:
    """True when the tick's workspace ``doc_type`` names a shipped root
    scaffold skill.

    Gates the ``doc-scaffold`` prompt module: a draft whose genre has a
    scaffold skill surfaces it (``paper-review`` → the ``paper-review``
    root, ``patent`` → ``patent``); genres without one (``proposal``,
    ``report``, …) inject nothing."""
    doc_type = _doc_type(ctx)
    if not doc_type:
        return False
    from precis.draft.scaffolds import scaffold_skill_slug

    return scaffold_skill_slug(doc_type) is not None


def is_patent(ctx: AssemblyContext) -> bool:
    """True when the tick's effective workspace genre is ``patent``.

    The todo's genre takes precedence, with the bound draft as fallback.

    Gates the patent-authoring block: the prior-art sweep→ingest loop, the
    freedom-to-operate claims view, and the scoping-decision ledger
    convention (me690333). Specialises a generic
    ``plan_tick`` in the variable layer — no separate job_type (like
    reviewer / backfill mode). Memoised under ``extras['is_patent']``."""
    if "is_patent" in ctx.extras:
        return ctx.extras["is_patent"]
    result = _doc_type(ctx) == "patent"
    ctx.extras["is_patent"] = result
    return result


def _backfill_targets(ctx: AssemblyContext) -> list[str]:
    """The draft chunk handles this source-backfill tick works on, memoised.

    A source-backfill tick's todo carries ``meta.backfill`` — either a shape
    ``{"targets": ["dc12", "dc34"]}`` naming the sections to backfill, or a bare
    truthy marker, in which case we fall back to the tick's ``meta.anchor`` (the
    single anchored section). Returns ``[]`` when the tick is not a backfill run
    (or names no resolvable target). Cached under ``extras['backfill_targets']``
    so the predicate and the builder share one query."""
    if "backfill_targets" in ctx.extras:
        return ctx.extras["backfill_targets"]
    targets: list[str] = []
    if ctx.store is not None:
        with ctx.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta->'backfill', meta->>'anchor' FROM refs WHERE ref_id = %s",
                (ctx.ref_id,),
            ).fetchone()
        spec = row[0] if row else None
        anchor = ((row[1] if row else None) or "").lstrip("¶").strip() or None
        if spec is not None:
            if isinstance(spec, dict):
                raw = spec.get("targets") or []
                targets = [str(t).strip() for t in raw if str(t).strip()]
            if not targets and anchor:
                targets = [anchor]
    ctx.extras["backfill_targets"] = targets
    return targets


def has_backfill(ctx: AssemblyContext) -> bool:
    """True when this tick is a source-backfill run (``meta.backfill`` set with a
    resolvable target).

    Gates the ``backfill`` block — the recall workspace (uncited-but-relevant
    corpus sources for the target sections) plus the weave/dismiss/request
    instructions. Like reviewer-mode, it specialises a generic ``plan_tick`` in
    the variable layer; no separate job_type."""
    return bool(_backfill_targets(ctx))


def _project_plan(ctx: AssemblyContext) -> tuple[int, str] | None:
    """The ``(plan_ref_id, slug)`` of the ``plan`` bound to this tick's
    project subtree (a ``plan-of`` link), memoised.

    Walks the ancestry up from ``ref_id`` for a ``plan-of`` edge into the
    subtree — the same shape as ``planner_prompt.bound_draft`` for the
    draft. ``None`` when the project has no plan. Cached under
    ``extras['project_plan']`` so the predicate and the builder share the
    one query."""
    if "project_plan" in ctx.extras:
        return ctx.extras["project_plan"]
    result: tuple[int, str] | None = None
    if ctx.store is not None:
        with ctx.store.pool.connection() as conn:
            row = conn.execute(
                """
                WITH RECURSIVE anc AS (
                    SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                    UNION ALL
                    SELECT r.ref_id, r.parent_id
                      FROM refs r JOIN anc a ON r.ref_id = a.parent_id
                )
                SELECT l.src_ref_id,
                       (SELECT id_value FROM ref_identifiers ri
                         WHERE ri.ref_id = l.src_ref_id AND ri.id_kind = 'cite_key'
                         ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug
                  FROM links l JOIN refs pl ON pl.ref_id = l.src_ref_id
                 WHERE l.relation = 'plan-of'
                   AND l.dst_ref_id IN (SELECT ref_id FROM anc)
                   AND pl.kind = 'plan' AND pl.retired_at IS NULL
                 LIMIT 1
                """,
                (ctx.ref_id,),
            ).fetchone()
        if row is not None:
            result = (int(row[0]), str(row[1] or f"pl{row[0]}"))
    ctx.extras["project_plan"] = result
    return result


def has_plan(ctx: AssemblyContext) -> bool:
    """True when this tick's project owns a ``plan`` — its
    reasoning / decision ledger.

    Gates the plan-outline injection block so a tick reads the recorded
    decisions it must respect — e.g. the patent freedom-to-operate scoping
    ledger (`me690333`) — without having to
    fetch the plan itself."""
    return _project_plan(ctx) is not None


def _bound_draft_ref(ctx: AssemblyContext) -> tuple[int, str, str] | None:
    """The ``(draft_ref_id, ident, title)`` of the draft bound to this
    tick's project subtree, memoised in extras.

    Mirrors ``precis.workers.planner_prompt.bound_draft``'s recursive
    ancestry walk (a ``draft-of`` link from the draft onto a node in
    ``ctx.ref_id``'s ancestry) but also keeps the numeric ``draft_ref_id``
    — the ``sources`` builder needs the id to query chunks/candidates,
    not just the display string. ``ident`` is the draft's ``cite_key``
    slug, falling back to the bare ref_id. Cached under
    ``extras['draft_ref']`` so the predicate and the builder share one
    query. ``None`` when there's no store or no draft bound."""
    if "draft_ref" in ctx.extras:
        return ctx.extras["draft_ref"]
    result: tuple[int, str, str] | None = None
    if ctx.store is not None:
        with ctx.store.pool.connection() as conn:
            row = conn.execute(
                """
                WITH RECURSIVE anc AS (
                    SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                    UNION ALL
                    SELECT r.ref_id, r.parent_id
                      FROM refs r JOIN anc a ON r.ref_id = a.parent_id
                )
                SELECT l.src_ref_id, dr.title,
                       (SELECT id_value FROM ref_identifiers ri
                         WHERE ri.ref_id = l.src_ref_id AND ri.id_kind = 'cite_key'
                         ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug
                  FROM links l JOIN refs dr ON dr.ref_id = l.src_ref_id
                 WHERE l.relation = 'draft-of'
                   AND l.dst_ref_id IN (SELECT ref_id FROM anc)
                   AND dr.retired_at IS NULL
                 LIMIT 1
                """,
                (ctx.ref_id,),
            ).fetchone()
        if row is not None:
            src, title, slug = row
            result = (int(src), str(slug or src), str(title or ""))
    ctx.extras["draft_ref"] = result
    return result


def needs_sources(ctx: AssemblyContext) -> bool:
    """True for a plain draft-bound tick — no anchor, no review, no
    backfill shape, but a draft bound to the subtree.

    Gates the pre-rendered source-material block (draft state + existing
    citations + candidate corpus sources) for the plain draft-bound
    writing/research tick — the anchored / review / backfill tick shapes
    already carry their own content blocks, and a todo with no bound
    draft must not inherit a document payload."""
    return (
        not has_anchor(ctx)
        and not has_review(ctx)
        and not has_backfill(ctx)
        and _bound_draft_ref(ctx) is not None
    )


#: The named-predicate registry. ``applies_when`` strings resolve here;
#: an unknown name is a programming error (caught by the totality test),
#: not a silent always-true.
PREDICATES: dict[str, Callable[[AssemblyContext], bool]] = {
    "has_anchor": has_anchor,
    "has_styled_anchor": has_styled_anchor,
    "has_review": has_review,
    "has_backfill": has_backfill,
    "is_patent": is_patent,
    "has_doc_scaffold": has_doc_scaffold,
    "has_plan": has_plan,
    "needs_sources": needs_sources,
}


def evaluate(name: str, ctx: AssemblyContext) -> bool:
    """Resolve and run a named predicate; raise on an unknown name."""
    try:
        pred = PREDICATES[name]
    except KeyError:
        raise KeyError(
            f"unknown applies_when predicate {name!r}; "
            f"known: {', '.join(sorted(PREDICATES))}"
        ) from None
    return pred(ctx)


__all__ = [
    "PREDICATES",
    "evaluate",
    "has_anchor",
    "has_backfill",
    "has_doc_scaffold",
    "has_plan",
    "has_review",
    "has_styled_anchor",
    "is_patent",
    "needs_sources",
]
