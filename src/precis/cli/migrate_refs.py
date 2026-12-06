"""``precis migrate-refs`` — rewrite legacy ref forms to universal handles.

One-off (re-runnable) data migration that unifies the *old* inline
reference grammars onto the single computed-handle form:

* a bare ``kind:ident`` mention (``memory:6184`` / ``finding:abc123``)
  → ``[me6184]`` / ``[fi42]``;
* an authoring link ``[[memory:6184]]`` → ``[me6184]``;
* a display link ``[label](memory:6184)`` → ``[label](me6184)``;
* a legacy draft cross-ref ``[¶<base58>]`` → ``[dc<chunk_id>]`` (and the
  same target inside a ``[label](¶<base58>)`` display link; a
  ``¶``-sigiled universal handle such as ``[¶dc5]`` loses just the
  sigil).

Deliberately **left alone**: ``paper:`` mentions and ``[§slug~n]``
citations (these stay the bibliography-keyed citation form), bare paper
cite_keys, conv handles, already-migrated ``[xx<id>]`` handles, and any
mention whose ``ident`` does not resolve to a live ref (so over-firing
prose like ``time:30`` is never touched — every rewrite is
resolution-gated).

Scope: **drafts** (live draft chunks, rewritten via ``edit_text`` so the
embedding/link cascade re-derives) and **thoughts** (``memory`` bodies —
the ``memory_body`` chunk, rewritten via the memory ``edit`` verb so the
body chunk re-embeds and auto-mention links re-sync). Papers, jobs, convs
and other body chunks are out of scope and reported as skipped.

Dry-run by default: prints the planned rewrites — how many references it
would rewrite and how many candidate references it cannot resolve (a
``¶`` token no live chunk claims, an allowlist ``kind:ident`` with no
live ref) — and writes nothing. Pass ``--apply`` to commit. Re-running
``--apply`` is safe and idempotent (an already-migrated body no longer
matches).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.cli._common import resolve_dsn
from precis.utils import draft_markup, handle_registry, mentions

if TYPE_CHECKING:
    from precis.store.store import Store

# Kinds whose bare ``kind:ident`` mention we rewrite. The full linkify
# allowlist minus ``paper`` (its mentions are citations, left as-is), the
# low-signal kinds the grammar already suppresses, and the codeless
# kinds — a kind with no handle code can never emit the ``[xx<id>]``
# rewrite, so ``time:30``-shaped prose is never a candidate (it is not
# reported as unresolved either).
_REWRITE_KINDS: frozenset[str] = frozenset(
    mentions.LINKIFY_KINDS
    - mentions.LOW_SIGNAL_KINDS
    - {"paper"}
    - set(handle_registry.CODELESS_KINDS)
)

# One pass over the three bracket shapes (authoring / display / bare) plus
# the bare ``kind:ident`` mention — same precedence the LaTeX exporter
# uses, so a ``kind:ref`` *inside* a bracket is consumed by the bracket
# branch (not double-rewritten). Group names are inherited from the
# sub-patterns: auth | (disp,tgt) | bare | (kind,id,chunk).
_COMBINED = re.compile(
    mentions.AUTHORING_PATTERN.pattern
    + "|"
    + mentions.DISPLAY_LINK_PATTERN.pattern
    + "|"
    + mentions.BARE_BRACKET_REF_PATTERN.pattern
    + "|"
    + mentions.REF_PATTERN.pattern
)

# Cheap SQL pre-filter: a row is a candidate iff it carries a rewriteable
# ``kind:`` prefix or a legacy pilcrow. Keeps the scan off the whole
# corpus; ``rewrite`` makes the real decision per row.
_PREFILTER = "(\\m(" + "|".join(sorted(_REWRITE_KINDS)) + "):)|¶"

# Resolvers: ``(kind, ident) -> handle | None`` and ``¶-token ->
# dc-handle | None``.
RecordResolver = Callable[[str, str], "str | None"]
ChunkResolver = Callable[[str], "str | None"]


# ── pure rewrite core (no DB; resolvers injected) ─────────────────────


def _ref_handle(
    kind: str, ident: str, chunk: str | None, resolve_record: RecordResolver
) -> str | None:
    """Handle for a ``kind:ident(~chunk)?`` mention, or ``None`` to leave
    it untouched (paper citation, off-allowlist prose, chunk-addressed
    mention that can't ride a bare handle, or an ident that doesn't
    resolve)."""
    if kind not in _REWRITE_KINDS:
        return None
    if chunk:  # a ~chunk suffix has no bare-handle form — leave it
        return None
    return resolve_record(kind, ident.lstrip("#"))


def _address_to_handle(
    addr: str, resolve_record: RecordResolver, resolve_chunk: ChunkResolver
) -> str | None:
    """Handle for a link *target* — either a ``¶<base58>`` draft xref or a
    ``kind:ident`` mention. ``None`` for anything else (URL, ``§`` cite,
    already-migrated handle)."""
    if addr.startswith("¶"):
        return resolve_chunk(addr[1:])
    m = mentions.REF_PATTERN.fullmatch(addr)
    if m is None:
        return None
    return _ref_handle(m.group("kind"), m.group("id"), m.group("chunk"), resolve_record)


def _candidate(addr: str) -> bool:
    """Is ``addr`` a form *meant* to migrate (so a resolver miss counts
    as an unresolved reference, not just prose the grammar caught)?"""
    if addr.startswith("¶"):
        return True
    m = mentions.REF_PATTERN.fullmatch(addr)
    return m is not None and m.group("kind") in _REWRITE_KINDS


def _rewrite_match(
    m: re.Match[str],
    resolve_record: RecordResolver,
    resolve_chunk: ChunkResolver,
) -> tuple[str, str | None]:
    """One grammar match → ``(replacement, unresolved)`` — ``unresolved``
    is the matched span when it named a rewriteable form but no resolver
    produced a handle, else ``None``."""
    whole = m.group(0)
    # [[address]] authoring link → bare [handle]
    if m.group("auth") is not None:
        addr = m.group("auth").strip()
        h = _address_to_handle(addr, resolve_record, resolve_chunk)
        return (
            f"[{h}]" if h else whole,
            whole if h is None and _candidate(addr) else None,
        )
    # [label](target) display link → [label](handle)
    if m.group("tgt") is not None:
        addr = m.group("tgt").strip()
        h = _address_to_handle(addr, resolve_record, resolve_chunk)
        return (
            f"[{m.group('disp')}]({h})" if h else whole,
            whole if h is None and _candidate(addr) else None,
        )
    # [bare] bracketed ref — only the legacy ¶ form migrates
    if m.group("bare") is not None:
        bare = m.group("bare")
        if bare.startswith("¶"):
            h = resolve_chunk(bare[1:])
            return (f"[{h}]" if h else whole, whole if h is None else None)
        return whole, None  # §cite or an already-migrated [xx<id>] handle
    # bare kind:ident mention → [handle]
    if m.group("kind") is not None:
        kind = m.group("kind")
        h = _ref_handle(kind, m.group("id"), m.group("chunk"), resolve_record)
        if h is not None:
            return f"[{h}]", None
        return whole, whole if kind in _REWRITE_KINDS else None
    return whole, None


def rewrite(
    text: str,
    *,
    resolve_record: RecordResolver,
    resolve_chunk: ChunkResolver,
) -> tuple[str, list[tuple[str, str]], list[str]]:
    """Rewrite every legacy ref form in ``text``. Returns
    ``(new_text, changes, unresolved)``: ``changes`` is the list of
    ``(old_span, new_span)`` substitutions made (empty ⇒ no change),
    ``unresolved`` the spans that named a rewriteable form but no live
    target — left in place, reported for the dry-run."""
    changes: list[tuple[str, str]] = []
    unresolved: list[str] = []

    def _sub(m: re.Match[str]) -> str:
        new, miss = _rewrite_match(m, resolve_record, resolve_chunk)
        if miss is not None:
            unresolved.append(miss)
        if new != m.group(0):
            changes.append((m.group(0), new))
        return new

    return _COMBINED.sub(_sub, text), changes, unresolved


# ── store-bound resolvers ─────────────────────────────────────────────


def _make_resolvers(store: Store) -> tuple[RecordResolver, ChunkResolver]:
    def resolve_record(_kind: str, ident: str) -> str | None:
        ref = mentions.resolve_handle_ref(store, ident)
        if ref is None or getattr(ref, "retired_at", None) is not None:
            return None
        # The actual kind wins (a ``memory:6184`` whose row is really a
        # finding formats as ``fi6184``) — matching read-time resolution.
        return handle_registry.try_format(ref.kind, ref.id)

    def resolve_chunk(token: str) -> str | None:
        # Same live-target precedence as the read-time resolver
        # (``draft_markup._resolve_reference``): a ¶-sigiled universal
        # handle whose decimal target is gone falls through to the opaque
        # anchor. For a live target, emit the spelling the bare-bracket
        # grammar accepts even when the source used a mixed-case prefix.
        parsed = handle_registry.parse(token)
        if (
            parsed is not None
            and draft_markup.resolve_universal_handle(store, token) is not None
        ):
            kind, is_chunk, pk = parsed
            canonical = handle_registry.format_handle(kind, pk, chunk=is_chunk)
            _, selector = handle_registry.split_selector(token)
            return f"{canonical}~{selector}" if selector is not None else canonical
        # The opaque base-58 anchor resolves through the kept
        # ``chunks.handle`` column (gr693825 — it drops only after this
        # run converts stored references); retired chunks do not resolve.
        with store.pool.connection() as conn:
            row = conn.execute(
                """SELECT c.chunk_id, r.kind
                     FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                    WHERE c.handle = %s AND c.retired_at IS NULL""",
                (token,),
            ).fetchone()
        if row is None:
            return None
        return handle_registry.try_format(row[1], int(row[0]), chunk=True)

    return resolve_record, resolve_chunk


# ── scan + apply ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Change:
    """One target whose text changes. ``ident`` is the draft chunk handle
    or the memory ``ref_id``; ``changes`` is the clean ``(old → new)`` span
    list for the dry-run report, ``unresolved`` the rewriteable-form spans
    that named no live target (left in place verbatim)."""

    ident: Any
    old: str
    new: str
    changes: list[tuple[str, str]]
    unresolved: list[str]


def _scan_drafts(store: Store) -> list[Change]:
    """A :class:`Change` for every live draft chunk whose text changes."""
    resolve_record, resolve_chunk = _make_resolvers(store)
    with store.pool.connection() as conn:
        rows = conn.execute(
            """SELECT c.chunk_id, c.text
                 FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                WHERE r.kind = 'draft' AND r.retired_at IS NULL
                  AND c.retired_at IS NULL AND c.pos IS NOT NULL
                  AND c.text ~ %s
                ORDER BY c.chunk_id""",
            (_PREFILTER,),
        ).fetchall()
    out: list[Change] = []
    for chunk_id, text in rows:
        new, changes, unresolved = rewrite(
            text, resolve_record=resolve_record, resolve_chunk=resolve_chunk
        )
        if changes or unresolved:
            out.append(Change(f"dc{chunk_id}", text, new, changes, unresolved))
    return out


def _scan_memories(store: Store) -> list[Change]:
    """A :class:`Change` for every live memory whose body changes.

    A memory's prose lives in its ``memory_body`` chunk (migration 0050),
    not ``refs.title`` (now a short header) — so scan the chunk. The apply
    side (``handler.edit(id, text=...)``) rewrites that same chunk.
    """
    resolve_record, resolve_chunk = _make_resolvers(store)
    with store.pool.connection() as conn:
        rows = conn.execute(
            """SELECT c.ref_id, c.text
                 FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                WHERE r.kind = 'memory' AND r.retired_at IS NULL
                  AND c.chunk_kind = 'memory_body'
                  AND c.text ~ %s
                ORDER BY c.chunk_id""",
            (_PREFILTER,),
        ).fetchall()
    out: list[Change] = []
    for ref_id, text in rows:
        if not text:
            continue
        new, changes, unresolved = rewrite(
            text, resolve_record=resolve_record, resolve_chunk=resolve_chunk
        )
        if changes or unresolved:
            out.append(Change(int(ref_id), text, new, changes, unresolved))
    return out


def _print_samples(label: str, items: list[Change], n: int = 8) -> None:
    total_spans = sum(len(c.changes) for c in items)
    print(
        f"\n{label}: {len(items)} to rewrite ({total_spans} references)",
        file=sys.stderr,
    )
    for c in items[:n]:
        shown = ", ".join(f"{o} → {x}" for o, x in c.changes[:4])
        more = "" if len(c.changes) <= 4 else f" (+{len(c.changes) - 4})"
        print(f"  {c.ident}: {shown}{more}", file=sys.stderr)
    if len(items) > n:
        print(f"  … and {len(items) - n} more", file=sys.stderr)


def _plan_batch(
    label: str, scanned: list[Change], limit: int | None, n: int = 8
) -> tuple[list[Change], int]:
    rewrites = [c for c in scanned if c.changes][:limit]
    _print_samples(label, rewrites)
    unresolved = [c for c in scanned if c.unresolved]
    count = sum(len(c.unresolved) for c in unresolved)
    if unresolved:
        print(
            f"{label}: {count} unresolved references across {len(unresolved)} items",
            file=sys.stderr,
        )
        for c in unresolved[:n]:
            print(f"  {c.ident}: {' '.join(c.unresolved[:3])}", file=sys.stderr)
        if len(unresolved) > n:
            print(f"  … and {len(unresolved) - n} more", file=sys.stderr)
    return rewrites, count


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the ``migrate-refs`` subparser on ``sub``."""
    p = sub.add_parser(
        "migrate-refs",
        help="Rewrite legacy kind:ref / ¶ references to universal handles.",
        description=(
            "Unify legacy inline references (kind:ident mentions, "
            "[[authoring]] links, [¶base58] draft xrefs) onto the single "
            "[handle] form across draft chunks and memory bodies. Leaves "
            "paper: mentions and [§…] citations. Dry-run by default; pass "
            "--apply to write."
        ),
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Commit changes. Without this flag the command is a dry-run.",
    )
    p.add_argument(
        "--scope",
        choices=("all", "drafts", "thoughts"),
        default="all",
        help="Which corpora to migrate (default: all).",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Rewrite at most N items per scope (default: all).",
    )
    p.add_argument("--database-url", default=None, help="Override PRECIS_DATABASE_URL.")
    return p


