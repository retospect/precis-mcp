"""Store ops for the `draft` kind: create/add/read core (edit/move/retire alongside).

Drafts use chunk columns ingest never touches — `pos`
(fractional sibling order), `parent_chunk_id`, `content_sha`,
`retired_at` — hence their own composed sub-store, :class:`DraftStore`
(`store.drafts`), holding a :class:`~precis.store.core.StoreCore` ref
rather than mixing into ``Store``. Every structural write logs a
`chunk_events` row. Its insert trigger rolls the event time up to the
owning draft's ``refs.updated_at`` so reader headers and modified-order
search agree, including metadata-only and structural edits. Machine
(derived) writes — figure data-package refresh, ``draft_refresh``,
``doctor_tick`` — also log events, but mark them ``source.derived=true``
and the trigger skips them, so scheduled refreshes and lazy re-renders
never masquerade as authored edits.

``Store`` carries no flat delegation for drafts — reached only as
``store.drafts.*`` (the migration this module itself once needed is
done; see `me690468`). One level
down, the same carve is mid-flight: the review ledger (``record_review``,
``reviewable_chunks``, ...) is carved into
:class:`~precis.store._draft_review_ops.DraftReviewStore`
(``store.drafts.review``), and *this* module still exposes every review
method flatly (``store.drafts.record_review(...)``) via a transitional
delegation block below, deleted per call site as callers migrate to
``store.drafts.review.*``.

Chunk addressing is the universal handle — ``dc<id>`` (draft), ``pe<id>``
(plan), ``mk<id>`` (make), ``fn<id>`` (figure), ``mn<id>`` (mermaid) —
keyed on ``chunk_id``. ADR 0032's manuscript-only base-62 encoding is
withdrawn (gr693825, Reto 2026-11-17). ADR 0033's opaque
``¶<base58>`` mint is retired from the write path. The
``chunks.handle`` column itself stays until a follow-up drops it:
stored ``¶<base58>`` / bare-base58 references keep resolving through it
(:meth:`DraftStore.get_draft_chunk`'s fallback, the export ``¶`` paths,
``migrate-refs``'s converter) until ``precis migrate-refs`` has rewritten
them to the owner's universal chunk handle. The prefix is part of the
address. Mutators verify it against the owning ref's kind
(``_pk_kind``/``_row`` — ``pe5`` cannot
name a draft-owned chunk 5, a ``pc`` address is foreign), and
:meth:`DraftStore.get_draft_chunk` resolves a handle only inside its
declared namespace.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import struct
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from functools import cached_property, wraps
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from precis.draft import mdlist
from precis.draft.separators import SEPARATOR_STYLES
from precis.errors import BadInput, Gone, NotFound
from precis.store._draft_review_ops import (
    ChunkReviewEntry,
    DraftReviewRow,
    DraftReviewStore,
    ReviewableChunk,
)
from precis.store._secret_scope import secret_fence, secret_fence_for
from precis.store.core import StoreCore
from precis.store.types import ResolvedHandle
from precis.utils import handle_registry
from precis.utils.callform import render_verb
from precis.utils.db_retry import retry_locked
from precis.utils.fractional import key_between, n_keys_between
from precis.utils.handles import is_handle

_log = logging.getLogger(__name__)

_MAX_PK = 2**63 - 1
# Over-approximate typed and legacy numeric pointers for the SQL walk.
# The Python resolver still validates the complete pointer.
_SUCCESSOR_DIGITS_SQL = (
    "replace(regexp_replace(split_part(r.successor, '~', 1), "
    "'^[[:space:]]*[[:alpha:]]{2}', ''), '_', '')"
)
_SUCCESSOR_ID_SQL = (
    f"CASE WHEN pg_input_is_valid({_SUCCESSOR_DIGITS_SQL}, 'bigint') "
    f"THEN ({_SUCCESSOR_DIGITS_SQL})::bigint END"
)

if TYPE_CHECKING:
    from precis.store.store import Store

#: Re-exported so review-fanout code (the persona × chunk-kind mapping,
#: ``quest/review_fanout.py``) imports it off this module rather than
#: reaching into ``utils.wordcount`` directly — but ``wordcount.py``
#: stays the one place the set is *defined* (it must stay
#: store-independent), so this is the single source of truth, not a
#: second drifting copy. The actual consumer moved to
#: :mod:`precis.store._draft_review_ops` (``review_rollup_for_draft``)
#: with the rest of the review surface; the explicit ``as`` re-export
#: below keeps this an intentional public name, not dead code.
from precis.utils.wordcount import PROSE_CHUNK_KINDS as PROSE_CHUNK_KINDS

#: ``expect_table`` sentinel for :meth:`DraftStore.edit_text` — marks
#: "no meta.table compare-and-swap requested" so a plain ``None`` stays
#: meaningful ("expect no stored table").
_TABLE_UNSET: Any = object()

#: An ``ask-user`` / ``halt`` tag value of the form ``see-chunk-N`` is a
#: redirect handle: the real (long / whitespaced) prose lives in a
#: ``tag_overflow`` chunk at ``ord = N`` on the ref
#: (handlers._tag_redirect.redirect_long_tag_values).
_SEE_CHUNK_RE = re.compile(r"^see-chunk-(\d+)$")

#: Above this many characters of concatenated prose, skip the inline
#: Schwartz-Hearst abbreviation scan in ``defined_abbrevs`` (regex over the
#: whole draft — multi-second on a 1M+ char draft). Explicit ``term``
#: chunks still populate the glossary; only the auto-detected inline pairs
#: are dropped for very large drafts.
_ABBREV_INLINE_SCAN_CAP = 300_000

_TODO_ANCHOR_JOIN = (
    "CROSS JOIN LATERAL (VALUES (regexp_replace("
    "  LOWER(r.meta->>'anchor'), '^(¶?[a-z]{2})0+([0-9]+)$', "
    r"  '\1\2'))) AS a(decimal_anchor) "
)
_TODO_ANCHOR_MATCH = "(r.meta->>'anchor' = ANY(%s) OR a.decimal_anchor = ANY(%s))"


#: Request lifecycle ordering for :meth:`DraftStore.anchored_todos` — active
#: first, then done/abandoned (which now *persist* so you can click in and
#: debug the LLM run, rather than vanishing on completion).
_REQUEST_ORDER = {"open": 0, "scheduled": 1, "doing": 2, "paused": 3}


def content_sha(text: str) -> str:
    """Hash of the resolved-for-search text (markers are stripped later;
    for now the raw source). Drives per-consumer re-derivation."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _event_source(source: dict[str, Any] | None) -> Jsonb:
    """One ``chunk_events.source`` payload: the caller's event fields plus
    the active write context's attribution (``writer`` stamp, ``model``).

    A draft edit through an MCP session leaves no ``agentlog`` run, so
    the writer stamp lives on the event itself — the export's generated
    "AI contributions" section rolls these up (gr725421). The context's
    fields win over a caller-supplied ``source`` key of the same name, so
    a caller cannot spoof the stamp."""
    from precis.store.revision_context import current_revision_context

    ctx = current_revision_context()
    out = dict(source or {})
    if ctx is None:
        return Jsonb(out)
    if ctx.writer:
        out["writer"] = ctx.writer
    if ctx.model:
        out["model"] = ctx.model
    return Jsonb(out)


def own_content_sha(texts: Iterable[str]) -> str:
    """The ``mode='replace-content'`` span sha: ``content_sha`` over the
    block's own-content chunk texts joined by a blank line (the same
    separator the chunk read view prints between blocks). What
    ``get`` shows as ``span-sha:`` on a heading and what
    ``replace_block_content``'s ``base_sha`` prefix-matches. For a
    non-heading block the span is one chunk, so this is its plain
    ``sha:``."""
    return content_sha("\n\n".join(texts))


#: First-line ATX heading in replacement markdown (``# Title`` …
#: ``###### Title``, optional closing hashes). Requires a space after the
#: hashes — ``#foo`` is plain text, not a heading, same as CommonMark.
_HEADING_LINE_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")


#: Chunk kinds a ``replace_block_content`` retire may contain — exactly
#: what its markdown ``text=`` recreates on re-insert: plain paragraphs
#: and list trees. Anything else (figure, table, term, callout, …)
#: carries structure plain markdown cannot express; retiring it would
#: silently downgrade or destroy it, so the op refuses and names the
#: offenders instead.
_REPLACEABLE_CHUNK_KINDS = frozenset({"paragraph", "ulist", "olist", "item"})


#: Keys a ``move=`` intent may carry (``first``/``last`` pick the slot —
#: under ``into`` or at the root — ``before``/``after`` anchor beside a
#: sibling). Anything outside the grammar used to be silently dropped
#: while the chunk flattened to the root end (gr572842: ``move={'parent':
#: 'dcN'}`` reported "moved" but never reparented), so
#: :meth:`DraftStore._resolve_move` refuses out-of-grammar keys and
#: contradictory combinations instead.
_MOVE_KEYS = frozenset({"before", "after", "into", "first", "last"})

#: The valid ``move=`` forms, rendered as ``options=`` on a refusal.
_MOVE_FORMS: tuple[str, ...] = (
    "{'before'|'after': '<chunk handle>'} — beside the anchor, under its parent",
    "{'into': '<chunk handle>'} — under it; 'first'/'last' picks the slot",
    "{'first'|'last': True} or {} — start / end of the root level",
)


#: Intra-draft chunk cross-refs as they appear *in prose* — the bare
#: bracket handle ``[dc41]``, the display-link target ``](dc41)`` (the
#: ``[cap]`` half is left intact), and the two retired ``¶``-sigiled
#: forms (``[¶dc41]`` / ``](¶dc41)``, and the opaque ``[¶<base58>]`` /
#: ``](¶<base58>)`` anchor that still resolves through the kept
#: ``chunks.handle`` column, gr693825). Only these forms are
#: document-internal (not graph edges), so :meth:`fork_draft`'s link
#: remap never touches them — see :func:`_remap_intra_draft_xrefs`.
_DRAFT_XREF_REMAP_RE = re.compile(
    r"\[dc(?P<bare>\d+)\]"
    r"|\]\(dc(?P<tgt>\d+)"
    r"|\[¶(?P<legacy>[^\[\]]+)\]"
    r"|\]\(¶(?P<plegacy>[^\s\)]+)"
)


def _remap_intra_draft_xrefs(
    text: str,
    id_map: dict[int, int],
    handle_to_new_id: dict[str, int],
    claimed_elsewhere: Mapping[str, str] | None = None,
    claimed_mints: Mapping[str, str] | None = None,
) -> str:
    """Rewrite in-prose intra-draft cross-refs (``[dc<id>]``,
    ``[cap](dc<id>)``, ``[¶dc<id>]`` / ``[cap](¶dc<id>)``, legacy
    ``[¶<base58>]`` / ``[cap](¶<base58>)``) onto copied chunks, for
    :meth:`fork_draft`. These are document-internal (chunk text, not
    ``links``), so the fork's link remap can't reach them — copied
    verbatim they'd point at the source draft. ``id_map`` (old chunk_id →
    new) remaps ``dc<id>``; legacy ``¶`` anchors remap via
    ``handle_to_new_id``, and every ``¶``-sigiled form normalises to the
    bare ``[dc<id>]``. A cross-draft ``[dc<id>]`` (chunk_id absent from
    both maps) is left alone. ``claimed_elsewhere`` maps each
    decimal-claimed token's NORMALIZED form to the canonical handle its
    live owner resolves to OUTSIDE the source draft (the same
    universal-first precedence :meth:`resolve_chunk_token` applies — a
    legacy mint can collide with the decimal grammar, gr582947): a
    ``¶Me1234`` resolving to a live memory normalises to ``[me1234]``
    and a ``¶dc<N>`` owned by another draft to ``[dcN]`` — never the copy
    of the source chunk that happens to carry the colliding mint.
    ``claimed_mints`` is the same claim for winners reached through the
    retired ``chunks.handle`` mint — keyed by the token's EXACT spelling
    because a mint is case-sensitive (``chunks.handle`` is unique but not
    case-folded: ``Me1234`` and ``me1234`` can mint different chunks)."""

    def _pilcrow(token: str) -> str | None:
        """A ``¶``-sigiled target → its new handle, or ``None``:
        ``¶dc<N>`` is the universal handle in disguise — the source's own
        chunk N remaps via ``id_map`` first; then ``claimed_elsewhere``
        names the winner the decimal grammar resolves OUTSIDE the source
        (a ``¶Me1234`` on a live memory, a ``¶dc<N>`` on another draft, a
        ``¶Pc1234`` on a live paper chunk); then ``claimed_mints`` the
        winner an external OPAQUE mint resolves to (exact spelling — a
        case-fold would rewrite two distinct mints to one chunk); only
        what neither claims falls to the opaque map — a legacy mint can
        collide with the decimal grammar (gr582947), and the copied ref
        would otherwise keep pointing at the source draft. A ``~<sel>``
        selector survives every rewrite."""
        base, tilde, sel = token.partition("~")
        suffix = f"~{sel}" if tilde else ""
        m = re.fullmatch(r"(?i)dc(\d+)", base)
        if m is not None:
            new = id_map.get(int(m.group(1)))
            if new is not None:
                return f"dc{new}{suffix}"
        claimed = (claimed_elsewhere or {}).get(handle_registry.normalize(token))
        if claimed is not None:
            return claimed
        claimed = (claimed_mints or {}).get(token)
        if claimed is not None:
            return claimed
        new = handle_to_new_id.get(base)
        return f"dc{new}{suffix}" if new is not None else None

    def _sub(m: re.Match[str]) -> str:
        bare = m.group("bare")
        if bare is not None:
            new = id_map.get(int(bare))
            return f"[dc{new}]" if new is not None else m.group(0)
        tgt = m.group("tgt")
        if tgt is not None:
            new = id_map.get(int(tgt))
            return f"](dc{new}" if new is not None else m.group(0)
        legacy = m.group("legacy")
        if legacy is not None:
            new_h = _pilcrow(legacy)
            return f"[{new_h}]" if new_h is not None else m.group(0)
        ptgt = m.group("plegacy")
        assert ptgt is not None
        new_h = _pilcrow(ptgt)
        return f"]({new_h}" if new_h is not None else m.group(0)

    return _DRAFT_XREF_REMAP_RE.sub(_sub, text)


@dataclass(frozen=True, slots=True)
class DraftChunk:
    chunk_id: int
    ref_id: int
    chunk_kind: str
    text: str
    pos: str
    parent_chunk_id: int | None
    depth: int
    meta: dict[str, Any] = field(default_factory=dict)
    #: Owning ref kind. Legacy mints can also belong to non-draft chunks.
    #: Drives the ``.dc`` handle code so plan chunks render ``pe<id>`` while
    #: drafts stay ``dc<id>``. The chunk *columns* are identical; only the
    #: handle namespace differs.
    kind: str = "draft"
    #: ``retired_at IS NOT NULL`` — the chunk is no longer part of the draft
    #: (excluded from reading order, search, and export) but stays directly
    #: addressable by handle (:meth:`get_draft_chunk` is live-or-retired,
    #: gripe 49153). Only populated on the direct-address path; bulk readers
    #: filter retired rows in SQL and leave the default False (gr192827:
    #: an undisclosed retired chunk reads as a search bug).
    retired: bool = False
    #: The retired opaque ``chunks.handle`` value (the ``¶<base58>``
    #: anchor, gr693825) — read-only, ``None`` for chunks minted after the
    #: address moved to ``dc<id>``; kept so stored ``¶<base58>`` references
    #: still resolve (export ``legacy_map``, the ``chunks.handle``
    #: fallbacks) until ``migrate-refs`` converts them.
    base58: str | None = None
    #: Ordinal for direct-address readers (e.g. the paper PDF redirect).
    chunk_ord: int | None = None

    @property
    def dc(self) -> str:
        """Universal handle for this chunk (``dc42`` for a draft,
        ``pe42`` for a plan). The agent-facing address."""
        return handle_registry.format_handle(self.kind, self.chunk_id, chunk=True)

    @property
    def handle(self) -> str:
        """Alias of :attr:`dc` — the universal handle is the address a
        draft chunk answers to; the opaque ``chunks.handle`` column value
        (retired, gr693825) is :attr:`base58`, populated only for chunks
        minted under the old scheme."""
        return self.dc


@dataclass(frozen=True, slots=True)
class TocEntry:
    """A TOC heading, enriched with its gist (llm summary) and keywords
    when present. ``depth`` is relative to the TOC root; the §-number is
    computed by the renderer from the depth sequence."""

    depth: int
    title: str
    keywords: list[str]
    gist: str | None
    chunk_id: int = 0
    #: Owning ref kind — ``'draft'`` (default) or ``'plan'``;
    #: drives the ``.dc`` handle code (see :class:`DraftChunk`).
    kind: str = "draft"

    @property
    def dc(self) -> str:
        """Universal handle for this heading (``dc42`` draft /
        ``pe42`` plan)."""
        return handle_registry.format_handle(self.kind, self.chunk_id, chunk=True)

    @property
    def handle(self) -> str:
        """Alias of :attr:`dc` (see :attr:`DraftChunk.handle`)."""
        return self.dc


@dataclass(frozen=True, slots=True)
class DraftWorkItem:
    """An open todo working on this draft (walked draft→project→subtree),
    with child-job status and whether a failure bubble *blocks* it.
    Surfaces stuck enrichment work in the draft outline instead of
    burying it in the todo tree."""

    todo_id: int
    title: str
    blocked: bool  # carries an OPEN:child-failed:* bubble
    jobs: tuple[tuple[int, str], ...]  # (job_ref_id, status) for child jobs
    # Raw ``ask-user[:question]`` tag values on this todo — work that is
    # waiting on a human answer. Surfaced inline in the draft so the
    # operator answers in place instead of hunting the Asks/alerts tab.
    asks: tuple[str, ...] = ()


