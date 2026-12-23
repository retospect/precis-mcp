"""Evaluate supported conditions for summary prompt assembly."""

from __future__ import annotations

from collections.abc import Callable

from precis.utils.prompt.model import AssemblyContext


def _anchor_handle(ctx: AssemblyContext) -> str | None:
    """The change-request anchor handle for this tick, memoised in extras.

    Reads ``refs.meta->>'anchor'`` (the ``dc<id>`` a web change-request
    or per-heading menu filed against), addressed by the ``dc``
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
        handle = ((row[0] if row else None) or "").strip() or None
    ctx.extras["anchor"] = handle
    return handle


def has_anchor(ctx: AssemblyContext) -> bool:
    """True when this tick is anchored to a specific draft chunk.

    Gates the ``doc_context`` window/references table — it is meaningless
    without an anchor to centre on."""
    return _anchor_handle(ctx) is not None


PREDICATES: dict[str, Callable[[AssemblyContext], bool]] = {"has_anchor": has_anchor}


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
