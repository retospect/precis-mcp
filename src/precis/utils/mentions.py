"""Ref-mention grammar + resolution — single source for two surfaces.

A memory (or any note-like body) routinely names other refs inline:
prefixed ``kind:id~chunk`` handles (``memory:6184``, ``paper:acheson26~12``),
bare paper cite_keys (``futrell25``), bare Discord conv handles
(``discord/<server>/<channel>/<thread>``), and universal handles —
bracketed (``[me5]``, ``[label](me5)``, ``[[me5]]``) or written as a
bare whole word (``me5``). Two features consume the same grammar:

1. **Read-time (web).** ``precis_web.linkify`` turns the handles into
   hover-preview anchors, and the refs detail page renders a
   References panel + inline ``[N]`` footnotes.
2. **Write-time (this module's reason to exist).** When a memory is
   inserted/edited, we resolve the same handles and materialise real
   ``links`` rows (``related-to``) so the memory becomes a node in the
   graph — discoverable from the *target's* side, not just visually at
   read time.

One rule covers every surface (gr702966): a handle written bare in
prose IS a mention — the reader autolinks it, the write path links it
and warns when it names nothing live, and the retire guard counts it.

The regexes and kind allowlist live here so both surfaces share one
grammar; ``precis_web.linkify`` re-exports them under their old private
names for back-compat. This module is deliberately dependency-light
(stdlib + a duck-typed ``store``) so the core handlers can import it
without dragging in the web stack.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator, Set
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.utils import handle_registry

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Grammar — the canonical home for these patterns (moved out of
# precis_web.linkify so the write path can reach them without a web dep).
# ---------------------------------------------------------------------------

#: Prefixed ``kind:ref(~chunk)?``. ``id`` is numeric (``#?[0-9]+``),
#: a bare slug, or a path slug (``discord/a/b/c``). Trailing ``~N`` /
#: ``~N..M`` / ``~pN`` is the chunk address.
REF_PATTERN = re.compile(
    r"\b"
    r"(?P<kind>[a-z][a-z0-9-]*)"
    r":"
    r"(?P<id>"
    r"#?[0-9]+"
    r"|"
    r"[A-Za-z][A-Za-z0-9_-]*(?:/[A-Za-z0-9_-]+)+"
    r"|"
    r"[A-Za-z][A-Za-z0-9_-]*"
    r")"
    r"(?P<chunk>~(?:p[0-9]+|[0-9]+(?:\.\.[0-9]+)?))?"
    r"(?!\w)"
)

#: Bare conv handle the Discord bridge emits — all three numeric path
#: segments required so it doesn't grab ``discord/general``.
BARE_CONV_PATTERN = re.compile(
    r"\bdiscord/[0-9]+/[0-9]+/[0-9]+(?:~(?:p[0-9]+|[0-9]+(?:\.\.[0-9]+)?))?"
    r"(?!\w)"
)

#: A python symbol mention: ``python:<dotted.qualname>`` (gr702978). At
#: least one dot is required — a bare ``python:word`` stays prose, since a
#: python anchor's slug IS a dotted qualname (``precis.handlers.
#: _memory_link_receipt.MentionSync``). ``python`` is already in
#: :data:`LINKIFY_KINDS` (it is a registered record kind); what it lacked
#: was a grammar arm long enough to capture the qualname — the generic
#: :data:`REF_PATTERN` id stops at the first dot — and a refs row to
#: resolve against. The write-time extraction pass below owns the
#: ``python:`` kind outright (the REF_PATTERN pass skips ``python`` so a
#: qualname can't double-resolve as ``python:<first-segment>``).
PYTHON_QUALNAME_PATTERN = re.compile(
    r"\bpython:"
    r"(?P<qn>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)"
    r"(?!\w)"
)


#: Bare paper cite_key: ``<surname><2-digit year><optional letter>``.
#: Either a chunk suffix disambiguates a ≥2-letter key, or (no suffix)
#: ≥3 surname letters keep ``ai99`` / ``ml22`` off prose. A trailing ``-``
#: disqualifies: ``zhang09-bilayer-gap`` is one hyphenated slug, not the
#: key ``zhang09`` plus prose (gr477964).
BARE_PAPER_PATTERN = re.compile(
    r"(?<![\w:-])"
    r"(?:"
    r"[a-z]{2,}[0-9]{2}[a-z]?~(?:p[0-9]+|[0-9]+(?:\.\.[0-9]+)?)"
    r"|"
    r"[a-z]{3,}[0-9]{2}[a-z]?"
    r")"
    r"(?![\w-])"
)

#: A bare LCSC C-number in prose: ``C`` + 3–8 digits, uppercase only —
#: the catalog's own casing; a lowercase ``c123`` stays prose. The
#: ``:`` in the lookbehind keeps any ``kind:C…`` prefixed handle out of
#: the *bare* class — ``part:C…`` is picked up by the prefixed pass in
#: :func:`extract_part_lcscs`, so either spelling resolves exactly once.
BARE_PART_PATTERN = re.compile(r"(?<![A-Za-z0-9:])C\d{3,8}(?![A-Za-z0-9])")

#: Real kinds suppressed because they read as noise in prose.
LOW_SIGNAL_KINDS: frozenset[str] = frozenset({"tag", "link"})

#: Private sources whose addresses belong to separate stores.
NO_REFERENCE_KINDS = frozenset({"email", "learning", "gtd"})


#: The regex over-fires on ``noun:value`` prose (``user:asa``, ``tag:open``).
#: Derive the allowlist from record handles, including plugins, so new
#: handle kinds work in legacy mentions and web linkification automatically.
class _LinkifyKinds(Set[str]):
    # Plugins can import mention consumers while their codes load. Defer
    # discovery until use so importing this module cannot create a cycle.
    def __iter__(self) -> Iterator[str]:
        return iter(
            (handle_registry.record_kinds() | set(handle_registry.CODELESS_KINDS))
            - LOW_SIGNAL_KINDS
            - NO_REFERENCE_KINDS
        )

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __contains__(self, kind: object) -> bool:
        return (
            isinstance(kind, str)
            and kind not in LOW_SIGNAL_KINDS
            and kind not in NO_REFERENCE_KINDS
            and kind not in handle_registry.STATIC_SERVED
            and handle_registry.is_known_kind(kind)
        )

    @classmethod
    def _from_iterable[T](cls, it: Iterable[T]) -> frozenset[T]:
        return frozenset(it)


LINKIFY_KINDS: Set[str] = _LinkifyKinds()

#: Kinds whose refs are computational evidence that *sources* a claim
#: the way a corpus paper does — a cited simulation structure
#: (``[stNNN]``), calc/math worksheet, or computed reaction pathway.
#: Consumers: the web provenance state (``routes/drafts.py``), the
#: "Cited sources" rail (``routes/smartdraft.py``), the latex/docx
#: export renders, and ``cite_integrity_ok``. Only kinds with a
#: registered handle code can actually appear as a bracket cite today —
#: ``structure`` always (code ``st``), ``pathway`` only when its plugin
#: registers a code; ``calc``/``math`` have none yet and are listed here
#: for forward parity with the web provenance class.
COMPUTED_EVIDENCE_KINDS: frozenset[str] = frozenset(
    {"structure", "calc", "math", "pathway"}
)


# ---------------------------------------------------------------------------
# Draft inline-reference grammar — the bracket / sigil forms
# layered on top of the bare ``kind:ref`` mentions above. They live here,
# the grammar SSOT, so both consumers share one definition: the parser
# (``precis.utils.draft_markup``) and the highlighter
# (``precis_web.linkify``). The *superset* a draft chunk may carry is
# these bracket forms ∪ the bare ``kind:ref`` mentions.
#
#   [[<kind:id>]]      authoring link (provenance; renders to nothing)
#   [text](<target>)   display link — target is ¶handle / §paper~n /
#                      kind:id / URL; the reader sees ``text``
#   [¶<handle>]        bare cross-ref to a chunk in this draft — a
#                      universal handle (¶dc5) or, still, the opaque
#                      base-58 anchor (resolves through the kept
#                      chunks.handle column, gr693825)
#   [§<paper>~<n>]     bare citation to an external corpus chunk
# ---------------------------------------------------------------------------

#: ``[[address]]`` — authoring link, provenance only.
AUTHORING_PATTERN = re.compile(r"\[\[(?P<auth>[^\[\]]+)\]\]")
#: ``[display](target)`` — markdown display link.
DISPLAY_LINK_PATTERN = re.compile(r"\[(?P<disp>[^\[\]]*)\]\((?P<tgt>[^()]+)\)")

#: Marker (PDF ingest) turns an inline citation like ``[11]`` into a markdown
#: link ``[11](#page-5-0)`` whose target is its OWN synthetic in-document
#: navigation anchor (``#page-<page>-<block>``) — inert PDF-viewer chrome, never
#: a resolvable precis handle or a real external URL. Left verbatim it leaks the
#: raw ``[11](#page-5-0)`` into rendered prose (the display-link renderer keeps
#: an unresolved target literal on purpose — that's load-bearing for authored
#: ``[see](note)`` prose, so we can't broaden that fallback) and, when Marker's
#: block-merge has glued a blank line inside the bracket span, later shreds the
#: paragraph. This href shape is the SSOT for "is this a Marker page anchor?".
PAGE_ANCHOR_HREF_RE = re.compile(r"#page-\d+(?:-\d+)?")
_PAGE_ANCHOR_LINK_RE = re.compile(
    r"\[(?P<disp>[^\[\]]*)\]\(" + PAGE_ANCHOR_HREF_RE.pattern + r"\)"
)


def strip_page_anchor_links(text: str) -> str:
    """Collapse Marker page-anchor citation links ``[11](#page-5-0)`` back to a
    plain bracketed citation ``[11]``, keeping the visible brackets (the
    citation marker the author saw) but dropping the dead anchor. The bracket's
    inner text is whitespace-normalised, so a blank line Marker's block-merge
    fused into the span can't survive to shred a paragraph downstream. Scoped
    to :data:`PAGE_ANCHOR_HREF_RE` — a legitimately-authored
    ``[label](https://…)`` external link is untouched. An empty-text anchor
    (``[](#page-5-0)``) drops entirely. Idempotent."""

    def _repl(m: re.Match[str]) -> str:
        inner = " ".join(m.group("disp").split())
        return f"[{inner}]" if inner else ""

    return _PAGE_ANCHOR_LINK_RE.sub(_repl, text)


#: A bare bracketed reference (no display text): ``[me6184]`` — the
#: universal form (a handle is a ref to something), or the legacy sigil
#: forms ``[¶h]`` / ``[§p~n]``. The handle alternative is ``<2-char
#: code><digits>``; resolution gates it against the registry, so a
#: non-handle like ``[ab12]`` simply doesn't resolve and stays literal.
#:
#: A finding handle may additionally carry an **authorial pin** (Taproot
#: slice A2, ``precis resolve``'s ``[<pub_id>>…]`` / ``[<pub_id>+…]``
#: overlay, now reaching the draft grammar): ``[fi42>pa5,pc9]`` (replace
#: the derived originators) / ``[fi42+pa5]`` (supplement them). The pin
#: is an ADDITIVE optional group — ``bare`` is captured identically
#: whether or not a pin follows, so every existing consumer that reads
#: ``m.group("bare")`` (the autolinker, the web linkifier) is unaffected
#: and a pin never materialises a different/broken link target; only the
#: draft exporters read ``m.group("pin")`` to override a hub's cite_keys.
#: The ``[¶§][^\[\]]+`` alternative is greedy and consumes to the closing
#: ``]``, so a pin group never applies to a ``¶``/``§`` sigil — correct,
#: pins are finding-only.
#:
#: The optional ``sel`` group admits both selector grammars a ``~`` can
#: carry on a handle: a table row/cell selector (``[pc10~r2k7]``) and the
#: ``kind:id`` chunk selector on a record (``[pr592588~124]`` — slide 124
#: of the deck). Consumers that only read ``bare`` still degrade to the
#: record; the exporters and linkifier carry ``sel`` through so the
#: selector renders and the link lands on the chunk (gr593143).
BARE_BRACKET_REF_PATTERN = re.compile(
    r"\[(?P<bare>[¶§][^\[\]]+|[a-z]{2}\d+)"
    r"(?P<sel>~(?:"
    + handle_registry.TABLE_SEL_PATTERN
    + "|"
    + handle_registry.NAV_SEL_PATTERN
    + r"))?"
    r"(?P<pin>[>+][a-z]{2}\d+(?:,[a-z]{2}\d+)*)?\]"
)


def parse_pin_suffix(pin: str | None) -> tuple[str | None, list[str]]:
    """A pin group (``'>pa5,pc9'`` / ``'+pa5'`` / ``None``) from
    :data:`BARE_BRACKET_REF_PATTERN`'s ``pin`` capture → ``(op, handles)``:
    ``('>' | '+', [handles])``, or ``(None, [])`` when there was no pin."""
    if not pin:
        return None, []
    return pin[0], [h for h in pin[1:].split(",") if h]


#: A bare universal handle as a whole word in prose — ``<2-char code>
#: <digits>`` (``gr553317``, ``dc5824472``, ``me5``). The read-side
#: counterpart to the bracketed ``[me5]`` form (gripe 553317): authors
#: write the handle either way and the web reader autolinks both. The
#: leading guard keeps it out of longer words (``some5``), path/URL
#: segments (``x/gr12``), ``kind:id`` ids (``x:gr12`` — the prefixed
#: pattern owns that span anyway), addresses after a selector
#: (``dc12~gr12`` — ``gr12`` is a valid ``~<sel>`` id) and hyphenated
#: compounds; the trailing guard keeps a handle-prefix from gluing onto
#: prose (``gr123-bilayer``, same convention as
#: :data:`BARE_PAPER_PATTERN`). Resolution is DB-gated downstream, so the
#: shape stays permissive — an unresolved token renders literal. The code
#: accepts either case, as does the handle registry and retirement scan.
BARE_HANDLE_PATTERN = re.compile(
    r"(?<![\w./:~@-])"
    r"(?P<bhandle>[A-Za-z]{2}[0-9]+)"
    r"(?![\w-])"
)

#: A bare *citable* handle in prose — a paper / patent / finding record or
#: chunk code plus **≥4 digits** (``pa57151``, ``pc12345``). The digit floor
#: keeps short tokens like ``pt111`` (a Pt surface) or ``co2`` literal; the
#: exporters (``export/latex.py``, ``export/docx.py``) resolve these to real
#: citations — an author who drops the ``[…]`` around a paper handle still
#: gets a numbered mark instead of the raw ``pa<id>`` leaking into the PDF
#: (gr606572). Resolution stays store-gated downstream: a token that doesn't
#: resolve to a live record falls back to plain text.
BARE_CITABLE_PATTERN = re.compile(
    r"(?<![\w./:~@-])"
    r"(?:pa|pc|pt|pk|fi)[0-9]{4,}"
    r"(?![\w-])"
)


def bare_handle_tokens(body: str) -> list[str]:
    """Every bare-handle-shaped token in ``body`` — deduplicated,
    appearance-ordered. Extraction only (the candidate set
    :func:`resolve_handle_tokens` batch-resolves); whether a token
    actually links is the resolver's call."""
    if not body:
        return []
    return list(
        dict.fromkeys(m.group("bhandle") for m in BARE_HANDLE_PATTERN.finditer(body))
    )


#: Bracketed patent *public number* — country code + serial (+ optional
#: kind code), e.g. ``[US9927397B1]``, ``[EP1234567A1]``, or the app form
#: ``[US20210012345A1]``. Distinct from the universal handle form
#: ``[pt34596]`` (2-char code + trailing digits): a public number carries
#: trailing letters, so it never matches the handle alternation above and
#: was silently dropped by the autolinker (gripe #48807). Case-insensitive
#: because memories cite it lower-cased. **Emission is DB-gated** — see
#: :func:`resolve_patent_pubnum`: a match becomes a link only when it
#: resolves to a real ``ref_identifiers.id_kind='pub_id'`` patent, so
#: prose like ``[US Patent 123]`` or an invented ``[US0000]`` stays literal.
PATENT_PUBNUM_PATTERN = re.compile(r"\[(?P<pub>[A-Za-z]{2}\d{3,}[A-Za-z]?\d{0,2})\]")

#: ``§<slug>~<n>`` citation sugar — equivalent to ``paper:<slug>~<n>``.
DRAFT_CITE_PATTERN = re.compile(
    r"§(?P<slug>[A-Za-z][A-Za-z0-9_-]*)"
    r"(?P<chunk>~(?:p[0-9]+|[0-9]+(?:\.\.[0-9]+)?))?"
)

#: The three bracket shapes as one alternation (authoring first so it
#: wins over the display form on ``[[…]]``). ``draft_markup`` parses
#: against this; ``linkify`` folds it into its combined highlight pass.
DRAFT_MARKUP_PATTERN = re.compile(
    AUTHORING_PATTERN.pattern
    + "|"
    + DISPLAY_LINK_PATTERN.pattern
    + "|"
    + BARE_BRACKET_REF_PATTERN.pattern
)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

#: ``(kind, ident, chunk)`` — ``ident`` is the raw id/slug as written
#: (``#`` stripped by callers when needed); ``chunk`` is the regex group
#: including its leading ``~`` (or ``None``).
Handle = tuple[str, str, "str | None"]


def extract_handles(body: str) -> list[Handle]:
    """Every ref handle in ``body``, in appearance order, deduplicated.

    Mirrors the web References-panel walk exactly: prefixed handles
    gated on the kind registry, bare conv handles → ``conv``, bare
    paper cite_keys → ``paper``. Dedup key is ``(kind, ident, chunk)``.
    """
    if not body:
        return []
    seen: set[Handle] = set()
    out: list[Handle] = []

    def _push(kind: str, ident: str, chunk: str | None) -> None:
        key = (kind, ident.lstrip("#"), chunk)
        if key in seen:
            return
        seen.add(key)
        out.append(key)

    for m in REF_PATTERN.finditer(body):
        kind = m.group("kind")
        if not handle_registry.is_known_kind(kind) or kind in NO_REFERENCE_KINDS:
            continue
        if kind == "python":
            # The qualname pass below owns ``python:`` — REF_PATTERN's id
            # arm would only capture the first dotted segment here.
            continue
        _push(kind, m.group("id"), m.group("chunk"))
    for m in BARE_CONV_PATTERN.finditer(body):
        slug, _, suffix = m.group(0).partition("~")
        _push("conv", slug, ("~" + suffix) if suffix else None)
    for m in BARE_PAPER_PATTERN.finditer(body):
        slug, _, suffix = m.group(0).partition("~")
        _push("paper", slug, ("~" + suffix) if suffix else None)
    for m in PYTHON_QUALNAME_PATTERN.finditer(body):
        _push("python", m.group("qn"), None)
    return out


def extract_python_qualnames(body: str) -> list[str]:
    """Every ``python:<dotted.qualname>`` mention in ``body`` —
    deduplicated, appearance-ordered. Extraction only: whether a qualname
    mints or resolves an anchor is the caller's call (gr702978)."""
    if not body:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in PYTHON_QUALNAME_PATTERN.finditer(body):
        qn = m.group("qn")
        if qn not in seen:
            seen.add(qn)
            out.append(qn)
    return out


def mint_python_mentions(store: Any, text: str, handler: Any) -> None:
    """Mint the lazy python anchor ref for every qualname mention that
    resolves in the live python index (gr702978).

    The note/draft autolinker doors call this before
    :func:`resolve_link_targets` — the resolver itself never mints, so
    read-side callers (fisheye, backfill) stay pure. ``handler`` is the
    booted python handler (``hub.handler_for('python')``); ``None`` (kind
    disabled, or a hub without it) mints nothing — a python mention then
    stays unlinked, the same graceful no-op as a disabled kind. An
    unknown qualname never mints: the handler validates it against the
    code index and returns ``None``. Per-mention failures are logged and
    skipped — the sync's best-effort contract.
    """
    ensure = getattr(store, "ensure_python_ref", None)
    if ensure is None or handler is None:
        return
    for qn in extract_python_qualnames(text):
        try:
            anchor = handler.symbol_anchor(qn)
            if anchor is None:
                continue
            ensure(qn, alias=anchor[0], file=anchor[1])
        except Exception:
            log.debug("mentions: python anchor mint failed for %r", qn, exc_info=True)


def _norm_part_ident(ident: str) -> str | None:
    """A ``C<number>`` / ``c<number>`` token → its canonical ``C…`` form,
    or ``None`` when the id isn't C + 3–8 digits."""
    m = re.fullmatch(r"[Cc](\d{3,8})", ident.strip())
    return "C" + m.group(1) if m is not None else None


def extract_explicit_part_lcscs(body: str) -> list[str]:
    """Only the prefixed ``part:C…`` spellings, deduplicated — the
    explicit door whose mentions may also queue the BIG-tier
    ``datasheet_facts`` read; a bare ``C<number>`` token links + pulls
    only (the cost policy, gr520243).
    """
    if not body:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in REF_PATTERN.finditer(body):
        if m.group("kind") != "part":
            continue
        key = _norm_part_ident(m.group("id"))
        if key is not None and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def extract_part_lcscs(body: str) -> list[str]:
    """Every LCSC C-number ``body`` names, deduplicated.

    Two spellings share the part grammar: the prefixed ``part:C…``
    handle (either ``c`` case — the writer explicitly named a part) and
    the bare uppercase token ``C<number>``. Extraction only — whether a
    C-number mints or resolves is downstream's call. Prefixed parts also
    participate in the shared legacy mention grammar.
    """
    if not body:
        return []
    seen: set[str] = set()
    out: list[str] = []

    def _push(ident: str) -> None:
        key = _norm_part_ident(ident)
        if key is None:
            return
        if key not in seen:
            seen.add(key)
            out.append(key)

    for m in REF_PATTERN.finditer(body):
        if m.group("kind") == "part":
            _push(m.group("id"))
    for m in BARE_PART_PATTERN.finditer(body):
        _push(m.group(0))
    return out


def chunk_to_pos(chunk: str | None) -> int | None:
    """A ``~N`` chunk address → ``N`` (a single chunk ``pos``).

    Ranges (``~1..5``) and PDF-page jumps (``~p2``) are NOT single
    chunk endpoints, so they collapse to ``None`` (ref-level link).
    """
    if not chunk:
        return None
    body = chunk[1:] if chunk.startswith("~") else chunk
    return int(body) if body.isdigit() else None


# ---------------------------------------------------------------------------
# Resolution — single-sourced lookup used by the web _expand_handle and
# the write-time autolinker.
# ---------------------------------------------------------------------------


def _kind_match(ref: Any, kind: str | None) -> bool:
    """The ``kind=`` gate for :func:`resolve_handle_ref`, honouring the
    ``meta.converted_from_kind`` redirect: a ``paper:<id>`` mention naming
    a ref since converted to ``datasheet`` still resolves (the same rule
    ``Store.resolve_handle`` and :func:`resolve_handle_tokens` apply), so
    prose written before the convert keeps its edge."""
    if kind is None:
        return ref is not None
    if getattr(ref, "kind", None) == kind:
        return True
    meta = getattr(ref, "meta", None) or {}
    return meta.get("converted_from_kind") == kind


def resolve_handle_ref(
    store: Store, ident: str, *, include_deleted: bool = True, kind: str | None = None
) -> Any:
    """Resolve a handle's ``ident`` to a ``Ref`` (or ``None``).

    Numeric idents fetch by id; slugs go through ``ref_identifiers``
    matching ``id_kind IN ('cite_key', 'pub_id', 'cite_key_alias')`` —
    ``pub_id`` is how a ``finding`` is addressed (its 6-char base32 id),
    so a ``finding:<pub_id>`` mention resolves, and ``cite_key_alias``
    is the rekeyed paper's old-key redirect (gr521515). The same
    two-step the web preview route uses. Callers providing a kind resolve
    only within that kind — a ref stamped ``meta.converted_from_kind``
    counts as its old kind (the convert redirect, gr515477).
    """
    ident = ident.lstrip("#")
    try:
        numeric: int | None = int(ident)
    except ValueError:
        numeric = None
    if numeric is not None:
        ref = store.fetch_refs_by_ids([numeric], include_deleted=include_deleted).get(
            numeric
        )
        return ref if _kind_match(ref, kind) else None
    # Slug → cite_key / pub_id row → ref_id. A live cite_key wins, then a
    # live pub_id; a cite_key_alias redirect only fires when neither a
    # real key nor a pub_id claims the value (gr521515: an alias never
    # shadows a live identifier). Live refs outrank retired ones first —
    # a dead ref's leftover row must not shadow a live alias's redirect.
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT ri.ref_id FROM ref_identifiers ri "
                "JOIN refs r ON r.ref_id = ri.ref_id "
                "WHERE ri.id_kind IN ('cite_key', 'pub_id', 'cite_key_alias') "
                "AND ri.id_value = %s AND (%s::text IS NULL OR r.kind = %s "
                "OR r.meta->>'converted_from_kind' = %s) "
                "ORDER BY (r.retired_at IS NULL) DESC, "
                "(r.kind IS NOT DISTINCT FROM %s) DESC, "
                "(ri.id_kind = 'cite_key') DESC, "
                "(ri.id_kind = 'pub_id') DESC LIMIT 1",
                (ident, kind, kind, kind, kind),
            ).fetchone()
    except Exception:
        log.debug("mentions: cite_key lookup failed for %r", ident, exc_info=True)
        return None
    if row is None:
        return None
    rid = int(row[0])
    ref = store.fetch_refs_by_ids([rid], include_deleted=include_deleted).get(rid)
    return ref if _kind_match(ref, kind) else None


@dataclass(frozen=True, slots=True)
class LinkTarget:
    """A resolved, live link endpoint for the write-time autolinker."""

    dst_ref_id: int
    dst_pos: int | None


def resolve_handle_target(
    store: Store, token: str, *, include_retired: bool = False
) -> LinkTarget | None:
    """A bare universal handle (``me5`` a memory, ``dc41`` a draft
    chunk, ``pc10`` a paper chunk, …) → a live ``LinkTarget`` via the one
    decoder ``store.resolve_handle``. ``None`` if ``token`` is not a
    well-formed / resolvable handle, so the caller falls through to the
    legacy ``kind:id`` / ``¶`` / ``§`` paths. The single rule the LLM
    relies on: *a handle is a ref to something*."""
    from precis.utils import handle_registry

    if not handle_registry.is_well_formed(handle_registry.normalize(token)):
        return None
    try:
        r = (
            store.resolve_handle(token, include_retired=True)
            if include_retired
            else store.resolve_handle(token)
        )
    except Exception:
        log.debug("mentions: resolve_handle failed for %r", token, exc_info=True)
        return None
    if r is None:
        return None
    pos = r.chunk_ord if getattr(r, "chunk_id", None) is not None else None
    return LinkTarget(int(r.ref_id), pos)


def unresolved_handle_mentions(
    store: Any,
    body: str,
    *,
    exclude_ref_id: int | None = None,
) -> list[tuple[str, bool]]:
    """Explicit handle mentions that name nothing live (gr570723, gr702966).

    Scans every mention form — the bracketed ``[me5]`` / ``[text](me5)``
    / ``[[me5]]`` tokens and the same handle written as a bare whole word
    in prose (the read side autolinks it, the retire guard counts it).
    Returns ``(normalised_token, bracketed)`` pairs — well-formed tokens
    that resolve to no live ref (the never-existed case the gardener's
    ``dangling_mention`` detector only sees later, once a handle is
    retired), appearance-ordered, deduplicated. ``bracketed`` tells the
    write ack how the token was written. A token resolving to
    ``exclude_ref_id`` (the note being written) is a self-mention: it
    resolves, the mention sync just never self-links, so it is not
    reported. ``store`` stays ``Any`` for the same reason as
    :func:`resolve_link_targets`.
    """
    out: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for token in _universal_handle_tokens(body):
        norm = handle_registry.normalize(token)
        if not handle_registry.is_well_formed(norm) or norm in seen:
            continue
        seen.add(norm)
        tgt = resolve_handle_target(store, token)
        if tgt is None:
            out.append((norm, True))
        # A token that resolves (self-mention or otherwise) is not dangling.
    for token in _bare_prose_handle_tokens(body):
        norm = handle_registry.normalize(token)
        if not handle_registry.is_well_formed(norm) or norm in seen:
            continue
        seen.add(norm)
        if resolve_handle_target(store, token) is None:
            out.append((norm, False))
    return out


def resolve_handle_tokens(
    # ``store`` stays Any, same as ``resolve_link_targets``: tests pass a
    # hand-rolled fake carrying only ``pool.connection``.
    store: Any,
    tokens: Iterable[str],
) -> dict[str, tuple[str, bool, int]]:
    """Batch-resolve bare handle tokens → ``{normalized: (kind, is_chunk, pk)}``.

    One UNION query covers every token: record codes (``gr``/``me``/… —
    ``refs`` PK) and chunk codes (``dc``/``pc``/… — ``chunks`` PK, kind
    checked on the OWNING ref) share a single ``ANY`` scan, so a render
    window naming ten handles costs one round-trip, not ten. The
    web reader resolves its whole rendered window up front and hands the
    map to the linkifier; a token absent from the result stays literal.

    Mirrors ``Store.resolve_handle``'s live-row + kind-match rule,
    including the ``meta.converted_from_kind`` redirect (an old ``pa<N>``
    handle on a ref now a datasheet resolves under its new kind — the
    returned ``kind`` is the ROW's, so a caller rendering ``<Kind> <id>``
    shows what it is now). Two deliberate deltas: merged-away tombstones
    do NOT resolve here (``resolve_handle`` walks ``meta.superseded_by``;
    a bare dead handle just stays prose — the bracketed form's anchor
    still navigates through ``/c``/``/r``), and no merge/convert hint is
    emitted (this is a read-side batch, not an agent path).
    """
    # pk -> (decoded kind, normalized handle); dedupe on pk so two
    # spellings of one row can't double-hit the lookup.
    rec: dict[int, tuple[str, str]] = {}
    chk: dict[int, tuple[str, str]] = {}
    for tok in tokens:
        norm = handle_registry.normalize(tok)
        parsed = handle_registry.parse(norm)
        if parsed is None:
            continue
        kind, is_chunk, pk = parsed
        (chk if is_chunk else rec).setdefault(pk, (kind, norm))
    if not rec and not chk:
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT FALSE AS is_chunk, r.ref_id AS pk, r.kind, "
                "r.meta->>'converted_from_kind' AS conv "
                "FROM refs r WHERE r.ref_id = ANY(%s) "
                "AND r.retired_at IS NULL "
                "UNION ALL "
                "SELECT TRUE, c.chunk_id, r2.kind, "
                "r2.meta->>'converted_from_kind' "
                "FROM chunks c JOIN refs r2 ON r2.ref_id = c.ref_id "
                "WHERE c.chunk_id = ANY(%s) AND r2.retired_at IS NULL",
                (sorted(rec), sorted(chk)),
            ).fetchall()
    except Exception:
        log.debug("mentions: handle-token batch resolve failed", exc_info=True)
        return {}
    out: dict[str, tuple[str, bool, int]] = {}
    for is_chunk, pk, row_kind, conv in rows:
        want = (chk if is_chunk else rec).get(int(pk))
        if want is None:
            continue
        kind, norm = want
        if str(row_kind) == kind or str(conv or "") == kind:
            out[norm] = (str(row_kind), bool(is_chunk), int(pk))
    return out


def resolve_patent_pubnum(store: Store, token: str) -> LinkTarget | None:
    """A patent public number (``US9927397B1``) → its patent ``LinkTarget``.

    A patent is addressed by its **DOCDB slug** — the lowercased
    publication number, stored as its ``ref_identifiers`` ``cite_key``
    (e.g. ``us9927397b1``); patents carry **no** ``pub_id`` row (that
    id_kind belongs to papers/findings), so an earlier ``pub_id`` lookup
    matched nothing. We match the normalised token against the patent
    ``cite_key`` instead, tolerating a **missing kind code** — a citation
    usually writes the bare number (``US2943737``) while the stored slug
    carries the grant/publication kind suffix (``us2943737a``). The regex
    ``^<tok>([a-z][0-9]?)?$`` anchors so ``us2943737`` matches
    ``us2943737a`` / ``us2943737b1`` but never a longer *number*
    (``us29437371``). Emits a link only when a **live patent** matches;
    ``None`` otherwise, so prose like ``[US0000]`` stays literal
    (gripe #48807). When both an application (A) and a grant (B) publish
    under the same number and the token omits the kind code, the match is
    deterministic (lowest DOCDB slug) — cite with the kind code to pin one.
    """
    # The token comes from ``PATENT_PUBNUM_PATTERN`` (letters + digits
    # only, no separators), so lowercasing is the whole normalisation and
    # the value is regex-safe without escaping.
    val = token.strip().lower()
    if not val:
        return None
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT r.ref_id FROM refs r "
                "JOIN ref_identifiers ri "
                "  ON ri.ref_id = r.ref_id AND ri.id_kind = 'cite_key' "
                "WHERE r.kind = 'patent' AND r.retired_at IS NULL "
                "  AND lower(ri.id_value) ~ %s "
                "ORDER BY lower(ri.id_value) LIMIT 1",
                ("^" + val + "([a-z][0-9]?)?$",),
            ).fetchone()
    except Exception:
        log.debug("mentions: patent cite_key lookup failed for %r", val, exc_info=True)
        return None
    if row is None:
        return None
    return LinkTarget(int(row[0]), None)


def _patent_pubnum_tokens(body: str) -> list[str]:
    """Every bracketed patent-public-number token in ``body`` (inner text,
    without the brackets). Resolution is DB-gated downstream, so this only
    has to be shape-permissive."""
    return [m.group("pub") for m in PATENT_PUBNUM_PATTERN.finditer(body)]


def _universal_handle_tokens(body: str) -> list[str]:
    """Every bracketed handle token in ``body`` — the bare ``[me5]`` form,
    a ``[label](me5)`` target, or an ``[[me5]]`` authoring address.
    (Legacy ``¶``/``§`` and ``kind:id`` tokens fall out in
    :func:`resolve_handle_target`, which only resolves well-formed
    handles.)"""
    out: list[str] = []
    for m in DRAFT_MARKUP_PATTERN.finditer(body):
        if m.group("auth") is not None:
            out.append(m.group("auth").strip())
        elif m.group("tgt") is not None:
            out.append(m.group("tgt").strip())
        elif m.group("bare") is not None:
            out.append(m.group("bare"))
    return out


def _bare_prose_handle_tokens(body: str) -> list[str]:
    """Bare whole-word handle tokens outside every bracketed mention form.

    The write-time counterpart to the linkifier's combined alternation,
    where the bracket patterns consume their whole span before the
    bare-handle pattern fires: a handle inside ``[me5]``, ``[[me5]]`` or
    ``[label](me5)`` is already yielded by
    :func:`_universal_handle_tokens`, and a finding pin's target list
    (``[fi42>pa5,pc9]`` — export provenance, not a link-graph mention)
    must not mint edges. ``[US9927397B1]``-shaped patent brackets are not
    in :data:`DRAFT_MARKUP_PATTERN` and need no exclusion — their inner
    token can't match :data:`BARE_HANDLE_PATTERN`. Deduplicated,
    appearance-ordered.
    """
    spans = (m.span() for m in DRAFT_MARKUP_PATTERN.finditer(body))
    span = next(spans, None)
    tokens: dict[str, None] = {}
    for match in BARE_HANDLE_PATTERN.finditer(body):
        offset = match.start()
        while span is not None and span[1] <= offset:
            span = next(spans, None)
        if span is None or offset < span[0]:
            tokens[handle_registry.normalize(match.group("bhandle"))] = None
    return list(tokens)


#: A body that could name a profile (``pf<N>`` / ``profile:<N>``) — gates
#: the one batched owner check so other bodies cost no extra query.
_PROFILE_MENTION = re.compile(r"(?i)(?<![a-z0-9])(?:pf\d|profile:)")


def resolve_link_targets(
    # store stays Any: tests pass a hand-rolled fake narrower than Store
    # (resolve_handle_target below needs Store.resolve_handle, which the
    # fake doesn't carry)
    store: Any,
    body: str,
    *,
    exclude_ref_id: int | None = None,
    include_retired: bool = False,
) -> list[LinkTarget]:
    """Resolve every handle in ``body`` to a live ``LinkTarget``.

    Covers the legacy ``kind:ident`` mentions, the universal ``[handle]``
    form (bare / display / authoring), and the same handle written as a
    bare whole word in prose — the read side autolinks it (gr553317) and
    the retire guard counts it as a live mention (gr702966), so the
    write path materialises the edge too instead of leaving the mention
    graph-invisible. Skips handles that don't resolve, point at a
    soft-deleted ref, or point back at ``exclude_ref_id`` (the note we're
    linking *from* — no self-loops). Deduplicated by
    ``(dst_ref_id, dst_pos)`` so two mentions of the same chunk produce
    one link. Use ``include_retired`` only for comparing existing mentions.
    """
    targets: dict[tuple[int, int | None], LinkTarget] = {}
    for kind, ident, chunk in extract_handles(body):
        ref = resolve_handle_ref(store, ident, kind=kind)
        if ref is None or (
            not include_retired and getattr(ref, "retired_at", None) is not None
        ):
            continue
        if exclude_ref_id is not None and ref.id == exclude_ref_id:
            continue
        pos = chunk_to_pos(chunk)
        targets.setdefault((ref.id, pos), LinkTarget(ref.id, pos))
    for token in _universal_handle_tokens(body):
        tgt = resolve_handle_target(store, token, include_retired=include_retired)
        if tgt is None:
            continue
        if exclude_ref_id is not None and tgt.dst_ref_id == exclude_ref_id:
            continue
        targets.setdefault((tgt.dst_ref_id, tgt.dst_pos), tgt)
    for token in _bare_prose_handle_tokens(body):
        tgt = resolve_handle_target(store, token, include_retired=include_retired)
        if tgt is None:
            continue
        if exclude_ref_id is not None and tgt.dst_ref_id == exclude_ref_id:
            continue
        targets.setdefault((tgt.dst_ref_id, tgt.dst_pos), tgt)
    for token in _patent_pubnum_tokens(body):
        tgt = resolve_patent_pubnum(store, token)
        if tgt is None:
            continue
        if exclude_ref_id is not None and tgt.dst_ref_id == exclude_ref_id:
            continue
        targets.setdefault((tgt.dst_ref_id, tgt.dst_pos), tgt)
    # C-numbers → the live part ref. Resolution never mints — a write
    # path that wants the link mints the lazy ref first so this pass
    # can see it; read-side callers (fisheye, backfill) stay pure. A
    # store without the pcb mixin (the hand-rolled test fakes) skips
    # the pass.
    part_ref_id = getattr(store, "part_ref_id", None)
    if part_ref_id is not None:
        for lcsc in extract_part_lcscs(body):
            try:
                rid = part_ref_id(lcsc)
            except Exception:
                log.debug("mentions: part_ref_id failed for %r", lcsc, exc_info=True)
                continue
            if rid is None or (exclude_ref_id is not None and rid == exclude_ref_id):
                continue
            targets.setdefault((rid, None), LinkTarget(rid, None))
    # Endpoint visibility gates share one batched fetch. A mention never
    # auto-links another owner's profile (gr490266), and a scoped surface
    # never materialises an edge to a conv outside its read scope
    # (gr555998 round 3 — both write doors arrive here: the note
    # autolinker and the draft link sync; the edge would otherwise name
    # the conv in this surface's rings). A fake store without the batch
    # read skips both gates.
    fetch = getattr(store, "fetch_refs_by_ids", None)
    if targets and fetch is not None:
        from precis.handlers.conversation import conv_read_scope, conv_ref_out_of_scope

        profile_gate = _PROFILE_MENTION.search(body) is not None
        if profile_gate or conv_read_scope() is not None:
            ids = sorted({t.dst_ref_id for t in targets.values()})
            refs = fetch(ids, include_deleted=True) if include_retired else fetch(ids)
            hidden: set[int] = set()
            if profile_gate:
                from precis import profiles

                hidden = set(profiles.hidden_ids(store, refs.values()))
            return [
                t
                for t in targets.values()
                if t.dst_ref_id not in hidden
                and not conv_ref_out_of_scope(refs.get(t.dst_ref_id))
            ]
    return list(targets.values())