def run(args: argparse.Namespace) -> None:
    """Execute ``precis migrate-refs``."""
    from precis.content import stood_down

    if (message := stood_down("memory", "migrate-refs")) and (
        args.scope in ("all", "thoughts")
    ):
        raise SystemExit(message)

    from precis.config import load_config
    from precis.runtime import build_runtime

    cfg = load_config()
    dsn = resolve_dsn(args.database_url, cfg=cfg)
    cfg = cfg.model_copy(update={"database_url": dsn})
    runtime = build_runtime(cfg)
    store = runtime.store
    if store is None:
        print(
            "migrate-refs: no database configured - set PRECIS_DATABASE_URL",
            file=sys.stderr,
        )
        sys.exit(2)

    dry_run = not args.apply
    mode = "DRY-RUN" if dry_run else "APPLY"
    print(
        f"migrate-refs [{mode}]: scope={args.scope} limit={args.limit}", file=sys.stderr
    )

    counts: Counter[str] = Counter()

    if args.scope in ("all", "drafts"):
        drafts, counts["draft_unresolved"] = _plan_batch(
            "draft chunks", _scan_drafts(store), args.limit
        )
        if not dry_run:
            for c in drafts:
                store.drafts.edit_text(c.ident, c.new, source={"tool": "migrate-refs"})
        counts["draft_chunks"] = len(drafts)

    if args.scope in ("all", "thoughts"):
        memories, counts["memory_unresolved"] = _plan_batch(
            "memory bodies", _scan_memories(store), args.limit
        )
        if not dry_run and memories:
            handler = runtime.hub.handler_for("memory")
            if handler is None:
                print(
                    "migrate-refs: 'memory' kind not enabled in this build",
                    file=sys.stderr,
                )
                sys.exit(2)
            for c in memories:
                handler.edit(id=c.ident, mode="replace", text=c.new)
        counts["memory_bodies"] = len(memories)

    print(
        f"\nmigrate-refs [{mode}] done: "
        + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
        file=sys.stderr,
    )
    if dry_run and (counts["draft_chunks"] or counts["memory_bodies"]):
        print("Re-run with --apply to commit.", file=sys.stderr)


__all__ = ["add_parser", "rewrite", "run"]