def _split_blocks(text: str) -> list[str]:
    """Split a multi-paragraph `put` at blank-line boundaries; trim.
    (Block elements like fenced code aren't special-cased yet.)"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = [p.strip() for p in text.split("\n\n")]
    blocks = [p for p in parts if p]
    return blocks or [text.strip()]


class _AbbrevMixin:
    """Abbreviation detection + ignore-list ops, mixed into
    :class:`DraftStore` (split out for legibility). ``self`` is a
    ``DraftStore`` at runtime; the stubs below are the mixin
    forward-declaration so mypy type-checks this class standalone."""

    pool: Any
    tx: Any
    add_chunks: Any  # provided by DraftStore
    reading_order: Any  # provided by DraftStore
    move_chunk: Any  # provided by DraftStore
    retire_chunk: Any  # provided by DraftStore
    _children: Any  # provided by DraftStore

    def ensure_glossary_heading(self, ref_id: int) -> str:
        """Back-compat alias for the glossary registry's home heading. Superseded by :meth:`ensure_registry_heading`; kept for the
        draft-importer and any legacy caller."""
        return self.ensure_registry_heading(ref_id, "glossary")

    def ensure_registry_heading(self, ref_id: int, role: str) -> str:
        """``dc<chunk_id>`` handle of the draft's home heading for ``role``
        (``glossary`` / ``parts`` / ``components``) — where ``term`` leaves
        of that registry file.

        Found **by ``meta.registry == role``**, a stable tag surviving a
        heading rename (a text-only match would mint a second duplicate
        heading on rename/import). Failing that, **adopts** a legacy
        text-matched heading (stamps ``meta.registry``) rather than mint a
        duplicate; mints + stamps fresh only as last resort. A
        one-per-role reconcile then folds any stragglers."""
        from precis.draft import registry as _reg

        with self.pool.connection() as conn:
            # 1. The role-tagged home (earliest by pos if several — the
            #    reconcile below collapses the rest).
            row = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'heading' AND retired_at IS NULL "
                "AND pos IS NOT NULL AND meta->>'registry' = %s "
                "ORDER BY pos LIMIT 1",
                (ref_id, role),
            ).fetchone()
            if row is None:
                # 2. Adopt a legacy text-matched heading — stamp the role on it.
                aliases = list(_reg.LEGACY_HEADING_ALIASES.get(role, frozenset()))
                if aliases:
                    row = conn.execute(
                        "SELECT chunk_id FROM chunks WHERE ref_id = %s "
                        "AND chunk_kind = 'heading' AND retired_at IS NULL "
                        "AND pos IS NOT NULL AND lower(btrim(text)) = ANY(%s) "
                        "ORDER BY pos LIMIT 1",
                        (ref_id, aliases),
                    ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE chunks SET meta = COALESCE(meta, '{}'::jsonb) "
                        "|| jsonb_build_object('registry', %s::text) "
                        "WHERE chunk_id = %s",
                        (role, int(row[0])),
                    )
        if row is not None:
            self._reconcile_registry_headings(ref_id, role)
            return handle_registry.format_handle("draft", int(row[0]), chunk=True)
        # 3. Mint + stamp a fresh home heading at the end of the draft.
        created = self.add_chunks(
            ref_id=ref_id,
            chunk_kind="heading",
            text=_reg.heading_title(role),
            at={"last": True},
            meta={"registry": role},
        )
        return str(created[0].dc)  # dc handle, matching the lookup/adopt paths

    def _reconcile_registry_headings(self, ref_id: int, role: str) -> None:
        """Invariant: at most one registry heading per role per draft. If
        several carry ``meta.registry == role``, keep the earliest-pos one
        canonical, reparent every other's children under it, retire the
        emptied duplicates."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'heading' AND retired_at IS NULL "
                "AND pos IS NOT NULL AND meta->>'registry' = %s "
                "ORDER BY pos",
                (ref_id, role),
            ).fetchall()
        if len(rows) < 2:
            return  # the common path — one home, nothing to fold
        canonical_id = int(rows[0][0])
        canonical = handle_registry.format_handle("draft", canonical_id, chunk=True)
        for (dup_id,) in rows[1:]:
            dup = handle_registry.format_handle("draft", int(dup_id), chunk=True)
            with self.pool.connection() as conn:
                kids = self._children(conn, ref_id, int(dup_id))
            # Move each child under the canonical home (its subtree follows).
            for kid in kids:
                self.move_chunk(
                    kid.dc,
                    {"into": canonical, "last": True},
                    source={"reconcile": f"registry:{role}"},
                )
            # Retire the now-empty duplicate heading.
            self.retire_chunk(dup, source={"reconcile": f"registry:{role}"})

    def parts_callout_map(self, ref_id: int, role: str = "parts") -> dict[str, int]:
        """``{normalized dc-handle: numeral}`` for an ``assign="render"``
        registry. Numerals are **display labels derived from reading-order
        position**, not stored — inserting/reordering a leaf renumbers the
        whole series. Empty for a non-render registry."""
        from precis.draft import registry as _reg

        policy = _reg.policy_for(role)
        if policy.assign != "render":
            return {}
        ordered = [
            c.dc
            for c in self.reading_order(ref_id)
            if c.chunk_kind == "term" and (c.meta or {}).get("registry") == role
        ]
        norm = {
            handle_registry.normalize(h): n
            for h, n in _reg.render_callouts(ordered, policy).items()
        }
        return norm

    def undefined_abbrevs(self, ref_id: int, text: str) -> list[str]:
        """Acronym-shaped tokens in ``text`` not yet defined for this draft —
        no ``term`` chunk ``short``, no inline ``Long Form (ABBR)``
        anywhere in the prose, not on ``meta.abbrev_ignore``. The
        write-hint's complaint set; opus then defines or marks
        not-an-abbrev."""
        from precis.utils.abbreviations import find as _sh_find
        from precis.utils.abbreviations import find_acronyms as _find_acronyms

        cand = _find_acronyms(text)
        if not cand:
            return []
        known: set[str] = set()
        with self.pool.connection() as conn:
            for (short,) in conn.execute(
                "SELECT meta->>'short' FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'term' AND retired_at IS NULL",
                (ref_id,),
            ).fetchall():
                if short:
                    known.add(short)
            mrow = conn.execute(
                "SELECT meta->'abbrev_ignore' FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            if mrow and mrow[0]:
                known |= {str(t) for t in mrow[0]}
            prow = conn.execute(
                "SELECT string_agg(text, ' ') FROM chunks WHERE ref_id = %s "
                "AND ord >= 0 AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
        if prow and prow[0]:
            known |= set(_sh_find(prow[0]).keys())
        return sorted(cand - known)

    def defined_abbrevs(self, ref_id: int) -> dict[str, str]:
        """``{short: long}`` for every abbreviation **defined** in this
        draft — explicit ``term`` chunks (``meta.short`` → text) plus inline
        ``Long Form (ABBR)`` first-uses (Schwartz-Hearst). Explicit terms
        win on a clash. Drives the reader's hover-definition highlight.

        Both exporters (LaTeX ``\\gls``, docx's own ``f"{long} ({short})"``)
        unconditionally append ``"(SHORT)"`` after the long form on first
        use. A regex-derived inline pair can never contain a trailing
        parenthetical (:func:`~precis.utils.abbreviations.find`'s token
        pattern excludes ``(``/``)``), but an explicit ``term`` chunk's
        text is free-form and may itself end in a clarifying aside — so
        that trailing aside is stripped here, not left to double up with
        the exporter's own ``(SHORT)`` (dr173020, reported in the
        exported PDF)."""
        from precis.utils.abbreviations import find as _sh_find
        from precis.utils.abbreviations import strip_trailing_aside

        out: dict[str, str] = {}
        with self.pool.connection() as conn:
            prow = conn.execute(
                "SELECT string_agg(text, ' ') FROM chunks WHERE ref_id = %s "
                "AND ord >= 0 AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            mrow = conn.execute(
                "SELECT meta->'abbrev_ignore' FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            # A token the author silenced via ``add_abbrev_ignore`` (a false
            # Schwartz-Hearst hit) is not an abbreviation of this draft — it
            # drops *inline-detected* pairs only (and the undefined-abbrev
            # hint), never an explicit ``term`` chunk (gr491597: dr448178's
            # whole glossary was silenced by a stale ignore list).
            ignored = {str(t) for t in mrow[0]} if mrow and mrow[0] else set()
            # Inline pairs first; explicit term chunks overwrite them. The
            # Schwartz-Hearst scan is regex over the *whole* concatenated
            # prose — multi-second on a huge draft (1M+ chars). Above the
            # cap, skip it: the abbreviation highlight is a reader nicety,
            # and explicit ``term`` chunks (below) still give the glossary.
            if prow and prow[0] and len(prow[0]) <= _ABBREV_INLINE_SCAN_CAP:
                out.update(
                    {
                        short: long
                        for short, long in _sh_find(prow[0]).items()
                        if short not in ignored
                    }
                )
            for short, long in conn.execute(
                "SELECT meta->>'short', text FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'term' AND retired_at IS NULL",
                (ref_id,),
            ).fetchall():
                if short and (long or "").strip():
                    out[str(short)] = strip_trailing_aside(str(long).strip())
        # ``X`` and ``Xs`` with the same meaning are one abbreviation (the
        # exporter absorbs a plural ``s``): keep only ``X``.
        for short in [k for k in out if k.endswith("s") and k[:-1] in out]:
            if out[short].lower().rstrip("s") == out[short[:-1]].lower().rstrip("s"):
                del out[short]
        return out

    def defined_terms(self, ref_id: int) -> dict[str, Any]:
        """Rich per-**surface** hover records for every registry ``term``
        leaf — generalizes :meth:`defined_abbrevs`. ``{surface: TermEntry}``:
        a leaf is reachable under each string surface (``meta.short``, every
        ``meta.surface_forms``, ``meta.mpn``, ``meta.abbrev``), all mapping
        to the same record ``{definition, registry?, callout?, mpn?,
        manufacturer?, url?, ordering?, abbrev?}``. Inline ``Long Form
        (ABBR)`` first-uses contribute bare ``{definition}``; explicit
        ``term`` leaves win on a clash. Drives the reader's ``.pa-pop`` hover."""
        from precis.utils.abbreviations import find as _sh_find

        out: dict[str, dict[str, Any]] = {}
        with self.pool.connection() as conn:
            prow = conn.execute(
                "SELECT string_agg(text, ' ') FROM chunks WHERE ref_id = %s "
                "AND ord >= 0 AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            mrow = conn.execute(
                "SELECT meta->'abbrev_ignore' FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            # Same scope as ``defined_abbrevs``: the ignore list drops
            # inline-detected pairs only, never an explicit term leaf.
            ignored = {str(t) for t in mrow[0]} if mrow and mrow[0] else set()
            # Inline pairs first; explicit term leaves overwrite them (same
            # precedence + huge-draft cap as ``defined_abbrevs``).
            if prow and prow[0] and len(prow[0]) <= _ABBREV_INLINE_SCAN_CAP:
                for short, long in _sh_find(prow[0]).items():
                    if short and (long or "").strip() and short not in ignored:
                        out[str(short)] = {"definition": str(long).strip()}
            for meta, text in conn.execute(
                "SELECT meta, text FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'term' AND retired_at IS NULL",
                (ref_id,),
            ).fetchall():
                definition = (text or "").strip()
                if not definition:
                    continue
                m = meta or {}
                entry: dict[str, Any] = {"definition": definition}
                for key in (
                    "registry",
                    "callout",
                    "mpn",
                    "manufacturer",
                    "url",
                    "ordering",
                    "abbrev",
                ):
                    val = m.get(key)
                    if val is not None and val != "":
                        entry[key] = val
                # Every string surface of the leaf routes to the same record.
                surfaces: list[str] = []
                short_form = m.get("short")
                if short_form:
                    surfaces.append(str(short_form))
                for sf in m.get("surface_forms") or []:
                    if sf:
                        surfaces.append(str(sf))
                mpn = m.get("mpn")
                if mpn:
                    surfaces.append(str(mpn))
                # A dedicated acronym surface (gripe 56690), parallel to
                # ``short`` — lets a term's primary label be the long form
                # while its abbreviation still hover-resolves in prose.
                abbrev = m.get("abbrev")
                if abbrev:
                    surfaces.append(str(abbrev))
                for surface in surfaces:
                    out[surface] = entry
        return out

    def registry_callouts(self, ref_id: int, role: str) -> list[int]:
        """The assigned ``meta.callout`` values for a registry's live ``term``
        leaves — the input to the next ``assign="insert"`` callout."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT (meta->>'callout')::int FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'term' AND retired_at IS NULL "
                "AND meta->>'registry' = %s AND meta ? 'callout'",
                (ref_id, role),
            ).fetchall()
        return [int(r[0]) for r in rows if r[0] is not None]

    def add_abbrev_ignore(self, ref_id: int, tokens: list[str]) -> None:
        """Add ``tokens`` to ``refs.meta.abbrev_ignore`` (deduped) — the
        LLM's "not an abbreviation" silence valve."""
        clean = [str(t).strip() for t in (tokens or []) if str(t).strip()]
        if not clean:
            return
        with self.tx() as conn:
            row = conn.execute(
                "SELECT meta->'abbrev_ignore' FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            existing = list(row[0]) if row and row[0] else []
            merged = sorted({*existing, *clean})
            conn.execute(
                "UPDATE refs SET meta = jsonb_set(meta, '{abbrev_ignore}', "
                "%s::jsonb, true) WHERE ref_id = %s",
                (Jsonb(merged), ref_id),
            )

    def remove_abbrev_ignore(
        self, ref_id: int, tokens: list[str]
    ) -> tuple[list[str], list[str]]:
        """Remove ``tokens`` from ``refs.meta.abbrev_ignore`` — the inverse
        of :meth:`add_abbrev_ignore`, for a silenced token that IS an
        abbreviation after all (gr491597: the ignore valve had no off
        ramp). Returns ``(removed, absent)`` — tokens taken off the list
        and tokens that weren't on it, so the caller can report the
        no-op instead of claiming a silence was lifted."""
        clean = [str(t).strip() for t in (tokens or []) if str(t).strip()]
        if not clean:
            return ([], [])
        with self.tx() as conn:
            row = conn.execute(
                "SELECT meta->'abbrev_ignore' FROM refs WHERE ref_id = %s",
                (ref_id,),
            ).fetchone()
            existing = {str(t) for t in row[0]} if row and row[0] else set()
            removed = sorted(existing & set(clean))
            if not removed:
                return ([], sorted(set(clean) - existing))
            conn.execute(
                "UPDATE refs SET meta = jsonb_set(meta, '{abbrev_ignore}', "
                "%s::jsonb, true) WHERE ref_id = %s",
                (Jsonb(sorted(existing - set(clean))), ref_id),
            )
        return (removed, sorted(set(clean) - existing))


def _write_retried[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    """Bounded lock-contention retry for a public :class:`DraftStore` write.

    Sibling writes to one draft serialize on the ``(ref, section)``
    ``pg_advisory_xact_lock`` (:meth:`DraftStore._lock_sections`), and an
    in-place chunk edit can wait on a structural op's span-wide ``FOR
    UPDATE`` — under prod's ``lock_timeout='5s'`` the slower waiter
    surfaced a bare ``LockNotAvailable`` although the write was safe to
    replay (gr553312: five lost put/edit turns in ~30 min against one
    draft's sibling chunks). Each op opens its own ``self.tx()``, so
    re-invoking the whole method satisfies :func:`retry_locked`'s
    fresh-transaction contract. Non-lock errors propagate untouched; an
    exhausted budget reraises the original error — dispatch maps it to
    the same Upstream retry hint as before.
    """

    @wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        return retry_locked(
            lambda: fn(*args, **kwargs),
            attempts=3,
            label=f"draft {fn.__name__}",
        )

    return wrapper


class DraftStore(_AbbrevMixin):
    """Composed sub-store for draft chunk ops — ``store.drafts``. Holds
    the shared :class:`~precis.store.core.StoreCore` (pool/tx lifecycle)
    rather than its own pool, plus a back-reference to the host
    :class:`Store` for ops crossing into refs/links (``insert_ref``,
    ``add_link``, ``resolve_handle``)."""

    def __init__(self, core: StoreCore, *, host: Store) -> None:
        self._core = core
        self._host = host

    @property
    def pool(self) -> ConnectionPool:
        return self._core.pool

    def tx(self) -> AbstractContextManager[psycopg.Connection]:
        return self._core.tx()

    @cached_property
    def review(self) -> DraftReviewStore:
        """The chunk-review ledger domain — same carve pattern as
        :class:`DraftStore` off ``Store`` (module docstring). Cached: every
        access returns the same instance."""
        return DraftReviewStore(self._core, host=self)

    def _lock_sections(
        self, conn: psycopg.Connection, ref_id: int, *parents: int | None
    ) -> None:
        """Serialize structural draft ops per (ref, section) — a section is
        identified by its parent heading chunk (``None`` = top level).
        Acquires a ``pg_advisory_xact_lock`` per distinct section touched,
        in sorted key order (deadlock-free against e.g. a racing A→B/B→A
        move); held to transaction end. Call only from inside an open
        ``self.tx()``.

        Deliberately section-scoped, not per-ref: unrelated sections of the
        same draft still parallelize (gr176088). Key is a single bigint via
        ``hashtextextended('draft-section:<ref_id>:<parent_or_0>', 0)`` —
        avoids the ``(int4, int4)`` overload's overflow hazard on chunk ids.

        Accepted gap (TOCTOU): the lock is taken *after* the caller
        resolves which section(s) an op touches, so a concurrent move
        landing in between can still skew an adjacency pos-key —
        fractional keys tolerate that; the guarantee is narrower: two
        *structural* writers targeting the same section serialize against
        each other. ``retire_chunk``'s ``cascade``/``promote`` locks only
        the retired chunk + its immediate parent, not deeper descendant
        sections the cascade also touches.
        """
        for parent_key in sorted({p or 0 for p in parents}):
            conn.execute(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('draft-section:' || %s || ':' || %s, 0))",
                (ref_id, parent_key),
            )

    # -- low-level inserts ---------------------------------------------------

    def _insert_draft_chunk(
        self,
        conn: psycopg.Connection,
        *,
        ref_id: int,
        chunk_kind: str,
        text: str,
        parent_chunk_id: int | None,
        pos: str,
        meta: dict[str, Any] | None = None,
        source: dict[str, Any] | None = None,
        kind: str = "draft",
    ) -> DraftChunk:
        """Insert one draft chunk: assign insertion-serial `ord`, set
        pos/parent/content_sha/meta, log a `created` event. ``meta`` e.g. a
        ``term``'s ``{short, long, surface_forms}`` or a ``figure``'s
        provenance."""
        sha = content_sha(text)
        meta = dict(meta or {})
        try:
            with conn.transaction():  # savepoint
                row = conn.execute(
                    """
                    INSERT INTO chunks
                        (ref_id, set_by, ord, chunk_kind, text,
                         pos, parent_chunk_id, content_sha, meta)
                    VALUES (%s, 'agent',
                        (SELECT COALESCE(MAX(ord), -1) + 1
                           FROM chunks WHERE ref_id = %s),
                        %s, %s, %s, %s, %s, %s)
                    RETURNING chunk_id
                    """,
                    (
                        ref_id,
                        ref_id,
                        chunk_kind,
                        text,
                        pos,
                        parent_chunk_id,
                        sha,
                        Jsonb(meta),
                    ),
                ).fetchone()
        except psycopg.errors.ForeignKeyViolation as exc:
            # gr638519: an unregistered ``chunk_kind=`` (e.g. 'paper')
            # tripped ``chunks_chunk_kind_fkey`` and escaped as
            # ``[error:Internal] ForeignKeyViolation``. The savepoint
            # already rolled back, so the tx is still usable for the
            # did-you-mean lookup.
            if getattr(exc.diag, "constraint_name", None) != ("chunks_chunk_kind_fkey"):
                raise
            raise self._unknown_chunk_kind(conn, chunk_kind) from exc

        assert row is not None
        chunk_id = int(row[0])
        conn.execute(
            """
            INSERT INTO chunk_events
                (chunk_id, event_kind, content_sha, source)
            VALUES (%s, 'created', %s, %s)
            """,
            (chunk_id, sha, _event_source(source)),
        )
        return DraftChunk(
            chunk_id=chunk_id,
            ref_id=ref_id,
            chunk_kind=chunk_kind,
            text=text,
            pos=pos,
            parent_chunk_id=parent_chunk_id,
            depth=0,
            meta=meta,
            kind=kind,
        )

    @staticmethod
    def _unknown_chunk_kind(conn: psycopg.Connection, chunk_kind: str) -> BadInput:
        """``BadInput`` for a ``chunk_kind`` missing from ``chunk_kinds``,
        naming the closest registered spellings."""
        import difflib

        slugs = [
            str(r[0])
            for r in conn.execute(
                "SELECT slug FROM chunk_kinds WHERE deprecated_at IS NULL"
            ).fetchall()
        ]
        close = difflib.get_close_matches(chunk_kind, slugs, n=3)
        pool = close or ["paragraph", "heading", "item"]
        hint = f" — did you mean {', '.join(repr(c) for c in pool)}?"
        return BadInput(
            f"unknown chunk_kind {chunk_kind!r}{hint}",
            next=f"retry with chunk_kind={pool[0]!r} (nothing was written)",
        )

    # -- lookups -------------------------------------------------------------

    def draft_subtree_chunk_ids(self, handle: str) -> list[int]:
        """Chunk ids of the subtree rooted at ``handle`` — the chunk
        itself plus all live descendants. Empty when the handle is
        unknown. Used to scope draft search to one section."""
        chunk = self.get_draft_chunk(handle)
        if chunk is None:
            return []
        return [chunk.chunk_id, *self.descendant_chunk_ids(chunk.chunk_id)]

    def descendant_chunk_ids(self, chunk_id: int) -> list[int]:
        """Live descendant chunk ids of ``chunk_id`` (excluding itself) —
        the walk :meth:`draft_subtree_chunk_ids` uses internally, exposed
        standalone for a caller that already holds the chunk (skips a
        redundant :meth:`get_draft_chunk` round trip; e.g. the ``exclude=``
        cite-closure resolver, ``precis.handlers._exclude_closure``)."""
        with self.pool.connection() as conn:
            return self._descendant_ids(conn, chunk_id)

    def block_own_chunks(self, chunk: DraftChunk) -> list[DraftChunk]:
        """The block's *own content* — the span
        :meth:`replace_block_content` replaces and
        :func:`own_content_sha` fingerprints.

        For a heading: the heading chunk itself plus its live **non-heading**
        children up to the first child heading — its direct body
        (paragraphs, lists, figures, terms), not its subsections. For any
        other chunk: just the chunk. Child headings and their subtrees
        are never part of the span."""
        own = [chunk]
        if chunk.chunk_kind == "heading":
            with self.pool.connection() as conn:
                for c in self._children(conn, chunk.ref_id, chunk.chunk_id):
                    if c.chunk_kind == "heading":
                        break
                    own.append(c)
        return own

    def draft_term_shorts(self, ref_id: int) -> set[str]:
        """The ``short`` of every live glossary ``term`` chunk in the
        draft — used to tell an inline-only abbreviation from one already
        promoted to the glossary."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT meta->>'short' FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'term' AND retired_at IS NULL",
                (ref_id,),
            ).fetchall()
        return {r[0] for r in rows if r[0]}

    def draft_terms(self, ref_id: int) -> dict[str, tuple[str, str]]:
        """``dc-handle → (short, long)`` for live glossary ``term`` chunks
        — the ``short`` lives in ``meta`` (not exposed on ``DraftChunk``),
        so exporters fetch it here to render "SHORT — long"."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, meta->>'short', text FROM chunks "
                "WHERE ref_id = %s AND chunk_kind = 'term' AND retired_at IS NULL",
                (ref_id,),
            ).fetchall()
        return {
            handle_registry.format_handle("draft", int(r[0]), chunk=True): (
                str(r[1] or ""),
                str(r[2] or ""),
            )
            for r in rows
        }

    def draft_chunk_meta(self, handle: str) -> dict[str, Any]:
        """The raw ``chunks.meta`` JSON for a draft chunk (``{}`` if none).
        Not on :class:`DraftChunk` — read it when re-deriving a table's
        markdown from its canonical ``meta.table``."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
        return dict(row[0]) if row and row[0] else {}

    def retire_draft(self, ref_id: int) -> int:
        """Soft-delete a whole draft **atomically**: mark the ref
        ``retired_at`` and retire all live chunks, one transaction.
        Recoverable (clear the ref's + its chunks' ``retired_at`` to restore).
        Returns chunks retired. Raises if the ref isn't a live draft."""
        with self.tx() as conn:
            rc = conn.execute(
                "UPDATE refs SET retired_at = now() "
                "WHERE ref_id = %s AND kind = 'draft' AND retired_at IS NULL",
                (ref_id,),
            ).rowcount
            if rc == 0:
                raise BadInput(f"no live draft ref id={ref_id}")
            chunks = conn.execute(
                "UPDATE chunks SET retired_at = now() "
                "WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).rowcount
        return int(chunks)

    def universal_chunk(self, handle: str) -> dict[str, Any] | None:
        """Resolve ANY universal *chunk* handle (``pc123`` paper chunk,
        ``lc..`` plaintext, ``mc..`` markdown, …) to owning ref + position +
        text — cross-kind generalisation of ``get_draft_chunk`` for the
        reader's hover-preview/click-through. ``{kind, ref_id, ord,
        chunk_kind, text}`` or ``None`` (not a chunk handle, or gone — a
        dangling ``pc999`` degrades to a 'missing' popover). ``kind`` is the
        owning ref's true kind (joined via ``ref_id``), not the handle's
        2-char code prefix — a prefix that disagrees with where the chunk
        actually lives must not fabricate a kind."""
        parsed = handle_registry.parse(handle.strip())
        if parsed is None or not parsed[1]:  # not a chunk handle
            return None
        kind, _is_chunk, chunk_id = parsed
        if kind == "cad":
            # cad node handles (ca<id>) live in cad_nodes, not chunks —
            # read via get(view=…), not this hover.
            return None
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT c.ref_id, c.ord, c.chunk_kind, c.text, r.kind "
                "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE c.chunk_id = %s AND r.retired_at IS NULL AND "
                + secret_fence("r", path="universal_chunk"),
                (chunk_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "kind": row[4],
            "ref_id": int(row[0]),
            "ord": row[1],
            "chunk_kind": row[2],
            "text": row[3] or "",
        }

    def universal_chunks(self, handles: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Bulk twin of :meth:`universal_chunk` — resolves many chunk
        handles in one query instead of one per handle (the Claims-rail
        renderer was paying one query per distinct grounding chunk across
        every hub). The numeric id a handle decodes to IS the ``chunk_id``
        regardless of kind code, so one ``ANY(%s)`` query resolves them
        all; a malformed handle or ``cad`` (outside ``chunks`` — see
        :meth:`universal_chunk`) is simply absent from the result. Each
        result's ``kind`` is the owning ref's true kind (joined via
        ``ref_id``), not the handle's 2-char code prefix."""
        by_chunk_id: dict[int, list[str]] = {}
        for h in handles:
            parsed = handle_registry.parse(h.strip())
            if parsed is None or not parsed[1] or parsed[0] == "cad":
                continue
            by_chunk_id.setdefault(parsed[2], []).append(h)
        if not by_chunk_id:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT c.chunk_id, c.ref_id, c.ord, c.chunk_kind, c.text, r.kind "
                "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
                "WHERE c.chunk_id = ANY(%s) AND r.retired_at IS NULL AND "
                + secret_fence("r", path="universal_chunk"),
                (list(by_chunk_id),),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for chunk_id, ref_id, ord_, chunk_kind, text, ref_kind in rows:
            for h in by_chunk_id.get(int(chunk_id), []):
                out[h] = {
                    "kind": ref_kind,
                    "ref_id": int(ref_id),
                    "ord": ord_,
                    "chunk_kind": chunk_kind,
                    "text": text or "",
                }
        return out

    def chunk_text_at(self, ref_id: int, ord: int) -> str | None:
        """The text of the chunk at ``(ref_id, ord)``, if present."""
        row = self.chunk_excerpt_at(ref_id, ord)
        return row[1] if row is not None else None

    def chunk_excerpt_at(self, ref_id: int, ord: int) -> tuple[int, str] | None:
        """Return the chunk ID and text for a classic ``paper:slug~n`` address."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT chunk_id, text FROM chunks WHERE ref_id = %s AND ord = %s AND "
                + secret_fence_for("chunks.ref_id", path="chunk_text"),
                (ref_id, ord),
            ).fetchone()
        return (int(row[0]), row[1] or "") if row is not None else None

    def get_draft_chunk(self, handle: str, *, kind: str = "draft") -> DraftChunk | None:
        """A single live-or-retired draft/plan chunk by its address.

        Accepts the universal handle (``dc<chunk_id>`` draft / ``pe<chunk_id>``
        plan — looked up by ``chunk_id``) or the retired ``¶<base58>`` /
        bare base-58 anchor (looked up by ``chunks.handle``, which stays
        until ``migrate-refs`` converts the stored references, gr693825).
        ``kind`` sets the returned chunk's handle namespace (``pe<id>``
        for a plan) and, for a universal-handle address, the code prefix
        that must match.

        A legacy mint can collide with the decimal grammar (``Dc1647`` ≈
        ``dc<chunk_id>`` — ``parse`` is code-case-insensitive): the decimal
        address keeps precedence when its pk resolves, but on a miss a
        handle-shaped input falls back to the ``handle`` column so rows
        minted before ``new_handle`` learned to skip parseable candidates
        stay reachable (gr582947)."""
        bare = _bare(handle)
        parsed = handle_registry.parse(bare.strip())
        if parsed is not None and parsed[0] == kind and parsed[1]:
            chunk = self._draft_chunk_by_id(parsed[2], kind=kind)
            if chunk is not None:
                return chunk
            if not is_handle(bare):
                return None
        return self._minted_chunk(bare, kind=kind)

    def _conn(
        self, conn: psycopg.Connection | None
    ) -> AbstractContextManager[psycopg.Connection]:
        """``conn`` when the caller is already inside ``tx()``, else one
        pooled read checkout."""
        return nullcontext(conn) if conn is not None else self.pool.connection()

    @staticmethod
    def _row_to_draft_chunk(row: Any) -> DraftChunk:
        """Build a :class:`DraftChunk` from the shared ``SELECT`` row
        shape (:meth:`_draft_chunk_by_id` / :meth:`_minted_chunk`)."""
        return DraftChunk(
            chunk_id=row[0],
            ref_id=row[6],
            chunk_kind=row[2],
            text=row[3],
            pos=row[4],
            parent_chunk_id=row[5],
            depth=0,
            meta=dict(row[7] or {}),
            kind=row[9],
            retired=row[8] is not None,
            base58=row[1],
            chunk_ord=row[10],
        )

    def _draft_chunk_by_id(
        self,
        chunk_id: int,
        *,
        kind: str = "draft",
        conn: psycopg.Connection | None = None,
    ) -> DraftChunk | None:
        """The chunk ``chunk_id`` when it lives under a ``kind`` ref —
        :meth:`get_draft_chunk`'s decimal path (live-or-retired) factored
        out so :meth:`resolve_chunk_token` shares the one row fetch."""
        scope = secret_fence_for("c.ref_id", path="draft_chunk")
        with self._conn(conn) as c:
            row = c.execute(
                f"""SELECT c.chunk_id, c.handle, c.chunk_kind, c.text, c.pos,
                           c.parent_chunk_id, c.ref_id, c.meta, c.retired_at, r.kind, c.ord
                      FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                     WHERE c.chunk_id = %s AND r.kind = %s AND {scope}""",
                (chunk_id, kind),
            ).fetchone()
        return self._row_to_draft_chunk(row) if row is not None else None

    def _minted_chunk(
        self,
        token: str,
        *,
        kind: str | None = None,
        conn: psycopg.Connection | None = None,
    ) -> DraftChunk | None:
        """The retired opaque-anchor path: the chunk whose
        ``chunks.handle`` column equals ``token`` (live-or-retired —
        :meth:`get_draft_chunk`'s mint fallback, kept so stored
        ``¶<base58>`` references resolve until ``migrate-refs`` converts
        them, gr693825)."""
        scope = secret_fence_for("c.ref_id", path="draft_chunk")
        kind_filter = "AND r.kind = %s" if kind is not None else ""
        params = (token, kind) if kind is not None else (token,)
        with self._conn(conn) as c:
            row = c.execute(
                f"""SELECT c.chunk_id, c.handle, c.chunk_kind, c.text, c.pos,
                           c.parent_chunk_id, c.ref_id, c.meta, c.retired_at, r.kind, c.ord
                      FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                     WHERE c.handle = %s AND {scope} {kind_filter}""",
                params,
            ).fetchone()
        return self._row_to_draft_chunk(row) if row is not None else None

    def resolve_chunk_token(
        self, token: str, *, conn: psycopg.Connection | None = None
    ) -> ResolvedHandle | DraftChunk | None:
        """The ONE winner for a short-code token, under the documented
        universal-first precedence (gr693825) — the same order graph
        resolution (``draft_markup._resolve_reference``) and the
        ``migrate-refs`` prose migration already use:

        1. a ``dc<N>`` token resolves to the draft-owned chunk N — the
           live-or-retired direct address :meth:`get_draft_chunk` gives
           it (gr49153);
        2. any other well-formed handle resolves through
           ``resolve_handle`` — the live, kind-validated record or chunk,
           convert/supersede redirects included;
        3. only then does the retired opaque ``chunks.handle`` mint get a
           say — it claims just what the decimal grammar does not. A
           legacy mint can collide with that grammar (``Pc1234`` ≈
           ``pc<chunk_id>``, ``dc1234`` ≈ ``dc<chunk_id>``,
           ``Me1234`` ≈ ``me<ref_id>`` — ``parse`` folds the code's
           case), so shape alone never picks the winner (gr582947).

        Clicks, hovers and :meth:`fork_draft`'s xref remap use this
        resolver. :meth:`anchored_todos` applies the same precedence in
        batches through :meth:`_todo_anchor_groups`.

        Returns a :class:`DraftChunk` for direct draft addresses and mint
        winners (steps 1 and 3, with the actual owning ref kind and possible
        ``retired=True``) and a
        :class:`~precis.store.types.ResolvedHandle` for universal
        winners (step 2 — a record when ``chunk_id`` is ``None``, else a
        chunk with ``chunk_ord`` set); ``None`` when nothing claims the
        token."""
        tok = _bare(str(token).strip())
        if not tok:
            return None
        parsed = handle_registry.parse(tok)
        with self._conn(conn) as c:
            if parsed is not None:
                kind, is_chunk, pk = parsed
                if is_chunk and kind == "draft":
                    chunk = self._draft_chunk_by_id(pk, conn=c)
                    if chunk is not None:
                        return chunk
                resolved = self._host.resolve_handle(tok, conn=c)
                if resolved is not None:
                    return resolved
            return self._minted_chunk(tok, conn=c)

    def _span_window(
        self, base: DraftChunk, rest: list[Any], clamp_heading: bool
    ) -> tuple[list[int], int]:
        """Span ids plus the first id's offset from the anchor, both taken
        from one ``reading_order`` traversal so continuation offsets cannot
        drift from the rows a concurrent move/insert/retire changes."""
        lo_off, hi_off = rest
        ordered = self.reading_order(base.ref_id, kind=base.kind)
        idx = next(
            (i for i, c in enumerate(ordered) if c.chunk_id == base.chunk_id),
            None,
        )
        if idx is None:
            return [], 0  # anchor retired or otherwise outside the live tree
        lo = max(0, idx + lo_off)
        hi = min(len(ordered) - 1, idx + hi_off)
        if clamp_heading and base.kind == "draft" and base.chunk_kind == "heading":
            lo = max(lo, idx)
            end = next(
                (
                    i
                    for i in range(idx + 1, len(ordered))
                    if ordered[i].depth <= ordered[idx].depth
                ),
                len(ordered),
            )
            hi = min(hi, end - 1)
        if lo > hi:
            return [], 0
        return [c.chunk_id for c in ordered[lo : hi + 1]], lo - idx

    def draft_relative_span(
        self, handle: str, *, kind: str = "draft", clamp_heading: bool = False
    ) -> tuple[int, list[int], int] | None:
        """``(anchor_id, ids, start)`` for a span handle, else ``None``.

        ``start`` is the first id's reading-order offset from the anchor,
        derived from the same traversal as ``ids``."""
        parsed = handle_registry.parse_relative(handle)
        if parsed is None or parsed[0] != kind or parsed[3][0] != "span":
            return None
        base = self.get_draft_chunk(
            handle_registry.format_handle(kind, parsed[2], chunk=True), kind=kind
        )
        if base is None:
            return parsed[2], [], 0
        ids, start = self._span_window(base, list(parsed[3][1:]), clamp_heading)
        return parsed[2], ids, start

    def draft_relative_chunk_ids(
        self, handle: str, *, kind: str = "draft", clamp_heading: bool = False
    ) -> list[int] | None:
        """Resolve a relative draft/plan handle to target chunk id(s).

        ``dc<id>^N`` walks ``N`` ancestors (``parent_chunk_id``);
        ``dc<id>+N``/``-N`` steps ``N`` siblings (ordered by ``pos`` under
        the same parent); ``dc<id>-lo..hi`` is the signed span — the
        reading-context window: ``lo``/``hi`` chunks before/after the
        anchor in DFS reading order. With ``clamp_heading=True``, draft
        heading anchors clamp both endpoints to their subtree. Context
        callers keep the default so preceding chunks remain visible;
        other anchors and plan windows cross tree boundaries. Returns target
        ids (one for a step/ancestor, the contiguous run for a span),
        **empty list** when out of range/past the root, or ``None`` when
        ``handle`` isn't a relative handle of ``kind`` (caller then tries
        the absolute path). ``kind='plan'`` resolves ``pe<id>`` handles."""
        parsed = handle_registry.parse_relative(handle)
        if parsed is None:
            return None
        parsed_kind, _is_chunk, chunk_id, op = parsed
        if parsed_kind != kind:
            return None
        base = self.get_draft_chunk(
            handle_registry.format_handle(kind, chunk_id, chunk=True), kind=kind
        )
        if base is None:
            return []
        op_kind, *rest = op
        if op_kind == "span":
            # Reading-order window, not a sibling run: the sibling-only
            # slice showed the anchor's row but dropped its own subtree
            # and every neighbour's contents — a window around a ulist
            # rendered the empty container and the next heading with none
            # of the items in between (gr514337), and a span on a heading
            # listed bare sibling headings (gr514405).
            ids, _start = self._span_window(base, rest, clamp_heading)
            return ids
        with self.pool.connection() as conn:
            if op_kind == "ancestor":
                (n,) = rest
                cur = base.chunk_id
                for _ in range(n):
                    row = conn.execute(
                        "SELECT parent_chunk_id FROM chunks WHERE chunk_id = %s",
                        (cur,),
                    ).fetchone()
                    if row is None or row[0] is None:
                        return []  # climbed past the document root
                    cur = int(row[0])
                return [cur]
            siblings = self._children(conn, base.ref_id, base.parent_chunk_id)
        idx = next(
            (i for i, c in enumerate(siblings) if c.chunk_id == base.chunk_id), None
        )
        if idx is None:
            return []
        if op_kind == "step":
            (n,) = rest
            target = idx + n
            return [siblings[target].chunk_id] if 0 <= target < len(siblings) else []
        return []  # unreachable: parse_relative emits only the three ops above

    def _children(
        self,
        conn: psycopg.Connection,
        ref_id: int,
        parent_chunk_id: int | None,
        *,
        kind: str = "draft",
    ) -> list[DraftChunk]:
        """Live children of a parent (NULL = roots), ordered by pos."""
        rows = conn.execute(
            """SELECT chunk_id, chunk_kind, text, pos, parent_chunk_id, handle
                 FROM chunks
                WHERE ref_id = %s
                  AND parent_chunk_id IS NOT DISTINCT FROM %s
                  AND retired_at IS NULL AND pos IS NOT NULL
                ORDER BY pos COLLATE "C" ASC""",
            (ref_id, parent_chunk_id),
        ).fetchall()
        return [
            DraftChunk(
                chunk_id=r[0],
                ref_id=ref_id,
                chunk_kind=r[1],
                text=r[2],
                pos=r[3],
                parent_chunk_id=r[4],
                depth=0,
                kind=kind,
                base58=r[5],
            )
            for r in rows
        ]

    def reading_order(self, ref_id: int, *, kind: str = "draft") -> list[DraftChunk]:
        """All live chunks of a draft in DFS reading order (roots by pos,
        recurse into children by pos), with depth.

        Built in Python from one **flat, indexed** fetch, not a recursive
        SQL CTE — the CTE's worktable join couldn't index-seek, re-scanning
        every chunk of the ref per recursion level (≈O(N·depth), ~5.5s on a
        9,700-chunk draft). A single ``chunks_ref_id_idx`` scan + this DFS
        is milliseconds.

        Ordering matches the old ``sort_path COLLATE "C"``: siblings sort by
        ``pos`` (base-62 fractional keys, byte order), DFS pre-order puts a
        parent before its subtree and a subtree before the next sibling.
        Chunks reachable only through a retired/absent parent are excluded,
        as the CTE also only walked live chunks from a NULL-parent root."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, chunk_kind, text, pos, "
                "       parent_chunk_id, meta, handle "
                "  FROM chunks "
                " WHERE ref_id = %s AND retired_at IS NULL AND pos IS NOT NULL AND "
                + secret_fence_for("chunks.ref_id", path="draft_reading_order"),
                (ref_id,),
            ).fetchall()
        # children keyed by parent_chunk_id (None = root). A child whose
        # parent isn't a live chunk lands in a bucket no walk ever visits,
        # so it (and its subtree) drop out — matching the old CTE.
        children: dict[Any, list[Any]] = {}
        for r in rows:
            children.setdefault(r[4], []).append(r)
        for lst in children.values():
            lst.sort(key=lambda r: r[3])  # by pos, byte order
        out: list[DraftChunk] = []
        # iterative DFS pre-order; push siblings reversed so they pop ascending.
        stack: list[tuple[Any, int]] = [
            (r, 0) for r in reversed(children.get(None, []))
        ]
        while stack:
            r, depth = stack.pop()
            out.append(
                DraftChunk(
                    chunk_id=r[0],
                    ref_id=ref_id,
                    chunk_kind=r[1],
                    text=r[2],
                    pos=r[3],
                    parent_chunk_id=r[4],
                    depth=depth,
                    meta=dict(r[5] or {}),
                    kind=kind,
                    base58=r[6],
                )
            )
            kids = children.get(r[0])
            if kids:
                stack.extend((k, depth + 1) for k in reversed(kids))
        return out

    def chunk_ord_map(self, ref_id: int) -> dict[int, int]:
        """``chunk_id → ord`` for every live body chunk of ``ref_id``.

        The link layer addresses a chunk endpoint by ``ord``
        (``add_link(src_pos=…)`` translates ord→chunk_id), but
        :class:`DraftChunk` exposes only the fractional ``pos`` string. The
        draft autolinker needs each source chunk's ``ord`` to write a
        chunk-level ``cites`` edge, so this returns the mapping in one
        indexed scan. Card variants (``ord < 0``) are excluded — only real
        body chunks are link endpoints.
        """
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, ord FROM chunks "
                "WHERE ref_id = %s AND retired_at IS NULL AND ord >= 0",
                (ref_id,),
            ).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}

    def chunk_connections(
        self, ref_id: int, handles: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Per-chunk graph connections — every ref linked *to or from* a
        chunk, grouped by handle (where ``derived-from`` provenance and
        dream-memories referencing a paragraph surface in the reader). Each
        entry: ``{relation, direction, kind, ident, title}`` (``ident`` =
        slug or numeric id). Deduped per (handle, other-ref, relation).

        ``handles`` are draft-family chunk addresses (``dc<id>``/
        ``pe<id>``); each row groups under the address the caller passed.
        The handle's kind code must be the owning ref's true kind — a
        ``pe<N>`` posted against a draft must not read chunk ``N``'s data
        back under a plan address (gr693825)."""
        by_id: dict[int, tuple[str, str]] = {}
        for h in handles:
            parsed = handle_registry.parse(h.strip())
            if parsed is not None and parsed[1]:
                by_id[parsed[2]] = (h.strip(), parsed[0])
        if not by_id:
            return {}
        sql = """
            SELECT c.chunk_id, cr.kind AS owner_kind, l.relation,
                   CASE WHEN l.src_chunk_id = c.chunk_id THEN 'out' ELSE 'in' END AS dir,
                   o.ref_id, o.kind,
                   (SELECT ri.id_value FROM ref_identifiers ri
                     WHERE ri.ref_id = o.ref_id AND ri.id_kind = 'cite_key'
                     ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug,
                   o.title
              FROM chunks c
              JOIN refs cr ON cr.ref_id = c.ref_id
              JOIN links l
                ON l.src_chunk_id = c.chunk_id OR l.dst_chunk_id = c.chunk_id
              JOIN refs o
                ON o.ref_id = CASE WHEN l.src_chunk_id = c.chunk_id
                                   THEN l.dst_ref_id ELSE l.src_ref_id END
             WHERE c.ref_id = %s AND c.chunk_id = ANY(%s)
               AND c.retired_at IS NULL AND o.retired_at IS NULL
             ORDER BY c.chunk_id, l.created_at
        """
        out: dict[str, list[dict[str, Any]]] = {}
        seen: set[tuple[str, int, str]] = set()
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (ref_id, list(by_id))).fetchall()
        for cid, owner_kind, relation, direction, oid, kind, slug, title in rows:
            handle, hkind = by_id[int(cid)]
            if hkind != owner_kind:
                continue
            key = (handle, int(oid), relation)
            if key in seen:
                continue
            seen.add(key)
            out.setdefault(handle, []).append(
                {
                    "relation": relation,
                    "direction": direction,
                    "kind": kind,
                    "ident": slug or str(oid),
                    "title": (title or "").split("\n", 1)[0][:80],
                }
            )
        return out

    def ref_connections(self, ref_id: int) -> list[dict[str, Any]]:
        """Whole-ref graph connections — the other end of every ``links``
        row anchored at the REF (both chunk endpoints NULL), same
        ``{relation, direction, kind, ident, title}`` shape as
        :meth:`chunk_connections` (one chip renderer feeds off both): a
        draft's project (``draft-of``), what it ``cites``, and inbound
        ``raises-concern-about`` findings filed against it. Deduped per
        (other-ref, relation, direction); newest last, as stored."""
        sql = """
            SELECT l.relation,
                   CASE WHEN l.src_ref_id = %(rid)s THEN 'out' ELSE 'in' END AS dir,
                   o.ref_id, o.kind,
                   (SELECT ri.id_value FROM ref_identifiers ri
                     WHERE ri.ref_id = o.ref_id AND ri.id_kind = 'cite_key'
                     ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug,
                   o.title
              FROM links l
              JOIN refs o
                ON o.ref_id = CASE WHEN l.src_ref_id = %(rid)s
                                   THEN l.dst_ref_id ELSE l.src_ref_id END
             WHERE (l.src_ref_id = %(rid)s OR l.dst_ref_id = %(rid)s)
               AND l.src_chunk_id IS NULL AND l.dst_chunk_id IS NULL
               AND o.retired_at IS NULL AND o.ref_id <> %(rid)s
             ORDER BY l.created_at
        """
        out: list[dict[str, Any]] = []
        seen: set[tuple[int, str, str]] = set()
        with self.pool.connection() as conn:
            rows = conn.execute(sql, {"rid": ref_id}).fetchall()
        for relation, direction, oid, kind, slug, title in rows:
            key = (int(oid), relation, direction)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "relation": relation,
                    "direction": direction,
                    "kind": kind,
                    "ident": slug or str(oid),
                    "title": (title or "").split("\n", 1)[0][:80],
                }
            )
        return out

    def _decimal_token_winners(
        self, parsed: Mapping[str, tuple[str, bool, int]], *, conn: psycopg.Connection
    ) -> dict[str, int | None]:
        """Decimal owners only. An absent key leaves the exact mint in play.

        Load bounded redirect candidates in the same query as direct owners.
        Python validates each step with the handle registry, including kind
        changes and chunk targets of record redirects. The SQL walk only
        extracts candidate IDs from the persisted numeric and typed pointers.
        """
        if not parsed:
            return {}
        ref_ids = {
            pk for _, chunk, pk in parsed.values() if not chunk and pk <= _MAX_PK
        }
        chunk_ids = {pk for _, chunk, pk in parsed.values() if chunk and pk <= _MAX_PK}
        visible = secret_fence("r", path="resolve")
        rows = conn.execute(
            f"""
            WITH RECURSIVE ref_walk(id, depth) AS (
                SELECT unnest(%s::bigint[]), 0
                UNION
                SELECT target.id, w.depth + 1
                FROM ref_walk w
                JOIN refs rr ON rr.ref_id = w.id AND rr.retired_at IS NOT NULL
                CROSS JOIN LATERAL (SELECT rr.meta->>'superseded_by' AS successor) r
                CROSS JOIN LATERAL (
                    SELECT {_SUCCESSOR_ID_SQL} AS id
                ) target
                WHERE w.depth < 7 AND target.id > 0
            ),
            ref_rows AS MATERIALIZED (
                SELECT r.ref_id, r.kind, r.meta->>'converted_from_kind' AS converted,
                       r.retired_at IS NOT NULL AS retired, ({visible}) AS visible,
                       r.meta->>'superseded_by' AS successor,
                       EXISTS (
                           SELECT 1 FROM checklist_graph_refs cg
                           JOIN checklists cl ON cl.id = cg.checklist_id
                           WHERE cg.ref_id = r.ref_id AND cl.retired_at IS NULL
                       ) AS checklist_live
                FROM (SELECT DISTINCT id FROM ref_walk) w
                JOIN refs r ON r.ref_id = w.id
            ),
            chunk_roots(id) AS (
                SELECT unnest(%s::bigint[])
                UNION
                SELECT {_SUCCESSOR_ID_SQL}
                FROM ref_rows r
                WHERE r.retired AND r.successor IS NOT NULL
            ),
            chunk_walk(id, depth) AS (
                SELECT id, 0 FROM chunk_roots WHERE id IS NOT NULL
                UNION
                SELECT cs.new_chunk_id, w.depth + 1
                FROM chunk_walk w JOIN chunk_supersede cs ON cs.old_chunk_id = w.id
                WHERE w.depth < 8
            )
            SELECT false, ref_id, kind, converted, retired, visible,
                   successor, checklist_live, NULL::bigint
            FROM ref_rows
            UNION ALL
            SELECT true, w.id, r.kind, r.meta->>'converted_from_kind',
                   r.retired_at IS NOT NULL, r.ref_id IS NOT NULL, NULL, false, cs.new_chunk_id
            FROM (SELECT DISTINCT id FROM chunk_walk) w
            LEFT JOIN chunks c ON c.chunk_id = w.id
            LEFT JOIN refs r ON r.ref_id = c.ref_id AND {visible}
            LEFT JOIN chunk_supersede cs ON cs.old_chunk_id = w.id
            """,
            (list(ref_ids), list(chunk_ids)),
        ).fetchall()

        refs = {row[1]: row[2:8] for row in rows if not row[0]}
        chunks = {row[1]: (*row[2:6], row[8]) for row in rows if row[0]}

        def chunk_owner(kind: str, pk: int) -> tuple[str, int] | None:
            seen: set[int] = set()
            for _ in range(9):  # direct lookup plus eight supersede hops
                if pk in seen or pk not in chunks:
                    break
                seen.add(pk)
                actual, converted, retired, allowed, successor = chunks[pk]
                if allowed and not retired and kind in (actual, converted):
                    return actual, pk
                if successor is None:
                    break
                pk = successor
            return None

        def record_owner(kind: str, pk: int) -> tuple[bool, int | None]:
            if pk not in refs:
                return False, None
            actual, converted, retired, allowed, _, checklist_live = refs[pk]
            if kind not in (actual, converted):
                return False, None
            if not retired:
                return allowed and (
                    kind != actual or kind != "checklist" or checklist_live
                ), None

            expected = None
            seen: set[int] = set()
            for _ in range(8):  # follow_supersede_address counts the starting row
                if pk in seen or pk not in refs:
                    break
                seen.add(pk)
                actual, converted, retired, allowed, successor, _ = refs[pk]
                if expected is not None and expected not in (actual, converted):
                    break
                if not retired:
                    address = handle_registry.try_format(actual, pk)
                    return (
                        allowed
                        and address is not None
                        and handle_registry.parse(address) is not None
                        and (kind == "memory" or kind in (actual, converted)),
                        None,
                    )
                if successor is None:
                    break
                target = handle_registry.parse(successor)
                if target is not None:
                    expected, is_chunk, pk = target
                    if is_chunk:
                        owner = chunk_owner(expected, pk) if 0 < pk <= _MAX_PK else None
                        if owner is not None and (kind == "memory" or owner[0] == kind):
                            return True, owner[1]
                        break
                else:
                    expected = None
                    try:
                        pk = int(successor)
                    except ValueError:
                        break
                if not 0 < pk <= _MAX_PK:
                    break
            return False, None

        winners: dict[str, int | None] = {}
        for token, (kind, is_chunk, pk) in parsed.items():
            if is_chunk:
                # The direct draft address also sees retired chunks and refs.
                direct = chunks.get(pk)
                if kind == "draft" and direct and direct[0] == kind and direct[3]:
                    winners[token] = pk
                elif (owner := chunk_owner(kind, pk)) is not None:
                    winners[token] = owner[1]
            else:
                claimed, cid = record_owner(kind, pk)
                if claimed:
                    winners[token] = cid
        return winners

    def _todo_anchor_groups(
        self, handles: list[str], *, conn: psycopg.Connection
    ) -> tuple[dict[str, str], dict[str, str]]:
        # Expand each input handle to every anchor form it may be stored
        # under; ``anchor_to_group`` maps a stored form back to the
        # caller's (bare) handle so results group under what was asked.
        # Decimal ownership and the legacy-anchor rows are looked up in
        # batches, so the query count does not grow with the handle count
        # (gr825757).
        anchor_to_group: dict[str, str] = {}
        decimal_anchor_to_group: dict[str, str] = {}
        id_to_group: dict[int, str] = {}
        b58_to_group: dict[str, str] = {}
        toks = list(
            dict.fromkeys(tok for h in handles if (tok := str(h).strip().lstrip("¶")))
        )
        if not toks:
            return anchor_to_group, decimal_anchor_to_group

        parsed = {
            tok: p for tok in toks if (p := handle_registry.parse(tok)) is not None
        }
        # Candidate mints are a superset: decimal ownership below decides
        # which IDs and exact spellings actually contribute an anchor.
        rows = conn.execute(
            "SELECT c.chunk_id, c.handle FROM chunks c "
            "WHERE c.handle IS NOT NULL AND "
            "(c.chunk_id = ANY(%s) OR c.handle = ANY(%s)) AND "
            + secret_fence_for("c.ref_id", path="draft_chunk"),
            (
                list(
                    {pk for _, chunk, pk in parsed.values() if chunk and pk <= _MAX_PK}
                ),
                toks,
            ),
        ).fetchall()
        candidates = parsed | {
            mint: p
            for _, mint in rows
            if (p := handle_registry.parse(mint)) is not None
        }
        winners = self._decimal_token_winners(candidates, conn=conn)
        for tok in toks:
            anchor_to_group.setdefault(tok, tok)
            anchor_to_group.setdefault(f"¶{tok}", tok)
            if tok not in winners:
                b58_to_group.setdefault(tok, tok)
                continue
            # Only a resolved decimal address claims alternate
            # spellings. Unclaimed opaque mints stay exact.
            kind, is_chunk, pk = parsed[tok]
            base = handle_registry.format_handle(kind, pk, chunk=is_chunk)
            decimal_anchor_to_group.setdefault(base, tok)
            decimal_anchor_to_group.setdefault(f"¶{base}", tok)
            if is_chunk:
                id_to_group.setdefault(pk, tok)
        for cid, mint in rows:
            # A decimal winner can claim the mint spelling only for itself.
            if mint in winners and winners[mint] != cid:
                continue
            group = id_to_group.get(cid) or b58_to_group.get(mint)
            if group is not None:
                anchor_to_group.setdefault(mint, group)
                anchor_to_group.setdefault(f"¶{mint}", group)
        return anchor_to_group, decimal_anchor_to_group

    def anchored_todos(self, handles: list[str]) -> dict[str, list[dict[str, Any]]]:
        """ALL change-request todos anchored at each chunk (``meta.anchor``
        in any stored form), grouped by the handle the caller passed —
        including **done/won't-do**, so a finished request stays
        clickable (its ``plan_tick`` job's LLM transcript is the debugging
        surface). Active requests sort first. ``started``+``done``+``failed``
        drive the close-X: shown on not-yet-started/done/failed, suppressed
        only while actively running.

        Stored anchors predate the universal handle: a ``dc<N>`` input also
        matches ``¶dc<N>``, case variants and zero-padded decimal spellings
        of either (they resolve to the same winner; gr693825), and the
        chunk's bare ``<base58>`` and ``¶<base58>`` forms (the retired
        opaque anchor still resolves
        through the kept ``chunks.handle`` column until ``migrate-refs``
        converts it); a base-58 input matches only its own exact
        bare/``¶`` pair — distinct opaque mints can differ in case alone.

        An anchored todo is **not a `links` row** (gripe 178766) — invisible
        to the fisheye ring and the graph-connection surface unless read
        back through ``meta.anchor``. Shared by
        :func:`precis_web.routes.drafts._requests_by_handle` (thin wrapper)
        and :func:`precis_web.draft_links.chunk_links`'s ``flags`` — the
        one data path both draft readers assemble from."""
        if not handles:
            return {}
        with self.pool.connection() as conn:
            anchor_to_group, decimal_anchor_to_group = self._todo_anchor_groups(
                handles, conn=conn
            )
        anchors = list(anchor_to_group)
        sql = (
            "SELECT r.ref_id, r.title, r.meta->>'anchor' AS anchor, "
            "  r.meta->>'request_sha' AS request_sha, "
            "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) AS status, "
            "  EXISTS (SELECT 1 FROM refs j WHERE j.parent_id = r.ref_id "
            "          AND j.kind = 'job') AS started, "
            "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' "
            "      AND t.value LIKE 'ask-user:%%' LIMIT 1) AS asking, "
            "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' "
            "      AND t.value LIKE 'child-failed:%%' LIMIT 1) AS failed_tag, "
            # AUDIT:<category> — a content-QA audit stamps this on the anchored
            # change-request todo so the reader badges the chunk by category.
            "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'AUDIT' LIMIT 1) AS audit, "
            "  r.created_at, a.decimal_anchor "
            "FROM refs r "
            + _TODO_ANCHOR_JOIN
            + "WHERE r.kind = 'todo' AND r.retired_at IS NULL AND "
            + _TODO_ANCHOR_MATCH
        )
        out: dict[str, list[dict[str, Any]]] = {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                sql, (anchors, list(decimal_anchor_to_group))
            ).fetchall()
        for (
            ref_id,
            title,
            anchor,
            request_sha,
            status,
            started,
            asking,
            failed_tag,
            audit,
            created_at,
            decimal_anchor,
        ) in rows:
            status = status or "open"
            handle = (
                anchor_to_group.get(anchor) or decimal_anchor_to_group[decimal_anchor]
            )
            # ``OPEN:ask-user:<value>`` → the human question. The value is
            # either the literal question or a ``see-chunk-N`` redirect handle
            # for prose that overflowed the 80-char tag cap into a chunk;
            # resolve_ask_question reads the chunk back so we show the real
            # question, not the opaque "see chunk 0" slug. ``ask_tag`` keeps
            # the raw tag so the inline answer form can strip it on submit.
            ask_tag = asking or ""
            ask = (
                self.resolve_ask_question(ref_id, ask_tag.split("ask-user:", 1)[-1])
                if ask_tag
                else ""
            )
            # A failed child job parks the parent behind a ``child-failed:<id>``
            # bubble — surface *why* (its job_summary), not just "failed".
            fail_reason = ""
            fail_job_id: int | None = None
            if failed_tag:
                job_id = failed_tag.split("child-failed:", 1)[-1].strip()
                if job_id.isdigit():
                    fail_job_id = int(job_id)
                    fail_reason = self.job_fail_reason(fail_job_id) or ""
            out.setdefault(handle, []).append(
                {
                    "ref_id": ref_id,
                    "title": (title or "").split("\n", 1)[0][:60],
                    # Full first line of the original request, for the promoted
                    # "needs you" panel (the chip's title is truncated).
                    "request": (title or "").split("\n", 1)[0][:400],
                    # sha256 of the full normalised request text, stamped at
                    # mint — the request-ws dedup key (gr553306 REQWS3).
                    # ``None`` on pre-REQWS3 mints; they simply never match.
                    "request_sha": request_sha,
                    "status": status,
                    "done": status in ("done", "won't-do"),
                    # "started" = a plan_tick (or other) job minted; the
                    # X-to-cancel only shows before that.
                    "started": bool(started),
                    # attention: waiting on the user, or a failed child job.
                    "asking": ask,
                    "ask_tag": ask_tag,
                    "failed": bool(failed_tag),
                    "fail_reason": fail_reason,
                    # The failed child job id — the ▶ restart button posts to it.
                    "fail_job_id": fail_job_id,
                    # AUDIT:<category> if this request came from a content-QA
                    # audit (missing-citation / empty-stub / …); '' otherwise.
                    "audit": audit or "",
                    # Mint time — the request-ws dedup window (gr553306
                    # REQWS2) needs it; a row without one is simply "old".
                    "created_at": created_at,
                }
            )
        for reqs in out.values():
            reqs.sort(key=lambda r: _REQUEST_ORDER.get(r["status"], 9))
        return out

    def chunk_events(self, chunk_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
        """A chunk's ``chunk_events`` rows, newest first, capped at ``limit``.

        Each row is ``{ts, event_kind, source, content_sha, prev_text}``.
        Read-only; backs ``get(kind='draft', id='dc<N>', view='history')``.
        Raises :class:`NotFound` for an unknown chunk id (a chunk with no
        events returns ``[]``)."""
        with self.pool.connection() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM chunks WHERE chunk_id = %s", (chunk_id,)
                ).fetchone()
                is None
            ):
                raise NotFound(f"no chunk {chunk_id}")
            rows = conn.execute(
                "SELECT ts, event_kind, source, content_sha, prev_text "
                "FROM chunk_events WHERE chunk_id = %s "
                "ORDER BY ts DESC, event_id DESC LIMIT %s",
                (chunk_id, limit),
            ).fetchall()
        return [
            {
                "ts": r[0],
                "event_kind": r[1],
                "source": dict(r[2] or {}),
                "content_sha": r[3],
                "prev_text": r[4],
            }
            for r in rows
        ]

    def retirement_event(self, chunk_id: int) -> dict[str, Any] | None:
        """The ``retired`` event that took ``chunk_id`` out of the draft.

        A cascade logs one event, on the subtree *root* only — a retired
        descendant has none of its own, so the walk climbs the parent
        chain to the nearest ancestor that does. Returns ``{chunk_id,
        ts, source, via}`` (``via`` = ``'self'`` or ``'ancestor'``), or
        ``None`` when no retirement was logged (a whole-draft retire
        stamps ``retired_at`` without events)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                """WITH RECURSIVE up AS (
                       SELECT chunk_id, parent_chunk_id, 0 AS hops
                         FROM chunks WHERE chunk_id = %s
                       UNION ALL
                       SELECT c.chunk_id, c.parent_chunk_id, u.hops + 1
                         FROM chunks c JOIN up u ON c.chunk_id = u.parent_chunk_id
                   )
                   SELECT e.chunk_id, e.ts, e.source, up.hops
                     FROM up JOIN chunk_events e ON e.chunk_id = up.chunk_id
                    WHERE e.event_kind = 'retired'
                      AND e.ts = (SELECT retired_at FROM chunks WHERE chunk_id = %s)
                      AND (up.hops = 0 OR e.source->>'mode' = 'cascade')
                    ORDER BY up.hops, e.ts DESC, e.event_id DESC LIMIT 1""",
                (chunk_id, chunk_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "chunk_id": int(row[0]),
            "ts": row[1],
            "source": dict(row[2] or {}),
            "via": "self" if row[3] == 0 else "ancestor",
        }

    def cascade_retired_descendants(self, chunk: DraftChunk) -> list[DraftChunk]:
        """Recover the subtree retired with this chunk, in reading order.

        A cascade stamps its live subtree and logs the root event in the
        same transaction. Matching the stamp at every level excludes
        branches that had already been retired.
        """
        with self.pool.connection() as conn:
            rows = conn.execute(
                """WITH RECURSIVE sub AS (
                        SELECT c.chunk_id, c.chunk_kind, c.text, c.pos,
                               c.parent_chunk_id, c.meta, c.retired_at,
                               c.pos AS sort_path, 0 AS depth
                          FROM chunks c JOIN chunks p ON p.chunk_id = c.parent_chunk_id
                         WHERE p.chunk_id = %s AND c.pos IS NOT NULL
                           AND c.retired_at = p.retired_at
                        UNION ALL
                        SELECT c.chunk_id, c.chunk_kind, c.text,
                               c.pos, c.parent_chunk_id, c.meta, c.retired_at,
                               sub.sort_path || '/' || c.pos, sub.depth + 1
                          FROM chunks c JOIN sub
                            ON c.parent_chunk_id = sub.chunk_id
                         WHERE c.pos IS NOT NULL AND c.retired_at = sub.retired_at
                    )
                    SELECT chunk_id, chunk_kind, text, pos,
                           parent_chunk_id, meta, depth
                      FROM sub ORDER BY sort_path COLLATE "C" ASC""",
                (chunk.chunk_id,),
            ).fetchall()
        return [
            DraftChunk(
                chunk_id=int(r[0]),
                ref_id=chunk.ref_id,
                chunk_kind=r[1],
                text=r[2],
                pos=r[3],
                parent_chunk_id=r[4],
                depth=int(r[6]),
                meta=dict(r[5] or {}),
                kind=chunk.kind,
                retired=True,
            )
            for r in rows
        ]

    def has_open_change_request(
        self, chunk_id: int, *, conn: psycopg.Connection
    ) -> bool:
        """Check for an unresolved change request using the stored anchor forms."""
        exact, decimal = self._todo_anchor_groups([f"dc{chunk_id}"], conn=conn)
        row = conn.execute(
            "SELECT 1 FROM refs r "
            + _TODO_ANCHOR_JOIN
            + "WHERE r.kind = 'todo' AND r.retired_at IS NULL AND "
            + _TODO_ANCHOR_MATCH
            + " AND r.meta->>'review' IS NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "  WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
            "  AND t.value IN ('done', 'won''t-do')) LIMIT 1",
            (list(exact), list(decimal)),
        ).fetchone()
        return row is not None

    def open_proposals(self, chunk_id: int) -> list[dict[str, Any]]:
        """Open anchored todos on ``chunk_id`` that carry
        ``meta.proposed_text``, oldest first — ``[{ref_id, title,
        proposed_text}]``. Anchor forms match :meth:`anchored_todos`
        (including case variants and zero-padded decimal spellings). A todo with
        a terminal ``STATUS`` (done / won't-do / wontfix / auto-timeout) is
        excluded; review-mode todos (``meta.review`` set) are not change
        requests and are skipped."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT handle FROM chunks WHERE chunk_id = %s", (chunk_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no chunk {chunk_id}")
            exact, decimal = self._todo_anchor_groups([f"dc{chunk_id}"], conn=conn)
            rows = conn.execute(
                "SELECT r.ref_id, r.title, r.meta->>'proposed_text' "
                "FROM refs r "
                + _TODO_ANCHOR_JOIN
                + "WHERE r.kind = 'todo' AND r.retired_at IS NULL AND "
                + _TODO_ANCHOR_MATCH
                + " AND r.meta->>'proposed_text' IS NOT NULL "
                "  AND r.meta->>'review' IS NULL "
                "  AND NOT EXISTS ("
                "    SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
                "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
                "      AND t.value IN ('done', 'won''t-do', 'wontfix', "
                "                      'auto-timeout')) "
                "ORDER BY r.ref_id",
                (list(exact), list(decimal)),
            ).fetchall()
        return [
            {"ref_id": r[0], "title": r[1] or "", "proposed_text": r[2] or ""}
            for r in rows
        ]

    # ---- element→chunk bindings ------------------------------
    #
    # A diagram (figure / mermaid) element is bound to the chunk it depicts
    # via a chunk-level ``depicts`` link from the diagram's SOURCE chunk to
    # the target chunk/ref. The element's stable source ``id=`` is the join
    # key; it lives in ``links.meta.elements`` (a set), NOT a column — the
    # links UNIQUE key is (src, dst, relation), so ONE row per edge carries
    # every element that anchors it. Kind-agnostic: any chunk that owns a
    # stable-id'd source can bind.

    @staticmethod
    def _binding_handle(kind: str, ref_id: int, chunk_id: int | None) -> str:
        """Canonical universal handle for a bind target — a chunk handle
        (``dc42``/``pc10``) when chunk-level, else the record handle
        (``me5``). Falls back to ``kind:id`` for a kind with no handle code."""
        try:
            if chunk_id is not None:
                return handle_registry.format_handle(kind, int(chunk_id), chunk=True)
            return handle_registry.format_handle(kind, int(ref_id))
        except Exception:
            return f"{kind}:{chunk_id if chunk_id is not None else ref_id}"

    def _ref_of_chunk(self, conn: psycopg.Connection, chunk_id: int) -> int:
        row = conn.execute(
            "SELECT ref_id FROM chunks WHERE chunk_id = %s AND retired_at IS NULL",
            (chunk_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"no live source chunk {chunk_id} to bind from")
        return int(row[0])

    def bind_element(
        self,
        *,
        node_chunk_id: int,
        element: str,
        target: str,
        relation: str = "depicts",
        set_by: str = "agent",
        conn: psycopg.Connection | None = None,
    ) -> None:
        """Bind diagram element ``element`` (a stable source id) to
        ``target`` (a universal handle — ``dc…`` draft chunk, ``pc…`` paper
        chunk, ``me…`` memory, …). Idempotent: merged into the edge's
        ``meta.elements`` set, one link row per (source, target, relation)."""
        element = element.strip()
        if not element:
            raise BadInput("an element id is required to bind")

        def _do(c: psycopg.Connection) -> None:
            src_ref = self._ref_of_chunk(c, node_chunk_id)
            rh = self._host.resolve_handle(target, conn=c)
            if rh is None:
                raise BadInput(
                    f"cannot resolve bind target {target!r}",
                    next="pass a live universal handle (dc…/pc…/me…/pa…)",
                )
            dst_ref, dst_chunk = rh.ref_id, rh.chunk_id
            if src_ref == dst_ref and node_chunk_id == (dst_chunk or -1):
                raise BadInput("an element cannot depict its own source chunk")
            row = c.execute(
                "SELECT link_id, meta FROM links "
                "WHERE src_ref_id = %s AND src_chunk_id = %s "
                "  AND dst_ref_id = %s AND dst_chunk_id IS NOT DISTINCT FROM %s "
                "  AND relation = %s",
                (src_ref, node_chunk_id, dst_ref, dst_chunk, relation),
            ).fetchone()
            if row is not None:
                link_id, meta = int(row[0]), (row[1] or {})
                elems = list(dict.fromkeys([*(meta.get("elements") or []), element]))
                c.execute(
                    "UPDATE links SET meta = jsonb_set(meta, '{elements}', %s) "
                    "WHERE link_id = %s",
                    (Jsonb(elems), link_id),
                )
            else:
                c.execute(
                    "INSERT INTO links "
                    "  (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, "
                    "   relation, set_by, meta) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        src_ref,
                        node_chunk_id,
                        dst_ref,
                        dst_chunk,
                        relation,
                        set_by,
                        Jsonb({"elements": [element]}),
                    ),
                )

        if conn is not None:
            _do(conn)
        else:
            with self.pool.connection() as c:
                _do(c)

    def unbind_element(
        self,
        *,
        node_chunk_id: int,
        element: str,
        target: str | None = None,
        relation: str = "depicts",
        conn: psycopg.Connection | None = None,
    ) -> int:
        """Remove ``element`` from the node's bindings. With ``target`` given,
        only that edge; otherwise every ``relation`` edge of the node. A row
        whose element set empties is deleted. Returns the number of edges
        touched."""
        element = element.strip()

        def _do(c: psycopg.Connection) -> int:
            src_ref = self._ref_of_chunk(c, node_chunk_id)
            filt = "src_ref_id = %s AND src_chunk_id = %s AND relation = %s"
            params: list[Any] = [src_ref, node_chunk_id, relation]
            if target is not None:
                rh = self._host.resolve_handle(target, conn=c)
                if rh is None:
                    raise BadInput(f"cannot resolve unbind target {target!r}")
                filt += " AND dst_ref_id = %s AND dst_chunk_id IS NOT DISTINCT FROM %s"
                params += [rh.ref_id, rh.chunk_id]
            rows = c.execute(
                f"SELECT link_id, meta FROM links WHERE {filt}", params
            ).fetchall()
            touched = 0
            for link_id, meta in rows:
                elems = list((meta or {}).get("elements") or [])
                if element not in elems:
                    continue
                touched += 1
                elems = [e for e in elems if e != element]
                if elems:
                    c.execute(
                        "UPDATE links SET meta = jsonb_set(meta, '{elements}', %s) "
                        "WHERE link_id = %s",
                        (Jsonb(elems), int(link_id)),
                    )
                else:
                    c.execute("DELETE FROM links WHERE link_id = %s", (int(link_id),))
            return touched

        if conn is not None:
            return _do(conn)
        with self.pool.connection() as c:
            return _do(c)

    def element_bindings(self, node_chunk_id: int) -> list[dict[str, Any]]:
        """Every element→target binding anchored on diagram source chunk
        ``node_chunk_id`` — one entry per (element, target), exploding
        ``meta.elements``. Each: ``{element, relation, kind, ident, handle,
        chunk_id, title}``. Drives the prepared-context assembler (slice 2)."""
        sql = """
            SELECT l.meta, l.relation, o.ref_id, o.kind, l.dst_chunk_id,
                   (SELECT ri.id_value FROM ref_identifiers ri
                     WHERE ri.ref_id = o.ref_id AND ri.id_kind = 'cite_key'
                     ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug,
                   o.title
              FROM links l
              JOIN refs o ON o.ref_id = l.dst_ref_id
             WHERE l.src_chunk_id = %s AND l.relation = 'depicts'
               AND o.retired_at IS NULL
             ORDER BY l.created_at
        """
        out: list[dict[str, Any]] = []
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (node_chunk_id,)).fetchall()
        for meta, relation, oid, kind, dst_chunk, slug, title in rows:
            handle = self._binding_handle(
                str(kind), int(oid), int(dst_chunk) if dst_chunk is not None else None
            )
            for element in (meta or {}).get("elements") or []:
                out.append(
                    {
                        "element": element,
                        "relation": relation,
                        "kind": kind,
                        "ident": slug or str(oid),
                        "handle": handle,
                        "chunk_id": int(dst_chunk) if dst_chunk is not None else None,
                        "title": (title or "").split("\n", 1)[0][:80],
                    }
                )
        return out

    def set_element_bindings(
        self,
        *,
        node_chunk_id: int,
        desired: list[dict[str, Any]],
        set_by: str = "agent",
    ) -> dict[str, int]:
        """Reconcile a diagram source chunk's full binding set to
        ``desired`` (``{element, target, relation?}`` list — the turn
        loop's ``links`` array): adds missing, removes absent; unresolvable
        targets are skipped, never failing the turn. Returns ``{'added':
        n, 'removed': m}``. Empty ``desired`` clears all bindings; omit the
        call entirely to leave bindings untouched."""
        have: set[tuple[str, str, str]] = {
            (b["element"], b["handle"], b["relation"])
            for b in self.element_bindings(node_chunk_id)
        }
        want: set[tuple[str, str, str]] = set()
        added = removed = 0
        with self.pool.connection() as conn:
            for spec in desired:
                element = str(spec.get("element", "")).strip()
                target = str(spec.get("target", "")).strip()
                relation = str(spec.get("relation") or "depicts").strip()
                if not element or not target:
                    continue
                rh = self._host.resolve_handle(target, conn=conn)
                if rh is None:
                    continue  # skip unresolvable — don't fail the turn
                canon = self._binding_handle(rh.kind, rh.ref_id, rh.chunk_id)
                want.add((element, canon, relation))
            for element, canon, relation in want - have:
                self.bind_element(
                    node_chunk_id=node_chunk_id,
                    element=element,
                    target=canon,
                    relation=relation,
                    set_by=set_by,
                    conn=conn,
                )
                added += 1
            for element, canon, relation in have - want:
                self.unbind_element(
                    node_chunk_id=node_chunk_id,
                    element=element,
                    target=canon,
                    relation=relation,
                    conn=conn,
                )
                removed += 1
        return {"added": added, "removed": removed}

    def live_paper_cites(self, handles: set[str], slugs: set[str]) -> set[str]:
        """Citation tokens resolving to a **live paper we hold** — the draft
        reader's local-vs-external colouring signal. ``handles`` are
        universal handles (``pc10`` chunk, ``pa42624`` record); ``slugs``
        are ``§slug``/``paper:slug`` cite_keys. Returns the subset (handle
        or slug) pointing at a live ``kind='paper'`` ref; anything not
        returned is an **external reference**. One connection, batched by
        target table."""
        chunk_pks: dict[int, str] = {}
        record_pks: dict[int, str] = {}
        for h in handles:
            parsed = handle_registry.parse(h)
            if parsed is None or parsed[0] != "paper":
                continue
            _kind, is_chunk, pk = parsed
            (chunk_pks if is_chunk else record_pks)[pk] = handle_registry.normalize(h)
        slug_list = list(slugs)
        live: set[str] = set()
        if not (slug_list or chunk_pks or record_pks):
            return live
        with self.pool.connection() as conn:
            if slug_list:
                rows = conn.execute(
                    "SELECT ri.id_value FROM ref_identifiers ri "
                    "JOIN refs r ON r.ref_id = ri.ref_id "
                    "WHERE ri.id_kind = 'cite_key' AND r.kind = 'paper' "
                    "  AND r.retired_at IS NULL AND ri.id_value = ANY(%s)",
                    (slug_list,),
                ).fetchall()
                live |= {str(v) for (v,) in rows}
            if chunk_pks:
                rows = conn.execute(
                    "SELECT c.chunk_id FROM chunks c "
                    "JOIN refs r ON r.ref_id = c.ref_id "
                    "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
                    "  AND c.retired_at IS NULL AND c.chunk_id = ANY(%s)",
                    (list(chunk_pks),),
                ).fetchall()
                live |= {chunk_pks[int(pk)] for (pk,) in rows}
            if record_pks:
                rows = conn.execute(
                    "SELECT r.ref_id FROM refs r "
                    "WHERE r.kind = 'paper' AND r.retired_at IS NULL "
                    "  AND r.ref_id = ANY(%s)",
                    (list(record_pks),),
                ).fetchall()
                live |= {record_pks[int(rid)] for (rid,) in rows}
        return live

    def chunk_edit_stats(
        self, ref_id: int, handles: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Per-chunk edit churn from ``chunk_events`` — ``{handle:
        {edits, last_at}}`` where ``edits`` counts ``edited`` events (the
        "changed Nx" chip) and ``last_at`` is the most recent event time.
        A chunk with only its ``created`` event has ``edits=0``.

        ``handles`` are draft-family chunk addresses; each row groups
        under the address the caller passed. The handle's kind code must
        be the owning ref's true kind — a ``pe<N>`` posted against a draft
        must not read chunk ``N``'s data back under a plan address
        (gr693825)."""
        by_id: dict[int, tuple[str, str]] = {}
        for h in handles:
            parsed = handle_registry.parse(h.strip())
            if parsed is not None and parsed[1]:
                by_id[parsed[2]] = (h.strip(), parsed[0])
        if not by_id:
            return {}
        sql = """
            SELECT c.chunk_id, r.kind AS owner_kind,
                   count(*) FILTER (WHERE ce.event_kind = 'edited') AS edits,
                   max(ce.ts) AS last_at
              FROM chunks c
              JOIN refs r ON r.ref_id = c.ref_id
              JOIN chunk_events ce ON ce.chunk_id = c.chunk_id
             WHERE c.ref_id = %s AND c.chunk_id = ANY(%s)
             GROUP BY c.chunk_id, r.kind
        """
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (ref_id, list(by_id))).fetchall()
        return {
            by_id[int(cid)][0]: {"edits": int(edits), "last_at": last_at}
            for cid, owner_kind, edits, last_at in rows
            if by_id[int(cid)][1] == owner_kind
        }

    def block_views(
        self, ref_id: int, handles: list[str] | None = None
    ) -> dict[str, dict[str, str]]:
        """Per-block ``{handle: {summary, keywords}}`` for a draft.
        ``summary`` = the ``llm-v1`` two-part summary (``chunk_summaries``),
        but only when it still describes the current text — a stored
        ``content_sha`` matching the chunk's own. An edited chunk keeps its
        stale summary row until the ``llm_summarize`` worker re-derives it
        (derived data re-derives on the sha mismatch), and serving it in the
        meantime hands editors a gist of text that is no longer there
        (gr514407); unverifiable legacy rows (``content_sha IS NULL``) get
        the same treatment. ``keywords`` = comma-joined KeyBERT terms
        (``chunks.keywords``, first 12); either is ``''`` before the
        ``llm_summarize``/``chunk_keywords`` workers reach the chunk —
        callers fall back (summary → keywords → truncated text). Shared by
        the web reader's view slider and the outline render. ``handles``
        scopes the result (the on-demand row path must not re-scan the
        whole draft per row); ``None`` = whole draft. Whole-draft keys are
        the owning ref's chunk code (``dc<id>`` draft, ``pe<id>`` plan, …)
        so plan/figure/mermaid callers looking chunks up by their own
        handle namespace hit, not miss. A scoped handle's kind code must
        likewise be the owning ref's true kind — a ``pe<N>`` posted
        against a draft must not read chunk ``N``'s data back under a
        plan address (gr693825)."""
        where = "c.ref_id = %s AND c.retired_at IS NULL AND c.pos IS NOT NULL AND c.ord >= 0"
        params: tuple[Any, ...] = (ref_id,)
        by_id: dict[int, tuple[str, str]] = {}
        if handles is not None:
            for h in handles:
                parsed = handle_registry.parse(h.strip())
                if parsed is not None and parsed[1]:
                    by_id[parsed[2]] = (h.strip(), parsed[0])
            if not by_id:
                return {}
            where += " AND c.chunk_id = ANY(%s)"
            params = (ref_id, list(by_id))
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT c.chunk_id, r.kind, c.keywords,
                       (SELECT s.text FROM chunk_summaries s
                          WHERE s.chunk_id = c.chunk_id
                            AND s.summarizer = 'llm-v1'
                            AND s.status = 'ok'
                            AND s.content_sha = c.content_sha
                          LIMIT 1) AS summary
                  FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                 WHERE {where}
                """,
                params,
            ).fetchall()
        return {
            (
                by_id[int(cid)][0]
                if by_id
                else (
                    handle_registry.try_format(str(rkind), int(cid), chunk=True)
                    or f"dc{cid}"
                )
            ): {
                "keywords": ", ".join((kws or [])[:12]),
                "summary": (summary or "").strip(),
            }
            for cid, rkind, kws, summary in rows
            if not by_id or by_id[int(cid)][1] == rkind
        }

    def draft_toc(
        self, ref_id: int, *, root_handle: str | None = None
    ) -> list[TocEntry]:
        """The heading-only DFS skeleton (the TOC) for a draft, or for the
        subtree under ``root_handle`` (TOC at any hierarchy level). Each
        heading carries its gist (``llm-v1`` summary) and keywords when a
        worker has produced them; fresh drafts just show titles."""
        root_id: int | None = None
        if root_handle is not None:
            head = self.get_draft_chunk(root_handle)
            if head is None:
                raise ValueError(f"toc: unknown heading {root_handle!r}")
            root_id = head.chunk_id
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                -- Headings form their own tree (only headings have
                -- children), so walk chunk_kind='heading' by parent.
                WITH RECURSIVE h AS (
                    SELECT chunk_id, text, keywords, pos, content_sha,
                           meta->>'style' AS style,
                           pos AS sort_path, 0 AS depth
                      FROM chunks
                     WHERE ref_id = %s AND chunk_kind = 'heading'
                       AND retired_at IS NULL AND pos IS NOT NULL
                       AND parent_chunk_id IS NOT DISTINCT FROM %s
                    UNION ALL
                    SELECT c.chunk_id, c.text, c.keywords, c.pos,
                           c.content_sha, c.meta->>'style',
                           h.sort_path || '/' || c.pos, h.depth + 1
                      FROM chunks c JOIN h ON c.parent_chunk_id = h.chunk_id
                     WHERE c.chunk_kind = 'heading' AND c.retired_at IS NULL
                       AND c.pos IS NOT NULL
                )
                SELECT h.chunk_id, h.depth, h.text, h.keywords,
                       (SELECT s.text FROM chunk_summaries s
                         WHERE s.chunk_id = h.chunk_id
                           AND s.summarizer = 'llm-v1'
                           AND s.status = 'ok'
                           AND s.content_sha = h.content_sha
                         LIMIT 1) AS gist,
                       h.chunk_id
                  FROM h
                 WHERE h.style IS NULL OR NOT (h.style = ANY(%s))
                 ORDER BY h.sort_path COLLATE "C" ASC
                """,
                (ref_id, root_id, sorted(SEPARATOR_STYLES)),
            ).fetchall()
        return [
            TocEntry(
                chunk_id=int(r[0]),
                depth=r[1],
                title=r[2],
                keywords=list(r[3] or []),
                gist=r[4],
            )
            for r in rows
        ]

    # -- position resolution -------------------------------------------------

    @staticmethod
    def _ghost_bracket(
        sibs: list[DraftChunk], tgt: DraftChunk, *, before: bool
    ) -> tuple[str | None, str | None]:
        """(lo, hi) for inserting relative to a *retired* anchor (gripe
        49153). ``get_draft_chunk`` returns live-or-retired, but
        ``_children`` yields only live siblings, so a retired anchor is
        absent from ``sibs`` and a plain index lookup would raise. A
        retired chunk keeps its ``pos``, so it still names a valid slot:
        bracket the live siblings by position — ``before`` → (live-pred,
        ghost.pos]; else [ghost.pos, live-succ). Keeps a stale handle
        working instead of a 500 (reachable only by a caller holding an
        old handle — search never hands one out). Comparison matches
        ``_children``'s ``ORDER BY pos COLLATE "C"`` (byte order).
        """
        if before:
            lo = max((s.pos for s in sibs if s.pos < tgt.pos), default=None)
            return lo, tgt.pos
        hi = min((s.pos for s in sibs if s.pos > tgt.pos), default=None)
        return tgt.pos, hi

    def _resolve_at(
        self,
        conn: psycopg.Connection,
        ref_id: int,
        at: dict[str, Any] | None,
        *,
        kind: str = "draft",
    ) -> tuple[int | None, str | None, str | None, int | None]:
        """Resolve an `at` intent → (parent_chunk_id, lo_pos, hi_pos,
        anchor_chunk_id). New chunks get fractional keys strictly between
        lo and hi. ``anchor_chunk_id`` is the resolved ``before``/``after``
        target (``None`` for ``into``/``first``/``last``/default) — the
        caller stamps it into the created event's ``source.anchor`` so a
        later ``after`` on the same anchor lands behind what already
        queued there (gr592767)."""
        at = at or {}
        anchor = at.get("before") or at.get("after")
        if anchor is not None:
            tgt = self.get_draft_chunk(anchor, kind=kind)
            if tgt is None:
                raise NotFound(f"at: unknown chunk handle {anchor!r}")
            sibs = self._children(conn, ref_id, tgt.parent_chunk_id)
            idx = next(
                (i for i, s in enumerate(sibs) if s.chunk_id == tgt.chunk_id), None
            )
            if idx is None:  # anchor retired → recover into its ghost slot
                # No queue extension here: the ghost names a fixed slot —
                # what was queued behind it while it lived stays put
                # (test_add_after_retired_anchor_recovers).
                lo, hi = self._ghost_bracket(sibs, tgt, before="before" in at)
                return tgt.parent_chunk_id, lo, hi, tgt.chunk_id
            if "before" in at:
                lo = sibs[idx - 1].pos if idx > 0 else None
                hi = tgt.pos
            else:
                lo = tgt.pos
                hi = sibs[idx + 1].pos if idx + 1 < len(sibs) else None
                ext = self._extend_after_run(conn, tgt.chunk_id, sibs[idx + 1 :])
                if ext is not None:
                    lo, hi = ext
            return tgt.parent_chunk_id, lo, hi, tgt.chunk_id

        into = at.get("into")
        if into is not None:
            parent = self.get_draft_chunk(into, kind=kind)
            if parent is None:
                raise NotFound(f"at: unknown parent handle {into!r}")
            kids = self._children(conn, ref_id, parent.chunk_id)
            if at.get("first"):
                return parent.chunk_id, None, (kids[0].pos if kids else None), None
            return parent.chunk_id, (kids[-1].pos if kids else None), None, None

        roots = self._children(conn, ref_id, None)
        if at.get("first"):
            return None, None, (roots[0].pos if roots else None), None
        return None, (roots[-1].pos if roots else None), None, None

    @staticmethod
    def _extend_after_run(
        conn: psycopg.Connection,
        anchor_id: int,
        after_sibs: list[DraftChunk],
    ) -> tuple[str | None, str | None] | None:
        """``(lo, hi)`` behind the queue already anchored at ``anchor_id``
        — ``None`` when no queued chunk leads ``after_sibs``, so the caller
        keeps its default slot.

        ``at={'after': X}`` queues behind X: each insert records the anchor
        it resolved on its ``created`` event (``source.anchor``), and the
        next ``after: X`` lands behind the run instead of leapfrogging it —
        a batch of inserts sharing one anchor lands in call order
        (gr592767 — three figure/table puts used to stack reversed and took
        three ``move=`` calls to undo). The queue is transitive — a chunk
        queued behind a queued chunk counts — and ends at the first sibling
        not anchored into it, so ``after:`` still wedges in directly behind
        an anchor whose queue is empty.
        """
        if not after_sibs:
            return None
        rows = conn.execute(
            """
            SELECT chunk_id, source->>'anchor' FROM chunk_events
             WHERE event_kind = 'created' AND chunk_id = ANY(%s)
            """,
            ([s.chunk_id for s in after_sibs],),
        ).fetchall()
        anchored = {int(r[0]): r[1] for r in rows}
        queue = {str(anchor_id)}
        end = -1
        for j, sib in enumerate(after_sibs):
            if anchored.get(sib.chunk_id) not in queue:
                break
            end = j
            queue.add(str(sib.chunk_id))
        if end < 0:
            return None
        hi = after_sibs[end + 1].pos if end + 1 < len(after_sibs) else None
        return after_sibs[end].pos, hi

    # -- create / add --------------------------------------------------------

    def draft_attached_work(
        self, draft_ref_id: int, *, limit: int = 20
    ) -> list[DraftWorkItem]:
        """Open todos working on this draft, blocked-first, capped. Walks
        ``draft → (draft-of) → project root → todo subtree`` for open
        todos that are *blocked* (``OPEN:child-failed:*`` bubble) or have
        a non-succeeded child job (running/queued/failed) — so a failed
        enrichment job registers on the draft instead of silently parking
        out of rotation. Clean, fully-done work is omitted."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                WITH RECURSIVE proj AS (
                    SELECT l.dst_ref_id AS pid FROM links l
                      JOIN refs o ON o.ref_id = l.dst_ref_id
                                 AND o.retired_at IS NULL
                     WHERE l.src_ref_id = %(draft)s AND l.relation = 'draft-of'
                     ORDER BY l.dst_ref_id LIMIT 1
                ),
                subtree AS (
                    SELECT r.ref_id FROM refs r JOIN proj ON r.ref_id = proj.pid
                    UNION ALL
                    SELECT c.ref_id FROM refs c
                      JOIN subtree s ON c.parent_id = s.ref_id
                     WHERE c.kind = 'todo' AND c.retired_at IS NULL
                ),
                open_todos AS (
                    SELECT r.ref_id, r.title
                      FROM refs r
                      JOIN subtree s ON s.ref_id = r.ref_id
                      JOIN ref_tags rt ON rt.ref_id = r.ref_id
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE r.kind = 'todo' AND r.retired_at IS NULL
                       AND t.namespace = 'STATUS' AND t.value = 'open'
                ),
                bubbles AS (
                    SELECT rt.ref_id, count(*) AS n
                      FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE t.namespace = 'OPEN' AND t.value LIKE 'child-failed:%%'
                     GROUP BY rt.ref_id
                ),
                jobs AS (
                    SELECT j.parent_id AS todo_id, j.ref_id AS job_id,
                           COALESCE(t.value, 'queued') AS status
                      FROM refs j
                      LEFT JOIN ref_tags rt ON rt.ref_id = j.ref_id
                      LEFT JOIN tags t
                        ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                     WHERE j.kind = 'job' AND j.retired_at IS NULL
                ),
                asks AS (
                    -- ``ask-user[:question]`` tags: work waiting on a human.
                    SELECT rt.ref_id,
                           array_agg(t.value ORDER BY t.value) AS ask_tags
                      FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE t.namespace = 'OPEN'
                       AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
                     GROUP BY rt.ref_id
                )
                SELECT o.ref_id, o.title,
                       (b.n IS NOT NULL) AS blocked,
                       COALESCE(
                           jsonb_agg(
                               jsonb_build_array(jb.job_id, jb.status)
                               ORDER BY jb.job_id
                           ) FILTER (WHERE jb.job_id IS NOT NULL),
                           '[]'::jsonb
                       ) AS jobs,
                       a.ask_tags
                  FROM open_todos o
                  LEFT JOIN bubbles b ON b.ref_id = o.ref_id
                  LEFT JOIN jobs jb ON jb.todo_id = o.ref_id
                  LEFT JOIN asks a ON a.ref_id = o.ref_id
                 GROUP BY o.ref_id, o.title, b.n, a.ask_tags
                HAVING b.n IS NOT NULL
                    OR a.ask_tags IS NOT NULL
                    OR bool_or(jb.status IN ('running', 'queued', 'failed'))
                 ORDER BY (b.n IS NOT NULL OR a.ask_tags IS NOT NULL) DESC,
                          o.ref_id
                 LIMIT %(limit)s
                """,
                {"draft": draft_ref_id, "limit": int(limit)},
            ).fetchall()
        items: list[DraftWorkItem] = []
        for ref_id, title, blocked, jobs, ask_tags in rows:
            first = (title or "").strip().splitlines()[0] if title else ""
            items.append(
                DraftWorkItem(
                    todo_id=int(ref_id),
                    title=first,
                    blocked=bool(blocked),
                    jobs=tuple((int(j[0]), str(j[1])) for j in (jobs or [])),
                    asks=tuple(str(t) for t in (ask_tags or [])),
                )
            )
        return items

    def resolve_ask_question(self, ref_id: int, tag_value: str) -> str:
        """Turn an ``ask-user`` tag *value* into the human question text.
        ``tag_value`` is the part after ``ask-user:`` — the literal inline
        question, the empty string (bare "any human will do" marker), or a
        ``see-chunk-N`` redirect for a question that overflowed the
        80-char tag cap into a ``tag_overflow`` chunk (read back and its
        ``ask-user:``/``halt:`` prefix peeled). Returns "" for the bare
        marker or an unresolvable handle."""
        value = (tag_value or "").strip()
        m = _SEE_CHUNK_RE.match(value)
        if m is None:
            return value
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s AND ord = %s "
                "AND chunk_kind = 'tag_overflow'",
                (ref_id, int(m.group(1))),
            ).fetchone()
        if not row or not row[0]:
            return ""
        text = str(row[0]).strip()
        # The writer stores ``"<ns>: <question>"`` — peel the namespace off.
        for ns in ("ask-user", "halt"):
            if text.startswith(f"{ns}:"):
                return text[len(ns) + 1 :].strip()
        return text

    def job_fail_reason(self, job_ref_id: int, *, limit: int = 240) -> str | None:
        """First line of a failed job's reason — *why* it died — so the
        draft view can say so instead of a bare "failed". Prefers the
        ``job_summary`` chunk (captured stdout, whitespace-collapsed); most
        dispatchers only write that on the SUCCESS tail, so a failed job
        usually has none and falls back to the first line of the latest
        ``job_event`` chunk (the ``record_failure`` diagnostic). Capped at
        ``limit`` chars; ``None`` when neither chunk exists.

        Mirrors, without importing (would be circular: ``precis.handlers``
        imports ``precis.store`` at module scope), the query shape of
        ``handlers._todo_views._latest_job_event_reasons``.

        Both kinds resolve in ONE round-trip (``job_summary`` outranking
        ``job_event``) rather than query-then-fallback — this runs per
        failed job inside ``precis_web.routes.drafts._work_items``'s loop,
        a page-render hot path, and a failed job almost never has a
        summary, so a second query would double the *common* case."""
        with self.pool.connection() as conn:
            row = conn.execute(
                # The CASE keeps each kind's ORIGINAL tie-break when a job
                # has several of one: FIRST job_summary (ord ASC), LATEST
                # job_event (ord DESC, via the negation). Collapsing both to
                # one direction would be a silent behaviour change.
                "SELECT chunk_kind, text FROM chunks "
                "WHERE ref_id = %s AND chunk_kind IN ('job_summary', 'job_event') "
                "ORDER BY (chunk_kind = 'job_summary') DESC, "
                "         CASE WHEN chunk_kind = 'job_summary' "
                "              THEN ord ELSE -ord END ASC "
                "LIMIT 1",
                (int(job_ref_id),),
            ).fetchone()
        if not row or not row[1]:
            return None
        kind, raw = str(row[0]), str(row[1])
        if kind == "job_summary":
            # Captured stdout: whitespace-collapsed whole, as before.
            text = " ".join(raw.split())
        else:
            # ``job_event`` is a message line followed by a ``--- tail ---``
            # block of raw subprocess output — the UI wants the message.
            text = raw.split("\n", 1)[0].strip()
        return text[:limit].rstrip() + ("…" if len(text) > limit else "")

    def draft_owners(self, draft_ref_id: int) -> list[int]:
        """Live (non-retired) project todos the draft is ``draft-of``-bound
        to, ascending by ref id. A link whose target todo was retired is
        dangling and never counts (gr461762)."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT l.dst_ref_id FROM links l
                  JOIN refs r ON r.ref_id = l.dst_ref_id
                 WHERE l.src_ref_id = %s AND l.relation = 'draft-of'
                   AND r.retired_at IS NULL
                 ORDER BY l.dst_ref_id
                """,
                (draft_ref_id,),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def draft_owner(self, draft_ref_id: int) -> int | None:
        """The draft's one live owner project, or ``None``. The single rule
        every ``draft → project`` reader shares: retired owners are skipped;
        when more than one live owner remains (a hygiene fault, counted by
        :meth:`draft_owner_audit`) the lowest ref id wins, deterministically,
        and a warning is logged."""
        owners = self.draft_owners(draft_ref_id)
        if len(owners) > 1:
            _log.warning(
                "draft %s has %d live draft-of owners %s; using %s",
                draft_ref_id,
                len(owners),
                owners,
                owners[0],
            )
        return owners[0] if owners else None

    def draft_owner_audit(self) -> dict[str, list[int]]:
        """Read-only ``draft-of`` hygiene scan over live drafts:
        ``multi_owner`` = drafts with more than one live owner,
        ``dangling`` = drafts with a draft-of link to a retired ref."""
        with self.pool.connection() as conn:
            multi = conn.execute(
                """
                SELECT l.src_ref_id FROM links l
                  JOIN refs d ON d.ref_id = l.src_ref_id AND d.retired_at IS NULL
                  JOIN refs o ON o.ref_id = l.dst_ref_id AND o.retired_at IS NULL
                 WHERE l.relation = 'draft-of'
                 GROUP BY l.src_ref_id HAVING count(*) > 1
                 ORDER BY l.src_ref_id
                """
            ).fetchall()
            dangling = conn.execute(
                """
                SELECT DISTINCT l.src_ref_id FROM links l
                  JOIN refs d ON d.ref_id = l.src_ref_id AND d.retired_at IS NULL
                  JOIN refs o ON o.ref_id = l.dst_ref_id AND o.retired_at IS NOT NULL
                 WHERE l.relation = 'draft-of'
                 ORDER BY l.src_ref_id
                """
            ).fetchall()
        return {
            "multi_owner": [int(r[0]) for r in multi],
            "dangling": [int(r[0]) for r in dangling],
        }

    def create_draft(
        self,
        *,
        name: str,
        title: str,
        project_ref_id: int | None = None,
        meta: dict[str, Any] | None = None,
        kind: str = "draft",
        relation: str = "draft-of",
    ) -> tuple[Any, DraftChunk]:
        """Create a draft (or ``kind='plan'``/``'make'``) ref, born with a
        title `heading` chunk so it is never empty. With ``project_ref_id``
        it is bound 1:1 to that project via ``relation``
        (``draft-of``/``plan-of``, each 1:1 per project — so a project can
        own both without collision); ``None`` skips the binding entirely
        (a ``make`` tree hangs off the design graph instead).
        Returns ``(ref, title_chunk)``."""
        with self.tx() as conn:
            if project_ref_id is not None:
                # The functional-slot query is the link validator's
                # (``LinksMixin.functional_conflict``) — one definition of
                # "this project already has one".
                dup = self._host.functional_conflict(
                    relation, project_ref_id, conn=conn
                )
                if dup is not None:
                    raise ValueError(
                        f"project ref {project_ref_id} already has a {kind}"
                    )
            ref = self._host.insert_ref(
                kind=kind,
                slug=name,
                title=title,
                meta=dict(meta or {}),
                conn=conn,
            )
            title_chunk = self._insert_draft_chunk(
                conn,
                ref_id=ref.id,
                chunk_kind="heading",
                text=title,
                parent_chunk_id=None,
                pos=key_between(None, None),
                source={"reason": "draft-title"},
                kind=kind,
            )
            if project_ref_id is not None:
                self._host.add_link(
                    src_ref_id=ref.id,
                    dst_ref_id=project_ref_id,
                    relation=relation,
                    conn=conn,
                )
        return ref, title_chunk

    def draft_title_chunk_id(
        self, conn: psycopg.Connection, ref_id: int
    ) -> tuple[int, str] | None:
        """The ``(chunk_id, text)`` of a draft's title heading — the live
        root heading first in reading order, the chunk ``create_draft``
        laid down. ``None`` for a draft that has none (imported, first
        block not a root heading) — not an error; the caller renames the
        ref alone.

        Reading order on ``pos`` (a fractional key over
        :data:`precis.utils.fractional.DIGITS`, i.e. byte order) MUST sort
        ``COLLATE "C"``, matching ``_children`` — the default connection
        collation is locale-aware (``en_US``), which ranks e.g. ``'k' <
        'V'`` despite ``'V' < 'k'`` byte-wise, so plain ``ORDER BY pos ASC``
        can silently return a *later* heading as "first" (gr262873: a
        two-heading draft had its title overwritten into the second,
        unrelated heading). Two live root headings tying on the exact same
        ``pos`` (should not happen — fractional keys are per-insert-unique
        — but would leave "first" genuinely undefined) refuse rather than
        pick one to clobber."""
        rows = conn.execute(
            """SELECT chunk_id, text, pos FROM chunks
                WHERE ref_id = %s AND chunk_kind = 'heading'
                  AND parent_chunk_id IS NULL
                  AND pos IS NOT NULL AND retired_at IS NULL
                ORDER BY pos COLLATE "C" ASC LIMIT 2""",
            (ref_id,),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0][2] == rows[1][2]:
            raise BadInput(
                f"draft ref {ref_id} has two root headings tied at the same "
                "position — the title heading is ambiguous, refusing to "
                "guess which one to rename",
                next='create {"path": "draft/edit", "id": "dc<id>", "text": "…"} the intended '
                "heading directly, then fix the tie (move it before/after "
                "its sibling)",
            )
        row = rows[0]
        return (int(row[0]), row[1] or "")

    def set_draft_title(
        self, ref_id: int, title: str, *, source: dict[str, Any] | None = None
    ) -> tuple[str, bool]:
        """Rename a draft: ``refs.title`` **and** its title heading chunk,
        in one transaction. Returns ``(old_title, heading_synced)``.

        The two are separately writable (the heading is an ordinary
        editable chunk; ``refs.title`` had no other write path), so a
        draft could show one title in its reader and another in every
        search result/list/link chip. Renaming always writes both,
        converging even from an already-diverged state — a heading whose
        text no longer matches ``refs.title`` is overwritten, not
        preserved.

        The heading is edited in place (``chunk_id``/``handle`` survive,
        per :meth:`edit_text`), so inbound anchors stay live and only
        derived data re-derives off the new ``content_sha``."""
        clean = (title or "").strip()
        if not clean:
            raise BadInput(
                "a draft title can't be blank",
                next='create {"path": "draft/edit", "id": "<slug>", "title": "…"}',
            )
        with self.tx() as conn:
            row = conn.execute(
                "SELECT title FROM refs WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft ref {ref_id}")
            old = row[0] or ""
            # A rename to the name it already has touches neither ``refs`` nor
            # the event log — ``updated_at`` feeds "last touched" (the reader
            # header renders it), so a no-op save must not make the document
            # look freshly edited. The heading sync below still runs: converging
            # an already-drifted heading is exactly the case where the ref title
            # is unchanged.
            if clean != old:
                conn.execute(
                    "UPDATE refs SET title = %s, updated_at = now() WHERE ref_id = %s",
                    (clean, ref_id),
                )
                conn.execute(
                    """INSERT INTO ref_events (ref_id, source, event, payload)
                       VALUES (%s, %s, 'title_changed', %s::jsonb)""",
                    (
                        ref_id,
                        (source or {}).get("actor") or "draft-edit",
                        Jsonb({"old_title": old, "new_title": clean}),
                    ),
                )
            head = self.draft_title_chunk_id(conn, ref_id)
            if head is None:
                return old, False
            chunk_id, prev = head
            if prev == clean:
                return old, True
            sha = content_sha(clean)
            conn.execute(
                "UPDATE chunks SET text = %s, content_sha = %s WHERE chunk_id = %s",
                (clean, sha, chunk_id),
            )
            conn.execute(
                """INSERT INTO chunk_events
                       (chunk_id, event_kind, content_sha, prev_text, source)
                   VALUES (%s, 'edited', %s, %s, %s)""",
                (
                    chunk_id,
                    sha,
                    prev,
                    _event_source(source or {"reason": "draft-title"}),
                ),
            )
        return old, True

    def _insert_forked_chunk(
        self,
        conn: psycopg.Connection,
        *,
        ref_id: int,
        src: dict[str, Any],
    ) -> int:
        """Insert one copy of a source draft chunk for :meth:`fork_draft`.

        Preserves ``ord``/``pos``/``chunk_kind``/``text``/``section_path``/
        ``content_sha``/``meta``/``keywords``/``retired_at`` verbatim (a
        retired source copies retired; a live one's ``content_sha`` still
        matches its text for the embed/summarize workers).
        ``parent_chunk_id`` is left NULL — insertion order doesn't guarantee
        parent-before-child — so :meth:`fork_draft` fixes hierarchy in a
        second pass once every chunk has a new id. Returns the new
        ``chunk_id``."""
        with conn.transaction():  # savepoint
            row = conn.execute(
                """
                INSERT INTO chunks
                    (ref_id, set_by, ord, chunk_kind, text,
                     pos, parent_chunk_id, content_sha, meta,
                     section_path, keywords, retired_at)
                VALUES (%s, 'agent', %s, %s, %s, %s, NULL, %s,
                        %s, %s, %s, %s)
                RETURNING chunk_id
                """,
                (
                    ref_id,
                    src["ord"],
                    src["chunk_kind"],
                    src["text"],
                    src["pos"],
                    src["content_sha"],
                    Jsonb(src["meta"]),
                    src["section_path"],
                    src["keywords"],
                    src["retired_at"],
                ),
            ).fetchone()

        assert row is not None
        new_chunk_id = int(row[0])
        # The event opens a new chunk history. Its fork reason lets
        # export credit the writer model for copying the source text.
        conn.execute(
            """
            INSERT INTO chunk_events
                (chunk_id, event_kind, content_sha, source)
            VALUES (%s, 'created', %s, %s)
            """,
            (
                new_chunk_id,
                src["content_sha"],
                _event_source(
                    {
                        "reason": "fork",
                        "src_chunk_id": src["chunk_id"],
                        "src_event_id": src["src_event_id"],
                    }
                ),
            ),
        )
        return new_chunk_id

    def fork_draft(
        self,
        src_ref_id: int,
        project_id: int,
        *,
        new_slug: str,
        title: str | None = None,
    ) -> Any:
        """Deep-copy an entire draft into a NEW draft bound to
        ``project_id``, leaving ``src_ref_id`` untouched. One transaction:

        1. the ``refs`` row (title/meta/authors/year) under ``new_slug``;
        2. every chunk (live *and* retired), hierarchy intact — fresh
           ``chunk_id`` per copy, everything else (``ord``/``pos``/``chunk_kind``/
           ``text``/``content_sha``/``meta``/``keywords``/``section_path``/
           ``retired_at``) verbatim;
        3. ``chunk_blobs``/``chunk_tags`` side tables keyed on the copies.
           ``chunk_embeddings``/``chunk_summaries`` skipped (worker
           re-derives from ``content_sha``); ``chunk_review`` skipped so
           the copy starts fully unreviewed (pipeline rung 3);
        3b. in-prose intra-draft cross-refs rewritten onto the copies (see
           :func:`_remap_intra_draft_xrefs`) — document-internal, so step
           4's link remap can't reach them and copied verbatim they'd
           dangle into the source; ``content_sha``/``created`` event
           recomputed per rewritten chunk;
        4. every link touching ``src_ref_id`` either direction (INSERT-only
           — source edges untouched, unlike
           :meth:`~precis.store._links_ops.LinksMixin.migrate_links`, which
           deletes them), endpoints remapped onto the new ref/chunks; a
           would-be self-loop after remap is dropped rather than raising
           the ``links_check`` CHECK;
        5. a ``copy-of`` provenance edge new→source (mirrors ``draft-of``/
           ``has-draft`` — ``migrations/0032_draft_relations.sql``);
        6. the ``draft-of`` bind to ``project_id`` (1:1, same guard as
           :meth:`create_draft`).

        Returns the new :class:`~precis.store.types.Ref`. Raises
        ``NotFound`` if ``src_ref_id`` isn't a live draft, ``ValueError``
        if ``project_id`` already owns a draft."""
        with self.tx() as conn:
            dup = self._host.functional_conflict("draft-of", project_id, conn=conn)
            if dup is not None:
                raise ValueError(f"project ref {project_id} already has a draft")

            src_row = conn.execute(
                "SELECT title, meta, authors, year FROM refs "
                "WHERE ref_id = %s AND kind = 'draft' AND retired_at IS NULL",
                (src_ref_id,),
            ).fetchone()
            if src_row is None:
                raise NotFound(f"no live draft ref id={src_ref_id}")
            src_title, src_meta, src_authors, src_year = src_row

            # -- 2/3. chunks + side tables ------------------------------
            # Read the source event cutoff in the same snapshot as the text.
            chunk_rows = conn.execute(
                """
                SELECT chunk_id, ord, chunk_kind, text, pos, parent_chunk_id,
                       content_sha, meta, section_path, keywords, retired_at,
                       handle,
                       coalesce((SELECT max(e.event_id) FROM chunk_events e
                                 WHERE e.chunk_id = c.chunk_id), 0)
                  FROM chunks c WHERE ref_id = %s ORDER BY chunk_id
                """,
                (src_ref_id,),
            ).fetchall()

            # Universal-first precedence (gr693825, the one resolver
            # ``resolve_chunk_token``): a live decimal owner OUTSIDE the
            # source claims a ``¶``-sigiled token before the opaque mint
            # map does — a ``¶Me1234`` resolving to a live memory keeps
            # ``[me1234]``, a ``¶dc<N>`` owned by another draft keeps
            # ``[dcN]``, a ``¶Pc1234`` on a live paper chunk keeps
            # ``[pc1234]`` — never the copy of the chunk that happens to
            # carry the colliding mint. ``claimed_elsewhere`` is keyed on
            # the token's normalized form (``parse`` folds the code's
            # case — every spelling resolves to the same decimal winner);
            # ``claimed_mints`` on the EXACT spelling — a legacy mint is
            # case-sensitive, so ``Me1234`` and ``me1234`` can mint
            # different chunks and must not share a claim key.
            # Resolve before allocating copy IDs, which may claim a token
            # currently owned by a legacy mint.
            source_ids = {row[0] for row in chunk_rows}
            claimed_elsewhere: dict[str, str] = {}
            claimed_mints: dict[str, str] = {}
            # Winners that are chunks of the source draft itself (an old
            # memory handle redirecting into it): remapped to the copy
            # once ``id_map`` exists, not kept pointing at the source.
            claimed_in_source: dict[str, tuple[int, str]] = {}
            xref_tokens = {
                (m.group("legacy") or m.group("plegacy") or "").strip()
                for r in chunk_rows
                for m in _DRAFT_XREF_REMAP_RE.finditer(r[3] or "")
                if m.group("legacy") is not None or m.group("plegacy") is not None
            }
            for tok in xref_tokens:
                parsed = handle_registry.parse(tok)
                if parsed is None:
                    continue
                winner = self.resolve_chunk_token(tok, conn=conn)
                canon: str | None = None
                _, sel = handle_registry.split_selector(tok)
                suffix = f"~{sel}" if sel is not None else ""
                if (
                    isinstance(winner, ResolvedHandle)
                    and winner.chunk_id is not None
                    and winner.chunk_id in source_ids
                ):
                    claimed_in_source[handle_registry.normalize(tok)] = (
                        winner.chunk_id,
                        suffix,
                    )
                elif isinstance(winner, ResolvedHandle):
                    # The canonical spelling the bare-bracket grammar
                    # accepts — parsed kind/code, same as ``migrate-refs``
                    # emits (a convert redirect keeps the parsed code).
                    canon = (
                        handle_registry.format_handle(
                            parsed[0], parsed[2], chunk=parsed[1]
                        )
                        + suffix
                    )
                    claimed_elsewhere[handle_registry.normalize(tok)] = canon
                elif (
                    isinstance(winner, DraftChunk) and winner.chunk_id not in source_ids
                ):
                    address = handle_registry.try_format(
                        winner.kind, winner.chunk_id, chunk=True
                    )
                    if address is not None:
                        claimed_mints[tok] = address + suffix

            new_ref = self._host.insert_ref(
                kind="draft",
                slug=new_slug,
                title=title or src_title,
                meta=dict(src_meta or {}),
                authors=list(src_authors) if src_authors else None,
                year=src_year,
                conn=conn,
            )

            id_map: dict[int, int] = {}
            handle_to_new_id: dict[str, int] = {}
            old_parents: dict[int, int | None] = {}
            for r in chunk_rows:
                src_chunk = {
                    "chunk_id": r[0],
                    "ord": r[1],
                    "chunk_kind": r[2],
                    "text": r[3],
                    "pos": r[4],
                    "content_sha": r[6],
                    "meta": dict(r[7] or {}),
                    "section_path": list(r[8] or []),
                    "keywords": list(r[9]) if r[9] else None,
                    "retired_at": r[10],
                    "src_event_id": r[12],
                }
                new_chunk_id = self._insert_forked_chunk(
                    conn, ref_id=new_ref.id, src=src_chunk
                )
                id_map[r[0]] = new_chunk_id
                if r[11]:
                    # ``r[11]`` is the source row's retired opaque
                    # ``chunks.handle`` (the copy mints none) — lets a
                    # ``[¶<base58>]`` in copied prose follow its chunk.
                    handle_to_new_id[str(r[11])] = new_chunk_id
                old_parents[r[0]] = r[5]

            for norm_tok, (src_cid, sfx) in claimed_in_source.items():
                claimed_elsewhere[norm_tok] = f"dc{id_map[src_cid]}{sfx}"

            # second pass: fix up parent_chunk_id now every chunk has a
            # new id (a parent can be inserted after its child above).
            for old_id, new_id in id_map.items():
                old_parent = old_parents[old_id]
                if old_parent is not None:
                    conn.execute(
                        "UPDATE chunks SET parent_chunk_id = %s WHERE chunk_id = %s",
                        (id_map[old_parent], new_id),
                    )

            # third pass: rewrite in-prose intra-draft cross-refs so they
            # point at the COPIED chunks, not the source's. These live in the
            # chunk text (document-internal — TOC / \ref), never the links
            # table, so the link remap below can't reach them; copied verbatim
            # they'd dangle back into the source draft. dc<id> == dc+chunk_id,
            # so id_map is the remap. Text change ⇒ recompute content_sha (a
            # pure fn of text) and keep the just-created chunk_events row in
            # sync, so the embed/summarize workers key off the right hash. Safe
            # to UPDATE in place here (unlike a committed body chunk): the copy
            # has no chunk_embeddings/chunk_summaries yet — they're re-derived.
            for r in chunk_rows:
                src_text = r[3]
                new_text = _remap_intra_draft_xrefs(
                    src_text,
                    id_map,
                    handle_to_new_id,
                    claimed_elsewhere,
                    claimed_mints,
                )
                if new_text == src_text:
                    continue
                new_id = id_map[r[0]]
                new_sha = content_sha(new_text)
                conn.execute(
                    "UPDATE chunks SET text = %s, content_sha = %s WHERE chunk_id = %s",
                    (new_text, new_sha, new_id),
                )
                conn.execute(
                    "UPDATE chunk_events SET content_sha = %s "
                    "WHERE chunk_id = %s AND event_kind = 'created'",
                    (new_sha, new_id),
                )

            if id_map:
                old_ids = list(id_map)
                blob_rows = conn.execute(
                    """
                    SELECT chunk_id, bytes, mime, sha256, size_bytes, width, height
                      FROM chunk_blobs WHERE chunk_id = ANY(%s)
                    """,
                    (old_ids,),
                ).fetchall()
                for b_chunk_id, b_bytes, b_mime, b_sha, b_size, b_w, b_h in blob_rows:
                    conn.execute(
                        """
                        INSERT INTO chunk_blobs
                            (chunk_id, bytes, mime, sha256, size_bytes, width, height)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            id_map[b_chunk_id],
                            b_bytes,
                            b_mime,
                            b_sha,
                            b_size,
                            b_w,
                            b_h,
                        ),
                    )
                tag_rows = conn.execute(
                    "SELECT chunk_id, tag_id, set_by FROM chunk_tags "
                    "WHERE chunk_id = ANY(%s)",
                    (old_ids,),
                ).fetchall()
                for t_chunk_id, t_tag_id, t_set_by in tag_rows:
                    conn.execute(
                        "INSERT INTO chunk_tags (chunk_id, tag_id, set_by) "
                        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                        (id_map[t_chunk_id], t_tag_id, t_set_by),
                    )
                # chunk_embeddings / chunk_summaries: skipped, re-derived by
                # the worker from content_sha. chunk_review: skipped, the
                # copy starts fully unreviewed.

            # -- 4. links touching src_ref_id, either direction ---------
            link_rows = conn.execute(
                """
                SELECT src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id,
                       relation, set_by, meta
                  FROM links WHERE src_ref_id = %s OR dst_ref_id = %s
                """,
                (src_ref_id, src_ref_id),
            ).fetchall()
            for (
                l_src_ref,
                l_src_chunk,
                l_dst_ref,
                l_dst_chunk,
                relation,
                set_by,
                meta,
            ) in link_rows:
                if relation in ("draft-of", "plan-of") and l_src_ref == src_ref_id:
                    # the source's own 1:1 project binding — step 6 mints
                    # the copy's; carrying it over gives the source's
                    # project a second draft (gr459050).
                    continue
                new_src_ref = new_ref.id if l_src_ref == src_ref_id else l_src_ref
                new_dst_ref = new_ref.id if l_dst_ref == src_ref_id else l_dst_ref
                new_src_chunk = (
                    id_map[l_src_chunk]
                    if l_src_chunk is not None and l_src_ref == src_ref_id
                    else l_src_chunk
                )
                new_dst_chunk = (
                    id_map[l_dst_chunk]
                    if l_dst_chunk is not None and l_dst_ref == src_ref_id
                    else l_dst_chunk
                )
                if new_src_ref == new_dst_ref and new_src_chunk == new_dst_chunk:
                    # would-be self-loop after remap (the links_check CHECK
                    # forbids it) — drop rather than raise.
                    continue
                conn.execute(
                    """
                    INSERT INTO links
                        (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id,
                         relation, set_by, meta)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT
                        (src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation)
                        DO NOTHING
                    """,
                    (
                        new_src_ref,
                        new_src_chunk,
                        new_dst_ref,
                        new_dst_chunk,
                        relation,
                        set_by,
                        Jsonb(meta or {}),
                    ),
                )

            # -- 5. copy-of provenance (has-copy mirrors at read time) --
            self._host.add_link(
                src_ref_id=new_ref.id,
                dst_ref_id=src_ref_id,
                relation="copy-of",
                conn=conn,
            )

            # -- 6. bind the new draft to its project (1:1, draft-of) ---
            self._host.add_link(
                src_ref_id=new_ref.id,
                dst_ref_id=project_id,
                relation="draft-of",
                conn=conn,
            )
        return new_ref

    @_write_retried
    def add_chunks(
        self,
        *,
        ref_id: int,
        chunk_kind: str,
        text: str,
        at: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        split: bool = True,
        kind: str = "draft",
        source: dict[str, Any] | None = None,
    ) -> list[DraftChunk]:
        """Add one or more chunks (a multi-paragraph `text` splits at blank
        lines), returned in order. ``meta`` (e.g. a ``term``'s ``{short,
        long}``) is stamped on each. ``kind`` sets the handle namespace
        (``'plan'`` → ``pe<id>``). ``split=False`` inserts ``text``
        verbatim as one chunk — for a derived projection that must not
        fragment (a ``table``'s markdown render). ``source`` is merged into
        every created event's ``source`` — machine writers pass
        ``{"derived": True, ...}`` so their chunks stay out of the draft's
        ``updated_at`` clock (the chunk_events insert trigger skips
        derived events)."""
        blocks = _split_blocks(text) if split else [text]
        with self.tx() as conn:
            parent, lo, hi, anchor_id = self._resolve_at(conn, ref_id, at, kind=kind)
            self._lock_sections(conn, ref_id, parent)
            event_source: dict[str, Any] = {"reason": "add", **(source or {})}
            if anchor_id is not None:
                event_source["anchor"] = anchor_id
            keys = n_keys_between(lo, hi, len(blocks))
            out: list[DraftChunk] = []
            for block, key in zip(blocks, keys, strict=True):
                # Markdown bullets are an *input* syntax, not a storage
                # form: a paragraph block that is wholly a list lands as a
                # ulist/olist container + item children, the shape every
                # export already reads (migration 0037). Bullet text left
                # inside a paragraph renders only in the web reader and
                # collapses to one run-on line in the PDF and docx.
                # An explicit 'ulist'/'olist' ask runs the same parse —
                # a container carries no prose (its 'item' children do),
                # so its text= may be only bullets; anything else minted
                # a malformed zero-item list no export reads (gr684738).
                explicit_list = chunk_kind in ("ulist", "olist")
                tree = (
                    mdlist.parse_list_block(block, allow_single_item=explicit_list)
                    if explicit_list or chunk_kind == "paragraph"
                    else None
                )
                if tree is not None:
                    # The named kind wins over the bullet markers —
                    # chunk_kind='olist' + '- item' mints an olist.
                    if explicit_list:
                        tree.chunk_kind = chunk_kind
                    out.extend(
                        self._insert_list_tree(
                            conn,
                            ref_id=ref_id,
                            node=tree,
                            parent_chunk_id=parent,
                            pos=key,
                            meta=meta,
                            kind=kind,
                            source={**event_source, "from": "markdown-list"},
                        )
                    )
                    continue
                if explicit_list and block.strip():
                    raise BadInput(
                        f"a {chunk_kind!r} list container requires a markdown "
                        "list with at least one item",
                        next='create {"path": "draft/put", "id": "<slug>", "chunk_kind": "ulist", "text": "- first"}'
                        " — one or more "
                        "markdown bullets make a ulist/olist container "
                        "+ item chunks",
                    )
                out.append(
                    self._insert_draft_chunk(
                        conn,
                        ref_id=ref_id,
                        chunk_kind=chunk_kind,
                        text=block,
                        parent_chunk_id=parent,
                        pos=key,
                        source=event_source,
                        meta=meta,
                        kind=kind,
                    )
                )
            if kind == "figure" and chunk_kind == "figure_node":
                for chunk in out:
                    self._sync_figure_elements(conn, ref_id, chunk.chunk_id, chunk.text)
            return out

    def _sync_figure_elements(
        self, conn: psycopg.Connection, ref_id: int, source_id: int, svg: str
    ) -> None:
        from precis.figure.svg import top_level_elements

        elements = top_level_elements(svg)
        rows = conn.execute(
            """SELECT meta->>'element_key', chunk_id, text, pos
                 FROM chunks WHERE parent_chunk_id = %s
                  AND chunk_kind = 'figure_element' AND retired_at IS NULL""",
            (source_id,),
        ).fetchall()
        existing = {row[0]: row[1:] for row in rows}
        event = {"reason": "figure-elements", "derived": True}
        positions = n_keys_between(None, None, len(elements))
        for (key, fragment), pos in zip(elements, positions, strict=True):
            prior = existing.pop(key, None)
            if prior is None:
                self._insert_draft_chunk(
                    conn,
                    ref_id=ref_id,
                    chunk_kind="figure_element",
                    text=fragment,
                    parent_chunk_id=source_id,
                    pos=pos,
                    meta={"no_index": "true", "element_key": key},
                    source=event,
                    kind="figure",
                )
                continue
            chunk_id, text, old_pos = prior
            if text != fragment:
                self.edit_text_in_tx(
                    conn,
                    handle_registry.format_handle("figure", chunk_id, chunk=True),
                    fragment,
                    source=event,
                )
            if old_pos != pos:
                conn.execute(
                    "UPDATE chunks SET pos = %s WHERE chunk_id = %s", (pos, chunk_id)
                )
        for chunk_id, *_ in existing.values():
            conn.execute(
                "UPDATE chunks SET retired_at = now() WHERE chunk_id = %s", (chunk_id,)
            )
            self._log(conn, chunk_id, "retired", event, None)

    def _insert_list_tree(
        self,
        conn: psycopg.Connection,
        *,
        ref_id: int,
        node: mdlist.Node,
        parent_chunk_id: int | None,
        pos: str,
        meta: dict[str, Any] | None,
        kind: str,
        source: dict[str, Any] | None = None,
    ) -> list[DraftChunk]:
        """Insert a parsed list tree depth-first, container before its
        items, and return every chunk created in that order. ``source``
        overrides the created-event payload (default: the ``add`` /
        markdown-list provenance ``put`` stamps)."""
        row = self._insert_draft_chunk(
            conn,
            ref_id=ref_id,
            chunk_kind=node.chunk_kind,
            text=node.text,
            parent_chunk_id=parent_chunk_id,
            pos=pos,
            source=source or {"reason": "add", "from": "markdown-list"},
            meta=meta,
            kind=kind,
        )
        out = [row]
        if node.children:
            keys = n_keys_between(None, None, len(node.children))
            for child, key in zip(node.children, keys, strict=True):
                out.extend(
                    self._insert_list_tree(
                        conn,
                        ref_id=ref_id,
                        node=child,
                        parent_chunk_id=row.chunk_id,
                        pos=key,
                        meta=meta,
                        kind=kind,
                        source=source,
                    )
                )
        return out

    @_write_retried
    def add_figure(
        self,
        *,
        ref_id: int,
        caption: str,
        origin: str,
        image: bytes,
        mime: str,
        at: dict[str, Any] | None = None,
        figure_meta: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        kind: str = "draft",
    ) -> DraftChunk:
        """Add a single ``figure`` chunk: caption is the face (``text`` —
        embedded, searchable), image bytes go to ``chunk_blobs``,
        ``meta.figure`` carries ``origin`` plus provenance (e.g. a
        third-party ``permission`` paper-trail). Unlike :meth:`add_chunks`
        the caption is **not** split at blank lines. Both writes share one
        transaction — a figure never lands without its bytes."""
        sha = hashlib.sha256(image).hexdigest()
        width, height = _image_dims(image)
        fig = {"origin": origin, **(figure_meta or {})}
        with self.tx() as conn:
            parent, lo, hi, anchor_id = self._resolve_at(conn, ref_id, at, kind=kind)
            self._lock_sections(conn, ref_id, parent)
            source: dict[str, Any] = {"reason": "add-figure", "origin": origin}
            if anchor_id is not None:
                source["anchor"] = anchor_id
            chunk = self._insert_draft_chunk(
                conn,
                ref_id=ref_id,
                chunk_kind="figure",
                text=caption,
                parent_chunk_id=parent,
                pos=key_between(lo, hi),
                meta={**(meta or {}), "figure": fig},
                source=source,
            )
            conn.execute(
                """INSERT INTO chunk_blobs
                       (chunk_id, bytes, mime, sha256, size_bytes, width, height)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (chunk.chunk_id, image, mime, sha, len(image), width, height),
            )
        return chunk

    def get_chunk_blob(self, handle: str) -> tuple[bytes, str] | None:
        """Raw ``(bytes, mime)`` for a chunk's blob (a figure image), or
        ``None`` if the chunk has none. The only path that de-TOASTs the
        bytes — used by the web blob route and (later) export. Accepts the
        ``dc<chunk_id>`` handle or a legacy ``¶<base58>``/bare base-58
        anchor (read through the kept ``chunks.handle`` column), with
        :meth:`get_draft_chunk`'s decimal-first precedence: the decimal
        address is claimed when the chunk exists under the decoded kind.
        A matching text chunk claims the address even without a blob.
        A missing or foreign-owned decimal target permits the legacy
        lookup for an opaque mint (gr582947).
        """
        bare = _bare(handle)
        parsed = handle_registry.parse(bare.strip())
        row = None
        with self.pool.connection() as conn:
            if parsed is not None and parsed[1]:
                row = conn.execute(
                    """SELECT b.bytes, b.mime FROM chunks c
                         JOIN refs r ON r.ref_id = c.ref_id
                         LEFT JOIN chunk_blobs b ON b.chunk_id = c.chunk_id
                        WHERE c.chunk_id = %s AND r.kind = %s""",
                    (parsed[2], parsed[0]),
                ).fetchone()
            if row is None and (parsed is None or not parsed[1] or is_handle(bare)):
                row = conn.execute(
                    """SELECT b.bytes, b.mime FROM chunk_blobs b
                         JOIN chunks c ON c.chunk_id = b.chunk_id
                        WHERE c.handle = %s""",
                    (bare,),
                ).fetchone()
        if row is None or row[0] is None:
            return None
        return bytes(row[0]), row[1]

    def figure_png(self, ref_id: int) -> tuple[bytes, str, int, int] | None:
        """Read or materialize the live canvas source's PNG asset.

        Serialize with source edits and other renders. The source revision and
        its cached blob change in the same transaction, so an old render
        cannot be published after a newer edit.
        """
        from precis.figure.raster import render_png

        with self.tx() as conn:
            source = conn.execute(
                """SELECT c.chunk_id, c.text FROM chunks c JOIN refs r USING (ref_id)
                    WHERE c.ref_id = %s AND c.chunk_kind = 'figure_node'
                      AND c.retired_at IS NULL AND r.kind = 'figure'
                      AND r.retired_at IS NULL AND """
                + secret_fence("r", path="draft_reading_order")
                + " ORDER BY c.ord LIMIT 1 FOR UPDATE OF c",
                (ref_id,),
            ).fetchone()
            if source is None:
                return None
            chunk_id, svg = source
            cached = conn.execute(
                """SELECT bytes, sha256, width, height FROM chunk_blobs
                    WHERE chunk_id = %s AND mime = 'image/png'
                      AND width IS NOT NULL AND height IS NOT NULL""",
                (chunk_id,),
            ).fetchone()
            if cached is not None:
                data, sha, width, height = cached
                return bytes(data), str(sha), int(width), int(height)
            png = render_png(svg)
            if png is None:
                return None
            # A legacy canvas gets its child handles on its first successful
            # render, even if nobody has rewritten the SVG since the upgrade.
            self._sync_figure_elements(conn, ref_id, chunk_id, svg)
            # The resvg PNG's IHDR carries its dimensions without Pillow.
            width, height = struct.unpack_from(">II", png, 16)
            self.upsert_chunk_blob(
                chunk_id, png, "image/png", conn=conn, dimensions=(width, height)
            )
            return png, hashlib.sha256(png).hexdigest(), width, height

    def chunk_blob_version(self, chunk_id: int) -> str | None:
        """Cheap existence check *and* cache-busting discriminator for a
        chunk's blob — ``SELECT sha256`` only, never de-TOASTs ``bytes``.
        ``None`` when there's no blob row (falsy, usable as the old boolean
        ``has_chunk_blob`` was); otherwise the sha256, which the
        figure-source resolver appends (truncated) to the reader's
        ``<img>`` URL so a "refresh"-swapped blob busts the browser's
        5-minute ``Cache-Control``. Called per figure at render time, so
        must not pull megabytes."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT sha256 FROM chunk_blobs WHERE chunk_id = %s",
                (chunk_id,),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def upsert_chunk_blob(
        self,
        chunk_id: int,
        image: bytes,
        mime: str,
        *,
        conn: psycopg.Connection | None = None,
        dimensions: tuple[int, int] | None = None,
    ) -> None:
        """Insert or **replace** a chunk's blob (`chunk_blobs` row). Unlike
        :meth:`add_figure` (insert-only, at creation), this is the render
        path: a computed figure's image is *regenerable*, so re-rendering
        overwrites bytes in place keyed on ``chunk_id``. Re-derives
        ``sha256``/``size`` from the bytes and probes dimensions unless the
        caller already obtained them from the image header."""
        sha = hashlib.sha256(image).hexdigest()
        width, height = dimensions if dimensions is not None else _image_dims(image)

        def _do(c: psycopg.Connection) -> None:
            c.execute(
                """INSERT INTO chunk_blobs
                       (chunk_id, bytes, mime, sha256, size_bytes, width, height)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (chunk_id) DO UPDATE SET
                       bytes = EXCLUDED.bytes, mime = EXCLUDED.mime,
                       sha256 = EXCLUDED.sha256, size_bytes = EXCLUDED.size_bytes,
                       width = EXCLUDED.width, height = EXCLUDED.height""",
                (chunk_id, image, mime, sha, len(image), width, height),
            )

        if conn is not None:
            _do(conn)
        else:
            with self.tx() as c:
                _do(c)

    def figure_render_bundle(self, figure_chunk_id: int) -> dict[str, Any] | None:
        """Everything the render pass needs for a computed `figure`: its
        render recipe (`meta.render`) plus, in plotted order, the
        `meta.table` payload + `content_sha` of each `plots` data chunk.
        ``None`` when the chunk carries no `meta.render` recipe (a plain
        uploaded *image*, not a *graph*). ``input_shas`` (render src + each
        data sha) feed the content-addressed invalidation key."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT chunk_kind, meta FROM chunks WHERE chunk_id = %s",
                (figure_chunk_id,),
            ).fetchone()
            if row is None or row[0] != "figure":
                return None
            meta = dict(row[1] or {})
            render = meta.get("render")
            if not isinstance(render, dict) or not render.get("src"):
                return None  # an uploaded image, not a computed graph
            # plotted data chunks, in their reading order
            data_rows = conn.execute(
                """SELECT c.chunk_id, c.meta, c.content_sha
                     FROM links l JOIN chunks c ON c.chunk_id = l.dst_chunk_id
                    WHERE l.src_chunk_id = %s AND l.relation = 'plots'
                      AND c.retired_at IS NULL
                    ORDER BY c.ord""",
                (figure_chunk_id,),
            ).fetchall()
        tables = [dict(r[1] or {}).get("table") for r in data_rows]
        return {
            "render": render,
            "tables": [t for t in tables if t is not None],
            "input_shas": [str(render.get("src"))] + [str(r[2]) for r in data_rows],
        }

    def figure_render_recipe(self, figure_chunk_id: int) -> dict[str, Any] | None:
        """The figure chunk's ``meta.render`` recipe dict (any kind), or None."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta->'render' FROM chunks "
                "WHERE chunk_id = %s AND chunk_kind = 'figure'",
                (figure_chunk_id,),
            ).fetchone()
        recipe = row[0] if row else None
        return dict(recipe) if isinstance(recipe, dict) else None

    def stamp_render_fields(
        self,
        figure_chunk_id: int,
        fields: dict[str, Any],
        *,
        drop: tuple[str, ...] = (),
        conn: psycopg.Connection | None = None,
    ) -> None:
        """Merge ``fields`` into ``meta.render`` (after removing ``drop``
        keys) — view-figure stamps: cached_key / source_version / failed."""
        with nullcontext(conn) if conn is not None else self.tx() as conn:
            conn.execute(
                "UPDATE chunks SET meta = jsonb_set(meta, '{render}', "
                "((meta->'render') - %s::text[]) || %s::jsonb, true) "
                "WHERE chunk_id = %s AND jsonb_typeof(meta->'render') = 'object'",
                (list(drop), Jsonb(fields), figure_chunk_id),
            )

    def stamp_render_key(self, figure_chunk_id: int, cached_key: str) -> None:
        """Record a freshly-rendered figure's invalidation key at
        ``meta.render.cached_key`` — a later mark-stale pass
        compares it to the recomputed `hash(src, plotted data shas)`."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE chunks SET meta = "
                "jsonb_set(meta, '{render,cached_key}', to_jsonb(%s::text), true) "
                "WHERE chunk_id = %s",
                (cached_key, figure_chunk_id),
            )

    def clear_render_pending(self, figure_chunk_id: int) -> None:
        """Drop ``meta.figure.render_pending`` once the real image has landed
        (see :func:`precis.render.figure.ensure_rendered`). Metadata only —
        the chunk text and its embeddings are untouched."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE chunks SET meta = jsonb_set(meta, '{figure}', "
                "(meta->'figure') - 'render_pending') "
                "WHERE chunk_id = %s AND meta->'figure' ? 'render_pending'",
                (figure_chunk_id,),
            )

    def stamp_figure_data_package(
        self,
        chunk_id: int,
        snapshot: dict[str, Any],
        *,
        conn: psycopg.Connection | None = None,
    ) -> None:
        """Swap a figure chunk's ``meta.figure.data_package`` snapshot in
        place — the "refresh" path re-renders off the source ref
        (:func:`precis.quest.figures.quest_pareto_figure`/
        ``pathway_profile_figure``) and stamps fresh numbers here so the
        export data-package appendix keeps matching the plotted pixels.
        Caption/origin/permission untouched. Optional ``conn`` (like
        :meth:`upsert_chunk_blob`) lets the route swap blob + snapshot in
        one transaction. Logs an ``edited`` chunk_event, marked
        ``derived`` so it does not refresh the draft's ``updated_at``
        clock — re-rendering a stale figure is not an authored edit."""

        def _do(c: psycopg.Connection) -> None:
            row = c.execute(
                "SELECT retired_at FROM chunks WHERE chunk_id = %s", (chunk_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no chunk {chunk_id}")
            if row[0] is not None:
                raise Gone(
                    f"chunk {chunk_id} is retired — refresh the current live "
                    "chunk instead"
                )
            c.execute(
                "UPDATE chunks SET meta = jsonb_set(COALESCE(meta, '{}'::jsonb), "
                "'{figure,data_package}', %s::jsonb, true) WHERE chunk_id = %s",
                (Jsonb(snapshot), chunk_id),
            )
            c.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (
                    chunk_id,
                    _event_source(
                        {"reason": "figure-data-package-refresh", "derived": True}
                    ),
                ),
            )

        if conn is not None:
            _do(conn)
        else:
            with self.tx() as c:
                _do(c)

    def set_render_recipe(
        self,
        chunk_id: int,
        recipe: dict[str, Any],
        *,
        conn: psycopg.Connection | None = None,
    ) -> None:
        """Stamp a figure chunk's `meta.render` recipe (the graph code). Set
        at creation, rewritten on edit; a rewrite clears any prior
        `cached_key` so the figure is stale until re-rendered. Logs an
        `edited` chunk_event (`reason: render-recipe`)."""

        def _do(c: psycopg.Connection) -> None:
            c.execute(
                "UPDATE chunks SET meta = jsonb_set(meta, '{render}', %s::jsonb, true) "
                "WHERE chunk_id = %s",
                (Jsonb(recipe), chunk_id),
            )
            c.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (chunk_id, _event_source({"reason": "render-recipe"})),
            )

        if conn is not None:
            _do(conn)
        else:
            with self.tx() as c:
                _do(c)

    def unlink_figure_plots(
        self,
        figure_chunk_id: int,
        *,
        conn: psycopg.Connection | None = None,
    ) -> int:
        """Delete every ``plots`` edge out of a figure chunk — a graph →
        view recipe switch leaves them stale, and ``plots=`` on the edit
        path re-targets the set wholesale (:meth:`link_figure_plots`'s
        ``replace``). Returns the count removed."""

        def _do(c: psycopg.Connection) -> int:
            cur = c.execute(
                "DELETE FROM links WHERE src_chunk_id = %s AND relation = 'plots'",
                (figure_chunk_id,),
            )
            return cur.rowcount or 0

        if conn is not None:
            return _do(conn)
        with self.tx() as c:
            return _do(c)

    def link_figure_plots(
        self,
        figure_chunk_id: int,
        data_chunk_ids: list[int],
        *,
        replace: bool = False,
        conn: psycopg.Connection | None = None,
    ) -> int:
        """Create the figure→data `plots` edges for a computed figure, by
        chunk_id. Resolves each chunk's `(ref_id, ord)` and routes through
        :meth:`add_link` (dedup + validation). Returns the count. All
        chunks must already exist. ``replace`` drops the figure's
        existing ``plots`` edges first (the edit path re-targets the data
        set wholesale — a kept stale edge would keep plotting the old
        chunk too). Optional ``conn`` (like :meth:`unlink_figure_plots`)
        lets the recipe edit commit the edge swap in the same transaction
        as the ``meta.render`` rewrite."""

        def _do(c: psycopg.Connection) -> int:
            if replace:
                self.unlink_figure_plots(figure_chunk_id, conn=c)
            rows = c.execute(
                "SELECT chunk_id, ref_id, ord FROM chunks WHERE chunk_id = ANY(%s)",
                ([figure_chunk_id, *data_chunk_ids],),
            ).fetchall()
            info = {int(r[0]): (int(r[1]), int(r[2])) for r in rows}
            fig_ref, fig_ord = info[figure_chunk_id]
            n = 0
            for dcid in data_chunk_ids:
                d_ref, d_ord = info[dcid]
                self._host.add_link(
                    src_ref_id=fig_ref,
                    src_pos=fig_ord,
                    dst_ref_id=d_ref,
                    dst_pos=d_ord,
                    relation="plots",
                    conn=c,
                )
                n += 1
            return n

        if conn is not None:
            return _do(conn)
        with self.tx() as c:
            return _do(c)

    def link_figure_canvas(self, figure_chunk_id: int, canvas_ref_id: int) -> None:
        """Wire a draft figure chunk → a ``kind='figure'`` canvas via a
        ``has-figure`` link (the ``canvas`` medium). Chunk→ref edge:
        the source is the figure *chunk*, the target the whole figure *ref*.
        The outgoing ``figure-in`` edge exposes the same anchor from the
        canvas. Both writes are idempotent and share one transaction."""
        with self.tx() as conn:
            row = conn.execute(
                """SELECT c.ref_id, c.ord FROM chunks c JOIN refs r USING (ref_id)
                    WHERE c.chunk_id = %s AND c.chunk_kind = 'figure'
                      AND c.retired_at IS NULL AND r.kind = 'draft'
                      AND r.retired_at IS NULL
                    FOR UPDATE OF c""",
                (figure_chunk_id,),
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"no live draft figure chunk {figure_chunk_id}",
                    next='get {"path": "draft/get", "id": "<draft>"} for a figure anchor',
                )
            fig_ref, fig_ord = int(row[0]), int(row[1])
            existing = conn.execute(
                """SELECT l.dst_ref_id FROM links l JOIN refs r ON r.ref_id = l.dst_ref_id
                    WHERE l.src_chunk_id = %s AND l.relation = 'has-figure'
                      AND r.kind = 'figure' AND r.retired_at IS NULL""",
                (figure_chunk_id,),
            ).fetchall()
            if any(r[0] != canvas_ref_id for r in existing):
                raise BadInput(
                    "this draft figure already has a canvas",
                    next="open the linked canvas and edit its source",
                )
            self._host.add_link(
                src_ref_id=fig_ref,
                src_pos=fig_ord,
                dst_ref_id=canvas_ref_id,
                relation="has-figure",
                conn=conn,
            )
            self._host.add_link(
                src_ref_id=canvas_ref_id,
                dst_ref_id=fig_ref,
                dst_pos=fig_ord,
                relation="figure-in",
                conn=conn,
            )

    def figure_canvas_ref(self, figure_chunk_id: int) -> int | None:
        """The live ``kind='figure'`` canvas ref linked from this figure chunk
        via ``has-figure``, or ``None``. Joins ``refs`` so a
        soft-deleted canvas reads as absent (the figure falls back to blob /
        placeholder)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                """SELECT l.dst_ref_id
                     FROM links l
                     JOIN refs r ON r.ref_id = l.dst_ref_id
                    WHERE l.src_chunk_id = %s
                      AND l.relation = 'has-figure'
                      AND r.kind = 'figure'
                      AND r.retired_at IS NULL
                    LIMIT 1""",
                (figure_chunk_id,),
            ).fetchone()
        return int(row[0]) if row is not None else None

    def figure_owning_draft(self, canvas_ref_id: int) -> tuple[int, int] | None:
        """Inverse of :meth:`figure_canvas_ref` for a live draft anchor."""
        return self.diagram_owning_draft(canvas_ref_id, kind="figure")

    def attach_mermaid(self, chunk_id: int, diagram_ref_id: int) -> None:
        """Move the Mermaid draft anchor atomically, serializing reattachments."""
        with self.tx() as conn:
            diagram = conn.execute(
                "SELECT 1 FROM refs WHERE ref_id = %s AND kind = 'mermaid' "
                "AND retired_at IS NULL FOR NO KEY UPDATE",
                (diagram_ref_id,),
            ).fetchone()
            if diagram is None:
                raise NotFound(
                    "no live Mermaid diagram",
                    next="choose a live diagram and retry",
                )
            anchor = conn.execute(
                """SELECT c.ref_id, c.ord
                     FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
                    WHERE c.chunk_id = %s AND r.kind = 'draft'
                      AND r.retired_at IS NULL AND c.retired_at IS NULL
                      AND """
                + secret_fence("r", path="attach_mermaid")
                + " FOR SHARE OF c, r",
                (chunk_id,),
            ).fetchone()
            if anchor is None:
                raise BadInput(
                    "mermaid-of requires a live draft chunk",
                    next="choose a live dc handle from the draft outline and retry",
                )
            self._host.add_link(
                src_ref_id=int(anchor[0]),
                src_pos=int(anchor[1]),
                dst_ref_id=diagram_ref_id,
                relation="has-mermaid",
                conn=conn,
            )
            conn.execute(
                """DELETE FROM links l USING refs r
                    WHERE l.dst_ref_id = %s AND l.dst_chunk_id IS NULL
                      AND l.relation = 'has-mermaid' AND l.src_chunk_id <> %s
                      AND r.ref_id = l.src_ref_id AND r.kind = 'draft'""",
                (diagram_ref_id, chunk_id),
            )

    def diagram_owning_draft(
        self, diagram_ref_id: int, *, kind: str
    ) -> tuple[int, int] | None:
        """Reverse a draft anchor, ignoring ambiguous legacy Mermaid ownership."""
        if kind not in ("figure", "mermaid"):
            return None
        with self.pool.connection() as conn:
            rows = conn.execute(
                """SELECT c.ref_id, c.chunk_id
                     FROM links l
                     JOIN chunks c ON c.chunk_id = l.src_chunk_id
                     JOIN refs r ON r.ref_id = c.ref_id
                    WHERE l.dst_ref_id = %s
                      AND l.dst_chunk_id IS NULL
                      AND l.relation = %s
                      AND r.kind = 'draft'
                      AND r.retired_at IS NULL
                      AND c.retired_at IS NULL
                      AND """
                + secret_fence("r", path="diagram_owning_draft")
                + " ORDER BY c.ref_id, c.ord, c.chunk_id LIMIT %s",
                (diagram_ref_id, f"has-{kind}", 2 if kind == "mermaid" else 1),
            ).fetchall()
        return (int(rows[0][0]), int(rows[0][1])) if len(rows) == 1 else None

    def set_figure_provenance(
        self,
        handle: str,
        *,
        permission: dict[str, Any] | None = None,
        origin: str | None = None,
        source: dict[str, Any] | None = None,
    ) -> DraftChunk | None:
        """Update a figure chunk's provenance meta in place:
        replace ``meta.figure.permission`` and/or ``meta.figure.origin``,
        leaving the caption and image bytes untouched (no re-embed). Logs
        an ``edited`` event so the change shows in the chunk's history."""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT chunk_id, chunk_kind, meta, retired_at "
                "FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            chunk_id, chunk_kind, meta, retired = row
            if chunk_kind != "figure":
                raise BadInput(f"{handle.strip()} is a {chunk_kind}, not a figure")
            if retired is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            meta = dict(meta or {})
            fig = dict(meta.get("figure") or {})
            if origin is not None:
                fig["origin"] = origin
            if permission is not None:
                fig["permission"] = permission
            meta["figure"] = fig
            conn.execute(
                "UPDATE chunks SET meta = %s WHERE chunk_id = %s",
                (Jsonb(meta), chunk_id),
            )
            conn.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (
                    chunk_id,
                    _event_source({**(source or {}), "reason": "figure-provenance"}),
                ),
            )
        return self.get_draft_chunk(handle)

    @_write_retried
    def set_chunk_style(self, handle: str, style: str | None) -> DraftChunk | None:
        """Set (or clear) a heading chunk's section style. Writes
        ``meta.style`` (a skill slug) in place — metadata-only, no
        re-embed. ``style`` falsy clears it. Logs an ``edited`` event. A
        *section* concern, rejected on a non-heading chunk."""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT chunk_id, chunk_kind, meta, retired_at "
                "FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            chunk_id, chunk_kind, meta, retired = row
            if chunk_kind != "heading":
                raise BadInput(
                    f"style applies to a heading section; {handle.strip()} "
                    f"is a {chunk_kind}"
                )
            if retired is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            meta = dict(meta or {})
            if style:
                meta["style"] = style
            else:
                meta.pop("style", None)
            conn.execute(
                "UPDATE chunks SET meta = %s WHERE chunk_id = %s",
                (Jsonb(meta), chunk_id),
            )
            conn.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (chunk_id, _event_source({"reason": "set-style", "style": style})),
            )
        return self.get_draft_chunk(handle)

    @_write_retried
    def patch_chunk_meta(
        self,
        handle: str,
        patch: dict[str, Any] | None = None,
        *,
        transform: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> bool:
        """Shallow-merge ``patch`` into a chunk's ``meta`` in place — a key
        mapped to ``None`` is **removed**, any other value set.
        Metadata-only, no re-embed. Logs an ``edited`` event. Used by the
        plan handler's ``status``/``belief`` markers. No-op on empty patch.

        ``transform`` (exclusive with ``patch``) computes the patch INSIDE
        the transaction: called with the current ``meta`` dict and returns
        the patch dict to merge, or ``None`` to skip the write entirely
        (no UPDATE, no event). Use it when the patch is derived from meta —
        a caller computing a patch from an earlier read would otherwise
        silently clobber a concurrent edit landed in between. Returns
        ``True`` when a write landed."""
        if transform is None and not patch:
            return False
        with self.tx() as conn:
            return self._patch_chunk_meta_tx(conn, handle, patch, transform)

    def _patch_chunk_meta_tx(
        self,
        conn: psycopg.Connection,
        handle: str,
        patch: dict[str, Any] | None,
        transform: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
    ) -> bool:
        """``patch_chunk_meta``'s transaction body on a caller-owned
        connection — the figure recipe edit
        (:meth:`precis.handlers.draft.DraftHandler._edit_figure_recipe`)
        folds the meta merge and its ``plots`` edge rewrite into one
        commit (td593639), so a mid-write failure can't leave the recipe
        stamped under stale edges. The caller's ``tx()`` owns
        commit/rollback — no ``_write_retried`` here; retry belongs to
        the outer op."""
        row = conn.execute(
            "SELECT chunk_id, meta, retired_at FROM chunks "
            "WHERE chunk_id = %s "
            "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s) FOR UPDATE",
            _pk_kind(handle),
        ).fetchone()
        if row is None:
            raise NotFound(f"no draft chunk {handle.strip()}")
        chunk_id, meta, retired = row
        if retired is not None:
            raise Gone(
                f"{handle.strip()} is retired — it was removed or replaced; "
                "edit the current live chunk instead"
            )
        new_meta = dict(meta or {})
        if transform is not None:
            patch = transform(new_meta)
            if not patch:
                return False
        assert patch is not None
        for k, v in patch.items():
            if v is None:
                new_meta.pop(k, None)
            else:
                new_meta[k] = v
        conn.execute(
            "UPDATE chunks SET meta = %s WHERE chunk_id = %s",
            (Jsonb(new_meta), chunk_id),
        )
        conn.execute(
            "INSERT INTO chunk_events (chunk_id, event_kind, source) "
            "VALUES (%s, 'edited', %s)",
            (chunk_id, _event_source({"reason": "patch-meta", "keys": list(patch)})),
        )
        return True

    #: The manufacturing-part attribute bag + hover surfaces that
    #: :meth:`set_term_attrs` may patch in place. ``registry``
    #: and ``callout`` are structural (set at add-time / re-home) and are not
    #: patched here.
    _TERM_ATTR_KEYS = (
        "short",
        "surface_forms",
        "manufacturer",
        "mpn",
        "url",
        "ordering",
    )

    @_write_retried
    def set_term_attrs(self, handle: str, attrs: dict[str, Any]) -> DraftChunk | None:
        """Patch a ``term`` leaf's attribute bag/hover surfaces in place —
        ``manufacturer``/``mpn``/``url``/``ordering``/``short``/
        ``surface_forms``. Metadata-only, no re-embed. A key set to
        ``None`` clears it; unknown keys ignored. Rejected on a
        non-``term`` chunk."""
        patch = {k: v for k, v in (attrs or {}).items() if k in self._TERM_ATTR_KEYS}
        with self.tx() as conn:
            row = conn.execute(
                "SELECT chunk_id, chunk_kind, meta, retired_at "
                "FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            chunk_id, chunk_kind, meta, retired = row
            if chunk_kind != "term":
                raise BadInput(
                    f"term attributes apply to a term leaf; {handle.strip()} "
                    f"is a {chunk_kind}"
                )
            if retired is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            meta = dict(meta or {})
            for key, val in patch.items():
                if val is None:
                    meta.pop(key, None)
                else:
                    meta[key] = val
            conn.execute(
                "UPDATE chunks SET meta = %s WHERE chunk_id = %s",
                (Jsonb(meta), chunk_id),
            )
            conn.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (chunk_id, _event_source({"reason": "set-term-attrs"})),
            )
        return self.get_draft_chunk(handle)

    def patch_ref_meta(
        self,
        ref_id: int,
        patch: dict[str, Any],
        *,
        source: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Merge ``patch`` into a draft REF's ``meta`` JSONB — the
        ref-level twin of :meth:`set_term_attrs` (which patches a
        *chunk*'s attribute bag). Top-level key merge: each key in
        ``patch`` is set — or, when its value is ``None``, POPPED, same
        clear-a-key convention as :meth:`set_term_attrs` — in the
        existing ``meta`` dict; every other key (``authoring_enabled``,
        registry bookkeeping, …) is left untouched. gr345334: this is
        what gives ``meta={'pronunciation': {...}}`` (creation-only
        until now, ``create_draft``'s ``meta=``) an in-place edit;
        gr662152 allowlisted ``meta={'draft_refresh': …}`` too — the
        handler validates + merges that subdict before it reaches here.

        Logs a ``meta_patched`` ``ref_events`` row (old→new per touched
        key), mirroring :meth:`set_draft_title`'s ``title_changed`` row —
        metadata-only, no re-embed, no ``chunk_events`` involved (there's
        no chunk). Raises ``NotFound`` on a missing/retired ref. Returns
        the merged ``meta`` dict."""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft ref {ref_id}")
            meta = dict(row[0] or {})
            old_vals = {k: meta.get(k) for k in patch}
            for key, val in patch.items():
                if val is None:
                    meta.pop(key, None)
                else:
                    meta[key] = val
            conn.execute(
                "UPDATE refs SET meta = %s, updated_at = now() WHERE ref_id = %s",
                (Jsonb(meta), ref_id),
            )
            conn.execute(
                """INSERT INTO ref_events (ref_id, source, event, payload)
                   VALUES (%s, %s, 'meta_patched', %s::jsonb)""",
                (
                    ref_id,
                    (source or {}).get("actor") or "draft-edit",
                    Jsonb({"old": old_vals, "new": dict(patch)}),
                ),
            )
        return meta

    @_write_retried
    def set_list_kind(
        self,
        handle: str,
        kind: str,
        *,
        source: dict[str, Any] | None = None,
    ) -> DraftChunk | None:
        """Switch a ``ulist``/``olist`` container's kind, or dissolve it to
        normal text (migration 0037). ``kind`` in ``{'ulist','olist'}``
        flips it in place — metadata-only, no re-embed (the container
        carries no prose; its ``item`` children do). ``kind='normal'``
        **dissolves** the list: each direct ``item`` becomes a
        ``paragraph`` (text unchanged, embedding/summary stay valid) and
        splices into the container's slot (subtree follows), then the
        container retires. Rejects a non-list handle. Returns the
        container for an in-place flip, ``None`` after a dissolve."""
        if kind not in ("ulist", "olist", "normal"):
            raise BadInput(
                f"list kind must be 'ulist', 'olist' or 'normal'; got {kind!r}"
            )
        with self.tx() as conn:
            row = conn.execute(
                "SELECT chunk_id, ref_id, chunk_kind, parent_chunk_id, retired_at "
                "FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            chunk_id, ref_id, chunk_kind, parent, retired = row
            if retired is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            if chunk_kind not in ("ulist", "olist"):
                raise BadInput(
                    f"list kind applies to a list container; {handle.strip()} "
                    f"is a {chunk_kind}"
                )
            if kind in ("ulist", "olist"):
                if kind != chunk_kind:
                    conn.execute(
                        "UPDATE chunks SET chunk_kind = %s WHERE chunk_id = %s",
                        (kind, chunk_id),
                    )
                    self._log(
                        conn,
                        chunk_id,
                        "edited",
                        source,
                        {"reason": "list-kind", "from": chunk_kind, "to": kind},
                    )
                return self.get_draft_chunk(handle)
            # kind == 'normal' → dissolve the list. Structural (reparents
            # the container's children + retires it), so it takes the same
            # section locks as retire_chunk(mode='promote').
            self._lock_sections(conn, ref_id, parent, chunk_id)
            kids = self._children(conn, ref_id, chunk_id)
            item_ids = [k.chunk_id for k in kids if k.chunk_kind == "item"]
            if item_ids:
                conn.execute(
                    "UPDATE chunks SET chunk_kind = 'paragraph' "
                    "WHERE chunk_id = ANY(%s)",
                    (item_ids,),
                )
            # Splice every child into the container's slot, then retire it —
            # the same shape as ``retire_chunk(mode='promote')``.
            sibs = self._children(conn, ref_id, parent)
            idx = next((i for i, s in enumerate(sibs) if s.chunk_id == chunk_id), None)
            if idx is None:  # invariant: a live container is among its siblings
                raise BadInput(f"{handle.strip()} is not a live positioned chunk")
            lo = sibs[idx - 1].pos if idx > 0 else None
            hi = sibs[idx + 1].pos if idx + 1 < len(sibs) else None
            keys = n_keys_between(lo, hi, len(kids))
            for kid, key in zip(kids, keys, strict=True):
                conn.execute(
                    "UPDATE chunks SET parent_chunk_id = %s, pos = %s "
                    "WHERE chunk_id = %s",
                    (parent, key, kid.chunk_id),
                )
                self._log(
                    conn,
                    kid.chunk_id,
                    "reparented",
                    source,
                    {"dissolved_from": chunk_id},
                )
            conn.execute(
                "UPDATE chunks SET retired_at = now() WHERE chunk_id = %s",
                (chunk_id,),
            )
            self._log(conn, chunk_id, "retired", source, {"mode": "dissolve"})
        return None

    def set_word_target(
        self,
        handle: str,
        target: tuple[int, int] | None,
        *,
        key: str = "word_target",
    ) -> DraftChunk | None:
        """Set (or clear) a heading section's word target (proposal
        writing); ``key="char_target"`` sets the character target instead
        (same shape, same storage). Writes ``meta.word_target = {"min": lo, "max": hi}`` in
        place — metadata-only, no re-embed. ``target`` falsy clears it.
        Logs an ``edited`` event. A *section* concern, rejected on a
        non-heading chunk. Read back by
        :func:`precis.utils.wordcount.aggregate_word_counts` for the
        over/under verdict."""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT chunk_id, chunk_kind, meta, retired_at "
                "FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            chunk_id, chunk_kind, meta, retired = row
            if chunk_kind != "heading":
                raise BadInput(
                    f"{key} applies to a heading section; {handle.strip()} "
                    f"is a {chunk_kind}"
                )
            if retired is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            meta = dict(meta or {})
            if target:
                lo, hi = target
                meta[key] = {"min": int(lo), "max": int(hi)}
            else:
                meta.pop(key, None)
            conn.execute(
                "UPDATE chunks SET meta = %s WHERE chunk_id = %s",
                (Jsonb(meta), chunk_id),
            )
            conn.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (
                    chunk_id,
                    _event_source(
                        {"reason": f"set-{key.replace('_', '-')}", "target": target}
                    ),
                ),
            )
        return self.get_draft_chunk(handle)

    def set_section_covers(
        self, handle: str, covers: list[str] | None
    ) -> DraftChunk | None:
        """Set/clear a heading's classifier-category coverage
        (``meta.covers``, gr690331) — the cite-gap audit's per-section
        declaration: ``view='cite-gap'`` suggests the section whose covers
        match a pending paper's topics strongest. ``covers`` falsy clears
        the key (the section falls back to derives-from-its-cites).
        Heading-only, metadata-only, no re-embed. ``handle`` is the
        universal chunk address (``dc<id>``/``pe<id>``), resolved by
        ``chunk_id`` like every mutator here — a retired opaque
        ``¶<base58>`` anchor is refused the same way."""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT chunk_id, chunk_kind, meta, retired_at "
                "FROM chunks WHERE chunk_id = %s "
                "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)",
                _pk_kind(handle),
            ).fetchone()
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            chunk_id, chunk_kind, meta, retired = row
            if chunk_kind != "heading":
                raise BadInput(
                    f"covers applies to a heading section; {handle.strip()} "
                    f"is a {chunk_kind}"
                )
            if retired is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            meta = dict(meta or {})
            if covers:
                meta["covers"] = list(covers)
            else:
                meta.pop("covers", None)
            conn.execute(
                "UPDATE chunks SET meta = %s WHERE chunk_id = %s",
                (Jsonb(meta), chunk_id),
            )
            conn.execute(
                "INSERT INTO chunk_events (chunk_id, event_kind, source) "
                "VALUES (%s, 'edited', %s)",
                (
                    chunk_id,
                    _event_source({"reason": "set-covers", "covers": covers}),
                ),
            )
        return self.get_draft_chunk(handle)

    def section_style_for(self, handle: str) -> str | None:
        """The nearest enclosing heading's section style (``meta.style``),
        or ``None``. Walks ``parent_chunk_id`` upward (the chunk itself
        counts if a styled heading) — a style governs its heading's whole
        subtree, so the editor injects the *nearest* enclosing one. Accepts a ``dc<id>``/``pe<id>`` chunk address."""
        start = self.get_draft_chunk(handle)
        if start is None:
            return None
        with self.pool.connection() as conn:
            row: tuple[Any, ...] | None = conn.execute(
                "SELECT parent_chunk_id, chunk_kind, meta->>'style' "
                "FROM chunks WHERE chunk_id = %s AND retired_at IS NULL",
                (start.chunk_id,),
            ).fetchone()
            while row is not None:
                parent_id, kind, style = row
                if kind == "heading" and style:
                    return str(style)
                if parent_id is None:
                    return None
                row = conn.execute(
                    "SELECT parent_chunk_id, chunk_kind, meta->>'style' "
                    "FROM chunks WHERE chunk_id = %s AND retired_at IS NULL",
                    (parent_id,),
                ).fetchone()
        return None

    @_write_retried
    def scaffold_sections(
        self,
        ref_id: int,
        sections: Sequence[
            tuple[str, str | None] | tuple[str, str | None, dict[str, Any]]
        ],
    ) -> list[str]:
        """Lay down a genre's standard sections: append one ``heading`` per
        ``(title, style[, extra_meta])`` at the top level, after any
        existing top-level chunks (e.g. the auto-minted title), with
        ``meta.style`` set — plus any ``extra_meta`` keys merged in (the
        poster scaffold's ``poster_column`` hint). Returns the new ``dc``
        handles. Used by the new-draft flow to scaffold from the picked
        ``doc_type``."""
        if not sections:
            return []
        with self.tx() as conn:
            self._lock_sections(conn, ref_id, None)
            row = conn.execute(
                "SELECT pos FROM chunks WHERE ref_id = %s "
                "AND parent_chunk_id IS NULL AND pos IS NOT NULL "
                "AND retired_at IS NULL ORDER BY pos DESC LIMIT 1",
                (ref_id,),
            ).fetchone()
            last = row[0] if row else None
            keys = n_keys_between(last, None, len(sections))
            out: list[str] = []
            for entry, pos in zip(sections, keys):
                title, style = entry[0], entry[1]
                meta: dict[str, Any] = {"style": style} if style else {}
                if len(entry) > 2:
                    meta.update(entry[2])
                c = self._insert_draft_chunk(
                    conn,
                    ref_id=ref_id,
                    chunk_kind="heading",
                    text=title,
                    parent_chunk_id=None,
                    pos=pos,
                    meta=meta or None,
                    source={"reason": "scaffold"},
                )
                out.append(c.dc)
        return out

    # -- mutations -----------------------------------------------------------

    def _row(
        self,
        conn: psycopg.Connection,
        handle: str,
        *,
        for_update: bool = False,
    ) -> tuple[Any, ...] | None:
        return conn.execute(
            """SELECT chunk_id, ref_id, chunk_kind, parent_chunk_id, pos,
                      text, retired_at
                 FROM chunks
                WHERE chunk_id = %s
                  AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s)"""
            + (" FOR UPDATE" if for_update else ""),
            _pk_kind(handle),
        ).fetchone()

    def _live_count(self, conn: psycopg.Connection, ref_id: int) -> int:
        row = conn.execute(
            "SELECT count(*) FROM chunks WHERE ref_id = %s "
            "AND pos IS NOT NULL AND retired_at IS NULL",
            (ref_id,),
        ).fetchone()
        assert row is not None  # count(*) always returns one row
        return int(row[0])

    def _descendant_ids(self, conn: psycopg.Connection, chunk_id: int) -> list[int]:
        rows = conn.execute(
            """WITH RECURSIVE sub AS (
                   SELECT chunk_id FROM chunks
                    WHERE parent_chunk_id = %s AND retired_at IS NULL
                   UNION ALL
                   SELECT c.chunk_id FROM chunks c
                     JOIN sub s ON c.parent_chunk_id = s.chunk_id
                    WHERE c.retired_at IS NULL
               ) SELECT chunk_id FROM sub""",
            (chunk_id,),
        ).fetchall()
        return [int(r[0]) for r in rows]

    def _log(
        self,
        conn: psycopg.Connection,
        chunk_id: int,
        kind: str,
        source: dict[str, Any] | None,
        extra: dict[str, Any] | None,
    ) -> None:
        conn.execute(
            "INSERT INTO chunk_events (chunk_id, event_kind, source) "
            "VALUES (%s, %s, %s)",
            (chunk_id, kind, _event_source({**(source or {}), **(extra or {})})),
        )

    @_write_retried
    def edit_text(
        self,
        handle: str,
        text: str,
        *,
        base_sha: str | None = None,
        source: dict[str, Any] | None = None,
        meta_patch: dict[str, Any] | None = None,
        kind: str = "draft",
        expect_table: Any = _TABLE_UNSET,
    ) -> DraftChunk | None:
        """In-place text edit: bump `content_sha`, log an `edited` event
        with `prev_text`. The handle (and references to it) survive;
        derived data re-derives on the sha mismatch.

        ``handle`` is the chunk's universal address (``dc42``/``pe42``),
        looked up via ``chunk_id``.

        Optimistic concurrency: pass ``base_sha`` (the ``content_sha`` the
        caller saw on read) to fail the edit if the chunk changed
        underneath it, so two agents editing the same chunk don't silently
        clobber each other. Omit for a force-overwrite.

        ``expect_table`` is the compare-and-swap counterpart for
        ``meta.table``: the row is locked ``FOR UPDATE`` inside this
        transaction and the write refuses when the stored ``meta->'table'``
        no longer equals it — closing the read→check→write window a caller
        that computed its patch (and its ``base=`` journal check) on an
        earlier ``draft_chunk_meta`` snapshot would otherwise lose a
        concurrent write through. Pass ``None`` to mean "expect no stored
        table"; omit for no CAS.

        ``meta_patch`` shallow-merges into ``chunks.meta`` (NULL-safe) in
        the same statement — updates a ``table``'s canonical ``meta.table``
        alongside its re-derived markdown ``text`` atomically.
        """
        with self.tx() as conn:
            if expect_table is not _TABLE_UNSET:
                row = conn.execute(
                    "SELECT meta, retired_at FROM chunks WHERE chunk_id = %s "
                    "AND ref_id IN (SELECT ref_id FROM refs WHERE kind = %s) "
                    "FOR UPDATE",
                    _pk_kind(handle),
                ).fetchone()
                if row is None:
                    raise NotFound(f"no draft chunk {handle.strip()}")
                if row[1] is not None:
                    raise Gone(
                        f"{handle.strip()} is retired — it was removed or "
                        "replaced; edit the current live chunk instead"
                    )
                if (row[0] or {}).get("table") != expect_table:
                    raise BadInput(
                        f"{handle.strip()}'s table changed since this edit "
                        "read it — the write was refused rather than "
                        "clobber the newer one",
                        next=(
                            f"{render_verb('get', 'draft', id=str(handle.strip()), view='toon')}"
                            " for the current table + hash, "
                            "then redo the edit"
                        ),
                    )
            self.edit_text_in_tx(
                conn,
                handle,
                text,
                base_sha=base_sha,
                source=source,
                meta_patch=meta_patch,
            )
        return self.get_draft_chunk(handle, kind=kind)

    def edit_text_in_tx(
        self,
        conn: psycopg.Connection,
        handle: str,
        text: str,
        *,
        base_sha: str | None = None,
        source: dict[str, Any] | None = None,
        meta_patch: dict[str, Any] | None = None,
    ) -> None:
        """The write half of :meth:`edit_text` on a caller-owned open
        transaction ``conn`` (same checks, UPDATE and ``edited`` event) —
        for callers that must edit draft prose atomically with other
        writes, e.g. a hub merge re-pointing ``[fi<id>]`` cites.

        The row is locked ``FOR UPDATE`` on read: the existence/retired/
        ``base_sha`` checks and the logged ``prev_text`` then hold
        through the write — an unlocked check could let a concurrent
        edit commit between it and the UPDATE and be overwritten."""
        sha = content_sha(text)
        row = self._row(conn, handle, for_update=True)
        if row is None:
            raise NotFound(f"no draft chunk {handle.strip()}")
        if row[6] is not None:
            raise Gone(
                f"{handle.strip()} is retired — it was removed or replaced; "
                "edit the current live chunk instead"
            )
        if base_sha is not None:
            current = content_sha(row[5])
            # Prefix match: the read path now shows a 12-char sha
            # prefix, but a full 64-char digest (older callers) is
            # still a valid prefix. Normalise case; reject a token too
            # short to be a meaningful guard.
            nb = base_sha.strip().lower()
            if len(nb) < 8:
                raise BadInput(
                    f"base_sha {base_sha!r} too short — need ≥8 hex chars "
                    "(the sha prefix shown on read)",
                    next=f"{render_verb('get', 'draft', id=str(handle.strip()))} for the sha",
                )
            if not current.startswith(nb):
                raise BadInput(
                    f"{handle.strip()} changed since you read it "
                    f"(you read {nb[:8]}…, now {current[:8]}…) — "
                    "re-read and retry so you don't clobber the newer edit",
                    next=(
                        f"{render_verb('get', 'draft', id=str(handle.strip()))} for the "
                        "current text + sha, then edit with the new base_sha="
                    ),
                )
        if meta_patch:
            conn.execute(
                "UPDATE chunks SET text = %s, content_sha = %s, "
                "meta = meta || %s::jsonb WHERE chunk_id = %s",
                (text, sha, Jsonb(meta_patch), row[0]),
            )
        else:
            conn.execute(
                "UPDATE chunks SET text = %s, content_sha = %s WHERE chunk_id = %s",
                (text, sha, row[0]),
            )
        conn.execute(
            """INSERT INTO chunk_events
                   (chunk_id, event_kind, content_sha, prev_text, source)
               VALUES (%s, 'edited', %s, %s, %s)""",
            (row[0], sha, row[5], _event_source(source)),
        )

        if row[2] == "figure_node":
            self._sync_figure_elements(conn, row[1], row[0], text)
            if row[5] != text:
                conn.execute("DELETE FROM chunk_blobs WHERE chunk_id = %s", (row[0],))

    @_write_retried
    def replace_block_content(
        self,
        handle: str,
        text: str,
        *,
        base_sha: str | None = None,
        source: dict[str, Any] | None = None,
        kind: str = "draft",
        dry_run: bool = False,
    ) -> tuple[DraftChunk, int, list[DraftChunk], str]:
        """Replace a block's own content, keeping its child subsections
        (``edit(kind='draft', mode='replace-content')`` — gr514338).

        The span is :meth:`block_own_chunks`: for a heading, its text plus
        the live non-heading children up to the first child heading; for
        any other chunk, just its text. ``text`` is markdown parsed the
        way ``add_chunks`` (the ``put`` path) does — split at blank lines,
        a wholly-list block lands as a ulist/olist tree. When the first
        line is an ATX heading (``# …``) it replaces the heading's text;
        without one the heading text is kept. A heading line anywhere but
        the first line is ordinary paragraph text, same as ``put``.

        The addressed chunk always keeps its id — it is the block's
        address and the child subsections' anchor. A heading's own text
        is edited in place (the draft-chunk exception to append-only:
        ``content_sha`` bumps, an ``edited`` event logs); its replaced
        body children are retired and re-inserted as NEW chunks — their
        ``dc<id>`` handles die, so intra-draft ``[dc<id>]`` cross-refs to
        them dangle (the ack says so). A non-heading block's text is
        replaced in place like :meth:`edit_text`, children untouched.

        ``base_sha`` guards the whole replaced span at once: a prefix
        match (≥8 hex chars) against :func:`own_content_sha` of the
        current own-content texts — the ``span-sha:`` the read view
        prints on a heading. One transaction, so a mid-parse failure
        never lands a half-replaced section.

        The span is locked ``FOR UPDATE`` before the ``base_sha`` check
        and the retire — ``edit_text`` takes no section lock, so without
        row locks a concurrent text edit could commit mid-op and be
        silently retired. A span whose retired run holds a chunk kind
        markdown cannot recreate (figure, table, term, … — anything
        outside :data:`_REPLACEABLE_CHUNK_KINDS`) is refused, naming the
        offenders. ``dry_run=True`` runs every refusal and returns
        without writing.

        Returns ``(block, n_retired, inserted, span_sha)`` — the
        post-write block chunk, how many chunks the replaced body run
        retired (each body child's whole subtree goes with it, e.g. a
        list's items), the newly inserted chunks in order, and the
        post-write span sha computed inside the write transaction (the
        ack's chained-edit ``base_sha`` token)."""
        new_raw = text.strip()
        if not new_raw:
            raise BadInput(
                "replace-content requires non-empty text= (markdown)",
                next='create {"path": "draft/edit", "id": "dc<id>", "mode": "replace-content", "text": "…"}',
            )
        first, _, after_first = new_raw.partition("\n")
        m = _HEADING_LINE_RE.match(first)
        heading_text: str | None = m.group(1).strip() if m else None
        body_md = after_first if m else new_raw
        with self.tx() as conn:
            row = self._row(conn, handle)
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            ref_id = int(row[1])
            self._lock_sections(conn, ref_id, row[3], int(row[0]))
            # Re-read under the section lock — the pre-lock read could be
            # stale (same discipline as merge_prev_block).
            row = self._row(conn, handle)
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            if row[6] is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or "
                    "replaced; edit the current live chunk instead"
                )
            chunk_id, ck, parent, cur_text = (
                int(row[0]),
                row[2],
                row[3],
                row[5] or "",
            )
            base = DraftChunk(
                chunk_id=chunk_id,
                ref_id=ref_id,
                chunk_kind=ck,
                text=cur_text,
                pos=row[4],
                parent_chunk_id=parent,
                depth=0,
                kind=kind,
            )
            own = [base]
            subs: list[tuple[DraftChunk, list[int]]] = []
            if ck == "heading":
                for c in self._children(conn, ref_id, chunk_id):
                    if c.chunk_kind == "heading":
                        break
                    own.append(c)
                if len(own) > 1:
                    # A registry home heading's ``term`` children are a
                    # managed collection, not rewriteable prose — the
                    # leading-run span would retire them wholesale.
                    mrow = conn.execute(
                        "SELECT meta->>'registry' FROM chunks WHERE chunk_id = %s",
                        (chunk_id,),
                    ).fetchone()
                    if mrow and mrow[0]:
                        raise BadInput(
                            f"{base.dc} is the {mrow[0]} registry home — its "
                            "term children are managed data, and this op "
                            "would retire them all",
                            next="edit the term leaves directly "
                            "(put chunk_kind='term' / edit meta=)",
                        )
                for c in own[1:]:
                    subs.append(
                        (c, [c.chunk_id, *self._descendant_ids(conn, c.chunk_id)])
                    )
            # Lock every row the op reads or retires — the hashed span
            # plus the body subtrees — before the base_sha check:
            # ``edit_text`` takes no section lock, so without row locks a
            # concurrent text edit could commit mid-op and be silently
            # retired. Sorted order keeps lock acquisition deterministic.
            span_ids = [c.chunk_id for c in own] + [
                cid for _, sub in subs for cid in sub
            ]
            locked = conn.execute(
                "SELECT chunk_id, chunk_kind, text FROM chunks "
                "WHERE chunk_id = ANY(%s) ORDER BY chunk_id FOR UPDATE",
                (span_ids,),
            ).fetchall()
            text_of = {int(r[0]): (r[2] or "") for r in locked}
            kind_of = {int(r[0]): r[1] for r in locked}
            base = replace(base, text=text_of[chunk_id])
            non_prose = [
                (cid, kind_of[cid])
                for _, sub in subs
                for cid in sub
                if kind_of[cid] not in _REPLACEABLE_CHUNK_KINDS
            ]
            if non_prose:
                names = ", ".join(
                    f"{handle_registry.format_handle(kind, cid, chunk=True)} [{k}]"
                    for cid, k in non_prose
                )
                raise BadInput(
                    f"{base.dc}'s own content holds chunk(s) markdown cannot "
                    f"recreate: {names} — nothing was retired",
                    next="edit them by their own handles, or move them out "
                    "of the block first, then retry",
                )
            current = own_content_sha(text_of[c.chunk_id] for c in own)
            if base_sha is not None:
                # Same prefix-match contract as edit_text: the read path
                # shows a 12-char prefix; a full digest still matches.
                nb = base_sha.strip().lower()
                if len(nb) < 8:
                    raise BadInput(
                        f"base_sha {base_sha!r} too short — need ≥8 hex "
                        "chars (the sha prefix shown on read)",
                        next=f"{render_verb('get', 'draft', id=str(base.dc))} for the span-sha",
                    )
                if not current.startswith(nb):
                    raise BadInput(
                        f"{base.dc}'s own content changed since you read it "
                        f"(you read {nb[:8]}…, now {current[:8]}…) — "
                        "re-read and retry so you don't clobber the newer "
                        "edit",
                        next=(
                            f"{render_verb('get', 'draft', id=str(base.dc))} — its "
                            "span-sha: is the replace-content base_sha"
                        ),
                    )
            n_retired = 0
            inserted: list[DraftChunk] = []
            new_span_sha = current
            if dry_run:
                # Every refusal above ran against the locked rows; the
                # write path is skipped so the diff preview never lands.
                return base, 0, [], current
            if ck != "heading":
                self.edit_text_in_tx(conn, handle, new_raw, source=source)
                new_span_sha = own_content_sha([new_raw])
            else:
                # A first-line ``# T`` matching the stored heading's
                # trimmed form is a no-op edit — the stored text (and
                # its stray whitespace, gr516613) stays, so the
                # chained-edit sha below must hash the stored text, not
                # the trimmed candidate, or the next read's span-sha
                # won't match it.
                if (
                    heading_text is not None
                    and heading_text != text_of[chunk_id].strip()
                ):
                    self.edit_text_in_tx(conn, handle, heading_text, source=source)
                    head = heading_text
                else:
                    head = text_of[chunk_id]
                # Retire the replaced body run — each direct child with
                # its whole subtree (a list container's items die with
                # it). Retire is the append-only delete; the replacement
                # chunks are fresh inserts below.
                for c, sub in subs:
                    conn.execute(
                        "UPDATE chunks SET retired_at = now() WHERE chunk_id = ANY(%s)",
                        (sub,),
                    )
                    self._log(
                        conn,
                        c.chunk_id,
                        "retired",
                        source,
                        {"mode": "replace-content"},
                    )
                    n_retired += len(sub)
                if body_md.strip():
                    blocks = _split_blocks(body_md)
                    # Land ahead of the first kept child (the first child
                    # heading — its subsections stay contiguous after the
                    # new body, exactly where the replaced run sat).
                    kids = self._children(conn, ref_id, chunk_id)
                    keys = n_keys_between(
                        None, kids[0].pos if kids else None, len(blocks)
                    )
                    ins_source = {**(source or {}), "reason": "replace-content"}
                    for block, key in zip(blocks, keys, strict=True):
                        tree = mdlist.parse_list_block(block)
                        if tree is not None:
                            inserted.extend(
                                self._insert_list_tree(
                                    conn,
                                    ref_id=ref_id,
                                    node=tree,
                                    parent_chunk_id=chunk_id,
                                    pos=key,
                                    meta=None,
                                    kind=kind,
                                    source=ins_source,
                                )
                            )
                            continue
                        inserted.append(
                            self._insert_draft_chunk(
                                conn,
                                ref_id=ref_id,
                                chunk_kind="paragraph",
                                text=block,
                                parent_chunk_id=chunk_id,
                                pos=key,
                                source=ins_source,
                                kind=kind,
                            )
                        )
                # The ack's chained-edit token, computed under the same
                # tx as the writes so no racing edit can slip between.
                new_span_sha = own_content_sha(
                    [head] + [c.text for c in inserted if c.parent_chunk_id == chunk_id]
                )
        post = self.get_draft_chunk(handle, kind=kind)
        assert post is not None  # verified live inside the tx above
        return post, n_retired, inserted, new_span_sha

    # -- review ledger (paper-writing pipeline rung 3) --------------------
    #
    # Lifted into :class:`~precis.store._draft_review_ops.DraftReviewStore`
    # (``store.drafts.review``) — see the module docstring. The methods
    # below are TRANSITIONAL delegations kept so existing ``store.drafts.*``
    # call sites don't churn this round; a later round migrates callers to
    # ``store.drafts.review.*`` and deletes these.

    def record_review(
        self, chunk_id: int, checker: str, *, verdict: str = "approved"
    ) -> str:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.record_review`
        (:attr:`review`)."""
        return self.review.record_review(chunk_id, checker, verdict=verdict)

    def retract_review(self, chunk_id: int, checker: str) -> bool:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.retract_review`
        (:attr:`review`)."""
        return self.review.retract_review(chunk_id, checker)

    def approved_pairs_at_current_sha(self, ref_id: int) -> set[tuple[int, str]]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.approved_pairs_at_current_sha`
        (:attr:`review`)."""
        return self.review.approved_pairs_at_current_sha(ref_id)

    def review_subtree_chunk_ids(self, ref_id: int, heading_chunk_id: int) -> list[int]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.review_subtree_chunk_ids`
        (:attr:`review`)."""
        return self.review.review_subtree_chunk_ids(ref_id, heading_chunk_id)

    def toc_digest(self, ref_id: int) -> str:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.toc_digest`
        (:attr:`review`)."""
        return self.review.toc_digest(ref_id)

    def chunks_requiring_review(
        self, ref_id: int, checker: str
    ) -> list[dict[str, Any]]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.chunks_requiring_review`
        (:attr:`review`)."""
        return self.review.chunks_requiring_review(ref_id, checker)

    def authored_provenance(self, ref_id: int) -> dict[int, str]:
        """``{chunk_id: authored_by}`` for live body chunks of ``ref_id``
        carrying a machine-authored stamp (grounded-authoring reviewer,
        pipeline rung 3d) — a NEW chunk's ``chunks.meta->>'authored_by'``
        or the latest grounded EDIT's ``chunk_events.source->>'authored_by'``
        (raw stamp, e.g. ``'review:cites'``). Only stamped chunks appear.
        Same live-chunk filter as :meth:`reviewable_chunks`."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.chunk_id,
                       COALESCE(
                         c.meta->>'authored_by',
                         (SELECT ce.source->>'authored_by'
                            FROM chunk_events ce
                           WHERE ce.chunk_id = c.chunk_id
                             AND ce.event_kind = 'edited'
                             AND ce.source->>'authored_by' IS NOT NULL
                           ORDER BY ce.ts DESC LIMIT 1)
                       ) AS authored_by
                  FROM chunks c
                 WHERE c.ref_id = %s
                   AND c.content_sha IS NOT NULL
                   AND c.retired_at IS NULL
                """,
                (ref_id,),
            ).fetchall()
        return {int(r[0]): r[1] for r in rows if r[1] is not None}

    def draft_authoring_enabled(self, ref_id: int) -> bool:
        """Per-document auto-author toggle (rung 3e):
        ``refs.meta.authoring_enabled``, default ``False``. When on, the
        grounded review personas (``cites``/``structure``) EDIT the draft
        instead of only filing findings
        (:func:`precis.quest.review_fanout.mint_review_fanout`)."""
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (ref_id,)
            ).fetchone()
        if row is None or not row[0]:
            return False
        return bool(row[0].get("authoring_enabled"))

    def reviewable_chunks(self, ref_id: int) -> list[ReviewableChunk]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.reviewable_chunks`
        (:attr:`review`)."""
        return self.review.reviewable_chunks(ref_id)

    def review_status_for_chunk(self, chunk_id: int) -> list[ChunkReviewEntry]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.review_status_for_chunk`
        (:attr:`review`)."""
        return self.review.review_status_for_chunk(chunk_id)

    def review_root_chunk_id(self, ref_id: int) -> int | None:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.review_root_chunk_id`
        (:attr:`review`)."""
        return self.review.review_root_chunk_id(ref_id)

    def review_status_for_draft(self, ref_id: int) -> list[DraftReviewRow]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.review_status_for_draft`
        (:attr:`review`)."""
        return self.review.review_status_for_draft(ref_id)

    def review_rollup_for_draft(self, ref_id: int) -> dict[str, int]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.review_rollup_for_draft`
        (:attr:`review`)."""
        return self.review.review_rollup_for_draft(ref_id)

    def review_diff_since(self, chunk_id: int, since_sha: str) -> str:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.review_diff_since`
        (:attr:`review`)."""
        return self.review.review_diff_since(chunk_id, since_sha)

    def churn_since_sha(self, chunk_id: int, since_sha: str) -> float | None:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.churn_since_sha`
        (:attr:`review`)."""
        return self.review.churn_since_sha(chunk_id, since_sha)

    def churn_since_review(self, chunk_id: int, checker: str = "human") -> float | None:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.churn_since_review`
        (:attr:`review`)."""
        return self.review.churn_since_review(chunk_id, checker)

    def churn_map_since(
        self, pairs: Iterable[tuple[int, str]]
    ) -> dict[tuple[int, str], float | None]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.churn_map_since`
        (:attr:`review`)."""
        return self.review.churn_map_since(pairs)

    def section_churn_since_review(
        self,
        ref_id: int,
        heading_chunk_id: int | None = None,
        *,
        checker: str = "human",
    ) -> float | None:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.section_churn_since_review`
        (:attr:`review`)."""
        return self.review.section_churn_since_review(
            ref_id, heading_chunk_id, checker=checker
        )

    def section_churn_map(
        self,
        ref_id: int,
        heading_chunk_id: int | None = None,
        *,
        checkers: Sequence[str],
    ) -> dict[str, float | None]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.section_churn_map`
        (:attr:`review`)."""
        return self.review.section_churn_map(
            ref_id, heading_chunk_id, checkers=checkers
        )

    def sections_churn_map(
        self,
        ref_id: int,
        heading_chunk_ids: Iterable[int | None],
        *,
        checkers: Sequence[str],
    ) -> dict[int | None, dict[str, float | None]]:
        """Transitional delegation — see
        :meth:`~precis.store._draft_review_ops.DraftReviewStore.sections_churn_map`
        (:attr:`review`)."""
        return self.review.sections_churn_map(
            ref_id, heading_chunk_ids, checkers=checkers
        )

    @_write_retried
    def move_chunk(
        self,
        handle: str,
        move: dict[str, Any],
        *,
        source: dict[str, Any] | None = None,
        kind: str = "draft",
    ) -> DraftChunk | None:
        """Reorder / reparent a chunk (its subtree follows). Writes `pos` +
        `parent_chunk_id`, logs a `moved`/`reparented` event. No text change
        → no re-embed. ``kind`` sets the returned chunk's handle namespace."""
        with self.tx() as conn:
            row = self._row(conn, handle)
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            if row[6] is not None:
                raise Gone(
                    f"{handle.strip()} is retired — it was removed or replaced; "
                    "edit the current live chunk instead"
                )
            chunk_id, ref_id, old_parent, old_pos = row[0], row[1], row[3], row[4]
            new_parent, lo, hi = self._resolve_move(
                conn, ref_id, move, moving_id=chunk_id, kind=kind
            )
            self._lock_sections(conn, ref_id, old_parent, new_parent)
            if new_parent is not None:
                forbidden = {chunk_id, *self._descendant_ids(conn, chunk_id)}
                if new_parent in forbidden:
                    raise BadInput(
                        "cannot move a chunk under itself or its own subtree"
                    )
            new_pos = key_between(lo, hi)
            conn.execute(
                "UPDATE chunks SET pos = %s, parent_chunk_id = %s WHERE chunk_id = %s",
                (new_pos, new_parent, chunk_id),
            )
            event_kind = "reparented" if new_parent != old_parent else "moved"
            self._log(
                conn,
                chunk_id,
                event_kind,
                source,
                {
                    "from": {"parent": old_parent, "pos": old_pos},
                    "to": {"parent": new_parent, "pos": new_pos},
                },
            )
        return self.get_draft_chunk(handle, kind=kind)

    @_write_retried
    def retire_chunk(
        self,
        handle: str,
        *,
        mode: str | None = None,
        source: dict[str, Any] | None = None,
        kind: str = "draft",
    ) -> None:
        """Soft-delete (retire) a chunk. A chunk with live children needs
        `mode='cascade'` (retire the subtree) or `'promote'` (lift children
        to the parent). Refuses to retire the last live chunk. ``kind`` is
        accepted only for symmetry with the other plan-facing ops."""
        with self.tx() as conn:
            row = self._row(conn, handle)
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            if row[6] is not None:
                return  # already retired — idempotent
            chunk_id, ref_id, parent = row[0], row[1], row[3]
            self._lock_sections(conn, ref_id, parent, chunk_id)
            kids = self._children(conn, ref_id, chunk_id)
            live = self._live_count(conn, ref_id)
            if kids:
                if mode not in ("cascade", "promote"):
                    raise BadInput(
                        "retiring a chunk with children requires "
                        "mode='cascade' (delete contents) or "
                        "mode='promote' (keep contents)"
                    )
                if mode == "cascade":
                    subtree = [chunk_id, *self._descendant_ids(conn, chunk_id)]
                    if len(subtree) >= live:
                        raise BadInput(
                            "cannot retire the whole draft (last live chunks)"
                        )
                    conn.execute(
                        "UPDATE chunks SET retired_at = now() WHERE chunk_id = ANY(%s)",
                        (subtree,),
                    )
                    self._log(conn, chunk_id, "retired", source, {"mode": "cascade"})
                else:  # promote — splice children into the parent's slot
                    sibs = self._children(conn, ref_id, parent)
                    idx = next(
                        (i for i, s in enumerate(sibs) if s.chunk_id == chunk_id), None
                    )
                    if idx is None:  # invariant: chunk being promoted is live
                        raise BadInput(
                            "cannot promote a chunk absent from its live siblings"
                        )
                    lo = sibs[idx - 1].pos if idx > 0 else None
                    hi = sibs[idx + 1].pos if idx + 1 < len(sibs) else None
                    keys = n_keys_between(lo, hi, len(kids))
                    for kid, key in zip(kids, keys, strict=True):
                        conn.execute(
                            "UPDATE chunks SET parent_chunk_id = %s, pos = %s "
                            "WHERE chunk_id = %s",
                            (parent, key, kid.chunk_id),
                        )
                        self._log(
                            conn,
                            kid.chunk_id,
                            "reparented",
                            source,
                            {"promoted_from": chunk_id},
                        )
                    conn.execute(
                        "UPDATE chunks SET retired_at = now() WHERE chunk_id = %s",
                        (chunk_id,),
                    )
                    self._log(conn, chunk_id, "retired", source, {"mode": "promote"})
            else:
                if live <= 1:
                    raise BadInput("cannot retire the last live chunk of a draft")
                conn.execute(
                    "UPDATE chunks SET retired_at = now() WHERE chunk_id = %s",
                    (chunk_id,),
                )
                self._log(conn, chunk_id, "retired", source, None)

    @_write_retried
    def merge_prev_block(
        self,
        handle: str,
        prev_handle: str,
        text: str = "",
        *,
        base_sha: str | None = None,
        source: dict[str, Any] | None = None,
    ) -> DraftChunk | None:
        """Backspace-merge: append ``text`` onto ``prev_handle`` and retire
        ``handle`` — ONE transaction, so the two halves can never split
        (gr176088 part 2b). The former route did this as two store calls
        (``retire_chunk`` then ``edit_text``); a concurrent edit to
        ``prev_handle`` landing between them was silently lost, and an
        optimistic guard on the edit alone can't fix that (retire-first
        orphans the retire on a conflicting edit; edit-first defeats
        ``retire_chunk``'s own childless guard). One lock + one guard pass
        makes either the whole merge land, or nothing.

        Guards, inside the transaction (any failure raises
        ``BadInput``/``NotFound``/``Gone``, rolls back, no partial write):
        ``base_sha`` (if given) must match ``prev_handle``'s *current*
        content_sha, re-checked here not trusted from the caller's earlier
        read (mirrors :meth:`edit_text`); ``handle`` must still be
        retireable as a leaf (no live children, not the draft's last live
        chunk).

        Returns the merged ``prev_handle`` chunk (post-append)."""
        with self.tx() as conn:
            prev_row = self._row(conn, prev_handle)
            if prev_row is None:
                raise NotFound(f"no draft chunk {prev_handle.strip()}")
            if prev_row[6] is not None:
                raise Gone(
                    f"{prev_handle.strip()} is retired — it was removed or "
                    "replaced; re-read the current previous block"
                )
            row = self._row(conn, handle)
            if row is None:
                raise NotFound(f"no draft chunk {handle.strip()}")
            if row[6] is not None:
                return self.get_draft_chunk(prev_handle)  # already retired — idempotent
            chunk_id, ref_id, parent = row[0], row[1], row[3]
            prev_chunk_id, prev_parent = prev_row[0], prev_row[3]
            self._lock_sections(conn, ref_id, parent, prev_parent, chunk_id)
            # The pre-lock reads only established WHICH sections to lock —
            # while this txn blocked on the lock, a concurrent holder may
            # have committed (another merge onto the same prev, a retire, a
            # move). Re-read both rows under the lock and re-run every state
            # check against the fresh copies; comparing base_sha against the
            # stale pre-lock text would pass even after a concurrent append,
            # silently losing it.
            prev_row = self._row(conn, prev_handle)
            if prev_row is None or prev_row[6] is not None:
                raise Gone(
                    f"{prev_handle.strip()} is retired — it was removed or "
                    "replaced; re-read the current previous block"
                )
            row = self._row(conn, handle)
            if row is None or row[6] is not None:
                return self.get_draft_chunk(
                    prev_handle
                )  # retired meanwhile — idempotent
            if (row[3], prev_row[3]) != (parent, prev_parent):
                raise BadInput(
                    f"{handle.strip()}/{prev_handle.strip()} moved while the "
                    "merge waited for the section lock — re-read and retry"
                )
            if base_sha is not None:
                current = content_sha(prev_row[5])
                nb = base_sha.strip().lower()
                if len(nb) < 8:
                    raise BadInput(
                        f"base_sha {base_sha!r} too short — need ≥8 hex chars "
                        "(the sha prefix shown on read)",
                        next=f"{render_verb('get', 'draft', id=str(prev_handle.strip()))} for the sha",
                    )
                if not current.startswith(nb):
                    raise BadInput(
                        f"{prev_handle.strip()} changed since you read it "
                        f"(you read {nb[:8]}…, now {current[:8]}…) — "
                        "re-read and retry so you don't clobber the newer edit",
                        next=(
                            f"{render_verb('get', 'draft', id=str(prev_handle.strip()))} for the "
                            "current text + sha, then retry the merge"
                        ),
                    )
            # Childless-leaf guard, mirroring retire_chunk's own (no
            # cascade/promote here — a merge only ever retires a leaf; a
            # chunk with children just fails the guard, same as before this
            # atomic op existed).
            kids = self._children(conn, ref_id, chunk_id)
            if kids:
                raise BadInput(
                    "retiring a chunk with children requires "
                    "mode='cascade' (delete contents) or "
                    "mode='promote' (keep contents)"
                )
            live = self._live_count(conn, ref_id)
            if live <= 1:
                raise BadInput("cannot retire the last live chunk of a draft")
            if text:
                new_text = (prev_row[5] or "") + text
                sha = content_sha(new_text)
                conn.execute(
                    "UPDATE chunks SET text = %s, content_sha = %s WHERE chunk_id = %s",
                    (new_text, sha, prev_chunk_id),
                )
                conn.execute(
                    """INSERT INTO chunk_events
                           (chunk_id, event_kind, content_sha, prev_text, source)
                       VALUES (%s, 'edited', %s, %s, %s)""",
                    (prev_chunk_id, sha, prev_row[5], _event_source(source)),
                )
            conn.execute(
                "UPDATE chunks SET retired_at = now() WHERE chunk_id = %s",
                (chunk_id,),
            )
            self._log(conn, chunk_id, "retired", source, None)
        return self.get_draft_chunk(prev_handle)

    def _resolve_move(
        self,
        conn: psycopg.Connection,
        ref_id: int,
        move: dict[str, Any] | None,
        *,
        moving_id: int,
        kind: str = "draft",
    ) -> tuple[int | None, str | None, str | None]:
        """Like ``_resolve_at`` but for an existing chunk — excludes
        ``moving_id`` from the sibling computation. Every key must drive
        the outcome (gr572842): an unknown key or a combination where a
        key would be ignored refuses with the valid forms rather than
        silently flattening the chunk to the root end."""
        if move is not None and not isinstance(move, dict):
            raise BadInput(
                f"move: expected a placement dict, got {type(move).__name__} {move!r}",
                options=list(_MOVE_FORMS),
            )
        move = move or {}
        unknown = sorted(set(move) - _MOVE_KEYS)
        if unknown:
            raise BadInput(
                f"move: unknown key(s) {', '.join(map(repr, unknown))}",
                options=list(_MOVE_FORMS),
                next="move={'into': '<chunk handle>'} reparents under a heading",
            )
        if move.get("before") and move.get("after"):
            raise BadInput(
                "move: 'before' and 'after' are two anchors — keep one",
                options=list(_MOVE_FORMS),
            )
        if move.get("first") and move.get("last"):
            raise BadInput(
                "move: 'first' and 'last' contradict — keep one",
                options=list(_MOVE_FORMS),
            )
        anchor = move.get("before") or move.get("after")
        if anchor is not None:
            extras = sorted(k for k in ("into", "first", "last") if move.get(k))
            if extras:
                raise BadInput(
                    f"move: {', '.join(map(repr, extras))} can't combine "
                    "with a 'before'/'after' anchor — the anchor already "
                    "fixes the slot; drop it or drop the anchor",
                    options=list(_MOVE_FORMS),
                )
            tgt = self.get_draft_chunk(anchor, kind=kind)
            if tgt is None:
                raise NotFound(f"move: no draft chunk {anchor.strip()}")
            sibs = [
                s
                for s in self._children(conn, ref_id, tgt.parent_chunk_id)
                if s.chunk_id != moving_id
            ]
            idx = next(
                (i for i, s in enumerate(sibs) if s.chunk_id == tgt.chunk_id), None
            )
            if idx is None:  # anchor retired → recover into its ghost slot
                lo, hi = self._ghost_bracket(sibs, tgt, before="before" in move)
                return tgt.parent_chunk_id, lo, hi
            if "before" in move:
                lo = sibs[idx - 1].pos if idx > 0 else None
                hi = tgt.pos
            else:
                lo = tgt.pos
                hi = sibs[idx + 1].pos if idx + 1 < len(sibs) else None
            return tgt.parent_chunk_id, lo, hi
        into = move.get("into")
        if into is not None:
            parent = self.get_draft_chunk(into, kind=kind)
            if parent is None:
                raise NotFound(f"move: no parent chunk {into.strip()}")
            kids = [
                k
                for k in self._children(conn, ref_id, parent.chunk_id)
                if k.chunk_id != moving_id
            ]
            if move.get("first"):
                return parent.chunk_id, None, (kids[0].pos if kids else None)
            return parent.chunk_id, (kids[-1].pos if kids else None), None
        roots = [
            r for r in self._children(conn, ref_id, None) if r.chunk_id != moving_id
        ]
        if move.get("first"):
            return None, None, (roots[0].pos if roots else None)
        return None, (roots[-1].pos if roots else None), None


#: Ref kinds whose chunks live in the draft-family tree and resolve
#: through :class:`DraftStore` — ``dc`` (draft), ``pe`` (plan), ``mk``
#: (make), ``fn`` (figure), ``mn`` (mermaid). A chunk handle outside the
#: family (``pc``, ``lc``, ``mc``, …) is a foreign address: ``_pk_kind``
#: refuses it the same way the retired ``chunks.handle`` unique-key
#: lookup missed. The prefix is part of the address, not a hint: writes
#: also verify it against the owning ref's kind (``_row`` and the
#: handle-keyed mutators below), so ``pe5`` on a draft-owned chunk 5 is a
#: miss, never a write into the plan tree.
_DRAFT_FAMILY_KINDS = frozenset({"draft", "plan", "make", "figure", "mermaid"})


def _bare(handle: str) -> str:
    """Strip a leading ``¶`` sigil from a chunk handle if present."""
    return handle[1:] if handle.startswith("¶") else handle


def _pk_kind(handle: str) -> tuple[int, str]:
    """``(chunk_id, owning kind)`` decoded from a draft-family chunk
    address (``dc<id>``/``pe<id>``/``mk<id>``/…) — ``chunk_id`` is the
    column every draft chunk read and write keys on. The kind is the
    handle's 2-char prefix decoded — the caller checks it against the
    row's ``refs.kind`` so a borrowed prefix (``dc<N>`` naming a plan
    chunk) cannot reach a row it doesn't own. ``NotFound`` for a
    malformed address, a record handle, or a chunk code outside
    :data:`_DRAFT_FAMILY_KINDS` — the same refusal the retired
    ``chunks.handle`` lookup gave."""
    parsed = handle_registry.parse(str(handle).strip())
    if parsed is None or not parsed[1] or parsed[0] not in _DRAFT_FAMILY_KINDS:
        raise NotFound(f"no draft chunk {str(handle).strip()}")
    return parsed[2], parsed[0]


def _image_dims(data: bytes) -> tuple[int | None, int | None]:
    """Best-effort ``(width, height)`` via Pillow; ``(None, None)`` when
    Pillow is absent or the bytes don't parse. Pillow is a transitive dep
    (marker) but optional on a host without the ``[paper]`` extra, so this
    never hard-fails — dimensions are a nicety, not a contract."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None, None
