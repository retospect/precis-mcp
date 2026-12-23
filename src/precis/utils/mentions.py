"""Extract handles from stored prose and resolve record and chunk IDs."""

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
            and handle_registry.is_known_kind(kind)
        )

    @classmethod
    def _from_iterable[T](cls, it: Iterable[T]) -> frozenset[T]:
        return frozenset(it)


LINKIFY_KINDS: Set[str] = _LinkifyKinds()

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


#: prose (``gr123-bilayer``, same convention as
#: :data:`BARE_PAPER_PATTERN`). Resolution is DB-gated downstream, so the
#: shape stays permissive — an unresolved token renders literal. The code
#: accepts either case, as does the handle registry and retirement scan.
BARE_HANDLE_PATTERN = re.compile(
    r"(?<![\w./:~@-])"
    r"(?P<bhandle>[A-Za-z]{2}[0-9]+)"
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


DRAFT_MARKUP_PATTERN = re.compile(
    AUTHORING_PATTERN.pattern
    + "|"
    + DISPLAY_LINK_PATTERN.pattern
    + "|"
    + BARE_BRACKET_REF_PATTERN.pattern
)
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


@dataclass(frozen=True, slots=True)
class LinkTarget:
    """A stored record and its optional chunk position."""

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
